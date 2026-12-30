# Recovery files and schema rollout

For an existing accounts site use the [delivery cutover](delivery.md#upgrade-from-the-accounts-release). It drains synchronous submissions and starts a worker on the same private volume.

**Upgrading an existing Batch 1 site?** Use the [account cutover](accounts.md#irreversible-cutover-from-batch-1).
The account migration removes plaintext passwords. The previous image cannot
run against the upgraded database.

## New installations

Use PostgreSQL and a stable Compose project name. Configure [club accounts and SMTP](accounts.md). Configure `.env` from
`.env.example`. Build once, migrate, then start the app and worker.

```sh
docker compose --env-file .env build app
docker compose --env-file .env run --rm --no-deps app alembic upgrade head
docker compose --env-file .env up -d --no-build --wait --wait-timeout 90 app worker
curl -fsS http://127.0.0.1:8000/health
```

Alembic needs only an exported `DATABASE_URL`. Outside Docker, use
`uv run alembic upgrade head` against a disposable database. Use a direct
PostgreSQL connection with DDL and temporary table privileges. The app still
needs the Google settings at startup. Startup tests a write in the recovery
directory. Startup and `/health` check the database revision and read access
to the mapped tables. Neither creates tables.

The baseline creates the two tables in an empty schema. For an unversioned
schema it requires exactly `users` and `draft_submissions`. It takes a share
lock, builds the frozen baseline in temporary tables, and compares columns,
defaults, serial ownership, constraints and indexes using PostgreSQL's own
definitions. The temporary tables disappear before Alembic records
`0001_legacy`. A mismatch rolls back the transaction, including creation of
the version table. Check the target database, search path and reported
differences on a restored copy. Resolve drift through a reviewed migration.
Never run `alembic stamp` or drop the version table to force adoption.

## First upgrade of an existing site

Use this path only if recovery files are still in the container layer. Also
follow the [account cutover](accounts.md#irreversible-cutover-from-batch-1)
before reopening traffic.

**Keep the original app container until its recovery files have been copied
and verified.** An ordinary Compose recreation can discard its writable layer.
Do not run `up`, `down`, `rm`, or mount a volume over the old directory first.

1. Dispatch **Build and Deploy to Production** on main with **prepare_only**
   selected. Wait for the digest pull to succeed. Save the printed release
   directory. It contains the image reference, Compose file and scripts from
   that run's commit. On the host, work from the original Compose directory.
   Use the same Docker context, project name and environment for every step.
   Prevent overlapping releases while working manually.
2. Put the reverse proxy in maintenance mode. Block new submissions and other
   writes, drain in-flight requests and confirm no active submissions remain.
   Keep the old app running for the copy. Back up the private `.env` and
   PostgreSQL as described below. Record the old container ID, image and path.

   ```sh
   cd /home/raj/purchase-request-site
   release=/absolute/path/printed/by/prepare
   old=$(docker compose --env-file .env ps -q app)
   docker inspect -f '{{.Id}} {{.Image}} {{.Config.WorkingDir}}' "$old"
   docker exec "$old" python -c 'from src.core.settings import get_settings; print(get_settings().sessions_root.resolve())'
   ```

3. Set `SESSIONS_ROOT` in the host `.env` to the absolute container path just
   reported. The old default `sessions` resolves to `/app/sessions`. Translate
   other relative overrides the same way. Clear conflicting shell overrides.
   Choose a dedicated directory outside the public static tree. Compose uses
   the same value for the app and its single private volume mount. The volume
   is named `<project>_sessions`. Keep the project name stable even when the
   mount path changes.
4. Confirm enough space for the backup and the volume. Run the prepared release
   once, with writes still paused.

   ```sh
   bash "$release/ops/release.sh" first
   ```

   The script reads the actual path from the running container. It records
   all relative names, empty directories and SHA-256 hashes, copies the tree
   into a new private host backup, and checks the source again. A one-off
   replacement container verifies the backup, fills only an empty volume and
   checks the file count, paths and hashes there. An identical volume is safe
   to retry. Empty trees are valid. Missing roots, symlinks, partial copies
   and mismatches stop the run. Keep both copies and investigate any mismatch.
   Never merge or overwrite divergent trees automatically.

   Only after verification does the script tag the prior image, probe a write
   as the app user, run `alembic upgrade head` once and start the app and worker. A
   failed copy or migration leaves the old app running. Keep writes paused for
   retries. If writes resume on the old app, take a new backup and reconcile
   any differences before retrying.
5. Check the mounted volume, HTTP response and hashes before reopening traffic.
   Use the backup directory printed by the script. Store a protected copy
   off-host. Do not paste manifests or document names into CI logs.

   ```sh
   backup=/absolute/path/printed/by/first
   current=$(docker compose --env-file .env ps -q app)
   docker inspect -f '{{range .Mounts}}{{println .Name .Destination .RW}}{{end}}' "$current"
   curl -fsS http://127.0.0.1:8000/health
   docker exec -i "$current" python - snapshot < "$release/ops/session_files.py" | cmp - "$backup/manifest.json"
   ```

## Subsequent releases and rollback

Dispatch the same manual workflow on main with **prepare_only** unchecked.
The job fetches the exact commit, pulls the build digest and requires the
current app to have the expected named mount. It leaves the old container in
place through preflight and migration. Compose starts both services and waits up
to 90 seconds for HTTP readiness and the worker heartbeat. There is a brief interruption on this
single-host cutover. Keep migrations compatible with the running app or drain
requests and use a maintenance window.

A failed pull or migration stops before replacement. For a readiness failure,
keep traffic paused. Inspect the release logs and the app container privately.
Rollback is manual. The release directory's `previous-image` holds a local
tag for the former image. Use the command below only between compatible
queue-aware releases at the same migration head. Never revert to a plaintext image after the account
migration. Use the Compose file that keeps the recovery volume attached.

```sh
cd /home/raj/purchase-request-site
release=/absolute/path/of/failed/release
prior=/absolute/path/of/compatible/prior/release
APP_IMAGE=$(cat "$release/previous-image") docker compose --project-directory "$PWD" \
  --env-file .env -f "$prior/docker-compose.yml" up -d --no-build --pull never \
  --wait --wait-timeout 90 app worker
curl -fsS http://127.0.0.1:8000/health
```

For later releases retain the previous release directory, compatible config
and image. Check schema compatibility first. If the old code requires the
old schema, restore to a separate database, reconcile any writes after the
backup and switch `DATABASE_URL` under maintenance. The baseline refuses a
destructive downgrade. Never prune rollback images or remove the sessions
volume as part of deployment.

## Back up and restore

Pause writes, drain requests and stop any delivery worker for a consistent pair of backups. Use private
storage with restricted access and encryption at rest. The backups include
profile documents, signatures, receipts and personal data. Keep a protected
copy of the configuration separately. With a matching PostgreSQL client and
the source connection configured via a private libpq service and password
file, run the following in a shell that stops on errors.

```sh
set -eu
umask 077
dbbackup=$(mktemp -d "$HOME/purchase-db.XXXXXXXX")
PGSERVICE=purchase pg_dump -Fc -f "$dbbackup/site.dump"
pg_restore --list "$dbbackup/site.dump" > "$dbbackup/contents"
(cd "$dbbackup" && sha256sum site.dump > SHA256SUMS)
```

The first rollout already backs up the files. For a later backup use
`bash "$release/ops/release.sh" backup` in the original project directory.
Save the printed directory, including `files/` and `manifest.json`, with the
database backup. The default location is under `$HOME`. Set `BACKUP_DIR` to
an existing private absolute directory on the Docker host to change it.

Test restores against a new empty database and empty volume in an isolated
project before relying on a backup. Configure `purchase_restore` to point
only to that new database. Check the database dump and restore it there.

```sh
(cd "$dbbackup" && sha256sum -c SHA256SUMS)
pg_restore --exit-on-error --no-owner --no-acl -d service=purchase_restore "$dbbackup/site.dump"
```

Keep the target app and worker stopped. Point its `.env` at the restored database. Use
the matching release and project. Run
`bash "$release/ops/release.sh" restore "$backup"`. This checks the backup
before copying and verifies the destination afterwards. A nonempty target
must already match exactly. Keep divergent volumes intact for reconciliation.
Run the matching migration step if needed. Reconcile all Google writes after the backup before starting any worker. Start with the pinned image and verify readiness, row counts, document bytes and file hashes before routing traffic. Never use `down -v` on a real project.

## Local rehearsal

Run `uv run pytest tests/unit/test_release.py tests/unit/test_workflows.py`
for the offline failure cases, then `bash tests/ops/smoke.sh` for disposable
PostgreSQL and an actual container replacement. To repeat the full first
upgrade, build the old revision in a temporary directory with synthetic
settings. Give it a unique project and a throwaway PostgreSQL database. Feed
`tests/ops/failed_delivery.py` to `docker compose --env-file .env exec -T app python -`
from the same old revision with the smoke script's database URL. Save a snapshot from the old container.
Stage the new Compose file and `ops/` together with a file called `image`
containing the locally built replacement tag. Run `first` from the old project
directory. An extra nullable column on the disposable legacy table should
stop adoption and leave the original container ID unchanged. Undo only that
test alteration, retry and compare the manifests. Rehearse rollback only
between schema-compatible images. Use an
unreachable loopback registry in a separate staged copy for a pull failure.

The [draft guide](claims.md#interfaces-and-invariants) lists the current head
and submission interfaces. Keep the legacy baseline frozen.
