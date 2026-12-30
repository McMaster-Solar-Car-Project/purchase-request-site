#!/usr/bin/env bash
# All HTTP targets are on the internal test network. No host .env or credentials.
set -euo pipefail
cd "$(dirname "$0")/../.."
lab=$(mktemp -d)
project="purchase-crash-$(basename "$lab" | tr '[:upper:].' '[:lower:]-')"
export APP_IMAGE="$project:crash" APP_BIND=127.0.0.1:0 ENVIRONMENT=testing
export DATABASE_URL=postgresql://postgres@postgres/postgres SESSIONS_ROOT=/private/test
unset SESSION_SECRET GOOGLE_SHEET_ID GOOGLE_TEST_DRIVE_FOLDER_ID GOOGLE_SETTINGS__PROJECT_ID
unset GOOGLE_SETTINGS__PRIVATE_KEY_ID GOOGLE_SETTINGS__PRIVATE_KEY GOOGLE_SETTINGS__CLIENT_EMAIL
unset GOOGLE_SETTINGS__CLIENT_ID GOOGLE_SETTINGS__CLIENT_X509_CERT_URL
cp -R Dockerfile .dockerignore pyproject.toml uv.lock alembic.ini migrations src docker-compose.yml tests/ops/{postgres.yml,crash} "$lab/"
cp .env.example "$lab/.env"
cd "$lab"
compose=(docker compose -p "$project" --env-file .env -f docker-compose.yml -f postgres.yml -f crash/compose.yml)
cleanup() {
    if [[ $? != 0 ]]; then "${compose[@]}" logs --tail 40 app worker fake; fi
    "${compose[@]}" down --volumes
    docker image rm "$APP_IMAGE" >/dev/null 2>&1 || true
    rm -rf "$lab"
}
trap cleanup EXIT
check() { "${compose[@]}" exec -T app python -m crash.check "$1" "$scenario"; }
admin() { "${compose[@]}" exec -T app python -m crash.fake admin "$1" "$ref" --actor test --reason rehearsal; }
start() { "${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 90 "$@" app worker; }

"${compose[@]}" build app
for scenario in matched ambiguous; do
    echo "Testing $scenario lookup"
    "${compose[@]}" up -d --no-build --wait postgres fake
    "${compose[@]}" run --rm -T --no-deps app alembic upgrade head
    start
    old=$("${compose[@]}" ps -q app)
    worker=$("${compose[@]}" ps -q worker)
    check start
    "${compose[@]}" kill -s SIGKILL worker
    check expire
    start --force-recreate
    test "$old" != "$("${compose[@]}" ps -q app)"
    test "$worker" != "$("${compose[@]}" ps -q worker)"
    check replay
    if [[ "$scenario" == ambiguous ]]; then
        ref=$("${compose[@]}" exec -T postgres psql -U postgres -Atc "select reference from reimbursements")
        admin inspect
        if admin reconcile || admin resume; then exit 1; fi
        check reveal
        admin reconcile
        admin resume
    fi
    check verify
    "${compose[@]}" down --volumes
done
