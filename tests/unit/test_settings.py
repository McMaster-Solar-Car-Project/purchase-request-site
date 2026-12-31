from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from google.auth.credentials import AnonymousCredentials
from pydantic import ValidationError

from src.core.settings import Settings
from src.services import finance


def _settings(environment: str = "testing", **overrides: object) -> Settings:
    values: dict[str, object] = {
        "ENVIRONMENT": environment,
        "PUBLIC_ORIGIN": "https://claims.example.org",
        "DATABASE_URL": "postgresql://user:password@database.example/app",
        "GOOGLE_SHEET_ID": "sheet-id",
        "GOOGLE_DRIVE_FOLDER_ID": "production-folder-id",
        "GOOGLE_TEST_DRIVE_FOLDER_ID": "test-folder-id",
        "GOOGLE_SETTINGS__PROJECT_ID": "club-purchase",
        "GOOGLE_SETTINGS__PRIVATE_KEY": "private-key",
        "GOOGLE_SETTINGS__CLIENT_EMAIL": "client@example.com",
        "GOOGLE_SETTINGS__PRIVATE_KEY_ID": "private-key-id",
        "GOOGLE_SETTINGS__CLIENT_ID": "client-id",
        "GOOGLE_SETTINGS__CLIENT_X509_CERT_URL": "https://example.com/cert",
    }
    values.update(overrides)
    return Settings.model_validate(values)


def test_testing_environment_uses_test_drive_parent() -> None:
    settings = _settings("testing")

    assert settings.google_drive_parent_folder_id == "test-folder-id"
    assert settings.google_drive_parent_folder_id != settings.google_drive_folder_id


@pytest.mark.parametrize(
    "scheme", ["postgres", "postgresql", "postgresql+psycopg2", "postgresql+psycopg"]
)
def test_postgres_urls_select_psycopg3_and_preserve_connection_options(scheme):
    from src.db.models import normalize_postgres_url

    connection = "user:p%40ss@db.example/app?sslmode=require"
    assert (
        normalize_postgres_url(f"{scheme}://{connection}")
        == f"postgresql+psycopg://{connection}"
    )


def test_production_environment_uses_production_drive_parent() -> None:
    settings = _settings(
        "production", SESSION_SECRET="stable-production-secret-123456789"
    )

    assert settings.google_drive_parent_folder_id == "production-folder-id"


def test_environment_rejects_unknown_values() -> None:
    with pytest.raises(ValidationError):
        _settings("prod")


@pytest.mark.parametrize(
    "secret",
    ["too-short", "replace-with-a-long-random-secret"],
)
def test_production_rejects_weak_session_secret(secret: str) -> None:
    with pytest.raises(ValidationError, match="SESSION_SECRET must be at least"):
        _settings("production", SESSION_SECRET=secret)


def test_policy_settings_have_safe_defaults() -> None:
    settings = _settings()

    assert settings.sessions_root == Path("sessions")
    assert settings.minimum_total_cad_amount == Decimal("100.00")
    assert settings.max_upload_file_bytes == 10 * 1024 * 1024
    assert settings.max_submission_upload_bytes == 100 * 1024 * 1024
    assert settings.max_signature_upload_bytes == 5 * 1024 * 1024
    assert settings.max_void_cheque_upload_bytes == 10 * 1024 * 1024


def test_submission_upload_limit_cannot_be_smaller_than_file_limit() -> None:
    with pytest.raises(ValidationError, match="must be at least"):
        _settings(
            MAX_UPLOAD_FILE_BYTES=20,
            MAX_SUBMISSION_UPLOAD_BYTES=10,
        )


def test_minimum_total_uses_cents() -> None:
    with pytest.raises(ValidationError):
        _settings(MINIMUM_TOTAL_CAD_AMOUNT="100.001")


def test_policy_settings_accept_environment_style_values() -> None:
    settings = _settings(
        SESSIONS_ROOT="/tmp/purchase-sessions",
        MINIMUM_TOTAL_CAD_AMOUNT="125.50",
        MAX_UPLOAD_FILE_BYTES="1024",
        MAX_SUBMISSION_UPLOAD_BYTES="4096",
    )

    assert settings.sessions_root == Path("/tmp/purchase-sessions")
    assert settings.minimum_total_cad_amount == Decimal("125.50")
    assert settings.max_upload_file_bytes == 1024
    assert settings.max_submission_upload_bytes == 4096


