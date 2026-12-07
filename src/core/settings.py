from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.models.google_auth import GoogleServiceAccountEnv

MAX_ITEMS_PER_FORM = 50
MAX_FORMS = 25
MIN_EXCEL_ITEM_ROWS = 15
EXCEL_ITEM_START_ROW = 9
EXCEL_ITEM_END_ROW = 58
EXCEL_ITEM_ROW_COUNT = EXCEL_ITEM_END_ROW - EXCEL_ITEM_START_ROW + 1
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
        env_ignore_empty=True,
        extra="ignore",
    )

    environment: Literal["testing", "production"] = Field(
        default="testing", alias="ENVIRONMENT"
    )
    sentry_dsn: str | None = Field(default=None, alias="SENTRY_DSN")
    sentry_release: str | None = Field(default=None, alias="SENTRY_RELEASE")
    sentry_traces_sample_rate: float = Field(
        default=0.1,
        alias="SENTRY_TRACES_SAMPLE_RATE",
        ge=0,
        le=1,
    )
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

    google_sheet_id: str = Field(default="", alias="GOOGLE_SHEET_ID")
    google_drive_folder_id: str = Field(
        default="",
        validation_alias=AliasChoices("GOOGLE_DRIVE_FOLDER_ID", "PARENT_FOLDER_ID"),
    )  # gitleaks: allowlist
    google_test_drive_folder_id: str = Field(
        default="",
        alias="GOOGLE_TEST_DRIVE_FOLDER_ID",
    )

    google_settings_project_id: str = Field(
        default="", alias="GOOGLE_SETTINGS__PROJECT_ID"
    )
    google_settings_private_key: str = Field(
        default="", alias="GOOGLE_SETTINGS__PRIVATE_KEY"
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

    @model_validator(mode="after")
    def _require_expected_env_fields(self) -> "Settings":
        always_required_str_fields = (
            "host",
            "google_sheet_id",
            "google_settings_project_id",
            "google_settings_private_key",
            "google_settings_client_email",
            "google_settings_private_key_id",
            "google_settings_client_id",
            "google_settings_client_x509_cert_url",
        )
        drive_folder_field = (
            "google_test_drive_folder_id"
            if self.is_testing
            else "google_drive_folder_id"
        )
        required_str_fields = (*always_required_str_fields, drive_folder_field)
        missing = [
            field_name
            for field_name in required_str_fields
            if not getattr(self, field_name).strip()
        ]
        if missing:
            raise ValueError(
                "Missing required settings values: " + ", ".join(sorted(missing))
            )
        if self.is_production and not self.database_url:
            raise ValueError("Missing required settings values: DATABASE_URL")
        if self.is_production and (
            not self.session_secret
            or len(self.session_secret) < 32
            or self.session_secret == "replace-with-a-long-random-secret"
        ):
            raise ValueError(
                "SESSION_SECRET must be at least 32 characters and must not use "
                "the example value"
            )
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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
