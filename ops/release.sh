#!/usr/bin/env bash
# Run from the original Compose project directory. The release directory
# contains this script, the matching Compose file and the immutable image ref.
set -euo pipefail
umask 077
release=$(cd "$(dirname "$0")/.." && pwd)
APP_IMAGE=$(cat "$release/image")
export APP_IMAGE
compose=(docker compose --project-directory "$PWD" --env-file .env -f "$release/docker-compose.yml")
run=("${compose[@]}" run --rm --no-deps --pull never -T)
mode=${1:-deploy}
echo "Release directory: $release"

case "$mode" in
    prepare|deploy)
        docker pull "$APP_IMAGE"
        if [[ "$mode" == prepare ]]; then
            echo "Prepared $release"
            exit 0
        fi
        ;;
    first|cutover|backup|restore) docker image inspect "$APP_IMAGE" >/dev/null ;;
    *) echo "Expected prepare, first, cutover, deploy, backup or restore" >&2; exit 1 ;;
esac

restore() {
    "${run[@]}" -v "$1:/backup:ro" app python - restore < "$release/ops/session_files.py"
}

if [[ "$mode" == restore ]]; then
    restore "${2:?Specify the absolute backup directory}"
    exit 0
fi

old=$("${compose[@]}" ps -q app)
if [[ -z "$old" || "$old" == *$'\n'* ]]; then
    echo "Expected one running app in the original Compose project" >&2
    exit 1
fi
project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$old")
root=$(docker exec "$old" python -c 'from src.core.settings import get_settings; print(get_settings().sessions_root.resolve())')
mount=$(docker inspect -f '{{range .Mounts}}{{println .Name .Destination}}{{end}}' "$old")
if [[ ( "$mode" == deploy || "$mode" == cutover ) && "$mount" != "${project}_sessions $root" ]]; then
    echo "Expected ${project}_sessions at $root. Check the project and back up existing files." >&2
    exit 1
fi
if [[ "$mode" == first && -n "$mount" ]]; then
    echo "Unexpected existing mounts. Check the project and use deploy for a migrated site." >&2
    exit 1
fi

if [[ "$mode" == first || "$mode" == backup ]]; then
    backup=$(mktemp -d "${BACKUP_DIR:-$HOME}/purchase-sessions.XXXXXXXX")
    echo "Private backup at $backup"
    snapshot() {
        docker exec -i "$old" python - snapshot < "$release/ops/session_files.py"
    }
    snapshot > "$backup/manifest.json"
    mkdir "$backup/files"
    docker cp "$old:$root/." "$backup/files/"
    snapshot | cmp - "$backup/manifest.json"
    if [[ "$mode" == backup ]]; then
        "${run[@]}" -v "$backup:/backup:ro" app python - verify < "$release/ops/session_files.py"
        exit 0
    fi
    restore "$backup"
fi

# Local credential removal breaks the previous image. Require a separate, drained
# maintenance window even when the private volume is already mounted.
if [[ "$mode" == deploy ]]; then
    "${run[@]}" app python -c '
from sqlalchemy import inspect
from src.db.schema import engine
columns = {column["name"] for column in inspect(engine).get_columns("users")}
if "clerk_user_id" not in columns:
    raise SystemExit(
        "Account cutover requires maintenance and deletes local credentials. "
        "Pause writes, drain submissions and back up the database before running cutover."
    )
if not inspect(engine).has_table("reimbursements"):
    raise SystemExit("Drain legacy submissions before running cutover.")
'
fi

# Keep a local image tag even if the registry tag moves.
previous=$(docker inspect -f '{{.Image}}' "$old")
rollback="${project}-rollback:${old:0:12}"
docker tag "$previous" "$rollback"
echo "$rollback" > "$release/previous-image"
if [[ "$mode" == cutover || "$mode" == first ]]; then
    echo "After migration, use only a Clerk-compatible image."
else
    echo "Rollback image: $rollback"
fi
"${run[@]}" app python -c 'from src.core.settings import get_settings; get_settings().require_clerk(); get_settings().prepare_sessions_root()'
"${run[@]}" app alembic upgrade head
"${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 90 app worker
