"""
Standalone multi-expert worker: runs ONE multi-expert backtest task in its own process.

Usage:
    python multi_expert_worker.py <task_id>

Spawned by the multi-expert TaskQueueService (use_subprocess=True, one worker). A run must never
execute inside the serve master: ``run_multi_expert`` turns INFO logging off process-wide for the
whole run. This process runs ``app.services.multi_expert_runs.handle_multi_expert`` (which writes the
MultiExpertRun row) and then the task row; a cancel terminates it from the master.

The child outliving its master is guarded three ways: it records its pid on the run row (a restarted
master terminates a verified orphan before it starts the queue), a watchdog thread exits the process
as soon as its task row is no longer ``running`` (cancelled, or ``stopped`` by a new master's
recovery), and the task row is only ever written while it is still ``running`` (a late finish never
overwrites what a new master recorded).
"""

import logging
import os
import sys
import threading
import traceback
from datetime import datetime

backend_dir = os.path.dirname(os.path.abspath(__file__))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)


#: Seconds between the watchdog's reads of the task row.
TASK_WATCH_SECONDS = 15.0
#: Exit code of a worker that stopped because its task row was no longer ``running``.
EXIT_TASK_NOT_RUNNING = 3


def _finish_task(task_id: str, status: str, error, result) -> bool:
    """Write the task row's outcome, only while the row is still ``running`` (one conditional UPDATE):
    a CANCELLED row stays cancelled, and a row a restarted master marked ``stopped`` is never
    overwritten by an orphan's late finish. True when the row was written."""
    from app.models import SessionLocal, TaskQueue
    db = SessionLocal()
    try:
        n = (db.query(TaskQueue).filter(TaskQueue.task_id == task_id, TaskQueue.status == "running")
             .update({"status": status, "result": result, "error_message": error,
                      "completed_at": datetime.now(), "progress": 100.0}, synchronize_session=False))
        db.commit()
    finally:
        db.close()
    if n != 1:
        logging.getLogger("multi_expert_worker").warning(
            f"Task {task_id} is no longer running (cancelled, or recovered by a restarted server): its "
            f"outcome {status!r} is not written")
    return n == 1


def _watch_task(task_id: str, stop: threading.Event, interval: float, exit_fn) -> None:
    """Every ``interval`` s: once the task row is no longer ``running`` (cancelled, ``stopped`` by a
    restarted master, or gone) the run is not this process's any more: ``exit_fn(EXIT_TASK_NOT_RUNNING)``
    (``os._exit``: the run is hours deep in the engine, nothing else can stop it). Returns once ``stop``
    is set (the outcome is being written). A failed read is logged and retried."""
    from app.services.multi_expert_runs import task_state
    log = logging.getLogger("multi_expert_worker")
    while not stop.wait(interval):
        try:
            status = task_state(task_id)
        except Exception as e:  # noqa: BLE001 -- a transient DB error must not kill the run; said loudly
            log.warning(f"Task {task_id}: the watchdog could not read the task row ({type(e).__name__}: {e})")
            continue
        if stop.is_set():
            return
        if status != "running":
            log.error(f"Task {task_id} is {status or 'gone'}, no longer running: this worker (pid "
                      f"{os.getpid()}) exits without writing anything")
            exit_fn(EXIT_TASK_NOT_RUNNING)
            return


def run_task(task_id: str) -> int:
    """Run the multi-expert task ``task_id``. Returns the process exit code (0: the outcome, success
    or failure, is recorded on the rows; 1: the worker itself failed)."""
    try:
        from app.logging_config import setup_logging
        setup_logging()
    except Exception as e:  # noqa: BLE001 -- logging must not stop the run; said on stderr
        logging.basicConfig(level=logging.INFO)
        logging.getLogger("multi_expert_worker").warning(f"setup_logging failed ({e}); basic logging")

    logger = logging.getLogger("multi_expert_worker")
    logger.info(f"Multi-expert worker started for task {task_id} (PID={os.getpid()})")

    from app.models import SessionLocal, TaskQueue
    from app.services.multi_expert_runs import (clear_worker_pid, handle_multi_expert, mark_failed_if_active,
                                                record_worker_pid)

    db = SessionLocal()
    try:
        task = db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()
        if task is None:
            logger.error(f"Task {task_id} not found")
            return 1
        if task.status != "running":
            logger.warning(f"Task {task_id} status is '{task.status}', expected 'running'; not run")
            return 0
        payload = dict(task.payload or {})
    finally:
        db.close()

    run_id = int(payload["run_id"]) if "run_id" in payload else None
    if run_id is not None and not record_worker_pid(run_id, task_id, os.getpid()):
        logger.warning(f"Task {task_id}: run {run_id} is not pending/running for this task; pid not recorded")
    stop_watch = threading.Event()
    threading.Thread(target=_watch_task, args=(task_id, stop_watch, TASK_WATCH_SECONDS, os._exit),
                     name="multi-expert-task-watchdog", daemon=True).start()
    try:
        try:
            result = handle_multi_expert(task_id, payload)
        except Exception as e:
            stop_watch.set()
            logger.error(f"Multi-expert worker error for task {task_id}: {e}", exc_info=True)
            msg = f"multi-expert worker error: {type(e).__name__}: {e}\n\n{traceback.format_exc()}"
            if run_id is not None:
                mark_failed_if_active(run_id, msg)
            _finish_task(task_id, "failed", msg, None)
            return 1
        stop_watch.set()
        status = result["status"]
        if status == "completed":
            _finish_task(task_id, "completed", None, result)
        elif status == "cancelled":
            _finish_task(task_id, "cancelled", None, result)
        else:
            _finish_task(task_id, "failed", result["error"], result)
        logger.info(f"Multi-expert worker finished task {task_id}: {status}")
        return 0
    finally:
        stop_watch.set()
        if run_id is not None:
            clear_worker_pid(run_id, os.getpid())


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python multi_expert_worker.py <task_id>")
        sys.exit(1)
    sys.exit(run_task(sys.argv[1]))
