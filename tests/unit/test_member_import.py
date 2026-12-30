"""A first-pass import must be safe to resume after a lost Clerk response."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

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
    api.instance_settings.get.return_value = SimpleNamespace(
        id="ins_1", environment_type="production"
    )
    remote = []
    api.users.list.side_effect = lambda request: remote[request["offset"] :][:1]
    members = {7: "a@example.org", 9: "b@example.org"}

    def create(**params):
        member = params["private_metadata"]["purchase_member"]
        assert params == {
            "external_id": f"purchase:{member}",
            "private_metadata": {"purchase_member": member},
            "email_address": [members[member]],
            "email_address_identification_status": ["reserved"],
            "skip_password_requirement": True,
            "retries": None,
        }
        user = SimpleNamespace(
            external_id=params["external_id"],
            private_metadata=params["private_metadata"],
            email_addresses=[
                SimpleNamespace(email_address=members[member], reserved=True)
            ],
            banned=False,
            locked=False,
        )
        remote.append(user)
        if len(remote) == 1:
            raise httpx.ReadTimeout("lost reply")
        return user

    api.users.create.side_effect = create
    with pytest.raises(SystemExit, match="instance"):
        importer.provision(api, members, "ins_wrong")
    api.users.create.assert_not_called()
    with pytest.raises(httpx.ReadTimeout):
        importer.provision(api, members, "ins_1")
    assert len(remote) == 1
    remote[0].private_metadata = {}
    with pytest.raises(SystemExit, match="conflict"):
        importer.provision(api, members, "ins_1")
    assert api.users.create.call_count == 1
    remote[0].private_metadata = {"purchase_member": 7}
    importer.provision(api, members, "ins_1")
    importer.provision(api, members, "ins_1")
    assert api.users.create.call_count == len(remote) == 2
