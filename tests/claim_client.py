"""Exercise the same draft, upload, review and submission endpoints as the browser."""

import hashlib
from uuid import uuid4

BASE = "/api/drafts"


def headers(revision=1, operation_id=None):
    return {
        "X-CSRF-Token": "test-csrf",
        "If-Match": str(revision),
        "Idempotency-Key": operation_id or str(uuid4()),
    }


def save_draft(client, path, revision, *receipts, operation_id=None):
    return client.put(
        path, json={"receipts": receipts}, headers=headers(revision, operation_id)
    )


def item(row=1, **fields):
    return {
        "id": str(uuid4()),
        "name": f"Item {row}",
        "usage": "Power",
        "quantity": "1",
        "price": "100.00",
        **fields,
    }


def receipt(**fields):
    return {
        "id": str(uuid4()),
        "vendor_name": "Amazon",
        "purchase_date": "2024-01-15",
        "line_items": [item()],
        **fields,
    }


def review_draft(client, *receipts, key=None, files=None):
    key = key or str(uuid4())
    path = f"{BASE}/{key}"
    result = save_draft(client, path, 0, *receipts)
    if result.status_code != 200:
        return result
    for purchase in receipts:
        evidence = files
        if evidence is None:
            evidence = {"receipt": b"%PDF-one"}
            if purchase.get("currency") == "USD":
                evidence["proof"] = b"%PDF-two"
        for kind, data in evidence.items():
            result = client.put(
                f"{path}/receipts/{purchase['id']}/attachments/{kind}",
                headers=headers(result.json()["revision"]),
                data={
                    "size": str(len(data)),
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                files={"file": (kind + ".pdf", data, "application/pdf")},
            )
            if result.status_code != 200:
                return result
    return client.post(path + "/review", headers=headers(result.json()["revision"]))


def submit_review(client, review):
    return client.post(
        f"{BASE}/{review['id']}/submit",
        headers=headers(review["revision"]),
        json={"token": review["token"]},
    )
