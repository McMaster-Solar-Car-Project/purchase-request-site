"""Run migrations with only DATABASE_URL, even in production."""

import os

from alembic import context
from alembic.util import CommandError
from sqlalchemy import create_engine, pool

from src.db.models import Base, normalize_postgres_url


def disallow_stamp(ctx, step, heads, run_args) -> None:
    if step.is_stamp:
        raise CommandError("Use upgrade head for verified adoption, never stamp")


def run_migrations() -> None:
    if context.is_offline_mode():
        raise CommandError("Schema verification requires a database connection")
    url = normalize_postgres_url(os.environ.get("DATABASE_URL", "").strip())
    if not url.startswith("postgresql+psycopg://"):
        raise CommandError("Set DATABASE_URL to a PostgreSQL connection URL")
    engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    with engine.begin() as connection:
        context.configure(
            connection=connection,
            target_metadata=Base.metadata,
            compare_server_default=True,
            on_version_apply=disallow_stamp,
        )
        context.run_migrations()


run_migrations()
