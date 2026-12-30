"""Run via smoke.sh against its private, throwaway PostgreSQL 16 server."""

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.util import CommandError

from src.db.models import DraftSubmission, User

CONFIG = Config("alembic.ini")
STATUSES = ("processing", "succeeded", "rejected", "needs_review")


def rows(db):
    with db.connect() as conn:
        return (
            conn.execute(
                sa.select(
                    User.id,
                    User.name,
                    User.email,
                    User.personal_email,
                    User.team,
                    User.address,
                    User.signature_data,
                    User.void_cheque,
                ).order_by(User.id)
            ).all(),
            conn.execute(
                sa.select(DraftSubmission).order_by(DraftSubmission.draft_id)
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
                sa.insert(DraftSubmission).values(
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
        ).scalars().all() == ["0007_firebase"]
    command.check(CONFIG)


def test_empty_and_repeat(db):
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert_current(db)
    assert rows(db)[:2] == ([], [])


def test_verified_adoption_and_repeat(legacy):
    before = rows(legacy)
    assert tuple(row.status for row in before[1]) == STATUSES
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    with legacy.connect() as conn:
        assert conn.scalar(sa.select(User.firebase_uid)) is None
        assert not conn.scalar(sa.select(User.enabled))
        assert conn.scalar(sa.select(User.session_version)) == 2
    assert not sa.inspect(legacy).has_table("account_links")
    assert {"password", "password_hash", "email_verified"}.isdisjoint(
        column["name"] for column in sa.inspect(legacy).get_columns("users")
    )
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

    from src.services.accounts import Identity, authorize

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
        assert authorize(db, Identity("user_old", 10, "new@example.org", 427)) == (
            427,
            2,
        )
        old = db.get_one(User, 427)
        assert old.role == "lead" and old.created_at and old.updated_at is None
        assert authorize(db, Identity("user_new", 10, "other@example.org", "new")) == (
            428,
            1,
        )
        assert db.get_one(User, 428).role == "member"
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
    command.upgrade(CONFIG, "head")
    with legacy.connect() as conn:
        assert not conn.scalar(
            sa.select(sa.func.count())
            .select_from(User)
            .where(User.enabled | User.firebase_uid.is_not(None))
        )
        assert (
            conn.scalar(
                sa.select(sa.func.count())
                .select_from(User)
                .where(User.login_email.is_(None))
            )
            == 4
        )
    assert rows(legacy) == before


def test_concurrent_first_sign_ins_share_one_profile(db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from src.services.accounts import Identity, authorize

    command.upgrade(CONFIG, "head")
    barrier = Barrier(2)
    identity = Identity("console-user", 10, "new@example.org", "new")

    def login():
        with Session(db) as session:
            barrier.wait(timeout=5)
            return authorize(session, identity)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(login), pool.submit(login)
        assert first.result() == second.result()
    with Session(db) as session:
        member = session.scalars(sa.select(User)).one()
        assert member.firebase_uid == identity.subject and member.enabled


def test_concurrent_approvals_bind_only_once(legacy):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import HTTPException
    from sqlalchemy.orm import Session

    from src.services.accounts import Identity, authorize

    command.upgrade(CONFIG, "head")
    barrier = Barrier(2)

    def link(number):
        with Session(legacy) as session:
            identity = Identity(f"user_{number}", 10, "test@example.org", 427)
            barrier.wait(timeout=5)
            try:
                return authorize(session, identity)
            except HTTPException as exc:
                assert exc.status_code == 403
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(link, range(2)))
    assert outcomes.count((427, 2)) == 1
    assert outcomes.count(None) == 1


def test_existing_queue_unchanged_by_running_drafts(legacy):
    from uuid import uuid4

    from src.db.models import ClaimDraft, Reimbursement

    command.upgrade(CONFIG, "0003_reimbursements")
    now = datetime.now(UTC)
    with legacy.begin() as conn:
        conn.execute(
            sa.insert(Reimbursement).values(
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
        queue = conn.execute(sa.select(Reimbursement)).all()
    before = rows(legacy)
    command.upgrade(CONFIG, "head")
    command.upgrade(CONFIG, "head")
    assert_current(legacy)
    assert before == rows(legacy)
    with legacy.connect() as conn:
        assert conn.execute(sa.select(Reimbursement)).all() == queue
        assert not conn.execute(sa.select(ClaimDraft)).all()


def test_firebase_cutover_from_populated_account_schema(legacy):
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
            sa.select(User.id, User.session_version, User.enabled, User.firebase_uid)
        ).one() == (427, 8, False, None)
