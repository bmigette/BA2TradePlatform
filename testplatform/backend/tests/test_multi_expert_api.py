"""Multi-expert API (/api/multi-expert, plan docs/plans/2026-12-12-multi-expert-ui-plan.md Task 1).

A spec refusal is HTTP 400 with the refusal's message and nothing is created or queued; a created run
is executed by the task handler (``run_multi_expert`` STUBBED: no real backtest runs here) and stores
the report or the error; the list omits the report; cancel / delete honour the run's state; the live
views read a fixture trade DB read-only and never return a credential.

Uses the module-level engine (the package conftest points DATABASE_URL at a throwaway sqlite): the
routes, the handler and the worker all open their own sessions on it, as in production."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from app.services import multi_expert_runs as R
from app.services.backtest import multi_expert as M

RUN = {"execution_interval": "5min", "ohlcv_history_source": "alpaca", "estimates_source": "fmp",
       "account_settings": {"commission_per_trade": 0.0, "slippage_bps": 0.0, "fill_model": "next_bar_open"},
       "seed": 42}


#: An absolute path on any OS (create_run stores an absolute live db path unchanged).
LIVE_DB = os.path.abspath(os.path.join(os.sep, "x", "db.sqlite"))


def _spec(**over):
    base = {"start": "2025-01-02", "end": "2025-06-30", "initial_cash": 100000.0, "margin_factor": 1.0,
            "run": copy.deepcopy(RUN),
            "members": [{"source": {"backtest": {"id": 11}}, "virtual_equity_pct": 60, "overalloc_min_res_pct": 0,
                         "priority": 2, "label": "ICB"},
                        {"source": {"live": {"db": LIVE_DB, "instance_id": 5}},
                         "virtual_equity_pct": 60, "overalloc_min_res_pct": 20, "priority": 1, "label": "wheel"}]}
    base.update(over)
    return base


def _report():
    """The shape ``assemble_report`` returns (the parts this API reads, plus a date the JSON
    normalisation must stringify as the CLI does)."""
    from datetime import date
    return {"spec": {"start": "2025-01-02", "end": "2025-06-30", "total_share_pct": 120.0, "oversubscribed": True},
            "combined": {"total_return": 12.5, "max_drawdown": -7.25, "annualized_return": 26.1,
                         "profit": 12500.0, "final_equity": 112500.0, "total_trades": 40,
                         "equity_curve": [{"date": date(2025, 1, 2), "equity": 100000.0}], "drawdown_curve": []},
            "members": [], "conflicts": [], "shared_symbols": [], "margin_events": [],
            "reconciliation": {}, "notes": ["n"],
            "standalone": {"members": [], "sum": {}, "note": "s",
                           "gap": {"total_return": -1.5, "profit": -1500.0, "max_drawdown": -0.5,
                                   "annualized_return": -2.0}}}


@pytest.fixture(scope="module")
def _tables():
    from app.models.database import Base, engine, reconcile_multi_expert_tables
    import app.models  # noqa: F401
    import app.models.multi_expert_run  # noqa: F401
    Base.metadata.create_all(bind=engine)
    reconcile_multi_expert_tables(engine)
    yield engine


@pytest.fixture
def client(_tables):
    from fastapi.testclient import TestClient
    from app.main import app
    return TestClient(app)          # no lifespan: no queue workers, nothing runs in the background


@pytest.fixture
def db(_tables):
    from app.models.database import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _row(db, run_id):
    from app.models.multi_expert_run import MultiExpertRun
    db.expire_all()
    return db.query(MultiExpertRun).filter(MultiExpertRun.id == run_id).first()


def _task(db, task_id):
    from app.models.task_queue import TaskQueue
    db.expire_all()
    return db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()


def _counts(db):
    from app.models.multi_expert_run import MultiExpertRun
    from app.models.task_queue import TaskQueue
    db.expire_all()
    return (db.query(MultiExpertRun).count(),
            db.query(TaskQueue).filter(TaskQueue.task_type == "multi_expert").count())


@pytest.fixture(autouse=True)
def _keep_test_logging(monkeypatch):
    """The worker's setup_logging clears the root handlers (right in its own process, not in pytest)."""
    import app.logging_config
    monkeypatch.setattr(app.logging_config, "setup_logging", lambda *a, **k: None)


def _claim(db, task_id):
    """What the queue does before it spawns the worker: the task row becomes running."""
    t = _task(db, task_id)
    t.status = "running"
    db.commit()


def _create(client, name="me-run", spec=None):
    r = client.post("/api/multi-expert/runs", json={"name": name, "spec": spec or _spec()})
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ create / refusal


