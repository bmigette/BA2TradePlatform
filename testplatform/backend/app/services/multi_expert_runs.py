"""Multi-expert backtests launched from the UI: create / run / cancel / delete a ``MultiExpertRun``,
and the read-only views of live trade DBs the launch form offers (plan
docs/plans/2026-12-12-multi-expert-ui-plan.md, Task 1).

* ``create_run`` validates the spec with ``parse_spec`` FIRST: a refusal raises ``MultiExpertRefused``
  and nothing is inserted or queued. Then the row (status ``pending``) and its ``multi_expert`` task.
* ``handle_multi_expert`` is the task handler. It runs in the CHILD process ``multi_expert_worker.py``
  (the multi-expert queue is subprocess mode, one worker): ``run_multi_expert`` turns INFO logging off
  process-wide and must never run inside the serve master. It stores the report (the dict
  ``assemble_report`` returns, JSON-normalised the way the CLI writes it) or the error text.
* ``live_instances`` / ``live_dbs`` serve the launch form: instances of a live trade DB through the
  module's read-only SNAPSHOT (``multi_expert._live_snapshot``; the live DB is never written), and the
  known trade DB files.

Imported only by the serve master (router, startup recovery) and the run's child process: never by
the GA trial path, the engine or a worker.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import traceback
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from app.services.backtest import multi_expert as M
from app.services.backtest.multi_expert import MultiExpertRefused

logger = logging.getLogger(__name__)

#: A run of several members can take hours (each member also runs alone); the queue does not
#: enforce the timeout, it is recorded on the task for the operator.
_TASK_TIMEOUT_SECONDS = 7 * 24 * 3600

#: Optional extra live trade DBs for ``live_dbs``: paths separated by ``os.pathsep``.
LIVE_DBS_ENV = "BA2_MULTI_EXPERT_LIVE_DBS"

#: ``live_instances`` copies the whole trade DB into a snapshot on every load: a file larger than
#: this is refused before the copy (prod's trade DB is ~457 MB).
LIVE_DB_MAX_BYTES = 4 * 1024 ** 3

#: The first 16 bytes of every SQLite 3 database file.
SQLITE_HEADER = b"SQLite format 3\x00"


#: The child's script name: a recorded pid is only ever terminated when its command line names this
#: script AND the run's task id (``terminate_orphan_workers``).
WORKER_SCRIPT = "multi_expert_worker.py"

#: Seconds to wait for an orphan worker to exit after terminate (then after kill).
_ORPHAN_EXIT_TIMEOUT_SECONDS = 15.0

#: Set when a recorded orphan worker survived termination at startup: no new run may start beside it
#: (one run at a time), so ``create_run`` refuses with this reason until the master restarts.
_queue_blocked: Optional[str] = None


class MultiExpertRunError(ValueError):
    """An operation on a run that its state does not allow (cancel a finished run, delete a running one)."""


# --------------------------------------------------------------------------------- create


def _queue(name: str, run_id: int) -> str:
    from app.services.task_queue import MULTI_EXPERT_TASK_TYPE, get_multi_expert_task_queue
    return get_multi_expert_task_queue().queue_task(
        task_type=MULTI_EXPERT_TASK_TYPE, name=f"Multi-expert {name}", payload={"run_id": run_id},
        description=f"multi-expert backtest {name} (run {run_id})", max_retries=0,
        timeout_seconds=_TASK_TIMEOUT_SECONDS)


def _with_absolute_live_dbs(spec: Dict[str, Any]) -> Dict[str, Any]:
    """A deep copy of the (already parsed) ``spec`` whose relative live-member ``db`` paths are made
    absolute against THIS process's cwd: ``parse_spec`` judged them here, while the run's child runs
    with cwd = the backend dir. An absolute path is kept byte for byte."""
    out = copy.deepcopy(spec)
    for m in out["members"]:
        live = m["source"].get("live")
        if live is not None and not os.path.isabs(live["db"]):
            live["db"] = os.path.abspath(live["db"])
    return out


def create_run(db, name: Any, spec: Any):
    """Validate (``parse_spec``; ``MultiExpertRefused`` on a refusal, nothing created), insert the row
    (status pending; a relative live ``db`` path stored absolute, ``_with_absolute_live_dbs``) and
    queue its task. A failure to queue marks the row failed with the reason and re-raises."""
    from app.models.multi_expert_run import MultiExpertRun
    if _queue_blocked:
        raise MultiExpertRefused(f"multi-expert runs are blocked until the server restarts: {_queue_blocked}")
    if not isinstance(name, str) or not name.strip():
        raise MultiExpertRefused(f"the run needs a non-empty name, got {name!r}")
    parsed = M.parse_spec(spec)
    row = MultiExpertRun(name=name.strip(), status="pending", spec=_with_absolute_live_dbs(spec),
                         window_start=parsed.start, window_end=parsed.end,
                         initial_cash=parsed.initial_cash, member_count=len(parsed.members),
                         member_labels=[m.label for m in parsed.members],
                         total_share_pct=parsed.total_share_pct, oversubscribed=parsed.oversubscribed,
                         created_at=datetime.now())
    db.add(row)
    db.commit()
    db.refresh(row)
    try:
        row.task_id = _queue(row.name, row.id)
    except Exception as e:
        logger.error(f"multi-expert run {row.id}: could not queue its task: {e}", exc_info=True)
        row.status = "failed"
        row.error = f"could not queue the run's task ({type(e).__name__}: {e})"
        row.finished_at = datetime.now()
        db.commit()
        raise
    db.commit()
    db.refresh(row)
    return row


# --------------------------------------------------------------------------------- task state


def task_info(task_id: Optional[str]) -> Optional[Tuple[str, Optional[str]]]:
    """The task-queue ``(status, error_message)`` of ``task_id`` (None: no task, or its row is gone)."""
    if not task_id:
        return None
    from app.models.database import SessionLocal
    from app.models.task_queue import TaskQueue
    s = SessionLocal()
    try:
        r = (s.query(TaskQueue.status, TaskQueue.error_message)
             .filter(TaskQueue.task_id == task_id).first())
        return (r[0], r[1]) if r else None
    finally:
        s.close()


def task_state(task_id: Optional[str]) -> Optional[str]:
    """The task-queue status of ``task_id`` (None: no task, or its row is gone)."""
    info = task_info(task_id)
    return info[0] if info else None


#: Task states in which the queue (or its child process) still owns the run.
_TASK_LIVE = ("queued", "pending", "running")


def is_interrupted(row, task: Optional[str]) -> bool:
    """The row says pending/running but no task will ever finish it (the worker process died, the
    server restarted under it, or the task was stopped/cancelled outside this API)."""
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE
    return row.status in MULTI_EXPERT_ACTIVE and task not in _TASK_LIVE


def _transition(run_id: int, from_states, **values) -> bool:
    """Set ``values`` on run ``run_id`` only while its status is one of ``from_states`` (one UPDATE,
    so a concurrent cancel and a finishing child cannot both win). True when the row changed."""
    from app.models.database import SessionLocal
    from app.models.multi_expert_run import MultiExpertRun
    s = SessionLocal()
    try:
        n = (s.query(MultiExpertRun)
             .filter(MultiExpertRun.id == run_id, MultiExpertRun.status.in_(list(from_states)))
             .update(values, synchronize_session=False))
        s.commit()
        return n == 1
    finally:
        s.close()


def _settled(run_status: str, task: Optional[Tuple[str, Optional[str]]]) -> Tuple[str, Optional[str]]:
    """What an active run becomes once its task no longer runs: ``(status, error)``. A cancelled task
    cancels the run; anything else fails it with the reason, the task's own error text included."""
    if task is None:
        return "failed", f"interrupted: the run was {run_status} but its task is gone; launch it again"
    status, err = task
    if status == "cancelled":
        return "cancelled", None
    if status == "stopped":
        return "failed", (f"interrupted: the server stopped while the run was {run_status} (its task is "
                          f"stopped); launch it again")
    if status == "failed":
        return "failed", (f"the run's worker process ended without finishing the run; its task failed: "
                          f"{err or 'no error text stored on the task'}")
    return "failed", (f"interrupted: the run was {run_status} but its task is {status} without having "
                      f"finished it; launch it again")


