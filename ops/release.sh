#!/usr/bin/env bash
# Run from the active project's root. Keep credentials and TLS on the host.
set -euo pipefail
umask 077
release=$(cd "$(dirname "$0")/.." && pwd)
mode=${1:?Expected prepare, deploy or rollback}
project=purchase-firebase
app=$project-app-1
worker=$project-worker-1
exec 9>renew.lock
flock -w 120 9
echo "Release directory: $release"

compose() {
    docker compose -p "$project" --project-directory "$PWD" --env-file .env \
        -f "$config" -f runtime.yml -f tls.yml "$@"
}
run() {
    compose run --rm --no-deps --pull never -T "$@"
}
image_id() { docker image inspect -f '{{.Id}}' "$1"; }
service_mount() { docker inspect -f '{{range .Mounts}}{{println .Name .Destination .RW}}{{end}}' "$1"; }

current=$(cat image-tag)
candidate=$(cat "$release/image")
config=$release/docker-compose.yml
export APP_IMAGE=$candidate
case "$mode" in
    prepare|deploy)
        docker pull "$candidate"
        ;;
    rollback)
        # Only undo this release. Never downgrade the database.
        test "$current" = "$candidate"
        config=$release/before/docker-compose.yml
        APP_IMAGE=$(cat "$release/before/image-tag")
        ;;
    *) echo "Expected prepare, deploy or rollback" >&2; exit 1 ;;
esac

compose config -q
target=$(image_id "$APP_IMAGE")
previous=$(image_id "$current")
grep -Fxq "APP_IMAGE='$current'" .env
test "$(grep -c '^APP_IMAGE=' .env)" = 1
files=$(service_mount "$app")
if [[ "$files" != "${project}_sessions /"*' true' || "$files" == *$'\n'* ]]; then
    echo "Expected the project's writable private sessions volume" >&2
    exit 1
fi
root=${files#* }
root=${root% true}
for service in "$app" "$worker"; do
    test "$(docker inspect -f '{{.Image}}' "$service")" = "$previous"
    test "$(service_mount "$service")" = "$files"
done
if [[ "$mode" == prepare ]]; then
    echo "Prepared $release"
    exit 0
fi
if [[ "$mode" == deploy ]]; then
    # Run short checks sequentially before draining either service.
    # Neither check starts a second server or sends a request to Google.
    run worker python -c 'from src.services.finance import Finance; Finance().close()'
    run app python -c '
import os
import sys
from sqlalchemy import inspect
from src.core.settings import get_settings
from src.db.schema import engine
if str(get_settings().sessions_root.resolve()) != sys.argv[1]:
    raise SystemExit("Private file path changed. Back up and verify the volume first.")
get_settings().prepare_sessions_root()
db = inspect(engine)
cols = {c["name"] for c in db.get_columns("users")}
if get_settings().gmail_grant is None:
    raise SystemExit("Configure GMAIL_OAUTH_JSON for invitations and account recovery.")
if not db.has_table("reimbursements") or not (
    ("password_hash" in cols and db.has_table("auth_tokens") and db.has_table("user_sessions")) or
    ("firebase_uid" in cols and os.getenv("LOCAL_AUTH_CUTOVER") == "0008_local_auth")
):
    raise SystemExit("Account cutover requires maintenance and a verified backup.")
' "$root"
    mkdir "$release/before"
    cp docker-compose.yml image-tag "$release/before/"
fi

# Commit the new defaults only after both services are healthy. The host's
# ./dc wrapper and future restarts must use this same Compose file and image.
activate() {
    cp "$config" docker-compose.yml.next
    printf '%s\n' "$APP_IMAGE" > image-tag.next
    sed "s|^APP_IMAGE=.*|APP_IMAGE='$APP_IMAGE'|" .env > .env.next
    mv docker-compose.yml.next docker-compose.yml
    mv image-tag.next image-tag
    mv .env.next .env
}

start_service() {
    local name=$project-$1-1
    compose up -d --no-deps --no-build --pull never "$1"
    test "$(docker inspect -f '{{.Image}}' "$name")" = "$target"
    test "$(service_mount "$name")" = "$files"
    for _ in {1..60}; do
        if [[ "$(docker inspect -f '{{.State.Health.Status}}' "$name")" == healthy ]]; then
            return
        fi
        sleep 2
    done
    echo "$1 failed readiness" >&2
    return 1
}

# Only drain for the migration and replacement. On this 1 GB host the old
# and new web and delivery processes cannot run side by side.
recover() {
    trap - EXIT
    echo "Release failed. Checking the previous build against the database." >&2
    docker stop -t 300 "$worker" "$app" >/dev/null || true
    config=$snapshot/docker-compose.yml
    APP_IMAGE=$current
    target=$previous
    activate
    run app python -c 'from src.db.schema import check_database; check_database()'
    start_service app
    start_service worker
    echo "Previous build restored" >&2
    exit 1
}
snapshot=$release/before
if [[ "$mode" == rollback ]]; then
    snapshot=$release/before-rollback
    mkdir -p "$snapshot"
    cp docker-compose.yml "$snapshot/"
fi
trap recover EXIT
docker stop -t 300 "$worker" "$app"
if [[ "$mode" == deploy ]]; then
    run app alembic upgrade head
else
    run app python -c 'from src.db.schema import check_database; check_database()'
fi
start_service app
start_service worker
activate
trap - EXIT
echo "Healthy release: $APP_IMAGE"
