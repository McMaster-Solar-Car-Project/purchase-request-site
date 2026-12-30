# Accepting and delivering reimbursements

A confirmation with a **reference** means the site has stored the reimbursement,
its files and the delivery job. The member can close the browser and save the
confirmation URL. Reload it to check progress or download the signed purchase
request. Only **delivered** means the worker confirmed every required output.

| State | What happens next |
| --- | --- |
| `received` | The worker can claim the batch when due. This includes scheduled retries. |
| `delivering` | A worker holds a lease. An expired lease can be reclaimed. |
| `delivered` | All remote IDs are recorded. The job is closed. |
| `needs_review` | Automatic delivery stopped. Give Finance the reference and avoid resubmission. |

## Upgrade from the accounts release

1. Use the manual build workflow on the intended revision with **prepare_only**
   checked. Keep the printed release directory, the prior release and the original
   Compose project name. The prepared image digest and Compose file must match.
2. Verify the private volume, storage capacity, Google parent, spreadsheet,
   tab and service account permissions. Both services need the same database,
   destinations and absolute `SESSIONS_ROOT`. A testing worker with valid
   credentials can write to the configured **test** destinations. For offline
   rehearsal use the isolated scripts below.
3. Pause writes at the proxy. Wait for all synchronous submissions to finish.
   Preserve any legacy `processing` and `needs_review` receipts and recovery
   files. Take a [paired backup](rollout.md#back-up-and-restore). If the site
   still uses container storage, follow the [first rollout](rollout.md#first-upgrade-of-an-existing-site)
   instead. If credentials are still plaintext, also follow the [account cutover](accounts.md#irreversible-cutover-from-batch-1).
4. From the original project directory, run the following with the prepared release.
   Use a shell that stops on error.

   ```sh
   set -eu
   release=/absolute/path/printed/by/prepare
   bash "$release/ops/release.sh" cutover
   purchase_compose() { docker compose --project-directory "$PWD" --env-file .env -f "$release/docker-compose.yml" "$@"; }
   purchase_compose exec -T app alembic current
   purchase_compose ps app worker
   curl -fsS http://127.0.0.1:8000/health
   for service in app worker; do
       docker inspect -f '{{.Image}} {{range .Mounts}}{{println .Name .Destination .RW}}{{end}}' "$(purchase_compose ps -q "$service")"
   done
   ```

5. Verify head `0004_claim_drafts`, two healthy containers with identical
   image IDs and the same writable sessions mount, and unchanged legacy counts
   and hashes. Reopen traffic. Future compatible releases use ordinary manual
   deploy. The script runs migrations once before starting both services.
   A normal deploy refuses the first transition from synchronous delivery.

A pull or migration failure stops before replacement. Keep traffic paused on
readiness failure. Check the actual revision and stop the worker before any
restore. The accounts image cannot see accepted jobs or their keys. **Never
send new traffic to that image after cutover.** Roll forward with a compatible
image, or use a previous queue-aware release only if it supports the installed
head and volume. Keep all intent records. Restoring an old database can erase
evidence of later Google writes. Reconcile those writes against the retained
database, files and remote records before allowing a restored worker to run.

## Delivery guarantees and limits

The web process validates the multipart data, numbers nonempty invoices in
reviewed order, writes the uploads, signature, cheque and both signed workbooks
and syncs the files and directories. One PostgreSQL transaction publishes the
receipt, reviewed invoices and items, file hashes and pending work. The profile
snapshot contains the Finance fields. A later account edit cannot change the
documents, contact details or reimbursement total. Monetary inputs use Decimal
and PostgreSQL numeric columns. USD reimbursement uses the actual CAD charge.

UTC acceptance time determines the Toronto report date, filenames, month
folder and Sheets timestamp on every attempt. Purchase dates remain calendar
dates. The worker uploads the cheque, receipts, USD proofs and both workbooks.
The signature stays embedded in the reports. It also stays on the private
volume along with the other frozen files.

PostgreSQL row locks with `SKIP LOCKED` grant three-minute leases. Each progress
commit checks the token and expiry and extends the lease. Network calls run
outside transactions. The worker tries up to six claims with delays of 5, 10,
20, 40 and 80 seconds for transient failures. A crash costs an attempt. Once
the limit is reached, review is required. Monitor the oldest pending job,
expired leases, review count, disk capacity and worker health. A healthy
worker can still be waiting for Google.

A first write needs a complete lookup and a committed intent. The HTTP
transport disables mutation retries and redirects. A unique month reservation
prevents competing jobs from creating the same month twice. The batch folder
uses the reference. A file match needs its exact parent, name and SHA-256.
Sheets receives a RAW append to A through H with the original timestamp, name,
Finance email, address, e-transfer email, team, CAD total and unique folder URL.
Recovery searches H and verifies A through H. It never updates a row or touches
Finance columns beyond H. A row number alone is insufficient after sorting.

An intent lacking an external ID may represent a committed write. Only a unique
verified match completes that step. Missing, incomplete, conflicting or duplicate
results stop delivery. A transport outage during lookup allows bounded read
retries. No automated path issues a second mutation for that intent.

## Operator recovery

Restrict Docker access to trusted operators. There is no web route for these
commands. Use the matching release and the `purchase_compose` function above. Supply a named
operator and ticket number. Keep the output private. Each operation on a known
reference records its actor, time, action and reason in `delivery_audit`.

```sh
ref=replace-with-reference
operator=replace-with-operator
ticket=replace-with-case-number
review_delivery() {
    purchase_compose exec -T app python -m src.delivery_admin "$1" "$ref" --actor "$operator" --reason "$ticket"
}
review_delivery inspect
```

1. Check status, error, attempts and progress. A null external ID marks an
   unresolved intent. Compare the month, reference folder, file hashes and
   Sheets URL with Finance. Check permissions and wait for any in-flight
   request to finish. Never create another batch to repair the first.
2. For an unresolved intent run `review_delivery reconcile`. This performs a read-only
   remote lookup. It records an ID only on an exact match. A refusal leaves
   the batch stopped. Resolve visibility, duplicate or data discrepancies
   with Finance. If absence is certain, quiesce all old writers and have
   Finance supply the exact missing output under its normal controls before
   reconciling again. If evidence is insufficient, leave it stopped.
3. After fixing the cause and resolving every intent, run `review_delivery resume`.
   It resets the retry budget and queues only a reviewed batch. Confirm
   `delivered` with `review_delivery inspect`. No command clears an uncertain intent.

For backups, drain the app and run `purchase_compose stop worker` first. Wait for it to
exit. Keep PostgreSQL and the private volume together. After verification
use `purchase_compose start worker`. Protect backups like the cheque and signature originals.
This release retains accepted files indefinitely. Set a retention policy and
monitor space before rollout.

A failed prepare or rejected insert removes only its own new directory. A
lost commit acknowledgement leaves the files intact. On a verified database
and volume pair, run `purchase_compose exec -T app python -m src.delivery_admin orphans`
to list unreferenced batch UUID directories older than 24 hours. After backup
and review, append `--apply` to repeat the checks and remove eligible directories.
The sweep locks the volume against acceptance, waits for any matching database
commit and ignores symlinks and legacy folders. Never sweep a partial restore.

## Offline rehearsals

- `bash tests/ops/smoke.sh` builds a disposable PostgreSQL project and tests
  migrations, retries, concurrency, commit uncertainty and file survival.
- `bash tests/ops/delivery.sh` uses an internal Docker network and a separate
  stateful HTTP fake. It submits CAD and USD invoices in slots 1 and 3 through
  the real login and CSRF forms, measures confirmation while Google is blocked,
  changes the profile, releases delivery and measures time to remote append.
  The fake drops the acknowledgement. The harness kills the worker, advances
  lease expiry on the disposable database, replaces both containers, and
  replays the request. A second run hides the row until an operator intervenes.
  Both runs check the workbooks, hashes, receipt numbers, row and external IDs.
  The fake code is mounted only by the test overlay.

## Draft and submission interfaces

The [running draft guide](claims.md#interfaces-and-invariants) covers the
current migration, revisions, CSRF and report routes. Keep the owner-scoped
draft UUID as the idempotency key for `accept_submission`. The returned
reference identifies the worker job. Use `accepted_batch`, `submission_status`
and `purchase_report` to read durable receipts and documents.
