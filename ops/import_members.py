"""One-time Clerk import before the first upgrade, while membership edits are paused."""

import argparse
import json
import os
from pathlib import Path

import sqlalchemy as sa
from clerk_backend_api import Clerk
from clerk_backend_api.models import User
from clerk_backend_api.models.createuserop import EmailAddressIdentificationStatus
from fastapi import HTTPException

from src.core.identity import normalize_email
from src.core.settings import get_settings
from src.db.models import normalize_postgres_url
from src.services.accounts import provider

ROSTER = Path(".clerk/members.json")


def directory() -> list[dict]:
    url = normalize_postgres_url(get_settings().database_url)
    if not url.startswith("postgresql+psycopg://"):
        raise SystemExit("Set DATABASE_URL to the original PostgreSQL database.")
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool, hide_parameters=True)
    with engine.connect() as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        fields = {c["name"] for c in sa.inspect(db).get_columns("users")}
        if "password" not in fields or "clerk_user_id" in fields:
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


def matches(user: User, member: int, address: str) -> bool:
    approved = (user.private_metadata or {}).get("purchase_member")
    return (
        user.external_id == f"purchase:{member}"
        and type(approved) is int
        and approved == member
        and not user.banned
        and not user.locked
        and len(user.email_addresses) == 1
        and normalize_email(user.email_addresses[0].email_address) == address
    )


def provision(api: Clerk, members: dict[int, str], instance: str) -> None:
    target = api.instance_settings.get()
    if target.id != instance or target.environment_type != "production":
        raise SystemExit("Clerk production instance does not match. No users created.")
    # Only resume exact matches. Check even secondary addresses and grants
    # assigned by hand before creating the first account.
    pending = members.copy()
    offset = 0
    while True:
        page = api.users.list(request={"limit": 100, "offset": offset})
        if not isinstance(page, list):
            raise SystemExit("Unexpected Clerk pagination. No users created.")
        if not page:
            break
        offset += len(page)
        for user in page:
            emails = {normalize_email(a.email_address) for a in user.email_addresses}
            approval = (user.private_metadata or {}).get("purchase_member")
            for member, address in members.items():
                if (
                    member != approval
                    and address not in emails
                    and user.external_id != f"purchase:{member}"
                ):
                    continue
                if member not in pending or not matches(user, member, address):
                    raise SystemExit(
                        f"Clerk conflict for member {member}. No users created."
                    )
                del pending[member]

    for member, address in pending.items():
        user = api.users.create(
            external_id=f"purchase:{member}",
            private_metadata={"purchase_member": member},
            email_address=[address],
            email_address_identification_status=[
                EmailAddressIdentificationStatus.RESERVED
            ],
            skip_password_requirement=True,
            retries=None,
        )
        if not matches(user, member, address) or not user.email_addresses[0].reserved:
            raise SystemExit(f"Stop and check Clerk for member {member}.")
    print(
        f"Created {len(pending)} accounts. Already matched {len(members) - len(pending)}."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--export", action="store_true", help=f"Write {ROSTER} for club review"
    )
    mode.add_argument(
        "--apply",
        metavar="INSTANCE_ID",
        help="Approve the reviewed roster and create production users",
    )
    args = parser.parse_args()
    rows = directory()
    proposed = [{"source": row, "login_email": row["email"]} for row in rows]
    if args.export:
        ROSTER.parent.mkdir(mode=0o700, exist_ok=True)
        with open(
            ROSTER,
            "x",
            encoding="utf-8",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        ) as out:
            json.dump(proposed, out, indent=2)
        print(
            f"Verify each login_email against club records in {ROSTER}. Leave source unchanged."
        )
    elif args.apply is not None:
        members = validate(rows, json.loads(ROSTER.read_text(encoding="utf-8")))
        if not get_settings().is_production:
            raise SystemExit("Use production settings only after reviewing the roster.")
        try:
            with provider() as api:
                provision(api, members, args.apply)
        except HTTPException:
            raise SystemExit(
                "Clerk request unconfirmed. Check Clerk and rerun the same roster."
            ) from None
    else:
        members = validate(rows, proposed)
        print(
            f"{len(members)} candidate addresses passed format and uniqueness checks. No writes."
        )


if __name__ == "__main__":
    main()
