# Purchase request operations

## Configure the host

Keep the Compose project name stable. Store secrets in a private `.env` based on
[.env.example](../.env.example). The app and worker need the same PostgreSQL database,
image, Drive parent, spreadsheet, tab and writable `<project>_sessions` volume.

- Set `ENVIRONMENT=production`, a direct `DATABASE_URL` with migration privileges,
  `APP_BIND=127.0.0.1:8000`, a fresh random `SESSION_SECRET` of at least 32 characters
  and a fixed `PUBLIC_ORIGIN` such as `https://claims.example.org` without a trailing slash.
- Terminate TLS at the proxy, redirect HTTP, reject unknown hosts and overwrite
  `Host`, `X-Forwarded-Proto` and `X-Forwarded-For`. Set `FORWARDED_ALLOW_IPS` to the
  actual trusted proxy peer as seen by the container. Allow the upload budget plus multipart overhead.
  Verify client IPs and the Secure, HttpOnly, SameSite=Lax `__Host-purchase-v2` cookie.
- Set `SMTP_HOST`, `SMTP_PORT`, `MAIL_FROM` and `SMTP_SECURITY` (`starttls` or `ssl`).
  Supply both SMTP credentials if required. Disable mail link rewriting and tracking.
  Keep request bodies, cookies, passwords and links out of logs.
