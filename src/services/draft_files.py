"""Each replacement writes a new private file. A revision publishes its pointer."""

import fcntl
import hashlib
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from src.core.settings import get_settings
from src.db.models import ClaimDraft
from src.db.schema import SessionLocal, check_database
from src.models.drafts import FileSpec
from src.models.submissions import SubmissionError

UPLOAD_CHUNK_BYTES = 1024 * 1024
DOCUMENT_UPLOAD_TYPES = {
    ".pdf": ("application/pdf", (b"%PDF-",)),
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
}


@dataclass
class UploadBudget:
    max_file_bytes: int
    remaining_bytes: int

    def save(
        self,
        stream: BinaryIO,
        filename: str,
        content_type: str | None,
        folder: Path,
        stem: str,
    ) -> Path:
        suffix = Path(filename).suffix.lower()
        file_type = DOCUMENT_UPLOAD_TYPES.get(suffix)
        if not file_type or (content_type or "").lower() != file_type[0]:
            raise SubmissionError(
                "invalid_file", f"Unsupported document type for {stem}"
            )

        destination = folder / f"{stem}{suffix}"
        if destination.resolve().parent != folder:
            raise ValueError("Invalid document path")
        size = 0
        with destination.open("xb") as output:
            while chunk := stream.read(UPLOAD_CHUNK_BYTES):
                size += len(chunk)
                self.remaining_bytes -= len(chunk)
                if size > self.max_file_bytes:
                    raise SubmissionError(
                        "file_too_large", f"{stem} exceeds the file limit"
                    )
                if self.remaining_bytes < 0:
                    raise SubmissionError(
                        "batch_too_large", "Uploads exceed the batch limit"
                    )
                output.write(chunk)
        with destination.open("rb") as saved:
            if not saved.read(8).startswith(file_type[1]):
                raise SubmissionError("invalid_file", f"Invalid file header for {stem}")
        return destination


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _lock_reference(db: Session, ref: str) -> None:
    # A disconnected COMMIT can still be in flight when the process lock is lost.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:ref, 0))"),
            {"ref": ref},
        )


@contextmanager
def _volume_lock(root: Path, mode: int):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def directory(user_id: int, key: str) -> Path:
    return get_settings().sessions_root.resolve() / f"draft-{user_id}-{UUID(key)}"


def verified_file(draft: ClaimDraft, doc: dict) -> Path:
    folder = directory(draft.user_id, draft.id)
    path = folder / (str(UUID(doc["id"])) + Path(doc["name"]).suffix.lower())
    if (
        path.resolve().parent != folder
        or not path.is_file()
        or path.stat().st_size != doc["size"]
        or checksum(path) != doc["sha256"]
    ):
        raise SubmissionError(
            "missing_attachment",
            "A receipt could not be verified. Replace the affected file.",
        )
    return path


@contextmanager
def stage(user_id: int, key: str, spec: FileSpec, upload: UploadFile, used: int):
    settings = get_settings()
    folder = directory(user_id, key)
    budget = UploadBudget(
        settings.max_upload_file_bytes, settings.max_submission_upload_bytes - used
    )
    with _volume_lock(folder.parent, fcntl.LOCK_SH):
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise SubmissionError("invalid_file", "Invalid draft directory")
        ident = str(uuid4())
        name = Path((upload.filename or "").replace("\\", "/")).name
        if not name or len(name) > 255 or not name.isprintable():
            raise SubmissionError(
                "invalid_file", "Choose a file with a shorter, printable name."
            )
        path = budget.save(upload.file, name, upload.content_type, folder, ident)
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
        if path.stat().st_size != spec.size or checksum(path) != spec.sha256:
            raise SubmissionError(
                "interrupted_upload", "The upload was incomplete. Try again."
            )
        _sync_directory(folder)
        _sync_directory(folder.parent)
        yield {
            **spec.model_dump(mode="json"),
            "id": ident,
            "name": name,
            "type": upload.content_type,
        }


def sweep(*, apply: bool = False) -> int:
    """Quiesce staging and wait for uncertain commits before inspecting references."""
    root = get_settings().sessions_root.resolve()
    count = 0
    cutoff = time.time() - 86400
    with _volume_lock(root, fcntl.LOCK_EX):
        for folder in root.glob("draft-*"):
            match = re.fullmatch(
                r"draft-([1-9][0-9]*)-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})",
                folder.name,
            )
            if not match or folder.is_symlink() or not folder.is_dir():
                continue
            owner, key = match.groups()
            with SessionLocal.begin() as db:
                _lock_reference(db, key)
                draft = db.get(ClaimDraft, (int(owner), key))
                live = {doc["id"] for doc in draft.attachments} if draft else set()
                for path in folder.iterdir():
                    if (
                        path.is_symlink()
                        or not path.is_file()
                        or path.stem in live
                        or path.stat().st_mtime >= cutoff
                    ):
                        continue
                    if not re.fullmatch(
                        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.(pdf|jpe?g|png|gif)",
                        path.name,
                    ):
                        continue
                    count += 1
                    if apply:
                        path.unlink()
                if apply and not any(folder.iterdir()):
                    folder.rmdir()
    return count


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    apply = parser.parse_args().apply
    check_database()
    print(sweep(apply=apply), "removed" if apply else "eligible")
