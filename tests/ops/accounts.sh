#!/usr/bin/env bash
# Local-only browser rehearsal. Never load the developer's .env or publish SMTP.
source "$(dirname "$0")/sandbox.sh"
cp "$root"/tests/ops/{mailpit.yml,Caddyfile} .
compose+=(-f mailpit.yml)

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
migrate
"${compose[@]}" up -d --no-build --wait --wait-timeout 90 app
"${compose[@]}" exec -T app python -m src.accounts invite member@example.org
browser() {
    (cd "$root" && uv run --frozen --with playwright==1.65.3 python -m pytest --tb=no tests/ops/account_browser.py -k "$1")
}
browser lifecycle
"${compose[@]}" stop mailpit
browser outage
