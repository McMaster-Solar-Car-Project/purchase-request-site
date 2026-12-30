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
  Verify client IPs and the Secure, HttpOnly, SameSite=Lax `__Host-purchase-v3` cookie.
- Set `CLERK_PUBLISHABLE_KEY` and `CLERK_SECRET_KEY` from the **same** dedicated
  Clerk application and instance. Use live keys only on the production host.
  Set up [member access](#member-access) before migration. Remove obsolete SMTP
  settings. Keep access tokens, cookies, query strings, request bodies and
  invitation URLs out of logs. Only the publishable key goes into HTML.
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
Migration `0005_clerk` removes the hashes, local verification state and reset
links, bumps each session version and disables all existing profiles until a
club administrator links them. It preserves member IDs, contact details,
documents, claims, drafts and delivery work. The cookie name changes too.
**This cutover is irreversible.** Protect older backups, rotate any shared
credentials used elsewhere and never give old passwords to Clerk.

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
   purchase_compose exec -T app alembic current  # 0005_clerk
   purchase_compose ps app worker
   curl -fsS http://127.0.0.1:8000/health
   purchase_compose exec -T app python - snapshot < "$release/ops/session_files.py" | cmp - "$backup/manifest.json"
   ```

6. With access restricted at the proxy, test an approved returning member, a
   denied account, logout, draft saving and an authorized report. Verify that
   Clerk blocks public sign-up. Check worker health.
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

Otherwise roll forward. Never run an older password-based image after this migration,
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
the session secret and compare restored member bindings with Clerk. Reapply
access blocks and revoke affected Clerk sessions. Reconcile Google writes
since the backup before starting any worker. Repeat the readiness checks.

## Member access

### Clerk setup

Use a dedicated club-owned application. In each instance, choose
[**Invite-only**](https://clerk.com/docs/guides/secure/restricting-access)
under Restrictions. Enable required verified email, password, email codes,
password recovery and the hosted Account Portal. Personal addresses work.
Keep public registration, enterprise connections and social login off.
Keep Clerk Test mode off in production. Configure the app Home URL to point to
`PUBLIC_ORIGIN/login` and keep the hosted sign-up page for invitation links.
Use the same origin in the browser, including the port for local development.
Only local testing allows HTTP on localhost or 127.0.0.1.

The web app checks Clerk's signature, issuer, originating site, active session
and verified primary address before it accepts a login. It binds ownership to
the Clerk user ID. The Finance contact and e-transfer fields stay independent.
Members change credentials under **Account settings** and use **Forgot password**
in Clerk. No site password, reset link storage or mail server is required.

### Invite or restore access

Restrict host and Clerk Dashboard access to trusted club operators. Verify
membership independently. From the project directory use the release's
`purchase_compose` function above, or the matching local Compose project.

```sh
accounts() { purchase_compose exec -T app python -m src.accounts "$@"; }
accounts lookup member@example.org
```

- **New member** — After checking that the person has no previous claims or
  profile, run `accounts invite-new member@example.org`. Clerk emails a one-time
  invitation. Its [backend-set invitation metadata](https://clerk.com/docs/guides/users/inviting)
  allows one blank profile. If delivery is uncertain, check Invitations in
  Clerk before retrying. Revoke an incorrect or expired invite there.
- **Returning member** — Find the original numeric ID using lookup and club
  records. Resolve shared or placeholder addresses by checking with the club.
  Send an invitation from Clerk Dashboard. Once accepted, confirm the person
  and the ID again, then open the Clerk user and set **Private metadata** to
  `{"purchase_member": 42}`, replacing 42 with that integer. Preserve unrelated
  keys. Ask the member to sign in or click **Try again**. This grants access
  to the existing profile, including its documents. A typo could expose another
  member's records. A matching address alone grants nothing.
- **Dashboard-only onboarding** — For a genuinely new Dashboard invitee, use
  `{"purchase_member": "new"}` under **Private metadata** after acceptance.
  Dashboard invitations alone do not include a grant. Never put an existing
  member number in public or unsafe metadata.
- **Remove access** — Ban the member in Clerk and revoke active sessions.
  `accounts disable 42` also blocks the linked profile locally and invalidates
  site sessions. Keep the profile and claims. Metadata changes alone do not
  revoke existing sessions. A second Clerk ID cannot take over a bound profile.
  Recover the original Clerk account instead of issuing another identity.
  After independently verifying the same member, unban them in Clerk and use
  `accounts enable 42` if you applied the local block. Old site cookies stay invalid.

Every protected request checks the Clerk session and the local binding.
If Clerk is unreachable the app returns 503. Keep unsaved edits open and retry.
The worker can still deliver accepted claims. If logout cannot reach Clerk,
the site invalidates the member’s local sessions. Finish signing out of Clerk
before leaving a shared device.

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