- Verify Google permissions and destinations. Even a testing worker can write.
  For isolated rehearsals use the [offline commands](../CONTRIBUTING.md#3-test-your-changes).

## First upgrade

Before maintenance, ask members to finish any drafts saved only in the old
browser or keep copies of the details and attachments. The new dashboard does
not import or delete browser drafts. Members should check with Finance before
re-entering a claim whose submission was interrupted. Existing submission IDs
still block duplicate delivery.

Alembic verifies an unversioned legacy schema before
adoption. On drift, inspect the database and search path and resolve the mismatch
on a restored copy. Never stamp manually. Migration `0002_accounts` locks users,
hashes passwords once with Argon2id and permanently removes the plaintext column.
Old sessions expire. Plan to replace every shared credential, including ones
known to have been shared outside the database. Protect backups containing plaintext.

1. Run **Build and Deploy to Production** manually on main with **prepare_only**.
   Wait for the image pull. Keep the printed release directory with its exact
   image digest, Compose file and scripts. Retain the prior release and configuration.
2. From the original project directory, block writes at the proxy, drain active
   submissions and stop any existing worker. Keep the old app container intact.
   **Do not remove it or mount over the files before copying them.**

   ```sh
   set -eu
   umask 077
   release=/absolute/path/printed/by/prepare
   purchase_compose() { docker compose --project-directory "$PWD" --env-file .env -f "$release/docker-compose.yml" "$@"; }
   old=$(docker compose --env-file .env ps -q app)
   docker inspect -f '{{.Image}} {{json .Mounts}}' "$old"
   docker exec "$old" python -c 'from src.core.settings import get_settings; print(get_settings().sessions_root.resolve())'
   ```

3. Set `SESSIONS_ROOT` to that absolute container path (normally `/app/sessions`),
   outside static files. Remove conflicting shell overrides. Check free space.
   [Back up PostgreSQL](#backup-and-restore) and the configuration.
4. Choose **one** command. For files in the container layer run
   `bash "$release/ops/release.sh" first`. It snapshots names, counts, empty
   directories and SHA-256 hashes, copies the tree to a private host backup,
   rechecks the source and verifies the backup and volume. An empty source
   and an identical retry are safe. Stop on any mismatch. Preserve both trees.
   For an existing named volume, back it up first, then run
   `bash "$release/ops/release.sh" cutover`.
5. Both commands check write access, migrate once and wait for the app and worker.
   Before reopening traffic, compare the mounted files with the printed backup,
   verify user IDs, document and submission counts, and check both containers.

   ```sh
   backup=/absolute/path/printed/by/first-or-backup
   purchase_compose exec -T app alembic current  # 0004_claim_drafts
   purchase_compose ps app worker
   curl -fsS http://127.0.0.1:8000/health
   purchase_compose exec -T app python - snapshot < "$release/ops/session_files.py" | cmp - "$backup/manifest.json"
   ```

6. Disable any known shared credentials and re-invite verified members.
   Check login, SMTP, draft saves, an authorized report and worker health.
   Reopen traffic and monitor storage, queued jobs and review cases.

## Subsequent releases and rollback

Use the manual main workflow without **prepare_only** for compatible releases.
A failed pull or migration stops before replacement. Check the actual database
revision before retrying. If readiness fails, pause writes and stop the worker.
For a prior image compatible with the installed head and volume, set `prior`
to its release directory and run from the original project directory.

```sh
APP_IMAGE=$(cat "$release/previous-image") docker compose --project-directory "$PWD" \
  --env-file .env -f "$prior/docker-compose.yml" up -d --no-build --pull never \
  --wait --wait-timeout 90 app worker
```

Otherwise roll forward. Never run the plaintext image after account migration,
downgrade away drafts or remove the sessions volume.

## Backup and restore

Drain writes and stop the worker. Use private libpq service definitions and an
encrypted backup location. Pair the database dump with the matching file tree.

```sh
set -eu
umask 077
dbbackup=$(mktemp -d "$HOME/purchase-db.XXXXXXXX")
PGSERVICE=purchase pg_dump -Fc -f "$dbbackup/site.dump"
pg_restore --list "$dbbackup/site.dump" > "$dbbackup/contents"
(cd "$dbbackup" && sha256sum site.dump > SHA256SUMS)
bash "$release/ops/release.sh" backup  # first already makes this file backup
```

Keep the printed directory, manifest, dump and private configuration together.
Test restores with a separate empty database, isolated project and empty volume.
Point `purchase_restore` and the target `.env` only at that database. Keep both services stopped during the restore.

```sh
(cd "$dbbackup" && sha256sum -c SHA256SUMS)
pg_restore --exit-on-error --no-owner --no-acl -d service=purchase_restore "$dbbackup/site.dump"
bash "$release/ops/release.sh" restore "$backup"
```

Restore rejects divergent files. Verify the revision, counts and hashes, rotate
the session secret and invalidate restored account links. Reconcile Google writes
since the backup before starting any worker. Repeat the readiness checks.

## Member access

All legacy email addresses start unverified. Returning members sign in, confirm
their old password, verify an address they control and choose a new password.
Personal addresses work. Finance contact and e-transfer fields never route resets.
Use Account settings to change credentials. A new address must be verified first.
Forgot password links expire in 20 minutes. Resets require a fresh login.

Restrict host access to trusted operators. Confirm membership and ownership
independently before inviting anyone. Resolve duplicate, placeholder, shared or
locked accounts by ID. Never create another account to recover an existing one.

```sh
accounts() { purchase_compose exec -T app python -m src.accounts "$@"; }
accounts lookup member@example.org
accounts invite new-member@example.org
accounts invite recovered@example.org --user-id 42
accounts resend 42
accounts disable 42
```

An invitation by ID locks access and revokes previous sessions and links.
Invitations last 24 hours. Resend after fixing any SMTP failure. Disabling
preserves claims and documents. A verified invitation by ID restores access.

## Delivery recovery

The worker uses Google's Python client for Drive and Sheets. Keep automatic
write retries off. After a dropped response the worker checks what Google saved
before taking any further action. Run `bash tests/ops/delivery.sh` after changing
the Google client or its HTTP dependencies. It simulates dropped responses on
an isolated network.

A reference means durable receipt. `received` includes retries, `delivering`
indicates a worker lease and `delivered` requires confirmed remote IDs.
Finance handles approval and payment. For `needs_review`, tell the member to
keep the reference and avoid resubmission. Use a named operator and case number.

```sh
review_delivery() {
    purchase_compose exec -T app python -m src.delivery_admin "$1" "$ref" --actor "$operator" --reason "$ticket"
}
review_delivery inspect
```

Check each unresolved write against its exact folder, file hash or unique
folder URL in Sheets H and the original A:H values. Leave Finance cells alone.
After any in-flight writes settle, run `review_delivery reconcile`. Only an exact
match resolves an intent. If results are ambiguous, keep the job stopped and
resolve discrepancies with Finance. Run `review_delivery resume` only after
reconciliation, then confirm delivery with `inspect`. These commands are audited.

## Draft retention

Each member has one active draft. Wait for “Saved to your account” before
closing the page. If a save fails, keep the tab open and retry. A stale tab
cannot overwrite newer work. Copy any unsaved text before choosing “Use saved
version”. Recheck the receipt filename after an interrupted upload. If the
confirmation page fails, check claim history before starting a new claim.

Drafts have no automatic expiry. Discard or submission clears the editable
payload and retains the ID for replay protection. Accepted files stay separate.
Set a records policy and monitor space. After a paired backup, on the verified
database and volume only, run these dry checks during a quiet window.

```sh
purchase_compose exec -T app python -m src.services.draft_files
purchase_compose exec -T app python -m src.delivery_admin orphans
```

Review the results before appending `--apply` to either command. The checks
lock against publication and skip live references. Eligibility uses file or
directory age over 24 hours, so a newly removed old upload can qualify at once.
Never sweep a partial restore.
