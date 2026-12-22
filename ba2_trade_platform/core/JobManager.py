"""
Job Manager for BA2 Trade Platform

This module manages scheduled and manual analysis jobs using APScheduler.
It handles:
- Reading expert settings and creating scheduled analysis jobs
- Accepting manual analysis job requests
- Managing job lifecycle and queue interaction
"""

import threading
import time
import queue
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from enum import Enum
from zoneinfo import ZoneInfo
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.job import Job
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlmodel import Session, select

from ba2_common.core.schedule_genes import describe_schedule, schedule_refusal_message, schedule_weekday_enabled
from ba2_common.core.utils import normalize_symbol
from ..core.utils import get_expert_instance_from_id
from ..logger import logger
from .db import get_all_instances, get_db, get_instance, get_setting
from .interfaces import MarketExpertInterface
from .models import ExpertInstance, ExpertSetting, Instrument
from .WorkerQueue import get_worker_queue, AnalysisTask
from .types import WorkerTaskStatus

# Scheduler id of the periodic account/order/transaction reconciliation job.
ACCOUNT_REFRESH_JOB_ID = "account_refresh_job"

#: Experts whose ENTER_MARKET analysis is so long (FMPSenateTraderWeight: ONE basket analysis, 20-45 minutes) that
#: "entry before manage" would hold their exits back past the safety timer, every run day. Their OPEN_POSITIONS pass
#: is never parked: it runs at its scheduled minute as its own ``ExpertRun``, and the entry run of the same minute
#: orders nothing until it is finished. Every other expert keeps the backtest's order (entry, then manage;
#: WorkerQueue.defer_open_positions_if_entry_in_flight). To put an expert back on that order, take it out of this set.
EXITS_AHEAD_EXPERTS = frozenset({"FMPSenateTraderWeight"})
#: Batch id suffix of that separate exit run.
EXITS_BATCH_SUFFIX = "_exits"

# Scheduler id of the daily ATM-IV sampler that feeds IVRankCondition.
IV_SNAPSHOT_JOB_ID = "option_iv_snapshot_job"
# 16:30 America/New_York, Mon-Fri: half an hour after the regular close, so the sample
# is a settled end-of-day IV rather than a mid-session print. Deliberately a CRON in
# MARKET time and not an IntervalTrigger -- the series is an unweighted 252-day
# percentile, so "one sample per trading day" is part of the statistic's definition.
IV_SNAPSHOT_HOUR, IV_SNAPSHOT_MINUTE = 16, 30

# Scheduler id of the pre-open FRED macro refresh (review 2026-09-26, I3).
FRED_PREOPEN_JOB_ID = "fred_preopen_refresh_job"
# 09:00 America/New_York, Mon-Fri: half an hour BEFORE the 09:30 analyses, so they read macro
# files fetched that morning instead of depending on ~21 FRED/ALFRED requests succeeding at the
# instant they run (entries are weekly: one failed 09:30 costs a week). A read that still finds
# a file not covering today refetches it itself (guarded, with a backoff) and otherwise REFUSES.
FRED_PREOPEN_HOUR, FRED_PREOPEN_MINUTE = 9, 0
#: Minutes after 09:00 at which the series that failed the pre-open refresh are tried again
#: (09:10, 09:20), so a FRED outage burst does not reach the 09:30 pass.
FRED_PREOPEN_RETRY_DELAYS_MIN = (10, 10)

# Scheduler id of the pre-open ATM-IV history warm (incident 2026-10-12: the 09:30 pass hit FMP's
# 429 window and every iv_rank gate stayed closed). 08:30 America/New_York, Mon-Fri; the job stops by
# 09:20 ET and never runs inside the 09:25-09:45 collision window.
IV_WARM_JOB_ID = "iv_history_preopen_warm_job"
#: iv-v1 live gates: the pre-decision prefetch of the prior session's Alpha Vantage chains. Scheduled
#: ONLY while an enabled expert has an active iv gate (see _schedule_iv_chain_prefetch_job).
IV_CHAIN_PREFETCH_JOB_ID = "iv_chain_prefetch_job"
IV_WARM_HOUR, IV_WARM_MINUTE = 8, 30

# Scheduler id of the daily corporate-actions refresh of the Alpaca history cache (plan
# 2026-10-24-history-source-task11, Task 6). 08:30 America/New_York, Mon-Fri: after Alpaca posts overnight
# actions, before the 09:30 entry window and never ON 09:30 (FMP collision). Armed only while an account
# has ohlcv_history_source = alpaca; a failed run is retried every 15 minutes, 3 times.
HISTORY_CA_JOB_ID = "history_corporate_actions_job"
HISTORY_CA_HOUR, HISTORY_CA_MINUTE = 8, 30
HISTORY_CA_RETRY_DELAY_MIN = 15
HISTORY_CA_MAX_RETRIES = 3
from .types import AnalysisUseCase


_ORDINALS = {1: "1st", 2: "2nd", 3: "3rd"}
_WEEKDAY_ABBR = {
    "monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu",
    "friday": "fri", "saturday": "sat", "sunday": "sun",
}

# A schedule's ``times``/``days`` are ambiguous on their own: "09:30" could mean this
# machine's clock or the exchange's. ``time_basis: "market"`` pins them to NYSE wall-clock
# time via an explicit CronTrigger timezone (DST-safe on both sides -- US and EU change
# clocks on different dates, so a static UTC-offset hack would drift twice a year).
# Absence of the key (legacy configs) means "local" -- the historical, unqualified behaviour.
_MARKET_TZ = ZoneInfo("America/New_York")

#: The operator kill switch of the live session guard (declared in ``core.app_settings``).
SESSION_GUARD_SETTING = "scheduled_session_guard_enabled"


def build_monthly_cron(ordinal: int, weekday: str, hour: int, minute: int,
                        market_time: bool = False) -> CronTrigger:
    """Build a CronTrigger firing on the Nth weekday of each month (e.g. 1st Monday).

    APScheduler natively supports the "<ordinal> <weekday>" day expression
    (e.g. "1st mon"), which is robust to month length and weekends.
    Only ordinals 1-3 are supported (per product decision).

    ``market_time=True`` pins ``hour``/``minute``/the weekday to US/Eastern (NYSE) wall-clock
    time instead of this machine's local timezone -- see ``_MARKET_TZ``.
    """
    if ordinal not in _ORDINALS:
        raise ValueError(f"ordinal must be 1, 2 or 3 (got {ordinal})")
    wd = _WEEKDAY_ABBR.get(weekday.lower())
    if not wd:
        raise ValueError(f"invalid weekday {weekday!r}")
    return CronTrigger(day=f"{_ORDINALS[ordinal]} {wd}", hour=hour, minute=minute,
                        timezone=_MARKET_TZ if market_time else None)


def parse_schedule_times(times: List[str]) -> List[tuple]:
    """``[(hour, minute), ...]``: EVERY configured ``HH:MM``, de-duplicated and in clock order.

    The schedule dict's ``times`` list may hold several entries (the settings UI accepts them and the
    backtest honours them all); the parser used to schedule only the first. Raises ``ValueError`` on
    an entry that is not ``HH:MM`` -- the caller turns that into "no job" with an ERROR, exactly as an
    unparseable first time did."""
    parsed = set()
    for raw in times:
        hour, minute = map(int, str(raw).split(':'))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"time {raw!r} is not a valid HH:MM")
        parsed.add((hour, minute))
    return sorted(parsed)


def _one_or_all(triggers: list):
    """The single trigger itself (identical to the single-time behaviour), or an ``OrTrigger``
    that fires at each of them. ONE scheduler job either way, so the job id, its removal and the
    refresh path are unchanged and cannot collide."""
    return triggers[0] if len(triggers) == 1 else OrTrigger(triggers)


def assemble_monthly_schedule(ordinal: int, weekday: str, times: List[str],
                               time_basis: str = "local") -> Dict[str, Any]:
    """Build the monthly schedule config dict consumed by ``_parse_schedule``.

    Kept next to ``_parse_schedule``/``build_monthly_cron`` so the UI and the parser
    share one definition of the monthly shape and cannot drift apart.
    """
    return {
        "frequency": "monthly",
        "ordinal": int(ordinal),
        "weekday": str(weekday).lower(),
        "times": list(times),
        "time_basis": time_basis,
    }


def should_schedule_open_positions(expert_properties: Dict[str, Any]) -> bool:
    """Whether the open-positions analysis job should be scheduled for an expert.

    Defaults to True (backward compatible). Experts that handle entries and exits
    in a single batch run (e.g. FactorRanker) set ``schedules_open_positions=False``
    in their ``get_expert_properties`` so no separate OPEN_POSITIONS job is created.
    """
    return expert_properties.get('schedules_open_positions', True)


def ensure_instrument_exists(symbol: str) -> str:
    """Create the ``auto_added`` Instrument row for ``symbol`` if it is missing.

    Lifted out of ``JobManager.submit_market_analysis`` so it can be tested: that
    method needs a live worker queue and an enabled expert before it ever reaches
    the auto-add. Behaviour is unchanged apart from normalisation.

    ``instrument.name`` is UNIQUE, so the symbol is normalised (.strip().upper())
    before BOTH the lookup and the insert, and the normalised form is returned for
    the caller to use downstream.

    Args:
        symbol: raw symbol, any case, possibly padded.

    Returns:
        str: the normalised symbol (``""`` for a blank input, in which case
        nothing is written).
    """
    symbol = normalize_symbol(symbol)
    if not symbol:
        logger.warning("ensure_instrument_exists: blank symbol, nothing to add")
        return symbol

    with get_db() as session:
        existing_instrument = session.exec(
            select(Instrument).where(Instrument.name == symbol)
        ).first()
        if not existing_instrument:
            session.add(Instrument(
                name=symbol,
                instrument_type='stock',  # Default to stock
                categories=[],
                labels=['auto_added'],
            ))
            try:
                session.commit()
                logger.info(f"Auto-added instrument '{symbol}' to database with label 'auto_added'")
            except IntegrityError:
                # instrument.name is UNIQUE and this is a select-then-insert: another
                # thread (the auto-adder worker, or a second scheduled job) inserted
                # the same symbol inside the window. Losing that race is not an error
                # -- the row we wanted exists -- but anything else that violates a
                # constraint must still surface.
                session.rollback()
                winner = session.exec(
                    select(Instrument).where(Instrument.name == symbol)
                ).first()
                if winner is None:
                    raise
                logger.info(f"Instrument '{symbol}' was created concurrently; using the existing row")
    return symbol


class ControlMessageType(Enum):
    """Types of control messages for JobManager."""
    REFRESH_EXPERT_SCHEDULES = "refresh_expert_schedules"
    SHUTDOWN = "shutdown"


@dataclass
class ControlMessage:
    """Control message for JobManager operations."""
    message_type: ControlMessageType
    expert_instance_id: Optional[int] = None
    data: Optional[Dict[str, Any]] = None


