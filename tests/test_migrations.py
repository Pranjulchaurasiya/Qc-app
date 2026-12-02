"""Alembic migrations: new databases, databases made before migrations existed, and repeated runs.
Each test uses its own temporary SQLite file."""
import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from alembic.script import ScriptDirectory

from app.core.migrate import BASELINE, _config, upgrade_database

HEAD = ScriptDirectory.from_config(_config()).get_current_head()


@pytest.fixture(autouse=True)
def _sqlite_only(monkeypatch):
    """These tests build their own SQLite files; a PostgreSQL schema from TEST_DATABASE_URL must not apply."""
    from app.core.config import settings
    monkeypatch.setattr(settings, "db_schema", "")


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")
    yield eng
    eng.dispose()


def _upgrade_to(eng, revision):
    cfg = _config()
    with eng.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, revision)


def _version(eng):
    with eng.connect() as conn:
        return conn.execute(text("select version_num from alembic_version")).scalar()


def _columns(eng, table):
    return {c["name"] for c in inspect(eng).get_columns(table)}


def test_new_database_gets_every_table(engine):
    upgrade_database(engine)
    tables = set(inspect(engine).get_table_names())
    assert {"users", "purchase_orders", "inspections", "check_results", "evidence", "po_suppliers",
            "asn_shipments", "check_documents", "alembic_version"} <= tables
    assert "sample_no" in _columns(engine, "check_results")
    assert _version(engine) == HEAD


def _old_database(engine, drop_tables=()):
    """A database as `create_all` made it before migrations: baseline schema, no migration history."""
    _upgrade_to(engine, BASELINE)
    with engine.begin() as conn:
        conn.execute(text("drop table alembic_version"))
        for t in drop_tables:
            conn.execute(text(f"drop table {t}"))
        conn.execute(text("insert into users (id, username, full_name, password_hash, role, active) "
                          "values (1, 'v', 'V', 'x', 'vendor', 1)"))
        conn.execute(text("insert into purchase_orders (id, po_number, vendor_code, article_number, style_number, "
                          "color_name, mc, barcode_number, taffeta_number, sizes, size_chart, packing_norms, order_qty) "
                          "values (1, 'P', 'V', 'A', 'S', 'RED', 'M', '1', '2', '[]', '{}', '{}', 0)"))
        conn.execute(text("insert into inspections (id, po_id, vendor_user_id, color_name, size, inspection_type, "
                          "status, created_at, decision_note, exception_recorded) "
                          "values (1, 1, 1, 'RED', 'M', 'bulk_final', 'in_progress', '2026-11-25', '', 0)"))
        conn.execute(text("insert into check_results (id, inspection_id, check_no, status, expected_value, "
                          "observed_value, reason, reviewer_comment, corrective_action, updated_at) "
                          "values (1, 1, 8, 'pass', '', '', '', '', '', '2026-11-25')"))


def test_existing_database_is_marked_baseline_and_keeps_its_data(engine):
    _old_database(engine)
    upgrade_database(engine)
    assert _version(engine) == HEAD
    with engine.connect() as conn:   # old rows survive and get sample 1
        assert conn.execute(text("select check_no, status, sample_no from check_results")).one() == (8, "pass", 1)


def test_older_database_missing_new_tables_gets_them(engine):
    _old_database(engine, drop_tables=("po_suppliers", "asn_shipments"))   # made before those tables existed
    upgrade_database(engine)
    assert {"po_suppliers", "asn_shipments"} <= set(inspect(engine).get_table_names())
    assert _version(engine) == HEAD


def test_running_twice_changes_nothing(engine):
    upgrade_database(engine)
    upgrade_database(engine)
    assert _version(engine) == HEAD


def test_downgrade_removes_sample_no(engine):
    upgrade_database(engine)
    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, BASELINE)
    assert "sample_no" not in _columns(engine, "check_results")
