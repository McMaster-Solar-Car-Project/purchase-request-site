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

Copy `.env.example` to `.env`. Use Clerk development keys, a disposable database and synthetic member data. Set
`PUBLIC_ORIGIN` to the exact address you open, such as `http://localhost:8000`.
The [operations guide](docs/rollout.md#member-access) covers Clerk invitations,
member approval and the irreversible credential migration. You can run all offline
tests without Clerk credentials.

For development you can keep the two Clerk keys in a private, ignored
`.env.clerk.local` file. Pass `--env-file .env --env-file .env.clerk.local` to Compose
after checking that `.env` points only to a disposable local database and test
destinations. Never mix development Clerk keys with real member records.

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

Open `http://localhost:8000`. The worker can write to Google. Use the offline tests below for isolated development.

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
They verify signed test sessions with Clerk’s Python SDK. The simulated Clerk widget,
signing keys and test routes live only in the test harness. The production image
contains none of them.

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

### Production Environment

- **Platform**: Digital Ocean
- **Deployment**: Manual on main via GitHub Actions. See [rollout, backups and rollback](docs/rollout.md).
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