@pytest.mark.parametrize("spec,needle", [
    (_spec(margin_factor=2.0), "UNLEVERED"),
    (_spec(start="2025-07-01"), "must be before its end"),
    ({k: v for k, v in _spec().items() if k != "run"}, "the spec has no 'run'"),
])
def test_a_refused_spec_is_400_with_its_message_and_queues_nothing(client, db, spec, needle):
    before = _counts(db)
    r = client.post("/api/multi-expert/runs", json={"name": "refused", "spec": spec})
    assert r.status_code == 400 and needle in r.json()["detail"]
    assert _counts(db) == before


def test_a_blank_name_is_400_and_queues_nothing(client, db):
    before = _counts(db)
    r = client.post("/api/multi-expert/runs", json={"name": "  ", "spec": _spec()})
    assert r.status_code == 400 and "non-empty name" in r.json()["detail"]
    assert _counts(db) == before


def test_create_stores_the_spec_facts_and_queues_one_multi_expert_task(client, db):
    d = _create(client, "me-create")
    assert d["status"] == "pending" and d["name"] == "me-create" and d["report"] is None
    assert d["spec"] == _spec()
    assert (d["windowStart"], d["windowEnd"], d["memberCount"]) == ("2025-01-02", "2025-06-30", 2)
    assert d["memberLabels"] == ["ICB", "wheel"] and d["totalSharePct"] == 120.0 and d["oversubscribed"] is True
    assert d["taskStatus"] == "queued" and d["canCancel"] is True and d["canDelete"] is False
    assert d["interrupted"] is False
    t = _task(db, d["taskId"])
    assert t.task_type == "multi_expert" and t.payload == {"run_id": d["id"]} and t.max_retries == 0


# ------------------------------------------------------------------ the handler (stubbed run)


def test_create_then_handler_completes_the_row_with_the_report(client, db, monkeypatch):
    seen = {}

    def fake(raw, *, db):
        seen["raw"], seen["db"] = raw, db
        return _report()
    monkeypatch.setattr(M, "run_multi_expert", fake)
    d = _create(client, "me-ok")
    _claim(db, d["taskId"])
    from multi_expert_worker import run_task
    assert run_task(d["taskId"]) == 0
    assert seen["raw"] == _spec() and seen["db"] is not None
    row = _row(db, d["id"])
    assert row.status == "completed" and row.error is None and row.started_at and row.finished_at
    expected = json.loads(json.dumps(_report(), default=str))     # what the CLI writes
    assert row.report == expected and row.report["combined"]["equity_curve"][0]["date"] == "2025-01-02"
    assert (row.total_return, row.max_drawdown, row.annualized_return, row.profit, row.total_trades) == (
        12.5, -7.25, 26.1, 12500.0, 40)
    assert (row.gap_total_return, row.gap_profit) == (-1.5, -1500.0)
    assert _task(db, d["taskId"]).status == "completed"
    g = client.get(f"/api/multi-expert/runs/{d['id']}").json()
    assert g["report"] == expected and g["status"] == "completed" and g["canDelete"] is True
    assert g["annualizedReturn"] == 26.1 and g["gapProfit"] == -1500.0


def test_a_refusal_at_run_time_stores_the_message(client, db, monkeypatch):
    def refuse(raw, *, db):
        raise M.MultiExpertRefused("wheel (live instance 5): no such trade DB file")
    monkeypatch.setattr(M, "run_multi_expert", refuse)
    d = _create(client, "me-refused-late")
    _claim(db, d["taskId"])
    out = R.handle_multi_expert(d["taskId"], {"run_id": d["id"]})
    assert out["status"] == "failed"
    row = _row(db, d["id"])
    assert row.status == "failed" and row.error == "REFUSED: wheel (live instance 5): no such trade DB file"
    assert row.report is None and row.finished_at is not None


def test_a_failure_stores_the_error_with_its_traceback(client, db, monkeypatch):
    def boom(raw, *, db):
        raise RuntimeError("engine exploded")
    monkeypatch.setattr(M, "run_multi_expert", boom)
    d = _create(client, "me-fail")
    _claim(db, d["taskId"])
    from multi_expert_worker import run_task
    assert run_task(d["taskId"]) == 0
    row = _row(db, d["id"])
    assert row.status == "failed" and row.error.startswith("RuntimeError: engine exploded")
    assert "Traceback" in row.error and row.report is None
    t = _task(db, d["taskId"])
    assert t.status == "failed" and t.error_message.startswith("RuntimeError: engine exploded")
    listed = next(x for x in client.get("/api/multi-expert/runs").json()["runs"] if x["id"] == d["id"])
    assert listed["errorSummary"] == "RuntimeError: engine exploded"
    assert client.get(f"/api/multi-expert/runs/{d['id']}").json()["error"] == row.error


