# Shared by the Compose rehearsals. Keep the developer's .env, project,
# ports and volumes out of every test, including the build context.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
root=$PWD
lab=$(mktemp -d)
project="purchase-test-$(basename "$lab" | tr '[:upper:].' '[:lower:]-')"
export APP_IMAGE="$project:test" APP_BIND=127.0.0.1:0 ENVIRONMENT=testing
export DATABASE_URL=postgresql://postgres@postgres/postgres
unset SESSIONS_ROOT SESSION_SECRET GOOGLE_SHEET_ID GOOGLE_TEST_DRIVE_FOLDER_ID
unset DRIVE_SERVICE_ACCOUNT_JSON DRIVE_OAUTH_JSON GMAIL_OAUTH_JSON
unset GOOGLE_SETTINGS__PROJECT_ID GOOGLE_SETTINGS__PRIVATE_KEY_ID GOOGLE_SETTINGS__PRIVATE_KEY
unset GOOGLE_SETTINGS__CLIENT_EMAIL GOOGLE_SETTINGS__CLIENT_ID GOOGLE_SETTINGS__CLIENT_X509_CERT_URL
cp -R Dockerfile .dockerignore pyproject.toml uv.lock alembic.ini migrations src docker-compose.yml tests/ops/postgres.yml "$lab/"
grep -Ev '^(PUBLIC_ORIGIN|SESSIONS_ROOT=|GMAIL_OAUTH_JSON=)' .env.example > "$lab/.env"
cd "$lab"
compose=(docker compose -p "$project" --env-file .env -f docker-compose.yml -f postgres.yml)

cleanup() {
    "${compose[@]}" down --volumes
    docker image rm "$APP_IMAGE" >/dev/null 2>&1 || true
    rm -r "$lab"
}
trap cleanup EXIT
migrate() { "${compose[@]}" run --rm -T --no-deps app alembic upgrade head; }
