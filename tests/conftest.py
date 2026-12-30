"""Isolate tests from the local .env and database before app imports."""

import os
from base64 import b64decode

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core.settings import Settings
from tests.ops.clerk_stub import FakeClerk

Settings.model_config["env_file"] = None
os.environ["ENVIRONMENT"] = "testing"
os.environ["PUBLIC_ORIGIN"] = "https://localhost"
os.environ["CLERK_PUBLISHABLE_KEY"] = "pk_test_dGVzdC5jbGVyay5pbnZhbGlkJA"
os.environ["CLERK_SECRET_KEY"] = "sk_test_fixture"
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

TINY_PNG_BYTES = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
)


@pytest.fixture
def clerk(monkeypatch):
    from src.services import accounts

    fixture = FakeClerk()
    monkeypatch.setattr(accounts, "clerk", lambda: fixture)
    return fixture


@pytest.fixture
def site(monkeypatch, tmp_path, clerk):
    """Use the app's routes with isolated profiles and submission receipts."""
    from src.db.schema import Base, User, get_db
    from src.main import create_app
    from src.services import submission_workflow

    engine = create_engine(f"sqlite:///{tmp_path / 'drafts.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        for user_id in (1, 2):
            db.add(
                User(
                    id=user_id,
                    name=f"User {user_id}",
                    email=f"user{user_id}@example.com",
                    personal_email="personal@example.com",
                    address="123 Main St",
                    team="Software",
                    login_email=f"user{user_id}@example.com",
                    clerk_user_id=f"user_{user_id}",
                    enabled=True,
                    signature_data=TINY_PNG_BYTES,
                    void_cheque=b"%PDF-test",
                )
            )
        db.commit()
    monkeypatch.setattr(
        submission_workflow.get_settings(), "sessions_root", tmp_path / "private"
    )
    monkeypatch.setattr(submission_workflow, "SessionLocal", sessions)
    app = create_app()
    app.state.limiter.reset()

    def database():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database

    @app.get("/test-login/{user_id}")
    def test_login(request: Request, user_id: int):
        with sessions() as db:
            user = db.get(User, user_id)
            assert user is not None
            request.session.clear()
            request.session.update(
                user_id=user.id,
                version=user.session_version,
                clerk_session=f"sess_{user.id}_test",
                csrf="test-csrf",
            )
        return {"ok": True}

    # Skip the server lifespan, which connects to the configured services.
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    try:
        yield client, sessions
    finally:
        client.close()
        engine.dispose()


@pytest.fixture
def signed_in_client(site):
    client, _ = site
    client.get("/test-login/1")
    return client
