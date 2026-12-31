from src.routers import profile
from src.services import profile_updates

DETAILS = {
    "csrf_token": "test-csrf",
    "name": "Test User",
    "contact_email": "session@example.com",
    "etransfer_email": "transfer@example.com",
    "team": "Firmware",
    "address": "123 Main St",
}


def test_edit_profile_save_redirects_to_home(signed_in_client) -> None:
    response = signed_in_client.post("/edit-profile", data=DETAILS)
    assert response.status_code == 303
    assert response.headers["location"] == "/home?updated=true"
    result = signed_in_client.get(response.headers["location"])
    assert result.status_code == 200
    home = result.text
    assert "Profile saved." in home
    assert "Signed in as user1@example.com" in home
    assert DETAILS["contact_email"] not in home
    assert DETAILS["contact_email"] in signed_in_client.get("/edit-profile").text


def test_edit_profile_does_not_embed_void_cheque(signed_in_client) -> None:
    response = signed_in_client.get("/edit-profile")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "A void cheque is on file" in response.text
    assert "%PDF-test" not in response.text
    assert "data:application/pdf" not in response.text


def test_oversized_void_cheque_redirect_names_its_configured_limit(
    monkeypatch, signed_in_client
):
    settings = profile.get_settings().model_copy(
        update={"max_void_cheque_upload_bytes": 8}
    )
    monkeypatch.setattr(profile, "get_settings", lambda: settings)
    monkeypatch.setattr(profile_updates, "get_settings", lambda: settings)
    response = signed_in_client.post(
        "/edit-profile",
        data=DETAILS,
        files={"void_cheque": ("cheque.pdf", b"%PDF-too large", "application/pdf")},
    )
    assert response.headers["location"] == "/edit-profile?error=void_cheque_too_large"
    assert (
        "Choose a void cheque PDF of 8 bytes or less."
        in signed_in_client.get(response.headers["location"]).text
    )
