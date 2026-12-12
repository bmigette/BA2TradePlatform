"""Migration 035: the `multi_expert_runs` table (multi-expert backtests launched from the UI).

The migration must create exactly the table the model declares, be idempotent, add the columns an
earlier shape lacks without touching its rows, leave every other table alone, and the serve master's
reconcile must converge a DB without the table."""
import importlib.util
import sqlite3
from pathlib import Path

import pytest

MIGRATION_PATH = (Path(__file__).resolve().parent.parent / "db_migrate" / "035_add_multi_expert_runs.py")


def _load():
    spec = importlib.util.spec_from_file_location("migration_035", MIGRATION_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _old_db(tmp_path):
    """A DB with the pre-035 schema (create_all minus the new table) and one strategy row."""
    from sqlalchemy import create_engine
    from app.models.database import Base
    import app.models  # noqa: F401
    path = tmp_path / "old.sqlite"
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng, tables=[t for n, t in Base.metadata.tables.items()
                                          if n != "multi_expert_runs"])
    eng.dispose()
    c = sqlite3.connect(path)
    c.execute("INSERT INTO strategies (id, name) VALUES (1, 's')")
    c.commit()
    c.close()
    return path


def _columns(cur, table):
    cur.execute(f"PRAGMA table_info({table})")
    return [r[1] for r in cur.fetchall()]


def test_upgrade_creates_the_model_table_once_and_touches_nothing_else(tmp_path):
    from app.models.multi_expert_run import MultiExpertRun
    m = _load()
    conn = sqlite3.connect(_old_db(tmp_path))
    cur = conn.cursor()
    before = _columns(cur, "strategies")
    assert m.upgrade(cur, conn) is True
    assert m.upgrade(cur, conn) is False                       # idempotent
    assert _columns(cur, "multi_expert_runs") == [c.name for c in MultiExpertRun.__table__.columns]
    assert _columns(cur, "strategies") == before
    cur.execute("SELECT id, name FROM strategies")
    assert cur.fetchall() == [(1, "s")]
    conn.close()


def test_upgrade_adds_the_columns_an_earlier_shape_lacks_and_keeps_its_rows(tmp_path):
    from app.models.multi_expert_run import MultiExpertRun
    m = _load()
    conn = sqlite3.connect(_old_db(tmp_path))
    cur = conn.cursor()
    cur.execute("CREATE TABLE multi_expert_runs (id INTEGER PRIMARY KEY, name VARCHAR(255) NOT NULL, "
                "status VARCHAR(16) NOT NULL, report JSON)")
    cur.execute("INSERT INTO multi_expert_runs (name, status, report) VALUES ('old', 'completed', '{}')")
    conn.commit()
    assert m.upgrade(cur, conn) is True
    assert set(_columns(cur, "multi_expert_runs")) == {c.name for c in MultiExpertRun.__table__.columns}
    cur.execute("SELECT name, status, report, spec FROM multi_expert_runs")
    assert cur.fetchall() == [("old", "completed", "{}", None)]
    assert m.upgrade(cur, conn) is False
    conn.close()


def test_a_table_without_its_core_is_refused(tmp_path):
    m = _load()
    conn = sqlite3.connect(_old_db(tmp_path))
    cur = conn.cursor()
    cur.execute("CREATE TABLE multi_expert_runs (id INTEGER PRIMARY KEY, label TEXT)")
    with pytest.raises(RuntimeError, match="core column"):
        m.upgrade(cur, conn)
    conn.close()


def test_the_master_reconcile_converges_a_db_without_the_table(tmp_path):
    from sqlalchemy import create_engine
    from app.models.database import reconcile_multi_expert_tables
    from app.models.multi_expert_run import MultiExpertRun
    eng = create_engine(f"sqlite:///{_old_db(tmp_path)}")
    try:
        assert reconcile_multi_expert_tables(eng) is True
        assert reconcile_multi_expert_tables(eng) is False
        with eng.connect() as c:
            cols = [r[1] for r in c.exec_driver_sql("PRAGMA table_info(multi_expert_runs)")]
        assert cols == [col.name for col in MultiExpertRun.__table__.columns]
    finally:
        eng.dispose()


def test_downgrade_drops_only_the_new_table(tmp_path):
    m = _load()
    conn = sqlite3.connect(_old_db(tmp_path))
    cur = conn.cursor()
    m.upgrade(cur, conn)
    assert m.downgrade(cur, conn) is True
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='multi_expert_runs'")
    assert cur.fetchone() is None
    cur.execute("SELECT COUNT(*) FROM strategies")
    assert cur.fetchone() == (1,)
    conn.close()
