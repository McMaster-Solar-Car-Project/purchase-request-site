"""Local preflight for the explicit Google write step. Never log credentials."""

import os

from google.oauth2.service_account import Credentials

from src.core.settings import Settings


def check_google_test_config() -> None:
    settings = Settings(_env_file=None)
    settings.require_google_settings()
    production_sheet = os.getenv("PRODUCTION_SHEET_ID", "").strip()
    if (
        not settings.is_testing
        or not production_sheet
        or not settings.google_drive_folder_id.strip()
        or settings.google_sheet_id.strip() == production_sheet
        or settings.google_test_drive_folder_id.strip()
        == settings.google_drive_folder_id.strip()
    ):
        raise ValueError("Configure separate test destinations")
    Credentials.from_service_account_info(settings.google_service_account_info)


if __name__ == "__main__":
    try:
        check_google_test_config()
    except Exception:
        raise SystemExit(
            "Missing or invalid Google test destinations or credentials"
        ) from None
