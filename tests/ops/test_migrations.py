"""Fresh PostgreSQL installs and upgrades from the deployed baseline."""

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from sqlalchemy.orm import Session

from src.db.models import Base, ClaimDraft, Member
from src.services.claim_tracking import previously_submitted

CONFIG = Config("alembic.ini")
BASELINE = "0010_draft_fields"


def version(db):
    with db.connect() as conn:
        return conn.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar_one()


def test_fresh_install_and_repeat_match_models(db):
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    command.check(CONFIG)

    # Autogenerate doesn't check primary keys or CHECK constraints.
    schema = sa.inspect(db)
    for table in Base.metadata.sorted_tables:
        pk = schema.get_pk_constraint(table.name)
        assert pk["constrained_columns"] == table.primary_key.columns.keys()
        assert {c["name"] for c in schema.get_check_constraints(table.name)} == {
            c.name for c in table.constraints if isinstance(c, sa.CheckConstraint)
        }


def test_unversioned_tables_are_never_adopted_or_stamped(db):
    with db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (id integer PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO users VALUES (427)")
    with pytest.raises(CommandError, match="empty database"):
        command.upgrade(CONFIG, "head")
    with pytest.raises(CommandError, match="never stamp"):
        command.stamp(CONFIG, "head")
    assert sa.inspect(db).get_table_names() == ["users"]
    with db.connect() as conn:
        assert conn.exec_driver_sql("SELECT id FROM users").scalar_one() == 427


def test_upgrade_preserves_accounts_files_drafts_and_duplicate_checks(db):
    command.upgrade(CONFIG, BASELINE)
    assert version(db) == BASELINE
    with db.begin() as conn:
        conn.exec_driver_sql("""
            INSERT INTO users (id, name, email, personal_email, address, team,
                login_email, password_hash, enabled, role, signature_data, void_cheque)
            VALUES (427, ' default_name ', 'default_email@gmail.com',
                'default_email@gmail.com', 'Please update your address',
                'Please update your team', 'real@example.org', 'synthetic', true,
                'admin', 'signature', 'cheque')
        """)
        conn.exec_driver_sql("""
            INSERT INTO draft_submissions (user_id, draft_id, status, created_at, updated_at)
            SELECT 427, status, status, now(), now()
            FROM unnest(ARRAY['processing','succeeded','needs_review','rejected']) AS status
        """)
        conn.exec_driver_sql("""
            INSERT INTO claim_drafts (user_id, id, revision, state, updated_at,
                invoices, attachments, review_hash, last_write)
            VALUES (427, 'draft', 4, 'active', now(), '[{"line_items":[{"price":"1.23"}]}]',
                '[{"receipt_id":"a","name":"receipt.pdf"}]', 'reviewed', '{"id":"retry"}')
        """)
        draft = conn.execute(sa.select(ClaimDraft)).one()

    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert version(db) == "0011_profile_fields"
    with Session(db) as session:
        member = session.get_one(Member, 427)
        assert member.name == member.contact_email == member.etransfer_email == ""
        assert member.team == member.address == ""
        assert member.enabled and member.role == "admin"
        assert (
            member.login_email == "real@example.org"
            and member.password_hash == "synthetic"
        )
        assert member.signature_data == b"signature" and member.void_cheque == b"cheque"
        assert session.connection().execute(sa.select(ClaimDraft)).one() == draft
        for key in ("processing", "succeeded", "needs_review"):
            assert previously_submitted(session, 427, key)
        assert not previously_submitted(session, 427, "rejected")

    command.downgrade(CONFIG, BASELINE)
    with pytest.raises(CommandError, match="Refusing to drop"):
        command.downgrade(CONFIG, "base")
    assert version(db) == BASELINE
    with Session(db) as session:
        assert session.get_one(Member, 427).etransfer_email == ""
        assert previously_submitted(session, 427, "succeeded")
