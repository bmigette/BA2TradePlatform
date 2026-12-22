"""Plain HTTP (non-UI) API routes, registered onto the NiceGUI app's underlying FastAPI
instance (see ``ui/main.py``: ``app`` there is the FastAPI app NiceGUI wraps -- the same
object ``app.on_shutdown`` already hooks into).

Two endpoints so far: the DB reload callback (an external caller -- a script, the DB-editing
UI in another process, an ops action -- can hit this after changing expert/account settings
directly in the database to force the running platform to drop its in-memory singleton
instance/settings caches -- and the market-condition resolvers built from those settings --
and re-read from the DB, without a full process restart) and a
manual schedule trigger (the API equivalent of the Scheduled Jobs page's "Run Now" button,
for restarting a job that's already fired today -- e.g. a screener scan that returned nothing
because of a since-fixed data bug -- without waiting for its next scheduled occurrence).

Also served under /api/v1 (see ba2_trade_platform/api/maintenance.py); these paths are the legacy aliases.
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..api.audit import AuditedRoute
from ..api.auth import require_access
from ..logger import logger

# Legacy /api/* paths: aliases of the /api/v1 maintenance endpoints (api/maintenance.py registers the same
# functions). Behind the same access rule as /api/v1 -- non-local callers need api_allow_remote, and with no
# api_token set the writes answer 403.
router = APIRouter(prefix="/api", tags=["reload"], route_class=AuditedRoute,
                   dependencies=[Depends(require_access)])


class ReloadRequest(BaseModel):
    """Scope of the reload. Both fields default to None, which reloads EVERYTHING (every
    cached expert instance + every cached account instance + a full schedule refresh) --
    the common case after an out-of-band settings edit whose scope isn't known precisely.
    Pass one or both ids to scope the reload to specific instances instead."""
    expert_instance_id: Optional[int] = None
    account_id: Optional[int] = None


@router.post("/reload")
def reload_from_db(body: ReloadRequest = ReloadRequest(), dry_run: bool = False):
    """Drop cached expert/account instances (which also drops their cached settings — see
    ExpertInstanceCache/AccountInstanceCache) so the next access re-reads from the DB, and
    queue an APScheduler schedule refresh so any changed run-schedule settings take effect.

    Cache invalidation is done directly and synchronously here (not solely via
    JobManager.refresh_expert_schedules): that method only QUEUES a control message for its
    background thread and is a no-op if the JobManager isn't running yet, so relying on it
    alone would make the "caches are now clear" guarantee this endpoint returns unreliable.
    The schedule refresh is still queued afterward as a best-effort addition on top.

    ``?dry_run=true`` drops and queues nothing, and names the cached instances a reload would drop.
    """
    from ..core.AccountInstanceCache import AccountInstanceCache
    from ..core.ExpertInstanceCache import ExpertInstanceCache
    from ..core.instance_registry import drop_market_condition_resolver
    from ..core.JobManager import get_job_manager

    if dry_run:
        everything = body.expert_instance_id is None and body.account_id is None
        return {
            "status": "dry_run",
            "dry_run": True,
            "expertsToReload": (ExpertInstanceCache.get_cache_stats()["expert_instance_ids"] if everything
                                else [i for i in [body.expert_instance_id] if i is not None]),
            "accountsToReload": "all" if everything else [i for i in [body.account_id] if i is not None],
            "schedulesRefresh": "all" if body.expert_instance_id is None else [body.expert_instance_id],
        }

    try:      # the iv_rank gate answer of the ATM-IV analysis-task hook is cached 5 min
        from ..modules.dataproviders.options.atm_iv_task_hook import invalidate_gate_cache
        invalidate_gate_cache()
    except Exception as e:  # noqa: BLE001 - never block a reload
        logger.warning(f"atm_iv_task_hook.invalidate_gate_cache failed: {e}")

    if body.expert_instance_id is None and body.account_id is None:
        experts_reloaded = ExpertInstanceCache.get_cache_stats()["expert_instance_ids"]
        ExpertInstanceCache.clear_cache()
        accounts_reloaded = "all"
        AccountInstanceCache.clear_cache()
        # The market-condition resolver caches one reader per (expert instance, profiles), keyed
        # on the ``market_condition_profile`` SETTING it reads through the instance cache just
        # dropped. Leaving it would keep serving a retired profile's snapshot after a reload that
        # reports the settings as re-read.
        drop_market_condition_resolver()
    else:
        experts_reloaded: List[int] = []
        accounts_reloaded: List[int] = []
        if body.expert_instance_id is not None:
            ExpertInstanceCache.invalidate_instance(body.expert_instance_id)
            drop_market_condition_resolver(body.expert_instance_id)
            experts_reloaded.append(body.expert_instance_id)
        if body.account_id is not None:
            AccountInstanceCache.invalidate_instance(body.account_id)
            accounts_reloaded.append(body.account_id)

    schedules_refresh_queued = False
    try:
        get_job_manager().refresh_expert_schedules(body.expert_instance_id)
        schedules_refresh_queued = True
    except Exception as e:  # noqa: BLE001 - best-effort side effect, must not fail the reload
        logger.warning(f"reload_from_db: schedule refresh queue failed: {e}")

    return {
        "status": "ok",
        "expertsReloaded": experts_reloaded,
        "accountsReloaded": accounts_reloaded,
        "schedulesRefreshQueued": schedules_refresh_queued,
    }


class RunScheduleRequest(BaseModel):
    """Which registered schedule to fire right now. ``subtype`` is the AnalysisUseCase
    VALUE ("enter_market" / "open_positions"), matching what's stored on the expert's
    execution_schedule_* settings -- not the Python repr."""
    expert_instance_id: int
    subtype: str


def run_schedule(expert_instance_id: int, subtype_text: str, dry_run: bool = False):
    """Manually fire a currently-registered scheduled analysis job right now -- the API
    equivalent of the Scheduled Jobs page's "Run Now" button. Restarting a job normally
    means waiting for its next cron occurrence (e.g. next Monday 09:30 ET); this lets an
    operator re-run TODAY'S occurrence immediately (e.g. after fixing a bug that caused it
    to return nothing) without touching the schedule itself.

    Looks up the LIVE APScheduler jobs for (expert_instance_id, subtype) to recover the
    exact ``symbol`` argument each resolved when it was registered (a special
    placeholder -- SCREENER/DYNAMIC/EXPERT/OPEN_POSITIONS -- or, for a static universe, one
    job per symbol: ALL of them are fired), then submits each through the SAME job_manager.submit_market_analysis() path the UI button
    calls (bypass_balance_check/bypass_transaction_check=True, matching a manual trigger).
    404s if no matching job is currently scheduled (e.g. the expert is disabled, or this
    subtype isn't configured for it).
    """
    from ..core.JobManager import get_job_manager
    from ..core.types import AnalysisUseCase

    try:
        subtype = AnalysisUseCase(subtype_text)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid subtype {subtype_text!r}; expected one of "
                   f"{[m.value for m in AnalysisUseCase]}",
        )

    jm = get_job_manager()
    # EVERY registered job of this expert + subtype, in registration order. An expert on a
    # placeholder universe (SCREENER / DYNAMIC / EXPERT / OPEN_POSITIONS) has one job; an
    # expert on a STATIC list has one job PER SYMBOL. Taking the first match only -- what this
    # did until 2026-11-12 -- ran a 97-name expert on its first name alone and answered 200,
    # so "run the schedule now" silently analysed 1% of it.
    symbols = []
    for job in jm._scheduled_jobs.values():
        args = getattr(job, "args", None) or []
        if len(args) >= 3 and args[0] == expert_instance_id and args[2] == subtype \
                and args[1] not in symbols:
            symbols.append(args[1])

    if not symbols:
        raise HTTPException(
            status_code=404,
            detail=f"No currently-scheduled job found for expert_instance_id="
                   f"{expert_instance_id}, subtype={subtype.value!r} "
                   f"(is the expert enabled? does it have this schedule configured?)",
        )

    if dry_run:
        return {
            "status": "dry_run",
            "would_submit": True,
            "expert_instance_id": expert_instance_id,
            "symbol": symbols[0],
            "symbols": symbols,
            "subtype": subtype.value,
        }
    tasks, skipped = [], []
    for symbol in symbols:
        try:
            task_id = jm.submit_market_analysis(
                expert_instance_id, symbol, subtype=subtype,
                bypass_balance_check=True, bypass_transaction_check=True,
            )
        except ValueError as e:
            # e.g. expert disabled/not found since the schedule was registered, or ENTER_MARKET
            # skipped because a transaction already exists for this expert+symbol. One symbol's
            # refusal must not hide the others: it is reported, never dropped.
            skipped.append({"symbol": symbol, "reason": str(e)})
            continue
        if task_id is None:
            skipped.append({"symbol": symbol, "reason": "analysis skipped (e.g. an existing "
                            "transaction already covers this expert+symbol)"})
            continue
        tasks.append({"symbol": symbol, "task_id": task_id})

    if not tasks:
        raise HTTPException(
            status_code=409,
            detail="Nothing was queued: " + "; ".join(
                f"{s['symbol']}: {s['reason']}" for s in skipped),
        )

    logger.info(
        f"run_schedule_now: manually triggered expert={expert_instance_id} "
        f"subtype={subtype.value} -> {len(tasks)} task(s) "
        f"{[(t['symbol'], t['task_id']) for t in tasks]}"
        + (f", {len(skipped)} skipped {skipped}" if skipped else "")
    )
    # ``task_id`` / ``symbol`` are the FIRST queued job's (the whole answer for a one-job
    # expert, kept for existing callers); ``tasks`` and ``skipped`` account for every symbol.
    return {
        "status": "ok",
        "task_id": tasks[0]["task_id"],
        "expert_instance_id": expert_instance_id,
        "symbol": tasks[0]["symbol"],
        "subtype": subtype.value,
        "tasks": tasks,
        "skipped": skipped,
    }


@router.post("/run-schedule")
def run_schedule_now(body: RunScheduleRequest, dry_run: bool = False):
    """Fire a registered schedule now (see ``run_schedule``); also served as POST /api/v1/run-schedule."""
    return run_schedule(body.expert_instance_id, body.subtype, dry_run=dry_run)


class ProcessRecommendationsRequest(BaseModel):
    """Which expert's recent recommendations to push through its enter_market ruleset, and
    how far back to look. ``lookback_days`` matches the "How many days back" box on the
    Trade Recommendations card's dialog (default 1, as there)."""
    expert_instance_id: int
    lookback_days: int = 1


@router.post("/process-recommendations")
def process_recommendations(body: ProcessRecommendationsRequest, dry_run: bool = False):
    """Run the classic risk-manager pass over an expert's EXISTING recommendations -- the API
    equivalent of the Trade Recommendations card's "Process Recommendations" button.

    WHY A THIRD ENDPOINT. The pass normally fires by itself when an expert's last analysis
    task completes. When it does not -- 2026-09-07, a self-deadlock in the trigger left expert
    10's four actionable recommendations unevaluated until a restart -- the only way to run it
    afterwards was that UI dialog, which selects the expert from a Quasar dropdown that no
    script can drive. ``/run-schedule`` is the wrong tool for this case: it re-runs the whole
    ANALYSIS, minting new recommendations and re-scanning the screener, when the
    recommendations already exist and merely went unprocessed.

    This makes the SAME call the dialog makes -- ``process_expert_recommendations_after_analysis``
    with the same lookback semantics -- so the two cannot drift. It runs in FastAPI's worker
    threadpool (a plain ``def``), exactly as the dialog runs it in an executor: the pass blocks
    on broker round trips and must not sit on the event loop.

    Every guard the pass itself applies still applies -- HOLDs are skipped, an existing
    open/waiting transaction for the symbol blocks a duplicate entry, automated trading must be
    enabled -- so calling this twice is safe; the second call finds nothing left to do.

    ``?dry_run=true`` is REFUSED (400): the pass decides and submits in one go, so there is no honest
    answer to "what would it do" without doing it.
    """
    if dry_run:
        raise HTTPException(status_code=400,
                            detail="process-recommendations has no dry run: the pass creates and submits orders as "
                                   "it decides. Nothing was run. Call it without dry_run to execute it.")
    from ..core.TradeManager import get_trade_manager
    from ..core.db import InstanceNotFound, get_instance
    from ..core.models import ExpertInstance

    if body.lookback_days < 1:
        raise HTTPException(status_code=400,
                            detail=f"lookback_days must be >= 1, got {body.lookback_days}")
    # ``get_instance`` RAISES on a missing row (its docstring says None; the code enforces a
    # raise-if-not-found contract, and the first live probe of this route learned that as a
    # bare 500). Both spellings are handled so the answer is a 404 either way.
    try:
        record = get_instance(ExpertInstance, body.expert_instance_id)
    except InstanceNotFound:
        record = None
    if record is None:
        raise HTTPException(status_code=404,
                            detail=f"No expert instance with id {body.expert_instance_id}")
    try:
        created = get_trade_manager().process_expert_recommendations_after_analysis(
            body.expert_instance_id, lookback_days=body.lookback_days, trigger="manual") or []
    except Exception as e:  # noqa: BLE001 -- surface the pass's own error, do not swallow it
        logger.error(f"process_recommendations: pass failed for expert "
                     f"{body.expert_instance_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Recommendation processing failed: {e}")
    order_ids = [o.id for o in created]
    logger.info(f"process_recommendations: expert={body.expert_instance_id} "
                f"lookback_days={body.lookback_days} -> {len(order_ids)} order(s) {order_ids}")
    return {
        "status": "ok",
        "expert_instance_id": body.expert_instance_id,
        "lookback_days": body.lookback_days,
        "created_orders": order_ids,
    }
