# Batch 3 verification

This run used the Batch 2 working tree on `codex/protect-files-alembic` as
its starting point. The [delivery runbook](delivery.md) covers cutover,
operator recovery and the Batch 4 handoff. The migration head was
`0003_reimbursements`.

| Check | Local result |
| --- | --- |
| Ruff check with fixes, format and format check | Passed, 80 Python files formatted |
| `uv run ty check src tests` and `uv lock --check` | Passed |
| `uv run pytest tests/unit tests/api` | 168 passed |
| `uv run --frozen --with playwright==1.65.3 python -m pytest tests/browser` | 17 passed in Chrome |
| `bash tests/ops/smoke.sh` | 31 PostgreSQL tests passed, recovery hashes matched after replacement and readiness failed correctly with a missing table |
| `uv run alembic check` | No new upgrade operations |
| `bash tests/ops/delivery.sh` | Both restart scenarios passed on PostgreSQL 16 |
| `bash tests/ops/accounts.sh` | Both local Mailpit browser scenarios passed |
| YAML formatting check and `git diff --check` | Passed |
| `uv run pytest tests/integration -rs` | 3 skipped, Google Drive and Sheets credentials absent and live pipeline disabled |

## Crash measurements

| Sheets lookup after restart | Initial confirmation | Release to remote append | Replay confirmation |
| --- | ---: | ---: | ---: |
| Exact match | 156 ms | 50 ms | 11 ms |
| Inconclusive, then operator verification | 148 ms | 45 ms | 9 ms |

These are individual local measurements with tiny synthetic PDFs. Initial
confirmation includes the multipart POST, real workbook generation and
confirmation GET with delivery blocked. Append timing excludes the outage,
forced crash, container restart and manual review. The harness advanced the
expired lease in the test database to avoid a three-minute wait. Production
Google latency and permissions were outside this rehearsal.

Each run preserved one reference, one reimbursement, one month folder, one
batch folder, six distinct uploads and one row. Both reports retained the
original profile and numbered slots 1 and 3 as receipts 1 and 2. The seventh
local document was the embedded signature source. The hidden row blocked both
reconciliation and resume until the operator could verify it. Finance column
I stayed intact.

The race tests covered simultaneous inserts, competing claims, concurrent
month creation and lease expiry inside a write. Other checks covered partial
uploads, a lost database commit acknowledgement, corrupted local bytes,
month-end, daylight saving and a full 25-invoice form with 1,250 items.

## Files changed since the Batch 2 checkout

### Added (14)

- `docs/batch-3-verification.md`
- `docs/delivery.md`
- `migrations/versions/0003_reimbursements.py`
- `src/core/business_time.py`
- `src/delivery_admin.py`
- `src/services/delivery.py`
- `src/services/finance.py`
- `src/worker.py`
- `tests/ops/conftest.py`
- `tests/ops/crash/check.py`
- `tests/ops/crash/compose.yml`
- `tests/ops/crash/fake.py`
- `tests/ops/delivery.sh`
- `tests/ops/test_delivery.py`

### Updated (39)

- `.github/workflows/docker-build-check.yml`
- `CONTRIBUTING.md`
- `docker-compose.yml`
- `docs/accounts.md`
- `docs/rollout.md`
- `ops/release.sh`
- `pyproject.toml`
- `src/data_processing.py`
- `src/db/models.py`
- `src/db/schema.py`
- `src/google_drive.py`
- `src/google_sheets.py`
- `src/models/submissions.py`
- `src/routers/dashboard.py`
- `src/routers/download.py`
- `src/routers/success.py`
- `src/services/invoice_forms.py`
- `src/services/submission_tracking.py`
- `src/services/submission_workflow.py`
- `src/static/js/dashboard/autosave.js`
- `src/static/js/dashboard/draft-storage.js`
- `src/static/js/dashboard/money.js`
- `src/static/js/dashboard.js`
- `src/static/js/draft-success.js`
- `src/templates/success.html`
- `tests/api/test_auth_login.py`
- `tests/api/test_draft_submissions.py`
- `tests/api/test_submit_all_requests_pipeline.py`
- `tests/browser/test_uploads.py`
- `tests/conftest.py`
- `tests/integration/test_submit_all_requests_live_pipeline.py`
- `tests/ops/failed_delivery.py`
- `tests/ops/smoke.sh`
- `tests/ops/test_migrations.py`
- `tests/unit/test_google_drive_uploads.py`
- `tests/unit/test_google_sheets_retries.py`
- `tests/unit/test_release.py`
- `tests/unit/test_submission_workflow_files.py`
- `uv.lock`
