"""Manage local accounts from a trusted operator shell. Never print password links."""

import argparse

from sqlalchemy import func, or_, select

from src.core.identity import normalize_email
from src.db.schema import SessionLocal, User
from src.services import accounts, reset_email


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("lookup", "Find profiles by sign-in or Finance address."),
        ("invite-new", "Create a new member and email an invitation."),
        ("make-admin", "Enable an existing officer by verified sign-in address."),
    ):
        actions.add_parser(action, help=help_text).add_argument("email")
    for action in ("enable", "disable", "send-link"):
        actions.add_parser(action).add_argument("user_id", type=int)
    change = actions.add_parser(
        "set-email",
        help="Replace a verified member's login and retire their credentials.",
    )
    change.add_argument("user_id", type=int)
    change.add_argument("email")
    args = parser.parse_args()
    try:
        with SessionLocal.begin() as db:
            if args.action == "lookup":
                address = args.email.strip().lower()
                rows = db.execute(
                    select(
                        User.id, User.name, User.login_email, User.role, User.enabled
                    )
                    .where(
                        or_(
                            User.login_email == address,
                            func.lower(func.trim(User.email)) == address,
                        )
                    )
                    .order_by(User.id)
                )
                for member_id, name, email, role, enabled in rows:
                    print(
                        f"Account {member_id} {name!r} login={email!r} role={role} enabled={enabled}"
                    )
                return
            if args.action in ("disable", "enable"):
                accounts.set_member_enabled(db, args.user_id, args.action == "enable")
                print(f"{args.action.title()}d account {args.user_id}")
                return
            if args.action == "set-email":
                accounts.update_member_login_email(db, args.user_id, args.email)
                print(
                    f"Updated account {args.user_id}. Check access and send a new invitation."
                )
                return
            if args.action == "make-admin":
                address = normalize_email(args.email)
                if not address:
                    raise accounts.AccountError("Enter a valid sign-in email.")
                member_id = db.scalar(
                    select(User.id).where(User.login_email == address)
                )
                if member_id is None:
                    raise accounts.AccountError(
                        "No matching login. Check the directory with lookup."
                    )
                user = accounts.set_member_enabled(db, member_id, True)
                if user.password_hash:
                    accounts.set_member_role(db, member_id, "admin")
                    print(f"Granted admin access to account {member_id}.")
                    return
                # Bootstrap the first officer. Access still requires proof of mailbox ownership.
                user.role = "admin"
                db.flush()
                user, token = accounts.create_member_reset_token(db, member_id)
            elif args.action == "invite-new":
                user, token = accounts.invite_member(db, args.email)
            else:
                user, token = accounts.create_member_reset_token(db, args.user_id)

            if not reset_email.mail_available():
                raise accounts.AccountError("Gmail is unavailable. No changes saved.")
            assert user.login_email
            recipient, member_id = user.login_email, user.id
            purpose = accounts.link_purpose(user)
        if not reset_email.send_password_link(recipient, token, purpose):
            raise SystemExit(
                f"Account saved. Email unconfirmed. Retry with send-link {member_id}."
            )
        print(f"Gmail accepted the password email for account {member_id}.")
    except accounts.AccountError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
