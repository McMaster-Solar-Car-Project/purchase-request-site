"""Feed to Compose exec on a disposable smoke database only."""

import hashlib
import os
from base64 import b64decode
from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

from starlette.datastructures import Headers, UploadFile

from src.db.schema import Member, SessionLocal
from src.models.drafts import DraftContents, FileSpec
from src.services import claim_workflow, drafts
from src.services.delivery import acquire_lease, deliver


def reviewed(sessions, owner=1, vendor="Vendor"):
    key, receipt = uuid4(), uuid4()
    content = b"%PDF-file"
    body = DraftContents.model_validate(
        {
            "receipts": [
                {
                    "id": receipt,
                    "vendor_name": vendor,
                    "purchase_date": "2024-01-01",
                    "line_items": [
                        {
                            "id": uuid4(),
                            "name": "Cable",
                            "usage": "testing",
                            "price": "150",
                        }
                    ],
                }
            ],
        }
    )
    spec = FileSpec(
        receipt_id=receipt,
        kind="receipt",
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    file = UploadFile(
        BytesIO(content),
        filename="receipt.pdf",
        headers=Headers({"content-type": "application/pdf"}),
    )
    with sessions() as session:
        drafts.save(session, drafts.Write(owner, str(key), 0, str(uuid4())), body)
        drafts.save(session, drafts.Write(owner, str(key), 1, str(uuid4())), spec, file)
    with sessions.begin() as session:
        review = drafts.locked(session, owner, str(key), 2)
        token = claim_workflow.review_stamp(session.get_one(Member, owner), review)
        review.review_hash = token

    return key, token


if __name__ == "__main__":
    if (
        os.environ.get("DATABASE_URL") != "postgresql://postgres@postgres/postgres"
        or os.environ.get("ENVIRONMENT") != "testing"
    ):
        raise SystemExit("Use the isolated Compose smoke project")

    email = "synthetic@example.com"
    with SessionLocal.begin() as db:
        user = Member(
            name="Smoke Test",
            contact_email=email,
            etransfer_email=email,
            team="Software",
            address="123 Test Street",
            enabled=True,
            login_email=email,
            signature_data=b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
            ),
            void_cheque=b"%PDF-synthetic",
        )
        db.add(user)
        db.flush()
        member_id = user.id

    key, token = reviewed(SessionLocal, member_id, "Synthetic")
    result = claim_workflow.accept_claim(member_id, key, 2, review_token=token)
    assert result.status == "received"
    job = acquire_lease()
    assert job and job.reference == result.reference
    offline = Mock()
    offline.lookup.side_effect = OSError
    deliver(job, offline)
    offline.write.assert_not_called()
