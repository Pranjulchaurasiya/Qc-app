"""Alembic environment: uses the app's DATABASE_URL / DB_SCHEMA and the SQLAlchemy models."""
from alembic import context
from sqlalchemy import text

import app.models  # noqa: F401  (registers every table on Base.metadata)
from app.core.config import settings
from app.core.database import Base, engine

target_metadata = Base.metadata
SCHEMA = settings.db_schema or None


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it (for a DBA to review)."""
    context.configure(url=settings.database_url, target_metadata=target_metadata, literal_binds=True,
                      render_as_batch=settings.database_url.startswith("sqlite"), version_table_schema=SCHEMA)
    with context.begin_transaction():
        if SCHEMA and settings.database_url.startswith("postgresql"):   # the script must create tables in the schema too
            context.execute(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"')
            context.execute(f'SET search_path TO "{SCHEMA}"')
        context.run_migrations()


def _migrate(connection) -> None:
    if SCHEMA and connection.dialect.name == "postgresql":
        connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"'))
    context.configure(connection=connection, target_metadata=target_metadata,
                      render_as_batch=connection.dialect.name == "sqlite",   # SQLite cannot ALTER most things
                      version_table_schema=SCHEMA)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    given = context.config.attributes.get("connection")   # app start-up / tests pass their own connection
    if given is not None:
        _migrate(given)
        return
    with engine.connect() as connection:
        _migrate(connection)
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
