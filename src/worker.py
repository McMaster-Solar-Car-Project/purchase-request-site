"""Separate Compose worker. No migrations or HTTP server here."""

import logging
import signal
import time
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.services.delivery import Remote

HEARTBEAT = Path("/tmp/worker-ready")


def healthy() -> bool:
    # Only a successful queue poll or delivery progress refreshes the heartbeat.
    # Avoid starting a second SQLAlchemy process for every Docker health check.
    try:
        return time.time() - HEARTBEAT.stat().st_mtime < 240
    except FileNotFoundError:
        return False


def run(remote: "Remote") -> None:
    from src.core.logging_utils import configure_logging, configure_sentry
    from src.core.settings import get_settings
    from src.db.schema import check_database
    from src.services.delivery import acquire_lease, deliver

    configure_logging()
    configure_sentry(get_settings().sentry_dsn)
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    check_database()
    get_settings().prepare_sessions_root()
    while not stop.is_set():
        try:
            job = acquire_lease()
            HEARTBEAT.touch()
            if job:
                deliver(job, remote, heartbeat=HEARTBEAT.touch)
            else:
                stop.wait(1)
        except Exception as exc:
            HEARTBEAT.unlink(missing_ok=True)
            logging.error("Worker iteration failed (%s)", type(exc).__name__)
            stop.wait(5)
    if get_settings().sentry_dsn:
        import sentry_sdk

        sentry_sdk.get_client().close()


if __name__ == "__main__":
    HEARTBEAT.unlink(missing_ok=True)
    from src.services.finance import Finance

    with closing(Finance()) as client:
        run(client)