class JobManager:
    """
    Manages scheduled and manual analysis jobs for expert instances.
    """
    
    def __init__(self):
        """Initialize the JobManager.

        One cron tick triggers hundreds of (expert, symbol) jobs at once.
        With APScheduler's default misfire_grace_time of 1 second, jobs that
        don't run within 1s of their scheduled time are silently dropped.
        We raise the grace window so jobs queue up and execute as the
        executor pool drains, rather than being lost.

        Executor pool size stays at the default (10) — scheduled jobs are
        meant to queue. Each job is a fast non-blocking enqueue into the
        WorkerQueue, which is where the real concurrency limit should live.
        """
        job_defaults = {
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 600,  # 10 minutes
        }
        from .ScheduledExpertExecutor import ScheduledExpertExecutor
        self._scheduler = BackgroundScheduler(job_defaults=job_defaults,
                                             executors={"experts": ScheduledExpertExecutor()})
        self._scheduler.start()
        self._running = False
        self._scheduled_jobs: Dict[str, Job] = {}  # Maps job_id to APScheduler Job
        self._lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._dispatched_slots = set()

        # Running live expert instances keyed by expert_instance_id
        self._live_experts: Dict[int, Any] = {}

        # Control queue for asynchronous operations
        self._control_queue = queue.Queue()
        self._control_thread = None
        self._control_thread_running = False

        # Account-refresh watchdog state. Deliberately a plain thread rather than an
        # APScheduler job: the failure it guards against is remove_all_jobs() wiping
        # scheduled jobs, which would take a scheduled watchdog down with it.
        self._last_account_refresh_completed: Optional[datetime] = None
        self._watchdog_thread = None
        self._watchdog_running = False

        logger.info("JobManager initialized")
        
    def start(self):
        """Start the job manager and schedule all expert analysis jobs."""
        if self._running:
            logger.warning("JobManager is already running")
            return
            
        with self._lock:
            self._running = True
            
        logger.info("Starting JobManager...")
        _iv_prefetch_stop(False)            # a restart re-arms a prefetch a previous stop() halted
        
        # Start control thread for asynchronous operations
        self._start_control_thread()
        
        # Schedule all expert jobs
        self._schedule_all_expert_jobs()

        # Schedule every non-expert ("system") job -- account refresh, the daily
        # ATM-IV sampler, the pre-open FRED refresh, and (once the warm queue is up)
        # the warm settlement jobs. See _schedule_system_jobs for why this is ONE call.
        self._schedule_system_jobs()

        # Watch it for the rest of the process lifetime: losing this job is silent.
        self._start_account_refresh_watchdog()

        # State of the session-guard kill switch, announced like the other armed/inert features.
        self._session_guard_enabled(announce=True)
        self._prewarm_session_calendar()

        # Announce which iv_rank-gated rules are still inert and which are armed.
        import threading as _th
        _th.Thread(target=self._ensure_dgs3mo, args=(True,), name="dgs3mo-startup", daemon=True).start()
        self._report_iv_rank_readiness()
        self._iv_warm_catchup_if_due()
        self._iv_chain_prefetch_catchup_if_due()

        logger.info("JobManager started successfully")
        
    def stop(self):
        """Stop the job manager and clear all scheduled jobs."""
        if not self._running:
            logger.warning("JobManager is not running")
            return

        logger.info("Stopping JobManager...")

        # A running iv-v1 chain prefetch stops at its next check (per symbol, budget wait, request), so
        # it cannot hold the scheduler's shutdown -- and a restart at 07:00 -- until its 09:45 deadline.
        _iv_prefetch_stop(True)

        # Stop the watchdog first so it cannot re-arm jobs during shutdown.
        self._stop_account_refresh_watchdog()

        # Stop all running live experts
        self._stop_all_live_experts()

        # Stop control thread
        self._stop_control_thread()

        with self._lock:
            self._running = False

        # Remove all scheduled jobs
        self._scheduler.remove_all_jobs()
        self._scheduled_jobs.clear()

        logger.info("JobManager stopped")
    
    def refresh_expert_schedules(self, expert_instance_id: int = None):
        """
        Request refresh of scheduled jobs for a specific expert or all experts.
        This method is non-blocking and queues the request for asynchronous processing.
        
        Args:
            expert_instance_id: If provided, only refresh this expert's schedule.
                              If None, refresh all expert schedules.
        """
        if not self._running:
            logger.warning("JobManager is not running - cannot refresh schedules")
            return
            
        logger.info(f"Queuing schedule refresh request for expert {expert_instance_id or 'all experts'}")
        
        # Queue the refresh request for asynchronous processing
        control_message = ControlMessage(
            message_type=ControlMessageType.REFRESH_EXPERT_SCHEDULES,
            expert_instance_id=expert_instance_id
        )
        
        try:
            self._control_queue.put_nowait(control_message)
            logger.debug(f"Schedule refresh request queued for expert {expert_instance_id or 'all experts'}")
        except queue.Full:
            logger.error("Control queue is full - cannot queue schedule refresh request", exc_info=True)
    
    def _refresh_expert_schedules_sync(self, expert_instance_id: int = None):
        """
        Internal method to synchronously refresh scheduled jobs.
        This runs on the control thread to avoid blocking the UI.

        Args:
            expert_instance_id: If provided, only refresh this expert's schedule.
                              If None, refresh all expert schedules.
        """
        logger.info(f"Refreshing expert schedules for expert {expert_instance_id or 'all experts'}")

        # Invalidate the expert instance cache so settings are reloaded
        from .ExpertInstanceCache import ExpertInstanceCache
        if expert_instance_id:
            ExpertInstanceCache.invalidate_instance(expert_instance_id)
        else:
            ExpertInstanceCache.clear_cache()

        with self._lock:
            if expert_instance_id:
                # Stop any running live expert for this ID before restarting
                self._stop_live_expert(expert_instance_id)

                # Remove existing scheduled jobs for this expert
                logger.debug(f"Current _scheduled_jobs before removal: {list(self._scheduled_jobs.keys())}")
                jobs_to_remove = [job_id for job_id in self._scheduled_jobs.keys()
                                if job_id.startswith(f"expert_{expert_instance_id}_")]
                logger.debug(f"Jobs to remove for expert {expert_instance_id}: {jobs_to_remove}")

                for job_id in jobs_to_remove:
                    try:
                        self._scheduler.remove_job(job_id)
                        del self._scheduled_jobs[job_id]
                        logger.debug(f"Removed existing job {job_id} for expert {expert_instance_id}")
                    except Exception as e:
                        logger.warning(f"Error removing job {job_id}: {e}")

                logger.debug(f"_scheduled_jobs after removal: {list(self._scheduled_jobs.keys())}")

                # Re-schedule this expert's jobs (or restart live thread)
                logger.debug(f"Re-scheduling jobs for expert {expert_instance_id}")
                self._schedule_expert_analysis(expert_instance_id)
                logger.debug(f"_scheduled_jobs after re-scheduling: {list(self._scheduled_jobs.keys())}")
                # This expert may have gained or lost the last active iv-v1 gate (added, enabled,
                # disabled, ruleset/profile changed): (un)schedule the chain prefetch accordingly.
                self._schedule_iv_chain_prefetch_job()
            else:
                # Stop all live experts before full refresh
                self._stop_all_live_experts()
                # Refresh all schedules
                self._scheduler.remove_all_jobs()
                self._scheduled_jobs.clear()
                self._schedule_all_expert_jobs()
                # remove_all_jobs() above also deletes every NON-expert ("system") job --
                # account refresh, the ATM-IV sampler, the pre-open FRED refresh, the warm
                # settlement jobs -- so they must all be re-established here. Without this
                # the account refresh job was silently dropped on the first "refresh all
                # schedules" and account/order/transaction reconciliation stopped for 4
                # days while the process kept trading (2026-07-23 incident); the IV
                # snapshot job had the identical bug (2026-09-29). See
                # _schedule_system_jobs for the single list this now reads from.
                self._schedule_system_jobs()

        logger.info("Expert schedules refreshed successfully")
    
    def _schedule_expert_analysis(self, expert_instance_id: int):
        """Schedule analysis jobs for a specific expert instance by ID."""
        try:
            expert_instance = get_instance(ExpertInstance, expert_instance_id)
            if not expert_instance:
                logger.warning(f"Expert instance {expert_instance_id} not found")
                return
                
            if not expert_instance.enabled:
                logger.debug(f"Expert instance {expert_instance_id} is disabled - skipping scheduling")
                return
                
            self._schedule_expert_jobs(expert_instance)
            
        except Exception as e:
            logger.error(f"Error scheduling jobs for expert instance {expert_instance_id}: {e}", exc_info=True)
        
    def shutdown(self):
        """Shutdown the job manager completely."""
        self.stop()
        self._scheduler.shutdown()
        logger.info("JobManager shutdown complete")
        
    def submit_market_analysis(self, expert_instance_id: int, symbol: str, subtype: str = AnalysisUseCase.ENTER_MARKET, priority: int = 0, bypass_balance_check: bool = False, bypass_transaction_check: bool = False, batch_id: Optional[str] = None) -> str:
        """
        Submit a manual analysis job to the worker queue.
        
        Args:
            expert_instance_id: The expert instance ID
            symbol: The symbol to analyze
            subtype: Analysis use case (AnalysisUseCase.ENTER_MARKET or AnalysisUseCase.OPEN_POSITIONS)
            priority: Task priority (lower = higher priority)
            bypass_balance_check: If True, skip balance verification (used for manual analysis)
            bypass_transaction_check: If True, skip existing transaction checks (used for manual analysis)
            batch_id: Optional batch identifier for grouping related jobs (e.g., "expertid_HHmm_YYYYMMDD" for scheduled, timestamp-based for manual)
            
        Returns:
            Task ID for tracking, or None if submission was skipped
            
        Raises:
            ValueError: If expert instance not found, the symbol is blank, or a
                duplicate task exists
            RuntimeError: If worker queue is not running
        """
        
        # Handle special symbols - if manually triggered, queue expansion task to worker
        if symbol in ["DYNAMIC", "EXPERT", "OPEN_POSITIONS", "SCREENER"]:
            logger.info(f"Special symbol '{symbol}' detected - queuing instrument expansion task")
            
            # Queue expansion task to worker instead of executing synchronously
            try:
                worker_queue = get_worker_queue()
                task_id = worker_queue.submit_instrument_expansion_task(
                    expert_instance_id=expert_instance_id,
                    expansion_type=symbol,
                    subtype=subtype,
                    priority=5  # Medium priority (analysis tasks are 10)
                )
                logger.info(f"Queued instrument expansion task '{task_id}' for {symbol} analysis")
                return task_id
            except ValueError as e:
                # Task already pending/running
                logger.warning(f"Expansion task for {symbol} already queued: {e}")
                return f"expansion_{symbol.lower()}_{expert_instance_id}_existing"
        
        # Validate expert instance exists
        expert_instance = get_instance(ExpertInstance, expert_instance_id)
        if not expert_instance:
            raise ValueError(f"Expert instance {expert_instance_id} not found")
            
        if not expert_instance.enabled:
            raise ValueError(f"Expert instance {expert_instance_id} is disabled")
        
        # Auto-add instrument if it doesn't exist in database. The normalised
        # symbol is used from here on, so the analysis and the Instrument row
        # always agree on spelling.
        symbol = ensure_instrument_exists(symbol)
        if not symbol:
            # Blank in, blank out: no Instrument row was written, so there is
            # nothing to analyse either.
            raise ValueError("Cannot submit market analysis for a blank symbol")

        # Validate subtype
        try:
            analysis_use_case = AnalysisUseCase(subtype)
        except ValueError:
            raise ValueError(f"Invalid subtype '{subtype}'. Must be one of: {[e.value for e in AnalysisUseCase]}")
        
        # For ENTER_MARKET analysis, check if existing transactions exist for this expert and symbol
        if analysis_use_case == AnalysisUseCase.ENTER_MARKET:
            from .utils import has_existing_transactions_for_expert_and_symbol
            
            # Occupied: WAITING, OPENED, or CLOSING (its close is still working)
            if has_existing_transactions_for_expert_and_symbol(expert_instance_id, symbol):
                logger.info(f"Skipping ENTER_MARKET analysis for expert {expert_instance_id}, symbol {symbol}: existing transactions found (WAITING, OPENED or CLOSING)")
                return None
            
        # Submit to worker queue with subtype
        worker_queue = get_worker_queue()
        task_id = worker_queue.submit_analysis_task(
            expert_instance_id=expert_instance_id,
            symbol=symbol,
            subtype=subtype,
            priority=priority,
            bypass_balance_check=bypass_balance_check,
            bypass_transaction_check=bypass_transaction_check,
            batch_id=batch_id
        )
        
        logger.info(f"Manual analysis job submitted: expert={expert_instance_id}, symbol={symbol}, subtype={subtype}, bypass_balance_check={bypass_balance_check}, batch_id={batch_id}, task_id={task_id}")
        return task_id
        
    def get_job_status(self, task_id: str) -> Optional[AnalysisTask]:
        """Get the status of a specific job/task."""
        worker_queue = get_worker_queue()
        return worker_queue.get_task_status(task_id)
        
    def cancel_job(self, task_id: str) -> bool:
        """Cancel a pending job. Running jobs cannot be cancelled."""
        worker_queue = get_worker_queue()
        return worker_queue.cancel_task(task_id)
        
    def get_all_jobs(self) -> Dict[str, AnalysisTask]:
        """Get all jobs (pending, running, completed, failed)."""
        worker_queue = get_worker_queue()
        return worker_queue.get_all_tasks()
        
    def get_pending_jobs(self) -> Dict[str, AnalysisTask]:
        """Get all pending jobs."""
        worker_queue = get_worker_queue()
        return worker_queue.get_pending_tasks()
        
    def get_running_jobs(self) -> Dict[str, AnalysisTask]:
        """Get all running jobs."""
        worker_queue = get_worker_queue()
        return worker_queue.get_running_tasks()
    
    def clear_running_analysis_on_startup(self):
        """
        Mark all running analysis and Smart Risk Manager jobs as failed on startup.
        This handles cases where the application was stopped while analysis or jobs were running.
        """
        logger.info("Clearing running analysis and jobs on startup...")
        
        try:
            from sqlmodel import select, Session
            from .db import get_db
            from .models import MarketAnalysis, SmartRiskManagerJob
            from .types import MarketAnalysisStatus
            
            with Session(get_db().bind) as session:
                # Clear running MarketAnalysis records
                statement = select(MarketAnalysis).where(
                    MarketAnalysis.status == MarketAnalysisStatus.RUNNING
                )
                running_analyses = session.exec(statement).all()
                
                if running_analyses:
                    logger.info(f"Found {len(running_analyses)} running analysis to mark as failed")
                    
                    for analysis in running_analyses:
                        # Update status to failed
                        analysis.status = MarketAnalysisStatus.FAILED
                        
                        # Update state to include failure reason
                        if not analysis.state:
                            analysis.state = {}
                        
                        analysis.state.update({
                            'startup_cleanup': True,
                            'failure_reason': 'Application was restarted while analysis was running',
                            'cleanup_timestamp': datetime.now().isoformat()
                        })
                        
                        # Explicitly mark the state field as modified for SQLAlchemy
                        from sqlalchemy.orm import attributes
                        attributes.flag_modified(analysis, "state")
                        
                        session.add(analysis)
                        logger.debug(f"Marked analysis {analysis.id} (symbol: {analysis.symbol}) as failed")
                
                # Clear running SmartRiskManagerJob records
                statement = select(SmartRiskManagerJob).where(
                    SmartRiskManagerJob.status == "RUNNING"
                )
                running_jobs = session.exec(statement).all()
                
                if running_jobs:
                    logger.info(f"Found {len(running_jobs)} running Smart Risk Manager jobs to mark as failed")
                    
                    for job in running_jobs:
                        job.status = "FAILED"
                        job.error_message = "Application was restarted while Smart Risk Manager was running"
                        session.add(job)
                        logger.debug(f"Marked Smart Risk Manager job {job.id} as failed")
                
                # Commit all changes
                if running_analyses or running_jobs:
                    session.commit()
                    total_marked = len(running_analyses) + len(running_jobs)
                    logger.info(f"Successfully marked {total_marked} running items as failed ({len(running_analyses)} analyses, {len(running_jobs)} Smart Risk Manager jobs)")
                else:
                    logger.info("No running analysis or jobs found to clean up")
                    
        except Exception as e:
            logger.error(f"Error clearing running analysis on startup: {e}", exc_info=True)
        
    def refresh_scheduled_jobs(self):
        """Refresh all scheduled jobs by re-reading expert settings."""
        if not self._running:
            logger.warning("JobManager is not running, cannot refresh scheduled jobs")
            return
            
        logger.info("Refreshing scheduled jobs...")
        
        # Remove existing scheduled jobs
        with self._lock:
            for job_id in list(self._scheduled_jobs.keys()):
                self._remove_scheduled_job(job_id)
                
        # Re-schedule all jobs
        self._schedule_all_expert_jobs()
        # The removal loop above walks _scheduled_jobs, which also holds every
        # non-expert ("system") job -- re-establish all of them or reconciliation,
        # the IV sampler, the FRED refresh and/or the warm jobs stop silently (see
        # _refresh_expert_schedules_sync for the same trap, and _schedule_system_jobs
        # for the single list this reads from).
        self._schedule_system_jobs()
        logger.info("Scheduled jobs refreshed")
        
    def _schedule_all_expert_jobs(self):
        """Schedule analysis jobs for all enabled expert instances."""
        try:
            expert_instances = get_all_instances(ExpertInstance)
            
            for expert_instance in expert_instances:
                if not expert_instance.enabled:
                    continue
                    
                self._schedule_expert_jobs(expert_instance)
                
        except Exception as e:
            logger.error(f"Error scheduling expert jobs: {e}", exc_info=True)
    
    def _schedule_system_jobs(self):
        """(Re)establish every non-expert ("system") scheduled job, idempotently.

        THE single list of system jobs, and the single function that restores all of
        them. Every code path that can wipe scheduled jobs -- ``start()``,
        ``_refresh_expert_schedules_sync``'s full-refresh branch, and
        ``refresh_scheduled_jobs`` -- calls this afterward instead of hand-picking
        which non-expert jobs to bring back, which is exactly how the account refresh
        job (2026-07-23) and the IV snapshot job (2026-09-29) were each silently
        dropped by one refresh path that forgot it while another remembered.

        Idempotent and safe to call at any time, including before its subsystem is up:
        - ``_schedule_account_refresh_job``, ``_schedule_iv_snapshot_job`` and
          ``_schedule_fred_preopen_job`` each call ``add_job(..., replace_existing=True)``,
          so calling them again just re-arms the same job id.
        - ``_schedule_warm_jobs`` is itself guarded on the warm queue being up (it is a
          no-op before ``initialize_warm_service`` has run, e.g. during ``start()``,
          where the warm hasn't started yet and re-establishes its own job when it does).

        No silent failure: each ``_schedule_*`` call below wraps its own work in a
        try/except that logs an ERROR naming the specific job before returning, so one
        job failing to (re)schedule can never take the others down with it and can
        never fail invisibly.
        """
        self._schedule_account_refresh_job()
        self._schedule_iv_snapshot_job()
        self._schedule_fred_preopen_job()
        self._schedule_iv_warm_job()
        self._schedule_iv_chain_prefetch_job()
        self._schedule_history_corporate_actions_job()
        self._schedule_warm_jobs()

    def _schedule_warm_jobs(self):
        """Re-establish the background warm's scheduled jobs, if the warm is running.

        ``remove_all_jobs()`` deletes every non-expert job, and this is the other pair
        that has to come back with ``_schedule_account_refresh_job`` (see the 2026-07-23
        note there): the post-close warm and the daily job that re-reads the exchange
        close. Without this the first ``/api/reload`` dropped both until the process
        restarted -- weeks, for this application -- while the warm queue stayed up and
        kept accepting batch work, so nothing said the tails had stopped being extended.

        Guarded on the QUEUE, not on the setting: if the warm did not start (off, or it
        failed to initialize) there is nothing for these jobs to drive, and scheduling
        them would have a refresh bring a warm to life that startup deliberately did
        not. ``schedule_settlement_job`` re-adds the re-resolve job itself.
        """
        try:
            from .warm_service import get_warm_queue, schedule_settlement_job

            if get_warm_queue() is None:
                return
            schedule_settlement_job(self)
        except Exception as e:
            logger.error(f"Could not re-establish the warm jobs after a full schedule "
                         f"refresh: {e}", exc_info=True)

    def _schedule_account_refresh_job(self):
        """Schedule the account refresh job based on the app setting."""
        try:
            # Get the account refresh interval from AppSettings (in minutes)
            refresh_interval_str = get_setting("account_refresh_interval")
            # The DECLARED default (core.app_settings, the value the App Settings tab shows).
            from .app_settings import app_setting_default
            refresh_interval_minutes = app_setting_default("account_refresh_interval")
            
            if refresh_interval_str:
                try:
                    refresh_interval_minutes = int(refresh_interval_str)
                except ValueError:
                    logger.warning(f"Invalid account_refresh_interval setting: {refresh_interval_str}, using default of {refresh_interval_minutes} minutes")
            else:
                # Create the setting with default value if it doesn't exist
                from .models import AppSetting
                from .db import add_instance
                setting = AppSetting(
                    key="account_refresh_interval",
                    value_str=str(refresh_interval_minutes)
                )
                add_instance(setting)
                logger.info(f"Created account_refresh_interval AppSetting with default value: {refresh_interval_minutes} minutes")
            
            # Create interval trigger
            trigger = IntervalTrigger(minutes=refresh_interval_minutes)
            
            # Schedule the job
            job_id = ACCOUNT_REFRESH_JOB_ID
            job = self._scheduler.add_job(
                func=self._execute_account_refresh,
                trigger=trigger,
                id=job_id,
                name="Account Refresh Job",
                replace_existing=True,
                max_instances=1,  # Prevent job overlap
                coalesce=True     # Coalesce multiple missed executions
            )
            
            self._scheduled_jobs[job_id] = job
            logger.info(f"Account refresh job scheduled to run every {refresh_interval_minutes} minutes")
            
        except Exception as e:
            logger.error(f"Error scheduling account refresh job: {e}", exc_info=True)
    
    def _schedule_iv_snapshot_job(self):
        """Schedule the daily ATM-IV sampler that feeds ``IVRankCondition``.

        A dedicated job rather than a hook inside ``refresh_accounts`` (5-minute
        interval) or inside rule evaluation (per expert-symbol-subtype: a rule pass fires at
        every configured schedule time, so it is not once-a-day). ``get_iv_rank`` reads an
        unweighted 252-day window, so anything faster than daily silently reweights the
        percentile toward the last few days. The recorder is idempotent per UTC day, so
        a coalesced or manually re-run job is harmless.
        """
        try:
            trigger = CronTrigger(hour=IV_SNAPSHOT_HOUR, minute=IV_SNAPSHOT_MINUTE,
                                  day_of_week='mon-fri', timezone=_MARKET_TZ)
            job = self._scheduler.add_job(
                func=self._execute_iv_snapshot,
                trigger=trigger,
                id=IV_SNAPSHOT_JOB_ID,
                name="Daily ATM-IV Snapshot Job",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            self._scheduled_jobs[IV_SNAPSHOT_JOB_ID] = job
            logger.info(
                f"Daily ATM-IV snapshot job scheduled for {IV_SNAPSHOT_HOUR:02d}:"
                f"{IV_SNAPSHOT_MINUTE:02d} America/New_York, Mon-Fri")
        except Exception as e:
            logger.error(f"Error scheduling ATM-IV snapshot job: {e}", exc_info=True)

    def _schedule_fred_preopen_job(self):
        """Schedule the 09:00 ET (Mon-Fri) refresh of the FRED macro series.

        Same shape as the ATM-IV snapshot: a CRON in MARKET time, one instance, coalesced.
        Re-established wherever the non-expert jobs are (``remove_all_jobs()`` and
        ``refresh_scheduled_jobs`` both drop it otherwise).
        """
        try:
            trigger = CronTrigger(hour=FRED_PREOPEN_HOUR, minute=FRED_PREOPEN_MINUTE,
                                  day_of_week='mon-fri', timezone=_MARKET_TZ)
            job = self._scheduler.add_job(
                func=self._execute_fred_preopen_refresh,
                trigger=trigger,
                id=FRED_PREOPEN_JOB_ID,
                name="Pre-open FRED Macro Refresh Job",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            self._scheduled_jobs[FRED_PREOPEN_JOB_ID] = job
            logger.info(
                f"Pre-open FRED macro refresh scheduled for {FRED_PREOPEN_HOUR:02d}:"
                f"{FRED_PREOPEN_MINUTE:02d} America/New_York, Mon-Fri")
        except Exception as e:
            logger.error(f"Error scheduling the pre-open FRED refresh job: {e}", exc_info=True)

    def _schedule_history_corporate_actions_job(self):
        """Arm the 08:30 ET corporate-actions refresh of the Alpaca history cache, if an account uses that source.

        Idempotent (``replace_existing=True``) and part of ``_schedule_system_jobs``, so every path that wipes the
        non-expert jobs brings it back. With no ``alpaca`` history account the job is not scheduled (and a
        previously armed one is removed). When the last run is older than the staleness gate allows, one catch-up
        run is armed 30 s from now, so switching an account does not leave its reads refused until tomorrow."""
        try:
            from . import account_history
            if not account_history.alpaca_history_accounts():
                if HISTORY_CA_JOB_ID in self._scheduled_jobs:
                    self._remove_scheduled_job(HISTORY_CA_JOB_ID)
                logger.info("History corporate-actions refresh not scheduled: no alpaca history account")
                return
            trigger = CronTrigger(hour=HISTORY_CA_HOUR, minute=HISTORY_CA_MINUTE,
                                  day_of_week='mon-fri', timezone=_MARKET_TZ)
            job = self._scheduler.add_job(
                func=self._execute_history_corporate_actions_refresh, trigger=trigger, id=HISTORY_CA_JOB_ID,
                name="Alpaca history corporate-actions refresh", replace_existing=True, max_instances=1, coalesce=True)
            self._scheduled_jobs[HISTORY_CA_JOB_ID] = job
            logger.info(f"Alpaca history corporate-actions refresh scheduled for {HISTORY_CA_HOUR:02d}:"
                        f"{HISTORY_CA_MINUTE:02d} America/New_York, Mon-Fri")
            problem = account_history.build_age_problem()
            if problem:
                logger.warning(f"Alpaca history: {problem}")
            if not account_history.history_job_is_fresh():
                self._scheduler.add_job(
                    func=self._execute_history_corporate_actions_refresh,
                    trigger=DateTrigger(run_date=datetime.now(timezone.utc) + timedelta(seconds=30)),
                    id=f"{HISTORY_CA_JOB_ID}_catchup", name="Alpaca history corporate-actions catch-up",
                    replace_existing=True, max_instances=1)
                logger.warning("Alpaca history corporate-actions status is stale or missing: catch-up run armed in 30 s")
        except Exception as e:
            logger.error(f"Error scheduling the Alpaca history corporate-actions job: {e}", exc_info=True)

    def _execute_history_corporate_actions_refresh(self, attempt: int = 0):
        """Run the refresh; any error entry or exception is an ERROR and is retried (15 min, up to 3 times); after
        that the ERROR stands: a run that never finished leaves the staleness gate refusing every live Alpaca history
        read, one that finished with per-symbol errors leaves only those symbols refused."""
        report = None
        try:
            from . import account_history
            report = account_history.run_corporate_actions_refresh()
            if report is None:
                logger.info("History corporate-actions refresh: no alpaca history account; nothing to do")
                return
            failed = bool(report["errors"])
            if failed:
                logger.error(f"History corporate-actions refresh attempt {attempt + 1}: {report['errors']}")
            else:
                logger.info(f"History corporate-actions refresh: applied {report['applied']}")
        except Exception as e:
            failed = True
            logger.error(f"History corporate-actions refresh attempt {attempt + 1} raised: {e}", exc_info=True)
        if not failed:
            return
        if attempt >= HISTORY_CA_MAX_RETRIES:
            if report is not None:       # the run finished: only the symbols it could not check stay refused
                scope = (f"live Alpaca history top-ups of {sorted({e['symbol'] for e in report['errors']})} are "
                         f"refused until they are checked (the other symbols are up to date)")
            else:
                scope = "live Alpaca history reads are refused until a run succeeds"
            logger.error(f"History corporate-actions refresh: giving up after {attempt + 1} attempts; {scope}")
            return
        run_at = datetime.now(timezone.utc) + timedelta(minutes=HISTORY_CA_RETRY_DELAY_MIN)
        self._scheduler.add_job(
            func=self._execute_history_corporate_actions_refresh, trigger=DateTrigger(run_date=run_at), args=[attempt + 1],
            id=f"{HISTORY_CA_JOB_ID}_retry_{attempt}", name=f"Alpaca history corporate-actions retry {attempt + 1}",
            replace_existing=True, max_instances=1)
        logger.info(f"History corporate-actions retry {attempt + 1} at {run_at.isoformat()}")

    def _schedule_iv_warm_job(self):
        """Schedule the 08:30 ET (Mon-Fri) pre-open warm of the derived ATM-IV history.

        Always scheduled (independent of any DeterministicScorer); the job itself is a no-op
        unless an enabled expert has an iv_rank gate."""
        try:
            trigger = CronTrigger(hour=IV_WARM_HOUR, minute=IV_WARM_MINUTE,
                                  day_of_week='mon-fri', timezone=_MARKET_TZ)
            job = self._scheduler.add_job(
                func=self._execute_iv_warm,
                trigger=trigger,
                id=IV_WARM_JOB_ID,
                name="Pre-open ATM-IV History Warm Job",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            self._scheduled_jobs[IV_WARM_JOB_ID] = job
            logger.info(f"Pre-open ATM-IV history warm scheduled for {IV_WARM_HOUR:02d}:"
                        f"{IV_WARM_MINUTE:02d} America/New_York, Mon-Fri (deadline 09:20)")
        except Exception as e:
            logger.error(f"Error scheduling the pre-open ATM-IV warm job: {e}", exc_info=True)

    def _schedule_iv_chain_prefetch_job(self):
        """Schedule the ONE iv-v1 chain job, parameterised by the live IV chain source (app setting
        ``iv_live_chain_source``; ``iv_chain_prefetch.schedule_spec``): the Alpha Vantage prefetch (Mon-Fri
        06:30 ET) or the broker capture (every 30 min, effective only between the prior close and the next
        open). ONLY while an enabled expert has an ACTIVE iv-v1 gate trained on alphavantage AND a source
        is set. Without a gate nothing is scheduled and nothing is logged -- every existing installation.
        Re-evaluated at startup, on a full refresh AND on a single expert's schedule refresh; when the last
        gate goes, the job is unscheduled here, and the job itself re-checks before doing anything. Started
        inside the source's window, it also runs once right away (``_iv_chain_prefetch_catchup_if_due``)."""
        try:
            from ..modules.dataproviders.options import iv_chain_prefetch as ivp
            spec = ivp.schedule_spec()
        except Exception as e:  # noqa: BLE001 -- the check must never block the scheduler
            logger.warning(f"iv-v1 chain job: could not determine whether an iv gate is active ({e}); "
                           f"not scheduled")
            return
        if spec is None:
            if IV_CHAIN_PREFETCH_JOB_ID in self._scheduled_jobs:
                try:
                    self._scheduler.remove_job(IV_CHAIN_PREFETCH_JOB_ID)
                except Exception:  # noqa: BLE001 -- already gone
                    pass
                self._scheduled_jobs.pop(IV_CHAIN_PREFETCH_JOB_ID, None)
            return
        try:
            trigger = CronTrigger(timezone=_MARKET_TZ, **spec["cron"])
            job = self._scheduler.add_job(func=self._execute_iv_chain_prefetch, trigger=trigger,
                                          id=IV_CHAIN_PREFETCH_JOB_ID, name="iv-v1 Chain Job",
                                          replace_existing=True, max_instances=1, coalesce=True)
            self._scheduled_jobs[IV_CHAIN_PREFETCH_JOB_ID] = job
            logger.info(f"iv-v1 chain job scheduled: {spec['describe']}")
        except Exception as e:
            logger.error(f"Error scheduling the iv-v1 chain prefetch job: {e}", exc_info=True)

    def _iv_chain_prefetch_catchup_if_due(self):
        """An app (re)started between 06:30 and the 09:45 deadline on a weekday missed the cron: run the
        prefetch once now, on its own thread (stoppable: ``av_live_chain.request_stop``)."""
        try:
            from ..modules.dataproviders.options import iv_chain_prefetch as ivp
            if IV_CHAIN_PREFETCH_JOB_ID in self._scheduled_jobs and ivp.in_window():
                import threading as _th
                logger.info("iv-v1 chain job: app started inside the fetch window; running it now")
                _th.Thread(target=self._execute_iv_chain_prefetch, name="iv-chain-prefetch-catchup",
                           daemon=True).start()
        except Exception as e:  # noqa: BLE001 -- a catch-up must never block the start
            logger.error(f"Error starting the iv-v1 chain prefetch catch-up: {e}", exc_info=True)

    def _execute_iv_chain_prefetch(self):
        try:
            from ..modules.dataproviders.options import iv_chain_prefetch as ivp
            ivp.run_once()
        except Exception as e:
            logger.error(f"Error executing the iv-v1 chain prefetch: {e}", exc_info=True)

    def _iv_warm_catchup_if_due(self):
        """An app (re)started between 08:31 and 09:15 ET on a weekday missed the 08:30 cron: run the
        warm once now, on its own thread (same window/deadline rules as the cron run)."""
        try:
            from ..modules.dataproviders.options import atm_iv_task_hook as atm_iv_warm
            if atm_iv_warm.warm_catchup_due() and atm_iv_warm.has_iv_rank_gates():
                import threading as _th
                logger.info("Pre-open ATM-IV warm: app started inside the warm window; running it now")
                _th.Thread(target=self._execute_iv_warm, name="iv-warm-catchup", daemon=True).start()
        except Exception as e:
            logger.error(f"Error starting the ATM-IV warm catch-up: {e}", exc_info=True)

    def _execute_iv_warm(self):
        try:
            from ..modules.dataproviders.options import atm_iv_task_hook as atm_iv_warm
            if not atm_iv_warm.has_iv_rank_gates():
                logger.debug("Pre-open ATM-IV warm: no iv_rank gates; skipped")
                return
            atm_iv_warm.run_warm_once()
        except Exception as e:
            logger.error(f"Error executing the pre-open ATM-IV warm: {e}", exc_info=True)

    def _ensure_dgs3mo(self, only_if_stale: bool):
        """Keep the option risk-free rate (FRED DGS3MO) cached whenever an iv_rank gate exists."""
        try:
            from ..modules.dataproviders.options import atm_iv_task_hook as atm_iv_warm
            if atm_iv_warm.has_iv_rank_gates():
                atm_iv_warm.ensure_dgs3mo(only_if_stale=only_if_stale)
        except Exception as e:
            logger.error(f"Error refreshing FRED DGS3MO: {e}", exc_info=True)

    def _any_enabled_expert(self, expert_class_name: str) -> bool:
        """True when an enabled ExpertInstance of *expert_class_name* exists."""
        return any(inst.enabled and inst.expert == expert_class_name
                   for inst in get_all_instances(ExpertInstance))

    def _execute_fred_preopen_refresh(self):
        """Refresh the macro series DeterministicScorer reads, if any instance of it is enabled.

        The series list is the expert's own declaration (``MACRO_SERIES_IDS``), so the job
        cannot drift from what the analyses read. A failure is logged at ERROR by
        ``refresh_for_live_decision``; the 09:30 reads then retry once (guarded) and refuse.
        """
        # DGS3MO is the derived-ATM-IV risk-free rate, refreshed independently of any expert
        # (refresh_for_live_decision refuses it by design).
        self._ensure_dgs3mo(only_if_stale=False)
        try:
            if not self._any_enabled_expert("DeterministicScorer"):
                logger.debug("Pre-open FRED refresh: no enabled DeterministicScorer; skipped")
                return
            from ba2_experts.DeterministicScorer.data import MACRO_SERIES_IDS
            from ba2_providers.macro import fred_series

            result = fred_series.refresh_for_live_decision(list(MACRO_SERIES_IDS))
            logger.info(f"Pre-open FRED refresh: {result}")
            if result["failed"]:
                self._schedule_fred_preopen_retry(list(result["failed"]), 0)
        except Exception as e:
            logger.error(f"Error executing the pre-open FRED refresh: {e}", exc_info=True)

    def _schedule_fred_preopen_retry(self, sids, attempt):
        """One-off retry of the series that failed the pre-open refresh, after the next delay of
        ``FRED_PREOPEN_RETRY_DELAYS_MIN`` (none left: the failure stays logged at ERROR)."""
        if attempt >= len(FRED_PREOPEN_RETRY_DELAYS_MIN):
            return
        run_at = datetime.now(timezone.utc) + timedelta(minutes=FRED_PREOPEN_RETRY_DELAYS_MIN[attempt])
        self._scheduler.add_job(
            func=self._execute_fred_preopen_retry, trigger=DateTrigger(run_date=run_at),
            args=[list(sids), attempt], id=f"{FRED_PREOPEN_JOB_ID}_retry_{attempt}",
            name=f"Pre-open FRED retry {attempt + 1}", replace_existing=True, max_instances=1)
        logger.info(f"Pre-open FRED retry {attempt + 1} for {sids} at {run_at.isoformat()}")

    def _execute_fred_preopen_retry(self, sids, attempt):
        """Refresh only *sids*; whatever still fails is retried once more."""
        try:
            from ba2_providers.macro import fred_series

            result = fred_series.refresh_for_live_decision(list(sids))
            logger.info(f"Pre-open FRED retry {attempt + 1}: {result}")
            if result["failed"]:
                self._schedule_fred_preopen_retry(list(result["failed"]), attempt + 1)
        except Exception as e:
            logger.error(f"Error executing the pre-open FRED retry: {e}", exc_info=True)

    def _execute_iv_snapshot(self):
        """Run the daily ATM-IV recorder."""
        try:
            from .TradeManager import get_trade_manager
            get_trade_manager().record_daily_iv_snapshots()
        except Exception as e:
            logger.error(f"Error executing ATM-IV snapshot job: {e}", exc_info=True)

    def _report_iv_rank_readiness(self):
        """Startup visibility for iv_rank-gated rules (never fatal)."""
        try:
            from .TradeManager import get_trade_manager
            get_trade_manager().report_iv_rank_readiness()
        except Exception as e:
            logger.error(f"Error reporting IV-rank readiness: {e}", exc_info=True)

    def execute_account_refresh_immediately(self):
        """
        Execute account refresh as an immediate job without blocking the main thread.
        This submits the account refresh to run asynchronously in the background.
        """
        try:
            logger.info("Scheduling immediate account refresh job")
            
            # Add a one-time job that runs immediately
            job_id = f"account_refresh_immediate_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
            
            job = self._scheduler.add_job(
                func=self._execute_account_refresh,
                trigger='date',  # Run once at the specified time
                run_date=datetime.now(),  # Run immediately
                id=job_id,
                name="Immediate Account Refresh Job",
                replace_existing=False,
                max_instances=1,  # Prevent job overlap
                coalesce=True     # Coalesce multiple missed executions
            )
            
            logger.info(f"Immediate account refresh job scheduled with ID: {job_id}")
            return job_id
            
        except Exception as e:
            logger.error(f"Error scheduling immediate account refresh job: {e}", exc_info=True)
            return None
    
    def _execute_account_refresh(self):
        """Execute the account refresh job."""
        try:
            logger.info("Executing scheduled account refresh")
            
            # Import here to avoid circular imports
            from .TradeManager import get_trade_manager
            
            # Get the trade manager and call refresh_accounts
            trade_manager = get_trade_manager()
            trade_manager.refresh_accounts()

            # Liveness marker for _account_refresh_watchdog_loop.
            self._last_account_refresh_completed = datetime.now()

            logger.info("Scheduled account refresh completed")

        except Exception as e:
            logger.error(f"Error executing account refresh: {e}", exc_info=True)

    def _get_account_refresh_interval_minutes(self) -> int:
        """Configured account refresh interval in minutes (else the DECLARED default,
        core.app_settings -- the value the App Settings tab shows)."""
        from .app_settings import app_setting_default
        default_minutes = app_setting_default("account_refresh_interval")
        try:
            raw = get_setting("account_refresh_interval")
            if raw:
                return max(1, int(raw))
        except (TypeError, ValueError):
            logger.warning(
                f"Invalid account_refresh_interval setting: {raw!r}; watchdog assuming "
                f"{default_minutes} minutes"
            )
        return default_minutes

    def account_refresh_health(self):
        """Report on account-refresh liveness: (healthy, job_present, seconds_since_last, threshold).

        Split out from the watchdog loop so it is directly unit-testable and can back a
        UI/API health indicator. ``seconds_since_last`` is None until the first refresh
        completes in this process.
        """
        interval_minutes = self._get_account_refresh_interval_minutes()
        # Two missed intervals plus a margin: tolerant of one slow/skipped run.
        threshold_seconds = max(interval_minutes * 60 * 3, 900)

        job_present = False
        try:
            job_present = self._scheduler.get_job(ACCOUNT_REFRESH_JOB_ID) is not None
        except Exception:  # scheduler shut down mid-check
            job_present = False

        last = self._last_account_refresh_completed
        seconds_since_last = None if last is None else (datetime.now() - last).total_seconds()

        stale = seconds_since_last is not None and seconds_since_last > threshold_seconds
        healthy = job_present and not stale
        return healthy, job_present, seconds_since_last, threshold_seconds

    def _account_refresh_watchdog_loop(self, poll_seconds: int = 60):
        """Detect and repair a dead account-refresh job.

        The 2026-07-23 incident ran for 4 days because losing this job is completely
        silent: the process stays up, experts keep trading, and only reconciliation
        stops. So on detection we log loudly, write an ActivityLog entry, and re-arm
        the job rather than merely reporting.
        """
        while self._watchdog_running:
            try:
                healthy, job_present, since, threshold = self.account_refresh_health()
                if not healthy:
                    reason = (
                        "account_refresh_job missing from scheduler" if not job_present
                        else f"no completed refresh in {since:.0f}s (threshold {threshold}s)"
                    )
                    logger.error(
                        f"ACCOUNT REFRESH WATCHDOG: reconciliation is not running ({reason}). "
                        f"Re-arming the account refresh job."
                    )
                    try:
                        from .db import log_activity
                        from .types import ActivityLogSeverity, ActivityLogType
                        log_activity(
                            severity=ActivityLogSeverity.FAILURE,
                            activity_type=ActivityLogType.APPLICATION_STATUS_CHANGE,
                            description=f"Account refresh watchdog fired: {reason} - re-arming job",
                            data={
                                "reason": reason,
                                "job_present": job_present,
                                "seconds_since_last_refresh": since,
                                "threshold_seconds": threshold,
                            },
                        )
                    except Exception as log_error:
                        logger.warning(f"Watchdog could not write activity log: {log_error}")

                    self._schedule_account_refresh_job()
                    self.execute_account_refresh_immediately()
            except Exception as e:
                logger.error(f"Account refresh watchdog error: {e}", exc_info=True)

            # Sleep in short slices so stop() is responsive.
            for _ in range(poll_seconds):
                if not self._watchdog_running:
                    break
                time.sleep(1)

    def _start_account_refresh_watchdog(self):
        """Start the account-refresh watchdog thread (idempotent)."""
        if self._watchdog_running:
            logger.debug("Account refresh watchdog already running")
            return
        self._watchdog_running = True
        self._watchdog_thread = threading.Thread(
            target=self._account_refresh_watchdog_loop,
            name="AccountRefreshWatchdog",
            daemon=True,
        )
        self._watchdog_thread.start()
        logger.info("Account refresh watchdog started")

    def _stop_account_refresh_watchdog(self):
        """Signal the watchdog thread to stop."""
        if not self._watchdog_running:
            return
        self._watchdog_running = False
        logger.info("Account refresh watchdog stopped")
            
    def _schedule_expert_jobs(self, expert_instance: ExpertInstance):
        """Schedule jobs for a specific expert instance."""
        try:
            logger.debug(f"Starting job scheduling for expert instance {expert_instance.id}")

            # Live experts manage their own scheduling — start their thread instead
            from .interfaces import LiveExpertInterface
            expert_class = None
            try:
                from ..modules.experts import get_expert_class
                expert_class = get_expert_class(expert_instance.expert)
            except Exception as e:
                logger.warning(f"Could not resolve expert class for {expert_instance.expert}: {e}")

            if expert_class and issubclass(expert_class, LiveExpertInterface):
                self._start_live_expert(expert_instance)
                return
            
            # Schedule jobs for enter_market (depends on instrument selection method)
            enter_market_schedule = self._get_expert_setting(expert_instance.id, "execution_schedule_enter_market")
            if enter_market_schedule and not self._schedule_is_runnable(
                    expert_instance, "execution_schedule_enter_market", enter_market_schedule):
                enter_market_schedule = None        # refused ONCE for the setting, not once per symbol
            if enter_market_schedule:
                self._log_parsed_schedule(expert_instance, "enter_market", enter_market_schedule)
                logger.debug(f"Found execution_schedule_enter_market for expert {expert_instance.id}: {enter_market_schedule}")
                
                # Get enabled instruments for this expert
                enabled_instruments = self._get_enabled_instruments(expert_instance.id)
                if enabled_instruments:
                    logger.debug(f"Found {len(enabled_instruments)} enabled instruments for expert {expert_instance.id}: {enabled_instruments}")
                    logger.debug(f"Creating {len(enabled_instruments)} enter_market jobs...")
                    
                    for i, instrument in enumerate(enabled_instruments):
                        logger.debug(f"Creating enter_market job {i+1}/{len(enabled_instruments)} for instrument {instrument}")
                        self._create_scheduled_job(expert_instance, instrument, enter_market_schedule, AnalysisUseCase.ENTER_MARKET)
                        logger.debug(f"Completed enter_market job creation for instrument {instrument}")
                else:
                    logger.debug(f"No enabled instruments found for expert instance {expert_instance.id} - skipping enter_market job creation")
            else:
                logger.debug(f"No execution_schedule_enter_market setting found for expert instance {expert_instance.id}")
            
            # Schedule jobs for open_positions, unless the expert handles exits in its
            # enter_market batch run (schedules_open_positions=False).
            expert_properties = expert_class.get_expert_properties() if expert_class else {}
            if should_schedule_open_positions(expert_properties):
                open_positions_schedule = self._get_expert_setting(expert_instance.id, "execution_schedule_open_positions")
                if open_positions_schedule and not self._schedule_is_runnable(
                        expert_instance, "execution_schedule_open_positions", open_positions_schedule):
                    open_positions_schedule = None
                if open_positions_schedule:
                    self._log_parsed_schedule(expert_instance, "open_positions", open_positions_schedule)
                    logger.debug(f"Found execution_schedule_open_positions for expert {expert_instance.id}: {open_positions_schedule}")

                    # For OPEN_POSITIONS, use special "OPEN_POSITIONS" symbol instead of enabled_instruments
                    # This will be expanded at execution time to only analyze instruments with actual open positions
                    logger.debug(f"Creating OPEN_POSITIONS job (will expand to open positions at execution time)")
                    self._create_scheduled_job(expert_instance, "OPEN_POSITIONS", open_positions_schedule, AnalysisUseCase.OPEN_POSITIONS)
                    logger.debug(f"Completed OPEN_POSITIONS job creation")
                else:
                    logger.debug(f"No execution_schedule_open_positions setting found for expert instance {expert_instance.id}")
            else:
                logger.info(f"Expert {expert_instance.id} has schedules_open_positions=False - skipping OPEN_POSITIONS job creation")
            
            logger.debug(f"Completed job scheduling for expert instance {expert_instance.id}")
                
        except Exception as e:
            logger.error(f"Error scheduling jobs for expert instance {expert_instance.id}: {e}", exc_info=True)
            
    @staticmethod
    def _log_parsed_schedule(expert_instance, setting_name: str, schedule_setting: Any) -> None:
        """ONE line per expert + setting, at start and on every reschedule: the weekdays that will fire
        (after the absent-key rule) and the parsed times, e.g.
        ``schedule inst 7 enter_market: Mon @ 09:30 market``. A stored ``days`` dict that lacks any of
        the seven keys logs at WARNING with the days it implies by default, so an operator can see that
        a partial dict now means Mon-Fri. Logging only: no behaviour change."""
        try:
            info = describe_schedule(schedule_setting)
        except Exception as e:  # noqa: BLE001 -- a description must never stop a job from being scheduled
            logger.warning(f"schedule inst {expert_instance.id} {setting_name}: cannot be described ({e})")
            return
        if info is None:
            logger.info(f"schedule inst {expert_instance.id} {setting_name}: {schedule_setting!r}")
            return
        line = (f"schedule inst {expert_instance.id} {setting_name}: {','.join(info['days']) or 'NO DAY'} "
                f"@ {', '.join(info['times']) or 'NO TIME'} {info['basis']}")
        if info["implied"]:
            logger.warning(f"{line} (implied by default: {','.join(info['implied'])})")
        else:
            logger.info(line)

    @staticmethod
    def _schedule_is_runnable(expert_instance, setting_name: str, schedule_setting: Any) -> bool:
        """False, with exactly ONE ERROR naming the instance, the setting and the unknown key(s), when
        the stored schedule cannot be run as written. Called once per expert and setting BEFORE the
        per-symbol job loop, so a single typo is one ERROR rather than one per symbol (and no job is
        created for it, so there is no per-symbol "invalid schedule" warning either)."""
        refusal = schedule_refusal_message(schedule_setting)
        if not refusal:
            return True
        logger.error(f"{refusal} (expert instance {expert_instance.id}, setting {setting_name}); "
                     f"NO job is scheduled for this setting until it is corrected")
        return False

    def trigger_live_expert(self, expert_instance_id: int) -> str:
        """
        Trigger the daily pipeline of a running live expert immediately.

        Returns a status string suitable for display in the UI.
        """
        expert = self._live_experts.get(expert_instance_id)
        if expert is None:
            return f"Live expert {expert_instance_id} is not running"
        try:
            result = expert.request_manual_start()
            logger.info(f"Manual start triggered for live expert {expert_instance_id}: {result}")
            return result
        except Exception as e:
            logger.error(f"Error triggering live expert {expert_instance_id}: {e}", exc_info=True)
            return f"Error triggering live expert: {e}"

    # ------------------------------------------------------------------
    # Live expert lifecycle helpers
    # ------------------------------------------------------------------

    def _start_live_expert(self, expert_instance: ExpertInstance):
        """Instantiate and start a LiveExpertInterface thread for the given instance.

        Uses the shared cache so that any code calling get_expert_instance_from_id()
        (e.g. UI action buttons) operates on the same object as the running thread,
        ensuring request_manual_start() / request_stop() reach the live thread.
        The caller must invalidate the cache first when settings have changed so a
        fresh instance is created here.
        """
        expert_id = expert_instance.id
        if expert_id in self._live_experts:
            logger.debug(f"Live expert {expert_id} already running, skipping start")
            return
        try:
            # use_cache=True: shares the instance with the rest of the app so that
            # request_manual_start() / request_stop() from UI callbacks reach the
            # same object the thread is running on.
            expert = get_expert_instance_from_id(expert_id, use_cache=True)
            if expert is None:
                logger.warning(f"Could not instantiate live expert {expert_id}")
                return
            expert.start()
            self._live_experts[expert_id] = expert
            logger.info(f"Started live expert thread for instance {expert_id}")
        except Exception as e:
            logger.error(f"Error starting live expert {expert_id}: {e}", exc_info=True)

    def _stop_live_expert(self, expert_id: int):
        """Stop a running live expert thread if present."""
        expert = self._live_experts.pop(expert_id, None)
        if expert is None:
            return
        try:
            expert.stop()
            logger.info(f"Stopped live expert thread for instance {expert_id}")
        except Exception as e:
            logger.error(f"Error stopping live expert {expert_id}: {e}", exc_info=True)

    def _stop_all_live_experts(self):
        """Stop all running live expert threads."""
        for expert_id in list(self._live_experts.keys()):
            self._stop_live_expert(expert_id)

    # ------------------------------------------------------------------

    def _get_expert_setting(self, instance_id: int, key: str) -> Optional[str]:
        """Get a specific setting for an expert instance."""
        try:
            expert = get_expert_instance_from_id(instance_id)
            if key in expert.settings:
                return expert.settings[key]
            else:
                return None                
        except Exception as e:
            logger.error(f"Error getting expert setting {key} for instance {instance_id}: {e}", exc_info=True)
            return None
            
    def _get_enabled_instruments(self, instance_id: int) -> List[str]:
        """Get list of enabled instruments for an expert instance based on instrument selection method."""
        try:
            from .utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(instance_id)
            
            if not expert:
                logger.warning(f"Expert instance {instance_id} not found")
                return []
            
            # Get instrument selection method using interface default
            instrument_selection_method = expert.get_setting_with_interface_default(
                'instrument_selection_method',
                log_warning=False  # Don't log warning for this common setting
            )
            
            # Get expert properties to check capabilities
            expert_properties = expert.__class__.get_expert_properties()
            can_recommend_instruments = expert_properties.get('can_recommend_instruments', False)
            
            # Check for special instrument selection methods - always create jobs with special symbols
            if instrument_selection_method == 'expert' and can_recommend_instruments:
                # Expert-driven selection - create job with EXPERT symbol
                # At execution time, JobManager will check should_expand_instrument_jobs to decide whether to:
                # - expand into individual instrument jobs (if True)
                # - pass EXPERT symbol directly to expert (if False)
                logger.info(f"Expert {instance_id} uses expert-driven instrument selection - creating EXPERT job")
                return ["EXPERT"]
            elif instrument_selection_method == 'dynamic':
                # Dynamic AI selection - create job with DYNAMIC symbol
                # At execution time, JobManager will always expand into individual instrument jobs
                logger.info(f"Expert {instance_id} uses dynamic instrument selection - creating DYNAMIC job")
                return ["DYNAMIC"]
            elif instrument_selection_method == 'screener':
                # Screener-based selection - create job with SCREENER symbol
                logger.info(f"Expert {instance_id} uses screener instrument selection - creating SCREENER job")
                return ["SCREENER"]
            
            # For static methods, check should_expand_instrument_jobs property
            if can_recommend_instruments:
                should_expand = expert_properties.get('should_expand_instrument_jobs', True)  # Default to True for backward compatibility
                if not should_expand:
                    logger.info(f"Expert {instance_id} has should_expand_instrument_jobs=False, skipping static instrument job expansion")
                    # Return empty list to avoid creating duplicate jobs for static method
                    return []
            
            # Static method (default) - get from enabled_instruments setting
            enabled_symbols = self._get_expert_setting(instance_id, "enabled_instruments")
            enabled_symbols = list(enabled_symbols.keys()) if enabled_symbols else []
            
            return enabled_symbols
            
        except Exception as e:
            logger.error(f"Error getting enabled instruments for instance {instance_id}: {e}", exc_info=True)
            return []
            
    def _create_scheduled_job(self, expert_instance: ExpertInstance, symbol: str, schedule_setting: str, subtype: str = AnalysisUseCase.ENTER_MARKET):
        """Create a scheduled job for an expert instance and symbol."""
        try:
            job_id = f"expert_{expert_instance.id}_symbol_{symbol}_subtype_{subtype}"
            
            logger.debug(f"Creating scheduled job: {job_id} with schedule: {schedule_setting}")
            
            # Parse schedule setting (e.g., "daily_9:30", "hourly", "cron:0 9 * * 1-5")
            setting_name = {AnalysisUseCase.ENTER_MARKET: "execution_schedule_enter_market",
                            AnalysisUseCase.OPEN_POSITIONS: "execution_schedule_open_positions",
                            }.get(subtype, f"schedule for {subtype}")
            trigger = self._parse_schedule(
                schedule_setting, context=f"expert instance {expert_instance.id}, setting {setting_name}")
            if not trigger:
                logger.warning(f"No job created for {job_id}: the {setting_name} of expert "
                               f"{expert_instance.id} did not parse (see the preceding error)")
                return
                
            logger.debug(f"Parsed trigger for {job_id}: {trigger}")
            
            # Create the scheduled job with error handling
            try:
                job = self._scheduler.add_job(
                    func=self._execute_scheduled_group,
                    args=[expert_instance.id, symbol, subtype],
                    trigger=trigger,
                    id=job_id,
                    name=f"Analysis: Expert {expert_instance.id}, Symbol {symbol}, Subtype {subtype}",
                    replace_existing=True,
                    executor="experts",
                    max_instances=1,         # Prevent job overlap
                    coalesce=True,           # Coalesce multiple missed executions
                    misfire_grace_time=600,  # Hundreds of jobs share the same trigger time;
                                              # default 1s drops most of them. 10-minute grace
                                              # lets the executor work through the burst.
                )
                
                # Note: No lock needed here since caller already holds the lock
                self._scheduled_jobs[job_id] = job
                    
                logger.info(f"Scheduled job created: {job_id} with schedule '{schedule_setting}' for subtype '{subtype}'")
                
            except Exception as scheduler_error:
                logger.error(f"APScheduler error creating job {job_id}: {scheduler_error}", exc_info=True)
                return
            
        except Exception as e:
            logger.error(f"Error creating scheduled job for expert {expert_instance.id}, symbol {symbol}: {e}", exc_info=True)
            
    def _parse_schedule(self, schedule_setting: str, context: str = "") -> Optional[Any]:
        """Parse schedule setting into APScheduler trigger. ``context`` names the owner of the
        setting (instance + setting name) for the refusal messages; None is returned, with an ERROR,
        for a schedule that cannot be run as written."""
        try:
            # Handle monthly Nth-weekday configuration (e.g. 1st Monday).
            # Backward compatible: absence of "frequency" => weekly path below.
            if isinstance(schedule_setting, dict) and schedule_setting.get('frequency') == 'monthly':
                times = schedule_setting.get('times', ['09:30'])
                if not times:
                    logger.warning("No times specified in monthly schedule")
                    return None
                clock_times = parse_schedule_times(times)
                market_time = schedule_setting.get('time_basis') == 'market'
                logger.info(
                    f"Creating monthly cron trigger: ordinal={schedule_setting.get('ordinal')}, "
                    f"weekday={schedule_setting.get('weekday')}, times={clock_times}, "
                    f"time_basis={'market' if market_time else 'local'}"
                )
                return _one_or_all([
                    build_monthly_cron(
                        ordinal=int(schedule_setting['ordinal']),
                        weekday=schedule_setting['weekday'],
                        hour=hour, minute=minute, market_time=market_time)
                    for hour, minute in clock_times])

            # Handle dict schedule configuration (JSON format)
            if isinstance(schedule_setting, dict) and 'days' in schedule_setting and 'times' in schedule_setting:
                logger.debug(f"Parsing JSON schedule: {schedule_setting}")
                
                days = schedule_setting.get('days', {})
                times = schedule_setting.get('times', ['09:30'])
                
                # Convert day names to numbers (Monday=0, Sunday=6)
                day_mapping = {
                    'monday': 0, 'tuesday': 1, 'wednesday': 2, 'thursday': 3,
                    'friday': 4, 'saturday': 5, 'sunday': 6
                }
                
                # An UNKNOWN key ("wensday") is never ignored and never guessed at: the whole schedule
                # is REFUSED with one ERROR naming the instance, the setting and the key. Running the
                # valid days instead would let the typo'd day fall to its absent-key default and trade
                # on a day the owner may have meant to switch off; "no run" is loud and recoverable.
                refusal = schedule_refusal_message(schedule_setting)
                if refusal:
                    # Normally unreachable from the scheduling pass (``_schedule_is_runnable`` refused it
                    # once, before any per-symbol job); a direct caller still gets the loud refusal.
                    logger.error(f"{refusal} ({context or 'unnamed schedule'}); nothing is scheduled "
                                 f"for it until the setting is corrected")
                    return None

                # Get enabled days through the ONE shared rule (schedule_genes.schedule_weekday_enabled,
                # also read by the backtest's ``_schedule_allows_entry`` and the settings UI): an explicit
                # value wins, an ABSENT key is Monday-Friday enabled and Saturday/Sunday disabled.
                enabled_days = [number for name, number in day_mapping.items()
                                if schedule_weekday_enabled(days, name)]
                
                if not enabled_days:
                    logger.warning("No days enabled in schedule")
                    return None
                
                if not times:
                    logger.warning("No times specified in schedule")
                    return None
                
                # EVERY configured time fires on the enabled days (one job, an OrTrigger when there
                # is more than one; the backtest honours them all too).
                clock_times = parse_schedule_times(times)

                # Create day_of_week string for APScheduler
                day_of_week = ','.join(map(str, sorted(enabled_days)))

                market_time = schedule_setting.get('time_basis') == 'market'
                logger.info(f"Creating cron trigger: times={clock_times}, "
                            f"day_of_week={day_of_week}, time_basis={'market' if market_time else 'local'}")
                return _one_or_all([
                    CronTrigger(hour=hour, minute=minute, day_of_week=day_of_week,
                                timezone=_MARKET_TZ if market_time else None)
                    for hour, minute in clock_times])
            
            # Handle other schedule formats (string-based) - can be extended as needed
            else:
                logger.warning(f"Unsupported schedule format: {type(schedule_setting)} - {schedule_setting}")
                return None
            
        except Exception as e:
            logger.error(f"Error parsing schedule '{schedule_setting}': {e}", exc_info=True)
            return None
            
    @staticmethod
    def _exits_run_ahead(expert_instance_id: int) -> bool:
        record = get_instance(ExpertInstance, expert_instance_id)
        return record is not None and record.expert in EXITS_AHEAD_EXPERTS

    def _release_parked_open_positions(self, expert_instance_id: int) -> None:
        """Safety timer for an OPEN_POSITIONS pass parked behind an ENTER_MARKET pass.

        Normally the queue releases it the moment entry orders are processed and this is a
        no-op. It only does work when that entry pass never reached its hook -- an expansion
        that raised, an exception before order processing -- in which case the exit pass still
        has to run: leaving open positions unmanaged because the ENTRY side broke is the worse
        failure of the two.
        """
        try:
            released = get_worker_queue().release_deferred_open_positions(
                expert_instance_id, "safety timer: entry pass did not release it")
            if released:
                logger.warning(f"Parked OPEN_POSITIONS for expert {expert_instance_id} was released "
                               f"by the SAFETY TIMER, not by the entry pass -- check why the "
                               f"ENTER_MARKET pass never reached order processing")
        except Exception as e:  # noqa: BLE001 -- a timer must never take the scheduler down
            logger.error(f"Safety release of parked OPEN_POSITIONS for expert "
                         f"{expert_instance_id} failed: {e}", exc_info=True)

    def _session_guard_allows(self, job, scheduled_for, crypto_symbols=None) -> bool:
        """True when the scheduled pass of ``job`` may run at ``scheduled_for``.

        Mirrors the backtest: no bar, no decision. A 15:30 schedule on a 13:00 half day, a weekday
        holiday and a weekend never reach the experts. ONE loud WARNING per (expert, subtype, day)
        names the reason. Unreadable calendar -> the pass is REFUSED (logged as an ERROR), never
        guessed. A job whose instrument is crypto is refused too: its market is not NYSE and no
        other calendar is wired, so none is assumed. Only the expert passes go through here
        (``_execute_scheduled_group``): the IV snapshot, FRED, warm and account-refresh jobs have
        their own callbacks and are untouched. A manual run (``/api/run-schedule``, the UI's Run
        Now) does not come through here either: an operator re-firing today's pass after hours is
        the documented use of that endpoint.

        ``crypto_symbols``: the group's crypto instrument names, resolved ONCE for the whole group by
        ``_apply_session_guard`` (one query, outside the per-job loop). None (a direct caller) resolves
        this job's symbol on its own, as before.
        """
        from ba2_common.core.market_calendar import (
            closed_skip_is_expected, regular_session_status)

        expert_id, symbol, subtype = job.args[0], job.args[1], job.args[2]
        reason = None
        expected = False          # an expected closed (holiday/weekend/early close) is a WARNING
        try:
            if (symbol in crypto_symbols if crypto_symbols is not None else self._symbol_is_crypto(symbol)):
                reason = f"instrument {symbol} is crypto: no exchange calendar is wired, not assuming NYSE"
            else:
                ok, why = regular_session_status(scheduled_for)
                if not ok:
                    reason = why
                    expected = closed_skip_is_expected(scheduled_for)
        except Exception as e:  # noqa: BLE001 -- fail CLOSED on anything: calendar unavailable,
            #                     a naive instant, a calendar bug. The pass is refused and loud.
            reason = f"session check failed ({type(e).__name__}: {e}); refusing rather than guessing"
        if reason is None:
            return True
        logged = getattr(self, "_session_skip_logged", None)
        if logged is None:
            logged = self._session_skip_logged = set()
        subtype_name = getattr(subtype, "value", str(subtype))
        key = (expert_id, subtype_name, scheduled_for.astimezone(_MARKET_TZ).date())
        if key not in logged:
            logged.add(key)
            # WARNING for a routine closed day (holiday, weekend, early close); ERROR for anything
            # else -- a skipped pass on a normal trading day (a schedule outside the session, a
            # calendar fault, an unreadable calendar) is an incident.
            (logger.warning if expected else logger.error)(
                f"[SESSION GUARD] expert {expert_id} {subtype_name} pass at "
                f"{scheduled_for.astimezone(_MARKET_TZ):%Y-%m-%d %H:%M} ET SKIPPED: {reason} "
                f"(disable the guard with app setting '{SESSION_GUARD_SETTING}'=false)")
        return False

    def _session_guard_enabled(self, announce: bool = False) -> bool:
        """The operator kill switch: app setting ``scheduled_session_guard_enabled`` (declared
        default ON in ``core.app_settings``). An unreadable stored value or an unreadable database
        keeps the guard ON (fail closed) and says so as an ERROR. ``announce`` logs the state."""
        from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
        from .app_settings import app_setting_default
        from .models import AppSetting

        default = app_setting_default(SESSION_GUARD_SETTING)
        source, enabled = "declared default", default
        try:
            with Session(get_db().bind) as session:
                row = session.exec(select(AppSetting).where(AppSetting.key == SESSION_GUARD_SETTING)).first()
            if row is not None and row.value_str not in (None, ""):
                enabled, source = coerce_bool(row.value_str), "app setting"
        except Exception as e:  # noqa: BLE001
            logger.error(f"[SESSION GUARD] cannot read app setting '{SESSION_GUARD_SETTING}' "
                         f"({type(e).__name__}: {e}); keeping the guard ON")
            enabled, source = True, "unreadable setting (kept ON)"
        if announce:
            (logger.info if enabled else logger.warning)(
                f"[SESSION GUARD] {'ENABLED' if enabled else 'DISABLED'} "
                f"({source}: '{SESSION_GUARD_SETTING}'): scheduled entry / open-positions passes "
                f"{'are skipped outside a regular NYSE session' if enabled else 'run with NO session check'}")
        return enabled

    @staticmethod
    def _prewarm_session_calendar() -> None:
        """Build the NYSE session table NOW (it spans 1990..today+2y), not inside the first fire's
        dispatch lock; the duration is logged. A failure is an ERROR (the guard then refuses passes:
        fail closed) and is retried by the first fire."""
        import time as _time
        from ba2_common.core.market_calendar import regular_session_status
        t0 = _time.monotonic()
        try:
            regular_session_status(datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001
            logger.error(f"[SESSION GUARD] the NYSE session calendar could not be built at start "
                         f"({type(e).__name__}: {e}); scheduled passes will be REFUSED until it can",
                         exc_info=True)
            return
        logger.info(f"[SESSION GUARD] NYSE session calendar ready in {_time.monotonic() - t0:.2f}s")

    def _apply_session_guard(self, due, scheduled_for):
        """The jobs of this fire that may run. Group-level, so every failure is ONE loud line:

        * the KILL SWITCH read raising (a defect) is logged as an ERROR naming the setting and the guard
          is evaluated as ON (it fails CLOSED: the slot is neither lost nor run unchecked);
        * the instrument types of the group's symbols are resolved in ONE query; if that read fails the
          crypto check is impossible, so every job of the group is refused (fail closed), with ONE ERROR
          carrying the number of affected jobs;
        * the number of skipped jobs is logged once per group (the reason per expert/day is logged by
          ``_session_guard_allows``)."""
        try:
            enabled = self._session_guard_enabled()
        except Exception as e:  # noqa: BLE001 -- a defect in the switch must not lose the slot
            logger.error(f"[SESSION GUARD] reading the kill switch '{SESSION_GUARD_SETTING}' raised "
                         f"({type(e).__name__}: {e}); evaluating the guard as ON for the "
                         f"{scheduled_for:%Y-%m-%d %H:%M} pass", exc_info=True)
            enabled = True
        if not enabled:
            logger.warning(f"[SESSION GUARD] DISABLED by app setting "
                           f"'{SESSION_GUARD_SETTING}': the {scheduled_for:%Y-%m-%d %H:%M} pass "
                           f"runs with no market-session check")
            return due
        if not due:
            return due
        try:
            crypto = self._crypto_symbols({job.args[1] for job in due})
        except Exception as e:  # noqa: BLE001 -- the crypto check is impossible: refuse the group, once
            logger.error(f"[SESSION GUARD] cannot read the instrument types for the "
                         f"{scheduled_for:%Y-%m-%d %H:%M} pass ({type(e).__name__}: {e}); refusing all "
                         f"{len(due)} job(s) of this fire rather than guessing", exc_info=True)
            return []
        allowed = [job for job in due if self._session_guard_allows(job, scheduled_for, crypto)]
        if len(allowed) != len(due):
            logger.warning(f"[SESSION GUARD] {len(due) - len(allowed)} of {len(due)} job(s) of the "
                           f"{scheduled_for.astimezone(_MARKET_TZ):%Y-%m-%d %H:%M} ET fire skipped")
        return allowed

    @staticmethod
    def _crypto_symbols(symbols) -> set:
        """The names among ``symbols`` that are stored crypto Instruments: ONE query for the group
        (placeholders such as OPEN_POSITIONS/SCREENER are not instruments)."""
        from .types import InstrumentType
        names = [s for s in symbols if s not in ("DYNAMIC", "EXPERT", "OPEN_POSITIONS", "SCREENER")]
        if not names:
            return set()
        with Session(get_db().bind) as session:
            rows = session.exec(select(Instrument).where(Instrument.name.in_(names))).all()
        return {r.name for r in rows if r.instrument_type == InstrumentType.CRYPTO}

    @staticmethod
    def _symbol_is_crypto(symbol) -> bool:
        """True when ``symbol`` names a stored Instrument of type crypto (placeholders such as
        OPEN_POSITIONS/SCREENER are not instruments and answer False)."""
        if symbol in ("DYNAMIC", "EXPERT", "OPEN_POSITIONS", "SCREENER"):
            return False
        from .types import InstrumentType
        with Session(get_db().bind) as session:
            row = session.exec(select(Instrument).where(Instrument.name == symbol)).first()
        return row is not None and row.instrument_type == InstrumentType.CRYPTO

    def _execute_scheduled_group(self, expert_instance_id, symbol, subtype, scheduled_for=None):
        """One callback registers and submits every expert due at this exact fire time.

        APScheduler invokes each scheduled job, potentially on different threads.
        The slot claim makes the remaining callbacks no-ops. Registration happens
        before any analysis can finish, even if the lowest-priority callback wins.
        """
        if scheduled_for is None:
            raise ValueError("Scheduled expert execution requires its scheduler fire time")
        from .ExpertPriority import ExpertRun, validate_expert_priority
        from .utils import get_expert_instance_from_id, expert_uses_risk_manager
        slot = scheduled_for.astimezone(timezone.utc).isoformat()
        with self._dispatch_lock:
            if slot in self._dispatched_slots:
                return
            with self._lock:
                # This registry also contains account refresh and IV snapshots.
                # They must retain their own callbacks and never join an expert cohort.
                jobs = [job for job_id, job in self._scheduled_jobs.items()
                        if job_id.startswith("expert_") and job.next_run_time is not None]
            due = [job for job in jobs
                   if job.trigger.get_next_fire_time(None, scheduled_for) == scheduled_for]
            # SESSION GUARD (fail closed): an entry / open-positions pass only runs while the
            # exchange is in a regular session at the fire instant. A skipped pass registers no
            # ExpertRun and submits nothing, so a parked OPEN_POSITIONS pass cannot be waiting
            # on it (defer_open_positions_if_entry_in_flight finds no entry task in flight).
            due = self._apply_session_guard(due, scheduled_for)
            records = {}
            for job in due:
                expert_id = job.args[0]
                if expert_id not in records:
                    record = get_instance(ExpertInstance, expert_id)
                    if record is not None and record.enabled:
                        records[expert_id] = record
            runs = []
            due_count = len(records)
            for record in list(records.values()):
                # ONE expert that cannot be loaded must not take down the whole cohort:
                # entries are weekly, so a skipped expert costs a week. Skip it ALONE and
                # loudly (it is dropped from ``records`` so it is neither registered nor
                # dispatched); every other due expert still runs and the slot is claimed
                # as for a clean group. Any exception type is a load failure here.
                try:
                    expert = get_expert_instance_from_id(record.id)
                    if expert is None:
                        raise ValueError(f"Cannot load scheduled expert {record.id}")
                    uses_rm = expert_uses_risk_manager(type(expert))
                    priority = validate_expert_priority(record.priority)
                except (OperationalError, OSError):
                    # Infrastructure (DB / filesystem) failure, not a bad expert: it would hit
                    # every expert alike, so it must propagate rather than become a skip.
                    raise
                except Exception as e:
                    del records[record.id]
                    logger.error(
                        f"Scheduled expert {record.id} FAILED TO LOAD for slot {slot} and is "
                        f"SKIPPED (the other {len(records)} due expert(s) still run): "
                        f"{type(e).__name__}: {e}", exc_info=True)
                    continue
                batch_id = f"{record.id}_{scheduled_for.astimezone().strftime('%H%M_%Y%m%d')}"
                # EXITS_AHEAD_EXPERTS: the exits are their own run, finished before the entry run orders.
                passes = {job.args[2] for job in due if job.args[0] == record.id}
                exits_ahead = ({AnalysisUseCase.ENTER_MARKET, AnalysisUseCase.OPEN_POSITIONS} <= passes
                               and record.expert in EXITS_AHEAD_EXPERTS)
                if exits_ahead:
                    runs.append(ExpertRun(
                        batch_id=batch_id + EXITS_BATCH_SUFFIX, cohort=slot, expert_id=record.id,
                        account_id=record.account_id, priority=priority, self_trading=not uses_rm))
                runs.append(ExpertRun(
                    batch_id=batch_id,
                    cohort=slot, expert_id=record.id, account_id=record.account_id,
                    priority=priority, self_trading=not uses_rm,
                    after=batch_id + EXITS_BATCH_SUFFIX if exits_ahead else None))
            if due_count and not runs:
                # EVERY due expert failed: that is systemic, not a per-expert problem. Refuse
                # BEFORE claiming the slot so it is loud and retryable, not a silently lost week.
                msg = (f"ALL {due_count} scheduled expert(s) due at slot {slot} failed to load; "
                       f"nothing will run for this slot")
                logger.critical(msg)
                raise RuntimeError(msg)
            worker_queue = get_worker_queue()
            worker_queue._expert_priority.register(runs)
            self._dispatched_slots.add(slot)
            # Bound history; callbacks older than the grace window cannot execute.
            cutoff = (scheduled_for - timedelta(days=1)).astimezone(timezone.utc).isoformat()
            self._dispatched_slots = {key for key in self._dispatched_slots if key >= cutoff}
        try:
            # Put all higher-priority initial work into the queue first; the queue
            # also propagates the priority to children produced by expansions.
            for job in sorted(due, key=lambda j: (
                    -records[j.args[0]].priority if j.args[0] in records else 0,
                    str(j.args[2]))):
                if job.args[0] in records:
                    self._execute_scheduled_analysis(*job.args, scheduled_for=scheduled_for)
        finally:
            worker_queue._expert_priority.seal([run.batch_id for run in runs])

    def _execute_scheduled_analysis(self, expert_instance_id: int, symbol: str, subtype: str = AnalysisUseCase.ENTER_MARKET, scheduled_for=None):
        """Execute a scheduled analysis job."""
        try:
            logger.info(f"Executing scheduled analysis: expert={expert_instance_id}, symbol={symbol}, subtype={subtype}")
            
            # Generate batch_id for this scheduled job execution
            # Format: expert_id_HHmm_YYYYMMDD (e.g., "3_0930_20251030")
            from datetime import datetime
            now = scheduled_for.astimezone().replace(tzinfo=None) if scheduled_for else datetime.now()
            time_str = now.strftime("%H%M")  # HHmm (e.g., "0930")
            date_str = now.strftime("%Y%m%d")  # YYYYMMDD (e.g., "20251030")
            batch_id = f"{expert_instance_id}_{time_str}_{date_str}"
            exits_ahead = symbol == "OPEN_POSITIONS" and self._exits_run_ahead(expert_instance_id)
            if exits_ahead and get_worker_queue()._expert_priority.contains(batch_id + EXITS_BATCH_SUFFIX):
                batch_id += EXITS_BATCH_SUFFIX
            
            # Handle special symbols for dynamic and expert-driven selection - queue to worker
            if symbol in ["DYNAMIC", "EXPERT", "OPEN_POSITIONS", "SCREENER"]:
                logger.info(f"Special symbol '{symbol}' detected in scheduled analysis - queuing expansion task with batch_id={batch_id}")
                try:
                    worker_queue = get_worker_queue()
                    if symbol == "OPEN_POSITIONS" and not exits_ahead and \
                            worker_queue.defer_open_positions_if_entry_in_flight(expert_instance_id, batch_id):
                        # ENTRY BEFORE MANAGE (see WorkerQueue.defer_open_positions_if_entry_in_flight):
                        # the entry pass that fired this same minute runs first, exactly as the
                        # backtest's _run_expert_bar precedes _manage_open_positions. The queue
                        # releases this pass right after entry orders are processed; the one-shot
                        # timer below is the safety net for an entry pass that dies before then,
                        # so a parked exit pass can never be lost -- and release is idempotent, so
                        # firing both is harmless.
                        self._scheduler.add_job(
                            func=self._release_parked_open_positions,
                            trigger='date',
                            run_date=now + timedelta(minutes=15),
                            args=[expert_instance_id],
                            id=f"parked_open_positions_{expert_instance_id}_{batch_id}",
                            name=f"Safety release: parked OPEN_POSITIONS for expert {expert_instance_id}",
                            replace_existing=True,
                            max_instances=1,
                            coalesce=True,
                        )
                        return
                    task_id = worker_queue.submit_instrument_expansion_task(
                        expert_instance_id=expert_instance_id,
                        expansion_type=symbol,
                        subtype=subtype,
                        priority=10,  # Lower priority for scheduled tasks (higher number = lower priority)
                        batch_id=batch_id
                    )
                    logger.info(f"Queued scheduled expansion task '{task_id}' for {symbol} analysis with batch_id={batch_id}")
                except ValueError as e:
                    # Task already pending/running
                    logger.warning(f"Scheduled expansion task for {symbol} already queued: {e}")
                return
            
            # Regular symbol processing
            # For ENTER_MARKET analysis, skip if existing transactions exist for this expert and symbol
            if subtype == AnalysisUseCase.ENTER_MARKET:
                from .utils import has_existing_transactions_for_expert_and_symbol
                if has_existing_transactions_for_expert_and_symbol(expert_instance_id, symbol):
                    logger.info(f"Skipping ENTER_MARKET analysis for expert {expert_instance_id}, symbol {symbol}: existing transactions found (WAITING, OPENED or CLOSING)")
                    return
            
            # For OPEN_POSITIONS analysis, only proceed if there are actual open transactions for this symbol
            if subtype == AnalysisUseCase.OPEN_POSITIONS:
                if not self._has_open_transactions_for_symbol(expert_instance_id, symbol):
                    logger.debug(f"Skipping OPEN_POSITIONS analysis for expert {expert_instance_id}, symbol {symbol}: no open transactions found")
                    return
            
            # Submit to worker queue with low priority (higher number = lower priority) and batch_id
            task_id = self.submit_market_analysis(
                expert_instance_id=expert_instance_id,
                symbol=symbol,
                subtype=subtype,
                priority=10,  # Lower priority for scheduled jobs
                batch_id=batch_id
            )
            
            logger.debug(f"Scheduled analysis submitted with task_id={task_id}, batch_id={batch_id}")
            
        except ValueError as e:
            # Handle the case where ENTER_MARKET analysis is skipped due to existing orders
            if "existing orders found" in str(e):
                logger.info(f"Scheduled analysis skipped: {e}")
            else:
                logger.error(f"ValueError in scheduled analysis for expert {expert_instance_id}, symbol {symbol}, subtype {subtype}: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"Error executing scheduled analysis for expert {expert_instance_id}, symbol {symbol}, subtype {subtype}: {e}", exc_info=True)

    def _execute_dynamic_analysis(self, expert_instance_id: int, subtype: str, batch_id: Optional[str] = None):
        """Execute dynamic AI-driven instrument selection and analysis."""
        try:
            logger.info(f"Executing dynamic analysis for expert {expert_instance_id}, batch_id={batch_id}")
            
            from .utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(expert_instance_id)
            if not expert:
                logger.error(f"Expert instance {expert_instance_id} not found for dynamic analysis")
                return
            
            # Get AI prompt from expert settings
            ai_prompt = expert.settings.get('ai_instrument_prompt')
            if not ai_prompt:
                logger.error(f"No AI prompt configured for expert {expert_instance_id} - cannot perform dynamic selection")
                return
            
            # Get model configuration from expert settings with interface default
            model_string = expert.get_setting_with_interface_default(
                'dynamic_instrument_selection_model',
                log_warning=False  # Don't log warning for this common setting
            )
            
            logger.info(f"Using model for dynamic selection: {model_string}")
            
            # Use AI to select instruments with configured model
            from .AIInstrumentSelector import AIInstrumentSelector
            try:
                ai_selector = AIInstrumentSelector(model_string=model_string)
            except ValueError as e:
                logger.error(f"Failed to initialize AIInstrumentSelector for expert {expert_instance_id}: {e}")
                return
            
            selected_instruments = ai_selector.select_instruments(ai_prompt)
            
            if not selected_instruments:
                logger.warning(f"AI selection returned no instruments for expert {expert_instance_id}")
                return
            
            # Filter out symbols not supported by the broker
            # Get account_id from database model, not expert class
            from .db import get_instance
            from .models import ExpertInstance
            from .utils import get_account_instance_from_id
            expert_instance = get_instance(ExpertInstance, expert_instance_id)
            if not expert_instance:
                logger.error(f"Expert instance {expert_instance_id} not found in database for broker filter")
                return
            
            account = get_account_instance_from_id(expert_instance.account_id)
            if account:
                selected_instruments = account.filter_supported_symbols(
                    selected_instruments,
                    log_prefix=f"AIInstrumentSelector-{expert_instance_id}"
                )
                if not selected_instruments:
                    logger.warning(f"No supported symbols remain after broker filter for expert {expert_instance_id}")
                    return
            
            # Ensure symbols are unique and limited by max_instruments setting
            # Use get_setting_safe to handle None values stored in settings dict
            from .utils import get_setting_safe
            max_instruments = get_setting_safe(expert.settings, 'max_instruments', 30, int)
            unique_instruments = list(dict.fromkeys(selected_instruments))[:max_instruments]
            
            if len(unique_instruments) < len(selected_instruments):
                logger.info(f"Deduplicated and limited instruments: {len(selected_instruments)} -> {len(unique_instruments)} (max_instruments={max_instruments})")
            
            logger.info(f"AI selected {len(unique_instruments)} instruments for expert {expert_instance_id}: {unique_instruments[:10]}{'...' if len(unique_instruments) > 10 else ''}")
            
            # Auto-add instruments to database if they don't exist
            try:
                from .InstrumentAutoAdder import get_instrument_auto_adder
                auto_adder = get_instrument_auto_adder()
                auto_adder.queue_instruments_for_addition(
                    symbols=unique_instruments,
                    expert_shortname=expert.shortname,
                    source='ai_dynamic'
                )
            except Exception as e:
                logger.warning(f"Could not queue instruments for auto-addition: {e}")
            
            # Submit analysis jobs for selected instruments
            for instrument in unique_instruments:
                try:
                    # Check if this is OPEN_POSITIONS and if there are open transactions
                    if subtype == AnalysisUseCase.OPEN_POSITIONS:
                        if not self._has_open_transactions_for_symbol(expert_instance_id, instrument):
                            logger.debug(f"Skipping OPEN_POSITIONS analysis for expert {expert_instance_id}, symbol {instrument}: no open transactions")
                            continue
                    
                    task_id = self.submit_market_analysis(
                        expert_instance_id=expert_instance_id,
                        symbol=instrument,
                        subtype=subtype,
                        priority=0,  # High priority - execute expansion results ASAP
                        batch_id=batch_id
                    )
                    logger.debug(f"Submitted dynamic analysis for {instrument}: {task_id}")
                    
                except Exception as e:
                    logger.error(f"Error submitting dynamic analysis for {instrument}: {e}")
                    
        except Exception as e:
            logger.error(f"Error in dynamic analysis for expert {expert_instance_id}: {e}", exc_info=True)

    def _execute_expert_driven_analysis(self, expert_instance_id: int, subtype: str, batch_id: Optional[str] = None):
        """Execute expert-driven instrument selection and analysis."""
        try:
            logger.info(f"Executing expert-driven analysis for expert {expert_instance_id}, batch_id={batch_id}")
            
            from .utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(expert_instance_id)
            if not expert:
                logger.error(f"Expert instance {expert_instance_id} not found for expert-driven analysis")
                return
            
            # Get expert properties to verify capability and expansion setting
            expert_properties = expert.__class__.get_expert_properties()
            can_recommend_instruments = expert_properties.get('can_recommend_instruments', False)
            should_expand = expert_properties.get('should_expand_instrument_jobs', True)
            
            if not can_recommend_instruments:
                logger.error(f"Expert {expert_instance_id} does not support instrument recommendation")
                return
            
            # Check if we should expand jobs or pass EXPERT symbol directly
            if not should_expand:
                # Expert handles EXPERT symbol directly - submit analysis task directly (not via submit_market_analysis)
                # to avoid creating another expansion task
                logger.info(f"Expert {expert_instance_id} has should_expand_instrument_jobs=False - submitting analysis with EXPERT symbol")
                try:
                    worker_queue = get_worker_queue()
                    task_id = worker_queue.submit_analysis_task(
                        expert_instance_id=expert_instance_id,
                        symbol="EXPERT",
                        subtype=subtype,
                        priority=0,  # High priority - execute expansion results ASAP
                        batch_id=batch_id
                    )
                    logger.info(f"Submitted expert-driven analysis with EXPERT symbol directly: {task_id}")
                except Exception as e:
                    logger.error(f"Error submitting expert-driven analysis with EXPERT symbol: {e}")
                return
            
            # should_expand=True: Get recommended instruments and create individual jobs
            logger.info(f"Expert {expert_instance_id} has should_expand_instrument_jobs=True - expanding into individual instrument jobs")
            
            # Call expert's get_recommended_instruments method
            try:
                recommended_instruments = expert.get_recommended_instruments() if hasattr(expert, 'get_recommended_instruments') else []
            except Exception as e:
                logger.error(f"Error getting expert instrument recommendations: {e}", exc_info=True)
                return
            
            if not recommended_instruments:
                logger.warning(f"Expert {expert_instance_id} returned no instrument recommendations")
                return
            
            # Deduplicate recommended instruments (preserve order)
            unique_instruments = list(dict.fromkeys(recommended_instruments))
            if len(unique_instruments) < len(recommended_instruments):
                logger.info(f"Deduplicated expert instruments: {len(recommended_instruments)} -> {len(unique_instruments)}")
            recommended_instruments = unique_instruments

            logger.info(f"Expert {expert_instance_id} recommended {len(recommended_instruments)} instruments: {recommended_instruments[:10]}{'...' if len(recommended_instruments) > 10 else ''}")

            # Auto-add instruments to database if they don't exist
            try:
                from .InstrumentAutoAdder import get_instrument_auto_adder
                auto_adder = get_instrument_auto_adder()
                auto_adder.queue_instruments_for_addition(
                    symbols=recommended_instruments,
                    expert_shortname=expert.shortname,
                    source='expert_driven'
                )
            except Exception as e:
                logger.warning(f"Could not queue instruments for auto-addition: {e}")
            
            # Submit analysis jobs for recommended instruments
            for instrument in recommended_instruments:
                try:
                    # Check if this is OPEN_POSITIONS and if there are open transactions
                    if subtype == AnalysisUseCase.OPEN_POSITIONS:
                        if not self._has_open_transactions_for_symbol(expert_instance_id, instrument):
                            logger.debug(f"Skipping OPEN_POSITIONS analysis for expert {expert_instance_id}, symbol {instrument}: no open transactions")
                            continue
                    
                    task_id = self.submit_market_analysis(
                        expert_instance_id=expert_instance_id,
                        symbol=instrument,
                        subtype=subtype,
                        priority=0,  # High priority - execute expansion results ASAP
                        batch_id=batch_id
                    )
                    logger.debug(f"Submitted expert-driven analysis for {instrument}: {task_id}")
                    
                except Exception as e:
                    logger.error(f"Error submitting expert-driven analysis for {instrument}: {e}")
                    
        except Exception as e:
            logger.error(f"Error in expert-driven analysis for expert {expert_instance_id}: {e}", exc_info=True)
    
    def _execute_open_positions_analysis(self, expert_instance_id: int, subtype: str, batch_id: Optional[str] = None):
        """
        Execute open positions analysis by expanding into individual jobs for each open position.

        This method:
        0. Runs the shared OPTION LIFECYCLE PASS (see below) — before anything else
        1. Queries all currently open transactions for the expert (WAITING or OPENED status)
        2. Extracts unique symbols from those transactions
        3. Creates individual analysis jobs for each symbol

        This reuses the same logic as ENTER_MARKET's "no existing open positions" check,
        but inverted - we only analyze symbols that HAVE open positions.

        THE OPTION LIFECYCLE PASS RUNS FIRST, AND WITHOUT AN EXPERT.
        Roll at 21 DTE, capture 50% of a credit, defend a tested short, trip a drawdown
        breaker: none of those needs an opinion about the underlying, and paying for an FMP
        call plus an LLM analysis to discover that a spread is at 21 DTE is exactly the cost
        behind the "options must be as fast as stocks" requirement. Order matters both ways:
        managing first stops the expert opining (at real cost) on a structure that is about
        to be flattened, and stops an exit rule evaluating an entry thesis against a position
        that no longer exists.

        It also sits ABOVE the `not open_symbols` early return, deliberately: the pass
        ratchets the sleeve's peak equity on EVERY evaluation, including a flat one. A sleeve
        the breaker just flattened is flat, and skipping it there is precisely the bug
        `option_book.update_breaker` documents — it would then measure its next drawdown from
        the trough, i.e. from no drawdown at all.

        Its failures are contained. Maintenance must not be able to take the analyses down,
        and the analyses must not depend on it having run.

        Args:
            expert_instance_id: The expert instance ID
            subtype: The analysis subtype (should be OPEN_POSITIONS)
            batch_id: Optional batch identifier for grouping related jobs
        """
        try:
            from .option_lifecycle_service import run_option_lifecycle_pass
            run_option_lifecycle_pass(expert_instance_id)
        except Exception as e:
            logger.error(f"Option lifecycle pass failed for expert {expert_instance_id}: {e} "
                         f"- its open option positions were NOT managed this cycle; "
                         f"continuing with the analyses", exc_info=True)

        try:
            logger.info(f"Executing open positions analysis for expert {expert_instance_id}, batch_id={batch_id}")

            from sqlmodel import select, Session
            from .db import get_db
            from .models import Transaction
            from .types import MANAGEABLE_TRANSACTION_STATUSES
            
            # Get all symbols with open transactions for this expert
            with Session(get_db().bind) as session:
                statement = select(Transaction.symbol).distinct().where(
                    Transaction.expert_id == expert_instance_id,
                    Transaction.status.in_(MANAGEABLE_TRANSACTION_STATUSES)
                )
                open_symbols = session.exec(statement).all()
            
            if not open_symbols:
                logger.info(f"No open positions found for expert {expert_instance_id} - skipping OPEN_POSITIONS analysis")
                return
            
            logger.info(f"Found {len(open_symbols)} symbols with open positions for expert {expert_instance_id}: {open_symbols}")
            
            # Submit analysis jobs for each symbol with open positions
            for symbol in open_symbols:
                try:
                    task_id = self.submit_market_analysis(
                        expert_instance_id=expert_instance_id,
                        symbol=symbol,
                        subtype=subtype,
                        priority=0,  # High priority - execute expansion results ASAP
                        batch_id=batch_id
                    )
                    logger.debug(f"Submitted open positions analysis for {symbol}: {task_id}")
                    
                except Exception as e:
                    logger.error(f"Error submitting open positions analysis for {symbol}: {e}")
                    
        except Exception as e:
            logger.error(f"Error in open positions analysis for expert {expert_instance_id}: {e}", exc_info=True)
    
    def _execute_screener_analysis(self, expert_instance_id: int, subtype: str, batch_id: Optional[str] = None):
        """Execute screener-based instrument selection and analysis."""
        try:
            logger.info(f"Executing screener analysis for expert {expert_instance_id}, batch_id={batch_id}")

            from .utils import get_expert_instance_from_id
            expert = get_expert_instance_from_id(expert_instance_id)
            if not expert:
                logger.error(f"Expert instance {expert_instance_id} not found for screener analysis")
                return

            # Run the stock screener with expert's settings
            from .StockScreener import StockScreener
            screener = StockScreener(expert.settings)
            screen_result = screener.screen()
            selected_stocks = screen_result["results"]

            if not selected_stocks:
                logger.warning(f"Screener returned no stocks for expert {expert_instance_id}")
                return

            selected_instruments = [s["symbol"] for s in selected_stocks if s.get("symbol")]

            # Filter out symbols not supported by the broker
            from .db import get_instance
            from .models import ExpertInstance
            from .utils import get_account_instance_from_id
            expert_instance = get_instance(ExpertInstance, expert_instance_id)
            if not expert_instance:
                logger.error(f"Expert instance {expert_instance_id} not found in database")
                return

            account = get_account_instance_from_id(expert_instance.account_id)
            if account:
                selected_instruments = account.filter_supported_symbols(
                    selected_instruments,
                    log_prefix=f"StockScreener-{expert_instance_id}"
                )
                if not selected_instruments:
                    logger.warning(f"No supported symbols remain after broker filter for expert {expert_instance_id}")
                    return

            logger.info(f"Screener selected {len(selected_instruments)} instruments for expert {expert_instance_id}: {selected_instruments[:10]}{'...' if len(selected_instruments) > 10 else ''}")

            # Auto-add instruments to database
            try:
                from .InstrumentAutoAdder import get_instrument_auto_adder
                auto_adder = get_instrument_auto_adder()
                auto_adder.queue_instruments_for_addition(
                    symbols=selected_instruments,
                    expert_shortname=expert.shortname,
                    source='screener'
                )
            except Exception as e:
                logger.warning(f"Could not queue instruments for auto-addition: {e}")

            # Submit analysis jobs for selected instruments
            for instrument in selected_instruments:
                try:
                    if subtype == AnalysisUseCase.OPEN_POSITIONS:
                        if not self._has_open_transactions_for_symbol(expert_instance_id, instrument):
                            logger.debug(f"Skipping OPEN_POSITIONS analysis for expert {expert_instance_id}, symbol {instrument}: no open transactions")
                            continue

                    task_id = self.submit_market_analysis(
                        expert_instance_id=expert_instance_id,
                        symbol=instrument,
                        subtype=subtype,
                        priority=0,
                        batch_id=batch_id
                    )
                    logger.debug(f"Submitted screener analysis for {instrument}: {task_id}")

                except Exception as e:
                    logger.error(f"Error submitting screener analysis for {instrument}: {e}")

        except Exception as e:
            logger.error(f"Error in screener analysis for expert {expert_instance_id}: {e}", exc_info=True)

    def _has_open_transactions_for_symbol(self, expert_instance_id: int, symbol: str) -> bool:
        """Does this expert hold a position in ``symbol`` an OPEN_POSITIONS pass may work on (not CLOSING)?"""
        try:
            from sqlmodel import select, Session
            from .db import get_db
            from .models import Transaction
            from .types import MANAGEABLE_TRANSACTION_STATUSES
            logger.debug(f"Checking for open transactions for expert {expert_instance_id}, symbol {symbol}")
            with Session(get_db().bind) as session:
                statement = select(Transaction).where(
                    Transaction.symbol == symbol,
                    Transaction.expert_id == expert_instance_id,
                    Transaction.status.in_(MANAGEABLE_TRANSACTION_STATUSES)
                )
                transactions = session.exec(statement).all()
                
                has_open_transactions = len(transactions) > 0
                
                logger.debug(f"Transaction check for expert {expert_instance_id}, symbol {symbol}: found {len(transactions)} open transactions")
                return has_open_transactions
                
        except Exception as e:
            logger.error(f"Error checking open transactions for expert {expert_instance_id}, symbol {symbol}: {e}", exc_info=True)
            return False
            
    def _remove_scheduled_job(self, job_id: str):
        """Remove a scheduled job."""
        try:
            if job_id in self._scheduled_jobs:
                self._scheduler.remove_job(job_id)
                del self._scheduled_jobs[job_id]
                logger.debug(f"Removed scheduled job: {job_id}")
        except Exception as e:
            logger.error(f"Error removing scheduled job {job_id}: {e}", exc_info=True)
    
    def _start_control_thread(self):
        """Start the control thread for processing asynchronous operations."""
        if self._control_thread and self._control_thread.is_alive():
            logger.warning("Control thread is already running")
            return
            
        self._control_thread_running = True
        self._control_thread = threading.Thread(
            target=self._control_thread_worker,
            name="JobManager-Control",
            daemon=True
        )
        self._control_thread.start()
        logger.info("JobManager control thread started")
    
    def _stop_control_thread(self):
        """Stop the control thread."""
        if not self._control_thread_running:
            return
            
        logger.info("Stopping JobManager control thread...")
        
        # Signal shutdown to control thread
        shutdown_message = ControlMessage(message_type=ControlMessageType.SHUTDOWN)
        try:
            self._control_queue.put_nowait(shutdown_message)
        except queue.Full:
            logger.warning("Control queue full during shutdown - forcing stop")
            
        self._control_thread_running = False
        
        # Wait for control thread to finish
        if self._control_thread and self._control_thread.is_alive():
            self._control_thread.join(timeout=5.0)
            if self._control_thread.is_alive():
                logger.warning("Control thread did not stop within timeout")
            else:
                logger.info("JobManager control thread stopped")
    
    def _control_thread_worker(self):
        """Worker method for the control thread that processes control messages."""
        logger.info("JobManager control thread worker started")
        
        while self._control_thread_running:
            try:
                # Get control message with timeout
                try:
                    message = self._control_queue.get(timeout=1.0)
                except queue.Empty:
                    continue
                
                # Process the control message
                if message.message_type == ControlMessageType.SHUTDOWN:
                    logger.debug("Control thread received shutdown signal")
                    break
                elif message.message_type == ControlMessageType.REFRESH_EXPERT_SCHEDULES:
                    logger.debug(f"Processing schedule refresh for expert {message.expert_instance_id}")
                    self._refresh_expert_schedules_sync(message.expert_instance_id)
                else:
                    logger.warning(f"Unknown control message type: {message.message_type}")
                
                # Mark task as done
                self._control_queue.task_done()
                
            except Exception as e:
                logger.error(f"Error in control thread worker: {e}", exc_info=True)
        
        logger.info("JobManager control thread worker stopped")


# Global job manager instance
_job_manager_instance: Optional[JobManager] = None


def get_job_manager() -> JobManager:
    """Get the global job manager instance."""
    global _job_manager_instance
    if _job_manager_instance is None:
        _job_manager_instance = JobManager()
    return _job_manager_instance


def initialize_job_manager():
    """Initialize and start the global job manager."""
    job_manager = get_job_manager()
    if not job_manager._running:
        job_manager.start()


def _iv_prefetch_stop(stop: bool) -> None:
    """Set (or clear) the iv-v1 chain prefetch's stop flag; silent and free when the module was never
    imported (no installation without an iv gate imports it for this)."""
    import sys as _sys

    mod = _sys.modules.get("ba2_providers.market_conditions.av_live_chain")
    if mod is not None:
        (mod.request_stop if stop else mod.clear_stop)()


def shutdown_job_manager():
    """Shutdown the global job manager."""
    global _job_manager_instance
    if _job_manager_instance:
        _job_manager_instance.shutdown()
        _job_manager_instance = None
