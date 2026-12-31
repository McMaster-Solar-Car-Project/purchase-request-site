from functools import cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from src.core.settings import get_settings
from src.db.models import (
    AuthToken,
    Base,
    Claim,
    ClaimDraft,
    DeliveryAudit,
    DeliveryStep,
    Document,
    LegacySubmission,
    LineItemRecord,
    Member,
    MemberSession,
    ReceiptRecord,
    normalize_postgres_url,
)

__all__ = [
    "AuthToken",
    "Base",
    "LegacySubmission",
    "SessionLocal",
    "Member",
    "MemberSession",
    "check_database",
    "engine",
    "get_db",
]


def _resolve_database_url() -> str:
    settings = get_settings()
    settings.require_test_database()
    raw_url = settings.database_url
    if raw_url:
        return normalize_postgres_url(raw_url)
    if settings.is_testing:
        return "sqlite:////tmp/purchase_request_site_pytest.sqlite3"
    raise ValueError("❌ Database URL not set. Provide DATABASE_URL.")


DATABASE_URL = _resolve_database_url()

engine = create_engine(
    DATABASE_URL,
    hide_parameters=True,
    pool_pre_ping=True,
    pool_recycle=300,
)

# Session factory
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


def get_db():
    """Yield a database session (for use as a FastAPI dependency)."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@cache
def migration_head() -> str:
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    head = ScriptDirectory.from_config(config).get_current_head()
    if not head:
        raise RuntimeError("No Alembic head in this image")
    return head


def check_database() -> None:
    """Read the release revision and verify access to the mapped columns."""
    with engine.connect() as connection:
        versions = connection.scalars(text("SELECT version_num FROM alembic_version"))
        if versions.all() != [migration_head()]:
            raise RuntimeError("Database is not at this release's Alembic head")
        for table in (
            Member,
            MemberSession,
            AuthToken,
            LegacySubmission,
            Claim,
            ReceiptRecord,
            LineItemRecord,
            Document,
            DeliveryStep,
            ClaimDraft,
            DeliveryAudit,
        ):
            connection.execute(select(table).limit(0))
