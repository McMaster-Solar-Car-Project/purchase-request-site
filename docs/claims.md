# Running drafts and claim history

## For members

Open **Dashboard** and choose **Add receipt**. Attach a PDF, JPEG, PNG or GIF.
You can leave other fields unfinished. Wait for **Saved to your account**
before closing the page or continuing on another device. Sign in to the same
account and open Dashboard there. Each member has one active draft.

The running total includes purchases with a calculable amount, even if
evidence is missing. A receipt marked incomplete needs attention before
review. Enter a USD purchase in USD, attach proof of payment and enter the
actual CAD charge from your statement. Switching to CAD keeps the proof in
the draft until you remove it. It counts towards the upload limit but stays
out of the CAD submission.

- Use **Done** to find the first field that needs attention. Enter or Space
  opens a receipt from its summary. **Review claim** becomes available when
  every receipt is complete and the configured minimum is met.
- If a save fails, keep the tab open and retry. If prompted, sign back in
  to the same account in a new tab first. Unsaved edits and selected uploads
  exist only in memory. Closing the tab or losing the device can lose them.
- If another device saved first, compare the displayed values. **Apply my
  edits** carries just your changed fields into the newer version. **Use
  saved version** drops your unsaved edits after confirmation. If a receipt
  was deleted, copy any text you need before accepting the saved version.
  For an upload conflict, check which file was saved before replacing it.
- **Discard draft** closes the entire current draft on all devices. A closed
  draft cannot be reopened. Submitted claims stay in history.
- Review the purchases, attachments, contact and transfer details. After
  submitting, keep the reference. If the response was lost, use **Confirm
  submission** in the same tab or check **Claim history** before starting
  another claim. Contact Finance with the reference for any uncertain result.

**Claim history** lists accepted reimbursements from the delivery queue
release onward, newest first. It shows the Toronto acceptance date, CAD total
and [delivery state](delivery.md). Only Finance handles approvals and
payments. A signed purchase request can be ready before Google delivery.
A pending report can be checked later. For an unavailable report, give
Finance the reference. Older submission records without a verified workbook
and owner mapping remain in the duplicate ledger and cannot be reconstructed
from spreadsheet entries.

## Importing a browser draft

Use the same site origin, browser profile and member account that saved the
original draft. Close older tabs. Choose **Import from this device**. If
another draft exists, finish it first or explicitly discard it. Signing in
on another device cannot transfer the browser copy by itself.

The site checks the original submission ID before offering import and again
on the server. Only `not_submitted` and `rejected` may proceed. Stop for
Finance review on an unresolved result. An accepted submission cannot be
imported. The browser keeps the original if the format is unknown, a file
is missing, the connection fails or verification differs. Retry from that
browser. The same manifest can recover the original import while its first
revision is intact. If the server draft has since changed, compare the two
copies before taking further action. Never clear browser storage as a repair.

## Interfaces and invariants

Alembic head **`0004_claim_drafts`** adds `claim_drafts` after
`0003_reimbursements`. A partial unique index permits one active document
per member. Invoice and item arrays hold incomplete field values as text,
in reviewed order, with stable UUIDs. Python computes Decimal totals using
the submission models and shared amount checks. The existing limits of
25 invoices, 50 items per invoice and the configured upload budgets apply.

All routes require a verified member. Ownership comes from `Principal.id`.
Use `GET /api/drafts/current` for the current snapshot, owner and CSRF value.
Send `X-CSRF-Token` on every mutation and `If-Match: "N"` with the saved
integer revision for an existing draft. Missing revisions return 428.
Stale writes return 409. Fetch the latest state and ask the member to resolve
the change. A successful edit returns the new snapshot and invalidates review.

| Route under `/api/drafts` | Operation |
| --- | --- |
| `POST` at the root | Create a `NewDraft` with a new UUID and optional purchases. |
| `POST /import` | Send a multipart `manifest` matching `ImportDraft` plus each `file` in manifest order. The original UUID is retained. |
| `DELETE /{draft}` | Explicit discard. |
| `POST /{draft}/invoices` | Add a `Purchase`. |
| `PUT` or `DELETE /{draft}/invoices/{invoice}` | Replace the purchase with its items, or remove it and its files. |
| `POST …/items`, `PUT` or `DELETE …/items/{item}` | Add, update or remove a row. Keep at least one row. |
| `PUT` or `DELETE …/attachments/{receipt|proof}` | Upload a multipart `file`, `size` and hex `sha256`, or remove the pointer. |
| `GET /{draft}/files/{file}` | Download an active attachment after ownership and integrity checks. |
| `POST /{draft}/review` | Validate the numbered forms and evidence. Return the review snapshot and token. |
| `POST /{draft}/submit` | Send JSON with the `token` from review. Retry with the same draft, revision and token. |

