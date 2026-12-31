"""Clear placeholder member details and normalize the email keys on saved claims."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0011_profile_fields"
down_revision = "0010_draft_fields"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    db = op.get_bind()
    users = sa.Table("users", sa.MetaData(), autoload_with=db)
    for column, placeholder in (
        (users.c.name, "default_name"),
        (users.c.email, "default_email@gmail.com"),
        (users.c.personal_email, "default_email@gmail.com"),
        (users.c.address, "Please update your address"),
        (users.c.team, "Please update your team"),
    ):
        db.execute(
            users.update()
            .where(sa.func.btrim(column, " \t\r\n") == placeholder)
            .values({column: ""})
        )

    claims = sa.Table("reimbursements", sa.MetaData(), autoload_with=db)
    old_profiles = sa.select(claims.c.reference, claims.c.profile).where(
        sa.text("profile::jsonb ?| ARRAY['email', 'e_transfer_email']")
    )
    for reference, profile in db.execute(old_profiles).all():
        for old, new in (
            ("email", "contact_email"),
            ("e_transfer_email", "etransfer_email"),
        ):
            if old in profile:
                if new in profile and profile[new] != profile[old]:
                    raise CommandError(f"Conflicting {new} values on claim {reference}")
                profile[new] = profile.pop(old)
        db.execute(
            claims.update()
            .where(claims.c.reference == reference)
            .values(profile=profile)
        )


def downgrade() -> None:
    # 0010 reads canonical profiles and blank fields. Never recreate fake addresses.
    pass
