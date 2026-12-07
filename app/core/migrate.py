"""Bring the database to the latest schema with Alembic (replaces Base.metadata.create_all).

Three cases:
- new, empty database          -> run all migrations
- database made before migrations existed (tables created by create_all, no `alembic_version`)
                               -> create any baseline tables it is missing, mark it as baseline 0001, then upgrade
- already migrated database    -> run only the new migrations
"""
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text

from app.core.config import settings
from app.core.database import Base, engine

log = logging.getLogger("qc.migrate")

BASELINE = "0001"
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
_ADDED_AFTER_BASELINE = {("check_results", "sample_no"), ("purchase_orders", "size_codes"),
                         ("evidence", "discarded_at"), ("evidence", "discarded_by_id"), ("evidence", "discard_reason"),
                         ("reference_assets", "features"), ("inspections", "session_code"), ("evidence", "phash"), ("inspections", "vendor_geo")}   # columns later migrations add; never pre-create them
_TABLES_AFTER_BASELINE = {"check_documents", "agent_jobs", "background_jobs", "vendor_sites"}             # tables later migrations create


STARTUP_LOCK_KEY = 815_402_731   # any fixed number; the same in every API process


@contextmanager
def startup_lock(bind: Engine | None = None) -> Iterator[None]:
    """One process at a time runs the migrations and the demo seed.

    Several API processes starting together (uvicorn --workers, scaled containers) all ran them at once:
    3 of 4 crashed on startup with "duplicate key ... alembic_version" (multi-process test, 2026-12-02).
    PostgreSQL: a session advisory lock - the others wait, then find everything done. SQLite (single
    server) has no such lock; start API processes one by one there."""
    bind = bind or engine
    if bind.dialect.name != "postgresql":
        yield
        return
    with bind.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": STARTUP_LOCK_KEY})
        conn.commit()
        try:
            yield
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": STARTUP_LOCK_KEY})
            conn.commit()


def _config() -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ALEMBIC_INI.parent / "migrations"))
    return cfg


def upgrade_database(bind: Engine | None = None) -> None:
    import app.models  # noqa: F401  (all tables on Base.metadata)
    bind = bind or engine
    schema = settings.db_schema or None
    existing = set(inspect(bind).get_table_names(schema=schema))
    cfg = _config()
    with bind.begin() as connection:
        cfg.attributes["connection"] = connection
        if existing and "alembic_version" not in existing:
            missing = [t for name, t in Base.metadata.tables.items()
                       if name not in existing and name not in _TABLES_AFTER_BASELINE]
            if any((t.name, c.name) in _ADDED_AFTER_BASELINE for t in missing for c in t.columns):
                raise RuntimeError("Unexpected database state: core tables missing - restore a backup or start fresh")
            if missing:
                log.info("creating tables missing from the baseline: %s", [t.name for t in missing])
                Base.metadata.create_all(connection, tables=missing)
            log.info("existing database without migration history: marking it as baseline %s", BASELINE)
            command.stamp(cfg, BASELINE)
        command.upgrade(cfg, "head")