See [request models](../src/models/drafts.py) and [routes](../src/routers/drafts.py).
Replacements use fresh private names. The browser compares the imported
values and hashes the retrieved attachments before clearing the exact
IndexedDB revision. The submission service rechecks the draft, member,
profile, document versions and minimum while publishing the Batch 3 receipt.
The draft UUID doubles as the owner-scoped idempotency key. The transaction
closes the draft and publishes the pending job together. No worker changes
are needed.

`GET /submissions` paginates 20 records at a time. The download route
`GET /submissions/{reference}/report` resolves the signed purchase workbook
by owner and reimbursement reference. The older
`/download-excel?submission_id={draft}` accepts the original draft UUID.
Neither takes a storage path. A missing or foreign claim returns 404.
A queued claim without a report record returns 202. A missing or corrupt
file returns 503. Staff workbooks and banking attachments have no history link.

## Retention and cleanup

Active drafts have no automatic expiry. Submission and discard clear the
draft payload but keep a small closed record for replay protection. Accepted
files are independent immutable copies under `batch-*`. Retain those and
legacy recovery files according to the club's records policy. Monitor free
space for drafts, abandoned uploads, accepted copies and backups.

Before cleanup, verify the database and private volume belong together and
take a [paired backup](rollout.md#back-up-and-restore). Use a quiet window
because the sweep takes the volume lock. From the original project directory
use the matching release and the `purchase_compose` function below.

```sh
purchase_compose exec -T app python -m src.services.draft_files
# Review the eligible count and the backup before applying.
purchase_compose exec -T app python -m src.services.draft_files --apply
purchase_compose exec -T app python -m src.services.draft_files
```

Only unreferenced, regular UUID upload files in recognized draft directories
with modification times older than 24 hours qualify. The age is measured
from the file write, so removing an old attachment can make it eligible
immediately. The command checks references again, waits for pending commits,
ignores symlinks and removes empty draft directories when applying. Never
run it against a partial restore. Accepted batch orphans have a
[separate procedure](delivery.md#operator-recovery).

## Release checklist

1. Rehearse [offline checks](batch-4-verification.md). Confirm the retention
   policy, backup location, space alerts and who handles unresolved imports
   and delivery reviews. Keep a stable HTTPS origin for browser migration.
   Ensure the proxy accepts the configured total plus multipart overhead.
2. For sites older than Batch 3, use the applicable [first rollout](rollout.md),
   [account cutover](accounts.md) or [delivery cutover](delivery.md) procedure
   with this release and continue at step 4. For a Batch 3 site, use the
   manual workflow with **prepare_only**. Verify the pulled digest and
   Compose revision. Retain the previous release.
3. Pause writes, finish active requests, stop the worker and back up PostgreSQL
   and the volume together. Keep the same Compose project and mount. Run
   the prepared cutover once from the original project directory.

   ```sh
   set -eu
   release=/absolute/path/printed/by/prepare
   purchase_compose() { docker compose --project-directory "$PWD" --env-file .env -f "$release/docker-compose.yml" "$@"; }
   purchase_compose stop worker
   # Complete and verify the paired backup here.
   bash "$release/ops/release.sh" cutover
   purchase_compose exec -T app alembic current
   purchase_compose ps app worker
   curl -fsS http://127.0.0.1:8000/health
   ```

4. Confirm `0004_claim_drafts`, healthy services on the same image and private
   volume, unchanged accepted claims and matching backup counts and hashes.
   Check sign-in, the draft page and an authorized historical report. Reopen
   traffic and monitor failed saves, storage and delivery reviews.
5. On failure keep writes paused. If the database is unchanged, restart the
   previous compatible services. After migration, roll forward with an image
   supporting this head. The Batch 3 image checks its exact head. Downgrade
   would destroy drafts and is disabled. A paired restore requires a stopped
   worker and reconciliation of any later external writes before resumption.
