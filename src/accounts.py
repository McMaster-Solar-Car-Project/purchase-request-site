"""Invite a new member, find an existing ID or manage local access."""

import argparse
from hashlib import sha256

from fastapi import HTTPException
from firebase_admin import auth
from sqlalchemy import func, or_, select, update

from src.core.identity import normalize_email
from src.db.schema import SessionLocal, User
from src.services.accounts import provider


def address_match(address: str):
    return or_(
        func.lower(User.login_email) == address,
        func.lower(func.trim(User.email)) == address,
    )


def invite_new(address: str) -> None:
    # Reserve a stable UID so an interrupted create can be resumed. Never
    # grant access to a pre-existing identity found by email alone.
    uid = "invite:" + sha256(address.encode()).hexdigest()
    with SessionLocal() as db:
        match = db.scalar(
            select(User.id).where(or_(address_match(address), User.firebase_uid == uid))
        )
        if match is not None:
            raise SystemExit(
                "Possible existing member. Use lookup and verify ownership first."
            )
    with provider() as api:
        try:
            user = api.get_user(uid)
        except auth.UserNotFoundError:
            user = api.create_user(uid=uid, email=address, email_verified=False)
        if (
            user.uid != uid
            or user.disabled
            or normalize_email(user.email or "") != address
            or user.email_verified
            or user.custom_claims
            or any(p.provider_id != "password" for p in user.provider_data)
        ):
            raise SystemExit("Existing Firebase identity. Check its approval first.")
        grant = {"purchase_member": "new"}
        api.set_custom_user_claims(uid, grant)
        current = api.get_user(uid)
        if (
            current.uid != uid
            or current.disabled
            or normalize_email(current.email or "") != address
            or current.custom_claims != grant
        ):
            raise SystemExit("Approval unconfirmed. Check the Firebase identity.")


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
        try:
            invite_new(address)
        except HTTPException:
            raise SystemExit(
                "Approval unconfirmed. Check Firebase and retry with the same email."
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
