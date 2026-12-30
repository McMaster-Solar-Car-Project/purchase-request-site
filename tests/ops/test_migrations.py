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
        ).scalars().all() == ["0004_claim_drafts"]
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
    with legacy.connect() as conn:
        first = conn.scalar(sa.select(User.password_hash))
    command.upgrade(CONFIG, "head")
    from src.core.identity import verify_password

    assert first and first.startswith("$argon2id$") and verify_password(first, "unused")
    with legacy.connect() as conn:
        assert first == conn.scalar(sa.select(User.password_hash))
        assert not conn.scalar(sa.select(User.email_verified))
    assert "password" not in {
        column["name"] for column in sa.inspect(legacy).get_columns("users")
    }
    assert_current(legacy)
    assert rows(legacy) == before


@pytest.mark.parametrize(
    "drift",
    [
        "ALTER TABLE users ADD COLUMN extra integer",
        "ALTER TABLE users ALTER COLUMN email TYPE varchar(256)",
        "ALTER TABLE users ALTER COLUMN name DROP NOT NULL",
        "ALTER TABLE users ALTER COLUMN id DROP DEFAULT",
        "ALTER SEQUENCE users_id_seq OWNED BY NONE",
        "DROP INDEX ix_users_email",
        "ALTER TABLE draft_submissions DROP CONSTRAINT draft_submissions_pkey",
        "ALTER TABLE draft_submissions DROP CONSTRAINT draft_submission_status, ADD CONSTRAINT draft_submission_status CHECK (status IS NOT NULL)",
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
            .where(User.enabled | User.email_verified)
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


def test_simultaneous_resets_only_commit_once(db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from src.core.identity import verify_password
    from src.services import account_mail, accounts

    command.upgrade(CONFIG, "head")
    monkeypatch.setattr(account_mail, "notify", lambda *_: None)
    with Session(db) as session:
        user = User(
            name="Concurrent",
            email="finance@example.org",
            login_email="login@example.org",
            enabled=True,
            email_verified=True,
            personal_email="other@example.org",
            team="Test",
            address="123",
        )
        session.add(user)
        session.flush()
        token = accounts.issue_link(session, user, "reset", "login@example.org")
    barrier = Barrier(2)
    lock = accounts.locked_user

    def synchronized_lock(session, user_id):
        barrier.wait(timeout=10)
        return lock(session, user_id)

    monkeypatch.setattr(accounts, "locked_user", synchronized_lock)

    def consume(index):
        password = f"synthetic new password {index}"
        with Session(db) as session:
            try:
                accounts.consume_link(session, "reset", token, password, password)
            except ValueError as exc:
                assert str(exc) == accounts.INVALID_LINK
                return None
        return password

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [outcome for outcome in pool.map(consume, range(2)) if outcome]
    assert len(winners) == 1
    with Session(db) as session:
        assert verify_password(
            session.scalar(sa.select(User.password_hash)), winners[0]
        )
        assert session.scalar(sa.select(User.session_version)) == 2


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
