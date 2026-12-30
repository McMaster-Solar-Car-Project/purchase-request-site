"""Invite a new member, find an existing ID or manage local access."""

import argparse

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update

from src.core.identity import normalize_email
from src.db.schema import SessionLocal, User
from src.services.accounts import provider


def address_match(address: str):
    return or_(
        func.lower(User.login_email) == address,
        func.lower(func.trim(User.email)) == address,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "invite-new",
        help="Approve a blank profile. The member uses Set or reset password.",
    ).add_argument("email")
    actions.add_parser(
        "lookup", help="Find candidate IDs by previous sign-in or Finance address"
    ).add_argument("email")
    for action in ("disable", "enable"):
        actions.add_parser(
            action, help=f"{action.title()} a linked member locally"
        ).add_argument("user_id", type=int)
    args = parser.parse_args()
    if args.action == "invite-new":
        address = normalize_email(args.email)
        if not address:
            raise SystemExit("Provide a valid personal email address.")
        with SessionLocal() as db:
            match = db.scalar(select(User.id).where(address_match(address)))
            if match is not None:
                raise SystemExit(
                    "Possible existing member. Use lookup and verify ownership first."
                )
        try:
            with provider() as api:
                user = api.create_user(email=address, email_verified=False)
                api.set_custom_user_claims(user.uid, {"purchase_member": "new"})
        except HTTPException:
            raise SystemExit(
                "Approval unconfirmed. Check Firebase before retrying."
            ) from None
        print("Account approved. Use Set or reset password on the sign-in page.")
        return
    with SessionLocal.begin() as db:
        if args.action in ("disable", "enable"):
            member_id = db.scalar(
                update(User)
                .where(User.id == args.user_id, User.firebase_uid.is_not(None))
                .values(
                    enabled=args.action == "enable",
                    session_version=User.session_version + 1,
                )
                .returning(User.id)
            )
            if member_id is None:
                raise SystemExit("No linked member with that ID")
            print(f"{args.action.title()}d account {member_id}")
            return
        address = args.email.strip().lower()
        rows = db.execute(
            select(User.id, User.name, User.firebase_uid, User.enabled)
            .where(address_match(address))
            .order_by(User.id)
        )
        for row in rows:
            print(
                f"Account {row.id}  {row.name!r}  linked={bool(row.firebase_uid)}  enabled={row.enabled}"
            )


if __name__ == "__main__":
    main()
