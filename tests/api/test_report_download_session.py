"""A folder name, session hint or unowned ID cannot authorize a download."""

from uuid import uuid4

import pytest
from fastapi import Request


@pytest.mark.parametrize(
    "query",
    ["", "?drive_folder_id=foreign&excel_file=other.xlsx", f"?submission_id={uuid4()}"],
)
def test_report_requires_owned_submission(signed_in_client, query):
    client = signed_in_client

    @client.app.get("/legacy-session")
    def legacy_session(request: Request):
        request.session["download_info"] = {
            "drive_folder_id": "old-folder",
            "excel_file": "July3-2026-PurchaseRequest-TestUser.xlsx",
        }

    assert client.get("/legacy-session").status_code == 200
    assert client.get("/success" + query).headers["location"] == "/dashboard"
    assert client.get(f"/submissions/{uuid4()}/report" + query).status_code == 404
