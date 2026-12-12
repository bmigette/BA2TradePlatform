"""
Standalone multi-expert worker: runs ONE multi-expert backtest task in its own process.

Usage:
    python multi_expert_worker.py <task_id>

Spawned by the multi-expert TaskQueueService (use_subprocess=True, one worker). A run must never
execute inside the serve master: ``run_multi_expert`` turns INFO logging off process-wide for the
whole run. This process runs ``app.services.multi_expert_runs.handle_multi_expert`` (which writes the
MultiExpertRun row) and then the task row; a cancel terminates it from the master.
"""

import logging
import os
import sys
import traceback
from datetime import datetime

backend_dir = os.path.dirname(os.path.abspath(__file__))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)


def _finish_task(task_id: str, status: str, error, result) -> None:
    """Write the task row's outcome, unless the master cancelled it meanwhile (CANCELLED stays)."""
    from app.models import SessionLocal, TaskQueue
    db = SessionLocal()
    try:
        t = db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()
        if t is None or t.status == "cancelled":
            return
        t.status = status
        t.result = result
        t.error_message = error
        t.completed_at = datetime.now()
        t.progress = 100.0
        db.commit()
    finally:
        db.close()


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
    from app.services.multi_expert_runs import handle_multi_expert, mark_failed_if_active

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

    try:
        result = handle_multi_expert(task_id, payload)
    except Exception as e:
        logger.error(f"Multi-expert worker error for task {task_id}: {e}", exc_info=True)
        msg = f"multi-expert worker error: {type(e).__name__}: {e}\n\n{traceback.format_exc()}"
        if "run_id" in payload:
            mark_failed_if_active(int(payload["run_id"]), msg)
        _finish_task(task_id, "failed", msg, None)
        return 1

    status = result["status"]
    if status == "completed":
        _finish_task(task_id, "completed", None, result)
    elif status == "cancelled":
        _finish_task(task_id, "cancelled", None, result)
    else:
        _finish_task(task_id, "failed", result["error"], result)
    logger.info(f"Multi-expert worker finished task {task_id}: {status}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python multi_expert_worker.py <task_id>")
        sys.exit(1)
    sys.exit(run_task(sys.argv[1]))
