import json
import logging

import sentry_sdk.logger
from sentry_sdk.transport import Transport

from src.core.logging_utils import (
    configure_sentry,
    log_delivery_failure,
    log_member_activity,
)


def test_sentry_exports_only_allowed_activity_fields(monkeypatch):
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
            log_member_activity("Login succeeded", "alice@example.com")
            log_member_activity("Purchase request submitted", "bob@example.com")
            log_delivery_failure("ref", 1, "OSError", review=False)
            log_delivery_failure("ref", 2, "ReviewError", review=True)
        finally:
            sentry_sdk.get_client().close()
            configure_sentry(None)

    assert items and all(item.type == "log" for item in items)
    logs = [log for item in items for log in json.loads(item.get_bytes())["items"]]
    assert [
        (log["body"], log["attributes"]["account_email"]["value"]) for log in logs[:2]
    ] == [
        ("Login succeeded", "alice@example.com"),
        ("Purchase request submitted", "bob@example.com"),
    ]
    assert [log["body"] for log in logs[2:]] == [
        "Delivery retry scheduled",
        "Delivery needs review",
    ]
    for n, log in enumerate(logs[2:], 1):
        attrs = log["attributes"]
        assert attrs["reference"]["value"] == "ref"
        assert attrs["attempt"]["value"] == n
        assert attrs["error_class"]["value"] == ("OSError" if n == 1 else "ReviewError")
        assert set(attrs) <= {
            "reference",
            "attempt",
            "error_class",
            "sentry.severity_text",
            "sentry.severity_number",
        }
    for log in logs[:2]:
        assert log["timestamp"] > 0
        assert set(log["attributes"]) <= {
            "account_email",
            "sentry.severity_text",
            "sentry.severity_number",
        }
