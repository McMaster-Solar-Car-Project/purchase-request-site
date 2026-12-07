from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware


@dataclass
class FakeUser:
    name: str = "Test User"
    email: str = "user@example.com"
    password: str = "secret"


class DummyDb:
    pass


def test_login_and_logout_manage_authentication_session(monkeypatch) -> None:
    import src.routers.auth as auth_module

    def fake_get_user_by_email(_db: DummyDb, email: str) -> FakeUser | None:
        assert email == "user@example.com"
        return FakeUser()

    monkeypatch.setattr(auth_module, "get_user_by_email", fake_get_user_by_email)
    activity = []
    monkeypatch.setattr(
        auth_module, "log_user_activity", lambda *args: activity.append(args)
    )

    app = FastAPI()
    app.state.limiter = auth_module.limiter
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.include_router(auth_module.router)
    app.dependency_overrides[auth_module.get_db] = lambda: DummyDb()

    @app.get("/session-state")
    def session_state(request: Request) -> dict[str, object]:
        return dict(request.session)

    @app.get("/previous-account")
    def previous_account(request: Request):
        request.session.update(
            authenticated=True,
            user_email="previous@example.com",
            download_info={
                "excel_file": "previous.xlsx",
                "drive_folder_id": "previous",
            },
        )

    client = TestClient(app, follow_redirects=False)
    client.get("/previous-account")
    client.post("/login", data={"email": "user@example.com", "password": "wrong"})
    assert not activity

    response = client.post(
        "/login",
        data={"email": "user@example.com", "password": "secret"},
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/home"
    assert client.get("/session-state").json() == {
        "authenticated": True,
        "user_email": "user@example.com",
    }

    response = client.get("/logout")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert client.get("/session-state").json() == {}
    assert activity == [("Login succeeded", "user@example.com")]
