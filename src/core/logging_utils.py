"""Application logging configuration."""

import logging
import sys

LOGIN_SUCCEEDED = "Login succeeded"
PURCHASE_REQUEST_SUBMITTED = "Purchase request submitted"
_activity_enabled = False


def configure_logging() -> None:
    """Configure standard logging once, writing container-friendly logs to stdout."""
    # Keep authentication request URLs out of logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def log_user_activity(action: str, email: str) -> None:
    if not _activity_enabled:
        return
    import sentry_sdk.logger

    sentry_sdk.logger.info(action, attributes={"account_email": email})


def _activity_log_only(log, _hint):
    email = log["attributes"].get("account_email")
    if log["body"] not in (LOGIN_SUCCEEDED, PURCHASE_REQUEST_SUBMITTED) or not email:
        return None
    # The SDK adds scope attributes before calling this hook.
    log["attributes"] = {"account_email": email}
    return log


def configure_sentry(dsn: str | None) -> None:
    global _activity_enabled
    _activity_enabled = bool(dsn)
    if not dsn:
        return
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        default_integrations=False,
        before_send_log=_activity_log_only,
        before_send_metric=lambda _metric, _hint: None,
        sample_rate=0.0,
        traces_sample_rate=0.0,
        send_client_reports=False,
    )
