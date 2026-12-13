"""
Migration 035: add the `multi_expert_runs` table (multi-expert backtests launched from the UI).

One row per run: its name, the spec (JSON), status, the headline figures copied from the report, the
error text of a failed run, the task-queue task id, the run's child pid while it runs, the timestamps and the full report (JSON, the
dict `assemble_report` returns). See app.models.multi_expert_run.

Every starting state converges on the same schema, idempotently: no table (created), a table from an
EARLIER version of this migration (each missing column added with ALTER TABLE ADD COLUMN: no table
rewrite, existing rows keep NULL), or the current shape (nothing to do). A fresh DB gets the same
columns from `Base.metadata.create_all` once the model is imported (pinned by
tests/test_migration_035.py). The serve master runs this upgrade on start
(`reconcile_multi_expert_tables`); `init_db()` does NOT (workers and the CLI never use the table).
No other table is touched. House pattern: 034.
"""

TABLE = "multi_expert_runs"

#: Every column, in model order: (name, SQLite declaration). Any column missing from an existing
#: table is ADDED (all but the core are nullable).
_COLUMNS = [
    ("id", "INTEGER PRIMARY KEY"),
    ("name", "VARCHAR(255) NOT NULL"),
    ("status", "VARCHAR(16) NOT NULL"),
    ("window_start", "VARCHAR(10)"),
    ("window_end", "VARCHAR(10)"),
    ("initial_cash", "FLOAT"),
    ("member_count", "INTEGER"),
    ("member_labels", "JSON"),
    ("total_share_pct", "FLOAT"),
    ("oversubscribed", "BOOLEAN"),
    ("total_return", "FLOAT"),
    ("max_drawdown", "FLOAT"),
    ("annualized_return", "FLOAT"),
    ("profit", "FLOAT"),
    ("final_equity", "FLOAT"),
    ("total_trades", "INTEGER"),
    ("gap_total_return", "FLOAT"),
    ("gap_profit", "FLOAT"),
    ("gap_max_drawdown", "FLOAT"),
    ("gap_annualized_return", "FLOAT"),
    ("error", "TEXT"),
    ("task_id", "VARCHAR(64)"),
    ("worker_pid", "INTEGER"),
    ("created_at", "DATETIME DEFAULT CURRENT_TIMESTAMP"),
    ("started_at", "DATETIME"),
    ("finished_at", "DATETIME"),
    ("spec", "JSON"),
    ("report", "JSON"),
]

#: The core a table must already have for the ADD COLUMN path (NOT NULL columns cannot be added).
_CORE = {"id", "name", "status"}

_INDEX = "CREATE INDEX IF NOT EXISTS ix_multi_expert_runs_id ON multi_expert_runs (id)"


def _table_exists(cursor, name):
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return cursor.fetchone() is not None


def _columns(cursor, table):
    cursor.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in cursor.fetchall()}


def upgrade(cursor, conn):
    """Create the table or add its missing columns. Returns True when something changed."""
    changed = []
    if not _table_exists(cursor, TABLE):
        cursor.execute(f"CREATE TABLE {TABLE} (\n    "
                       + ",\n    ".join(f"{n} {d}" for n, d in _COLUMNS) + "\n)")
        changed.append(f"created {TABLE}")
    else:
        have = _columns(cursor, TABLE)
        missing_core = sorted(_CORE - have)
        if missing_core:
            raise RuntimeError(f"{TABLE} lacks core column(s) {missing_core}: not a shape this "
                               f"migration knows; inspect the table before migrating")
        for name, decl in _COLUMNS:
            if name not in have:
                # SQLite's ADD COLUMN refuses a non-constant default: an added created_at stays NULL.
                decl = decl.replace(" DEFAULT CURRENT_TIMESTAMP", "")
                cursor.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {decl}")
                changed.append(f"added {TABLE}.{name}")
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_multi_expert_runs_id'")
    if cursor.fetchone() is None:
        cursor.execute(_INDEX)
        changed.append("created index ix_multi_expert_runs_id")
    conn.commit()
    print("  - " + ("; ".join(changed) if changed else f"{TABLE} up to date; nothing to do"))
    return bool(changed)


def downgrade(cursor, conn):
    present = _table_exists(cursor, TABLE)
    if present:
        cursor.execute(f"DROP TABLE {TABLE}")
    conn.commit()
    return present
