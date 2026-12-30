"""Run through stdin in both the old and replacement app containers."""

import hashlib
import json
import shutil
import sys
from pathlib import Path


def fail_walk(error: OSError) -> None:
    raise error


def manifest(root: Path) -> dict[str, str | None]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Missing or unsafe recovery directory")
    entries: dict[str, str | None] = {}
    for directory, dirs, files in root.walk(on_error=fail_walk):
        for entry in dirs + files:
            path = directory / entry
            name = path.relative_to(root).as_posix()
            if path.is_symlink():
                raise ValueError("Symlinks are not supported")
            if path.is_dir():
                entries[name] = None
            elif path.is_file():
                with path.open("rb") as stream:
                    entries[name] = hashlib.file_digest(stream, "sha256").hexdigest()
            else:
                raise ValueError("Unexpected file type")
    return entries


def verify(root: Path, expected: dict[str, str | None]) -> None:
    actual = manifest(root)
    count = sum(value is not None for value in actual.values())
    if actual != expected:
        raise ValueError("Recovery paths, file counts or SHA-256 hashes differ")
    print(f"Verified {count} files and {len(actual) - count} directories")


def restore(backup: Path, destination: Path) -> None:
    expected = json.loads((backup / "manifest.json").read_text())
    source = backup / "files"
    verify(source, expected)
    if not any(destination.iterdir()):
        shutil.copytree(source, destination, dirs_exist_ok=True)
    verify(destination, expected)


if __name__ == "__main__":
    from src.core.settings import get_settings

    root = get_settings().sessions_root.resolve()
    if sys.argv[1] == "snapshot":
        print(json.dumps(manifest(root), sort_keys=True))
    elif sys.argv[1] == "verify":
        verify(
            Path("/backup/files"), json.loads(Path("/backup/manifest.json").read_text())
        )
    elif sys.argv[1] == "restore":
        restore(Path("/backup"), root)
    else:
        raise SystemExit("Expected snapshot, verify or restore")
