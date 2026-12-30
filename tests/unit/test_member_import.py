"""A first-pass import must be safe to resume after a lost Firebase response."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from firebase_admin import exceptions

from ops import import_members as importer


def test_roster_needs_full_current_review(tmp_path, monkeypatch, capsys):
    rows = [{"id": i, "name": "Member", "email": f"m{i}@example.org"} for i in (7, 9)]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(importer, "directory", lambda: rows)
    monkeypatch.setattr(importer, "provider", Mock(side_effect=AssertionError))
    monkeypatch.setattr("sys.argv", ["import_members"])
    importer.main()
    assert not importer.ROSTER.exists()
    monkeypatch.setattr("sys.argv", ["import_members", "--export"])
    importer.main()
    assert importer.ROSTER.stat().st_mode & 0o077 == 0
    assert "example.org" not in capsys.readouterr().out
    reviewed = json.loads(importer.ROSTER.read_text())
    with pytest.raises(FileExistsError):
        importer.main()
    with pytest.raises(SystemExit):
        importer.validate(rows, reviewed[:1])
    for invalid in ("M9@example.org", "default_email@gmail.com", "bad", ""):
        reviewed[0]["login_email"] = invalid
        with pytest.raises(SystemExit):
            importer.validate(rows, reviewed)
    reviewed[0]["login_email"] = "new@example.org"
    assert importer.validate(rows, reviewed) == {
        7: "new@example.org",
        9: "m9@example.org",
    }
    rows[0]["email"] = "changed@example.org"
    with pytest.raises(SystemExit, match="changed"):
        importer.validate(rows, reviewed)


def test_import_stops_on_conflicts_and_resumes_without_duplicate_accounts():
    api = Mock()
    remote = {}
    api.list_users.return_value.iterate_all.side_effect = lambda: iter(remote.values())
    members = {7: "a@example.org", 9: "b@example.org"}

    def create(**params):
        uid = params["uid"]
        assert params == {
            "uid": uid,
            "email": members[int(uid.split(":")[1])],
            "email_verified": False,
        }
        assert uid not in remote
        remote[uid] = SimpleNamespace(
            uid=uid,
            email=params["email"],
            disabled=False,
            custom_claims={},
            provider_data=[],
            email_verified=False,
        )
        if len(remote) == 1:
            raise exceptions.UnavailableError("lost reply")

    api.create_user.side_effect = create
    api.set_custom_user_claims.side_effect = lambda uid, claims: setattr(
        remote[uid], "custom_claims", claims
    )
    api.get_user.side_effect = lambda uid: remote[uid]
    with pytest.raises(exceptions.UnavailableError):
        importer.provision(api, members)
    first = remote["purchase:7"]
    first.custom_claims = {"purchase_member": 9}
    with pytest.raises(SystemExit, match="approval"):
        importer.provision(api, members)
    first.custom_claims = {}
    first.email_verified = True
    with pytest.raises(SystemExit, match="approval"):
        importer.provision(api, members)
    first.email_verified = False
    importer.provision(api, members)
    importer.provision(api, members)
    assert (
        api.create_user.call_count
        == api.set_custom_user_claims.call_count
        == len(remote)
        == 2
    )
    first.email = "other@example.org"
    with pytest.raises(SystemExit, match="identity"):
        importer.provision(api, members)
