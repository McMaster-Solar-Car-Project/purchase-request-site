#!/usr/bin/env bash
# Isolate Compose, build context, data and port bindings from the developer's site.
source "$(dirname "$0")/sandbox.sh"

"${compose[@]}" up -d --wait postgres
port=$("${compose[@]}" port postgres 5432)
(cd "$root" && TEST_POSTGRES_PORT="${port##*:}" uv run --frozen pytest tests/ops/test_migrations.py tests/ops/test_delivery.py)
"${compose[@]}" build app
migrate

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
