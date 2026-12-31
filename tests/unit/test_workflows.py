"""Check how Compose and CI pass Google credentials and destinations."""

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from ops.check_google_test_config import check_google_test_config
from src.core.settings import Settings


def test_compose_passes_shared_settings_and_separates_oauth_grants():
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    app = services["app"]["environment"]
    worker = services["worker"]["environment"]
    shared = {field.alias for field in Settings.model_fields.values()} - {
        "GMAIL_OAUTH_JSON",
        "DRIVE_OAUTH_JSON",
    }
    assert shared <= app.keys() & worker.keys()
    assert app["GMAIL_OAUTH_JSON"] and not worker.get("GMAIL_OAUTH_JSON")
    assert worker["DRIVE_OAUTH_JSON"] and not app.get("DRIVE_OAUTH_JSON")
    assert all("env_file" not in services[name] for name in ("app", "worker"))


def test_only_explicit_manual_choice_can_enable_writes():
    workflow = yaml.load(
        Path(".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader
    )
    choice = workflow["on"]["workflow_dispatch"]["inputs"]["run_live_pipeline_test"]
    assert choice["type"] == "boolean" and choice["default"] == "false"
    job = workflow["jobs"]["build"]
    assert job["env"]["RUN_LIVE_PIPELINE_TEST"] == "0"
    writes = [step for step in job["steps"] if "RUN_LIVE_PIPELINE_TEST" in str(step)]
    assert len(writes) == 1
    step = writes[0]
    assert (
        step["if"]
        == "github.event_name == 'workflow_dispatch' && inputs.run_live_pipeline_test == true"
    )
    assert step["env"]["GOOGLE_SHEET_ID"] == "${{ vars.GOOGLE_TEST_SHEET_ID }}"
    assert (
        step["env"]["GOOGLE_TEST_DRIVE_FOLDER_ID"]
        == "${{ vars.GOOGLE_TEST_DRIVE_FOLDER_ID }}"
    )
    assert step["env"]["GOOGLE_DRIVE_FOLDER_ID"] == "${{ vars.GOOGLE_DRIVE_FOLDER_ID }}"
    commands = step["run"]
    assert commands.startswith("set -eu")
    assert (
        commands.index("check_google_test_config")
        < commands.index("test_google_connections")
        < commands.index("RUN_LIVE_PIPELINE_TEST=1")
    )
    for other in job["steps"]:
        if other != step:
            assert "secrets.GOOGLE_SETTINGS" not in str(other)


@pytest.fixture
def test_config(monkeypatch):
    values = {
        "GOOGLE_SHEET_ID": "test",
        "PRODUCTION_SHEET_ID": "production",
        "GOOGLE_TEST_DRIVE_FOLDER_ID": "test-folder",
        "GOOGLE_DRIVE_FOLDER_ID": "production-folder",
        "GOOGLE_SETTINGS__PROJECT_ID": "project",
        "GOOGLE_SETTINGS__PRIVATE_KEY_ID": "id",
        "GOOGLE_SETTINGS__PRIVATE_KEY": "invalid",
        "GOOGLE_SETTINGS__CLIENT_EMAIL": "service@example.com",
        "GOOGLE_SETTINGS__CLIENT_ID": "id",
        "GOOGLE_SETTINGS__CLIENT_X509_CERT_URL": "https://example.com/cert",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("PRODUCTION_SHEET_ID", ""),
        ("GOOGLE_DRIVE_FOLDER_ID", " "),
        ("GOOGLE_SHEET_ID", ""),
        ("GOOGLE_SHEET_ID", "production"),
        ("GOOGLE_TEST_DRIVE_FOLDER_ID", " "),
        ("GOOGLE_TEST_DRIVE_FOLDER_ID", "production-folder"),
        ("GOOGLE_SETTINGS__CLIENT_ID", ""),
    ],
)
def test_incomplete_or_production_config_fails_before_authentication(
    test_config, monkeypatch, field, value
):
    monkeypatch.setenv(field, value)
    with patch(
        "ops.check_google_test_config.Credentials.from_service_account_info"
    ) as authenticate:
        with pytest.raises(ValueError):
            check_google_test_config()
        authenticate.assert_not_called()


def test_invalid_key_is_rejected_locally(test_config):
    with pytest.raises(ValueError):
        check_google_test_config()
