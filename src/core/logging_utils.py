"""Application logging configuration."""

import logging
import sys

LOGIN_SUCCEEDED = "Login succeeded"
PURCHASE_REQUEST_SUBMITTED = "Purchase request submitted"
DELIVERY_RETRY = "Delivery retry scheduled"
DELIVERY_REVIEW = "Delivery needs review"
_activity_enabled = False


def configure_logging() -> None:
    """Configure standard logging once, writing container-friendly logs to stdout."""
    # Keep authentication request URLs out of logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("googleapiclient").setLevel(logging.ERROR)
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def log_member_activity(action: str, email: str) -> None:
    if not _activity_enabled:
        return
    import sentry_sdk.logger

    sentry_sdk.logger.info(action, attributes={"account_email": email})


def log_delivery_failure(
    reference: str, attempt: int, error_class: str, *, review: bool
) -> None:
    action = DELIVERY_REVIEW if review else DELIVERY_RETRY
    logging.log(
        logging.ERROR if review else logging.WARNING,
        "%s reference=%s attempt=%d error=%s",
        action,
        reference,
        attempt,
        error_class,
    )
    if _activity_enabled:
        import sentry_sdk.logger

        emit = sentry_sdk.logger.error if review else sentry_sdk.logger.warning
        emit(
            action,
            attributes={
                "reference": reference,
                "attempt": attempt,
                "error_class": error_class,
            },
        )


def _activity_log_only(log, _hint):
    if log["body"] in (DELIVERY_RETRY, DELIVERY_REVIEW):
        keys = ("reference", "attempt", "error_class")
        if not all(key in log["attributes"] for key in keys):
            return None
        log["attributes"] = {key: log["attributes"][key] for key in keys}
        return log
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
