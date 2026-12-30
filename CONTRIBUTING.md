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

Copy `.env.example` to `.env` and configure your local services. See
[club accounts and password recovery](docs/accounts.md) for HTTPS, SMTP,
invitations and the irreversible upgrade from Batch 1.

Set `SENTRY_DSN` to send account activity to Sentry. In **Explore → Logs**, filter by
`account_email:"member@example.com"` to see when that account logged in or successfully submitted a purchase request.

### 4. Run the Application

**Important**: Run the application only with Docker. Do not run it with `uvicorn` directly.

For a new installation use a disposable PostgreSQL database and an absolute
container path for `SESSIONS_ROOT`. Follow the [first rollout procedure](docs/rollout.md)
before replacing an existing container. Startup no longer creates tables.

```bash
docker compose --env-file .env build app
docker compose --env-file .env run --rm --no-deps app alembic upgrade head
docker compose --env-file .env up --build
```

The application listens at `http://localhost:8000` by default. Compose also
starts the delivery worker, which can write to the configured destinations.
Use [the isolated crash rehearsal](docs/delivery.md#offline-rehearsals) to
test delivery without Google credentials.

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

The browser tests need Chrome, Docker Compose and PostgreSQL 16 through
Docker. The [draft and history tests](docs/claims.md) build a temporary app
with a loopback port and synthetic accounts. They leave the delivery worker
off and block external browser requests. CSS needs no build step.

```bash
uv run --frozen --with playwright==1.65.3 python -m pytest tests/browser
```

Run `bash tests/ops/smoke.sh` to test migration, adoption and drift rejection
with disposable PostgreSQL 16. It builds the runtime image, forces a synthetic
delivery failure and compares hashes after replacing the app. It cleans up its
own Compose project and volume.

Run `bash tests/ops/delivery.sh` to interrupt a real Compose worker after a
fake Sheets append. It checks automatic recovery and audited operator review.

Run `bash tests/ops/accounts.sh` to exercise invitations, password changes,
cross-device resets and sign-in during an SMTP outage with local Mailpit.

Pushes, PRs and default CI runs leave Google writes disabled. The manual
`run_live_pipeline_test` choice requires a separate `GOOGLE_TEST_SHEET_ID` with a
`Test Responses` tab, `GOOGLE_TEST_DRIVE_FOLDER_ID` and all six service-account
secrets. CI validates the key and reads both destinations before enabling the
single live write test.

Run `uv run pytest tests/integration` with Google settings exported in the shell to check the test destinations. Set `RUN_LIVE_PIPELINE_TEST=1` only when you intend to upload a test batch to Drive and append a test row to Sheets.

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

### Production Environment

- **Platform**: Digital Ocean
- **Deployment**: Manual on main via GitHub Actions. See [rollout, backups and rollback](docs/rollout.md) and the [delivery cutover](docs/delivery.md#upgrade-from-the-accounts-release).
- **Database**: Neon PostgreSQL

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
