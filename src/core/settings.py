import os
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.core.assets import STATIC_DIRECTORY
from src.models.google_auth import DriveGrant, GmailGrant, GoogleServiceAccountEnv

MAX_ITEMS_PER_FORM = 50
MAX_FORMS = 25
MIN_EXCEL_ITEM_ROWS = 15
EXCEL_ITEM_START_ROW = 9
EXCEL_ITEM_END_ROW = 58
EXPENSE_REPORT_START_ROW = 6
EXPENSE_REPORT_MIN_ROWS = 10
EXPENSE_REPORT_END_ROW = EXPENSE_REPORT_START_ROW + MAX_FORMS - 1


def format_upload_size(size: int) -> str:
    for unit, divisor in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if size >= divisor and size % divisor == 0:
            return f"{size // divisor} {unit}"
    return f"{size:,} byte" if size == 1 else f"{size:,} bytes"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        hide_input_in_errors=True,
        env_ignore_empty=True,
        extra="ignore",
    )

    environment: Literal["testing", "production"] = Field(
        default="testing", alias="ENVIRONMENT"
    )
    sentry_dsn: str | None = Field(default=None, alias="SENTRY_DSN")
    session_secret: str | None = Field(default=None, alias="SESSION_SECRET")
    host: str = Field(default="0.0.0.0", alias="HOST")
    port: int = Field(default=8000, alias="PORT")
    debug: bool = Field(default=False, alias="DEBUG")
    sessions_root: Path = Field(default=Path("sessions"), alias="SESSIONS_ROOT")
    minimum_total_cad_amount: Decimal = Field(
        default=Decimal("100.00"),
        alias="MINIMUM_TOTAL_CAD_AMOUNT",
        ge=0,
        decimal_places=2,
    )
    max_upload_file_bytes: int = Field(
        default=10 * 1024 * 1024,
        alias="MAX_UPLOAD_FILE_BYTES",
        gt=0,
    )
    max_submission_upload_bytes: int = Field(
        default=100 * 1024 * 1024,
        alias="MAX_SUBMISSION_UPLOAD_BYTES",
        gt=0,
    )
    max_signature_upload_bytes: int = Field(
        default=5 * 1024 * 1024,
        alias="MAX_SIGNATURE_UPLOAD_BYTES",
        gt=0,
    )
    max_void_cheque_upload_bytes: int = Field(
        default=10 * 1024 * 1024,
        alias="MAX_VOID_CHEQUE_UPLOAD_BYTES",
        gt=0,
    )
    database_url: str = Field(
        default="",
        alias="DATABASE_URL",
    )

    public_origin: str = Field(default="https://localhost", alias="PUBLIC_ORIGIN")
    firebase_project_id: str = Field(default="", alias="FIREBASE_PROJECT_ID")
    firebase_api_key: str = Field(default="", alias="FIREBASE_API_KEY")
    firebase_browser_emulator: str = Field(
        default="", alias="FIREBASE_BROWSER_EMULATOR"
    )

    def require_firebase(self) -> None:
        # The Admin SDK trusts unsigned tokens whenever this process variable is set.
        host = os.environ.get("FIREBASE_AUTH_EMULATOR_HOST", "")
        if (
            not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.firebase_project_id)
            or not self.firebase_api_key
        ):
            raise ValueError("Set FIREBASE_PROJECT_ID and FIREBASE_API_KEY")
        if self.is_testing:
            if not (
                self.firebase_project_id.startswith("demo-")
                and urlsplit(self.database_url).hostname
                in {None, "postgres", "127.0.0.1", "localhost", "::1"}
                and re.fullmatch(r"(firebase|127[.]0[.]0[.]1|localhost):[0-9]+", host)
                and re.fullmatch(
                    r"http://(127[.]0[.]0[.]1|localhost):[0-9]+",
                    self.firebase_browser_emulator,
                )
            ):
                raise ValueError(
                    "Testing requires a local database, the FIREBASE Auth emulator and a demo project"
                )
        elif (
            host
            or self.firebase_browser_emulator
            or self.firebase_project_id.startswith("demo-")
        ):
            raise ValueError(
                "Production requires FIREBASE credentials and forbids emulators"
            )
        elif self.google_settings_project_id != self.firebase_project_id:
            raise ValueError(
                "GOOGLE_SETTINGS__PROJECT_ID must match FIREBASE_PROJECT_ID"
            )

    google_sheet_id: str = Field(default="", alias="GOOGLE_SHEET_ID")
    google_drive_folder_id: str = Field(
        default="",
        validation_alias=AliasChoices("GOOGLE_DRIVE_FOLDER_ID", "PARENT_FOLDER_ID"),
    )  # gitleaks: allowlist
    google_test_drive_folder_id: str = Field(
        default="",
        alias="GOOGLE_TEST_DRIVE_FOLDER_ID",
    )
    drive_service_account: SecretStr = Field(
        default=SecretStr(""), alias="DRIVE_SERVICE_ACCOUNT_JSON"
    )
    drive_oauth: SecretStr = Field(default=SecretStr(""), alias="DRIVE_OAUTH_JSON")
    gmail_oauth: SecretStr = Field(default=SecretStr(""), alias="GMAIL_OAUTH_JSON")

    google_settings_project_id: str = Field(
        default="", alias="GOOGLE_SETTINGS__PROJECT_ID"
    )
    google_settings_private_key: str = Field(
        default="", alias="GOOGLE_SETTINGS__PRIVATE_KEY", repr=False
    )
    google_settings_client_email: str = Field(
        default="", alias="GOOGLE_SETTINGS__CLIENT_EMAIL"
    )
    google_settings_private_key_id: str = Field(
        default="", alias="GOOGLE_SETTINGS__PRIVATE_KEY_ID"
    )
    google_settings_client_id: str = Field(
        default="", alias="GOOGLE_SETTINGS__CLIENT_ID"
    )
    google_settings_client_x509_cert_url: str = Field(
        default="", alias="GOOGLE_SETTINGS__CLIENT_X509_CERT_URL"
    )

    def prepare_sessions_root(self) -> None:
        """Test creation, writing and removal as the app user."""
        self.sessions_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.sessions_root) as probe:
            probe.write(b"ready")
            probe.flush()

    def require_google_settings(self) -> None:
        """Offline tests can load the app without configuring external services."""
        required_fields = (
            "google_sheet_id",
            "google_settings_project_id",
            "google_settings_private_key",
            "google_settings_client_email",
            "google_settings_private_key_id",
            "google_settings_client_id",
            "google_settings_client_x509_cert_url",
            "google_test_drive_folder_id"
            if self.is_testing
            else "google_drive_folder_id",
        )
        missing = [name for name in required_fields if not getattr(self, name).strip()]
        if missing:
            raise ValueError(
                "Missing required settings values: " + ", ".join(sorted(missing))
            )

    @model_validator(mode="after")
    def _require_expected_env_fields(self) -> "Settings":
        origin = urlsplit(self.public_origin)
        if (
            (
                origin.scheme != "https"
                and not (
                    self.is_testing
                    and origin.scheme == "http"
                    and origin.hostname in {"localhost", "127.0.0.1"}
                )
            )
            or not origin.hostname
            or origin.username is not None
            or origin.path
            or origin.query
            or origin.fragment
            or not self.public_origin.isascii()
            or self.public_origin != f"{origin.scheme}://{origin.netloc}"
            or "\\" in self.public_origin
            or any(c.isspace() for c in self.public_origin)
            or origin.port == 0
        ):
            raise ValueError("PUBLIC_ORIGIN must be an HTTPS origin without a path")
        root = self.sessions_root.resolve()
        if root.is_relative_to(STATIC_DIRECTORY) or STATIC_DIRECTORY.is_relative_to(
            root
        ):
            raise ValueError("SESSIONS_ROOT must be separate from public static files")
        if not self.host.strip():
            raise ValueError("Missing required settings values: host")
        if self.is_production:
            self.require_google_settings()
            if not self.database_url:
                raise ValueError("Missing required settings values: DATABASE_URL")
            if (
                not self.session_secret
                or len(self.session_secret) < 32
                or self.session_secret == "replace-with-a-long-random-secret"
            ):
                raise ValueError(
                    "SESSION_SECRET must be at least 32 characters and must not use "
                    "the example value"
                )
            if self.public_origin == "https://localhost":
                raise ValueError("Set PUBLIC_ORIGIN in production")
        if self.max_submission_upload_bytes < self.max_upload_file_bytes:
            raise ValueError(
                "MAX_SUBMISSION_UPLOAD_BYTES must be at least MAX_UPLOAD_FILE_BYTES"
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_testing(self) -> bool:
        return self.environment == "testing"

    @property
    def sheet_tab_name(self) -> str:
        return "Test Responses" if self.is_testing else "Website Responses"

    @property
    def google_drive_parent_folder_id(self) -> str:
        return (
            self.google_test_drive_folder_id
            if self.is_testing
            else self.google_drive_folder_id
        )

    @property
    def google_service_account_info(self) -> dict[str, Any]:
        credentials_env = GoogleServiceAccountEnv(
            project_id=self.google_settings_project_id,
            private_key=self.google_settings_private_key,
            client_email=self.google_settings_client_email,
            private_key_id=self.google_settings_private_key_id,
            client_id=self.google_settings_client_id,
            client_x509_cert_url=self.google_settings_client_x509_cert_url,
        )
        return credentials_env.to_service_account_info()

    @property
    def gmail_grant(self) -> GmailGrant | None:
        raw = self.gmail_oauth.get_secret_value()
        if not raw:
            return None
        if not self.is_production:
            raise ValueError("GMAIL_OAUTH_JSON is for production only")
        try:
            return GmailGrant.model_validate_json(raw)
        except ValueError:
            raise ValueError("Check GMAIL_OAUTH_JSON") from None

    @property
    def drive_grant(self) -> DriveGrant | None:
        raw = self.drive_oauth.get_secret_value()
        if not raw:
            return None
        if not self.is_production or self.drive_service_account.get_secret_value():
            raise ValueError(
                "DRIVE_OAUTH_JSON requires production and an empty DRIVE_SERVICE_ACCOUNT_JSON"
            )
        try:
            return DriveGrant.model_validate_json(raw)
        except ValueError:
            raise ValueError("Check DRIVE_OAUTH_JSON") from None

    @property
    def drive_service_account_info(self) -> dict[str, Any]:
        override = self.drive_service_account.get_secret_value()
        if not override:
            return self.google_service_account_info
        if not self.is_production:
            raise ValueError("DRIVE_SERVICE_ACCOUNT_JSON is for production only")
        try:
            return GoogleServiceAccountEnv.model_validate_json(
                override
            ).to_service_account_info()
        except ValueError:
            raise ValueError("Check DRIVE_SERVICE_ACCOUNT_JSON") from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
