"""Isolate tests from the local .env and database before app imports."""

import os
from base64 import b64decode

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core.settings import Settings

Settings.model_config["env_file"] = None
os.environ["ENVIRONMENT"] = "testing"
os.environ["PUBLIC_ORIGIN"] = "https://localhost"
os.environ["GMAIL_OAUTH_JSON"] = ""
os.environ["DRIVE_SERVICE_ACCOUNT_JSON"] = ""
os.environ["DRIVE_OAUTH_JSON"] = ""
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

TINY_PNG_BYTES = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
)
TEST_PASSWORD = "LocalOnly123!"


@pytest.fixture
def site(monkeypatch, tmp_path):
    """Use the app's routes with isolated profiles and submission receipts."""
    from src.db.schema import Base, Member, get_db
    from src.main import create_app
    from src.services import accounts, claim_workflow

    engine = create_engine(f"sqlite:///{tmp_path / 'drafts.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    encoded = accounts.hash_password(TEST_PASSWORD)
    with sessions() as db:
        for member_id in (1, 2):
            db.add(
                Member(
                    id=member_id,
                    name=f"User {member_id}",
                    contact_email=f"user{member_id}@example.com",
                    etransfer_email="personal@example.com",
                    address="123 Main St",
                    team="Software",
                    login_email=f"user{member_id}@example.com",
                    password_hash=encoded,
                    enabled=True,
                    role="member",
                    signature_data=TINY_PNG_BYTES,
                    void_cheque=b"%PDF-test",
                )
            )
        db.commit()
    monkeypatch.setattr(
        claim_workflow.get_settings(), "sessions_root", tmp_path / "private"
    )
    monkeypatch.setattr(claim_workflow, "SessionLocal", sessions)
    app = create_app()
    app.state.limiter.reset()

    def database():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database

    @app.get("/test-login/{member_id}")
    def test_login(request: Request, member_id: int):
        with sessions() as db:
            user = db.get(Member, member_id)
            assert user is not None
            raw_sid, session = accounts.create_session(
                db, user.id, csrf_token="test-csrf"
            )
            db.commit()
            request.session.clear()
            request.session.update(sid=raw_sid, csrf=session.csrf_token)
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
