"""Feed to Compose exec on a disposable smoke database only."""

import os
from base64 import b64decode
from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

from starlette.datastructures import FormData, Headers, UploadFile

from src.db.schema import SessionLocal, User
from src.services import submission_workflow
from src.services.delivery import claim, deliver

if (
    os.environ.get("DATABASE_URL") != "postgresql://postgres@postgres/postgres"
    or os.environ.get("ENVIRONMENT") != "testing"
):
    raise SystemExit("Use the isolated Compose smoke project")

email = "synthetic@example.com"
with SessionLocal.begin() as db:
    user = User(
        name="Smoke Test",
        email=email,
        personal_email=email,
        team="Software",
        address="123 Test Street",
        enabled=True,
        email_verified=True,
        login_email=email,
        signature_data=b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yY6kAAAAASUVORK5CYII="
        ),
        void_cheque=b"%PDF-synthetic",
    )
    db.add(user)
    db.flush()
    user_id = user.id

data = FormData(
    {
        "vendor_name_1": "Synthetic",
        "purchase_date_1": "2024-01-15",
        "currency_1": "CAD",
        "hst_gst_amount_1": "0",
        "item_name_1_1": "Test",
        "item_usage_1_1": "Power",
        "item_quantity_1_1": "1",
        "item_price_1_1": "100.00",
        "invoice_file_1": UploadFile(
            BytesIO(b"%PDF-fake\x00\xff"),
            filename="invoice.pdf",
            headers=Headers({"content-type": "application/pdf"}),
        ),
    }
)
result = submission_workflow.accept_submission(user_id, uuid4(), data)
assert result.status == "received"
job = claim()
assert job and job.reference == result.reference
offline = Mock()
offline.lookup.side_effect = OSError
deliver(job, offline)
offline.write.assert_not_called()
