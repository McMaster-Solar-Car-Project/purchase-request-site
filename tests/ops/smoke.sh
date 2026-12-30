#!/usr/bin/env bash
# Isolate Compose, build context, data and port bindings from the developer's site.
set -euo pipefail
cd "$(dirname "$0")/../.."
root=$PWD
lab=$(mktemp -d)
project="purchase-smoke-$(basename "$lab" | tr '[:upper:].' '[:lower:]-')"
export APP_IMAGE="$project:smoke" APP_BIND=127.0.0.1:0 ENVIRONMENT=testing
export DATABASE_URL=postgresql://postgres@postgres/postgres
unset SESSIONS_ROOT SESSION_SECRET
unset GOOGLE_SHEET_ID GOOGLE_TEST_DRIVE_FOLDER_ID GOOGLE_SETTINGS__PROJECT_ID
unset GOOGLE_SETTINGS__PRIVATE_KEY_ID GOOGLE_SETTINGS__PRIVATE_KEY GOOGLE_SETTINGS__CLIENT_EMAIL
unset GOOGLE_SETTINGS__CLIENT_ID GOOGLE_SETTINGS__CLIENT_X509_CERT_URL
cp -R Dockerfile .dockerignore pyproject.toml uv.lock alembic.ini migrations src docker-compose.yml tests/ops/postgres.yml "$lab/"
grep -v '^SESSIONS_ROOT=' .env.example > "$lab/.env"
cd "$lab"
compose=(docker compose -p "$project" --env-file .env -f docker-compose.yml -f postgres.yml)
cleanup() {
    "${compose[@]}" down --volumes
    docker image rm "$APP_IMAGE" >/dev/null 2>&1 || true
    rm -rf "$lab"
}
trap cleanup EXIT
"${compose[@]}" up -d --wait postgres
port=$("${compose[@]}" port postgres 5432)
(cd "$root" && TEST_POSTGRES_PORT="${port##*:}" uv run --frozen pytest tests/ops/test_migrations.py tests/ops/test_delivery.py)
"${compose[@]}" build app
"${compose[@]}" run --rm -T --no-deps app alembic upgrade head

start() {
    "${compose[@]}" up -d --no-build --wait --wait-timeout 90 app
    curl -fsS "http://$("${compose[@]}" port app 8000)/health"
    echo
}
snapshot() {
    "${compose[@]}" exec -T app python - snapshot < "$root/ops/session_files.py"
}

start
old=$("${compose[@]}" ps -q app)
"${compose[@]}" exec -T app python - < "$root/tests/ops/failed_delivery.py"
snapshot > before.json
grep -q '1_Synthetic.pdf' before.json
export SESSIONS_ROOT=/private/recovery
start
test "$old" != "$("${compose[@]}" ps -q app)"
"${compose[@]}" exec -T app test -w /private/recovery
snapshot | cmp - before.json
echo "Verified failed delivery after replacement and path change"

# A running server with an unusable database must fail the readiness probe.
"${compose[@]}" exec -T postgres psql -U postgres -v ON_ERROR_STOP=1 \
    -c 'ALTER TABLE draft_submissions RENAME TO missing_receipts'
status=$(curl -sS -o /dev/null -w '%{http_code}' "http://$("${compose[@]}" port app 8000)/health")
test "$status" = 500
echo "Verified readiness failure for missing table"