def test_a_run_cancelled_while_running_keeps_cancelled_and_stores_no_report(client, db, monkeypatch):
    def cancelled_meanwhile(raw, *, db):
        assert client.post(f"/api/multi-expert/runs/{run_id}/cancel").status_code == 200
        return _report()
    monkeypatch.setattr(M, "run_multi_expert", cancelled_meanwhile)
    d = _create(client, "me-cancel-race")
    run_id = d["id"]
    _claim(db, d["taskId"])
    assert R.handle_multi_expert(d["taskId"], {"run_id": run_id})["status"] == "cancelled"
    row = _row(db, run_id)
    assert row.status == "cancelled" and row.report is None and row.total_return is None


def test_the_handler_never_runs_a_run_that_is_not_pending(client, db, monkeypatch):
    monkeypatch.setattr(M, "run_multi_expert", lambda raw, *, db: pytest.fail("must not run"))
    d = _create(client, "me-not-pending")
    client.post(f"/api/multi-expert/runs/{d['id']}/cancel")
    out = R.handle_multi_expert(d["taskId"], {"run_id": d["id"]})
    assert out["status"] == "failed" and "is cancelled, not pending" in out["error"]
    assert _row(db, d["id"]).status == "cancelled"


# ------------------------------------------------------------------ list / cancel / delete


def test_the_list_omits_the_report_and_the_spec(client, db, monkeypatch):
    monkeypatch.setattr(M, "run_multi_expert", lambda raw, *, db: _report())
    d = _create(client, "me-list")
    _claim(db, d["taskId"])
    R.handle_multi_expert(d["taskId"], {"run_id": d["id"]})
    runs = client.get("/api/multi-expert/runs").json()["runs"]
    item = next(x for x in runs if x["id"] == d["id"])
    assert "report" not in item and "spec" not in item and "error" not in item
    assert item["status"] == "completed" and item["annualizedReturn"] == 26.1 and item["maxDrawdown"] == -7.25
    assert item["profit"] == 12500.0 and item["gapTotalReturn"] == -1.5 and item["memberLabels"] == ["ICB", "wheel"]
    assert [x["id"] for x in runs] == sorted((x["id"] for x in runs), reverse=True)


