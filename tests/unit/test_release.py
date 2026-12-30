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
    "failure", ["pull", "missing_mount", "legacy", "upgrade", "readiness", "none"]
)
def test_release_stops_on_failure(tmp_path, failure):
    shutil.copytree("ops", tmp_path / "ops")
    (tmp_path / "image").write_text("test@sha256:example")
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
echo "$*" >> calls
case "$*" in
    pull*) test "$FAIL" != pull ;;
    *"ps -q app") echo old ;;
    inspect*project*) echo sandbox ;;
    inspect*Mounts*) if [ "$FAIL" != missing_mount ]; then echo 'sandbox_sessions /app/sessions'; fi ;;
    inspect*Image*) echo previous ;;
    exec*) echo /app/sessions ;;
    *"Account cutover requires maintenance"*) test "$FAIL" != legacy ;;
    *"alembic upgrade head") test "$FAIL" != upgrade ;;
    *"up -d "*) test "$FAIL" != readiness ;;
esac
""")
    docker.chmod(0o700)
    result = subprocess.run(
        ["bash", "ops/release.sh", "deploy"],
        cwd=tmp_path,
        env={**os.environ, "FAIL": failure, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=False,
    )
    calls = (tmp_path / "calls").read_text()
    assert (result.returncode == 0) == (failure == "none")
    assert calls.startswith("pull test@sha256:example\n")
    assert " down" not in calls
    assert calls.count("alembic upgrade head") == int(
        failure not in {"pull", "missing_mount", "legacy"}
    )
    assert (" up -d " in calls) == (failure in {"none", "readiness"})
    if " up -d " in calls:
        assert (
            calls.index("tag previous")
            < calls.index("alembic upgrade head")
            < calls.index(" up -d ")
        )
        assert "--no-build --pull never --wait --wait-timeout 90 app worker" in calls
        assert "Drain legacy submissions" in calls
