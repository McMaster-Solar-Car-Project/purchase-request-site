"""Exercise PostgreSQL row locks and single-use account links."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from src.db.models import Member
from src.services import accounts


@pytest.fixture(autouse=True)
def migrate(db):
    command.upgrade(Config("alembic.ini"), "head")


@pytest.mark.parametrize("purpose", ["invite", "reset"])
def test_concurrent_token_redemption_succeeds_once(db, purpose):
    with Session(db) as session:
        user, token = accounts.invite_member(session, "member@example.org")
        if purpose == "reset":
            user.password_hash = "old"
            token = accounts.create_auth_token(session, user.id, purpose)
        session.commit()

    barrier = Barrier(2)

    def redeem(suffix):
        with Session(db) as session:
            barrier.wait(timeout=5)
            result = accounts.consume_auth_token_and_set_password(
                session, token, f"ValidPass{suffix}!"
            )
            session.commit()
            return result is not None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(redeem, range(2)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 1


def test_reactivation_requires_approval_and_keeps_member_id(db):
    with Session(db) as session:
        member, _ = accounts.invite_member(session, "officer@example.org")
        member_id = member.id
        accounts.set_member_enabled(session, member_id, False)
        session.commit()
        with pytest.raises(accounts.AccountError):
            accounts.create_member_reset_token(session, member_id)
        accounts.set_member_enabled(session, member_id, True)
        _, token = accounts.create_member_reset_token(session, member_id)
        session.commit()
        activated = accounts.consume_auth_token_and_set_password(
            session, token, "SyntheticFirstLogin"
        )
        assert activated and activated.id == member_id
        session.commit()
        signed_in = accounts.authenticate_password(
            session, "officer@example.org", "SyntheticFirstLogin"
        )
        assert signed_in and signed_in.id == member_id


def test_two_simultaneous_demotions_keep_an_admin(db):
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