def test_cancel_a_queued_run_cancels_its_task(client, db):
    d = _create(client, "me-cancel")
    r = client.post(f"/api/multi-expert/runs/{d['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["canDelete"] is True
    assert _task(db, d["taskId"]).status == "cancelled"
    again = client.post(f"/api/multi-expert/runs/{d['id']}/cancel")
    assert again.status_code == 409 and "is cancelled" in again.json()["detail"]


def test_delete_refuses_an_active_run_and_removes_a_finished_one(client, db):
    d = _create(client, "me-delete")
    r = client.delete(f"/api/multi-expert/runs/{d['id']}")
    assert r.status_code == 409 and "cancel it before deleting" in r.json()["detail"]
    client.post(f"/api/multi-expert/runs/{d['id']}/cancel")
    assert client.delete(f"/api/multi-expert/runs/{d['id']}").json() == {"deleted": d["id"]}
    assert _row(db, d["id"]) is None
    assert client.get(f"/api/multi-expert/runs/{d['id']}").status_code == 404
    assert client.delete(f"/api/multi-expert/runs/{d['id']}").status_code == 404


def _stopped_by_restart(client, db, name):
    d = _create(client, name)
    t = _task(db, d["taskId"])
    t.status = "stopped"                 # what recover_stuck_tasks writes after a restart
    db.commit()
    row = _row(db, d["id"])
    row.status = "running"
    db.commit()
    return d


def test_a_run_whose_task_died_is_recovered_on_start_and_settled_on_read(client, db):
    d = _stopped_by_restart(client, db, "me-interrupted")
    assert R.recover_interrupted(db) >= 1
    row = _row(db, d["id"])
    assert row.status == "failed" and row.error.startswith("interrupted: the server stopped while the run was running")
    # the same truth on read, without a restart
    r = _stopped_by_restart(client, db, "me-interrupted-read")
    g = client.get(f"/api/multi-expert/runs/{r['id']}").json()
    assert g["status"] == "failed" and g["taskStatus"] == "stopped" and g["canCancel"] is False
    assert g["error"].startswith("interrupted: the server stopped while the run was running")
    # a still-queued run keeps waiting
    q = _create(client, "me-still-queued")
    R.recover_interrupted(db)
    assert _row(db, q["id"]).status == "pending"


# ------------------------------------------------------------------ queue wiring


def test_the_multi_expert_queue_is_one_subprocess_worker_and_the_main_queue_skips_it():
    from app.services.task_queue import get_multi_expert_task_queue
    q = get_multi_expert_task_queue()
    assert q.use_subprocess is True and q.max_workers == 1 and q.task_types == ["multi_expert"]
    assert (Path(__file__).resolve().parent.parent / q.worker_script).is_file()
    src = (Path(__file__).resolve().parent.parent / "app" / "main.py").read_text(encoding="utf-8")
    head = src[src.index("init_task_queue(max_workers=4"):]
    assert "'multi_expert'" in head[:head.index(")")]


def test_the_ga_path_never_imports_the_multi_expert_ui_modules():
    """The GA trial path / engine / worker server: importing them must not load the new modules."""
    code = ("import sys\n"
            "import app.services.strategy_optimization_handler, app.services.backtest.daily_engine\n"
            "import app.services.backtest.daily_backtest_handler, app.worker_server\n"
            "bad = [m for m in ('app.services.multi_expert_runs', 'app.models.multi_expert_run', "
            "'app.api.multi_expert') if m in sys.modules]\n"
            "print('LOADED', bad)\n")
    backend = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    paths = [str(backend / p) for p in ("../../packages/common", "../../packages/providers",
                                        "../../packages/experts", "..")]
    env["PYTHONPATH"] = os.pathsep.join([str(backend)] + paths)
    out = subprocess.run([sys.executable, "-c", code], cwd=str(backend), env=env, capture_output=True,
                         text=True, timeout=600)
    assert out.returncode == 0, out.stderr[-3000:]
    assert "LOADED []" in out.stdout, out.stdout


# ------------------------------------------------------------------ live trade DBs


def _live_db(tmp_path):
    from sqlalchemy import create_engine
    from sqlmodel import Session, SQLModel
    from ba2_common.core.models import AccountDefinition, ExpertInstance, ExpertSetting
    path = tmp_path / "live.sqlite"
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        s.add(AccountDefinition(id=1, name="paper", provider="alpaca", description=None))
        s.add(ExpertInstance(id=5, account_id=1, expert="FMPRating", alias="FR big", enabled=True, priority=4,
                             virtual_equity_pct=30.0))
        s.add(ExpertInstance(id=6, account_id=1, expert="TradingAgents", enabled=False, priority=1,
                             virtual_equity_pct=80.0))
        s.add(ExpertSetting(instance_id=5, key="overalloc_min_res_pct", value_float=15.0, value_str=None))
        s.add(ExpertSetting(instance_id=5, key="finnhub_api_key", value_str="SECRET-VALUE-123", value_float=None))
        s.add(ExpertSetting(instance_id=6, key="broker_password", value_str="SECRET-VALUE-456", value_float=None))
        s.commit()
    eng.dispose()
    return path


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_live_instances_returns_the_instances_as_live_has_them_and_no_credentials(client, tmp_path):
    db = _live_db(tmp_path)
    before = _digest(db)
    os.chmod(db, stat.S_IREAD)                      # the read must never need write access
    try:
        r = client.get("/api/multi-expert/live-instances", params={"db": str(db)})
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    assert r.status_code == 200, r.text
    assert _digest(db) == before and sorted(p.name for p in tmp_path.iterdir()) == ["live.sqlite"]
    assert "SECRET-VALUE" not in r.text and "api_key" not in r.text and "password" not in r.text
    body = r.json()
    assert body["db"] == str(db.resolve())
    a, b = body["instances"]
    assert a == {"id": 5, "alias": "FR big", "expertClass": "FMPRating", "enabled": True, "accountId": 1,
                 "accountName": "paper", "accountProvider": "alpaca", "virtualEquityPct": 30.0,
                 "overallocMinResPct": 15.0, "overallocMinResPctStored": True, "priority": 4,
                 "backtestable": True, "refusal": None}
    assert (b["id"], b["enabled"], b["priority"], b["virtualEquityPct"]) == (6, False, 1, 80.0)
    # no reserve row: live reads it as 0.0 (overalloc_reserved_by_others)
    assert b["overallocMinResPct"] == 0.0 and b["overallocMinResPctStored"] is False
    assert b["backtestable"] is False and "TradingAgents" in b["refusal"]


@pytest.mark.parametrize("bad", ["nope.sqlite", ""])
def test_live_instances_refuses_a_path_that_is_not_a_file(client, tmp_path, bad):
    target = str(tmp_path / bad) if bad else "  "
    r = client.get("/api/multi-expert/live-instances", params={"db": target})
    assert r.status_code == 400
    assert not (tmp_path / "nope.sqlite").exists()


def test_live_instances_refuses_a_db_that_is_not_a_trade_db(client, tmp_path):
    import sqlite3
    p = tmp_path / "other.sqlite"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t (x INTEGER)")
    c.commit()
    c.close()
    r = client.get("/api/multi-expert/live-instances", params={"db": str(p)})
    assert r.status_code == 400 and "expert instances cannot be read" in r.json()["detail"]


def test_live_dbs_lists_the_candidates_that_exist_labelled(client, tmp_path, monkeypatch):
    import ba2_common.config as cfg
    trade = tmp_path / "ba2" / "trade"
    trade.mkdir(parents=True)
    (trade / "db.sqlite").write_bytes(b"")
    home = tmp_path / "home"
    (home / "Documents" / "ba2_trade_platform-prod").mkdir(parents=True)     # prod dir, no DB file
    extra = tmp_path / "extra.sqlite"
    extra.write_bytes(b"")
    monkeypatch.setattr(cfg, "TRADE_DIR", str(trade))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(R.LIVE_DBS_ENV, os.pathsep.join([str(extra), str(trade / "db.sqlite"),
                                                        str(tmp_path / "gone.sqlite")]))
    body = client.get("/api/multi-expert/live-dbs").json()
    assert body["dbs"] == [{"label": "dev", "path": str(trade / "db.sqlite")},
                           {"label": "BA2_MULTI_EXPERT_LIVE_DBS[1]", "path": str(extra)}]
    assert body["missing"] == [
        {"label": "prod", "path": str(home / "Documents" / "ba2_trade_platform-prod" / "db.sqlite")},
        {"label": "BA2_MULTI_EXPERT_LIVE_DBS[3]", "path": str(tmp_path / "gone.sqlite")}]


def test_a_run_executes_in_a_child_process_through_the_real_queue(client, db, tmp_path, monkeypatch):
    """End to end through the subprocess queue (no stub can reach the child): a live member whose trade
    DB does not exist resolves in the CHILD and refuses before any bar runs; the row stores the refusal
    and the task is failed by the worker. The serve process itself never calls run_multi_expert."""
    import time
    from app.models.task_queue import TaskQueue
    from app.services.task_queue import _new_multi_expert_queue
    monkeypatch.setattr(M, "run_multi_expert", lambda raw, *, db: pytest.fail("ran in the test process"))
    backend = Path(__file__).resolve().parent.parent
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        str((backend / p).resolve()) for p in ("../../packages/common", "../../packages/providers",
                                               "../../packages/experts", "..")))
    # leave the real queue only this test's task: earlier tests' queued tasks are cancelled
    db.query(TaskQueue).filter(TaskQueue.task_type == "multi_expert", TaskQueue.status == "queued") \
        .update({"status": "cancelled"}, synchronize_session=False)
    db.commit()
    missing = tmp_path / "no-such-trade.sqlite"
    spec = _spec(members=[{"source": {"live": {"db": str(missing), "instance_id": 5}}, "virtual_equity_pct": 50,
                           "overalloc_min_res_pct": 0, "priority": 1, "label": "ghost"}])
    d = _create(client, "me-child", spec)
    q = _new_multi_expert_queue()
    q.poll_interval = 0.2
    q.start()
    try:
        deadline = time.time() + 300
        while time.time() < deadline and _row(db, d["id"]).status in ("pending", "running"):
            time.sleep(0.5)
    finally:
        q.stop()
    row = _row(db, d["id"])
    assert row.status == "failed", (row.status, row.error)
    assert row.error.startswith("REFUSED: ") and "no such trade DB file" in row.error
    assert _task(db, d["taskId"]).status == "failed"
    assert not missing.exists()