def reconcile_run(run_id: int, run_status: str, task_id: Optional[str]) -> bool:
    """Make an active run truthful when its task no longer runs: a child that died hard (OOM-kill,
    taskkill, segfault) never reaches ``mark_failed_if_active``, the queue only fails the TASK row.
    The run becomes ``failed`` with the task's error text (``cancelled`` for a cancelled task) through
    the conditional single UPDATE, so a row that completed / was cancelled meanwhile is never
    overwritten. Called on every read (list, detail) and at startup. True when the row changed."""
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE
    if run_status not in MULTI_EXPERT_ACTIVE:
        return False
    task = task_info(task_id)
    if task is not None and task[0] in _TASK_LIVE:
        return False
    status, error = _settled(run_status, task)
    values: Dict[str, Any] = {"status": status, "finished_at": datetime.now()}
    if status == "failed":
        values["error"] = error
    changed = _transition(run_id, MULTI_EXPERT_ACTIVE, **values)
    if changed:
        logger.warning(f"multi-expert run {run_id} was {run_status} but its task is "
                       f"{task[0] if task else 'gone'}: marked {status}"
                       + (f" ({error.splitlines()[0]})" if error else ""))
    return changed


def reconcile_active() -> int:
    """``reconcile_run`` on every pending/running run. Returns how many rows changed."""
    from app.models.database import SessionLocal
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE, MultiExpertRun
    s = SessionLocal()
    try:
        rows = (s.query(MultiExpertRun.id, MultiExpertRun.status, MultiExpertRun.task_id)
                .filter(MultiExpertRun.status.in_(list(MULTI_EXPERT_ACTIVE))).all())
    finally:
        s.close()
    return sum(1 for run_id, status, task_id in rows if reconcile_run(run_id, status, task_id))


