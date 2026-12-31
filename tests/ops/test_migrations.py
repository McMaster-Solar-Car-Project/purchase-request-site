"""Run via smoke.sh against its private, throwaway PostgreSQL 16 server."""

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.util import CommandError

from src.db.models import LegacySubmission, Member

CONFIG = Config("alembic.ini")
STATUSES = ("processing", "succeeded", "rejected", "needs_review")


def rows(db):
    with db.connect() as conn:
        return (
            conn.execute(
                sa.select(
                    Member.id,
                    Member.name,
                    Member.contact_email,
                    Member.etransfer_email,
                    Member.team,
                    Member.address,
                    Member.signature_data,
                    Member.void_cheque,
                ).order_by(Member.id)
            ).all(),
            conn.execute(
                sa.select(LegacySubmission).order_by(LegacySubmission.draft_id)
            ).all(),
            conn.exec_driver_sql(
                "SELECT last_value, is_called FROM users_id_seq"
            ).one(),
        )


@pytest.fixture
def legacy(db):
    command.upgrade(CONFIG, "0001_legacy")
    original = sa.Table("users", sa.MetaData(), autoload_with=db)
    now = datetime.now(UTC)
    with db.begin() as conn:
        conn.exec_driver_sql("DROP TABLE alembic_version")
        conn.exec_driver_sql("ALTER SEQUENCE users_id_seq RESTART WITH 427")
        user_id = conn.scalar(
            sa.insert(original)
            .values(
                name="Synthetic",
                email="test@example.org",
                personal_email="test@example.org",
                address="123 Main",
                team="Test",
                password="unused",
                signature_data=b"\x89PNG\r\n\x1a\n\x00\xff",
                void_cheque=b"%PDF-\x00\xff",
            )
            .returning(original.c.id)
        )
        for i, status in enumerate(STATUSES):
            conn.execute(
                sa.insert(LegacySubmission).values(
                    user_id=user_id,
                    draft_id=str(i),
                    status=status,
                    created_at=now,
                    updated_at=now,
                )
            )
    return db


def assert_current(db):
    with db.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalars().all() == ["0011_profile_fields"]
    command.check(CONFIG)


def test_empty_and_repeat(db):
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert_current(db)
    assert rows(db)[:2] == ([], [])


def test_draft_retry_migration_preserves_an_existing_review(legacy):
    from src.db.models import ClaimDraft

    command.upgrade(CONFIG, "0008_local_auth")
    with legacy.begin() as conn:
        conn.exec_driver_sql("""
            INSERT INTO claim_drafts
                (user_id, id, revision, state, updated_at, invoices, attachments, review_hash)
            VALUES (427, 'sample', 4, 'active', now(), '[{"vendor_name":"Shop"}]',
                    '[{"name":"receipt.pdf"}]', 'reviewed')
        """)
    command.upgrade(CONFIG, "0009_draft_retries")
    with legacy.connect() as conn:
        draft = conn.execute(sa.select(ClaimDraft)).one()
        assert draft.last_write is None and draft.revision == 4
        assert draft.review_hash == "reviewed"
        assert draft.invoices == [{"vendor_name": "Shop"}]
        assert draft.attachments == [{"name": "receipt.pdf"}]


def test_draft_field_migration_preserves_files_and_invalidates_active_reviews(legacy):
    command.upgrade(CONFIG, "0009_draft_retries")
    drafts = sa.Table("claim_drafts", sa.MetaData(), autoload_with=legacy)
    receipts = [
        {
            "id": "a",
            "vendor_name": "Shop",
            "items": [{"price": "100.005"}, {"price": ""}],
        },
        {"id": "b", "vendor_name": "Café", "items": [{"price": "1.23"}]},
    ]
    files = [
        {"id": "pdf", "invoice_id": "b", "kind": "proof", "sha256": "a" * 64},
        {"id": "image", "invoice_id": "a", "kind": "receipt", "sha256": "b" * 64},
    ]
    retry = {"id": "last", "digest": "b" * 64}
    with legacy.begin() as conn:
        for state in ("active", "submitted", "discarded"):
            conn.execute(
                drafts.insert().values(
                    user_id=427,
                    id=state,
                    state=state,
                    revision=4,
                    updated_at=sa.func.now(),
                    invoices=receipts if state == "active" else [],
                    attachments=files if state == "active" else [],
                    last_write=retry,
                    review_hash="reviewed",
                )
            )

    def read():
        with legacy.connect() as conn:
            return {row.state: row for row in conn.execute(sa.select(drafts))}

    before = read()
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    after = read()
    assert after["submitted"] == before["submitted"]
    assert after["discarded"] == before["discarded"]
    active = after["active"]
    assert active.revision == 5
    assert active.review_hash is None and active.last_write is None
    assert active.invoices == [
        {"id": "a", "vendor_name": "Shop", "line_items": receipts[0]["items"]},
        {"id": "b", "vendor_name": "Café", "line_items": receipts[1]["items"]},
    ]
    assert active.attachments == [
        {"id": "pdf", "receipt_id": "b", "kind": "proof", "sha256": "a" * 64},
        {"id": "image", "receipt_id": "a", "kind": "receipt", "sha256": "b" * 64},
    ]
    command.downgrade(CONFIG, "0009_draft_retries")
    restored = read()["active"]
    assert restored.invoices == receipts and restored.attachments == files
    assert restored.review_hash is None and restored.last_write is None


