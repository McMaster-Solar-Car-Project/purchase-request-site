"""Each replacement writes a new private file. A revision publishes its pointer."""

import fcntl
import os
import re
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from starlette.datastructures import FormData, Headers, UploadFile

from src.core.settings import get_settings
from src.db.models import ClaimDraft
from src.db.schema import SessionLocal, check_database
from src.models.drafts import FileSpec, numbered_fields
from src.services.invoice_forms import SubmissionError
from src.services.submission_workflow import (
    UploadBudget,
    _lock_reference,
    _sync_directory,
    _volume_lock,
    checksum,
)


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
def stage(
    user_id: int, key: str, files: list[tuple[FileSpec, UploadFile]], used: int = 0
):
    settings = get_settings()
    folder = directory(user_id, key)
    budget = UploadBudget(
        settings.max_upload_file_bytes, settings.max_submission_upload_bytes - used
    )
    with _volume_lock(folder.parent, fcntl.LOCK_SH):
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise SubmissionError("invalid_file", "Invalid draft directory")
        documents = []
        for spec, upload in files:
            ident = str(uuid4())
            name = Path((upload.filename or "").replace("\\", "/")).name
            if not name or len(name) > 255 or not name.isprintable():
                raise SubmissionError(
                    "invalid_file", "Choose a file with a shorter, printable name."
                )
            path = budget.save(upload, folder, ident)
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
            if path.stat().st_size != spec.size or checksum(path) != spec.sha256:
                raise SubmissionError(
                    "interrupted_upload", "The upload was incomplete. Try again."
                )
            documents.append(
                {
                    **spec.model_dump(mode="json"),
                    "id": ident,
                    "name": name,
                    "type": upload.content_type,
                }
            )
        _sync_directory(folder)
        _sync_directory(folder.parent)
        yield documents


@contextmanager
def submission_data(draft: ClaimDraft):
    with ExitStack() as stack:
        data = {}
        for n, purchase in enumerate(draft.invoices, 1):
            data.update(numbered_fields(purchase, n))
            for doc in draft.attachments:
                if doc["invoice_id"] != purchase["id"]:
                    continue
                path = verified_file(draft, doc)
                field = (
                    "invoice_file" if doc["kind"] == "receipt" else "proof_of_payment"
                )
                data[f"{field}_{n}"] = UploadFile(
                    stack.enter_context(path.open("rb")),
                    filename=doc["name"],
                    headers=Headers({"content-type": doc["type"]}),
                )
        yield FormData(data)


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