def mark_failed_if_active(run_id: int, error: str) -> bool:
    """Fail a pending/running run with ``error`` (the worker's last resort when the handler itself
    crashed). True when the row changed."""
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE
    return _transition(run_id, MULTI_EXPERT_ACTIVE, status="failed", error=error,
                       finished_at=datetime.now())


# --------------------------------------------------------------------------------- the child's pid


def record_worker_pid(run_id: int, task_id: str, pid: int) -> bool:
    """The child records its own pid on its pending/running run (the row of ``task_id``), so a restarted
    master can terminate it if it outlives the master. True when the row changed."""
    from app.models.database import SessionLocal
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE, MultiExpertRun
    s = SessionLocal()
    try:
        n = (s.query(MultiExpertRun)
             .filter(MultiExpertRun.id == run_id, MultiExpertRun.task_id == task_id,
                     MultiExpertRun.status.in_(list(MULTI_EXPERT_ACTIVE)))
             .update({"worker_pid": pid}, synchronize_session=False))
        s.commit()
        return n == 1
    finally:
        s.close()


def clear_worker_pid(run_id: int, pid: int) -> None:
    """The child forgets its pid on the way out (only its own: a row carrying another pid is left)."""
    from app.models.database import SessionLocal
    from app.models.multi_expert_run import MultiExpertRun
    s = SessionLocal()
    try:
        (s.query(MultiExpertRun).filter(MultiExpertRun.id == run_id, MultiExpertRun.worker_pid == pid)
         .update({"worker_pid": None}, synchronize_session=False))
        s.commit()
    finally:
        s.close()


