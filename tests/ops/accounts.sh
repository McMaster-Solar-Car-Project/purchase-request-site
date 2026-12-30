#!/usr/bin/env bash
# Local-only browser rehearsal. Never load the developer's .env or publish SMTP.
set -euo pipefail
cd "$(dirname "$0")/../.."
root=$PWD
lab=$(mktemp -d)
project="purchase-accounts-$(basename "$lab" | tr '[:upper:].' '[:lower:]-')"
export APP_IMAGE="$project:browser" APP_BIND=127.0.0.1:0 ENVIRONMENT=testing
export DATABASE_URL=postgresql://postgres@postgres/postgres
unset SESSIONS_ROOT SESSION_SECRET
unset GOOGLE_SHEET_ID GOOGLE_TEST_DRIVE_FOLDER_ID GOOGLE_SETTINGS__PROJECT_ID
unset GOOGLE_SETTINGS__PRIVATE_KEY_ID GOOGLE_SETTINGS__PRIVATE_KEY GOOGLE_SETTINGS__CLIENT_EMAIL
unset GOOGLE_SETTINGS__CLIENT_ID GOOGLE_SETTINGS__CLIENT_X509_CERT_URL
cp -R Dockerfile .dockerignore pyproject.toml uv.lock alembic.ini migrations src docker-compose.yml tests/ops/{postgres.yml,mailpit.yml,Caddyfile} "$lab/"
grep -Ev '^(SMTP_|MAIL_FROM|PUBLIC_ORIGIN)' .env.example > "$lab/.env"
cd "$lab"
compose=(docker compose -p "$project" --env-file .env -f docker-compose.yml -f postgres.yml -f mailpit.yml)
cleanup() {
    "${compose[@]}" down --volumes
    docker image rm "$APP_IMAGE" >/dev/null 2>&1 || true
    rm -r "$lab"
}
trap cleanup EXIT
"${compose[@]}" up -d --wait postgres mailpit proxy
proxy=$("${compose[@]}" port proxy 443)
export TEST_ORIGIN="https://localhost:${proxy##*:}"
export TEST_MAILPIT="http://$("${compose[@]}" port mailpit 8025)"
cat >> .env <<MAIL
PUBLIC_ORIGIN=$TEST_ORIGIN
SMTP_HOST=mailpit
SMTP_PORT=1025
SMTP_SECURITY=plain
MAIL_FROM=club@example.org
MAIL
"${compose[@]}" build app
"${compose[@]}" run --rm -T --no-deps app alembic upgrade head
"${compose[@]}" up -d --no-build --wait --wait-timeout 90 app
"${compose[@]}" exec -T app python -m src.accounts invite member@example.org
browser() {
    (cd "$root" && uv run --frozen --with playwright==1.65.3 python -m pytest --tb=no tests/ops/account_browser.py -k "$1")
}
browser lifecycle
"${compose[@]}" stop mailpit
browser outage