# ------------------------------------------------------------------ a hard-crashed child (review finding 1)


def _crashed(client, db, name, task_status="failed",
             task_error="Worker process crashed (exit code 3221225477) (output discarded; see the task log)"):
    """A run whose child died without reaching mark_failed_if_active: the queue's non-zero-exit branch
    wrote the TASK row only (what an OOM-kill / taskkill / segfault leaves)."""
    d = _create(client, name)
    t = _task(db, d["taskId"])
    t.status, t.error_message = task_status, task_error
    db.commit()
    row = _row(db, d["id"])
    row.status = "running"
    db.commit()
    return d


def test_the_list_settles_a_run_whose_child_crashed_as_failed_with_the_task_error(client, db):
    d = _crashed(client, db, "me-crashed-list")
    item = next(x for x in client.get("/api/multi-expert/runs").json()["runs"] if x["id"] == d["id"])
    assert item["status"] == "failed"
    assert "exit code 3221225477" in item["errorSummary"]
    row = _row(db, d["id"])
    assert row.status == "failed" and row.finished_at is not None
    assert "Worker process crashed (exit code 3221225477)" in row.error


def test_the_detail_settles_a_run_whose_child_crashed_as_failed(client, db):
    d = _crashed(client, db, "me-crashed-detail")
    g = client.get(f"/api/multi-expert/runs/{d['id']}").json()
    assert g["status"] == "failed" and "exit code 3221225477" in g["error"]
    assert g["canCancel"] is False and g["canDelete"] is True and g["interrupted"] is False