def _our_worker(pid: int, task_id: Optional[str]):
    """The ``psutil.Process`` of ``pid`` when it IS this run's worker: its command line names
    ``WORKER_SCRIPT`` and carries ``task_id`` as an argument. None for a pid that is gone, is this
    process, cannot be inspected or runs anything else (never killed)."""
    import psutil
    if not task_id or pid == os.getpid():
        return None
    try:
        proc = psutil.Process(pid)
        cmd = proc.cmdline()
    except psutil.NoSuchProcess:
        return None
    except psutil.AccessDenied:
        logger.warning(f"multi-expert: pid {pid} cannot be inspected (access denied); it is not "
                       f"terminated (only a verified worker of task {task_id} is)")
        return None
    script = any(os.path.basename(a) == WORKER_SCRIPT for a in cmd)
    return proc if script and task_id in cmd else None


def _still_running(proc) -> bool:
    import psutil
    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def terminate_orphan_workers() -> List[str]:
    """Master startup, BEFORE the multi-expert queue starts: a run's recorded child that outlived the
    previous master (a hard kill skips the shutdown hook) is terminated (then killed), so it can
    neither run beside a new run nor write its late outcome. A pid is only touched when
    ``_our_worker`` verifies it (script name + the run's task id); any other recorded pid is
    forgotten. Returns the survivors (described); the caller blocks the queue on any."""
    import psutil
    from app.models.database import SessionLocal
    from app.models.multi_expert_run import MultiExpertRun
    s = SessionLocal()
    try:
        rows = (s.query(MultiExpertRun.id, MultiExpertRun.task_id, MultiExpertRun.worker_pid)
                .filter(MultiExpertRun.worker_pid.isnot(None)).all())
    finally:
        s.close()
    survivors: List[str] = []
    for run_id, task_id, pid in rows:
        proc = _our_worker(pid, task_id)
        if proc is not None:
            logger.warning(f"multi-expert run {run_id}: its worker pid {pid} (task {task_id}) outlived the "
                           f"previous server; terminating it")
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=_ORPHAN_EXIT_TIMEOUT_SECONDS)
                except psutil.TimeoutExpired:
                    logger.warning(f"multi-expert run {run_id}: worker pid {pid} ignored terminate; killing it")
                    proc.kill()
                    proc.wait(timeout=_ORPHAN_EXIT_TIMEOUT_SECONDS)
            except psutil.NoSuchProcess:
                pass
            except (psutil.AccessDenied, psutil.TimeoutExpired) as e:
                logger.error(f"multi-expert run {run_id}: worker pid {pid} could not be terminated "
                             f"({type(e).__name__}: {e})")
            if _still_running(proc):
                survivors.append(f"orphan worker pid {pid} of run {run_id} (task {task_id}) survived "
                                 f"termination")
                continue
        clear_worker_pid(run_id, pid)
    return survivors


def block_queue(reason: str) -> None:
    """No new run may start (``create_run`` refuses with ``reason``) until the master restarts."""
    global _queue_blocked
    _queue_blocked = reason


def stop_queue_for_shutdown(queue) -> int:
    """Master shutdown: stop the multi-expert queue (its running child is terminated) and fail the
    run(s) that child was running, saying so. A run still queued keeps waiting for the next master.
    Returns how many runs were failed."""
    from app.models.database import SessionLocal
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE, MultiExpertRun
    running = list(queue._active_processes)
    queue.stop()
    if not running:
        return 0
    s = SessionLocal()
    try:
        ids = [r[0] for r in s.query(MultiExpertRun.id).filter(MultiExpertRun.task_id.in_(running)).all()]
    finally:
        s.close()
    n = 0
    for run_id in ids:
        if _transition(run_id, MULTI_EXPERT_ACTIVE, status="failed", finished_at=datetime.now(),
                       error="interrupted: the server shut down and terminated the run's worker process; "
                             "launch it again"):
            n += 1
    return n


# --------------------------------------------------------------------------------- the handler


def _headline(report: Dict[str, Any]) -> Dict[str, Any]:
    """The list's headline columns, read from the report (every key is always present)."""
    c = report["combined"]
    gap = report["standalone"]["gap"]
    return {"total_return": c["total_return"], "max_drawdown": c["max_drawdown"],
            "annualized_return": c["annualized_return"], "profit": c["profit"],
            "final_equity": c["final_equity"], "total_trades": c["total_trades"],
            "gap_total_return": gap["total_return"], "gap_profit": gap["profit"],
            "gap_max_drawdown": gap["max_drawdown"], "gap_annualized_return": gap["annualized_return"]}