def test_offline_settings_defer_google_validation_until_startup() -> None:
    settings = _settings(GOOGLE_SETTINGS__PRIVATE_KEY="")
    with pytest.raises(ValueError, match="google_settings_private_key"):
        settings.require_google_settings()


def test_production_still_requires_google_credentials() -> None:
    with pytest.raises(ValidationError, match="google_settings_private_key"):
        _settings(
            "production",
            SESSION_SECRET="stable-production-secret-123456789",
            GOOGLE_SETTINGS__PRIVATE_KEY="",
        )


@pytest.mark.parametrize(
    "relative",
    ["src/static", "src/static/recovery", "src/static/css/../recovery", "src"],
)
def test_private_files_cannot_overlap_public_assets(relative):
    with pytest.raises(ValidationError, match="public static files"):
        _settings(SESSIONS_ROOT=relative)


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.org",
        "https://example.org/path",
        "https://example.org?user=1",
        "https://a@example.org",
        "https://example.org/#fragment",
        "https://bad host",
        "https://example.org:0",
    ],
)
def test_invalid_public_origin_rejected(origin):
    with pytest.raises(ValidationError):
        _settings(PUBLIC_ORIGIN=origin)


def test_gmail_grant_rejects_test_mode_and_hides_bad_credentials():
    assert _settings(GMAIL_OAUTH_JSON="").gmail_grant is None
    with pytest.raises(ValueError, match="production only"):
        _ = _settings(GMAIL_OAUTH_JSON="{}").gmail_grant
    settings = _settings(
        "production",
        SESSION_SECRET="stable-production-secret-123456789",
        GMAIL_OAUTH_JSON="private-test-value",
    )
    assert "private-test-value" not in repr(settings)
    with pytest.raises(ValueError, match="^Check GMAIL_OAUTH_JSON$"):
        _ = settings.gmail_grant


def test_shared_drive_uses_the_same_service_account_as_sheets(monkeypatch):
    settings = _settings(
        "production",
        SESSION_SECRET="stable-production-secret-123456789",
    )
    monkeypatch.setattr(finance, "get_settings", lambda: settings)

    credentials = Mock(side_effect=lambda *_args, **_kwargs: AnonymousCredentials())
    monkeypatch.setattr(finance.Credentials, "from_service_account_info", credentials)
    with closing(finance.Finance()):
        clients = {
            call.kwargs["scopes"][0]: call.args[0]["client_email"]
            for call in credentials.call_args_list
        }
    assert clients == {
        "https://www.googleapis.com/auth/drive": "client@example.com",
        "https://www.googleapis.com/auth/spreadsheets": "client@example.com",
    }


@pytest.mark.parametrize("oauth", ["", "{}"])
def test_retired_uploader_blocks_worker_before_choosing_credentials(monkeypatch, oauth):
    settings = _settings(
        "production",
        SESSION_SECRET="stable-production-secret-123456789",
        GOOGLE_SETTINGS__PRIVATE_KEY="private-test-value",
        DRIVE_SERVICE_ACCOUNT_JSON='{"private_key":"private-test-value"}',
        DRIVE_OAUTH_JSON=oauth,
    )
    monkeypatch.setattr(finance, "get_settings", lambda: settings)
    assert "private-test-value" not in repr(settings)
    with pytest.raises(ValueError, match="retired DRIVE_SERVICE_ACCOUNT_JSON") as exc:
        finance.Finance()
    assert "private-test-value" not in str(exc.value)


def test_drive_oauth_never_falls_back_or_exposes_bad_credentials():
    prod = {"SESSION_SECRET": "stable-production-secret-123456789"}
    settings = _settings("production", **prod, DRIVE_OAUTH_JSON="private-test-value")
    assert "private-test-value" not in repr(settings)
    with pytest.raises(ValueError, match="^Check DRIVE_OAUTH_JSON$"):
        _ = settings.drive_grant
    with pytest.raises(ValueError, match="requires production"):
        _ = _settings(DRIVE_OAUTH_JSON="{}").drive_grant


def test_http_origin_only_allowed_on_test_loopback():
    _settings(PUBLIC_ORIGIN="http://localhost:8080")
    with pytest.raises(ValidationError, match="HTTPS"):
        _settings("production", PUBLIC_ORIGIN="http://localhost:8080")


def test_test_mode_refuses_remote_app_database():
    with pytest.raises(ValueError, match="local database"):
        _settings().require_test_database()
    _settings(
        DATABASE_URL="postgresql://postgres@postgres/postgres"
    ).require_test_database()
