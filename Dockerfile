FROM node:24-bookworm-slim AS browser
WORKDIR /build
RUN npm install --no-audit --no-fund --ignore-scripts --no-package-lock firebase@13.5.1 esbuild@0.28.2
COPY src/static/js/auth.js ./
RUN ./node_modules/.bin/esbuild auth.js --bundle --format=esm --minify --outfile=login.js

FROM python:3.13-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9.2 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

FROM python:3.13-slim-bookworm
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY src/ ./src/
COPY --from=browser /build/login.js ./src/static/js/login.js
COPY alembic.ini ./
COPY migrations/ ./migrations/
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--no-access-log"]
