# Contributing to Purchase Request Site

Thank you for your interest in contributing to the Purchase Request Site! This document provides guidelines and instructions for contributing to this project.

## Table of Contents

- [Code of Conduct](#code-of-conduct)
- [Getting Started](#getting-started)
- [Development Setup](#development-setup)
- [Making Changes](#making-changes)
- [Pull Request Process](#pull-request-process)
- [Code Style and Standards](#code-style-and-standards)
- [Testing](#testing)
- [Deployment](#deployment)

## Code of Conduct

This project is part of the McMaster Solar Car Project. Please be respectful, inclusive, and collaborative in all interactions. We expect all contributors to follow our community guidelines.

## Getting Started with Development

### Prerequisites

- **Operating System**: macOS or WSL (Windows users should use WSL)
- **SystemPackage Manager**: Homebrew (install via [brew.sh](https://brew.sh/))
- **Docker**: Install via [Docker Desktop](https://docs.docker.com/desktop/install/windows-install/) if you are on Windows or [OrbStack](https://orbstack.dev/) if you are on Mac.

### Required Tools

Install the following system dependencies:

```bash
brew install gitleaks lefthook uv ruff git
```

## Development Setup

### 1. Clone the Repository

```bash
# Ideally use SSH, but if you have issues, use HTTPS
git clone git@github.com:McMaster-Solar-Car-Project/purchase-request-site.git
cd purchase-request-site
```

### 2. Environment Setup

```bash
# Create a virtual environment
uv venv

# Activate the virtual environment
source .venv/bin/activate

# Install project dependencies
uv sync

# Install git hooks (required for development)
lefthook install
```

### 3. Environment Variables

Copy `.env.example` to `.env`. Use a disposable PostgreSQL database and a
loopback `PUBLIC_ORIGIN` including the port. Keep `GMAIL_OAUTH_JSON` empty in
testing. The browser suite runs its own Compose project with synthetic members
and captures mail inside the test container.

Set `SENTRY_DSN` to send account activity to Sentry. In **Explore → Logs**, filter by
`account_email:"member@example.com"` to see when that account logged in or successfully submitted a purchase request.
The worker logs retries and `Delivery needs review` with a reference, attempt number
and error class. With a DSN configured, these also appear in Sentry Logs.
The separate Sentry uptime monitor checks `GET {PUBLIC_ORIGIN}/health` over HTTPS
and expects `$.status` to equal `healthy`. Keep its URL in sync with the public
port. The old HTTP listener redirects to sign-in.

### 4. Run the Application

**Important**: Run the application only with Docker. Do not run it with `uvicorn` directly.

With the local database ready, start just the web app.

```bash
docker compose --env-file .env build app
docker compose --env-file .env run --rm --no-deps app alembic upgrade head
docker compose --env-file .env up -d app
```

FastAPI authenticates members with Argon2id and PostgreSQL sessions.
Use HTTPS in production, set `PUBLIC_ORIGIN` to the external origin, and
trust forwarded headers only from the reverse proxy. Disable query-string
logging at the proxy, especially on `/set-password`. Keep Uvicorn access
logging off. Set a stable random `SESSION_SECRET` of at least 32 characters.

Set `GOOGLE_SETTINGS__*` for the service account, enable Sheets and Drive and give the
account edit access to the Finance spreadsheet. For a Shared Drive, grant access
to the destination folder too and leave `DRIVE_OAUTH_JSON` empty.
The worker rejects a nonempty `DRIVE_SERVICE_ACCOUNT_JSON` from the old uploader.
Remove that setting before upgrading.

The app release does not publish Firebase Hosting. The configuration in
`firebase.json` redirects `/` to sign-in when published. Keep the Google verification
file in `hosting/`. Use `https://solar-car-purchase-requests.web.app/about` as the
Google OAuth application homepage and keep `/privacy` as its privacy policy.
If the OAuth homepage still points to `/`, publish `/about` first with the old
`index.html` and no redirects. Switch the OAuth homepage to `/about` and wait
for that change to take effect before publishing the redirect.
To publish the Hosting changes, run
`firebase deploy --only hosting:solar-car-purchase-requests --project solar-car-purchase-requests`.
If the server address changes, update the root redirect in `firebase.json`.

For My Drive, use a Desktop OAuth 2.0 client with the consent screen in production.
Run this once on a trusted computer using the club's Google account.

```bash
uv run python -m ops.authorize_google --service drive --client /private/client.json --project PROJECT_ID \
    --email CLUB_EMAIL --output /private/drive-oauth.json
```

Keep both files outside Git. Set `DRIVE_OAUTH_JSON` to the single-quoted, one-line
output in the worker environment. Clear `DRIVE_SERVICE_ACCOUNT_JSON` (old uploader).
The worker writes month folders directly under `GOOGLE_DRIVE_FOLDER_ID`, for example
`December 2026 / Alex Chen - 2026-12-30`. The name and Toronto date come from
the accepted claim. Same-day names can repeat. Column H links to the exact folder,
and private Drive metadata identifies it on retries.

For an existing destination, enable the Google Picker API and add `--pick-folders`
to the Drive command above. Select the parent and any existing month folders the
worker will use. With `drive.file`, an unselected month can be invisible to the
uploader. Before moving from **Website submissions**, verify access to
**Purchase Requests and Expense Reports** and its existing month folders.
Pause submissions and drain pending deliveries before changing the folder ID
on the host. Recreate both app and worker so they use the same destination.
For revoked access, repeat consent with a fresh output path, replace the
grant, recreate the worker and reconcile unresolved writes before resuming delivery.

To send password links from the club Gmail account, enable the Gmail API and
run a separate consent flow on the club account using the same desktop client.

```bash
uv run python -m ops.authorize_google --service gmail --client /private/client.json \
    --project PROJECT_ID --email CLUB_EMAIL --output /private/gmail-oauth.json
```

Set `GMAIL_OAUTH_JSON` to the single-quoted, one-line output in the production
app environment. The grant allows sending and verifies the sender's address.
Keep mailbox access limited to trusted administrators. Sent mail contains
working links until used or expired. The web app sends through the Gmail API.
Only the worker gets the Drive grant. Existing passwords work during Gmail outages.

### Google API writes

Use `src/services/google_http.py` for Drive, Sheets and Gmail requests.
It uses `google-auth` with `requests` and sets a five-second connect timeout
and a 35-second read timeout. Tokens refresh before a request when needed.

A lost response can mean Google already accepted a write. Keep automatic
retries and redirects off for API writes. The delivery worker checks Drive
and Sheets for an exact match before it continues. Run
`bash tests/ops/delivery.sh` to verify recovery after a lost response.

### Member access

Open **Admin dashboard → Members**. For an existing profile, confirm the
member ID and sign-in address with the club, then choose **Enable and invite**.
For new members, enter up to 50 approved addresses and choose **Send invitations**.
Each new account gets a separate profile. After you submit, the page shows
which addresses it skipped and why. This list disappears on refresh.
Existing profiles stay unchanged.
Only the approved sign-in address receives password links.

Refresh to check whether Gmail accepted the email. Background sends can be
interrupted. Use **Resend invitation** or **Email reset link** if needed.
Members can also choose **Set or reset password**. Invitations last seven
days and resets last 20 minutes. Only the newest link works. Resetting a
password signs out all devices and requires a fresh login. Disabling access
also revokes links and sessions, and preserves claims.

Use **Make admin** for an active member. Keep two officers active for handoff.
For ambiguous or missing addresses, verify identity outside the site first.
Only a trusted operator can change a sign-in address. From the deployment
directory, run `./dc run --rm --no-deps app python -m src.accounts` with one of
these commands.

- `lookup EMAIL` finds candidate IDs by login or Finance contact.
- `set-email ID EMAIL` replaces a sign-in address, clears the password, and
  revokes sessions and links. Enable the account if needed, then use
  `send-link ID` to email a new invitation.
- `enable ID` and `disable ID` change access. `invite-new EMAIL` creates a new
  profile. `make-admin EMAIL` bootstraps an officer at an existing login.

### Member profiles and claims

A member signs in with `login_email`. Finance receives `contact_email` and
`etransfer_email` from the reviewed profile. A claim contains receipts, each
with its own `line_items`. Use `/claims` for the member’s history.

SQLAlchemy maps the member, claim and receipt models to the original database
names. The editor, stored drafts and retry hashes use the same field names.

### Drafts and claim amounts

Read the member's draft with `GET /api/drafts/current`. Save the full ordered
list of receipts and line items with `PUT /api/drafts/{id}` and a JSON body of
`{"receipts": [...]}`. Use a new draft UUID and `If-Match: 0` for the first
save. After that, send the saved revision in `If-Match`. Use `DELETE` on the
same URL to discard the draft.

Upload or remove individual files with `PUT` or `DELETE` at
`/api/drafts/{id}/receipts/{receipt_id}/attachments/{kind}`. The server keeps
attachments with their receipt IDs across edits and drops them when the
receipt is removed. Only uploads use multipart requests.

Send a fresh UUID in `Idempotency-Key` for each `PUT` or `DELETE`. Keep the
same key, revision and body when retrying a lost reply. The server remembers
the latest write on each draft. The browser can confirm a save by checking
`last_operation_id` on the next revision without resending the upload.
If another edit won, keep the tab open and check the saved version before
discarding any unsaved text.

Use `validated_claim` in `src/models/drafts.py` for review and submission.
It preserves the draft order and uses the same calculations as the preview.
Submit the reviewed revision and token to `/api/drafts/{id}/submit`. Repeating
that request returns the original reference.

Keep full decimal precision through item totals, discounts, tax and shipping.
For USD receipts, use the actual CAD charge and keep the original charge for
the exchange rate. Round each receipt's final CAD amount to cents, half up
(`100.00499999` becomes `100.00` and `100.005` becomes `100.01`). Sum those
amounts for the claim minimum, review, stored total and Finance outputs.
Change `REVIEW_POLICY` when the calculation changes so saved drafts require
a fresh review.

## Making Changes

### 1. Create a Feature Branch

```bash
# Ensure you're on the main branch and it's up to date
git checkout main
git pull upstream main

# Create a new feature branch
git checkout -b feature/your-feature-name
# or
git checkout -b fix/issue-description
```

### 2. Make Your Changes

- Write clean, readable code
- Follow the existing code style and patterns
- Add comments for complex logic
- Update documentation if necessary

### 3. Test your changes

The unit and API tests use SQLite and mock Google services. You can run them without Docker, a local `.env` file or credentials.

```bash
uv run pytest tests/unit tests/api
```

The browser and operations tests use Chrome, Docker Compose, disposable PostgreSQL and synthetic data.

```bash
uv run --frozen --with playwright==1.65.3 python -m pytest tests/browser
bash tests/ops/smoke.sh     # Migrations, concurrency and file persistence
bash tests/ops/delivery.sh  # Worker crash and recovery with fake Google services
```

CI writes to Google only when a manual run selects `run_live_pipeline_test`.
Configure separate `GOOGLE_TEST_SHEET_ID` (tab `Test Responses`), `GOOGLE_TEST_DRIVE_FOLDER_ID`
and service account secrets. Keep `RUN_LIVE_PIPELINE_TEST` off for offline tests.

### 4. Commit Your Changes

```bash
# Stage your changes
git add .

# Commit with a descriptive message
git commit -m "Add: brief description of your changes"
```

**Commit Message Guidelines:**
- Use the format: `Name/Description`
- Keep descriptions concise but descriptive seperated with dashes

## Pull Request Process

### 1. Push Your Changes

```bash
# Push your feature branch to your fork
git push origin feature/your-feature-name
```

### 2. Create a Pull Request

1. Go to the [GitHub repository](https://github.com/McMaster-Solar-Car-Project/purchase-request-site)
2. Click "New Pull Request"
3. Select your feature branch
4. Fill out the PR template with:
   - Description of changes
   - Link to the Github Issue
   - Screenshots (if applicable)


## Code Style and Standards

### Python Code Style

This project uses **Ruff** for linting and formatting. The configuration is defined in `pyproject.toml`.

**Running Linting:**
```bash
# Check for issues
uv run ruff check

# Auto-fix issues
uv run ruff check --fix

# Format code
uv run ruff format
```

### Git Hooks

The project uses Lefthook for git hooks. These run automatically on commit:

- **Pre-commit hooks:**
  - Prevents direct commits to main branch
  - Runs Ruff linting and formatting
  - Scans for secrets with Gitleaks


## Deployment

**First local login release only.** Merging the PR does not deploy the app.
Migration `0008_local_auth` removes Firebase IDs, retires old sessions and
disables all existing logins until an officer approves them again.
It keeps member IDs, documents, drafts and claims. It clears ambiguous duplicate
login addresses and removes legacy admin privileges. It sends no emails.

1. Pause writes, drain deliveries and verify a restorable Neon backup and a
   matching private file backup. Keep the old release for rollback.
2. Confirm the first officer's sign-in address, `PUBLIC_ORIGIN` and the app's
   Gmail grant. The release script checks configuration without sending a
   test email. Set
   `LOCAL_AUTH_CUTOVER=0008_local_auth` in the droplet's private `.env`
   for this release. Run the manual workflow below, then remove this setting.
3. Use `lookup` to confirm the first officer's existing ID. Correct the login
   with `set-email` if needed. Run `make-admin EMAIL` to send the activation
   link. Test sign-in, reset and claim ownership before reopening. Approve
   returning members from the dashboard. No Firebase passwords transfer.
4. If activation fails after the migration commits, keep writes paused.
   Restoring the old image requires restoring the matching database backup.
   Retain the old Firebase configuration until the rollback window closes.
   Publish the updated privacy page separately when switching sign-in.

Migration `0010_draft_fields` updates active drafts to use `line_items` and
`receipt_id`. Members with the editor open must reload and review their drafts
again. Saved details and files stay in place. Submitted claims and pending
deliveries are unchanged. The previous worker cannot read the new email fields.
Alembic blocks a manual downgrade while claims using those fields await delivery.

Run **Build and Deploy to Production** manually from `main`. Use `prepare_only`
to pull the exact image and validate Compose while the site stays online.
A full release checks the credential configuration, private storage and
database cutover requirements while both services are still running. It then
stops the app and worker to fit the droplet's memory limit, runs Alembic once
and waits for both services to become healthy. Back up Neon before schema changes.

The droplet keeps `.env`, `runtime.yml` and `tls.yml` in
`/home/raj/purchase-firebase`. Run `./dc ps` there to check the site.
To undo the most recent deployment, run `bash RELEASE/ops/release.sh rollback`
from that directory using the release path in the Actions log. The previous
image must still be present and match the database revision. If the revision
changed, use a compatible build or restore the corresponding backup.

When moving servers, update the Actions host, SSH credentials and the verified
public host key in `ops/production_known_hosts`.

## Opening GitHub Issues

### Bug Reports

You can open bug reports autonomously. When creating a bug report, please include:

- **Clear description** of the bug
- **Steps to reproduce** the issue
- **Expected behavior** vs actual behavior
- **Screenshots** (especially for UI bugs or when the bug is hard to replicate)
- **Environment details** (browser, OS, etc.)

**Template for bug reports:**
```
**Bug Description:**
[Clear description of what's wrong]

**Steps to Reproduce:**
1. Go to...
2. Click on...
3. See error...

**Expected Behavior:**
[What should happen]

**Actual Behavior:**
[What actually happens]

**Screenshots:**
[If applicable]

```

### Feature Requests and Suggestions

For new features or suggestions:

1. **Discuss first**: Bring up the idea in team chat or during meetings
2. **Get team feedback**: Ensure it's a good idea worth exploring
3. **Open formal issue**: Once approved, create a GitHub issue to formalize the request

**Template for feature requests:**
```
**Feature Description:**
[Clear description of the proposed feature]

**Problem it solves:**
[What problem does this address?]

**Proposed solution:**
[How should this be implemented?]

**Additional context:**
[Any other relevant information]
```

## Getting Help

- **Issues**: Use GitHub Issues for bug reports and feature requests
- **Discussions**: Use GitHub Discussions for questions and general discussion
- **Contact**: Reach out to Raj for environment variables or urgent issues

## License

This project is part of the McMaster Solar Car Project. Please ensure you have the appropriate permissions before contributing or just yolo the code and submit a pull request.

---