def _fail(run_id: int, error: str) -> Dict[str, Any]:
    if not _transition(run_id, ("running",), status="failed", error=error, finished_at=datetime.now()):
        logger.warning(f"multi-expert run {run_id}: failed ({error.splitlines()[0]}) but it is no longer "
                       f"running (cancelled or deleted meanwhile); the failure is not stored")
    return {"status": "failed", "error": error}


def handle_multi_expert(task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run one ``MultiExpertRun`` (``payload["run_id"]``): ``run_multi_expert`` on its spec with a host
    DB session (stored-row members), then the report and the headline figures on the row, or the
    error text (a refusal as ``REFUSED: <message>``, anything else with its traceback). Runs in the
    child process only. Returns the task result (``status`` completed / failed / cancelled)."""
    from app.models.database import SessionLocal
    from app.models.multi_expert_run import MultiExpertRun
    run_id = int(payload["run_id"])
    db = SessionLocal()
    try:
        row = db.query(MultiExpertRun).filter(MultiExpertRun.id == run_id).first()
        if row is None:
            return {"status": "failed", "error": f"multi-expert run {run_id} not found"}
        if row.status != "pending":
            return {"status": "failed",
                    "error": f"multi-expert run {run_id} is {row.status}, not pending; not run again"}
        spec = copy.deepcopy(row.spec)
        name = row.name
        db.rollback()       # release the read transaction before the hours-long run
        if not _transition(run_id, ("pending",), status="running", started_at=datetime.now(), error=None):
            return {"status": "cancelled", "run_id": run_id}
        logger.info(f"multi-expert run {run_id} ({name!r}) started (task {task_id}, pid {os.getpid()})")
        try:
            report = M.run_multi_expert(spec, db=db)
        except MultiExpertRefused as e:
            return _fail(run_id, f"REFUSED: {e}")
        except Exception as e:
            logger.error(f"multi-expert run {run_id} failed: {e}", exc_info=True)
            return _fail(run_id, f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}")
    finally:
        db.close()
    try:
        # The CLI writes json.dump(report, default=str): the stored report is that same document.
        report = json.loads(json.dumps(report, default=str))
        values = {"status": "completed", "report": report, "finished_at": datetime.now(), "error": None,
                  **_headline(report)}
    except Exception as e:
        logger.error(f"multi-expert run {run_id}: the report cannot be stored: {e}", exc_info=True)
        return _fail(run_id, f"the run finished but its report cannot be stored "
                             f"({type(e).__name__}: {e})\n\n{traceback.format_exc()}")
    if not _transition(run_id, ("running",), **values):
        logger.warning(f"multi-expert run {run_id} finished but is no longer running (cancelled or "
                       f"deleted meanwhile); its report is not stored")
        return {"status": "cancelled", "run_id": run_id}
    logger.info(f"multi-expert run {run_id} completed: total_return {values['total_return']}%")
    return {"status": "completed", "run_id": run_id}


# --------------------------------------------------------------------------------- cancel / delete / recover


def cancel_run(db, row):
    """Cancel a pending or running run: its task is cancelled (the queue terminates the child
    process), and the row becomes ``cancelled``. A run that already finished is refused."""
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE
    from app.services.task_queue import get_multi_expert_task_queue
    if row.status not in MULTI_EXPERT_ACTIVE:
        raise MultiExpertRunError(f"multi-expert run {row.id} is {row.status}, not pending or running")
    if task_state(row.task_id) in _TASK_LIVE:
        get_multi_expert_task_queue().cancel_task(row.task_id)
    if not _transition(row.id, MULTI_EXPERT_ACTIVE, status="cancelled", finished_at=datetime.now()):
        logger.warning(f"multi-expert run {row.id} finished while being cancelled")
    db.refresh(row)
    return row


def delete_run(db, row) -> None:
    """Delete a finished run (completed / failed / cancelled). A pending or running run is refused:
    cancel it first."""
    from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE
    if row.status in MULTI_EXPERT_ACTIVE:
        raise MultiExpertRunError(f"multi-expert run {row.id} is {row.status}; cancel it before deleting it")
    db.delete(row)
    db.commit()


def recover_interrupted(db) -> int:
    """Startup: a pending/running run whose task no longer runs (the server stopped under it) is
    marked failed with that reason (``reconcile_run``). A run whose task is still queued keeps
    waiting. ``db`` only ends its own read transaction first, so the reconcile's writes are seen."""
    db.rollback()
    return reconcile_active()


# --------------------------------------------------------------------------------- live trade DBs


def live_dbs() -> Dict[str, Any]:
    """The known live trade DB files: dev (``BA2_HOME/trade/db.sqlite``), prod
    (``~/Documents/ba2_trade_platform-prod/db.sqlite``) and each path in ``BA2_MULTI_EXPERT_LIVE_DBS``
    (``os.pathsep``-separated). ``dbs``: the ones that exist (deduplicated); ``missing``: the
    candidates that do not, so nothing is dropped silently."""
    from ba2_common.config import TRADE_DIR
    candidates = [("dev", os.path.join(TRADE_DIR, "db.sqlite")),
                  ("prod", os.path.join(os.path.expanduser("~"), "Documents", "ba2_trade_platform-prod",
                                        "db.sqlite"))]
    extra = os.environ[LIVE_DBS_ENV] if LIVE_DBS_ENV in os.environ else ""
    for i, p in enumerate([p.strip() for p in extra.split(os.pathsep) if p.strip()], start=1):
        candidates.append((f"{LIVE_DBS_ENV}[{i}]", p))
    dbs: List[Dict[str, str]] = []
    missing: List[Dict[str, str]] = []
    seen = set()
    for label, path in candidates:
        full = os.path.abspath(os.path.expanduser(path))
        key = os.path.normcase(full)
        if key in seen:
            continue
        seen.add(key)
        (dbs if os.path.isfile(full) else missing).append({"label": label, "path": full})
    return {"dbs": dbs, "missing": missing}


def _refuse_unsuitable_live_db(src) -> None:
    """Before the snapshot copies ``src``: refuse a file that is not a SQLite database (its 16-byte
    header) or is larger than ``LIVE_DB_MAX_BYTES`` (the message names its size)."""
    size = src.stat().st_size
    if size > LIVE_DB_MAX_BYTES:
        raise MultiExpertRefused(f"{src}: {size:,} bytes, larger than the {LIVE_DB_MAX_BYTES:,}-byte cap "
                                 f"(LIVE_DB_MAX_BYTES) on the trade DB the form copies; not read")
    with open(src, "rb") as f:
        head = f.read(len(SQLITE_HEADER))
    if head != SQLITE_HEADER:
        raise MultiExpertRefused(f"{src}: not a SQLite database file (its first {len(SQLITE_HEADER)} bytes are "
                                 f"{head!r}, expected {SQLITE_HEADER!r}); not read")


def _live_number(value: Any, *, integer: bool) -> Optional[Any]:
    """``value`` as the float (``integer``: the int) live reads it as; None when it is NULL, a bool, not
    a finite number, or (``integer``) not a whole number."""
    import math
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    if integer:
        return int(f) if f == int(f) else None
    return f


def live_instances(db_path: str) -> Dict[str, Any]:
    """Every ExpertInstance of the live trade DB ``db_path``, read through ONE read-only snapshot copy
    (``multi_expert._live_snapshot``): id, alias, class, enabled, account, share
    (``virtual_equity_pct``), reserve and priority as live stores them, and whether the backtest
    supports the class. No setting other than the reserve is read, so no credential can be returned.

    The reserve is the expert setting ``overalloc_min_res_pct`` decoded by the shared reader with its
    built-in definition; absent or None reads as 0.0, as live reads it
    (``overalloc_reserved_by_others``), and ``overallocMinResPctStored`` says whether a value is
    stored. ``backtestable`` covers the class and a readable share / priority (NULL or non-numeric:
    that instance is listed not backtestable with the reason and its value None; the others still
    list): the member resolver's other refusals (universe method, rulesets, entries off, ...) surface
    when the run resolves its members.

    Raises ``MultiExpertRefused`` for a path that is not an existing file, not a SQLite database (its
    header), larger than ``LIVE_DB_MAX_BYTES`` (both checked before anything is copied), or a DB
    whose instances cannot be read."""
    from pathlib import Path
    from sqlalchemy.exc import SQLAlchemyError
    from sqlmodel import Session, select
    from ba2_common.core.interfaces.ExtendableSettingsInterface import decode_setting_rows
    from ba2_common.core.interfaces.MarketExpertInterface import (MarketExpertInterface,
                                                                  OVERALLOC_MIN_RES_PCT)
    from ba2_common.core.models import AccountDefinition, ExpertInstance, ExpertSetting
    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS

    if not isinstance(db_path, str) or not db_path.strip():
        raise MultiExpertRefused(f"db must be the path of a live trade DB file, got {db_path!r}")
    src = Path(db_path.strip()).expanduser().resolve()
    if not src.is_file():
        raise MultiExpertRefused(f"{src}: no such trade DB file")
    _refuse_unsuitable_live_db(src)
    where = f"trade DB {src}"
    MarketExpertInterface._ensure_builtin_settings()
    reserve_def = {OVERALLOC_MIN_RES_PCT: MarketExpertInterface._builtin_settings[OVERALLOC_MIN_RES_PCT]}
    out: List[Dict[str, Any]] = []
    with M._live_snapshot(src, where) as engine:
        try:
            with Session(engine) as s:
                accounts = {a.id: a for a in s.exec(select(AccountDefinition)).all()}
                reserves: Dict[int, List[Any]] = {}
                for r in s.exec(select(ExpertSetting).where(ExpertSetting.key == OVERALLOC_MIN_RES_PCT)
                                .order_by(ExpertSetting.id)).all():
                    reserves.setdefault(r.instance_id, []).append(r)
                for inst in s.exec(select(ExpertInstance).order_by(ExpertInstance.id)).all():
                    stored = decode_setting_rows(reserves.get(inst.id, []), reserve_def)[OVERALLOC_MIN_RES_PCT]
                    acct = accounts.get(inst.account_id)
                    # A share / priority that is NULL or not a number (an older schema, a hand edit)
                    # makes THIS instance not backtestable, with the reason; the others still list.
                    unreadable: List[str] = []
                    share = _live_number(inst.virtual_equity_pct, integer=False)
                    if share is None:
                        unreadable.append(f"virtual_equity_pct {inst.virtual_equity_pct!r}")
                    priority = _live_number(inst.priority, integer=True)
                    if priority is None:
                        unreadable.append(f"priority {inst.priority!r}")
                    supported = inst.expert in _SUPPORTED_EXPERTS
                    if unreadable:
                        refusal = (f"instance {inst.id}: {' and '.join(unreadable)} is not a number the "
                                   f"replay can use; fix it in the live DB")
                    elif not supported:
                        refusal = (f"expert class {inst.expert!r} is not backtestable "
                                   f"(supported: {sorted(_SUPPORTED_EXPERTS)})")
                    else:
                        refusal = None
                    out.append({
                        "id": inst.id, "alias": inst.alias, "expertClass": inst.expert,
                        "enabled": bool(inst.enabled), "accountId": inst.account_id,
                        "accountName": acct.name if acct is not None else None,
                        "accountProvider": acct.provider if acct is not None else None,
                        "virtualEquityPct": share,
                        "overallocMinResPct": 0.0 if stored is None else float(stored),
                        "overallocMinResPctStored": stored is not None,
                        "priority": priority,
                        "backtestable": refusal is None,
                        "refusal": refusal,
                    })
        except SQLAlchemyError as e:
            raise MultiExpertRefused(f"{where}: its expert instances cannot be read "
                                     f"({type(e).__name__}: {e})") from e
    return {"db": str(src), "instances": out}
