"""Alembic environment: migrates the database named by DATABASE_URL (or the URL SpecForge passes in)."""
from alembic import context
from sqlalchemy import create_engine

from specforge.config import Settings
from specforge.store import Base

config = context.config
url = config.attributes.get("connection_url") or Settings().database_url


def run_migrations_offline() -> None:
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(url)
    with engine.connect() as connection:
        # Batch mode lets ALTER TABLE migrations work on SQLite as well as PostgreSQL.
        context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
