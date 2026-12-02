from collections.abc import Generator

from sqlalchemy import MetaData, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings

IS_SQLITE = settings.database_url.startswith("sqlite")

if IS_SQLITE:
    _connect_args = {"check_same_thread": False}
elif settings.db_schema:
    # PostgreSQL / Supabase: QC tables live in their own schema (e.g. "qc"), never mixed with SRM tables
    _connect_args = {"options": f"-csearch_path={settings.db_schema}"}
else:
    _connect_args = {}
IN_MEMORY = settings.database_url in ("sqlite://", "sqlite:///:memory:")
_pool_args = {} if IN_MEMORY else {"pool_size": settings.db_pool_size, "max_overflow": settings.db_max_overflow,
                                   "pool_timeout": settings.db_pool_timeout}
engine = create_engine(settings.database_url, connect_args=_connect_args, pool_pre_ping=not IS_SQLITE, **_pool_args)


if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record) -> None:
        """WAL lets the live agent write while the API reads; busy_timeout waits instead of 'database is locked'."""
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")   # ignored for in-memory databases
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

# Stable constraint names, so migrations can find and change them later on any database.
NAMING = {"ix": "ix_%(column_0_label)s", "uq": "uq_%(table_name)s_%(column_0_name)s",
          "ck": "ck_%(table_name)s_%(constraint_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
          "pk": "pk_%(table_name)s"}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
