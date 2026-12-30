#!/usr/bin/env bash
# All HTTP targets are on the internal test network. No host .env or credentials.
source "$(dirname "$0")/sandbox.sh"
cp -R "$root/tests/ops/crash" .
mkdir -p tests/ops
cp "$root/tests/ops/Dockerfile.auth" tests/ops/
cp "$root/tests/ops/firebase.yml" .
export FIREBASE_LOCAL_PORT=0
export SESSIONS_ROOT=/private/test
compose+=(-f firebase.yml -f crash/compose.yml)
trap 'if [[ $? != 0 ]]; then "${compose[@]}" logs --tail 40 app worker fake; fi; cleanup' EXIT

check() { "${compose[@]}" exec -T app python -m crash.check "$1" "$scenario"; }
admin() { "${compose[@]}" exec -T app python -m crash.fake admin "$1" "$ref" --actor test --reason rehearsal; }
start() { "${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 90 "$@" app worker; }

"${compose[@]}" build app firebase
for scenario in matched ambiguous; do
    echo "Testing $scenario lookup"
    "${compose[@]}" up -d --no-build --pull never --wait postgres fake firebase
    migrate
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
