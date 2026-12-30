"""Shared Google authentication models."""

from typing import Any, ClassVar

from google.oauth2.credentials import Credentials
from pydantic import BaseModel, ConfigDict, Field

DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"


class GoogleGrant(BaseModel):
    """Keep each service's offline credentials and permissions separate."""

    scopes: ClassVar[tuple[str, ...]]
    model_config = ConfigDict(
        str_strip_whitespace=True, hide_input_in_errors=True, extra="forbid"
    )
    email: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1, repr=False)
    refresh_token: str = Field(min_length=1, repr=False)

    def credentials(self) -> Credentials:
        return Credentials(
            token=None,
            client_id=self.client_id,
            client_secret=self.client_secret,
            refresh_token=self.refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            scopes=list(self.scopes),
        )


class DriveGrant(GoogleGrant):
    scopes = (DRIVE_FILE_SCOPE,)


class GmailGrant(GoogleGrant):
    scopes = (
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/userinfo.email",
        "openid",
    )


class GoogleServiceAccountEnv(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, hide_input_in_errors=True)

    project_id: str = Field(min_length=1)
    private_key: str = Field(min_length=1, repr=False)
    client_email: str = Field(min_length=1)
    private_key_id: str | None = None
    client_id: str | None = None
    client_x509_cert_url: str | None = None

    def to_service_account_info(self) -> dict[str, Any]:
        normalized_private_key = self.private_key.replace("\\n", "\n")
        return {
            "type": "service_account",
            "project_id": self.project_id,
            "private_key_id": self.private_key_id,
            "private_key": normalized_private_key,
            "client_email": self.client_email,
            "client_id": self.client_id,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "client_x509_cert_url": self.client_x509_cert_url,
        }
