"""Isolate tests from the local .env and database before app imports."""

import os
import time
from base64 import b64decode
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from firebase_admin import auth
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.core.settings import Settings

Settings.model_config["env_file"] = None
os.environ["ENVIRONMENT"] = "testing"
os.environ["PUBLIC_ORIGIN"] = "https://localhost"
os.environ["FIREBASE_PROJECT_ID"] = "demo-purchase"
os.environ["FIREBASE_API_KEY"] = "local-only"
os.environ["FIREBASE_AUTH_EMULATOR_HOST"] = "firebase:9099"
os.environ["FIREBASE_BROWSER_EMULATOR"] = "http://127.0.0.1:9099"
os.environ["DRIVE_SERVICE_ACCOUNT_JSON"] = ""
os.environ["DRIVE_OAUTH_JSON"] = ""
os.environ["GMAIL_OAUTH_JSON"] = ""
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

TINY_PNG_BYTES = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
)


class FakeFirebase:
    def __init__(self):
        self.tokens = {}
        self.users = {}
        for i in range(1, 6):
            uid = f"purchase:{i}" if i != 5 else "new_5"
            self.users[uid] = SimpleNamespace(
                uid=uid,
                email=f"user{i}@example.com",
                email_verified=True,
                disabled=False,
                tokens_valid_after_timestamp=0,
                custom_claims={"purchase_member": i if i != 5 else "new"},
            )

    def token(self, number=1, **changes):
        token = uuid4().hex
        self.tokens[token] = dict(
            {
                "sub": f"purchase:{number}" if number != 5 else "new_5",
                "auth_time": int(time.time()),
                "email": f"user{number}@example.com",
                "email_verified": True,
                "firebase": {"sign_in_provider": "password"},
            },
            **changes,
        )
        return token

    def verify_id_token(self, token):
        if token not in self.tokens:
            raise auth.InvalidIdTokenError("bad token")
        return self.tokens[token]

    def get_user(self, uid):
        if uid not in self.users:
            raise auth.UserNotFoundError("missing")
        return self.users[uid]

    def revoke_refresh_tokens(self, uid):
        self.tokens = {
            key: claims for key, claims in self.tokens.items() if claims["sub"] != uid
        }


@pytest.fixture
def firebase(monkeypatch):
    from src.services import accounts

    fixture = FakeFirebase()
    monkeypatch.setattr(accounts, "firebase", lambda: fixture)
    return fixture


@pytest.fixture
def site(monkeypatch, tmp_path, firebase):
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
                    firebase_uid=f"purchase:{user_id}",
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
                uid=user.firebase_uid,
                auth_time=int(time.time()),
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
