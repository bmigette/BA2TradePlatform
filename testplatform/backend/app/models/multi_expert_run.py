"""MultiExpertRun: one multi-expert backtest launched from the UI (docs/MULTI-EXPERT-BACKTEST.md).

The run itself is ``app.services.backtest.multi_expert.run_multi_expert`` executed in a CHILD process
(``multi_expert_worker.py`` on the single-worker multi-expert queue); ``report`` is the dict
``assemble_report`` returns, stored unchanged (JSON-normalised exactly as the CLI writes it). The
headline columns are copied from the report when the run completes so the list never reads it.
Migration 035 mirrors this table.

Deliberately NOT re-exported from ``app.models``: nothing on the GA trial path, the engine or a worker
imports this module (the serve master's router and the run's own child process do).

Small columns first, the two JSON documents LAST: a list query selects only the small columns and
SQLite then never reads the (possibly large) ``report`` blob (same rule as backtests and
walk_forward_runs).
"""
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, JSON, String, Text
from sqlalchemy.sql import func

from .database import Base

MULTI_EXPERT_STATUSES = ("pending", "running", "completed", "failed", "cancelled")
MULTI_EXPERT_ACTIVE = ("pending", "running")
MULTI_EXPERT_TERMINAL = ("completed", "failed", "cancelled")


class MultiExpertRun(Base):
    __tablename__ = "multi_expert_runs"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    status = Column(String(16), nullable=False)
    # From the parsed spec at creation (parse_spec): the window, the members, the share total.
    window_start = Column(String(10), nullable=True)
    window_end = Column(String(10), nullable=True)
    initial_cash = Column(Float, nullable=True)
    member_count = Column(Integer, nullable=True)
    member_labels = Column(JSON, nullable=True)
    total_share_pct = Column(Float, nullable=True)
    oversubscribed = Column(Boolean, nullable=True)
    # From the report at completion: report["combined"] and report["standalone"]["gap"].
    total_return = Column(Float, nullable=True)
    max_drawdown = Column(Float, nullable=True)
    annualized_return = Column(Float, nullable=True)       # the CAR
    profit = Column(Float, nullable=True)
    final_equity = Column(Float, nullable=True)
    total_trades = Column(Integer, nullable=True)
    gap_total_return = Column(Float, nullable=True)
    gap_profit = Column(Float, nullable=True)
    gap_max_drawdown = Column(Float, nullable=True)
    gap_annualized_return = Column(Float, nullable=True)
    # A failed run's reason (a refusal's message, or the exception and its traceback).
    error = Column(Text, nullable=True)
    task_id = Column(String(64), nullable=True)
    # The pid of the run's child process (multi_expert_worker.py), written by the child itself while it
    # runs and cleared when it ends: a restarted master terminates a recorded orphan before it starts
    # the queue (multi_expert_runs.terminate_orphan_workers).
    worker_pid = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    spec = Column(JSON, nullable=True)
    report = Column(JSON, nullable=True)

    def __repr__(self):
        return f"<MultiExpertRun(id={self.id}, name={self.name!r}, status={self.status!r})>"