def test_a_run_whose_task_was_cancelled_settles_as_cancelled_not_failed(client, db):
    d = _crashed(client, db, "me-crashed-cancelled", task_status="cancelled", task_error=None)
    g = client.get(f"/api/multi-expert/runs/{d['id']}").json()
    assert g["status"] == "cancelled" and g["error"] is None


def test_settling_never_overwrites_a_finished_row(client, db):
    d = _crashed(client, db, "me-crashed-finished")
    row = _row(db, d["id"])
    row.status, row.error = "completed", None
    db.commit()
    assert R.reconcile_run(d["id"], "running", d["taskId"]) is False
    assert client.get(f"/api/multi-expert/runs/{d['id']}").json()["status"] == "completed"
    assert _row(db, d["id"]).error is None


def test_a_run_whose_task_still_runs_is_left_alone(client, db):
    d = _create(client, "me-alive")
    _claim(db, d["taskId"])
    row = _row(db, d["id"])
    row.status = "running"
    db.commit()
    assert client.get(f"/api/multi-expert/runs/{d['id']}").json()["status"] == "running"
    item = next(x for x in client.get("/api/multi-expert/runs").json()["runs"] if x["id"] == d["id"])
    assert item["status"] == "running"
    client.post(f"/api/multi-expert/runs/{d['id']}/cancel")


# ------------------------------------------------------------------ orphan children (review finding 2)


def _sleeper(*args):
    """A process whose command line carries ``args`` (as a worker's carries its script and task id)."""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", *args],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _alive(proc):
    import psutil
    try:
        return psutil.Process(proc.pid).status() != psutil.STATUS_ZOMBIE and proc.poll() is None
    except psutil.NoSuchProcess:
        return False


def test_the_child_records_its_pid_while_it_runs_and_clears_it_after(client, db, monkeypatch):
    seen = {}

    def fake(raw, *, db):
        seen["pid"] = _row(_db_for_peek(), run_id).worker_pid
        return _report()
    monkeypatch.setattr(M, "run_multi_expert", fake)
    d = _create(client, "me-pid")
    run_id = d["id"]
    _claim(db, d["taskId"])
    from multi_expert_worker import run_task
    assert run_task(d["taskId"]) == 0
    assert seen["pid"] == os.getpid()
    assert _row(db, run_id).worker_pid is None and _row(db, run_id).status == "completed"


def _db_for_peek():
    from app.models.database import SessionLocal
    return SessionLocal()


def test_a_late_finish_never_overwrites_a_task_that_is_no_longer_running(client, db):
    from multi_expert_worker import _finish_task
    d = _create(client, "me-late-finish")
    t = _task(db, d["taskId"])
    t.status, t.error_message = "stopped", "Task interrupted by server restart"
    db.commit()
    assert _finish_task(d["taskId"], "completed", None, {"status": "completed"}) is False
    t = _task(db, d["taskId"])
    assert t.status == "stopped" and t.result is None and t.error_message == "Task interrupted by server restart"


def test_the_child_exits_when_its_task_is_no_longer_running(client, db):
    import threading
    import time
    import multi_expert_worker as W
    d = _create(client, "me-watchdog")
    _claim(db, d["taskId"])
    exits, stop = [], threading.Event()
    th = threading.Thread(target=W._watch_task, args=(d["taskId"], stop, 0.05, exits.append), daemon=True)
    th.start()
    time.sleep(0.3)
    assert exits == []                                  # running: the child keeps going
    t = _task(db, d["taskId"])
    t.status = "stopped"                                # a new master recovered it
    db.commit()
    th.join(timeout=10)
    assert exits == [W.EXIT_TASK_NOT_RUNNING]
    # once the outcome is being written (stop set) the watchdog never exits the process
    exits2, stop2 = [], threading.Event()
    stop2.set()
    W._watch_task(d["taskId"], stop2, 0.01, exits2.append)
    assert exits2 == []