def test_verified_adoption_and_repeat(legacy):
    before = rows(legacy)
    assert tuple(row.status for row in before[1]) == STATUSES
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    with legacy.connect() as conn:
        assert conn.scalar(sa.select(Member.password_hash)) is None
        assert not conn.scalar(sa.select(Member.enabled))
        assert conn.scalar(sa.select(Member.session_version)) == 3
    assert not sa.inspect(legacy).has_table("account_links")
    assert {"password", "firebase_uid", "email_verified"}.isdisjoint(
        column["name"] for column in sa.inspect(legacy).get_columns("users")
    )
    assert sa.inspect(legacy).has_table("user_sessions")
    assert sa.inspect(legacy).has_table("auth_tokens")
    assert_current(legacy)
    assert rows(legacy) == before


def test_restored_status_check(legacy):
    before = rows(legacy)
    with legacy.begin() as conn:
        # PostgreSQL 17 parses pg_dump's array cast as individual text casts.
        conn.exec_driver_sql("""
            ALTER TABLE draft_submissions DROP CONSTRAINT draft_submission_status,
                ADD CONSTRAINT draft_submission_status CHECK (
                    status::text = ANY (ARRAY['processing'::varchar, 'succeeded'::varchar,
                        'rejected'::varchar, 'needs_review'::varchar]::text[])
                )
        """)
    command.upgrade(CONFIG, "head")
    assert_current(legacy)
    assert rows(legacy) == before


def test_deployed_directory_and_lagging_sequence(legacy):
    from sqlalchemy.orm import Session

    from src.services.accounts import invite_member

    with legacy.begin() as conn:
        conn.exec_driver_sql("""
            ALTER TABLE users ADD role text NOT NULL DEFAULT 'member',
                ADD created_at timestamptz, ADD updated_at timestamptz
        """)
        conn.exec_driver_sql("UPDATE users SET role='lead', created_at=now()")
        conn.exec_driver_sql("ALTER SEQUENCE users_id_seq RESTART WITH 1")
    before = rows(legacy)[:2]
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert_current(legacy)
    assert rows(legacy)[:2] == before
    with Session(legacy) as db:
        old = db.get_one(Member, 427)
        assert old.role == "lead" and old.created_at and old.updated_at is None
        invited, _token = invite_member(db, "other@example.org")
        db.commit()
        assert invited.id == 428 and invited.role == "member"
    assert rows(legacy)[1] == before[1]


@pytest.mark.parametrize(
    "drift",
    [
        "ALTER TABLE users ADD COLUMN extra integer",
        "ALTER TABLE users ADD role text NOT NULL DEFAULT 'member'",
        "ALTER TABLE users ADD role text NOT NULL DEFAULT 'admin', ADD created_at timestamptz, ADD updated_at timestamptz",
        "ALTER TABLE users ALTER COLUMN email TYPE varchar(256)",
        "ALTER TABLE users ALTER COLUMN name DROP NOT NULL",
        "ALTER TABLE users ALTER COLUMN id DROP DEFAULT",
        "ALTER SEQUENCE users_id_seq OWNED BY NONE",
        "DROP INDEX ix_users_email",
        "ALTER TABLE draft_submissions DROP CONSTRAINT draft_submissions_pkey",
        "ALTER TABLE draft_submissions DROP CONSTRAINT draft_submission_status, ADD CONSTRAINT draft_submission_status CHECK (status IS NOT NULL)",
        "ALTER TABLE draft_submissions DROP CONSTRAINT draft_submission_status, ADD CONSTRAINT draft_submission_status CHECK (status IN ('processing','succeeded','rejected','needs_review','extra'))",
        "ALTER TABLE draft_submissions DROP CONSTRAINT draft_submissions_user_id_fkey, ADD FOREIGN KEY (user_id) REFERENCES users(id)",
        "ALTER TABLE draft_submissions ALTER COLUMN updated_at TYPE timestamp",
    ],
)
def test_reject_drift_without_writes(legacy, drift):
    with legacy.begin() as conn:
        conn.exec_driver_sql(drift)
    before = rows(legacy)
    with pytest.raises(CommandError, match="schema drift"):
        command.upgrade(CONFIG, "head")
    assert not sa.inspect(legacy).has_table("alembic_version")
    assert rows(legacy) == before


