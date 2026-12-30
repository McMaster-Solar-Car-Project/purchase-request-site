"""Separate Compose worker. No migrations or HTTP server here."""

import logging
import signal
import time
from contextlib import closing
from pathlib import Path
from threading import Event

from src.core.settings import get_settings
from src.db.schema import check_database
from src.services.delivery import Remote, claim, deliver
from src.services.finance import Finance

HEARTBEAT = Path("/tmp/worker-ready")


def healthy() -> bool:
    check_database()
    return HEARTBEAT.exists() and time.time() - HEARTBEAT.stat().st_mtime < 240


def run(remote: Remote) -> None:
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    check_database()
    get_settings().prepare_sessions_root()
    while not stop.is_set():
        try:
            job = claim()
            HEARTBEAT.touch()
            if job:
                deliver(job, remote, heartbeat=HEARTBEAT.touch)
            else:
                stop.wait(1)
        except Exception as exc:
            logging.error("Worker iteration failed (%s)", type(exc).__name__)
            stop.wait(5)


if __name__ == "__main__":
    with closing(Finance()) as client:
        run(client)
