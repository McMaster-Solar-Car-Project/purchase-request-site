import json
import logging

import sentry_sdk.logger
from sentry_sdk.transport import Transport

from src.core.logging_utils import configure_sentry, log_user_activity


def test_sentry_exports_only_account_activity(monkeypatch):
    items = []

    class RecordingTransport(Transport):
        def capture_envelope(self, envelope):
            items.extend(envelope.items)

    with sentry_sdk.new_scope() as scope:

        def initialize(**options):
            scope.set_client(sentry_sdk.Client(**options, transport=RecordingTransport))

        monkeypatch.setattr(sentry_sdk, "init", initialize)
        configure_sentry("http://test@localhost/1")
        try:
            scope.set_attribute("vendor", "Private vendor")
            logging.getLogger(__name__).error("Unrelated application error")
            sentry_sdk.capture_message("Unrelated message")
            sentry_sdk.logger.info(
                "Unrelated log", attributes={"account_email": "other@example.com"}
            )
            log_user_activity("Login succeeded", "alice@example.com")
            log_user_activity("Purchase request submitted", "bob@example.com")
        finally:
            sentry_sdk.get_client().close()

    assert items and all(item.type == "log" for item in items)
    logs = [log for item in items for log in json.loads(item.get_bytes())["items"]]
    assert [
        (log["body"], log["attributes"]["account_email"]["value"]) for log in logs
    ] == [
        ("Login succeeded", "alice@example.com"),
        ("Purchase request submitted", "bob@example.com"),
    ]
    for log in logs:
        assert log["timestamp"] > 0
        assert set(log["attributes"]) <= {
            "account_email",
            "sentry.severity_text",
            "sentry.severity_number",
        }