def test_partial_schema_and_blind_stamp_fail(legacy):
    with legacy.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE draft_submissions RENAME TO unknown")
    with pytest.raises(CommandError, match="Unexpected legacy tables"):
        command.upgrade(CONFIG, "head")
    with pytest.raises(CommandError, match="never stamp"):
        command.stamp(CONFIG, "head")
    assert set(sa.inspect(legacy).get_table_names()) == {"users", "unknown"}


def test_shared_legacy_credentials_and_ambiguous_contacts_require_club_invite(legacy):
    with legacy.begin() as conn:
        for index, (email, password) in enumerate(
            [
                (" TEST@example.org ", "case-variant"),
                ("other@example.org", "shared"),
                ("third@example.org", "shared"),
                ("default_email@gmail.com", "placeholder"),
                ("invalid", "bad-address"),
                ("blank@example.org", ""),
            ]
        ):
            conn.execute(
                sa.text("""INSERT INTO users(name,email,personal_email,address,team,password)
                VALUES (:name,:email,'personal@example.org','address','team',:secret)"""),
                {"name": f"Synthetic {index}", "email": email, "secret": password},
            )
    before = rows(legacy)
    command.upgrade(CONFIG, "0008_local_auth")
    with legacy.connect() as conn:
        assert not conn.scalar(
            sa.select(sa.func.count())
            .select_from(Member)
            .where(Member.enabled | Member.password_hash.is_not(None))
        )
        assert (
            conn.scalar(
                sa.select(sa.func.count())
                .select_from(Member)
                .where(Member.login_email.is_(None))
            )
            == 4
        )
    assert rows(legacy) == before


@pytest.mark.parametrize("purpose", ["invite", "reset"])
def test_concurrent_token_redemption_succeeds_once(legacy, purpose):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from src.services.accounts import (
        consume_auth_token_and_set_password,
        create_auth_token,
    )

    command.upgrade(CONFIG, "head")
    with Session(legacy) as session:
        user = session.get_one(Member, 427)
        user.enabled = True
        if purpose == "reset":
            user.password_hash = "old"
        token = create_auth_token(session, user.id, purpose)
        session.commit()

    barrier = Barrier(2)

    def redeem(suffix):
        with Session(legacy) as session:
            barrier.wait(timeout=5)
            result = consume_auth_token_and_set_password(
                session, token, f"ValidPass{suffix}!"
            )
            session.commit()
            return result is not None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(redeem, range(2)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 1


def test_existing_queue_unchanged_by_running_drafts(legacy):
    from uuid import uuid4

    from src.db.models import Claim, ClaimDraft

    command.upgrade(CONFIG, "0003_reimbursements")
    now = datetime.now(UTC)
    with legacy.begin() as conn:
        conn.execute(
            sa.insert(Claim).values(
                reference=str(uuid4()),
                user_id=427,
                idempotency_key=str(uuid4()),
                request_hash="1" * 64,
                accepted_at=now,
                available_at=now,
                profile={"team": "Test"},
                total_cad="115.12345678",
                drive_parent="parent",
                sheet_id="sheet",
                sheet_tab="tab",
                status="needs_review",
            )
        )
        queue = conn.execute(sa.select(Claim)).all()
    before = rows(legacy)
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert_current(legacy)
    assert before == rows(legacy)
    with legacy.connect() as conn:
        assert conn.execute(sa.select(Claim)).all() == queue
        assert not conn.execute(sa.select(ClaimDraft)).all()


def test_local_auth_cutover_from_populated_account_schema(legacy):
    command.upgrade(CONFIG, "0004_claim_drafts")
    before = rows(legacy)
    with legacy.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE users SET email_verified=true, session_version=7, enabled=true"
        )
        conn.exec_driver_sql("""INSERT INTO account_links (digest,user_id,purpose,target,expires_at)
                                VALUES ('sample',427,'reset','test@example.org',now()+interval '10 minutes')""")
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert_current(legacy)
    assert rows(legacy) == before
    assert not sa.inspect(legacy).has_table("account_links")
    with legacy.connect() as conn:
        assert conn.execute(
            sa.select(
                Member.id, Member.session_version, Member.enabled, Member.password_hash
            )
        ).one() == (427, 9, False, None)


