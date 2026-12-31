"""Authenticated Google REST calls shared by Finance, Gmail and local consent."""

from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession
from requests import HTTPError, Response

DRIVE = "https://www.googleapis.com/drive/v3"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"


def google_session(credentials: Credentials) -> AuthorizedSession:
    # Refresh expired tokens before sending. Never replay a write on a 401.
    session = AuthorizedSession(credentials, max_refresh_attempts=0)
    session.trust_env = False
    return session


def request(session: AuthorizedSession, method: str, url: str, **kwargs) -> Response:
    response = session.request(
        method, url, timeout=(5, 35), allow_redirects=False, **kwargs
    )
    # A redirect or partial upload (308) is not a write acknowledgement.
    if response.status_code not in (200, 201):
        raise HTTPError(
            f"Google {method} returned {response.status_code}", response=response
        )
    return response


def drive_email(session: AuthorizedSession) -> str:
    info = request(
        session, "GET", f"{DRIVE}/about", params={"fields": "user(emailAddress)"}
    ).json()
    return info.get("user", {}).get("emailAddress", "")
