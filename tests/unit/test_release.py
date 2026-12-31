"""Offline checks for the release and recovery procedures."""

import json
import os
import shutil
import subprocess

import pytest

from ops.session_files import manifest, restore


@pytest.mark.parametrize("empty", [True, False])
def test_recovery_can_repeat_without_overwriting_changes(tmp_path, empty):
    backup = tmp_path / "backup"
    source = backup / "files"
    source.mkdir(parents=True)
    if not empty:
        (source / "empty").mkdir()
        (source / "receipt file").write_bytes(b"%PDF-\0\xff")
    expected = manifest(source)
    (backup / "manifest.json").write_text(json.dumps(expected))
    destination = tmp_path / "volume"
    destination.mkdir()
    restore(backup, destination)
    restore(backup, destination)
    assert manifest(destination) == expected

    (destination / "receipt file").write_bytes(b"changed")
    with pytest.raises(ValueError, match="hashes differ"):
        restore(backup, destination)
    assert (destination / "receipt file").read_bytes() == b"changed"


def test_corrupt_backup_aborts_before_copy(tmp_path):
    source = tmp_path / "files"
    source.mkdir()
    (source / "receipt").write_bytes(b"expected")
    (tmp_path / "manifest.json").write_text(json.dumps(manifest(source)))
    (source / "receipt").write_bytes(b"tampered")
    target = tmp_path / "volume"
    target.mkdir()
    with pytest.raises(ValueError, match="hashes differ"):
        restore(tmp_path, target)
    assert not list(target.iterdir())


@pytest.mark.parametrize(
    "failure",
    [
        "pull",
        "missing_mount",
        "legacy",
        "mail",
        "credentials",
        "upgrade",
        "readiness",
        "none",
    ],
)
def test_release_stops_on_failure(tmp_path, failure):
    release = tmp_path / "release"
    shutil.copytree("ops", release / "ops")
    (release / "image").write_text("candidate")
    (release / "docker-compose.yml").write_text("next")
    (tmp_path / "docker-compose.yml").write_text("original")
    (tmp_path / "image-tag").write_text("previous")
    (tmp_path / ".env").write_text("APP_IMAGE='previous'\nKEEP=unchanged\n")
    (tmp_path / "running").write_text("previous")
    for command in ["flock", "sleep"]:
        executable = tmp_path / command
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o700)
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
echo "$APP_IMAGE $*" >> calls
case "$*" in
    pull*) test "$FAIL" != pull ;;
    "image inspect"*) echo "$5" ;;
    inspect*Mounts*) if [ "$FAIL" != missing_mount ]; then echo 'purchase-firebase_sessions /app/sessions true'; fi ;;
    inspect*Image*) cat running ;;
    inspect*Health*)
        if [ "$APP_IMAGE:$FAIL" = candidate:readiness ]; then echo unhealthy; else echo healthy; fi ;;
    *"Account cutover requires maintenance"*) test "$FAIL" != legacy && test "$FAIL" != mail ;;
    *"Finance().close()"*) test "$FAIL" != credentials ;;
    *"alembic upgrade head") test "$FAIL" != upgrade ;;
    *"up -d "*) echo "$APP_IMAGE" > running ;;
esac
""")
    docker.chmod(0o700)
    result = subprocess.run(
        ["bash", "release/ops/release.sh", "deploy"],
        cwd=tmp_path,
        env={**os.environ, "FAIL": failure, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=False,
    )
    calls = (tmp_path / "calls").read_text()
    assert (result.returncode == 0) == (failure == "none")
    assert calls.startswith("candidate pull candidate\n")
    assert " down" not in calls
    interrupted = failure in {"upgrade", "readiness", "none"}
    assert (" stop -t 300 " in calls) == interrupted
    if interrupted:
        stopped = calls.index(" stop -t 300 ")
        assert calls.index("Finance().close()") < stopped
        assert calls.index("LOCAL_AUTH_CUTOVER") < stopped
        assert calls.index("GMAIL_OAUTH_JSON") < stopped
        assert calls.index("alembic upgrade head") > stopped
    else:
        assert " up -d " not in calls
        assert "check_database()" not in calls
    if failure in {"mail", "legacy", "none"}:
        assert "LOCAL_AUTH_CUTOVER" in calls and "GMAIL_OAUTH_JSON" in calls
    assert calls.count("alembic upgrade head") == int(
        failure in {"upgrade", "readiness", "none"}
    )
    starts = [line for line in calls.splitlines() if " up -d " in line]
    assert all(
        "-p purchase-firebase" in line and "-f runtime.yml -f tls.yml" in line
        for line in starts
    )
    assert all("--no-deps --no-build --pull never" in line for line in starts)
    assert any(line.startswith("candidate ") for line in starts) == (
        failure in {"readiness", "none"}
    )
    if interrupted and failure != "none":
        assert "check_database()" in calls
        assert [
            line.split()[-1] for line in starts if line.startswith("previous ")
        ] == ["app", "worker"]
    image = "candidate" if failure == "none" else "previous"
    assert (tmp_path / "running").read_text().strip() == image
    assert (tmp_path / "image-tag").read_text().strip() == image
    assert (tmp_path / ".env").read_text() == f"APP_IMAGE='{image}'\nKEEP=unchanged\n"
    assert (tmp_path / "docker-compose.yml").read_text() == (
        "next" if failure == "none" else "original"
    )
