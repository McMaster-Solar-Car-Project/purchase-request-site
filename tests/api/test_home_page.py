from src.db.schema import User


def test_home_page_renders_main_menu(signed_in_client) -> None:
    response = signed_in_client.get("/home")
    assert response.status_code == 200
    assert "<h1>Purchase requests</h1>" in response.text
    assert "User 1" in response.text
    assert "Current draft" in response.text
    assert "Claim history" in response.text
    assert "Edit profile" in response.text
    assert "batches" not in response.text
    assert "Open Dashboard" not in response.text
    assert 'href="/dashboard"' in response.text
    assert 'href="/edit-profile"' in response.text
    assert 'action="/logout"' in response.text
    assert 'href="/account"' in response.text
    assert "Your profile is incomplete" not in response.text


def test_home_page_renders_profile_update_success(signed_in_client) -> None:
    response = signed_in_client.get("/home?updated=true")
    assert response.status_code == 200
    assert "Profile saved." in response.text


def test_home_page_warns_when_profile_is_incomplete(site, signed_in_client) -> None:
    _, sessions = site
    with sessions() as db:
        db.get(User, 1).signature_data = None
        db.commit()
    response = signed_in_client.get("/home")
    assert response.status_code == 200
    assert "Your profile is incomplete" in response.text
    assert "Complete profile" in response.text
    assert response.text.count('href="/edit-profile"') == 1
    assert 'href="/dashboard"' not in response.text
    assert 'href="/submissions"' in response.text


def test_home_page_redirects_unauthenticated_users(site) -> None:
    client, _ = site
    response = client.get("/home")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
