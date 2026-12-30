import os
import time

from src import worker


def test_only_recent_worker_progress_is_healthy(monkeypatch, tmp_path):
    heartbeat = tmp_path / "heartbeat"
    monkeypatch.setattr(worker, "HEARTBEAT", heartbeat)
    assert not worker.healthy()
    heartbeat.touch()
    assert worker.healthy()
    stale = time.time() - 241
    os.utime(heartbeat, (stale, stale))
    assert not worker.healthy()
