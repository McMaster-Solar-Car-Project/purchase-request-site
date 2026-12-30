"""One disposable database per test, on the loopback smoke server only."""

import os
from uuid import uuid4

import pytest
import sqlalchemy as sa

from src.db.models import normalize_postgres_url


@pytest.fixture
def db(monkeypatch):
    port = os.getenv("TEST_POSTGRES_PORT")
    if not port:
        pytest.skip("Run tests/ops/smoke.sh to start disposable PostgreSQL")
    server = f"postgres://postgres@127.0.0.1:{int(port)}"
    admin = sa.create_engine(
        normalize_postgres_url(f"{server}/postgres"), isolation_level="AUTOCOMMIT"
    )
    name = f"test_{uuid4().hex}"
    with admin.connect() as connection:
        connection.exec_driver_sql(f"CREATE DATABASE {name}")
    url = f"{server}/{name}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("ENVIRONMENT", "production")
    for key in list(os.environ):
        if key.startswith("GOOGLE_"):
            monkeypatch.delenv(key)
    engine = sa.create_engine(normalize_postgres_url(url))
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE {name}")
        admin.dispose()