def test_firebase_directory_reactivation_is_explicit_and_keeps_owner(legacy):
    from sqlalchemy.orm import Session

    from src.services import accounts

    command.upgrade(CONFIG, "0007_firebase")
    with legacy.begin() as conn:
        conn.exec_driver_sql("""
            UPDATE users SET enabled=true, role='admin', firebase_uid='purchase:427',
                login_email=' Officer@Example.org ' WHERE id=427
        """)
        conn.exec_driver_sql("""
            INSERT INTO users(name, email, personal_email, team, address, login_email)
            VALUES ('A','a@example.org','','','','duplicate@example.org'),
                   ('B','b@example.org','','','','DUPLICATE@example.org')
        """)
    before = rows(legacy)
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert_current(legacy)
    assert rows(legacy) == before
    with Session(legacy) as db:
        user = db.get_one(Member, 427)
        assert user.role == "member" and not user.enabled
        assert user.login_email == "officer@example.org"
        assert db.scalars(
            sa.select(Member.login_email).where(Member.id != 427)
        ).all() == [
            None,
            None,
        ]
        with pytest.raises(accounts.AccountError):
            accounts.create_member_reset_token(db, user.id)
        accounts.set_member_enabled(db, user.id, True)
        _, token = accounts.create_member_reset_token(db, user.id)
        db.commit()
        activated = accounts.consume_auth_token_and_set_password(
            db, token, "SyntheticFirstLogin"
        )
        assert activated and activated.id == 427
        db.commit()
        member = accounts.authenticate_password(
            db, "officer@example.org", "SyntheticFirstLogin"
        )
        assert member and member.id == 427
    assert rows(legacy) == before


def test_two_simultaneous_demotions_keep_an_admin(db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from src.services import accounts

    command.upgrade(CONFIG, "head")
    with Session(db) as session:
        ids = []
        for address in ("first@example.org", "second@example.org"):
            user, _ = accounts.invite_member(session, address)
            user.role = "admin"
            user.password_hash = "synthetic"
            ids.append(user.id)
        session.commit()
    barrier = Barrier(2)

    def demote(member_id):
        with Session(db) as session:
            barrier.wait(timeout=5)
            try:
                accounts.set_member_role(session, member_id, "member")
                session.commit()
                return True
            except accounts.AccountError:
                return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(demote, ids)) == [False, True]
    with Session(db) as session:
        assert session.scalars(
            sa.select(Member.role).where(Member.role == "admin")
        ).all() == ["admin"]


@pytest.mark.parametrize("change", ["profile", "password", "disable_then_enable"])
def test_login_does_not_lock_during_hash_or_accept_revoked_credentials(
    db, monkeypatch, change
):
    from sqlalchemy.orm import Session

    from src.services import accounts

    command.upgrade(CONFIG, "head")
    address = "login@example.org"
    with Session(db) as session:
        user, invite = accounts.invite_member(session, address)
        member_id = user.id
        accounts.consume_auth_token_and_set_password(
            session, invite, "OriginalPassphrase"
        )
        reset = accounts.create_auth_token(session, member_id, "reset")
        session.commit()

    verify = accounts._verify_hash

    def during_verification(encoded, candidate):
        # A second connection must be able to write before verification finishes.
        with Session(db) as writer:
            member = writer.scalars(
                sa.select(Member)
                .where(Member.id == member_id)
                .with_for_update(nowait=True)
            ).one()
            if change == "profile":
                member.name = "Updated"
            elif change == "password":
                assert accounts.consume_auth_token_and_set_password(
                    writer, reset, "NewPassphrase"
                )
            else:
                accounts.set_member_enabled(writer, member_id, False)
                accounts.set_member_enabled(writer, member_id, True)
            writer.commit()
        return verify(encoded, candidate)

    with Session(db) as reader:
        original = reader.get_one(Member, member_id)
        with monkeypatch.context() as patch:
            patch.setattr(accounts, "_verify_hash", during_verification)
            result = accounts.authenticate_password(
                reader, address, "OriginalPassphrase"
            )
        if change == "profile":
            assert result is original and result.name == "Updated"
        else:
            assert result is None
        reader.commit()
        if change == "password":
            assert accounts.authenticate_password(reader, address, "NewPassphrase")


def test_profile_cleanup_preserves_identity_and_files(legacy):
    command.upgrade(CONFIG, "0010_draft_fields")
    with legacy.begin() as conn:
        conn.exec_driver_sql("""
            UPDATE users SET name=' default_name ', email='default_email@gmail.com',
                personal_email='default_email@gmail.com', address='Please update your address',
                team='Please update your team', login_email='real@example.org'
        """)
    before = rows(legacy)
    command.upgrade(CONFIG, "head")
    after = rows(legacy)
    (member,) = after[0]
    assert member[1:6] == ("", "", "", "", "")
    assert member[6:] == before[0][0][6:]
    assert after[1:] == before[1:]
    with legacy.connect() as conn:
        assert conn.scalar(sa.select(Member.login_email)) == "real@example.org"

    command.downgrade(CONFIG, "0010_draft_fields")
    assert rows(legacy) == after
