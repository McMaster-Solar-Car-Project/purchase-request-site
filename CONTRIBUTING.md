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

Copy `.env.example` to `.env`. For local work, use a disposable PostgreSQL database
and the Firebase Auth emulator. Keep the emulator on loopback. Its tokens are unsigned.
Set `PUBLIC_ORIGIN` to the browser origin, including the port.

Set `SENTRY_DSN` to send account activity to Sentry. In **Explore → Logs**, filter by
`account_email:"member@example.com"` to see when that account logged in or successfully submitted a purchase request.
The worker logs retries and `Delivery needs review` with a reference, attempt number
and error class. With a DSN configured, these also appear in Sentry Logs.
The separate Sentry uptime monitor checks `GET {PUBLIC_ORIGIN}/health` over HTTPS
and expects `$.status` to equal `healthy`. Keep its URL in sync with the public
port. The old HTTP listener redirects to sign-in.

### 4. Run the Application

**Important**: Run the application only with Docker. Do not run it with `uvicorn` directly.

With local settings, start the web app and emulator without the delivery worker.

```bash
docker compose --env-file .env -f docker-compose.yml -f tests/ops/firebase.yml build app firebase
docker compose --env-file .env run --rm --no-deps app alembic upgrade head
docker compose --env-file .env -f docker-compose.yml -f tests/ops/firebase.yml up -d firebase app
```

For production, enable Firebase email/password, disable end-user account creation and
deletion, and enable email enumeration protection. Use the matching web API key and
set `GOOGLE_SETTINGS__*` from one service account in the Firebase project. Clear
both emulator variables. Serve the site over HTTPS and trust only your reverse proxy.

Grant Firebase Authentication Admin, enable Sheets and Drive, and give the service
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
working reset links until used or expired. Firebase still generates and
redeems the links. The app limits requests per address and IP in memory.
It sends in the background and logs Gmail acceptance or the failure stage.
An interrupted send needs a new request. Clear the setting and recreate the
app to switch back to Firebase delivery. Local tests use the emulator.

### Adding a member

1. In Firebase Console, open **Authentication → Users → Add user**. Enter the
   approved email and generate a unique random password. Don't share it.
2. Ask the member to enter that email on the site, choose **Set or reset
   password**, follow the email link and sign in.
3. The first verified sign-in creates a blank Neon profile linked to the Firebase
   UID. The member can then choose **Complete profile**. Disable access in
   Firebase when someone leaves. Recreating a login won't recover old claims.

Use a dedicated Firebase project for the site. The app checks that public signup
is disabled before accepting a password-only account without a grant. Firebase
user records don't identify who created the account. If signup was ever open,
review those accounts first. Keep imported members' `purchase:<id>` UIDs and
matching `purchase_member` claims intact. They link verified logins to the
original Neon profiles.

The operator CLI (`uv run python -m src.accounts`) still supports `lookup EMAIL`,
`disable ID` and `enable ID` from a trusted environment. To resume an interrupted
CLI invitation, repeat `invite-new EMAIL` with the same address.

### Reimbursement amounts

Keep full decimal precision through item totals, discounts, tax and shipping.
For USD receipts, use the actual CAD charge and keep the original charge for
the exchange rate. Round each receipt's final CAD amount to cents, half up
(`100.00499999` becomes `100.00` and `100.005` becomes `100.01`). Sum those
amounts for the submission minimum, review, stored total and Finance outputs.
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

Run **Build and Deploy to Production** manually from `main`. Use `prepare_only`
to pull the exact image and validate Compose while the site stays online.
A full release briefly stops the app and worker to fit the droplet's memory
limit. It checks credentials locally, runs Alembic once and waits for both
services to become healthy. Back up Neon before schema changes.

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
