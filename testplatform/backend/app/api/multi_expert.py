"""Multi-expert backtest API (/api/multi-expert): launch a run from a spec, list / view / cancel /
delete runs, and the read-only views of live trade DBs the launch form uses.

A spec refusal (``MultiExpertRefused`` from ``parse_spec``) is HTTP 400 with the refusal's own message
as ``detail`` (the UI prints it verbatim) and nothing is created or queued. A run executes in a child
process on the dedicated single-worker multi-expert queue (app.services.multi_expert_runs). The
report is the dict ``assemble_report`` returns, unchanged: the CLI and the UI produce the same report
for the same spec.
"""
import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.models import get_db
from app.models.multi_expert_run import MULTI_EXPERT_ACTIVE, MultiExpertRun
from app.services import multi_expert_runs as R
from app.services.backtest.multi_expert import MultiExpertRefused

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/multi-expert", tags=["multi-expert"])

#: Small columns only: the list never reads the report / spec blobs.
_LIGHT = ("id", "name", "status", "window_start", "window_end", "initial_cash", "member_count",
          "member_labels", "total_share_pct", "oversubscribed", "total_return", "max_drawdown",
          "annualized_return", "profit", "final_equity", "total_trades", "gap_total_return",
          "gap_profit", "gap_max_drawdown", "gap_annualized_return", "error", "task_id",
          "created_at", "started_at", "finished_at")


def _iso(v):
    return v.isoformat() if v is not None else None


def _camel(k: str) -> str:
    head, *rest = k.split("_")
    return head + "".join(p.capitalize() for p in rest)


def _light(values: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for k, v in values.items():
        if k == "error":
            # The list shows the reason's first line; the detail carries the full text (traceback).
            out["errorSummary"] = v.splitlines()[0][:300] if v else None
        else:
            out[_camel(k)] = _iso(v) if k.endswith("_at") else v
    return out


class RunRequest(BaseModel):
    """A run: its display name and the spec, exactly as ``ba2-test multi-expert run --spec`` reads it
    (docs/MULTI-EXPERT-BACKTEST.md)."""
    name: str
    spec: Dict[str, Any]


def _row(db, run_id: int) -> MultiExpertRun:
    row = db.query(MultiExpertRun).filter(MultiExpertRun.id == run_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"multi-expert run {run_id} not found")
    return row


def _detail(row: MultiExpertRun) -> Dict[str, Any]:
    out = _light({c: getattr(row, c) for c in _LIGHT})
    task = R.task_state(row.task_id)
    interrupted = R.is_interrupted(row, task)
    out.update({
        "error": row.error,
        "taskStatus": task,
        "interrupted": interrupted,
        "canCancel": row.status in MULTI_EXPERT_ACTIVE,
        "canDelete": row.status not in MULTI_EXPERT_ACTIVE,
        "spec": row.spec,
        "report": row.report,
    })
    return out


@router.post("/runs")
def create_run(req: RunRequest, db: Session = Depends(get_db)):
    try:
        row = R.create_run(db, req.name, req.spec)
    except MultiExpertRefused as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info(f"multi-expert run {row.name!r} created (id {row.id}, task {row.task_id})")
    return _detail(row)


@router.get("/runs")
def list_runs(db: Session = Depends(get_db)):
    # A run whose child died hard is settled first (failed with the task's error), so the list never
    # shows "running" for a run nothing runs.
    R.reconcile_active()
    db.rollback()       # a read transaction opened before the reconcile must not hide its writes
    cols = [getattr(MultiExpertRun, c) for c in _LIGHT]
    rows = db.query(*cols).order_by(MultiExpertRun.id.desc()).all()
    return {"runs": [_light(dict(zip(_LIGHT, r))) for r in rows]}


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_db)):
    row = _row(db, run_id)
    if R.reconcile_run(row.id, row.status, row.task_id):
        db.rollback()   # re-read the settled row in a fresh transaction
        row = _row(db, run_id)
    return _detail(row)


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: int, db: Session = Depends(get_db)):
    row = _row(db, run_id)
    try:
        R.cancel_run(db, row)
    except R.MultiExpertRunError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return _detail(row)


@router.delete("/runs/{run_id}")
def delete_run(run_id: int, db: Session = Depends(get_db)):
    row = _row(db, run_id)
    try:
        R.delete_run(db, row)
    except R.MultiExpertRunError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"deleted": run_id}


@router.get("/live-dbs")
def live_dbs():
    return R.live_dbs()


@router.get("/live-instances")
def live_instances(db: str = Query(..., description="path of a live trade DB file")):
    try:
        return R.live_instances(db)
    except MultiExpertRefused as e:
        raise HTTPException(status_code=400, detail=str(e))
