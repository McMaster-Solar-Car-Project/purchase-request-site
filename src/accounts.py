"""Club operator commands. Run inside the app image on the trusted host."""

import argparse

from sqlalchemy import func, or_, select

from src.db.schema import SessionLocal, User
from src.services import accounts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    invitation = actions.add_parser("invite", help="Invite a club-verified member")
    invitation.add_argument("email")
    invitation.add_argument(
        "--user-id",
        type=int,
        help="Recover this existing account and revoke its current access",
    )
    actions.add_parser(
        "lookup", help="Find IDs by sign-in or Finance address"
    ).add_argument("email")
    for action in ("resend", "disable"):
        actions.add_parser(action).add_argument("user_id", type=int)
    args = parser.parse_args()
    with SessionLocal() as db:
        if args.action == "lookup":
            address = args.email.strip().lower()
            rows = db.execute(
                select(User.id, User.enabled, User.email_verified)
                .where(
                    or_(
                        User.login_email == address,
                        func.lower(func.trim(User.email)) == address,
                    )
                )
                .order_by(User.id)
            )
            for row in rows:
                print(
                    f"Account {row.id}  enabled={row.enabled}  verified={row.email_verified}"
                )
            return
        try:
            if args.action == "disable":
                accounts.disable(db, args.user_id)
                print(f"Disabled account {args.user_id}")
                return
            if args.action == "invite":
                user_id, sent = accounts.invite(db, args.email, args.user_id)
            else:
                user_id = args.user_id
                sent = accounts.resend(db, user_id)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        if not sent:
            raise SystemExit(
                f"Invitation saved for account {user_id}. Check SMTP and use resend."
            )
        print(f"Invitation sent for account {user_id}")


if __name__ == "__main__":
    main()
