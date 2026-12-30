"""One-time Firebase import before the first upgrade, while membership edits are paused."""

import argparse
import json
import os
from pathlib import Path

import sqlalchemy as sa
from fastapi import HTTPException
from firebase_admin import auth

from src.core.identity import normalize_email
from src.core.settings import get_settings
from src.db.models import normalize_postgres_url
from src.services.accounts import provider

ROSTER = Path(".private/members.json")


def directory() -> list[dict]:
    url = normalize_postgres_url(get_settings().database_url)
    if not url.startswith("postgresql+psycopg://"):
        raise SystemExit("Set DATABASE_URL to the original PostgreSQL database.")
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool, hide_parameters=True)
    with engine.connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        fields = {c["name"] for c in sa.inspect(db).get_columns("users")}
        if "password" not in fields or "firebase_uid" in fields:
            raise SystemExit(
                "Only run this import against the original member directory."
            )
        rows = db.exec_driver_sql("SELECT id, name, email FROM users ORDER BY id")
        return [dict(row) for row in rows.mappings()]


def validate(rows: list[dict], reviewed: list[dict]) -> dict[int, str]:
    if not rows or not isinstance(reviewed, list) or len(rows) != len(reviewed):
        raise SystemExit("The review must cover the entire member directory.")
    result = {}
    for row, entry in zip(rows, reviewed, strict=True):
        if not isinstance(entry, dict) or entry.get("source") != row:
            raise SystemExit("The directory changed. Review a fresh export.")
        member = row["id"]
        email = entry.get("login_email")
        address = normalize_email(email) if isinstance(email, str) else None
        if member <= 0 or not address or address in result.values():
            raise SystemExit(
                f"Check the member ID and unique login email for ID {member}."
            )
        result[member] = address
    return result


def provision(api: auth.Client, members: dict[int, str]) -> None:
    """Reserve accounts without sending mail or treating contacts as verified."""
    by_uid = {f"purchase:{member}": member for member in members}
    addresses = set(members.values())
    pending = members.copy()
    unfinished = set()
    for user in api.list_users().iterate_all():
        member = by_uid.get(user.uid)
        claims = user.custom_claims or {}
        grant = claims.get("purchase_member")
        email = normalize_email(user.email or "")
        if member is None:
            if email in addresses or (type(grant) is int and grant in members):
                raise SystemExit("Conflicting Firebase identity. No accounts created.")
            continue
        if user.disabled or email != members[member]:
            raise SystemExit(f"Check Firebase identity for member {member}.")
        if type(grant) is int and grant == member:
            del pending[member]
        elif not claims and not user.email_verified and not user.provider_data:
            # Resume a lost create response for this exact reserved UID only.
            unfinished.add(member)
        else:
            raise SystemExit(f"Check Firebase approval for member {member}.")

    for member, address in pending.items():
        uid = f"purchase:{member}"
        if member not in unfinished:
            api.create_user(uid=uid, email=address, email_verified=False)
        api.set_custom_user_claims(uid, {"purchase_member": member})
        current = api.get_user(uid)
        if (
            current.uid != uid
            or current.disabled
            or normalize_email(current.email or "") != address
            or current.custom_claims != {"purchase_member": member}
        ):
            raise SystemExit(f"Stop and check Firebase member {member}.")
    print(
        f"Approved {len(pending)} accounts. Already matched {len(members) - len(pending)}."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--export", action="store_true", help=f"Write {ROSTER} for club review"
    )
    mode.add_argument(
        "--apply",
        metavar="PROJECT_ID",
        help="Approve the reviewed roster in this Firebase project",
    )
    parser.add_argument("--roster", type=Path, default=ROSTER)
    args = parser.parse_args()
    roster = args.roster
    rows = directory()
    proposed = [{"source": row, "login_email": row["email"]} for row in rows]
    if args.export:
        roster.parent.mkdir(mode=0o700, exist_ok=True)
        with open(
            roster,
            "x",
            encoding="utf-8",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        ) as out:
            json.dump(proposed, out, indent=2)
        print(
            f"Verify each login_email against club records in {roster}. Leave source unchanged."
        )
    elif args.apply is not None:
        members = validate(rows, json.loads(roster.read_text(encoding="utf-8")))
        settings = get_settings()
        settings.require_firebase()
        if args.apply != settings.firebase_project_id:
            raise SystemExit("Firebase project mismatch. No accounts created.")
        try:
            with provider() as api:
                provision(api, members)
        except HTTPException:
            raise SystemExit(
                "Firebase request unconfirmed. Check Firebase and rerun the same roster."
            ) from None
    else:
        members = validate(rows, proposed)
        print(
            f"{len(members)} candidate addresses passed format and uniqueness checks. No writes."
        )


if __name__ == "__main__":
    main()