def test_startup_terminates_the_recorded_orphan_worker_of_a_run(client, db):
    d = _create(client, "me-orphan")
    proc = _sleeper("multi_expert_worker.py", d["taskId"])
    try:
        row = _row(db, d["id"])
        row.status, row.worker_pid = "running", proc.pid
        db.commit()
        assert R.terminate_orphan_workers() == []
        proc.wait(timeout=30)
        assert not _alive(proc)
        assert _row(db, d["id"]).worker_pid is None
    finally:
        if proc.poll() is None:
            proc.kill()
    client.post(f"/api/multi-expert/runs/{d['id']}/cancel")


def test_startup_never_kills_a_process_that_is_not_the_runs_worker(client, db):
    d = _create(client, "me-not-orphan")
    other_task = _sleeper("multi_expert_worker.py", "some-other-task")
    other_script = _sleeper("backtest_worker.py", d["taskId"])
    try:
        for proc in (other_task, other_script):
            row = _row(db, d["id"])
            row.status, row.worker_pid = "running", proc.pid
            db.commit()
            assert R.terminate_orphan_workers() == []
            assert _alive(proc)
            assert _row(db, d["id"]).worker_pid is None          # not ours: forgotten, never killed
    finally:
        for proc in (other_task, other_script):
            proc.kill()
            proc.wait(timeout=30)
    # a pid that no longer exists is forgotten too
    row = _row(db, d["id"])
    row.worker_pid = other_task.pid
    db.commit()
    assert R.terminate_orphan_workers() == [] and _row(db, d["id"]).worker_pid is None
    client.post(f"/api/multi-expert/runs/{d['id']}/cancel")


def test_a_blocked_queue_refuses_new_runs_with_the_reason(client, db, monkeypatch):
    monkeypatch.setattr(R, "_queue_blocked", "orphan worker pid 4242 of run 7 survived termination")
    before = _counts(db)
    r = client.post("/api/multi-expert/runs", json={"name": "blocked", "spec": _spec()})
    assert r.status_code == 400 and "pid 4242" in r.json()["detail"]
    assert _counts(db) == before


