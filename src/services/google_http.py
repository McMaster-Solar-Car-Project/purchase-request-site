"""Authenticated Google REST calls shared by Finance, Gmail and local consent."""

from google.auth.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession, Request
from requests import HTTPError, Response, Session

DRIVE = "https://www.googleapis.com/drive/v3"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"


class GoogleSession(AuthorizedSession):
    def __init__(self, credentials: Credentials) -> None:
        # Token refreshes use a separate session with its own proxy and .netrc settings.
        self._refresh_session = Session()
        self._refresh_session.trust_env = False
        # Refresh expired tokens before sending. Never replay a write on a 401.
        super().__init__(
            credentials,
            auth_request=Request(self._refresh_session),
            max_refresh_attempts=0,
        )
        self.trust_env = False

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._refresh_session.close()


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
