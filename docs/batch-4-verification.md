# Batch 4 verification

I compared the finished files with the Batch 3 working tree on
`codex/protect-files-alembic`. That checkout included uncommitted work from
the earlier batches. The manifest below excludes those earlier changes.
See [running drafts and history](claims.md) for the routes, rollout,
rollback and cleanup procedures.

## Local checks

All data was synthetic. The browser and operations tests used disposable
Compose projects. Worker tests used a stateful HTTP fake and mail went to
local Mailpit. No Google, production, push or deployment operations ran.

| Command | Result |
| --- | --- |
| `uv run ruff check --fix`, `uv run ruff format`, then both checks without changes | Passed, no formatting changes remaining |
| `uv run ty check src tests` | Passed |
| `uv run pytest tests/unit tests/api` | 179 passed |
| `uv run --frozen --with playwright==1.65.3 python -m pytest tests/browser` | 5 passed on both final runs |
| `bash tests/ops/smoke.sh` | 35 PostgreSQL tests passed. File checksums survived app replacement and a mount path change. A missing table failed readiness. |
| `bash tests/ops/accounts.sh` | Both HTTPS Chrome scenarios passed. The harness selects lifecycle and SMTP outage in separate runs. |
| `bash tests/ops/delivery.sh` | Both worker crash scenarios passed. |
| `uv run alembic current` and `uv run alembic check` | Head `0004_claim_drafts`. No schema changes detected. |
| `uv lock --check` and `git diff --check` | Passed. No dependency or lockfile change for Batch 4. |
| `uv run pytest tests/integration -rs` | Three intentional skips. Drive and Sheets credentials were absent and live submission was disabled. |

## What the tests cover

- Chrome used separate signed-in contexts and a 390 × 844 touch viewport.
  A $35.005 purchase rounded to $35.01, leaving $64.99. A second device
  retrieved the receipt, kept a phone edit while applying a laptop edit
  and added a USD purchase charged at $145.25 CAD. The first claim totaled
  $180.26. After signing back in and submitting a second claim, the member
  downloaded the first workbook. Both vendor cells, sheet order and CAD
  charge matched. A different signed-in account could neither read the
  attachment or workbook nor discard the draft.
- Browser scenarios cover keyboard focus and errors, invalid and interrupted
  uploads, replacement and removal, failed saves, session expiry, discard,
  unavailable IndexedDB, currency switching and eight-place precision.
  A lost import response and a deliberately mismatched verification download
  both preserved local files. The retry verified the server copy and cleared
  only the matching account. A lost submission
  response followed by confirmation produced one history row.
- API tests exercise CSRF, ownership, profile and document changes, receipt
  and item limits, the configured minimum, status checks, file corruption,
  safe cleanup, Toronto dates and pending or unavailable reports.
- PostgreSQL tests cover fresh and legacy upgrades, drift rejection,
  password migration, simultaneous reset attempts and a populated Batch 3
  queue upgraded twice. Concurrent editors yielded one save and one conflict.
  An edit during report generation stopped acceptance. Concurrent submissions
  of the same review returned one reference and left one batch directory.
- The crash test blocked delivery, accepted purchases in slots 1 and 3,
  lost the Sheets acknowledgement, killed the worker and replaced both
  containers. The retry found one reimbursement, one month, one batch
  folder, six uploads, one row, nine external IDs and two signed workbooks.
  Receipts were numbered 1 and 2. Inconclusive lookup halted writes and
  refused resume until the operator reconciled the visible row.

| Fake lookup | Confirmation including GET with delivery blocked | Time from releasing delivery to Sheets append | Confirmation on replay |
| --- | ---: | ---: | ---: |
| Exact match | 0.293 s | 0.061 s | 0.020 s |
| Inconclusive | 0.401 s | 0.310 s | 0.021 s |

These are local observations. Production latency, real mobile camera pickers
and live delivery were outside this rehearsal.

## Batch 4 files

### Added

- `docs/batch-4-verification.md`
- `docs/claims.md`
- `migrations/versions/0004_claim_drafts.py`
- `src/models/drafts.py`
- `src/routers/drafts.py`
- `src/services/draft_files.py`
- `src/services/drafts.py`
- `src/static/css/styles/claims.css`
- `src/static/js/dashboard/api.js`
- `src/static/js/dashboard/forms.js`
- `src/static/js/dashboard/import.js`
- `src/templates/history.html`
- `tests/api/test_claims.py`
- `tests/browser/test_claims.py`

### Updated

- `CONTRIBUTING.md`
- `docs/accounts.md`
- `docs/delivery.md`
- `docs/rollout.md`
- `src/db/models.py`
- `src/db/schema.py`
- `src/main.py`
- `src/routers/dashboard.py`
- `src/routers/download.py`
- `src/routers/success.py`
- `src/routers/utils.py`
- `src/services/invoice_forms.py`
- `src/services/submission_tracking.py`
- `src/services/submission_workflow.py`
- `src/static/css/styles/dashboard-forms.css`
- `src/static/css/styles/foundation.css`
- `src/static/css/styles/motion-responsive.css`
- `src/static/css/styles.css`
- `src/static/js/dashboard/autosave.js`
- `src/static/js/dashboard/draft-storage.js`
- `src/static/js/dashboard.js`
- `src/static/js/draft-success.js`
- `src/templates/_invoice_form.html`
- `src/templates/dashboard.html`
- `src/templates/main_menu.html`
- `src/templates/success.html`
- `tests/api/test_submit_all_requests_pipeline.py`
- `tests/browser/test_uploads.py`
- `tests/ops/account_browser.py`
- `tests/ops/test_delivery.py`
- `tests/ops/test_migrations.py`

### Removed

- `src/static/js/dashboard/form-ui.js`
- `src/static/js/dashboard/money.js`
- `src/static/js/dashboard/uploads.js`
- `src/static/js/dashboard/validation.js`