def test_shutdown_terminates_the_child_and_fails_its_run(client, db):
    from app.services.task_queue import _new_multi_expert_queue
    d = _create(client, "me-shutdown")
    _claim(db, d["taskId"])
    row = _row(db, d["id"])
    row.status = "running"
    db.commit()
    q = _new_multi_expert_queue()          # never started: only the child process to stop
    proc = _sleeper("multi_expert_worker.py", d["taskId"])
    q._active_processes[d["taskId"]] = proc
    try:
        assert R.stop_queue_for_shutdown(q) == 1
        proc.wait(timeout=30)
        assert not _alive(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
    row = _row(db, d["id"])
    assert row.status == "failed" and "shut down" in row.error
    t = _task(db, d["taskId"])
    t.status = "failed"
    db.commit()


def test_master_kills_orphans_before_the_queue_starts_and_stops_it_on_shutdown():
    src = (Path(__file__).resolve().parent.parent / "app" / "main.py").read_text(encoding="utf-8")
    assert src.index("terminate_orphan_workers()") < src.index("init_multi_expert_task_queue()")
    shutdown = src[src.index("async def shutdown_event"):]
    assert "stop_queue_for_shutdown(" in shutdown[:shutdown.index("@app.")]


# ------------------------------------------------------------------ live_instances guards (review findings 3, 4)


def test_live_instances_refuses_a_file_that_is_not_sqlite_before_copying_it(client, tmp_path, monkeypatch):
    p = tmp_path / "notes.sqlite"
    p.write_bytes(b"this is not a database, just text that is long enough\n" * 4)
    monkeypatch.setattr(M, "_live_snapshot", lambda *a, **k: pytest.fail("copied a file that is not SQLite"))
    r = client.get("/api/multi-expert/live-instances", params={"db": str(p)})
    assert r.status_code == 400 and "not a SQLite database file" in r.json()["detail"]
    empty = tmp_path / "empty.sqlite"
    empty.write_bytes(b"")
    r = client.get("/api/multi-expert/live-instances", params={"db": str(empty)})
    assert r.status_code == 400 and "not a SQLite database file" in r.json()["detail"]


def test_live_instances_refuses_a_db_larger_than_the_cap_naming_its_size(client, tmp_path, monkeypatch):
    db = _live_db(tmp_path)
    size = db.stat().st_size
    monkeypatch.setattr(R, "LIVE_DB_MAX_BYTES", size - 1)
    monkeypatch.setattr(M, "_live_snapshot", lambda *a, **k: pytest.fail("copied a DB over the cap"))
    r = client.get("/api/multi-expert/live-instances", params={"db": str(db)})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert f"{size:,} bytes" in detail and "LIVE_DB_MAX_BYTES" in detail


def test_the_live_db_cap_admits_the_prod_trade_db():
    assert R.LIVE_DB_MAX_BYTES == 4 * 1024 ** 3 and R.LIVE_DB_MAX_BYTES > 457 * 1024 ** 2


def _corrupt_live_db(tmp_path):
    """The fixture trade DB with a NULL share (an older schema let it be NULL) on instance 5 and a
    non-numeric priority on instance 6; instance 7 is clean."""
    import sqlite3
    db = _live_db(tmp_path)
    c = sqlite3.connect(db)
    ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='expertinstance'").fetchone()[0]
    assert "virtual_equity_pct FLOAT NOT NULL" in ddl
    c.execute("ALTER TABLE expertinstance RENAME TO ei_old")
    c.execute(ddl.replace("virtual_equity_pct FLOAT NOT NULL", "virtual_equity_pct FLOAT"))
    c.execute("INSERT INTO expertinstance SELECT * FROM ei_old")
    c.execute("DROP TABLE ei_old")
    c.execute("UPDATE expertinstance SET virtual_equity_pct = NULL WHERE id = 5")
    c.execute("UPDATE expertinstance SET priority = 'high' WHERE id = 6")
    c.execute("INSERT INTO expertinstance (id, account_id, expert, enabled, priority, virtual_equity_pct) "
              "VALUES (7, 1, 'FMPRating', 1, 3, 25.0)")
    c.commit()
    c.close()
    return db


def test_live_instances_lists_an_instance_with_an_unreadable_share_or_priority_as_not_backtestable(client, tmp_path):
    r = client.get("/api/multi-expert/live-instances", params={"db": str(_corrupt_live_db(tmp_path))})
    assert r.status_code == 200, r.text
    by_id = {i["id"]: i for i in r.json()["instances"]}
    assert set(by_id) == {5, 6, 7}
    a, b, c = by_id[5], by_id[6], by_id[7]
    assert a["backtestable"] is False and a["virtualEquityPct"] is None and a["priority"] == 4
    assert "instance 5" in a["refusal"] and "virtual_equity_pct" in a["refusal"] and "None" in a["refusal"]
    assert b["backtestable"] is False and b["priority"] is None and b["virtualEquityPct"] == 80.0
    assert "instance 6" in b["refusal"] and "priority" in b["refusal"] and "'high'" in b["refusal"]
    assert c["backtestable"] is True and c["refusal"] is None and (c["virtualEquityPct"], c["priority"]) == (25.0, 3)


# ------------------------------------------------------------------ live db paths (review finding 5)


def test_create_stores_a_relative_live_db_path_resolved_against_the_server_cwd(client, db, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spec = _spec(members=[
        {"source": {"live": {"db": "trade/db.sqlite", "instance_id": 5}}, "virtual_equity_pct": 30,
         "overalloc_min_res_pct": 0, "priority": 1, "label": "rel"},
        {"source": {"live": {"db": LIVE_DB, "instance_id": 6}}, "virtual_equity_pct": 30,
         "overalloc_min_res_pct": 0, "priority": 1, "label": "abs"},
        {"source": {"backtest": {"id": 11}}, "virtual_equity_pct": 30, "overalloc_min_res_pct": 0,
         "priority": 1, "label": "row"}])
    d = _create(client, "me-relative-db", spec)
    want = str(tmp_path / "trade" / "db.sqlite")
    assert d["spec"]["members"][0]["source"] == {"live": {"db": want, "instance_id": 5}}
    assert d["spec"]["members"][1]["source"] == {"live": {"db": LIVE_DB, "instance_id": 6}}    # unchanged
    assert d["spec"]["members"][2]["source"] == {"backtest": {"id": 11}}
    assert _row(db, d["id"]).spec["members"][0]["source"]["live"]["db"] == want
    assert spec["members"][0]["source"]["live"]["db"] == "trade/db.sqlite"        # the caller's dict untouched
    client.post(f"/api/multi-expert/runs/{d['id']}/cancel")
