"""Strategy optimization handler — joint genetic search over
expert (incl. RM sizing settings) + ruleset/condition params, scored by ONE backtest metric.

Registered as task type ``strategy_optimization`` (main.py). Mirrors the proven GA
wiring in ``job_handler.py`` (validate -> seed -> hoist -> fitness_function -> optimize
-> persist) but the fitness runs the DETERMINISTIC Phase-2 daily backtest
(``daily_backtest_handler.run_daily_backtest``, the synchronous in-process runner) and
reads ``results[<fitness_metric>]`` via ``strategy_fitness.compute_fitness``.

Determinism (the Phase-4 core gate):
  * the GA population/crossover/mutation is governed by seeding ``random`` AND ``np.random``
    from ``optimization_config.seed`` BEFORE ``optimize`` (so a seeded run reproduces an
    identical best individual);
  * each per-trial daily backtest is intrinsically deterministic (the engine seeds
    random/np.random from ``config['seed']`` at the start of ``run()``);
  * a param-independent pass is hoisted ONCE per run (``_build_hoisted_state``) and reused
    for every individual;
  * a content-hash trial memo (``trial_memo``) makes an elitism-reselected identical
    individual a FREE hit AND a self-check that the run is deterministic.

The GA must NEVER enqueue a sub-task: ``init_task_queue(max_workers=1)`` (main.py) would
deadlock. The fitness calls the synchronous runner in-process (confirmed in Replan).
"""
import json as _json
import logging
import math as _math
import random
import re
import sys as _sys
import time as _time
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ba2_common.core.knowability import DEFAULT_DECISION_TIME, entry_times_for  # noqa: F401
from ba2_common.core.estimates_source import ESTIMATES_SOURCE_KEY, check_estimates_source
from ba2_common.core import estimates_source as _estimates_source_mod  # called through the module (tests patch it)
from app.services.backtest.options_store import (
    LEGACY_OPTION_HISTORY_SOURCE, check_option_history_source, non_legacy_option_history_source)
from ba2_common.core.ohlcv_history import resolve_job_history_source


def _is_intraday_interval(interval: Any) -> bool:
    """The engine's own split, ONE function (``universe_superset.interval_is_intraday``; the price source and
    the launcher read the same one).  A missing interval is read as intraday: the safe side of
    ``entry_times_for`` (it raises)."""
    from ba2_providers.screener.universe_superset import interval_is_intraday
    return interval_is_intraday(interval)
from ba2_common.core.schedule_genes import validate_decision_times
from ba2_common.core.ohlcv_history import (
    LEGACY_HISTORY_SOURCE, OHLCV_HISTORY_SOURCE_KEY, check_history_source, resolve_job_history_source)
from app.models import (
    SessionLocal,
    Strategy as StrategyModel,
    StrategyOptimization,
    StrategyOptimizationPopulation,
    TaskQueue,
)
from app.models.task_queue import TaskStatus
from app.services.genetic import GeneticOptimizer, DEAP_AVAILABLE
from app.services.chain_seed import (  # noqa: E402
    CHAIN_SEED_KEY, SEEDED_FROM_KEY, ChainSeedError,
    build_chain_seed_population, final_population_record, stored_record)
from app.services.task_queue import STOP_CANCELLED, get_task_queue
from app.services.strategy_param_space import collect_param_space, decode_params, market_profile_members
from app.services.strategy_fitness import compute_fitness, ZERO_TRADE_SENTINEL
from app.services.trial_memo import trial_key, TrialMemo
from app.services.sync_client import push_optimization

logger = logging.getLogger(__name__)

# Mirror job_handler.required_ga_keys (no-defaults rule, backend/CLAUDE.md) + add 'seed'
# (Phase-4 determinism). Every value is explicitly provided + validated fail-early.
REQUIRED_GA_KEYS = (
    "populationSize",
    "generations",
    "crossoverProb",
    "mutationProb",
    "earlyStoppingGenerations",
    "elitismPercent",
    "seed",
)


# Backend dir (this file is backend/app/services/strategy_optimization_handler.py) — the
# worker processes prepend it to sys.path so ``app...`` imports resolve under spawn.
import os as _os
_BACKEND_DIR = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
# Provider API keys mirrored into each worker's env (spawn starts a clean environment).
#
# The last two are the host-shared array knobs (ba2_common.core.shared_arrays): the
# BA2_SHARED_ARRAYS escape hatch and the lock-staleness override. Both must reach a spawned
# worker EXACTLY as the process that built the pool sees them — a master running shared while
# its children each build private copies is the worst of both worlds: the per-worker memory
# shape this exists to remove, plus a master whose telemetry says it was removed.
#
# They are applied with ``os.environ.setdefault`` (see _worker_init), so an ambient value in the
# child would WIN over the mirrored one. That cannot happen here: multiprocessing's "spawn" child
# inherits the parent's environment on both Windows (CreateProcess with a NULL env block) and
# Linux (execv, no env replacement), so the value being mirrored is already the child's ambient
# value and setdefault is a no-op. The mirroring is what makes that explicit — and it is what
# carries these keys on the REMOTE worker, whose pool is built by worker_server.run_worker_server
# from the WORKER SERVICE's own environment: no environment ever crosses the wire (RunTrialReq
# carries config/fitness_metric/cache_root/inmem_trades only, and _localize_paths rewrites cache
# path STRINGS inside the config), so setting BA2_SHARED_ARRAYS on the master says nothing at all
# about a remote box. Each host's service environment governs its own workers; set it there.
#
# NOT MIRRORED (retired with Task 12): BA2_MARKET_CONDITION_PROFILE and
# BA2_MARKET_CONDITION_MANIFEST. Mirroring them into a worker is now a pure no-op -- nothing
# under testplatform/ reads either variable (the refusal lives in the LIVE ``wire_all_seams``,
# which a backtest worker never calls), and the only justification the pair ever had was
# "environment-resolved diagnostics" of a live-flavoured resolver that no longer resolves from
# the environment at all. The trial config remains, and has always been, the authority a
# backtest actually reads: the profile inside its expert settings, the snapshot in
# ``market_condition_manifests``. Carrying dead names in this tuple invites the next reader to
# believe the environment still decides something here.
_WORKER_ENV_KEYS = ("FMP_API_KEY", "ALPHA_VANTAGE_API_KEY", "FINNHUB_API_KEY", "OPENAI_API_KEY",
                    "BA2_SHARED_ARRAYS", "BA2_SHARED_ARRAYS_LOCK_STALE_S")


def _worker_init(backend_dir: str, env: Dict[str, str]) -> None:
    """ProcessPool worker initializer (runs once per worker under spawn).

    Puts ``backend/`` on the path + cwd so ``app...``/relative-path imports resolve, mirrors
    the provider API keys into the (clean, spawned) env, and quiets per-trial logging.
    """
    import os
    import sys
    import time as _time

    def _proc_age() -> Optional[float]:
        """Wall-clock seconds since the OS created THIS process — not just since this function
        started. Most of a cold worker's real startup cost is the heavy import chain
        (torch/pandas/ba2_common/ba2_providers/ba2_experts) that runs BEFORE this initializer is
        even called under spawn; a timer started inside this function would miss all of it.
        Best-effort: psutil may be unavailable, or the call may race process shutdown."""
        try:
            import psutil
            return _time.time() - psutil.Process(os.getpid()).create_time()
        except Exception:  # noqa: BLE001
            return None

    # _worker_log (not print()/logger directly): logging.disable(ERROR) below would silently
    # drop a logger call from this point on in THIS process, and _worker_log durably persists
    # to this pid's own log file (retrievable via worker_server.py's existing /logs endpoint)
    # on top of printing — see its docstring for the full reasoning.
    from app.services.backtest.price_source import _worker_log

    _pid = os.getpid()
    _age0 = _proc_age()
    _worker_log(f">> worker init starting (pid {_pid}, {_age0:.2f}s since spawn)"
               if _age0 is not None else f">> worker init starting (pid {_pid})")
    # Disable file logging in workers BEFORE ba2_common is imported: many processes sharing the
    # one RotatingFileHandler on app.log race on rollover (Windows WinError 32). Read by
    # ba2_common.config at import time.
    os.environ["BA2_FILE_LOGGING"] = "0"
    os.environ["BA2_STDOUT_LOGGING"] = "0"
    if backend_dir and backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    try:
        os.chdir(backend_dir)
    except OSError:
        pass
    for k, v in (env or {}).items():
        if v is not None:
            os.environ.setdefault(k, v)
    # Raise RLIMIT_NOFILE before anything maps a derived array set. Each mapped .npy costs ONE
    # descriptor for the life of the mapping, and the option universe is 98 underlyings x 18
    # arrays = 1764 per worker -- against the systemd default soft limit of 1024 (hard 524288)
    # on the remote worker hosts. Measured on remote227 2026-09-14: a worker sat at 1014 open
    # fds, the next np.load raised EMFILE, and the store rebuilt a 7 GB set under the lock while
    # 27 of 30 workers slept behind it. The store raises the limit itself on construction too;
    # doing it HERE as well means it is already up before the first import maps anything, and
    # gives the one line of evidence a stalled host is diagnosed from.
    try:
        from ba2_common.core import shared_arrays as _sa
        _old_fd, _new_fd = _sa.ensure_fd_headroom()
        if _new_fd != _old_fd:
            _worker_log(f"worker fd limit: soft {_old_fd} -> {_new_fd} "
                        f"(hard {_sa.fd_limits()[1]})")
    except Exception as e:  # noqa: BLE001 -- best effort; never fail a worker over a soft limit
        _worker_log(f"!! worker fd limit: could not raise RLIMIT_NOFILE: {e!r}")
    # Point ba2_common's DB at the SAME test DB the master uses, so THIS pool worker's
    # get_app_setting() (FMP_API_KEY / finnhub_api_key / alpaca_*) resolves from the test DB
    # instead of ba2_common's neutral default home DB (which has no keys). The FMP/FinnHub experts
    # construct their providers INSIDE the worker, and provider __init__ reads the key via
    # get_app_setting — without this the worker raises "FMP API key not configured" on every trial.
    # Mirrors the launcher's _bootstrap, which only runs in the MASTER process, not in spawned pool
    # workers. Best-effort: a failure here surfaces later as the same clear provider error.
    try:
        from app.models.database import DATABASE_URL as _DB_URL
        if _DB_URL.startswith("sqlite:///"):
            from ba2_common.core import db as _ba2_db
            _ba2_db.configure_db(_DB_URL.replace("sqlite:///", "", 1))
    except Exception:  # noqa: BLE001 — non-fatal; the provider's own error is the fallback
        pass
    import logging as _lg
    _lg.disable(_lg.ERROR)  # workers are silent; the parent process logs the run summary
    for n in ("ba2_common", "ba2_providers", "ba2_experts", "app.services.backtest"):
        _lg.getLogger(n).setLevel(_lg.WARNING)
    _age1 = _proc_age()
    _worker_log(f">> worker init done (pid {_pid}, {_age1:.2f}s since spawn)"
               if _age1 is not None else f">> worker init done (pid {_pid})")


def _maybe_mark_want_full(config: Dict[str, Any], is_last_gen: bool) -> Dict[str, Any]:
    """Attach the opt-in full-results flag (see ``_trial_worker``) to a trial config when this
    job belongs to the GA's FINAL generation. Returns a shallow copy when tagging (never mutates
    the caller's config in place) so the same base dict can be reused for other jobs."""
    if not is_last_gen:
        return config
    tagged = dict(config)
    tagged["_want_full_results"] = True
    # The final generation's full results ARE persisted (``_persist_top_backtests`` reuses them
    # as top-N rows without a re-run), so those rows carry the option trade record like every
    # other persisted run. Output shape only: the fitness is identical either way.
    tagged["option_trade_records"] = True
    return tagged


def _capture_full_result(buffer: Dict[str, Any], key: str, out: Dict[str, Any]) -> None:
    """Stash a trial's full results blob (if the worker computed one — see
    ``_maybe_mark_want_full``) into the last-generation buffer, keyed by trial key. Used by
    ``_persist_top_backtests`` to skip a re-run for any top-N individual that was already fully
    computed as part of the final generation."""
    full = out.get("full_results")
    if full is not None:
        buffer[key] = full


# Process-local scratch space for the CLI's post-optimization top-N persist step (see
# _persist_top_backtests in ba2test_launcher.py). Deliberately NOT part of
# handle_strategy_optimization's return value: that return dict flows into TaskQueue.result (a
# JSON DB column) for every UI/API-submitted job via the main task queue's inline handler path
# (use_subprocess=False), and this buffer can hold a full generation's worth of trade/equity/
# drawdown blobs -- it must never be serialized to the DB.
#
# KNOWN GAP: only the CLI's direct, same-process caller (ba2test_launcher.py, Task 3 of
# docs/plans/2026-07-17-ga-last-gen-full-results-capture.md) ever pops an entry. A UI/API-
# submitted job (this same handler, run inline in the main backend server process) stashes an
# entry here too but nothing currently collects it -- see task #43 ("Serve handler: persist
# optimization top-N as tagged Backtests"), still pending as of this writing. Until that lands,
# entries for UI-submitted parallel>1 runs accumulate in the server process's memory for its
# whole uptime. Bounded impact today (this fixes a WORSE bug -- the same data unconditionally
# hitting the DB on every run -- and a server restart clears it), but worth a size/TTL bound or
# an explicit pop-on-collect wired into the serve path once #43 is built.
_last_gen_full_results_by_opt: Dict[int, Dict[str, Any]] = {}


# Seconds between ctl-proxy reads on the progress hook. Module-level so tests can drop it to 0;
# see _cancel_progress_cb for why reading a Manager proxy per call is not acceptable.
_CANCEL_CHECK_INTERVAL_S = 5.0
#: Longest traceback carried back in a failed trial's result (master log + /job-status).
_TRACEBACK_MAX_CHARS = 6000


class TrialCancelled(Exception):
    """The master abandoned this trial (timeout) and the worker flagged it for cancellation."""


def _cancel_progress_cb(ctl):
    """progress_cb that aborts the run when *ctl* is flagged for cancel; None when uncancellable.

    Rides the engine's EXISTING per-bar ``progress_cb`` hook (daily_engine.DailyBacktestEngine),
    which is already throttled -- calling it per bar was once ~36% of runtime, so the throttle
    is load-bearing and this must not bypass it. Reading a Manager proxy is an IPC round-trip,
    which is affordable at the throttled cadence and would NOT be per raw bar.

    Returning None (rather than a no-op lambda) when there is no control block keeps the
    uncancellable path byte-identical to the old behaviour: run_daily_backtest substitutes its
    own no-op.
    """
    if ctl is None:
        return None

    # TIME-THROTTLED, and that is load-bearing. ctl is a multiprocessing.Manager PROXY, so every
    # read is a cross-process round-trip. Reading it on each progress_cb call made a trial
    # >600s that runs in 123s without it (>5x) -- measured after it slowed opt 228 to ~75
    # min/trial. The engine already throttles progress_cb (per-bar calls were once 36% of
    # runtime), but that throttle was tuned for a LOCAL callback, not for IPC.
    #
    # A 5s cancellation latency is irrelevant: this exists to stop a trial the master abandoned
    # after a multi-minute timeout, so being 5s late costs nothing and the hot path stays free.
    state = {"next_check": 0.0, "bars": 0}
    interval = _CANCEL_CHECK_INTERVAL_S

    def _cb(pct: float, msg: str) -> None:
        now = _time.monotonic()
        if now < state["next_check"]:
            return
        state["next_check"] = now + interval
        try:
            # HEARTBEAT. Publish liveness on the SAME throttled IPC round-trip that reads the
            # cancel flag, so it costs nothing extra. Without this the master cannot tell a trial
            # that is computing from one that was accepted and never scheduled, and can only wait
            # out the full trial_timeout — 3h, three times, per slot (measured 2026-08-06, opt
            # 251: remote150's pool was saturated by orphaned children, every trial reported
            # "running" until the 10800s budget expired, and the grid sat idle ~9h).
            #
            # "bars" was declared in the control block on 2026-07-28 and never written by
            # anything; this is the line that was missing.
            state["bars"] += 1
            ctl["bars"] = state["bars"]
            cancelled = bool(ctl.get("cancel"))
        except Exception:  # noqa: BLE001 — a dead manager must never fail a healthy trial
            return
        if cancelled:
            raise TrialCancelled("cancelled by master (abandoned)")

    return _cb


def _release_option_overlays() -> Dict[str, Any]:
    """Drop the per-RUN option overlay fill. Called after EVERY trial, on every trial path.

    ``parquet_options_provider``'s greek columns and materialised-bar memo are filled lazily
    but cached for the LIFE of the worker, so across genomes the resident set is the UNION of
    every trial the worker has run and converges on the whole option window: a second genome
    reuses 7.5% of the first's fill (measured), and in the field (remote227, 2026-09-15,
    stage-1 option grid, 98 underlyings = 177.8M rows, 30 workers) a worker held ~7.8 GB of
    anonymous memory after ~2 trials, with the cgroup at 218 GB of a 232 GB cap and swap
    exhausted. Resetting per trial makes the ceiling ONE trial's working set.

    NOT ``_worker_release_memory``, which drops the mapped columns and the private projections
    as well: that is the governor's panic button, it fires only under memory pressure — i.e.
    after the convergence has already happened — and a per-trial call to it would re-open and
    re-derive an underlying between every pair of genomes. This one keeps the expensive half
    and costs a recomputation of the greeks a trial actually reads.

    RESULT-NEUTRAL by construction: everything it drops is a memo of a pure function of the
    run's spot source and rate, so a dropped entry costs 11.2 us and reproduces byte-identical
    values (pinned by ``test_every_read_answers_identically_after_a_reset``).

    AN EQUITY TRIAL PAYS NOTHING. The reader is looked up in ``sys.modules`` rather than
    imported: the question this asks is "has anything in this process already opened an option
    store?", and on an equity-only grid — the majority of runs — the answer is no on every
    trial. Importing the module to call a function that then finds no overlays would be a real
    cost (the module pulls numpy, the greeks solver and the OCC parser) charged to runs that
    can never benefit from it.

    Returns what was dropped, for ``_trial_worker`` to fold into the trial's ``mem``
    telemetry; ``{}`` when there was nothing to do.

    Best effort, but never silent: memory hygiene must not turn a good genome into a failed
    trial, and a release that quietly stopped working is exactly how the governor's
    ``clear_worker_option_caches`` typo survived for months. The channel is ``_worker_log``
    because a pool child's logging is globally disabled (see ``_worker_init``).
    """
    _pq = _sys.modules.get("app.services.backtest.parquet_options_provider")
    if _pq is None:
        return {}
    try:
        return _pq.reset_run_overlays()
    except Exception as e:  # noqa: BLE001 — see the docstring: loud, but never fatal
        try:
            from app.services.backtest import price_source as _ps

            _ps._worker_log(f"!! per-trial option overlay reset FAILED: {e!r} - this worker's "
                            f"greeks/bar memo are accumulating across genomes")
        except Exception:  # noqa: BLE001 — the log channel itself is gone; nothing left to do
            pass
        return {}


def _trial_worker(config: Dict[str, Any], fitness_metric: str, ctl: Any = None) -> Dict[str, Any]:
    """Run ONE deterministic daily backtest in a worker PROCESS and return a tiny summary.

    Only the CPU-bound backtest runs here (no GIL contention with the GA loop); the result is
    reduced to ``{ok, fitness, trades, error}`` so the pickled payload back to the parent is
    small (the full equity/trade blobs are re-derived later for the persisted top-N only) --
    UNLESS the caller sets ``config["_want_full_results"] = True`` (used only for the GA's final
    generation, see ``handle_strategy_optimization``'s ``batch_fitness``), in which case the full
    ``run_daily_backtest`` results dict is ALSO returned under ``full_results``. The flag is
    popped before the config reaches ``run_daily_backtest`` -- it is an internal signal between
    the GA loop and this worker, not a real backtest setting.

    The cross-job OHLCV-memo eviction (the remote/local worker memory leak fix) lives in
    ``run_daily_backtest`` — the single chokepoint EVERY path goes through — so it covers the pool
    workers here AND the master's in-process top-N persist / parallel=1 runs uniformly.
    """
    want_full = config.pop("_want_full_results", False)
    # EMBEDDED BY REFERENCE, FILLED BY THE ``finally``. The option-overlay release has to run
    # AFTER the trial (including after a failure), but its counts have to travel back INSIDE
    # the result -- and by then the result dict is already built. Putting this empty dict into
    # the `mem` payload and populating it in the `finally` gets both: the `finally` runs before
    # the value is handed to the pool, so what is pickled carries the counts. The alternative
    # -- releasing early to have the numbers in hand -- would move the release off the one
    # path that covers cancellations.
    released: Dict[str, Any] = {}
    try:
        from app.services.backtest.daily_backtest_handler import run_daily_backtest
        from app.services.backtest.backtest_account import assert_fill_rebase_enabled
        from app.services.strategy_fitness import compute_fitness

        # A measurement hook that switches the fill re-base off must never reach a grid trial
        # (raises FillRebaseDisabled, job-fatal by name).
        assert_fill_rebase_enabled()

        # Wall time for THIS individual, measured inside the worker so it is pure compute and
        # excludes dispatch/queue wait. Logged next to the memory numbers because the two rise
        # together under cache pressure: a working set that outgrows RAM shows up as trials
        # getting slower BEFORE it shows up as an OOM, so a rising secs on flat cache counts is
        # the early warning (and rules memory in or out as the cause of a slowdown).
        _t0 = _time.monotonic()
        results = run_daily_backtest(config, progress_cb=_cancel_progress_cb(ctl))
        fit = compute_fitness(fitness_metric, results)
        out = {"ok": True, "fitness": float(fit), "secs": round(_time.monotonic() - _t0, 1),
               "trades": int(results.get("total_trades") or 0), "error": None,
               # BOTH fitness views, on EVERY path. `fitness` is what the GA ranks on (the robust
               # value when --robust-fitness is on, the raw metric otherwise); these two carry the
               # other half so a trial run on a REMOTE worker is as inspectable as a local one --
               # otherwise the only place the raw score and the concentration/MC/spread components
               # ever existed would be inside the remote process, and the master would see a
               # discounted number it cannot explain. compute_fitness recorded them onto `results`.
               # A handful of floats; nothing measurable added to the pickled payload.
               "fitness_raw": results.get("fitness_raw"),
               "robustness": results.get("robustness"),
               # PROFIT + DRAWDOWN ride along too (a few floats, same rationale): the GA ranks
               # on fitness, but a result you cannot read in DOLLAR TERMS invites exactly the
               # "consistent by luck" blind spot the consistent-annual fitness exists to fight.
               "total_return": results.get("total_return"),
               "max_drawdown": results.get("max_drawdown"),
               **_analysis_failures_field(results),
               **_screener_gate_field(results),
               **_entry_gate_field(results),
               # The decision-time counter, so the MASTER can warn once per job (see
               # ``_decision_time_missing``). Only when non-zero: other results keep their shape.
               **_decision_time_missing(results),
               # Per-trial memory telemetry (a few psutil/len calls — negligible): RSS of
               # THIS worker process + the two per-process OHLCV caches, so a memory-driven
               # incident (e.g. WinError 1450 on the remote box) leaves a trail showing what
               # was depleting the machine.
               "mem": _trial_memory_snapshot()}
        out["mem"]["option_overlays"] = released
        if want_full:
            out["full_results"] = results
        return out
    except Exception as e:  # noqa: BLE001 — surface as a failed trial, don't kill the pool
        # A cache miss is FATAL (a data/config problem, not a bad-parameter trial): every trial
        # will hit the same gap, so flag it so the parent can abort with the actionable message
        # instead of grinding the whole population to 0 fitness.
        # A CANCEL is not a bad genome -- the master abandoned it. Report it as retryable so a
        # requeue re-runs it elsewhere rather than recording a bogus 0-fitness result.
        if isinstance(e, TrialCancelled):
            return {"ok": False, "fitness": 0.0, "trades": 0, "error": "cancelled",
                    "cancelled": True, "retryable": True, "fatal": False}
        # FMPHermeticViolation is FATAL for the same reason as a cache miss: it is a
        # data/config problem that affects EVERY trial, not a bad genome. It also has to abort
        # fast — opt 255 spent 8h with all four workers blocked in the FMP rate gate, having
        # completed zero trials, because a breach merely made each trial slow instead of failing.
        # SharedArrayFdExhausted joins them: this worker cannot open another mapping, so every
        # remaining trial it is handed fails identically. Scored as an ordinary failure it
        # becomes ZERO_TRADE_SENTINEL fitness and the GA happily finishes, reporting a winner
        # chosen among whichever genomes were not unlucky enough to land on a starved worker.
        # Matched by NAME, like the others, so this module does not import ba2_common just to
        # classify an error (see ba2_common.core.shared_arrays.SharedArrayFdExhausted).
        # SplitBasisRefused / OptionSpotBasisMismatch (plan Part E) are FATAL too: the option
        # path's spot is not (or cannot be put) in the basis its strikes are quoted in. The
        # first is deterministic -- every trial refuses identically; scored as 0 fitness the
        # GA would "finish" on nothing. The second is data-driven -- a trial that never reads
        # the bad symbol's chain survives, so scoring it would let the GA silently SELECT AWAY
        # from the broken symbol and report a winner shaped by a data bug.
        # The four run-config / calendar refusals below (BT/live option parity review) are
        # DETERMINISTIC: the run config (spread model, option_trade_records) or the market
        # calendar is wrong, or the clock stepped on a non-session date -- every trial refuses
        # identically, so scoring them 0 lets the GA "finish" on nothing.
        # RiskFreeRateUnavailable (ba2_providers.macro.risk_free_rate): the FRED DGS3MO cache an
        # options run prices with is missing or does not cover the window. Every trial reads the
        # same file, so every trial refuses identically -- a sync problem, never a bad genome.
        # MacroAvailabilityUnknown (ba2_providers.macro.fred_series): a macro-reading expert's FRED
        # cache is in the old observation-date format, or was fetched before the run's last
        # decision -- again one file every trial reads, so every trial refuses identically.
        fatal = job_fatal(e)
        snap = _trial_memory_snapshot()
        snap["option_overlays"] = released
        # The traceback TRAVELS with the result (a pool child's own logging is disabled, so the
        # result dict -- and, for a remote worker, /job-status -- is the only channel the master
        # has). Bounded: it rides the pickled/JSON payload of every failed trial.
        import traceback as _tb
        _tb_text = _tb.format_exc()[-_TRACEBACK_MAX_CHARS:]
        try:
            from app.services.backtest import price_source as _ps
            _ps._worker_log(f"!! trial raised {type(e).__name__}: {e}\n{_tb_text}")
        except Exception:  # noqa: BLE001 -- the worker log channel must never mask the trial error
            pass
        return {"ok": False, "fitness": 0.0, "trades": 0, "error": str(e) if fatal else repr(e),
                "fatal": fatal, "traceback": _tb_text,
                # The exception TYPE travels with the result (a remote worker's result is a plain
                # dict over the wire, never the exception object), so the master can classify by
                # type and not only by the ``fatal`` flag a worker computed from ITS OWN copy of the
                # set below.
                "error_type": type(e).__name__, "mem": snap}
    finally:
        # FINALLY, not after the happy return: a failed or CANCELLED trial is when this
        # matters most. The worker is handed another genome immediately and the abandoned
        # one's greeks would otherwise stay resident with nothing left that could read them.
        # After the `mem` snapshots above deliberately, so the telemetry reports what the
        # trial actually held rather than what survived it. The counts go into `released`,
        # which both result shapes above already carry by reference.
        released.update(_release_option_overlays())


def _worker_release_memory() -> Dict[str, Any]:
    """Run INSIDE a pool worker: drop every process-local data cache and return what was freed.

    This is what makes throttling actually reclaim. Merely stopping dispatch to a worker frees
    NOTHING -- with flush-per-individual the cache is dropped at the START of the next preload, so
    an idled worker keeps its last working set (measured 4-7 GB) resident indefinitely.

    Safe to call at any time: every cache here is a pure memoisation of on-disk parquet, so a
    later miss re-reads identical bytes. Result-neutral, costs a re-parse.

    WITH THE HOST-SHARED ARRAYS ON (``BA2_SHARED_ARRAYS``, the default — see
    ba2_common.core.shared_arrays), most of what these caches hold is not bytes this process
    owns: the OHLCV columns and the option reader's arrays are VIEWS over memory-mapped ``.npy``
    files in the per-host derived cache. Clearing the caches drops the views, the mapping closes
    when the last view dies, and this process's private memory comes back — which is exactly what
    the governor asked for. The FILES are the HOST's and are never touched: other workers on the
    box are mapping the same bytes, and a later miss here re-OPENS them (milliseconds) instead of
    re-parsing the parquet (tens of ms plus a build transient ~2.3x the frame). A release that
    deleted or rebuilt them would turn one box's throttle into a stampede across every worker on
    it. So the release is CHEAPER under sharing than it used to be, not more expensive.

    ``shared_mb`` in the return says how much of what was dropped was mapped rather than private,
    so the governor's log shows the two apart: a worker holding 5 GB of its own and one holding
    views over 5 GB the host holds once are the same number to ``freed_cache_mb`` and completely
    different problems.
    """
    import gc
    import importlib

    from app.services.backtest import price_source as _ps
    before = 0.0
    shared = 0.0
    try:
        st = _ps.memory_stats()
        before = float(st["bar_cache"]["mb"]) + float(st["series_memo"]["mb"])
        # Read BEFORE the clear (afterwards there is nothing left to measure), and kept out of
        # `before`: mapped pages are one copy per HOST, so folding them into a per-process figure
        # would make a 6-worker box look like it holds 6x the data it holds once.
        shared = float(st["bar_cache"]["shared_mb"])
        # The option reader is the OTHER big holder — at the 2020 ThetaData window it dwarfs the
        # bars — and it was missing from this accounting entirely, so a release of 15 GB of
        # option arrays reported whatever the bar cache happened to hold.
        _opt = importlib.import_module("app.services.backtest.parquet_options_provider")
        _ost = _opt.memory_stats()
        before += float(_ost["private_mb"])
        shared += float(_ost["shared_mb"])
    except Exception as e:  # noqa: BLE001 -- telemetry must never fail a release, but must SAY so
        _ps._worker_log(f"!! release: memory stats failed: {e!r} - the MB reported below is "
                        f"incomplete, NOT a measurement of an empty cache")
    _ps.clear_worker_bar_cache()
    _ps.clear_ohlcv_memo()
    # DeterministicScorer's own process-wide copy of the daily frames (+ views, indicator memo).
    _ps.clear_expert_frame_caches()
    # The NAMES are load-bearing and were wrong until 2026-09-14: neither `clear_worker_option_
    # caches` nor `clear_worker_5m_cache` has ever existed, so the lookup below fell through and
    # the option reader's caches (the biggest single holding a worker has at the 2020 option
    # window) survived every release the governor ever performed. The real entry points are
    # these two; options_provider's also clears the PARQUET reader's caches behind the one seam
    # (see its docstring). There is NO fallback-name list any more: guessing at neighbouring
    # names is what let a typo look like a working release for months. A name that no longer
    # resolves is now a loud notice through _worker_log (the pool child's logging is globally
    # disabled — see _worker_init — so this is the only channel that survives in there).
    for mod, fn in (("app.services.backtest.options_provider", "clear_worker_options_cache"),
                    ("app.services.backtest.option_basis_guard", "clear_basis_guard_cache"),
                    ("app.services.backtest.results", "clear_worker_5m_bars_cache")):
        try:
            m = importlib.import_module(mod)
            clear = getattr(m, fn, None)
            if clear is None:
                _ps._worker_log(f"!! release: {mod}.{fn} is GONE - its caches were NOT cleared")
                continue
            clear()
        except Exception as e:  # noqa: BLE001 -- best effort; never fail a release
            _ps._worker_log(f"!! release: {mod}.{fn} failed: {e!r}")
    gc.collect()
    try:
        import os as _o

        import psutil
        rss = psutil.Process(_o.getpid()).memory_info().rss // 1048576
    except Exception:  # noqa: BLE001
        rss = None
    return {"freed_cache_mb": round(before, 1), "shared_mb": round(shared, 1),
            "rss_mb_after": rss}


def system_memory() -> Dict[str, Any]:
    """System-wide memory, the number the governor acts on. A worker's OWN rss says nothing about
    whether the BOX is in trouble -- 6 workers at 4 GB is fine on 64 GB and fatal on 32 GB."""
    try:
        import psutil
        vm = psutil.virtual_memory()
        return {"free_mb": vm.available // 1048576, "total_mb": vm.total // 1048576,
                "pct_free": round(100.0 * vm.available / max(1, vm.total), 1)}
    except Exception as e:  # noqa: BLE001
        return {"error": repr(e)}


def _trial_memory_snapshot() -> Dict[str, Any]:
    """Cheap per-trial memory snapshot taken INSIDE the worker process: RSS + the two OHLCV
    cache sizes (price_source.memory_stats). Best-effort — never fails a trial."""
    try:
        import psutil

        from app.services.backtest.price_source import memory_stats
        snap = memory_stats()
        snap["rss_mb"] = psutil.Process(_os.getpid()).memory_info().rss // 1048576
        # System-wide free, sampled in the worker so it reflects the box the trial actually ran on
        # (a REMOTE worker's box is not the master's). The governor throttles on this, not on rss.
        snap["sys"] = system_memory()
        return snap
    except Exception as e:  # noqa: BLE001
        return {"error": repr(e)}


# Dynamic worker allocation thresholds, as fractions of TOTAL system memory.
# Checked after EVERY individual, from the snapshot the worker took on ITS OWN box (a remote
# worker's box is not the master's, so each self-governs).
_MEM_THROTTLE_PCT = float(_os.getenv("BT_MEM_THROTTLE_PCT", "10"))   # release caches + stop dispatch
_MEM_EMERGENCY_PCT = float(_os.getenv("BT_MEM_EMERGENCY_PCT", "5"))  # break the pool (frees all)
# Recycle a pool worker after this many individuals (None disables). Backstop for anything the
# cache release cannot reach -- allocator arenas, and the non-cache RSS growth measured 2026-08-16.
# Recycle a pool worker after this many individuals (0/None disables). A respawn resets EVERYTHING
# a cache release cannot -- pymalloc arenas and any leak not yet found -- which is why it is worth
# keeping: worker RSS was measured climbing 29% over ~30min while the bar-cache lines stayed
# byte-identical.
#
# It is NOT implemented with ProcessPoolExecutor(max_tasks_per_child=...). That retires workers
# MID-FLIGHT, while the queue feeder is still streaming work into them, and on Windows/spawn it
# deadlocks: opt 328 hung 2h25m having completed exactly 4 workers x 8 tasks = 32 individuals (the
# first recycle wave), with ZERO workers alive, MainThread parked in as_completed and
# QueueFeederThread blocked in _send_bytes -- writing into a call queue nobody drains. CPython
# raises no BrokenProcessPool there, so pool recovery never fires and the job hangs silently.
#
# Instead the master rebuilds the pool between CHUNKS, at a point where every future has resolved
# (see _local_execute_jobs). Same teardown, same memory reclaim, but nothing is ever in flight
# across the rebuild, so there is no work to strand and no feeder to block.
_MAX_TASKS_PER_CHILD = int(_os.getenv("BT_MAX_TASKS_PER_CHILD", "8")) or None


class MemoryGovernor:
    """Keeps the pool inside a memory budget, checked after each individual.

    WHY THROTTLING ALONE IS NOT ENOUGH. Ceasing to dispatch to a worker frees NOTHING: with
    flush-per-individual the cache is dropped at the START of the next preload, so an idled worker
    keeps its last working set (measured 4-7 GB) resident forever. So the throttle step ALSO
    submits _worker_release_memory tasks, which drop every process-local cache and gc -- and numpy
    returns ~99.8% of that to the OS (measured), so the reclaim is real, not bookkeeping.

    Escalation:
      free < 10%  -> RELEASE caches across the pool + reduce dispatch concurrency by one.
                     Nothing is lost; in-flight individuals finish normally.
      free <  5%  -> EMERGENCY: break the pool. Every worker dies, so ALL memory is reclaimed at
                     once, and ``_consume_local``'s existing BrokenProcessPool handler rebuilds it
                     and REQUEUES the in-flight trial (``broker.requeue_one``) -- so the individual
                     is re-evaluated, not lost. ``execute_jobs``' requeue_stale is the second net.
    Concurrency is restored to full at each JOB boundary, so one bad job cannot permanently shrink
    the fleet.

    Every transition logs at WARNING: an optimize run installs logging.disable(INFO), so anything
    below WARNING would never be emitted -- and a governor that silently halves throughput would be
    indistinguishable from the box being slow.
    """

    def __init__(self, full_parallel: int, log=logger.warning, emergency_note: str = None):
        self.full = max(1, int(full_parallel))
        self.current = self.full
        self.log = log
        self._releases = 0
        self._emergencies = 0
        # What an emergency actually DOES on the box this governor owns. The local owner breaks
        # its process pool; a REMOTE owner cannot -- it can only stop feeding that worker. Saying
        # "breaking the pool" on the remote path was a lie in the log: assess() only ever returned
        # a verdict, and assess_remote discarded it, so a remote emergency shed nothing at all.
        self.emergency_note = emergency_note or (
            "breaking the pool to reclaim ALL worker memory; the in-flight individual is "
            "REQUEUED, not lost")

    def restore(self, why: str = "new job") -> None:
        if self.current != self.full:
            self.log(f"memory governor: restoring concurrency {self.current} -> {self.full} ({why})")
        self.current = self.full

    def verdict(self, mem: Any) -> str:
        """Classify a snapshot as 'ok' | 'release' | 'emergency' WITHOUT changing anything.

        The pure query. assess() below mutates `current` as a side effect of classifying,
        which is right for the LOCAL governor (it owns a pool it can act on) and wrong for
        any caller that only wants to observe -- a remote worker's ceiling is owned by the
        memory watchdog, which sizes it by calculation. Two actuators on one governor is
        what drove remote150 to a single slot on a box that was 71.7% free.
        """
        if not isinstance(mem, dict):
            return "ok"
        pct = (mem.get("sys") or {}).get("pct_free")
        if pct is None:
            return "ok"
        if pct < _MEM_EMERGENCY_PCT:
            return "emergency"
        if pct < _MEM_THROTTLE_PCT:
            return "release"
        return "ok"

    def assess(self, mem: Any) -> str:
        """Classify a snapshot AND act on it (reduces `current` on 'release').

        For the LOCAL governor only. Remote callers want verdict() -- see its docstring.
        Never raises."""
        if not isinstance(mem, dict):
            return "ok"
        sys_mem = mem.get("sys") or {}
        pct = sys_mem.get("pct_free")
        if pct is None:
            return "ok"
        if pct < _MEM_EMERGENCY_PCT:
            self._emergencies += 1
            self.log(
                f"memory governor EMERGENCY: {pct}% free ({sys_mem.get('free_mb')} MB of "
                f"{sys_mem.get('total_mb')} MB) < {_MEM_EMERGENCY_PCT}% -- {self.emergency_note} "
                f"(emergency #{self._emergencies})")
            return "emergency"
        if pct < _MEM_THROTTLE_PCT:
            self._releases += 1
            new = max(1, self.current - 1)
            self.log(
                f"memory governor THROTTLE: {pct}% free ({sys_mem.get('free_mb')} MB of "
                f"{sys_mem.get('total_mb')} MB) < {_MEM_THROTTLE_PCT}% -- releasing worker caches "
                f"and reducing concurrency {self.current} -> {new} (release #{self._releases})")
            self.current = new
            return "release"
        return "ok"


#: How long ``_SlotPools.abandon_slot`` waits for a wedged worker to honour SIGTERM before
#: escalating to SIGKILL. Kept short: the worker is already known to be unresponsive, and this delay
#: sits directly in the recovery path.
_ABANDON_KILL_GRACE_S = 5.0


def _dispatch_with_stall_guard(jobs, pool, worker_fn, metric, stall_s: float, max_retries: int,
                               clock=None):
    """Feed ``jobs`` ((idx, flat, key, config)) to ``pool`` keeping every slot busy, YIELDING
    ``(idx, flat, key, out)`` as each resolves, with a PER-TRIAL stall guard.

    P6 (2026-10-24). The guard used to be one ``wait(timeout=stall_s)`` over the whole in-flight
    set: when nothing completed for ``stall_s`` EVERY pending trial -- including ones that had
    started seconds before -- was written off at ``STALLED_SENTINEL``, and the handler memoized
    that sentinel so the genome was never evaluated again in the job. Now each trial has its own
    clock (time since it was handed to its slot). One past ``stall_s`` has its slot respawned
    (``pool.abandon_slot``) and is RE-QUEUED, up to ``max_retries`` times, before it is yielded as
    ``stalled`` (for that generation only; the handler does not memoize it). Every step is logged
    at ERROR.
    """
    from concurrent.futures import wait as _fwait, FIRST_COMPLETED
    from collections import deque
    clock = clock or _time.monotonic
    jobs = list(jobs)
    queue = deque(range(len(jobs)))
    attempts = [0] * len(jobs)
    pending: dict = {}      # future -> (position in jobs, started_at)
    while queue or pending:
        for slot in pool.idle_slots():
            if not queue:
                break
            pos = queue.popleft()
            attempts[pos] += 1
            pending[pool.submit(slot, worker_fn, jobs[pos][3], metric)] = (pos, clock())
        if not pending:
            break
        now = clock()
        timeout = max(0.0, min(st for _, st in pending.values()) + stall_s - now)
        done, _ = _fwait(list(pending), timeout=timeout, return_when=FIRST_COMPLETED)
        for fut in done:
            pos, _st = pending.pop(fut)
            pool.mark_done(fut)
            i, flat, key, _cfg = jobs[pos]
            yield (i, flat, key, fut.result())
        now = clock()
        for fut, (pos, st) in list(pending.items()):
            if fut in done or now - st < stall_s:
                continue
            del pending[fut]
            i, flat, key, _cfg = jobs[pos]
            slot = pool.abandon_slot(fut)
            if attempts[pos] <= max_retries:
                logger.error(
                    f"LOCAL POOL STALLED: individual {i} (key {str(key)[:12]}) made no progress "
                    f"in {stall_s:.0f}s on attempt {attempts[pos]}/{max_retries + 1}; slot {slot} "
                    f"respawned, trial REQUEUED (attempt {attempts[pos] + 1}/{max_retries + 1})")
                queue.appendleft(pos)
                continue
            from app.services.strategy_fitness import STALLED_SENTINEL
            logger.error(
                f"LOCAL POOL STALLED: individual {i} (key {str(key)[:12]}) stalled on all "
                f"{attempts[pos]} attempt(s) of {stall_s:.0f}s -> scored {STALLED_SENTINEL:.0e} "
                f"(STALLED) for this generation only (NOT memoized); slot {slot} respawned, "
                f"job CONTINUES")
            yield (i, flat, key, {
                "ok": False,
                "stalled": True,
                "fitness": STALLED_SENTINEL,
                "fitness_raw": STALLED_SENTINEL,
                "trades": 0,
                "total_return": 0.0,
                "max_drawdown": 0.0,
                "secs": stall_s * attempts[pos],
                "slot": slot,
                "attempts": attempts[pos],
                "error": f"stalled: no progress in {stall_s:.0f}s on {attempts[pos]} attempt(s)",
            })


class _SlotPools:
    """One SINGLE-WORKER pool per slot, so a worker can be recycled without a global barrier.

    WHY THIS EXISTS. Recycling a SHARED ProcessPoolExecutor forces a choice between two bad
    options: let the executor retire workers mid-flight (``max_tasks_per_child``, which deadlocks
    on Windows/spawn -- opt 328 hung 2h25m), or drain every in-flight trial before rebuilding, so
    the whole fleet waits on the chunk's slowest genome. On this grid trial times run 6s..1104s
    against a 57s median, so that barrier can idle three workers for a quarter of an hour, several
    times per generation.

    With one pool per slot, each has its OWN call queue and feeder. A slot that has hit its task
    quota is torn down and respawned while it is IDLE -- by construction, since a slot is only
    handed a new trial when its previous one has resolved -- and the other slots never notice.
    Same worker count, same memory reclaim, no barrier.

    Used on the LOCAL path only. The distributed path keeps the shared pool: its consumers submit
    continuously from several threads, and it already recycles at the batch boundary (measured
    1.9s), so it has no barrier worth removing.
    """

    def __init__(self, make_one, n: int, recycle_every: int, log=logger.warning):
        self._make = make_one
        self._log = log
        self.recycle_every = int(recycle_every or 0)
        self.pools = [make_one() for _ in range(n)]
        self.tasks = [0] * n                 # trials run by the CURRENT process in this slot
        self.busy: list = [None] * n         # in-flight future per slot, None when idle
        self.recycles = 0

    def idle_slots(self):
        return [i for i, f in enumerate(self.busy) if f is None]

    def submit(self, idx: int, fn, *args):
        """Recycle this slot if it is due, then submit. The slot MUST be idle."""
        if self.recycle_every and self.tasks[idx] >= self.recycle_every:
            self.pools[idx] = _recycle_pool(
                self.pools[idx], self._make, self.tasks[idx], self.recycle_every,
                log=lambda m: self._log(f"slot {idx}: {m}"))
            self.tasks[idx] = 0
            self.recycles += 1
        fut = self.pools[idx].submit(fn, *args)
        self.busy[idx] = fut
        self.tasks[idx] += 1
        return fut

    def mark_done(self, fut) -> None:
        for i, f in enumerate(self.busy):
            if f is fut:
                self.busy[i] = None
                return

    def abandon_slot(self, fut, log=logger.warning) -> int:
        """Drop an in-flight future whose worker has WEDGED, and respawn that slot AT ONCE.

        NOT ``_recycle_pool``: that calls ``shutdown(wait=True)``, which is exactly wrong here --
        it would block on the very worker we are trying to get rid of (the 2026-09-20 stall sat
        2h47m with one trial pending; a wait here would have hung the recovery itself). The slot's
        process is TERMINATED first, so the teardown is immediate and the batch carries on.

        Returns the slot index, or -1 when the future was not in flight.
        """
        idx = -1
        for i, f in enumerate(self.busy):
            if f is fut:
                idx = i
                break
        if idx < 0:
            return -1
        self.busy[idx] = None
        pool = self.pools[idx]
        try:
            fut.cancel()
        except Exception:  # noqa: BLE001 -- best effort; terminating the process is the real fix
            pass
        killed = 0
        procs = list((getattr(pool, "_processes", None) or {}).values())
        for proc in procs:
            try:
                proc.terminate()
                killed += 1
            except Exception:  # noqa: BLE001 -- a process already gone is the desired end state
                pass
        # ESCALATE (2026-09-21 review): terminate() is best effort. A worker wedged in an
        # uninterruptible state, or one that ignores SIGTERM, would otherwise leave the slot dead
        # for the rest of the run -- exactly the "one wedge kills the grid" failure this whole path
        # exists to remove. Bounded grace, then SIGKILL, which cannot be caught or ignored.
        hard = 0
        deadline = _time.monotonic() + _ABANDON_KILL_GRACE_S
        while _time.monotonic() < deadline and any(p.is_alive() for p in procs):
            _time.sleep(0.05)
        for proc in procs:
            if proc.is_alive():
                try:
                    proc.kill()
                    hard += 1
                except Exception:  # noqa: BLE001
                    pass
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception as e:  # noqa: BLE001 -- a failed teardown must not lose the run
            log(f"slot {idx}: shutdown after a stall raised {e!r}; building a fresh pool anyway")
        self.pools[idx] = self._make()
        self.tasks[idx] = 0
        self.recycles += 1
        log(f"slot {idx}: abandoned a wedged trial ({killed} worker process(es) terminated"
            + (f", {hard} SIGKILLed after ignoring SIGTERM" if hard else "")
            + ") -- fresh pool built, slot reusable")
        return idx

    def release_all(self) -> Dict[str, float]:
        """Drop data caches in every slot and RETURN what they freed, summed over the slots.

        Exact, unlike the shared-pool version, which has to oversubscribe and hope each worker
        picks one up -- here each pool has exactly one worker.

        The totals are returned rather than discarded because the two halves mean different
        things to the operator: ``freed_cache_mb`` is memory the box actually got back, while
        ``shared_mb`` was only ever one copy per HOST (mapped .npy views) and its release frees
        this process's mappings, not the pages. A release that reports 400 MB private is a
        different event from one that reports 40 MB private plus 6 GB of dropped views.
        """
        futs = []
        for pool in self.pools:
            try:
                futs.append(pool.submit(_worker_release_memory))
            except Exception:  # noqa: BLE001 -- a dead slot must not stop the others
                pass
        freed = 0.0
        shared = 0.0
        for f in futs:
            try:
                r = f.result(timeout=120) or {}
                freed += float(r.get("freed_cache_mb") or 0)
                shared += float(r.get("shared_mb") or 0)
            except Exception:  # noqa: BLE001
                pass
        return {"freed_cache_mb": freed, "shared_mb": shared}

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        for pool in self.pools:
            try:
                pool.shutdown(wait=wait, cancel_futures=cancel_futures)
            except Exception:  # noqa: BLE001
                pass


def _recycle_pool(pool: Any, make_pool, done: int, total: int, log=logger.warning):
    """Tear the worker pool down and build a fresh one. Call ONLY when no future is in flight.

    A respawn is the only thing that returns pymalloc arenas and any not-yet-found leak to the OS;
    the governor's cache release cannot. ``shutdown(wait=True)`` is what makes it safe -- it lets
    the retiring processes finish and the queue feeder drain, which is precisely what the
    executor's own max_tasks_per_child does NOT do.
    """
    import time as _t
    t0 = _t.monotonic()
    try:
        pool.shutdown(wait=True, cancel_futures=False)
    except Exception as e:  # noqa: BLE001 -- a failed teardown must not lose the run
        log(f"pool recycle: shutdown raised {e!r}; building a fresh pool anyway")
    fresh = make_pool()
    log(f"pool recycled after {done}/{total} individuals ({_t.monotonic() - t0:.1f}s) -- "
        f"worker RSS returned to the OS")
    return fresh


def _release_pool_memory(pool: Any, n_workers: int, log=logger.warning) -> None:
    """Ask the pool to drop its data caches. Submits more tasks than workers because a
    ProcessPoolExecutor cannot be told WHICH worker to run on -- oversubscribing raises the odds
    every worker gets one. Best-effort by design: a missed worker is flushed at its next preload."""
    if hasattr(pool, "release_all"):
        # Per-slot pools: one release per pool covers every worker exactly (see _SlotPools).
        got = pool.release_all() or {}
        log(f"memory governor: released ~{float(got.get('freed_cache_mb') or 0):.0f} MB private "
            f"(+{float(got.get('shared_mb') or 0):.0f} MB mapped views) of worker caches "
            f"(per-slot, exact coverage)")
        return
    try:
        futs = [pool.submit(_worker_release_memory) for _ in range(max(1, n_workers) * 3)]
        freed = 0.0
        shared = 0.0
        for f in futs:
            try:
                r = f.result(timeout=60) or {}
                freed += float(r.get("freed_cache_mb") or 0)
                # PRIVATE and MAPPED are logged apart because only the first is memory the box
                # got back: the mapped views were one copy per host and their pages are the OS's
                # to reclaim. Summed into one number, a release that freed almost nothing private
                # reads as a big win and the governor's next escalation looks unnecessary.
                shared += float(r.get("shared_mb") or 0)
            except Exception:  # noqa: BLE001
                pass
        log(f"memory governor: released ~{freed:.0f} MB private (+{shared:.0f} MB mapped views) "
            f"of worker caches across the pool")
    except Exception as e:  # noqa: BLE001 -- never let a release attempt kill the run
        log(f"memory governor: cache release failed ({type(e).__name__}: {e})")


class _TrialCostModel:
    """Predicts a trial's wall time so a generation can be dispatched LONGEST-FIRST (LPT).

    WHY. The GA evaluates a generation as a BATCH and cannot breed the next one until every
    individual in it has resolved, so a generation's wall time is its MAKESPAN, not its mean. Trial
    times here are savagely skewed -- opt 333 generation 3: median 205s, p90 1032s, max 3746s --
    and the batch was dispatched in population order, i.e. effectively at random with respect to
    cost. An hour-long genome therefore had a ~50% chance of STARTING in the back half of the
    batch, at which point every other slot runs out of work and idles until it finishes. Measured
    over that job's first three generations: 54-57% slot utilisation, and in generation 3 a SINGLE
    trial (3746s) was longer than the entire generation would have taken perfectly balanced across
    all 10 slots (4073s).

    LPT (longest-processing-time-first) is the standard greedy remedy: start the expensive ones at
    t=0 and let the cheap ones backfill, so the tail of the schedule is short trials and the slots
    drain together. Makespan goes from ``sum(others)/N + longest`` to ``max(sum/N, longest)``.

    THIS REORDERS DISPATCH AND NOTHING ELSE. Same individuals, same configs, same fitness function.
    Both backends yield ``(index, flat, key, result)`` carrying the GA's ORIGINAL index and the
    caller assigns by it, so the GA sees an identically-ordered fitness list and neither RNG stream
    is touched -- runs stay bit-identical, and ``checkpoint_fingerprint`` (gene space + population +
    generations) does not move, so an in-flight job resumes straight into this.

    THE ESTIMATE -- two signals, both free:
      * EXACT RECALL. Genomes recur across generations (elites, and crossover that reproduces a
        parent), so a previously observed time for the same ``trial_key`` is reused verbatim.
      * UNIVERSE WIDTH. ``enabled_instruments`` on a trial config is THIS trial's own screened
        candidate set (``screener_candidate`` in _build_daily_trial_config), i.e. precisely the
        symbols it will price -- not a gene proxy for it. Cost is roughly linear in that count, and
        the slope is learned from observations rather than assumed.

    Precision is not required and should not be chased: LPT only needs the expensive tail put at
    the front, and mis-ranking two mid-cost trials costs nothing. The failure mode of a bad
    estimate is the dispatch order we already have today.
    """

    _BOOTSTRAP_SLOPE = 2.0        # s/symbol, used until enough observations land
    _SLOPE_SAMPLES = 256          # rolling window of per-symbol observations
    _MIN_SLOPE_SAMPLES = 16       # below this the sample cannot outvote a MEASURED cost

    def __init__(self) -> None:
        self._seen: Dict[str, float] = {}     # trial_key -> observed seconds
        self._slopes: list = []               # recent seconds-per-symbol observations
        self._pred: list = []                 # (predicted, actual) for the CURRENT generation

    @property
    def _slope(self) -> float:
        """MEDIAN seconds-per-symbol over the recent window -- deliberately not the mean.

        The cost distribution this model exists to schedule around is heavy-tailed (opt 333 gen 3:
        median 205s, max 3746s), and a running mean is dragged by precisely those outliers. An
        earlier mean-based version was worse than useless: its first observation replaced the
        bootstrap outright, so a single 3746s trial early in generation 1 set ~720 s/symbol and
        every unseen genome was then priced above every genome we had actually MEASURED as slow --
        inverting the ordering LPT is here to get right. The median is unmoved by the tail.

        COLD START. A median needs a sample to be robust OVER: with one or two observations it
        IS the outlier. Until `_MIN_SLOPE_SAMPLES` have landed the conservative bootstrap is kept,
        so a genome we have actually MEASURED at an hour always outranks one merely guessed to be
        wide -- recall must never lose to extrapolation, which is the ordering LPT depends on.
        """
        if len(self._slopes) < self._MIN_SLOPE_SAMPLES:
            return self._BOOTSTRAP_SLOPE
        s = sorted(self._slopes)
        return s[len(s) // 2]

    @staticmethod
    def width(cfg: Dict[str, Any]) -> int:
        """This trial's own screened universe size (the count it will actually price)."""
        try:
            return len(cfg.get("enabled_instruments") or ())
        except Exception:  # noqa: BLE001 -- a cost hint must never break a run
            return 0

    def estimate(self, key: str, width: int) -> float:
        hit = self._seen.get(key)
        if hit is not None:
            return hit
        return self._slope * max(1, width)

    def observe(self, key: str, width: int, secs: Any) -> None:
        try:
            secs = float(secs)
        except (TypeError, ValueError):
            return
        # isfinite, not `> 0`: NaN fails EVERY comparison, so a bare `secs <= 0` guard lets it
        # through -- and one NaN in the table makes `sorted()` return an arbitrary order, silently
        # turning LPT back into the random dispatch it replaced.
        if not _math.isfinite(secs) or secs <= 0:
            return
        self._seen[key] = secs
        if width > 0:
            self._slopes.append(secs / width)
            if len(self._slopes) > self._SLOPE_SAMPLES:
                del self._slopes[0]

    def order(self, jobs: list) -> list:
        """``jobs`` (index, flat, key, config) sorted most-expensive-first; stable on ties."""
        try:
            self._pred = []
            return sorted(jobs, key=lambda j: -self.estimate(j[2], self.width(j[3])))
        except Exception as e:  # noqa: BLE001 -- ordering is an optimisation, never a hard failure
            logger.warning(f"LPT ordering skipped ({e!r}); dispatching in population order")
            return jobs

    def record_prediction(self, key: str, width: int, secs: Any) -> None:
        """Track predicted-vs-actual so the log says whether the estimator is earning its keep."""
        try:
            self._pred.append((self.estimate(key, width), float(secs)))
        except (TypeError, ValueError):
            pass

    def report(self, gen: int, n_gens: int) -> None:
        """One line per generation: is the ordering actually tracking cost? Spearman over the
        generation's (predicted, actual) pairs. Near 0 means LPT is dispatching blind and the
        estimator needs a better signal; near 1 means the makespan win is real."""
        pairs = [p for p in self._pred if p[1] > 0]
        if len(pairs) < 8:
            return

        def _ranks(xs):
            order = sorted(range(len(xs)), key=lambda i: xs[i])
            r = [0.0] * len(xs)
            for pos, i in enumerate(order):
                r[i] = float(pos)
            return r

        pr, ar = _ranks([p[0] for p in pairs]), _ranks([p[1] for p in pairs])
        n = len(pairs)
        mp, ma = sum(pr) / n, sum(ar) / n
        num = sum((a - mp) * (b - ma) for a, b in zip(pr, ar))
        den = (sum((a - mp) ** 2 for a in pr) * sum((b - ma) ** 2 for b in ar)) ** 0.5
        rho = (num / den) if den else 0.0
        actual = [p[1] for p in pairs]
        logger.warning(
            f"LPT gen {gen + 1}/{n_gens}: cost-estimate rank corr {rho:+.2f} over {n} trials "
            f"| slope {self._slope:.2f}s/symbol | recall {len(self._seen)} keys "
            f"| actual median {sorted(actual)[n // 2]:.0f}s max {max(actual):.0f}s")


def _log_trial_memory(gen: int, n_gens: int, done: int, total: int, mem: Any,
                      secs: Any = None, fit_raw: Any = None, fit_ranked: Any = None,
                      robustness: Any = None) -> None:
    """One compact INFO line per completed individual: trial wall time + worker RSS + what the
    two OHLCV caches are holding (symbols / bars / MB).

    WHY per-individual and not per-generation: the snapshot is taken INSIDE the worker that ran
    the trial, so with a pool of N workers a per-generation sample would show whichever worker
    happened to finish last and miss the one that is actually growing. Per-individual gives a
    per-worker series for free.

    WHY it was invisible before: ``_trial_worker`` has always attached this snapshot to its
    result, but the only reader logged it on the FAILURE path — so a healthy run climbing toward
    an OOM left no trail at all, and the first reading ever printed was from a worker that had
    already broken. The cost is one preformatted line per ~90s trial.

    WHY warning() AND NOT info(): an optimize run installs a GLOBAL ``logging.disable(INFO)`` for
    its whole duration (see run_strategy_optimization, and again around the top-N re-runs in
    ba2test_launcher) to kill ~17k records/trial. That short-circuits at the manager level before
    any LogRecord exists, so an info() here is not merely filtered — it never happens, for the
    entire run, on every worker. WARNING+ is the documented escape hatch and is what the sibling
    diagnostics ("trial failed in worker", the distributed_eval worker notices) already use.
    Downgrading this to info() re-breaks it silently: the code looks right and the log is empty.
    """
    if not isinstance(mem, dict) or mem.get("error"):
        # Still surface the timing even if the memory probe failed -- a rising trial time is a
        # signal on its own, and losing it to an unrelated psutil hiccup would be a waste.
        if secs is not None:
            logger.warning(
                f"mem gen {gen + 1}/{n_gens} ind {done}/{total} | {secs}s | (no mem probe)")
        return
    bc, sm = mem.get("bar_cache") or {}, mem.get("series_memo") or {}
    logger.warning(
        f"mem gen {gen + 1}/{n_gens} ind {done}/{total}"
        + (f" | {secs}s" if secs is not None else "")
        + f" | rss {mem.get('rss_mb')}MB"
        # bars: PRIVATE MB (this process's own keys/arrays) then, separately, the MB mapped from
        # the host-shared derived cache -- one copy per HOST however many workers map it, so
        # folding it into the private figure would make a 6-worker box look 6x heavier than it is.
        f" | bars {bc.get('symbols')} sym {bc.get('bars')} bars {bc.get('mb')}MB"
        f" (+{bc.get('shared_mb')}MB shared)"
        f" | memo {sm.get('symbols')} sym {sm.get('rows')} rows {sm.get('mb')}MB"
        + _fitness_suffix(fit_raw, fit_ranked, robustness)
    )


def _fitness_suffix(fit_raw: Any, fit_ranked: Any, robustness: Any) -> str:
    """`| fit 12.30 -> 7.42 (conc .72 mc .84 spr 1.00)` when the robustness adjustment is ON.

    Empty string when it is off (raw == ranked), so a normal run's log is byte-identical to before.
    Printed for LOCAL and REMOTE trials alike -- both carry the two values back on the result dict
    -- because a discounted score with no visible reason is the thing that makes a GA run
    impossible to audit after the fact.
    """
    try:
        if fit_raw is None or fit_ranked is None or float(fit_raw) == float(fit_ranked):
            return ""
        r = robustness or {}
        return (f" | fit {float(fit_raw):.2f} -> {float(fit_ranked):.2f}"
                f" (conc {float(r.get('conc_factor', 1.0)):.2f}"
                f" mc {float(r.get('mc_factor', 1.0)):.2f}"
                f" spr {float(r.get('spread_factor', 1.0)):.2f})")
    except Exception:  # noqa: BLE001 -- telemetry must never break a run
        return ""


# Backoff schedule for _persist_trial_worker's retries: base delay, doubled each attempt (5s,
# 10s, 20s, 40s, 80s between ATTEMPTS=6 tries -- 155s total). A single 5s retry (the original
# fix) was NOT enough: opt 379 and opt 380 both re-hit the identical
# sqlite3.OperationalError('disk I/O error') on that one retry too, on 2026-08-28, under
# SUSTAINED (not momentary) disk contention from concurrent grid jobs + manual recovery re-runs
# sharing the same box -- a fixed short wait doesn't give that kind of contention time to clear.
# The 4-attempt/35s-total budget that fix landed with was in turn NOT enough either: opt 424
# (2026-09-02) re-hit the SAME error a third time, with two full concurrent GA grids (goal2020 +
# matrix3) sharing the box's disk rather than one -- the contention window is wider now than
# when the doubling schedule was sized. Widened again rather than retried indefinitely: this is
# the slow post-GA persist phase, not the fitness-critical path, so a few extra minutes of
# patience per rank is cheap against permanently losing a top-N result.
_LOCAL_RETRY_BACKOFF_S = 5.0
_LOCAL_RETRY_ATTEMPTS = 6


def _persist_trial_worker(config: Dict[str, Any], ctl: Any = None) -> Dict[str, Any]:
    """Run a TOP-N re-run and return the FULL results dict (equity curve / trades / metrics) for
    the master to persist as a tagged Backtest.

    Distinct from ``_trial_worker``, which returns only the scalar fitness: the top-N persist needs
    the whole results blob. Used by ``_persist_top_backtests`` to fan the independent re-runs across
    a bounded local process pool (the re-runs are the slow post-GA phase), and by
    ``_remote_then_local`` as the final local fallback when the remote path fails twice. On error
    returns ``{ok: False, error}`` so one bad re-run never poisons the pool or aborts the others.

    Retries up to ``_LOCAL_RETRY_ATTEMPTS - 1`` times, with exponential backoff, before giving up:
    goal2020 opt 361/362/364/372/377/379/380/424 all lost a top-N rank to a transient failure (a
    leaked worker slot, a mid-restart 503, or here, a bare ``sqlite3.OperationalError('disk I/O
    error')`` writing the trial's own ``persist_trading_db`` file under concurrent disk load) —
    none of them a real defect in the genome. A flat single retry (5s) turned out not to be enough
    for the disk I/O case specifically when the contention is sustained rather than a one-off blip
    (opt 379/380 re-hit it on the retry too); the doubling schedule gives sustained contention
    more room to clear, and opt 424 (2026-09-02, two concurrent GA grids on the same box) widened
    the budget further still — see ``_LOCAL_RETRY_ATTEMPTS``. Mirrors ``_remote_then_local``'s
    retry-before-giving-up shape one layer in.

    ``ctl`` is the worker's per-job cancellation block. It is accepted here because
    ``worker_server._submit_job`` appends one to EVERY pooled call — without this parameter
    /submit-trial-full would raise a TypeError on arity the moment cancellation shipped.
    """
    import time
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from app.services.backtest.backtest_account import assert_fill_rebase_enabled
    assert_fill_rebase_enabled()      # the measurement hook is never legitimate in a persisted re-run
    last_exc: Optional[Exception] = None
    for attempt in range(_LOCAL_RETRY_ATTEMPTS):
        try:
            # HEARTBEAT + CANCEL, exactly like _trial_worker: the engine's throttled progress_cb
            # publishes ``bars`` on the control block, which /job-status reports. Without it a
            # remote persist re-run showed bars == 0 for its whole life and the master's
            # worker_client watchdog cancelled any run past _NEVER_STARTED_GRACE (420 s) as
            # "accepted but never started" -- a false stall on every long TOP-N re-run. A fresh
            # callback per attempt (its throttle state is per call). ``None`` for no ctl keeps the
            # old call byte-identical.
            _cb = _cancel_progress_cb(ctl)
            return {"ok": True,
                    "results": (run_daily_backtest(config) if _cb is None
                                else run_daily_backtest(config, progress_cb=_cb))}
        except TrialCancelled:
            # The master abandoned this re-run: not a defect, and retrying (with backoff) would
            # only hold the slot for a result nobody collects.
            return {"ok": False, "error": "cancelled", "cancelled": True, "retryable": True,
                    "fatal": False}
        except Exception as e:  # noqa: BLE001 — surface as a failed re-run, keep the others going
            last_exc = e
            if attempt < _LOCAL_RETRY_ATTEMPTS - 1:
                time.sleep(_LOCAL_RETRY_BACKOFF_S * (2 ** attempt))
        finally:
            # Per ATTEMPT, not per call: a retry re-runs the whole backtest, so a release
            # sited outside the loop would let a re-run that failed five times hold five
            # trials' worth of option overlay. This is also the most memory-expensive trial a
            # worker runs — it is the one that builds the full results blob.
            _release_option_overlays()
    return {"ok": False, "error": repr(last_exc)}


def _resolve_workers(db: Any, worker_ids: Optional[list]) -> list:
    """Resolve selected worker ids -> plain dicts ``{id,name,url,password}`` for the dispatchers.

    Only enabled, non-local workers are eligible (the local machine is always a worker via the
    pool). Returns [] when nothing is selected -> the handler keeps the local-only path. Plain
    dicts (not ORM rows) so they can cross into the dispatcher threads without a session.
    """
    if not worker_ids:
        return []
    from app.models import Worker
    rows = (db.query(Worker)
            .filter(Worker.id.in_(list(worker_ids)),
                    Worker.is_local == False,  # noqa: E712
                    Worker.is_enabled == True)  # noqa: E712
            .all())
    return [{"id": w.id, "name": w.name, "url": w.url, "password": w.password} for w in rows]


def _dispatch_engages(parallel: int, has_workers: bool) -> bool:
    """True when the pooled/distributed machinery (local process pool and/or
    ``DistributedEvaluator``) should engage at all -- i.e. there is real concurrency to manage:
    more than one local slot, or at least one remote worker (even with 0 or 1 local slots, the
    remote-only / mostly-remote case). False means "just run generations sequentially in this
    process," the pre-existing behaviour for parallel<=1 with no workers configured.
    """
    return parallel > 1 or has_workers


def _resolve_parallel_individuals(ga: Dict[str, Any]) -> int:
    """Local trial-slot count from ``ga['parallelIndividuals']``, defaulting to 1 when the key is
    missing/None -- but NOT when it is explicitly 0 (a remote-only run: no local slots at all).
    ``ga.get("parallelIndividuals", 1) or 1`` looked equivalent but isn't: 0 is falsy in Python,
    so an explicit 0 was silently promoted to 1, indistinguishable from the key being absent.
    """
    raw = ga.get("parallelIndividuals")
    return 1 if raw is None else int(raw)


def split_expert_cfg(expert_cfg: Optional[Dict[str, Any]]):
    """``ga["expert_params"]`` -> ``(model_cfg, screener_cfg, schedule_cfg)``: the ``screener:``/``schedule:``
    entries are routed to their own namespace (prefix stripped), the rest is the model space. Shared by the
    handler and the launcher's seed check so both see the same gene space."""
    model_cfg = None
    screener_cfg = None
    schedule_cfg = None
    if expert_cfg:
        model_cfg = {k: v for k, v in expert_cfg.items()
                     if not k.startswith("screener:") and not k.startswith("schedule:")}
        screener_cfg = {
            k[len("screener:"):]: v
            for k, v in expert_cfg.items()
            if k.startswith("screener:")
        } or None
        schedule_cfg = {
            k[len("schedule:"):]: v
            for k, v in expert_cfg.items()
            if k.startswith("schedule:")
        } or None
    return model_cfg, screener_cfg, schedule_cfg


def job_param_space(strategy, expert_cfg: Optional[Dict[str, Any]], bypass: bool) -> Dict[str, Any]:
    """The joint GA gene space a job searches (what the handler stores as ``parameter_ranges``)."""
    model_cfg, screener_cfg, schedule_cfg = split_expert_cfg(expert_cfg)
    return collect_param_space(strategy, expert_cfg=model_cfg, bypass=bypass,
                               screener_cfg=screener_cfg, schedule_cfg=schedule_cfg)


def _resolve_lattice_anchor(ga: Dict[str, Any]) -> str:
    """The GA step-lattice anchor a job runs under (``genetic.LATTICE_ANCHORS``).

    OPTIONAL key, and its absence means ``"zero"`` -- deliberately: every job persisted before the
    key existed (the running stage-1 grid, every equity grid, every row a TOP-N re-run replays)
    was searched on the zero-anchored lattice, and must keep decoding its genomes the same way.
    A present-but-unknown value is refused, never mapped to a default.
    """
    from app.services.genetic import LATTICE_ANCHORS

    if "latticeAnchor" not in ga:
        return "zero"
    anchor = ga["latticeAnchor"]
    if anchor not in LATTICE_ANCHORS:
        raise ValueError(f"optimization_config.latticeAnchor must be one of {LATTICE_ANCHORS}, "
                         f"got {anchor!r}")
    return anchor


def _resolve_early_stop_min_rel(ga: Dict[str, Any]) -> Optional[float]:
    """The early-stopping minimum RELATIVE improvement a job runs under (``genetic.
    early_stop_counts``), or None for the legacy rule (any strict improvement resets patience).

    OPTIONAL key, and absent (or explicitly None) means the legacy rule -- every job persisted
    before the key existed must stop exactly as it always did. A present value outside (0, 1)
    (0 included: omit the key for the legacy rule), NaN, a bool or a non-number is REFUSED
    (ValueError), never mapped to a default.
    """
    from app.services.genetic import EARLY_STOP_MIN_REL_KEY, validate_early_stop_min_rel

    return validate_early_stop_min_rel(ga.get(EARLY_STOP_MIN_REL_KEY))


from app.services.job_fatal import JOB_FATAL_ERROR_TYPES, job_fatal  # noqa: E402,F401  (ONE set)
from ba2_providers.screener.universe_superset import RULE_ID as _SUPERSET_RULE_ID  # noqa: E402


def _analysis_failures_field(results: Dict[str, Any]) -> Dict[str, Any]:
    """``{"af": {"passes": n, "failed": m}}`` for a trial that made analysis passes (a few ints), so the
    job-level summary can aggregate them. Same shape idea as ``dt_missing``."""
    af = (results or {}).get("analysis_failures")
    if af and af.get("passes"):
        out = {"passes": int(af["passes"]), "failed": int(af["failed"])}
        if af.get("estimates_unavailable"):
            out["eu"] = int(af["estimates_unavailable"])    # failed for want of an estimate, not in "failed"
        return {"af": out}
    return {}


def _entry_gate_field(results: Dict[str, Any]) -> Dict[str, Any]:
    """``{"eg": {rule: {"n", "met", "b", "order"}}}`` -- the per-trial entry-gate counts
    (``results["entry_gate_record"]``, see ``entry_gate_bt``), or ``{}`` when the run recorded none.
    Summed over a job's trials by ``tools/report_entry_gates.py``."""
    eg = (results or {}).get("entry_gate_record")
    return {"eg": eg} if eg else {}


def _screener_gate_field(results: Dict[str, Any]) -> Dict[str, Any]:
    """``{"sg": {"no_price": n, "outside": m, "symbols": k}}`` for a trial whose screener gate dropped candidates for want of a
    price (``results["screener_gate"]``), so the persisted per-trial rows and the job-level summary show it (silent otherwise)."""
    sg = (results or {}).get("screener_gate") or {}
    np_, out = int(sg.get("no_price_candidate_decisions") or 0), int(sg.get("outside_preload_candidate_decisions") or 0)
    if np_ or out:
        return {"sg": {"no_price": np_, "outside": out, "symbols": int(sg.get("no_price_symbol_count") or 0)}}
    return {}


def summarise_screener_gate(opt_name: str, all_results: list) -> Optional[Dict[str, Any]]:
    """ONE job-level WARNING aggregating the screener gate's no-price counts over the trials (returned, and each trial's ``sg`` is
    persisted in ``all_results``)."""
    rows = [(r["sg"], r.get("key")) for r in all_results if isinstance(r, dict) and r.get("sg")]
    if not rows:
        return None
    agg = {"trials": len(rows), "no_price": sum(x["no_price"] for x, _ in rows), "outside": sum(x["outside"] for x, _ in rows),
           "max_symbols": max(x["symbols"] for x, _ in rows)}
    logger.warning(f"[{opt_name}] screener gate: candidates without a price in {agg['trials']} trial(s): "
                   f"{agg['no_price']} loaded-but-unpriced decisions (up to {agg['max_symbols']} symbols in one trial), "
                   f"{agg['outside']} outside the preloaded set (see each trial's 'sg' in all_results)")
    return agg


def summarise_analysis_failures(opt_name: str, all_results: list) -> Optional[Dict[str, Any]]:
    """ONE job-level line aggregating the per-trial analysis-failure counts (below the refusal
    threshold they would otherwise be visible only inside each trial's results). Returns the aggregate."""
    rows = [(r["af"], r.get("key")) for r in all_results if isinstance(r, dict) and r.get("af")]
    if not rows:
        return None
    passes = sum(a["passes"] for a, _ in rows)
    failed = sum(a["failed"] for a, _ in rows)
    worst_af, worst_key = max(rows, key=lambda x: x[0]["failed"] / max(x[0]["passes"], 1))
    agg = {"trials": len(rows), "passes": passes, "failed": failed,
           "worst_share": round(worst_af["failed"] / max(worst_af["passes"], 1), 4), "worst_trial": worst_key}
    eu = sum(a.get("eu", 0) for a, _ in rows)
    if eu:
        agg["estimates_unavailable"] = eu
    line = (f"[{opt_name}] analysis passes over {len(rows)} trial(s): {passes} total, {failed} failed "
            f"({(failed / passes if passes else 0):.2%}); worst trial {agg['worst_share']:.2%} (key {worst_key})"
            + (f"; {eu} more failed for want of an estimate ({eu / passes:.2%})" if eu and passes else ""))
    (logger.warning if failed else logger.info)(line)
    return agg


class _TrialErrorTally:
    """Per-generation record of trials that FAILED (raised, or reported ``ok: False``).

    A failed trial is still scored as a failure (ZERO_TRADE_SENTINEL) -- that is unchanged -- but
    it is never silent: ``record`` logs each one at ERROR with the genome key/params, where it
    ran, the exception type, message and traceback; ``summary`` is the one line the generation
    summary carries (count + types), so a defect that hits many trials reads as a defect and not
    as a poor population.
    """

    def __init__(self) -> None:
        self.n = 0
        self.types: Dict[str, int] = {}

    def record(self, out: Dict[str, Any], key: Any, flat: Dict[str, Any], gen: Optional[int] = None,
               n_gens: Optional[int] = None) -> None:
        self.n += 1
        etype = str(out.get("error_type") or "error")
        self.types[etype] = self.types.get(etype, 0) + 1
        where = f"gen {gen + 1}/{n_gens} " if gen is not None and n_gens else ""
        mem = out.get("mem")
        logger.error(
            f"TRIAL ERROR {where}[{etype}] on {out.get('origin') or 'unknown origin'}: "
            f"{out.get('error') or 'no error text'} | key {key} | params "
            f"{_json.dumps(flat, default=str, sort_keys=True)[:400]}"
            + (f" | worker mem: {mem}" if mem else "")
            + (f"\n{out['traceback']}" if out.get("traceback") else ""))

    def summary(self, total: int) -> str:
        if not self.n:
            return f"0 trial error(s) of {total}"
        kinds = ", ".join(f"{t} x{c}" for t, c in sorted(self.types.items()))
        return f"{self.n} of {total} trial(s) FAILED ({kinds})"


def _abort_on_fatal_trial(out: Dict[str, Any], fatal: Dict[str, Any], key: Any, flat: Dict[str, Any]) -> None:
    """The master's rule for a FAILED trial result: if it is job-fatal (the worker's ``fatal`` flag, or
    its ``error_type`` in ``JOB_FATAL_ERROR_TYPES``), record the reason (naming the trial that tripped it)
    and raise ``_FatalTrialError``: no further trial is dispatched, the caller marks the job failed.
    Anything else returns and the trial is scored at the sentinel as before."""
    if not (out.get("fatal") or job_fatal(out.get("error_type") or "")):
        return
    if fatal["msg"] is None:
        fatal["msg"] = (f"{out['error']}  [job-fatal {out.get('error_type') or 'error'}; tripped by trial "
                        f"key {key}, params {_json.dumps(flat, default=str, sort_keys=True)[:300]}]")
        out["error"] = fatal["msg"]
    raise _FatalTrialError(fatal["msg"])


class _FatalTrialError(RuntimeError):
    """A trial failed for a reason that will affect EVERY remaining trial (incomplete prewarm,
    missing OHLCV cache). Raised out of the fitness batch to stop the search immediately rather
    than spending the full generation budget producing a result nobody should trust."""


def mode_anchor_index(strategy) -> Dict[str, Any]:
    """``{leaf id: (mode_choices, authored anchor value)}`` for every mode leaf of a strategy.

    Built ONCE per run from the TEMPLATE (the anchor is the template's authored ``value``, i.e.
    the FieldSpec's declared anchor for a market-condition leaf), so the per-trial work is a dict
    lookup. Empty for every run with no mode genes -- which is every run that existed before the
    market-condition profiles, and what keeps their trial keys bit-identical.

    REFUSES a template in which a mode leaf is the BASE of another leaf's ``value_offset_from``.
    Such a base is read for its decoded gene even when its own mode is ``off`` and the leaf is
    dropped (``_apply_to_tree._resolved`` resolves from the gene map, deliberately, so a
    toggled-off base still anchors its dependant), so that inactive threshold is NOT an inactive
    dimension: canonicalising it to the anchor would fold two genuinely different phenotypes onto
    one key and hand the second one the first one's fitness. The template is the wrong place for
    that dependency -- a gate the optimizer can switch off cannot also be somebody's ruler -- so
    this raises at index build, once per run, naming both leaves.
    """
    out: Dict[str, Any] = {}
    offset_bases: Dict[str, list] = {}

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        cid = node.get("id")
        base = node.get("value_offset_from") or node.get("valueOffsetFrom")
        if base:
            offset_bases.setdefault(str(base), []).append(str(cid or "<unnamed>"))
        if cid and (node.get("mode_optimize") or node.get("modeOptimize")):
            choices = node.get("mode_choices") or node.get("modeChoices")
            out[str(cid)] = (list(choices or []), node.get("value"))
        for v in node.values():
            walk(v)

    for attr in ("entry_rules", "exit_rules"):
        walk(getattr(strategy, attr, None))
    clash = sorted(cid for cid in out if cid in offset_bases)
    if clash:
        detail = "; ".join(f"{cid!r} is the offset base of {sorted(set(offset_bases[cid]))!r}"
                           for cid in clash)
        raise ValueError(
            f"mode leaf/leaves used as a value_offset_from base: {detail}. A leaf the optimizer "
            f"can switch off cannot also be another leaf's ruler: the dependant reads the base's "
            f"decoded threshold even when the base is dropped, so that threshold stays live and "
            f"must not be canonicalised away for deduplication. Give the dependant an absolute "
            f"range, or anchor it on a leaf without a mode gene.")
    return out


def market_members_for_space(strategy, space: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The market-profile member map, computed ONLY when the job's space searches ``market:profile`` (every older job
    skips it and keeps its memo keys untouched)."""
    return market_profile_members(strategy) if "market:profile" in space else None


def canonical_trial_params(anchors: Dict[str, Any], decoded_flat: Dict[str, Any],
                           market_members: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The genome AS A PHENOTYPE: an inactive threshold is replaced by its authored anchor.

    A leaf whose mode decoded to ``off`` is REMOVED from the tree, so its ``cond:<id>:value`` gene
    describes nothing -- it is an inactive dimension. Two genomes that differ only there produce
    the identical backtest, and hashing them apart costs a full trial each time the GA wanders
    along that axis (design section 5: "canonicalize disabled thresholds to the declared anchor
    for phenotype comparison/deduplication in this profile").

    This affects the MEMO KEY ONLY. The raw genome is persisted untouched as provenance, and the
    config the trial actually runs is built from the raw decode -- so nothing about the result
    changes, only how often an identical result is recomputed.

    Returns ``decoded_flat`` ITSELF when nothing needs rewriting, which is the whole guard for
    older jobs: no mode leaves, no copy, no change of key.
    """
    # goal2027 2.1: genes dead under the genome's sizing mode (identity when there is no sizing gene).
    from app.services.strategy_param_space import neutralise_sizing_genes
    decoded_flat = neutralise_sizing_genes(decoded_flat)
    # goal2027 2.8: DS factor genes of an off section / dead detail (identity without the dsfw genes).
    from app.services.strategy_param_space import neutralise_ds_factor_genes
    decoded_flat = neutralise_ds_factor_genes(decoded_flat)
    # goal2027 2.2: whatever belongs to an unselected market profile (identity without market:profile).
    from app.services.strategy_param_space import neutralise_market_profile_genes
    decoded_flat = neutralise_market_profile_genes(decoded_flat, market_members)
    # --market-exit rsi|spy: the genes of a rule toggled off (identity without such a rule).
    from app.services.strategy_param_space import neutralise_independent_exit_genes
    decoded_flat = neutralise_independent_exit_genes(decoded_flat)
    # CSP roll (design 2026-12-15): the genes of roll rules the roll_mode does not select (identity without it).
    from app.services.strategy_param_space import neutralise_csp_roll_genes
    decoded_flat = neutralise_csp_roll_genes(decoded_flat)
    if not anchors:
        return decoded_flat
    from app.services.strategy_param_space import mode_token
    from ba2_common.core.rule_models import MODE_OFF

    out: Optional[Dict[str, Any]] = None
    for cid, (choices, anchor) in anchors.items():
        mode_key, value_key = f"cond:{cid}:mode", f"cond:{cid}:value"
        field_key = f"cond:{cid}:field"
        if mode_key not in decoded_flat:
            continue
        if mode_token(decoded_flat[mode_key], choices, cid) != MODE_OFF:
            continue
        # An off leaf is removed: its field gene (the pullback RSI period) is inert too. Dropped from
        # the memo key (never from the config the trial runs), so every period shares one key.
        if field_key in decoded_flat:
            if out is None:
                out = dict(decoded_flat)
            del out[field_key]
        if value_key not in decoded_flat or anchor is None:
            continue
        if decoded_flat[value_key] == anchor:
            continue
        if out is None:
            out = dict(decoded_flat)
        out[value_key] = anchor
    return decoded_flat if out is None else out


def _market_condition_pins(backtest_cfg: Dict[str, Any]) -> List[Tuple[str, str]]:
    """``(profile, digest)`` for every profile this run pins a snapshot for, in config order.

    One reader of the run config for every consumer here (master prepare, worker pre-flight,
    trial config), so the plural and legacy-singular shapes are decoded in exactly one place
    (``seam_wiring.market_condition_pins``).

    A profile with NO digest raises rather than being filtered out. ``_prepare_master_market_
    conditions`` already fails the job for that case and runs first, so this is unreachable
    today -- which is exactly why it must not be a silent filter: a reordering of those two calls
    would otherwise hand the evaluator a SHORT manifest list, every worker would pass pre-flight,
    and every trial would die on the worker instead of the job dying here."""
    from app.services.backtest.seam_wiring import market_condition_pins

    profiles, manifests = market_condition_pins(backtest_cfg, required=False)
    unpinned = [p for p in profiles if not manifests.get(p)]
    if unpinned:
        raise ValueError(f"market-condition profile(s) {unpinned!r} are on but this run pins no "
                         f"manifest for them; the job should have been failed before dispatch")
    return [(p, manifests[p]) for p in profiles]


def _prepare_master_market_conditions(opt_id: int, db: Any,
                                      backtest_cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Verify + map this run's pinned market-condition snapshot ON THE MASTER, once.

    Returns None when there is nothing to do or the snapshot is good; a ``_fail`` result (the job
    is over) when it cannot be served here.

    WHY THE MASTER. It is also a worker: it runs trials in its own process pool and its own
    in-process re-runs, and only REMOTE workers were made to verify and map the pinned snapshot.
    That made the runbook's warm step a correctness requirement -- forget it and the first local
    trial either rebuilds the mapping under itself (every pool child racing for one key) or reads
    an object nobody hashed. Doing it here makes the warm step an OPTIMISATION: run beforehand it
    costs seconds ("opened"), skipped it costs one build instead of a wrong run.

    WHY A FAILED VERIFICATION FAILS THE JOB. Every trial would score against a snapshot that does
    not hash to its manifest. A search whose feature inputs cannot be proven is not a search, and
    it must not quietly become a population of zero-trade genomes.
    """
    from app.services.backtest.seam_wiring import market_condition_pins

    profiles, manifests = market_condition_pins(backtest_cfg, required=False)
    if not profiles:
        return None
    # A PROFILE WITHOUT A DIGEST FAILS HERE, not once per trial. Before Task 10 this was
    # unreachable (one profile, one digest); now a run can pin two profiles and warm one, and
    # filtering the unpinned one out would let the master prepare and every worker pre-flight
    # report success and then have EVERY trial die inside the seam on the worker. The whole
    # point of preparing on the master is that the job fails before dispatch.
    unpinned = [p for p in profiles if not manifests.get(p)]
    if unpinned:
        return _fail(opt_id, db,
                     f"market-condition profile(s) {unpinned!r} are on but this run pins no "
                     f"manifest for them. An optimization prepares one snapshot PER PROFILE "
                     f"(tools/warm_market_conditions.py plan/build/verify/prepare-host) and "
                     f"carries every digest into every trial; without one, every trial would be "
                     f"refused on the worker rather than the job refused here.")
    pinned = [(p, manifests[p]) for p in profiles]
    from ba2_common.config import CACHE_FOLDER
    from ba2_common.core.market_condition_reader import prepare_host

    # ONE SNAPSHOT PER PROFILE (Task 10): a manifest names the single profile it was warmed for,
    # so a two-profile run has two of them and BOTH have to be servable here before dispatch.
    for profile, digest in pinned:
        logger.warning(f"strategy_optimization {opt_id}: preparing market-condition manifest "
                       f"{digest} ({profile}) on the master before dispatch")
        try:
            report = prepare_host(CACHE_FOLDER, digest, profile,
                                  log=lambda m: logger.warning(f"market-conditions: {m}"))
        except Exception as e:  # noqa: BLE001 -- reported as a failed job, never as a bad run
            return _fail(opt_id, db, f"market-condition manifest {digest} ({profile}) could not "
                                     f"be prepared on the master: {e!r}")
        if not report.ok:
            return _fail(opt_id, db,
                         f"market-condition manifest {digest} ({profile}) FAILED verification on "
                         f"the master: {report.errors}. Every trial of this run would read a "
                         f"snapshot that does not hash to its manifest; re-sync the "
                         f"market_conditions bucket and re-launch.")
        logger.warning(
            f"strategy_optimization {opt_id}: market-condition snapshot ready on the master "
            f"({profile}: {report.objects_checked} object(s) verified, {report.symbols} symbol(s) "
            f"mapped, {'built' if report.built else 'already warm'}, {report.elapsed_s:.1f}s)")
    return None


#: Prefix of the error_message written when a search ends with ZERO MEASURED trials (every trial
#: either crashed or was abandoned as stalled). ``tools/run_options_matrix.py`` reads this prefix and
#: CONTINUES to the next job instead of stopping the campaign: the 2026-09-20 abort showed that
#: killing the whole matrix over one job costs far more than the job is worth, and a stall-only
#: search has no result worth protecting. The row stays `failed` (never `completed`) so it is
#: visible and re-runnable, and its checkpoint is PRESERVED rather than cleared. Keep the literal in
#: sync with tools/run_options_matrix.py -- test_no_measurement_policy pins the two together.
NO_MEASUREMENT_MARKER = "no measured trials"
#: The FAILURE KIND that distinguishes "the search measured nothing" from a real failure. It rides
#: ALONGSIDE the ordinary ``status="failed"`` contract instead of replacing it (2026-09-21 recheck,
#: H3): the task queue, the UI and polling clients all already treat `failed` as failure, and
#: inventing a second success-like status meant the main queue marked an all-stalled optimization
#: COMPLETED (progress 100%, no error) while its row said failed -- two contradictory outcomes for
#: one job, and `optimize-batch` could walk into its success/export path.
NO_MEASUREMENT_KIND = "no_measurements"


def _count_measured(all_results: list) -> int:
    """How many records came from a REAL backtest run.

    Derived from the records rather than counted alongside them: there is more than one append site
    (the local-trial path and the dispatcher's result path), so a hand-maintained counter drifts --
    the first cut of this fix produced "11 record(s), 0 measured" and an UnboundLocalError in the
    path that never incremented it.

    Uses the SAME predicate as the Top-N ranking (2026-09-21 recheck, H2). Counting on `status`
    alone disagreed with ranking on old-format records, which carry the sentinel and no status.
    """
    from app.services.strategy_fitness import is_measured_result
    return sum(1 for r in (all_results or []) if is_measured_result(r))


def _final_status(all_results: list) -> str:
    """End-of-search outcome: ``'completed'`` | ``'no_measurements'`` | ``'failed'``.

    ``all_results`` is NOT the test: a stalled record lands there too, and treating a non-empty
    list as evidence of success marked an all-stalled search ``completed``, cleared its checkpoint
    and let Top-N export a "winner" that never ran (2026-09-21 review, G2).
    """
    if _count_measured(all_results) > 0:
        return "completed"
    return "no_measurements" if all_results else "failed"


class TaskStopRequested(InterruptedError):
    """The task row was paused or cancelled while this handler ran (``reason`` says which)."""

    def __init__(self, reason: str):
        super().__init__(f"task {reason}")
        self.reason = reason


def _raise_if_stop_requested(tq: Any, task_id: str) -> None:
    """The ONE stop check of a run: raises TaskStopRequested on pause OR cancel.

    ``tq.is_task_paused`` alone sees PAUSED only, so a cancelled run used to go on to the end and
    then be recorded as completed."""
    reason = tq.stop_reason(task_id)
    if reason:
        raise TaskStopRequested(reason)


def _fail(opt_id: int, db: Any, msg: str) -> Dict[str, Any]:
    """Mark the StrategyOptimization row failed + return the failure dict."""
    logger.error(f"strategy_optimization {opt_id} failed: {msg}")
    row = db.query(StrategyOptimization).filter(StrategyOptimization.id == opt_id).first()
    if row:
        row.status = "failed"
        row.error_message = msg[:1000]
        row.completed_at = datetime.now()
        db.commit()
        push_optimization(row, db)
    return {"status": "failed", "error": msg}


def handle_strategy_optimization(task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run the joint genetic optimization for one StrategyOptimization row."""
    if not DEAP_AVAILABLE:
        return {"status": "failed", "error": "DEAP not available"}
    opt_id = payload.get("optimization_id")
    if not opt_id:
        return {"status": "failed", "error": "optimization_id is required"}

    db = SessionLocal()
    run_token = None
    paused = False
    from app.services import optimization_resume as _resume
    try:
        opt = db.query(StrategyOptimization).filter(
            StrategyOptimization.id == opt_id
        ).first()
        if not opt:
            return {"status": "failed", "error": f"StrategyOptimization {opt_id} not found"}
        # WHO runs this row (host, pid, process start, code versions), BEFORE the row is touched:
        # the evidence a later start needs to prove this runner dead before it resumes the job.
        # The launcher registered this same process when it created the row (the token is kept);
        # a row owned by ANOTHER process is refused here and left exactly as it is.
        # ``resume_of``: the interrupted row this one continues (optimize --resume-interrupted).
        resume_of = payload.get("resume_of")
        resume_of = int(resume_of) if resume_of is not None else None
        try:
            run_token = _resume.register_runner(db, opt_id, resumed_from_id=resume_of)
        except _resume.ResumeRefused as e:
            db.rollback()
            logger.error(f"strategy_optimization {opt_id} NOT started: {e}")
            return {"status": "failed", "error": str(e)}
        opt.status = "running"
        opt.started_at = datetime.now()
        db.commit()
        if resume_of is not None:
            # Both code versions, durably on THIS row (a resume across a code change is allowed
            # only by BA2_RESUME_ACROSS_CODE_CHANGE=1; this is where it stays visible).
            _was = _resume.runner_of(db, resume_of)
            opt.optimization_config = {**(opt.optimization_config or {}), "resumedFrom": {
                "optimization_id": resume_of,
                "code_versions_before": _was.code_versions if _was is not None else None,
                "code_versions_now": _resume.runner_of(db, opt_id).code_versions}}
            db.commit()

        strategy = db.query(StrategyModel).filter(
            StrategyModel.id == opt.strategy_id
        ).first()
        if not strategy:
            return _fail(opt_id, db, f"Strategy {opt.strategy_id} not found")

        # --- Fail-early config validation (no-defaults rule) ---
        ga = opt.optimization_config or {}
        for key in REQUIRED_GA_KEYS:
            if key not in ga:
                return _fail(opt_id, db, f"optimization_config.{key} is required")
        if not opt.fitness_metric:
            return _fail(opt_id, db, "fitness_metric is required")

        backtest_cfg = ga.get("backtest")
        if not backtest_cfg:
            return _fail(
                opt_id,
                db,
                "optimization_config.backtest is required "
                "(engine/datasets/date-range/initial_capital/...)",
            )
        # An OPTION optimization on an OHLCV history other than fmp refuses NOW, before any trial (the per-trial
        # check in _build_daily_trial_config stays as the backstop for option genes decoded later). A UI/API job
        # that carries the alpaca stamp but names an option strategy / options cache fails here, not mid-GA.
        from app.services.backtest.daily_backtest_handler import strategy_uses_options as _uses_options
        from app.services.backtest.history_source import (
            OptionHistorySourceUnsupported, refuse_option_job_on_unsupported_source as _refuse_option_source)
        try:
            _refuse_option_source(
                {OHLCV_HISTORY_SOURCE_KEY: resolve_job_history_source(backtest_cfg)},
                uses_options=bool(backtest_cfg.get("options_cache_db")) or _uses_options(
                    {"exit_rules": strategy.exit_rules, "entry_rules": strategy.entry_rules,
                     "entry_action": backtest_cfg.get("entry_action")}),
                where="handle_strategy_optimization")
        except (OptionHistorySourceUnsupported, ValueError) as e:  # ValueError: UnknownHistorySource
            return _fail(opt_id, db, str(e))
        expert_cfg = ga.get("expert_params")  # may be None (expert frozen)
        from app.services.backtest.backtest_account import FillRebaseDisabled, assert_fill_rebase_enabled
        try:
            assert_fill_rebase_enabled()     # the GA master refuses to start with the hook on
        except FillRebaseDisabled as e:
            return _fail(opt_id, db, str(e))
        try:
            lattice_anchor = _resolve_lattice_anchor(ga)
            early_stop_min_rel = _resolve_early_stop_min_rel(ga)
        except ValueError as e:
            return _fail(opt_id, db, str(e))

        # SCREENER + SCHEDULE genes share the expert_params dict (the launcher merges them in
        # pre-namespaced with ``screener:``/``schedule:``). Split them out so they route to their
        # own namespace instead of being mis-prefixed as ``model:screener:*``/``model:schedule:*``
        # by _collect_expert: the model space gets the remaining keys, and a screener_cfg/
        # schedule_cfg (prefix stripped back to the bare name) is passed alongside so
        # collect_param_space emits the ``screener:<setting>``/``schedule:<day>`` genes.
        model_cfg, screener_cfg, schedule_cfg = split_expert_cfg(expert_cfg)

        # DECISION-TIME gene (schedule:time): validated here, where the run's execution interval
        # is known, in addition to the launcher's check -- a hand-written config that bypassed the
        # launcher must not reach the GA with a time the engine cannot honour.
        for _tkey in ("time", "entry_time", "manage_time"):      # entry/manage: goal2027 2.4 split genes
            _time_spec = (schedule_cfg or {}).get(_tkey)
            if _time_spec and _time_spec.get("optimize"):
                try:
                    _validated = validate_decision_times(
                        _time_spec["choices"], backtest_cfg.get("execution_interval", "1d"))
                except ValueError as e:
                    return _fail(opt_id, db, f"schedule:{_tkey} gene: {e}")
                if list(_time_spec["choices"]) != _validated:
                    return _fail(opt_id, db, f"schedule:{_tkey} choices must be sorted ascending, got "
                                             f"{list(_time_spec['choices'])!r}")

        # BYPASS expert (piece 1c): if the backtest's expert declares ``bypasses_classic_rm``
        # (e.g. FactorRanker) the search space must EXCLUDE tp/sl/cond:*/exit:* and search
        # ONLY the expert's own params (model:*). Detected from the backtest_cfg experts here so
        # the same flag drives both the param space and the per-trial config.
        bypass_expert = _is_bypass_expert(backtest_cfg)

        # --- Build the joint param space (Task 1) ---
        try:
            param_space = job_param_space(strategy, expert_cfg, bypass_expert)
        except ValueError as e:
            return _fail(opt_id, db, str(e))
        opt.parameter_ranges = param_space
        db.commit()
        # The job's identity (config incl. window and data digests, metric, gene space, rules):
        # written into every checkpoint, and a checkpoint is only resumed under the same one.
        job_identity = _resume.job_identity_hash(
            ga, opt.fitness_metric, opt.optimization_type or "genetic", param_space,
            strategy.entry_rules, strategy.exit_rules)

        # Detach the Strategy into a session-free snapshot BEFORE the (possibly parallel) trial
        # loop. The fitness threads call decode_params(strategy, ...) concurrently, but the
        # shared SQLAlchemy session + its SQLite connection are NOT thread-safe: a db.commit() in
        # ga_callback expires this instance, and a concurrent attribute reload over the shared
        # connection raises "(sqlite3.InterfaceError) bad parameter or other API misuse". refresh()
        # materialises every mapped column into the instance, expunge() detaches it so the threads
        # read pure in-memory state with no further DB access. (decode_params only reads scalar
        # columns — no relationships — so a detached snapshot is sufficient.)
        db.refresh(strategy)
        db.expunge(strategy)
        # Phenotype canonicalisation for the trial memo (design section 5). Read from the
        # template ONCE; ``{}`` for every strategy without mode genes, and then
        # ``canonical_trial_params`` is the identity function and the keys are today's.
        mode_anchors = mode_anchor_index(strategy)
        market_members = market_members_for_space(strategy, param_space)   # goal2027 2.2: None unless market:profile is searched

        # --- DETERMINISM: seed both RNGs (Task 4 / determinism_rule) ---
        seed = int(ga["seed"])
        random.seed(seed)
        np.random.seed(seed & 0xFFFFFFFF)

        # --- HOIST the param-independent pass out of the trial loop (lever 2) ---
        hoisted = _build_hoisted_state(backtest_cfg)

        memo = TrialMemo()
        all_results: list = []
        last_gen_full_results: Dict[str, Any] = {}
        best = {"fitness": None, "params": None}
        fatal = {"msg": None}  # first FATAL trial error (e.g. OHLCV cache miss) -> abort loudly

        tq = get_task_queue()

        def _persist_live(pct=None) -> None:
            """Push the live ``best`` + full ``all_results`` to the optimization ROW after
            EACH individual, so the running-optimizations API (and the UI top-individuals
            table / Evaluated count) updates WITHIN a generation — not only at generation
            boundaries (``ga_callback``). Best-effort: a transient DB hiccup must never crash
            the optimization, so failures are swallowed (the next call reconciles)."""
            try:
                row = db.query(StrategyOptimization).filter(
                    StrategyOptimization.id == opt_id
                ).first()
                if row is None:
                    return
                if pct is not None:
                    row.progress = pct
                if best["fitness"] is not None:
                    row.best_fitness = best["fitness"]
                    row.best_params = best["params"]
                row.all_results = list(all_results)  # new list obj -> JSON change detected
                db.commit()
            except Exception as e:  # noqa: BLE001 — live UI refresh is non-critical
                db.rollback()
                logger.debug(f"live opt persist skipped: {e}")

        def fitness_function(decoded_flat: Dict[str, Any]) -> float:
            _raise_if_stop_requested(tq, task_id)
            decoded = decode_params(strategy, decoded_flat)
            key = trial_key(
                {
                    "engine": backtest_cfg.get("engine"),
                    "model_id": backtest_cfg.get("model_id"),
                    "pred_dataset_id": backtest_cfg.get("prediction_dataset_id"),
                    "exec_dataset_id": backtest_cfg.get("execution_dataset_id"),
                    "start": str(backtest_cfg.get("start_date")),
                    "end": str(backtest_cfg.get("end_date")),
                    "seed": backtest_cfg.get("seed"),
                    "params": canonical_trial_params(mode_anchors, decoded_flat, market_members),
                }
            )
            cached = memo.get(key)
            if cached is not None:
                return cached
            results = _run_trial_backtest(backtest_cfg, hoisted, decoded)
            fit = compute_fitness(opt.fitness_metric, results)
            memo.put(key, fit)
            all_results.append(
                {
                    "params": decoded_flat,
                    "fitness": fit,
                    "key": key,
                    "trades": results.get("total_trades") if results else 0,
                    # Same two views as the pooled/remote path (compute_fitness recorded them
                    # onto `results`), so an in-process run is not the odd one out.
                    "fitness_raw": (results or {}).get("fitness_raw"),
                    "robustness": (results or {}).get("robustness"),
                    "total_return": (results or {}).get("total_return"),
                    "max_drawdown": (results or {}).get("max_drawdown"),
                    **_decision_time_missing(results or {}),
                    **_analysis_failures_field(results or {}),
                    **_screener_gate_field(results or {}),
                    **_entry_gate_field(results or {}),
                }
            )
            if best["fitness"] is None or fit > best["fitness"]:
                best["fitness"] = fit
                best["params"] = decoded_flat
            _persist_live()  # live top-population refresh after each individual
            return fit

        # Parallel trials: ga['parallelIndividuals'] > 1 evaluates the population across a
        # ThreadPoolExecutor. Safe now that each trial isolates its per-run DB on its own
        # thread (ba2_common configure_db_threadlocal) + the OHLCV/FMP caches are lock-guarded.
        parallel = _resolve_parallel_individuals(ga)

        # --- brute_force option for tiny spaces (optimization_type) ---
        # SERIAL unless the job asks for concurrency. With parallelIndividuals <= 1 and no worker
        # selected this is the original in-process loop, untouched, so every existing brute-force
        # caller is byte-identical. With parallelIndividuals > 1 and/or worker_ids the combos go
        # out as ONE batch through the GA's own evaluator (make_batch_fitness below: local slot
        # pools or DistributedEvaluator), and the result is assembled in product order by
        # _evaluate_brute_force_batch, so it is the serial result regardless of completion order.
        # Only the daily engine builds batched trial configs; an 'ml' brute-force job stays on
        # the serial loop whatever its parallel/worker settings say.
        is_brute_force = (opt.optimization_type or "genetic") == "brute_force"
        if is_brute_force and (not _dispatch_engages(parallel, bool(opt.worker_ids))
                               or backtest_cfg.get("engine", "daily") != "daily"):
            return _run_brute_force(
                opt, db, task_id, param_space, fitness_function, all_results
            )

        optimizer = None if is_brute_force else GeneticOptimizer(
            param_ranges=param_space,
            population_size=int(ga["populationSize"]),
            n_generations=int(ga["generations"]),
            crossover_prob=float(ga["crossoverProb"]),
            mutation_prob=float(ga["mutationProb"]),
            early_stopping_generations=int(ga["earlyStoppingGenerations"]),
            elitism_percent=float(ga["elitismPercent"]),
            parallel_individuals=parallel,
            lattice_anchor=lattice_anchor,
            early_stopping_min_rel=early_stop_min_rel,
        )
        if early_stop_min_rel is not None and not is_brute_force:
            logger.warning(
                f"strategy_optimization {opt_id}: early stopping needs a gain of at least "
                f"{early_stop_min_rel:.2%} over the best at the last counted improvement "
                f"(patience {int(ga['earlyStoppingGenerations'])}, ceiling {int(ga['generations'])} "
                f"generations)")

        gen_state = {"gen": 0}

        def on_generation_start(generation: int):
            gen_state["gen"] = generation

        def ga_callback(generation: int, best_fitness: float, best_params: Dict):
            pct = ((generation + 1) / int(ga["generations"])) * 100.0
            tq.update_progress(
                task_id,
                pct,
                f"Gen {generation + 1}/{ga['generations']} best={best_fitness:.4f}",
            )
            row = db.query(StrategyOptimization).filter(
                StrategyOptimization.id == opt_id
            ).first()
            row.progress = pct
            row.best_fitness = best_fitness
            row.best_params = best_params
            row.all_results = all_results
            db.commit()
            push_optimization(row, db)
            _raise_if_stop_requested(tq, task_id)

        # Checkpoints are keyed on the JOB (its name), not this row's id, so a relaunch of an
        # interrupted job -- which inserts a NEW StrategyOptimization row -- still finds them.
        ckpt_task_id = checkpoint_task_id(opt.name, opt_id)
        ckpt_fingerprint = checkpoint_fingerprint(
            param_space, ga, checkpoint_expert_settings_identity(backtest_cfg),
            backtest_cfg.get("rm_toggles_unpinned"), backtest_cfg.get("screener_universe_rule"),
            _screener_identity(backtest_cfg.get("screener_opt")),
            resolve_job_history_source(backtest_cfg), _estimates_source_mod.resolve_job_estimates_source(backtest_cfg),
            non_legacy_option_history_source(backtest_cfg))
        # The OBJECTIVE this run is scored under, as the trials will actually see it (the trial
        # config carries the same key, and strategy_fitness._maybe_robust reads it). Written into
        # every checkpoint and compared on resume -- see _assert_checkpoint_robustness_matches.
        robust_on = bool(backtest_cfg.get("robust_fitness"))

        def checkpoint_cb(generation: int, population: list, partial: bool = False):
            data = optimizer.get_checkpoint_data(generation, population)
            data["fingerprint"] = ckpt_fingerprint   # refuse to resume into a changed gene space
            data["job_identity"] = job_identity      # ... or a changed window / data / config
            data["optimization_id"] = opt_id         # the row whose run this is (resume lineage)
            data["run_token"] = run_token            # ... and which run of it (ids are reused)
            data["partial"] = partial               # resume INTO this generation, not after it
            # The objective's robustness setting, so a resume cannot mix two incomparable
            # scales in one population (the fingerprint covers the GENE SPACE, not the metric).
            data["robust_fitness"] = robust_on
            data["fitness_metric"] = opt.fitness_metric
            # The best entries SO FAR, so a resumed run's top-N persist can still see the
            # winners found before the interruption. See _elite_slice for why this is cheap
            # (and why the older "it would embed every trial's trades JSON" reading was wrong).
            data["top_results"] = _elite_slice(all_results, CHECKPOINT_ELITE_COUNT)
            _save_checkpoint(ckpt_task_id, data)

        def _trial_key_for(decoded_flat: Dict[str, Any]) -> str:
            return trial_key(
                {
                    "engine": backtest_cfg.get("engine"),
                    "model_id": backtest_cfg.get("model_id"),
                    "pred_dataset_id": backtest_cfg.get("prediction_dataset_id"),
                    "exec_dataset_id": backtest_cfg.get("execution_dataset_id"),
                    "start": str(backtest_cfg.get("start_date")),
                    "end": str(backtest_cfg.get("end_date")),
                    "seed": backtest_cfg.get("seed"),
                    "params": canonical_trial_params(mode_anchors, decoded_flat, market_members),
                }
            )

        # TRUE multiprocessing batch evaluator (used when parallel > 1). The CPU-bound
        # backtests run in worker PROCESSES (no GIL); the GA loop, the trial memo, all_results
        # and best stay here in the main process. Only plain-dict configs go out and a tiny
        # {ok,fitness,trades} summary comes back, so nothing un-picklable crosses the boundary.
        #
        # The execution backend is pluggable via *execute_jobs*: a callable taking the list of
        # ``(idx, flat, key, config)`` jobs and YIELDING ``(idx, flat, key, out)`` as each
        # finishes. The LOCAL backend (``_local_execute_jobs``) submits to the process pool; the
        # DISTRIBUTED backend (DistributedEvaluator.execute_jobs) fans trials out to the broker
        # (master-as-worker pool consumers + remote HTTP workers). The memo/progress/persist
        # collection loop below is identical for both — only WHERE a trial runs differs.
        def _local_execute_jobs(jobs):
            """Run a batch on the per-slot pools, keeping every slot fed.

            A slot is handed a new trial the moment its previous one resolves, and is recycled
            (torn down + respawned) at that same point if it has hit its task quota -- so the
            recycle happens while that slot is idle and the other slots keep running. There is no
            chunk barrier and no point at which the fleet waits on one slow genome.
            """
            # STALL GUARD, PER TRIAL (see _dispatch_with_stall_guard). If a pool ever wedges this
            # must recover loudly rather than sit in wait() forever (opt 328 sat 2h25m). Sized off
            # the slowest trial actually observed here (1104s) with a wide margin. A stalled
            # trial is re-queued BT_LOCAL_STALL_RETRIES times before it is scored as stalled.
            _stall_s = float(_os.getenv("BT_LOCAL_STALL_TIMEOUT_S", "5400"))
            _stall_retries = int(_os.getenv("BT_LOCAL_STALL_RETRIES", "2"))
            yield from _dispatch_with_stall_guard(
                jobs, _pool, _trial_worker, opt.fitness_metric, _stall_s, _stall_retries)

        def make_batch_fitness(execute_jobs, brute_force: bool = False):
            """*brute_force* (the exhaustive grid's single batch, see _evaluate_brute_force_batch)
            changes three things and nothing else: progress reads as one pass, never the GA's
            "final generation" (so no trial is asked for its full results blob -- the brute-force
            completion has no consumer for it), and the task's pause/cancel flag is checked after
            EVERY landed trial, as the serial loop checks it before every trial, so a cancelled
            grid stops dispatching instead of draining the whole grid. The GA path passes False
            and is unchanged."""
            def batch_fitness(param_dicts: list, on_result=None) -> list:
                """Evaluate one generation's worth of genomes.

                *on_result* (supplied by GeneticOptimizer) is called ``(index, fitness)`` the
                moment each trial lands, so the GA can assign fitness incrementally and
                checkpoint the population MID-generation instead of only at the boundary.
                """
                nonlocal _pool          # rebound by the batch-end recycle at the bottom
                _raise_if_stop_requested(tq, task_id)
                fits: list = [None] * len(param_dicts)
                tally = _TrialErrorTally()
                jobs = []  # (idx, decoded_flat, key, config)
                n_gens = 1 if brute_force else int(ga["generations"])
                is_last_gen = False if brute_force else gen_state["gen"] == n_gens - 1
                for i, flat in enumerate(param_dicts):
                    key = _trial_key_for(flat)
                    cached = memo.get(key)
                    if cached is not None:
                        fits[i] = cached
                        # A memo hit IS an evaluated individual. Report it, or a partial
                        # checkpoint would record it as a None and re-run it after a restart --
                        # and the in-process memo does not survive the restart.
                        _report_trial_result(on_result, i, cached)
                        continue
                    config = _build_daily_trial_config(
                        backtest_cfg, decode_params(strategy, flat), hoisted,
                        option_trade_records=False,
                    )
                    config = _maybe_mark_want_full(config, is_last_gen)
                    jobs.append((i, flat, key, config))

                # Intra-generation progress: report individuals evaluated WITHIN the current
                # generation (UI's per-generation bar). The overall % blends the generation
                # index with the in-batch fraction so it advances smoothly between gen boundaries
                # (ga_callback still snaps it to the exact boundary at gen end). Throttled to
                # ~20 updates/gen so we don't hammer the task DB.
                total_in_batch = len(param_dicts)
                gen = gen_state["gen"]
                step = max(1, total_in_batch // 20)
                # Periodic memory snapshot (master process only; cheap psutil calls, twice per
                # generation — NOT per-trial) so a run leaves a coarse memory-over-time trail for
                # diagnosing worker MemoryErrors, without adding any per-trial overhead.
                _mem_mark = max(1, total_in_batch // 2)

                def _emit_intra(done: int):
                    frac = (done / total_in_batch) if total_in_batch else 1.0
                    pct = ((gen + frac) / n_gens) * 100.0 if n_gens else 0.0
                    bf = best["fitness"]
                    msg = ((f"Grid · combo {done}/{total_in_batch}" if brute_force
                            else f"Gen {gen + 1}/{n_gens} · ind {done}/{total_in_batch}")
                           + (f" best={bf:.4f}" if bf is not None else ""))
                    tq.update_progress(task_id, pct, msg)

                done = total_in_batch - len(jobs)  # cached individuals are already evaluated
                _emit_intra(done)

                # LPT: hand the batch over most-expensive-first. This is the ONLY place the order
                # is decided, and both backends consume it -- _local_execute_jobs indexes `jobs`
                # directly and DistributedEvaluator.execute_jobs submits in list order -- so the
                # local-only and distributed paths schedule identically. Results still carry the
                # GA's original index (`i`) and are assigned by it below, so nothing downstream
                # can tell the difference; see _TrialCostModel for why the makespan improves.
                jobs = _cost_model.order(jobs)
                # Universe width per trial, kept aside because the result stream carries only
                # (index, flat, key, out) -- the config is not echoed back.
                _widths = {j[2]: _TrialCostModel.width(j[3]) for j in jobs}

                for i, flat, key, out in execute_jobs(jobs):
                    if out["ok"]:
                        fit = float(out["fitness"])
                        fits[i] = fit
                        memo.put(key, fit)
                        # Straight back to the GA, before anything else in this iteration: the
                        # individual is done, so the population is now checkpointable with it
                        # counted. Deliberately NOT done in the failure branch below -- a crash
                        # is an environment event rather than a property of the genome (same
                        # reasoning as the memo skip there), so a restart should re-run it.
                        _report_trial_result(on_result, i, fit)
                        _log_trial_memory(gen, n_gens, done + 1, total_in_batch,
                                          out.get("mem"), out.get("secs"),
                                          fit_raw=out.get("fitness_raw"), fit_ranked=fit,
                                          robustness=out.get("robustness"))
                        # Score the prediction BEFORE learning from it, so the reported rank
                        # correlation measures genuine forecasting rather than recall of a
                        # value we just stored.
                        _w = _widths.get(key, 0)
                        _cost_model.record_prediction(key, _w, out.get("secs"))
                        _cost_model.observe(key, _w, out.get("secs"))
                        # Dynamic worker allocation, checked after EVERY individual — against the
                        # governor for the box the snapshot was TAKEN ON.
                        #
                        # WHY THE ROUTING MATTERS. _trial_memory_snapshot samples free memory INSIDE
                        # the worker process, so a trial that ran on remote150 reports REMOTE150's
                        # memory. Both remedial actions below (cache release, pool break) only ever
                        # touch the LOCAL pool, and MemoryGovernor only ratchets DOWN (restore()
                        # fires at job boundaries, never mid-run). Feeding remote readings to the
                        # local governor therefore punished the wrong box: at 4 local + 12 remote
                        # slots ~75% of snapshots come from the remote, so remote pressure could
                        # walk the LOCAL fleet down toward 1 slot for the rest of the job while
                        # doing nothing whatsoever to relieve the box that was actually short.
                        _origin = out.get("origin")
                        if _origin and _origin != "local":
                            if _evaluator is not None:
                                _evaluator.assess_remote(_origin, out.get("mem"))
                            verdict = "ok"     # never act on the local pool for a remote reading
                        else:
                            verdict = _governor.assess(out.get("mem"))
                        if verdict == "release":
                            # Reclaim for real: idled workers keep their last working set until
                            # their next preload, so throttling without this frees nothing.
                            _release_pool_memory(_pool, _governor.current)
                        elif verdict == "emergency" and _evaluator is not None:
                            # Break the pool: every worker dies -> ALL memory reclaimed at once.
                            # _consume_local's BrokenProcessPool handler rebuilds it and requeues
                            # the in-flight trial, so no individual is lost.
                            # DISTRIBUTED ONLY (`_evaluator is not None`). On the local path there
                            # is no requeue: cancel_futures would strand the batch generator in
                            # as_completed on cancelled futures. Local mode falls through to the
                            # cache release below, and gets its full teardown at the next chunk
                            # boundary instead (see _local_execute_jobs).
                            try:
                                _pool.shutdown(wait=False, cancel_futures=True)
                                logger.warning(
                                    "memory governor: pool shut down; it will be rebuilt on the "
                                    "next submit and affected individuals requeued")
                            except Exception as _e:  # noqa: BLE001
                                logger.warning(f"memory governor: pool shutdown failed ({_e!r})")
                        all_results.append(
                            # `fitness` is the RANKED value; `fitness_raw` + `robustness` come
                            # back from the worker (local or REMOTE -- _trial_worker attaches them
                            # on both paths) so the master can always show what the raw metric was
                            # and which factor discounted it, without re-running the trial.
                            {"params": flat, "fitness": fit, "key": key, "trades": out["trades"],
                             "fitness_raw": out.get("fitness_raw"),
                             "robustness": out.get("robustness"),
                             "total_return": out.get("total_return"),
                             "max_drawdown": out.get("max_drawdown"),
                             **({"af": out["af"]} if out.get("af") else {}),
                             **({"sg": out["sg"]} if out.get("sg") else {}),
                             **({"eg": out["eg"]} if out.get("eg") else {}),
                             **({"dt_missing": out["dt_missing"]} if out.get("dt_missing") else {})}
                        )
                        if is_last_gen:
                            _capture_full_result(last_gen_full_results, key, out)
                    else:
                        # FAILED trial: score it at the always-worst sentinel so the GA never
                        # prefers a crashed genome (the old 0.0 fallback ranked ABOVE every
                        # legitimately-negative individual, biasing selection toward crashes),
                        # and do NOT memo it — a crash is an environment event, not a property
                        # of the genome, so a re-selection should re-run it.
                        from app.services.strategy_fitness import ZERO_TRADE_SENTINEL
                        if out.get("stalled"):
                            # A STALL is not a measurement of the genome: it already got
                            # BT_LOCAL_STALL_RETRIES fresh attempts (_dispatch_with_stall_guard).
                            # Scored at the DEDICATED sentinel (distinct, so the frequency is
                            # COUNTABLE in all_results) for THIS generation only. NOT memoized
                            # (P6, 2026-10-24): a memoized sentinel blocked every later
                            # generation from ever re-evaluating the genome. NOT reported to the
                            # GA as an evaluated individual either, so a mid-generation
                            # checkpoint re-runs it after a restart, like a crash.
                            from app.services.strategy_fitness import STALLED_SENTINEL
                            fit = STALLED_SENTINEL
                            fits[i] = fit
                            all_results.append({
                                "params": flat, "fitness": fit, "key": key, "trades": 0,
                                "fitness_raw": fit, "robustness": None,
                                "total_return": 0.0, "max_drawdown": 0.0,
                                # DIAGNOSTICS, not a measurement (2026-09-21 review): the score is a
                                # sentinel, so record WHAT happened -- reason, how long it burned,
                                # which slot wedged -- instead of leaving zeros to imply a measured
                                # flat result. `status` is what Top-N selection and the finalization
                                # guard key on, so it must never be dropped.
                                "status": "stalled",
                                "stall_reason": out.get("error"),
                                "stall_secs": out.get("secs"),
                                "stall_slot": out.get("slot"),
                                "stall_attempts": out.get("attempts")})
                            logger.error(f"trial STALLED (scored {fit:.0e}, NOT memoized): "
                                         f"{out.get('error')}")
                        else:
                            fit = ZERO_TRADE_SENTINEL
                            fits[i] = fit
                            if out.get("error") or out.get("error_type") or out.get("traceback"):
                                tally.record(out, key, flat, gen=gen, n_gens=n_gens)
                                # A job-fatal trial (``JOB_FATAL_ERROR_TYPES``, by flag OR by the TYPE the
                                # worker sent back) ends the JOB at once:
                                    # ABORT NOW, not at the end. A fatal is a DATA/CONFIG problem --
                                    # an incomplete prewarm, a missing OHLCV cache -- so it affects
                                    # every remaining trial identically. Before this, fatal["msg"] was
                                    # recorded and then only consulted if all_results ended up EMPTY;
                                    # when most trials happened to succeed (the goal2020 OP case) the
                                    # run ground through all 8 generations and reported a confident
                                    # winner chosen partly by which genomes dodged the broken data.
                                _abort_on_fatal_trial(out, fatal, key, flat)
                    if best["fitness"] is None or fit > best["fitness"]:
                        best["fitness"] = fit
                        best["params"] = flat
                    done += 1
                    # Live top-population: push best + all_results to the opt row after EACH
                    # individual so the UI updates within the generation (not only at gen end).
                    frac = (done / total_in_batch) if total_in_batch else 1.0
                    pct = ((gen + frac) / n_gens) * 100.0 if n_gens else 0.0
                    _persist_live(pct)
                    if done % step == 0 or done == total_in_batch:
                        _emit_intra(done)
                    if done == _mem_mark or done == total_in_batch:
                        from app.services.distributed_eval import _log_memory_diagnostics
                        _log_memory_diagnostics(
                            logger.warning, f"gen {gen + 1}/{n_gens} ind {done}/{total_in_batch}")
                    # BRUTE FORCE ONLY: stop dispatching the moment the task is paused/cancelled.
                    # The raise leaves the result stream; the handler's finally then shuts the
                    # pool down with cancel_futures (queued trials never start) and stops the
                    # DistributedEvaluator (its broker is cleared of this optimization's pending
                    # trials). Trials already running finish and are discarded, as a GA pause
                    # discards its interrupted generation.
                    if brute_force and done < total_in_batch:
                        _raise_if_stop_requested(tq, task_id)
                # RECYCLE, DISTRIBUTED PATH. With --workers the trials run through
                # DistributedEvaluator, whose consumer threads submit to the pool continuously --
                # _local_execute_jobs (and its per-chunk rebuild) is never called, so without this
                # the pool would never be torn down at all on the path we actually run grids on.
                # The batch boundary is the only quiescent point there: every job of this
                # generation has resolved and the consumers are idle, so a shutdown(wait=True)
                # cannot strand in-flight work. Coarser than the local cadence (once per
                # generation rather than every N individuals) -- accepted, because the governor's
                # cache release still runs after EVERY individual in between.
                if _pool is not None and _evaluator is not None and _MAX_TASKS_PER_CHILD:
                    _pool = _recycle_pool(_pool, _make_pool, total_in_batch, total_in_batch)
                    _evaluator.swap_pool(_pool)   # under the same lock crash-recovery uses
                # Did the cost estimate actually track cost this generation? Reported rather than
                # assumed: if the rank correlation sits near zero the ordering is dispatching
                # blind and the makespan win is imaginary, which is worth seeing in the log
                # instead of inferring from wall times months later.
                _cost_model.report(gen, n_gens)
                # Per-generation error count, ALWAYS (a zero is information too). WARNING level:
                # the run installs logging.disable(INFO).
                (logger.error if tally.n else logger.warning)(
                    f"Gen {gen + 1}/{n_gens} trial errors: {tally.summary(total_in_batch)}")
                return fits

            return batch_fitness

        start_gen, init_pop, init_fits = 0, None, None
        n_protected_seeds = 0
        # WHICH CHECKPOINT, AND WHOSE TRIALS (app.services.optimization_resume;
        # the full matrix is _checkpoint_verdict's docstring, tested in test_checkpoint_matrix.py).
        #
        # A checkpoint is USED only when it belongs to this job's own run: the interrupted row or a
        # row it continues (resume), the previous dead run of this name or this very row on a
        # retry (plain launch). Used under --resume-interrupted it must also carry this search's
        # fingerprint and job identity (window, data digests, config, rules), else the job FAILS.
        # A checkpoint that belongs to a run that is still LIVE (or cannot be judged) is never
        # touched: the job fails. Any other checkpoint (orphaned, another job identity, exhausted,
        # another search) is RETIRED -- moved to a task row of its own with its payload, never
        # deleted -- and noted on this row (``discardedCheckpoints``); the run starts clean.
        #
        # Every trial the continued run finished is re-seeded into all_results and the trial memo
        # from its record (written after each trial), so nothing runs again and all_results holds
        # the trials of an uninterrupted run (a checkpoint carries only 20 elites). With no usable
        # checkpoint the search replays from generation 0 against that memo.
        seeded_keys = None
        source_row = None
        if is_brute_force:
            ckpt = None           # a grid has no population to resume or warm-start
        else:
            ckpt = _load_checkpoint(ckpt_task_id)
            _lineage = _resume.resume_lineage(db, resume_of) if resume_of is not None else None
            if resume_of is not None:
                source_row = _resume.newest_record_row(db, resume_of)
            if ckpt is not None:
                _verdict, _detail = _checkpoint_verdict(db, ckpt, opt, _lineage)
                if _verdict == "refuse":
                    return _fail(opt_id, db, f"checkpoint {ckpt_task_id} (generation "
                                             f"{ckpt.get('generation')}) {_detail}: not touched, "
                                             f"not started.")
                _why = None if _verdict == "use" else _detail
                if _why is None:
                    _stored_fp = ckpt.get("fingerprint")
                    _problem = (
                        "carries no fingerprint" if not _stored_fp and resume_of is not None else
                        f"was written for another search (fingerprint {_stored_fp} != "
                        f"{ckpt_fingerprint}: gene space, GA budget or a search setting changed)"
                        if _stored_fp and _stored_fp != ckpt_fingerprint else
                        f"carries job identity {ckpt.get('job_identity')!r} != {job_identity!r} "
                        f"(window, data digests, config or rules changed)"
                        if ckpt.get("job_identity") not in (None, job_identity) or (
                            resume_of is not None and ckpt.get("job_identity") != job_identity)
                        else None)
                    if _problem and resume_of is not None:
                        return _fail(opt_id, db, f"resume of interrupted optimization {resume_of}: "
                                                 f"checkpoint {ckpt_task_id} {_problem}. Not resumed.")
                    if _problem:
                        _why = _problem
                    elif _checkpoint_exhausted(ckpt, ga["generations"]):
                        _why = (f"it is EXHAUSTED (generation {ckpt.get('generation')} of "
                                f"{ga['generations']}: its run died after the last generation); the "
                                f"search replays from generation 0 against the memo")
                    elif resume_of is None:
                        source_row = _detail
                if _why is not None:
                    _note_discarded_checkpoint(db, opt, ckpt_task_id, ckpt, _why)
                    if _verdict == "use" and resume_of is None and "EXHAUSTED" in _why:
                        source_row = _detail          # replay the dead run's trials from the memo
                    ckpt = None
        if source_row is not None:
            try:
                seeded_keys = _seed_from_interrupted_row(db, source_row, all_results, memo, best)
            except ValueError as e:
                return _fail(opt_id, db, f"resume of interrupted optimization {source_row}: {e}")
            logger.warning(
                f"strategy_optimization {opt_id}: continuing optimization {source_row}: "
                f"{len(all_results)} trial record(s) carried over, {len(seeded_keys)} memoized")
        if ckpt:
            # REFUSE a checkpoint scored under a different objective, BEFORE anything is resumed.
            _assert_checkpoint_robustness_matches(ckpt, robust_on, opt.name, ckpt_task_id)
            _assert_checkpoint_metric_matches(ckpt, opt.fitness_metric, opt.name, ckpt_task_id)
            start_gen, init_pop, init_fits = optimizer.resume_from_checkpoint(ckpt)
            logger.warning(
                f"strategy_optimization {opt_id}: RESUMING {opt.name!r} at generation "
                f"{start_gen}/{ga['generations']} from checkpoint {ckpt_task_id}")
            # The SEARCH was already safe across a resume (population, elites, best_individual
            # and all three RNG states are restored -- true only since the Python RNG state was
            # made to survive the JSON checkpoint column; before that its setstate() raised
            # "state vector must be a tuple", was swallowed as a warning, and a resumed run
            # silently diverged. See genetic._jsonable_to_py_state and
            # tests/test_determinism_helpers.py). What was NOT safe is the top-N PERSIST, which
            # ranks off ``all_results`` -- and that restarted empty here, so the winners found
            # before the interruption could never be saved as Backtests.
            #
            # matrix3, 2026-09-09: the box rebooted mid-job; sen-S5-goal2020-risk_atr resumed and
            # finished with best_fitness 5.5741 (bit-identical to the interrupted run), but its
            # row carried 16 entries instead of ~190, its best PERSISTED row scored 5.2598, and
            # the 5.5741 genome sitting in best_params was never written as a Backtest. Every
            # saved S5 row understated the cell.
            #
            # Re-seeding from the checkpoint's bounded elite slice fixes that. Cheap, contrary to
            # the note this replaces -- see _elite_slice. A run that continues a row has its
            # full record already (seeded_keys above) and does not add the slice.
            if seeded_keys is None:
                _seed_all_results_from_checkpoint(ckpt, all_results)
            elif resume_of is not None and ckpt.get("partial") and init_fits:
                # A trial lands in the checkpoint (on_result) a moment BEFORE its all_results row
                # is written; a kill in between leaves a fitness without its record. Re-run those
                # (deterministic: same fitness) so all_results is complete. (Resume only: a plain
                # relaunch keeps the checkpoint's fitnesses, as it always did.)
                n_rerun = 0
                for _i, _fit in enumerate(init_fits):
                    if _fit is not None and _trial_key_for(
                            optimizer.decode_individual(init_pop[_i])) not in seeded_keys:
                        init_fits[_i] = None
                        n_rerun += 1
                if n_rerun:
                    logger.warning(
                        f"strategy_optimization {opt_id}: {n_rerun} checkpointed trial(s) had no "
                        f"record on optimization {source_row}; re-running them")
            if ga.get(CHAIN_SEED_KEY):
                # This relaunch inserted a NEW row, so the lineage of the first launch is not on
                # it: record what is known (the source), flagged as a checkpoint resume.
                _src_name = db.query(StrategyOptimization.name).filter(
                    StrategyOptimization.id == int(ga[CHAIN_SEED_KEY])).scalar()
                _record_chain_lineage(db, opt, {
                    "kind": "chain", "optimization_id": int(ga[CHAIN_SEED_KEY]),
                    "name": _src_name, "resumed_from_checkpoint": True})
        elif not is_brute_force and "seedPopulation" in ga:
            # Authored seeds (stage 2): complete gene dicts, strict-encoded, padded by the GA's
            # own seeded RNG. A checkpoint resume (branch above) still wins.
            if ga.get("warmStartFromOptimizationId") or ga.get(CHAIN_SEED_KEY):
                return _fail(opt_id, db, "seedPopulation is mutually exclusive with "
                                         f"warmStartFromOptimizationId and {CHAIN_SEED_KEY}")
            try:
                init_pop = _build_seed_population(
                    ga["seedPopulation"], optimizer, int(ga["populationSize"]))
            except ValueError as e:
                return _fail(opt_id, db, f"seedPopulation refused: {e}")
            n_protected_seeds = len(ga["seedPopulation"])
            logger.warning(
                f"strategy_optimization {opt_id}: seeded {n_protected_seeds} of "
                f"{len(init_pop)} individuals (rest random)")
        elif not is_brute_force and ga.get(CHAIN_SEED_KEY):
            if ga.get("warmStartFromOptimizationId"):
                return _fail(opt_id, db, f"{CHAIN_SEED_KEY} and warmStartFromOptimizationId are "
                                         f"mutually exclusive")
            chain_src = db.query(StrategyOptimization).filter(
                StrategyOptimization.id == int(ga[CHAIN_SEED_KEY])).first()
            if chain_src is None:
                return _fail(opt_id, db,
                             f"chain seed source optimization {ga[CHAIN_SEED_KEY]} not found")
            try:
                _end_raw = backtest_cfg.get("end_date")
                init_pop, _lineage = build_chain_seed_population(
                    chain_src, stored_record(db.get(StrategyOptimizationPopulation, chain_src.id)),
                    optimizer, int(ga["populationSize"]),
                    date.fromisoformat(str(_end_raw)[:10]) if _end_raw else None)
            except ChainSeedError as e:
                return _fail(opt_id, db, f"chain seed refused: {e}")
            _record_chain_lineage(db, opt, _lineage)
            logger.warning(
                f"strategy_optimization {opt_id}: chain-seeded population "
                f"({len(init_pop)} individuals; {_lineage['filled_random']} filled randomly) from "
                f"optimization {chain_src.id} ({chain_src.name!r})")
        elif not is_brute_force:
            # Warm-start (NOT resume): seed this job's population from a DIFFERENT, already-run
            # optimization's individuals, but run this job's OWN fresh --generations budget from
            # generation 0 (start_gen stays 0) with its OWN --seed. Distinct from checkpoint-resume
            # above (which continues THIS SAME interrupted job, carrying over its generation
            # counter + RNG state) -- checkpoint-resume takes priority when both could apply.
            warm_start_id = ga.get("warmStartFromOptimizationId")
            if warm_start_id:
                source_opt = db.query(StrategyOptimization).filter(
                    StrategyOptimization.id == warm_start_id
                ).first()
                if source_opt is None:
                    return _fail(
                        opt_id, db,
                        f"warm-start source optimization {warm_start_id} not found",
                    )
                init_pop = _build_warm_start_population(
                    source_opt, optimizer, int(ga["populationSize"])
                )
                if init_pop is None:
                    logger.warning(
                        f"strategy_optimization {opt_id}: warm-start source {warm_start_id} "
                        "has no all_results to seed from; starting with a fresh population"
                    )
                else:
                    logger.warning(
                        f"strategy_optimization {opt_id}: warm-started population "
                        f"({len(init_pop)} individuals) from optimization {warm_start_id}"
                    )

        # requireAnEntryRule: generation 0 only (fresh job; a checkpoint resume is untouched).
        # Absent or False = today's behaviour, no extra RNG draw.
        if (not is_brute_force and ckpt is None and "requireAnEntryRule" in ga
                and ga["requireAnEntryRule"] is not False):
            if ga["requireAnEntryRule"] is not True:
                return _fail(opt_id, db, f"requireAnEntryRule must be a bool, got "
                                         f"{ga['requireAnEntryRule']!r}")
            if "seedPopulation" not in ga and (
                    ga.get("warmStartFromOptimizationId") or ga.get(CHAIN_SEED_KEY)):
                return _fail(opt_id, db, "requireAnEntryRule applies to a fresh or seedPopulation "
                                         "generation 0, not a warm-start or chain-seeded one")
            try:
                if init_pop is None:
                    # Same draw sequence optimize() would make for a fresh generation 0.
                    init_pop = optimizer._initial_population(int(ga["populationSize"]))
                n_repaired = _require_an_entry_rule(
                    init_pop, optimizer.param_names, optimizer._rng, n_protected_seeds)
            except ValueError as e:
                return _fail(opt_id, db, f"requireAnEntryRule refused: {e}")
            logger.warning(
                f"strategy_optimization {opt_id}: requireAnEntryRule repaired {n_repaired} of "
                f"{len(init_pop) - n_protected_seeds} non-seed generation-0 individuals")

        # MARKET-CONDITION SNAPSHOT, ON THIS MACHINE, ONCE (design section 4.5). The master is
        # also a worker: it runs trials in its own pool and its own in-process re-runs, and until
        # now only REMOTE workers were made to verify and map the pinned snapshot. That made the
        # runbook's warm step a correctness requirement -- forget it and the first local trial
        # either rebuilds the mapping under itself (every pool child racing for the same key) or
        # reads a corrupt object nobody hashed. Doing it here makes the warm step an OPTIMISATION:
        # running it beforehand costs this call nothing (it reports "opened", ~seconds), and
        # skipping it costs a one-time build instead of a wrong run.
        #
        # A failed verification FAILS THE JOB. Every trial of this run would score against a
        # snapshot that does not hash to its manifest, and a search whose feature inputs cannot be
        # proven is not a search -- it must not quietly become a population of zero-trade genomes.
        _mc_failure = _prepare_master_market_conditions(opt_id, db, backtest_cfg)
        if _mc_failure is not None:
            return _mc_failure

        # Suppress per-trial verbose logging for the optimization's duration — across many
        # trials it's pure noise (only a SINGLE standalone backtest should log in detail).
        # A per-name setLevel() list was used before but did NOT hold: the levels get clobbered
        # back to DEBUG during trial setup, and the list also missed the per-instance expert
        # loggers ("fmprating_exp1" is not a child of "ba2_experts"). A GLOBAL logging.disable()
        # short-circuits Logger.isEnabledFor at the manager level BEFORE any LogRecord is
        # built/formatted/flushed, for EVERY logger regardless of name or level — killing the
        # ~17k INFO/DEBUG records/trial (the dominant optimize wall-time cost). Floor is INFO so
        # WARNING+ (e.g. the "trial failed in worker" notice and the post-run summary) survive.
        import logging as _logging
        _prior_disable = _logging.root.manager.disable
        _logging.disable(_logging.INFO)

        # Spin up the process pool once for the whole run (spawn -> each worker pays the
        # import cost once). batch_fitness routes the per-generation batch through it — either
        # straight to the pool (local), or through the TrialBroker so remote workers can help
        # (distributed). Distribution engages ONLY when a remote worker is online, so the default
        # path is byte-identical to the local-only behaviour (zero overhead / zero risk).
        _pool = None
        batch_fitness = None
        _evaluator = None
        # Resolve workers BEFORE the gate below: a remote-only or mostly-remote run (parallel <= 1
        # with workers configured) must still reach the distributed path -- see _dispatch_engages.
        try:
            _workers = _resolve_workers(db, opt.worker_ids)
        except Exception as e:  # noqa: BLE001 — distribution is optional; never block a run
            logger.warning(f"worker resolution failed, running local-only: {e}")
            _workers = []
        if _dispatch_engages(parallel, bool(_workers)):
            import multiprocessing as _mp
            from concurrent.futures import ProcessPoolExecutor

            _env = {k: _os.environ[k] for k in _WORKER_ENV_KEYS if _os.environ.get(k)}

            def _make_pool() -> ProcessPoolExecutor:
                # NOTE: deliberately NO max_tasks_per_child here -- see _MAX_TASKS_PER_CHILD for
                # why the executor's own recycling deadlocks, and where the recycle now happens.
                return ProcessPoolExecutor(
                    max_workers=parallel,
                    mp_context=_mp.get_context("spawn"),
                    initializer=_worker_init,
                    initargs=(_BACKEND_DIR, _env),
                )

            # Dynamic worker allocation. Restored to full at every JOB (this construction site is
            # per-job), so a heavy job cannot permanently shrink the fleet.
            _governor = MemoryGovernor(parallel)
            # Learns trial cost across generations so each batch dispatches longest-first.
            _cost_model = _TrialCostModel()
            if _workers:
                # Distributed needs one shared executor (several consumer threads submit into it
                # concurrently) -- UNLESS parallel == 0 (remote-only: no local slots at all), in
                # which case there is no local pool to build: ProcessPoolExecutor(max_workers=0)
                # raises, and DistributedEvaluator(n_consumers=0) never touches the pool it's
                # handed anyway (see distributed_eval.py — no local consumer thread is spawned).
                if parallel >= 1:
                    _pool = _make_pool()
                    _pool_kind = "shared executor (distributed)"
                else:
                    _pool = None
                    _pool_kind = "remote-only (0 local slots)"
            else:
                # local-only wants one single-worker pool per slot, so a recycle never stalls the
                # other slots (see _SlotPools). parallel is guaranteed > 1 here (no workers ->
                # _dispatch_engages only admitted parallel > 1).
                def _make_one():
                    return ProcessPoolExecutor(
                        max_workers=1,
                        mp_context=_mp.get_context("spawn"),
                        initializer=_worker_init,
                        initargs=(_BACKEND_DIR, _env),
                    )
                _pool = _SlotPools(_make_one, parallel, _MAX_TASKS_PER_CHILD)
                _pool_kind = f"{parallel} single-worker pools (local, staggered recycle)"
            logger.warning(
                f"memory governor armed: {parallel} local slot(s), throttle <{_MEM_THROTTLE_PCT}% "
                f"free, emergency <{_MEM_EMERGENCY_PCT}% free, worker recycle every "
                f"{_MAX_TASKS_PER_CHILD} individual(s); pool: {_pool_kind}")
            if _workers:
                from app.services.distributed_eval import DistributedEvaluator
                from app.services.self_update import master_sync_policy, unsyncable_reason
                _master_info = master_sync_policy()  # raises PackageGatingError: refuse, never gate silently off
                _master_version = _master_info.get("app_version")
                _unsyncable = unsyncable_reason()
                if _unsyncable:
                    logger.warning(
                        f"opt {opt_id}: distributed run selected {len(_workers)} worker(s), but "
                        f"{_unsyncable} (this master's app_version={_master_version!r} may not "
                        f"be reachable by ANY worker's git pull)"
                    )
                _max_remote_slots = _max_remote_slots_for_experts(backtest_cfg)
                _evaluator = DistributedEvaluator(
                    _pool, opt.fitness_metric, parallel, opt_id,
                    workers=_workers, master_version=_master_version,
                    required_packages=_master_info.get("required_package_versions"),
                    master_packages=_master_info.get("package_versions"),
                    history_source=resolve_job_history_source(backtest_cfg),
                    pool_factory=_make_pool if parallel >= 1 else None,
                    max_remote_slots_per_worker=_max_remote_slots,
                    governor=_governor,
                    # Pre-flight makes every worker verify + map this snapshot before it receives
                    # a trial; one that cannot is excluded rather than left to return zero-trade
                    # results for every gated genome.
                    market_condition_manifests=dict(_market_condition_pins(backtest_cfg)),
                )
                _evaluator.start()  # pre-flight: version-match + cache-push each worker
                logger.warning(f"strategy_optimization {opt_id}: DISTRIBUTED across "
                               f"{len(_workers)} selected worker(s)"
                               + (" + local" if parallel >= 1 else " (remote-only, 0 local slots)")
                               + (f" (remote slots capped at {_max_remote_slots}/worker)"
                                  if _max_remote_slots else ""))
                batch_fitness = make_batch_fitness(_evaluator.execute_jobs,
                                                   brute_force=is_brute_force)
            else:
                batch_fitness = make_batch_fitness(_local_execute_jobs,
                                                   brute_force=is_brute_force)
        try:
            if is_brute_force:
                if batch_fitness is None:
                    # worker_ids named, but none resolved to an enabled remote worker and there is
                    # at most one local slot: nothing to dispatch to, so the serial loop -- the
                    # same outcome the GA path reaches for this configuration.
                    logger.warning(f"strategy_optimization {opt_id}: brute force selected "
                                   f"worker(s) but none is available; evaluating serially")
                    return _run_brute_force(
                        opt, db, task_id, param_space, fitness_function, all_results)
                result = _evaluate_brute_force_batch(
                    _brute_force_combos(param_space), _trial_key_for, batch_fitness, all_results)
                if result["unmeasured"]:
                    # The serial loop raises on the first failed trial and waits out a slow one,
                    # so it never reports a best over a grid with holes. Neither does this: a
                    # grid is small and exhaustive, and a "best" chosen among the combos that
                    # happened to survive is not the grid's answer.
                    n_stalled = sum(1 for r in all_results if r.get("status") == "stalled")
                    return _fail(
                        opt_id, db,
                        f"brute-force grid incomplete: {result['unmeasured']} of "
                        f"{result['n_unique']} combo(s) produced no measurement ({n_stalled} "
                        f"stalled, the rest crashed -- see the trial warnings above). No best is "
                        f"reported and no Top-N backtest was exported. If the trials are "
                        f"genuinely SLOW rather than wedged, raise BT_LOCAL_STALL_TIMEOUT_S "
                        f"(default 5400s).")
            else:
                result = optimizer.optimize(
                    fitness_function=fitness_function,
                    callback=ga_callback,
                    on_generation_start=on_generation_start,
                    checkpoint_callback=checkpoint_cb,
                    start_generation=start_gen,
                    initial_population=init_pop,
                    restored_fitnesses=init_fits,
                    batch_fitness=batch_fitness,
                )
        except _FatalTrialError as e:
            # Stops at the CURRENT generation rather than completing the search on data that is
            # known to be incomplete. Whatever was evaluated so far is discarded deliberately:
            # a partial population scored against a crippled universe is not a result.
            _where = ("the brute-force grid" if is_brute_force else
                      f"generation {gen_state['gen'] + 1}/{ga['generations']}")
            logger.error(f"strategy_optimization {opt_id}: ABORTING {_where} — {e}")
            return _fail(opt_id, db, str(e))
        except Exception as e:  # noqa: BLE001 -- SERIAL path: a job-fatal error aborts the job too
            if not job_fatal(e):
                raise
            logger.error(f"strategy_optimization {opt_id}: ABORTING (serial trial) -- "
                         f"{type(e).__name__}: {e}")
            return _fail(opt_id, db, f"{e}  [job-fatal {type(e).__name__}]")
        finally:
            _logging.disable(_prior_disable)
            if _evaluator is not None:
                _evaluator.stop()
            if _pool is not None:
                _pool.shutdown(wait=True, cancel_futures=True)

        # Trust guard: if EVERY trial failed (e.g. a bad backtest config), all_results is
        # empty and best_fitness is a meaningless default. The GA swallows per-trial
        # exceptions as warnings, so without this guard the optimization would report
        # "completed" having evaluated NOTHING. Fail loudly instead.
        #
        # `measured == 0` matters as much as an EMPTY all_results: stalled records now live in
        # all_results (so the frequency stays countable), which means a stall-only search would
        # otherwise sail through this guard as `completed`, clear its checkpoint and let Top-N
        # export a "winner" that never ran (2026-09-21 review, G2). Both are failures; the
        # stall-only one is named with a marker the matrix driver treats as SKIP-not-STOP, and its
        # checkpoint is PRESERVED.
        _outcome = _final_status(all_results)
        if _outcome != "completed":
            if fatal["msg"]:
                # A FATAL data error (OHLCV cache miss) — surface the actionable message directly
                # instead of the generic "check the logs" hint.
                return _fail(opt_id, db, fatal["msg"])
            if _outcome == "no_measurements":
                n_stalled = sum(1 for r in all_results if r.get("status") == "stalled")
                res = _fail(
                    opt_id, db,
                    f"{NO_MEASUREMENT_MARKER}: {len(all_results)} record(s), {n_stalled} stalled "
                    f"and 0 measured. The checkpoint was PRESERVED so this job can be resumed or "
                    f"re-run; no Top-N backtest was exported. If the trials are genuinely SLOW "
                    f"rather than wedged, raise BT_LOCAL_STALL_TIMEOUT_S (default 5400s).",
                )
                # Distinct from a generic failure -- but through the EXISTING failure contract, so
                # no consumer has to learn a new success-like status (2026-09-21 recheck, H3).
                # tools/run_options_matrix.py skips the job rather than stopping the campaign, and
                # the CLI prints this without the JSON dump; both read `failure_kind`/the marker.
                res["status"] = "failed"
                res["failure_kind"] = NO_MEASUREMENT_KIND
                return res
            return _fail(
                opt_id, db,
                "optimization produced 0 successful trials — every backtest failed. Check the "
                "logs for per-trial 'Fitness evaluation failed' warnings (e.g. a bad backtest "
                "config) before trusting any result.",
            )

        _fp = None
        if not is_brute_force:
            # The last EVALUATED generation, so a walk-forward chain can seed the next fold from
            # it (chain_seed.build_chain_seed_population). Reassigned, not mutated: SQLAlchemy
            # does not see in-place changes to a JSON column.
            _fp = final_population_record(optimizer.param_ranges, result.get("final_population"))
            if _fp is None and (ga.get("requireFinalPopulation") or ga.get(CHAIN_SEED_KEY)):
                # A chain job exists to hand its population on; completing without one would let
                # the next fold fail (or worse, start cold) hours later. The checkpoint is kept.
                return _fail(opt_id, db, "this job must persist a final population (walk-forward "
                                         "chain) but the search produced none")

        # The search finished: drop the checkpoint so a later re-run of this name starts a fresh
        # search instead of resuming from the final generation of a completed one. (A brute-force
        # grid never read or wrote one.)
        if not is_brute_force:
            _clear_checkpoint(ckpt_task_id)

        opt.status = "completed"
        opt.completed_at = datetime.now()
        opt.progress = 100.0
        opt.best_params = result["best_params"]
        opt.best_fitness = result["best_fitness"]
        _warn_decision_time_missing(opt.name, all_results)
        summarise_analysis_failures(opt.name, all_results)
        summarise_screener_gate(opt.name, all_results)
        opt.all_results = all_results
        if _fp is not None:
            db.merge(StrategyOptimizationPopulation(
                optimization_id=opt_id, gene_space_signature=_fp["gene_space"],
                population=_fp["population"]))
        db.commit()
        push_optimization(opt, db)
        logger.info(
            f"strategy_optimization {opt_id} done: "
            f"best_fitness={result['best_fitness']:.4f} "
            f"memo hits/misses={memo.hits}/{memo.misses}"
        )
        if last_gen_full_results:
            _last_gen_full_results_by_opt[opt_id] = last_gen_full_results
        if not payload.get("topn_by_launcher"):
            # No launcher will persist a TOP-N for this run (a --submit / UI job): nothing is
            # pending, so it must not read as a cut-off TOP-N persist later.
            _resume.mark_topn_done(db, opt_id)
        return {
            "status": "completed",
            "optimization_id": opt_id,
            "best_fitness": result["best_fitness"],
            "best_params": result["best_params"],
        }

    except TaskStopRequested as stop:
        if stop.reason == STOP_CANCELLED:
            # Cancelled: the run is abandoned (no checkpoint is written for it, no result kept)
            # and the row must not keep reading "running". The task row is already CANCELLED.
            try:
                row = db.query(StrategyOptimization).filter(
                    StrategyOptimization.id == opt_id).first()
                if row is not None:
                    row.status = "cancelled"
                    row.completed_at = datetime.now()
                    db.commit()
                    push_optimization(row, db)
            except Exception as e:  # noqa: BLE001 -- the cancel itself already happened
                db.rollback()
                logger.warning(f"strategy_optimization {opt_id}: could not mark the row cancelled: {e}")
            logger.warning(f"strategy_optimization {opt_id}: CANCELLED")
            return {"status": "cancelled", "optimization_id": opt_id}
        paused = True
        return {"status": "paused"}
    except InterruptedError:
        paused = True
        return {"status": "paused"}
    except Exception as e:  # noqa: BLE001 — any crash must fail the row, not the worker
        logger.error(f"strategy_optimization {opt_id} crashed: {e}", exc_info=True)
        return _fail(opt_id, db, str(e))
    finally:
        # This run's handler is returning (any outcome, an exception included; a kill never gets
        # here): it is no longer a live run even if this process lives on (serve, a paused task).
        if run_token is not None:
            try:
                db.rollback()
                _resume.mark_runner_ended(db, opt_id, run_token, paused=paused)
            except Exception as e:  # noqa: BLE001 -- the outcome above must not be masked
                logger.error(f"strategy_optimization {opt_id}: could not record the end of run "
                             f"{run_token}: {e}; a later resume will judge its process instead")
        db.close()


# ---------------------------------------------------------------------------
# Bypass-expert detection (piece 1c)
# ---------------------------------------------------------------------------
def _is_bypass_expert(backtest_cfg: Dict[str, Any]) -> bool:
    """True iff ANY expert named in the daily backtest_cfg declares ``bypasses_classic_rm``.

    Resolves each expert class name through the daily handler's ``_SUPPORTED_EXPERTS`` map and
    reads the class-level marker (``getattr(cls, 'bypasses_classic_rm', False)``). A bypass
    expert (e.g. FactorRanker) rebalances to target weights via its own portfolio manager, so
    the optimizer must drop the tp/sl/cond:*/exit:* namespaces and search only model:*.

    Only the ``daily`` engine has the expert-aware bypass concept; the ML engine path is never
    a bypass. An unresolvable / unknown class is treated as NON-bypass (the validating handler
    rejects unknown experts at run time — this stays defensive and never raises here).
    """
    if backtest_cfg.get("engine", "daily") != "daily":
        return False
    import importlib

    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS

    for spec in backtest_cfg.get("experts", []) or []:
        class_name = spec.get("class") if isinstance(spec, dict) else spec
        module_path = _SUPPORTED_EXPERTS.get(class_name)
        if not module_path:
            continue
        try:
            module = importlib.import_module(module_path)
            expert_cls = getattr(module, class_name)
        except Exception:  # noqa: BLE001 — never let detection raise; default to non-bypass
            continue
        if bool(getattr(expert_cls, "bypasses_classic_rm", False)):
            return True
    return False


def _max_remote_slots_for_experts(backtest_cfg: Dict[str, Any]) -> Optional[int]:
    """Remote dispatcher slot cap for this run, from ``BA2_MAX_REMOTE_SLOTS``.

    *backtest_cfg* is unused (kept for call-site stability) — the cap used to also be resolved
    PER EXPERT, from a ``max_remote_worker_slots`` class attribute (e.g. FMPSenateTraderWeight
    declared 3). Removed 2026-08-27: how many concurrent remote dispatcher slots
    ``DistributedEvaluator`` may engage per worker before a memory-heavy trial risks OOM-ing that
    box is a property of the RUN (box size, worker capacity, measured per-trial footprint on that
    day) — not of the expert's Python class, which would need a code change + deploy to retune and
    invited exactly one expert (Senate) hardcoding a number nothing else needed to. The grid
    driver that actually knows the trial shape sets this env var instead (see
    tools/grid_goal2020_matrix3.sh's ``ds_remote_slots_for``/``SENATE_REMOTE_SLOTS`` for the
    established pattern). Returns None (uncapped — use each worker's full reported capacity) when
    unset.
    """
    import os as _os

    _env = _os.environ.get("BA2_MAX_REMOTE_SLOTS")
    if not _env:
        return None
    try:
        cap = int(_env)
    except ValueError:
        return None
    return cap if cap > 0 else None


# ---------------------------------------------------------------------------
# The Phase-2 seam (the GA fitness target)
# ---------------------------------------------------------------------------
def _build_hoisted_state(backtest_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Compute the param-INDEPENDENT pass ONCE per run (determinism lever 2).

    For the daily engine, the param-independent input is the fixed price/indicator
    cache the per-trial ``run_daily_backtest`` preloads over the (start,end) window.
    The cache content is identical across trials for a fixed (instruments, date range),
    so the hoisted state here just carries the resolved backtest_cfg through to the
    trial runner; the engine's intrinsic seeding makes each trial deterministic.

    NOTE (perf-todo, not a correctness issue): the current Phase-2 runner re-preloads
    the AsOfPriceSource per call. A future optimization can pre-build and reuse the
    AsOfPriceSource bundle here; until then this is an explicit known perf-todo.

    SCREENER: when the run optimizes screener settings (``backtest.screener_opt`` present)
    the parquet metric store is loaded ONCE here to warm the per-worker memo (so every trial's
    per-day filter reads it in-memory), and the store path + base settings + scan cadence are
    stashed for ``_build_daily_trial_config`` to weave into each individual's runtime block.

    Returns an opaque dict consumed by ``_run_trial_backtest``.
    """
    hoisted: Dict[str, Any] = {"backtest_cfg": backtest_cfg}
    screener_opt = backtest_cfg.get("screener_opt")
    if screener_opt:
        from ba2_providers.screener import metric_store as _ms

        from ba2_common.core.ohlcv_history import resolve_job_history_source as _job_history_source
        _ms.require_store_history_source(screener_opt["store"], _job_history_source(backtest_cfg))
        _ms.load_store(screener_opt["store"])  # warms the per-worker memo
        hoisted["screener_store"] = screener_opt["store"]
        hoisted["screener_base"] = screener_opt.get("base_settings", {})
        hoisted["screener_cadence_days"] = int(screener_opt.get("cadence_days", 7))  # default weekly
        # BYPASS experts (e.g. FactorRanker) build their DYNAMIC universe from the metric store by
        # reading universe_source / screener_store / screener_* off their OWN settings — NOT the
        # classic ``screener_runtime`` entry gate. When the launcher tags this run for a bypass
        # expert, push those settings onto the expert's per-trial config (see _build_daily_trial_config).
        hoisted["screener_apply_to_expert_settings"] = bool(
            screener_opt.get("apply_to_expert_settings")
        )
        # GATE-ONLY mode (options grid max-stock-price): the store rides along PURELY as a
        # per-bar entry gate — _build_daily_trial_config skips its candidate-bound universe
        # restriction so the static run universe is kept byte-identical.
        hoisted["screener_gate_only"] = bool(screener_opt.get("gate_only"))
        hoisted["screener_declared_ranges"] = screener_opt.get("declared_ranges")
        # GATE-ONLY wheel filters (the option matrix, ``--screener-gate-wheel-panel``): the daily panel the trend /
        # quality genes read, refused here (before any trial) when it cannot serve the window. The keys are distinct
        # from the panel GATE's (``panel`` / ``criteria_version``): the run stays a weekly-gate, static-universe run.
        if screener_opt.get("wheel_panel"):
            if not screener_opt.get("gate_only"):
                raise ValueError("screener_opt.wheel_panel belongs to a gate-only block (--screener-gate-store)")
            from ba2_providers.screener import live_sim as _lsw
            _wpath = _lsw.resolve_panel_path(screener_opt["wheel_panel"])
            _lsw.require_panel(_wpath, str(backtest_cfg["start_date"])[:10], str(backtest_cfg["end_date"])[:10],
                               expect_fp=screener_opt["wheel_panel_fingerprint"])
            from app.services.backtest.screener_gate import get_panel as _get_panel_w
            _get_panel_w(_wpath, screener_opt["wheel_panel_fingerprint"],
                         history_source=_job_history_source(backtest_cfg))   # warms the per-worker memo
            hoisted["screener_wheel_panel"] = _wpath
            hoisted["screener_wheel_panel_fp"] = screener_opt["wheel_panel_fingerprint"]
        # OPTION jobs: the screen is restricted to a fixed candidate list BEFORE the max_stocks cut (the panel gate's
        # valid mask); the symbols are on the run config, so every trial, re-run and worker applies the same list.
        _restr = screener_opt.get("universe_restriction")
        if _restr is not None:
            if not (isinstance(_restr, dict) and _restr.get("symbols")):
                raise ValueError("screener_opt.universe_restriction must be {'symbols': [non-empty list], ...}")
            if not (screener_opt.get("criteria_version") or screener_opt.get("panel")):
                raise ValueError("screener_opt.universe_restriction needs the daily-panel gate (criteria_version/panel): "
                                 "the legacy weekly store gate cannot apply it")
            hoisted["screener_universe_restriction"] = [str(x).upper() for x in _restr["symbols"]]
        # LIVE-SIMULATION gate (criteria live-daily-v2): the run carries the criteria version and the daily
        # panel it was launched against.  A panel that does not cover the window, or was built under another
        # definition, REFUSES here -- before any trial -- with the list of what is missing.
        if screener_opt.get("criteria_version") or screener_opt.get("panel"):
            from ba2_providers.screener import live_sim as _ls
            if screener_opt.get("criteria_version") != _ls.CRITERIA_VERSION:
                raise ValueError(f"screener_opt.criteria_version {screener_opt.get('criteria_version')!r} != the "
                                 f"simulated {_ls.CRITERIA_VERSION!r}: a job is only resumed or re-run under the "
                                 f"definition it was launched with")
            if screener_opt.get("behaviour") != _ls.POST_FIX.name:
                raise ValueError(f"screener_opt.behaviour {screener_opt.get('behaviour')!r} != {_ls.POST_FIX.name!r}")
            # the stored reference is RELATIVE to the cache root: resolve it on THIS machine
            panel_path = _ls.resolve_panel_path(screener_opt["panel"])
            _ls.require_panel(panel_path, str(backtest_cfg["start_date"])[:10], str(backtest_cfg["end_date"])[:10],
                              expect_fp=screener_opt["panel_fingerprint"])
            from app.services.backtest.screener_gate import get_panel
            get_panel(panel_path, screener_opt["panel_fingerprint"],
                      history_source=_job_history_source(backtest_cfg))   # warms the per-worker (memory-mapped) memo
            hoisted["screener_panel"] = panel_path
            hoisted["screener_panel_fp"] = screener_opt["panel_fingerprint"]
            hoisted["screener_criteria"] = screener_opt["criteria_version"]
    return hoisted


def _run_trial_backtest(
    backtest_cfg: Dict[str, Any],
    hoisted: Dict[str, Any],
    decoded: Dict[str, Any],
) -> Dict[str, Any]:
    """Run ONE deterministic backtest with the decoded trial params; return results dict.

    The default (and the design's first-class path) is the Phase-2 SYNCHRONOUS daily
    runner (``daily_backtest_handler.run_daily_backtest``) for ba2-expert strategies with
    multi-asset classic RM. The decoded trial params are injected per the Replan seam:
      * ``decoded['expert_overrides']`` (model:* keyed by the REAL ba2 setting names, incl.
        RM sizing such as ``risk_per_trade_pct``) is MERGED into each expert's settings dict
        (the engine feeds settings to ``_process``; the RM reads its sizing params off the
        expert via ``get_setting_with_interface_default``);
      * ``decoded['entry_rules']`` / ``decoded['exit_rules']`` are the substituted TradeRule
        lists (unified rule model, migration 028) — the engine seeds the ENTER_MARKET /
        OPEN_POSITIONS rulesets 1:1 from them.

    The legacy ML-expert single-asset path (``backtest_handler.run_backtest``) is kept as a
    lazily-imported fallback for ``engine == 'ml'`` so it never pulls torch unless explicitly
    requested.
    """
    engine = backtest_cfg.get("engine", "daily")
    if engine == "daily":
        from app.services.backtest.daily_backtest_handler import run_daily_backtest

        # The serial GA path: a FITNESS trial, never persisted from here.
        config = _build_daily_trial_config(backtest_cfg, decoded, hoisted,
                                           option_trade_records=False)
        return run_daily_backtest(config)

    if engine == "ml":
        return _run_ml_trial_backtest(backtest_cfg, decoded)

    raise ValueError(
        f"Unknown backtest engine: {engine!r} (valid: 'daily', 'ml')"
    )


def _market_condition_trial_pins(backtest_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The two derived market-condition keys for a trial config, from a run config in any shape.

    Its own function because ``_build_daily_trial_config`` is a WHITELIST: a knob that is not
    written here is inert however correctly it was parsed upstream.

    The PROFILES are not a knob of this dict's own: since Task 12 they come from the expert
    setting ``market_condition_profile``, which rides inside ``experts[i]["settings"]`` -- copied
    wholesale by the whitelist, so it cannot be dropped the way a run-level key can. They are
    still WRITTEN OUT here, derived, because ``install_backtest_market_conditions`` and every
    stored-config consumer read the resolved list, and because a trial config that carries both
    is checked for agreement by ``market_condition_pins`` on the way in.
    """
    from app.services.backtest.seam_wiring import market_condition_pins

    profiles, manifests = market_condition_pins(backtest_cfg, required=False)
    return {"market_condition_profiles": profiles, "market_condition_manifests": manifests}


def _decision_time_missing(results: Dict[str, Any]) -> Dict[str, Any]:
    """``{"dt_missing": {"entry": n, "manage": n}}`` when a trial had scheduled sessions with no
    bar at the scheduled time (e.g. 15:30 on a half day), else ``{}``."""
    counts = ((results or {}).get("decision_time") or {}).get("sessions_without_decision_bar")
    if counts and any(counts.values()):
        return {"dt_missing": {"entry": int(counts["entry"]), "manage": int(counts["manage"])}}
    return {}


def _warn_decision_time_missing(opt_name: str, all_results: list) -> None:
    """ONE job-level WARNING aggregating the per-trial counters (engines log them at DEBUG)."""
    hit = [r["dt_missing"] for r in all_results if isinstance(r, dict) and r.get("dt_missing")]
    if hit:
        logger.warning(
            f"[{opt_name}] {len(hit)} of {len(all_results)} trials had scheduled sessions with NO "
            f"bar at the scheduled decision time (e.g. 15:30 on a 13:00 half day: no decision, "
            f"no entry): per-trial entry/manage sessions skipped, total "
            f"{sum(h['entry'] for h in hit)}/{sum(h['manage'] for h in hit)}")


def _schedule_times_from_decoded(decoded: Dict[str, Any]) -> Optional[Dict[str, List[str]]]:
    """The ENTRY and the MANAGE schedule's ``times`` a decoded genome stands for (None without a time
    gene). The ONE place the two are derived: the single ``schedule:time`` gene drives both with one
    value; the split genes (goal2027 2.4, ``schedule:entry_time`` / ``schedule:manage_time``) give each
    its own. Nothing else assumes they are equal."""
    gene_time = decoded.get("schedule_time")
    entry, manage = decoded.get("schedule_entry_time"), decoded.get("schedule_manage_time")
    if gene_time and (entry or manage):
        raise ValueError("schedule:time and the split schedule:entry_time / schedule:manage_time genes "
                         "are mutually exclusive")
    if gene_time:
        return {"entry": [gene_time], "manage": [gene_time]}
    if entry or manage:
        if not (entry and manage):
            raise ValueError("a split decision-time genome needs both entry_time and manage_time")
        return {"entry": [entry], "manage": [manage]}
    return None


def _build_daily_trial_config(
    backtest_cfg: Dict[str, Any],
    decoded: Dict[str, Any],
    hoisted: Optional[Dict[str, Any]] = None,
    *,
    option_trade_records: bool,
    stored_row: bool = False,
) -> Dict[str, Any]:
    """Assemble the ``run_daily_backtest`` config for one trial from the run-level
    backtest_cfg + the decoded trial params.

    ``stored_row`` (keyword, default False = a NEW run): True when ``backtest_cfg`` is the block of
    an optimization that was STORED (a re-run, a TOP-N rebuild, an inspection tool). A stored block
    that states no entry time predates the field and legitimately ran at the legacy first-bar time
    (``entry_times_for``, which a NEW intraday run without a time refuses instead of guessing).

    ``option_trade_records`` (REQUIRED, keyword, no default -- every caller states it): whether
    an OPTION run's trade rows carry the option trade record (entry/exit snapshots, BT/live
    parity plan Part C4). ``False`` for a GA FITNESS trial -- the rows stay the pre-record shape
    (plus the recorded ``exit_reason``) so nothing grows on the hot path; ``True`` for anything
    whose rows are PERSISTED (top-N, re-runs, the final generation whose full results become
    top-N rows). It changes the output SHAPE only -- never a decision, a fill or the fitness
    (pinned by test) -- and is not part of any job or trial identity.

    The expert settings the engine feeds to ``_process`` are merged with the decoded
    expert_overrides (model:* numeric decision settings). RM sizing is part of that set:
    it is optimized through ``model:*`` keyed by the REAL ba2 setting names (e.g.
    ``risk_per_trade_pct``), so the classic RM sizes against the trial's risk config
    with no separate mapping needed.

    BYPASS expert (piece 1c): for an expert that declares ``bypasses_classic_rm``, ``bypass``
    below gates the screener-settings wiring further down — it has no tp/sl implications since
    entry TP/SL rides on ``entry_rules`` (Strategy.entry_actions), not a bespoke gene.
    """
    from app.services.strategy_param_space import pinned_rm_toggles
    from ba2_common.core.factor_ranker_topn import repair_fr_top_n_below_pool

    bypass = _is_bypass_expert(backtest_cfg)
    # RUN-LEVEL POLICY (design doc §3.2, atr_grid_2027): a persisted
    # backtest_cfg['rm_toggles_unpinned'] relaxes INERT_RM_TOGGLES for exactly the keys it names
    # (only "use_atr_stop" may ever appear -- see pinned_rm_toggles). Absent/empty (every run
    # before this policy existed, and every --rm-toggle-policy pinned run) resolves to
    # INERT_RM_TOGGLES unchanged, so this is byte-identical to before for the default case.
    _pinned_toggles = pinned_rm_toggles(backtest_cfg.get("rm_toggles_unpinned"))
    # RUN-LEVEL OPT-IN (operator decision 2026-09-29, "ranking inert" trap -- see
    # repair_fr_top_n_below_pool's docstring): a persisted backtest_cfg['fr_top_n_below_pool']
    # repairs a FactorRanker screener trial whose decoded top_n >= screener_max_stocks (the
    # factor weights would otherwise have zero effect on which names are held). Absent/False
    # (every run before this flag existed) is a no-op -- byte-identical to before.
    _fr_topn_below_pool = bool(backtest_cfg.get("fr_top_n_below_pool"))
    overrides = dict(decoded.get("expert_overrides") or {})

    # OPTIONS seam (parity with the single-run path daily_backtest_handler._build_config):
    # if the decoded trial's exit rules name an OPTION action, derive the offline options-cache
    # path so run_daily_backtest builds + injects the HistoricalOptionsProvider for THIS trial
    # — without it the option rule can't fetch a chain and the option genes have no effect.
    # An explicit run-level backtest_cfg['options_cache_db'] is forwarded as-is (e.g. a fixture
    # cache pinned by the caller); otherwise it is derived from the decoded option rules.
    # Equity-only trials -> options_cache_db stays None -> byte-identical to the prior behaviour.
    from app.services.backtest.daily_backtest_handler import (
        strategy_uses_options,
        default_options_cache_db,
        validate_options_window,
        backtest_options_provider,
    )

    # A pure-option ENTRY (the enter_market ruleset fires an option action directly, no equity leg)
    # is carried run-level on backtest_cfg['entry_action'] and is also an options run — include it in
    # the options-seam detection so the cache is derived even when no EXIT rule names an option.
    entry_action = backtest_cfg.get("entry_action")
    options_cache_db = backtest_cfg.get("options_cache_db")
    if not options_cache_db and strategy_uses_options(
        {"exit_rules": decoded.get("exit_rules"), "entry_action": entry_action}
    ):
        options_cache_db = default_options_cache_db()
    # WHICH store serves the trial is a RUN-level choice, carried on backtest_cfg (a GA
    # population must not straddle two stores). RESOLVED HERE, ON THE MASTER, and written into
    # the trial config below rather than forwarded verbatim: a distributed trial ships only
    # {config, fitness_metric, cache_root, inmem_trades} (worker_client.run_trial), so a store
    # chosen via BACKTEST_OPTIONS_STORE never reached the worker and the worker silently
    # re-resolved to the sqlite default — a whole grid scored against the wrong vendor's
    # history while every log on the master said parquet. Absent + no env -> sqlite, so an
    # equity-only or pre-existing options job is unchanged.
    from app.services.backtest.options_store import resolve_options_store

    options_store = resolve_options_store(backtest_cfg)
    validate_options_window(backtest_cfg["start_date"], bool(options_cache_db),
                            backtest_options_provider(backtest_cfg))
    # The OHLCV history this trial reads (fmp | alpaca): the run's stamp, resolved HERE and written
    # into the trial config below (this dict is a whitelist; a distributed trial ships only the
    # config). A stored block without the stamp predates the switch and resolves to fmp. An option
    # trial on any other source refuses before it starts (ThetaData strikes are as-traded and the
    # split-basis converter reads FMP's calendar).
    from app.services.backtest.history_source import refuse_option_job_on_unsupported_source
    history_source = resolve_job_history_source(backtest_cfg)
    estimates_source = _estimates_source_mod.resolve_job_estimates_source(backtest_cfg)   # no default: the job names it
    refuse_option_job_on_unsupported_source(
        {OHLCV_HISTORY_SOURCE_KEY: history_source},
        uses_options=bool(options_cache_db) or strategy_uses_options(
            {"exit_rules": decoded.get("exit_rules"), "entry_rules": decoded.get("entry_rules"),
             "entry_action": entry_action}),
        where="_build_daily_trial_config")

    # BYPASS-expert screener wiring: a bypass expert (e.g. FactorRanker) builds its DYNAMIC
    # universe from the fast metric_store by reading ``universe_source`` / ``screener_store`` /
    # ``screener_*`` off its OWN settings — it does NOT consult the classic ``screener_runtime``
    # entry gate (which only affects the classic entry-gate path). So when the run is tagged to
    # apply the screener to the bypass expert's settings, push the store path + universe_source +
    # the decoded per-individual screener genes onto that expert's per-trial settings so the GA
    # optimizes its screener thresholds each generation. (The screener_overrides keys are the
    # ``screener_*``-prefixed names FactorRanker._metric_store_settings() translates.) For
    # non-bypass / non-screener runs this dict is empty and nothing changes.
    # PER-RUN exclusion (launcher ``--exclude-symbols``, persisted as
    # backtest_cfg['excluded_instruments'] -- see ba2test_launcher._apply_exclude_symbols). The
    # launcher already removed these from backtest_cfg['enabled_instruments'], which covers the
    # CLASSIC (non-bypass) entry-gate path (screener_candidate below is intersected with
    # enabled_instruments). A BYPASS expert's screener-mode universe (FactorRanker
    # universe_source=screener) does NOT consult enabled_instruments at all -- it resolves
    # straight off the metric store (see FactorRanker._resolve_universe_source) -- so it needs
    # the exclusion pushed onto its own settings below.
    excluded_instruments = list(backtest_cfg.get("excluded_instruments") or [])

    bypass_screener_settings: Dict[str, Any] = {}
    if (
        bypass
        and hoisted
        and hoisted.get("screener_store")
        and hoisted.get("screener_apply_to_expert_settings")
    ):
        bypass_screener_settings = {
            "universe_source": "screener",
            "screener_store": hoisted["screener_store"],
            # Base (run-level, non-optimized) screener settings overlaid with the per-individual
            # decoded screener genes — same precedence as the classic screener_runtime path.
            **(hoisted.get("screener_base") or {}),
            **(decoded.get("screener_overrides") or {}),
        }
        if excluded_instruments:
            bypass_screener_settings["excluded_symbols"] = excluded_instruments

    # Merge the per-trial overrides into each expert spec's settings (do NOT mutate the
    # run-level backtest_cfg — build fresh spec dicts). The bypass screener settings are layered
    # UNDER the model:* overrides so an explicitly-optimized expert param still wins.
    #
    # THE INERT TOGGLES ARE PINNED LAST, above even the genes. use_atr_stop and
    # regime_overlay_enabled never took effect in any run on record -- the GA passes genes as
    # integers and the old settings writer stored a bool as the JSON string "1", which the
    # reader did not read as true. coerce_bool fixed that, which means a STORED genome carrying
    # `model:use_atr_stop: 1` would now switch the feature on the moment it is decoded.
    #
    # Removing the genes from the search space (ba2test_launcher._RM_OPT) covers fresh runs, but
    # NOT this path: a re-run, a warm start or a deploy decodes the genome that is already on
    # disk, and `overrides` wins over the run-level settings two lines up. Four of the six live
    # deployed genomes carry use_atr_stop=1. Without this pin, re-running a saved backtest would
    # silently produce a DIFFERENT strategy from the one whose results are recorded on the row.
    #
    # Applied here because this is the one place every trial config is assembled -- GA, re-run,
    # robustness variant and deploy alike.
    experts_in = backtest_cfg["experts"]
    experts_out = []
    for spec in experts_in:
        if isinstance(spec, dict):
            merged_settings = dict(spec.get("settings") or {})
            merged_settings.update(bypass_screener_settings)
            merged_settings.update(overrides)
            merged_settings.update(_pinned_toggles)
            if _fr_topn_below_pool:
                merged_settings, _ = repair_fr_top_n_below_pool(merged_settings)
            experts_out.append({"class": spec["class"], "settings": merged_settings})
        else:
            merged_settings = dict(bypass_screener_settings)
            merged_settings.update(overrides)
            merged_settings.update(_pinned_toggles)
            if _fr_topn_below_pool:
                merged_settings, _ = repair_fr_top_n_below_pool(merged_settings)
            experts_out.append({"class": spec, "settings": merged_settings})

    # SCREENER runtime: when the run hoisted a metric store, this individual's EFFECTIVE screener
    # settings are base (run-level, non-optimized) overlaid with the per-individual decoded
    # screener overrides. The engine reads ``screener_runtime`` to gate entries to the per-day
    # screened universe (latest scan <= bar; cadence held between scans). Absent for non-screener
    # runs -> the engine's gating is a no-op and the config is byte-identical to before.
    screener_runtime = None
    screener_candidate: Optional[List[str]] = None
    screener_universe_guard: Optional[str] = None   # None = no per-decision universe guard applies
    if hoisted and hoisted.get("screener_store"):
        from ba2_providers.screener import metric_store as _ms
        from ba2_providers.screener.metric_store import normalize_screener_settings
        eff = {
            **(hoisted.get("screener_base") or {}),
            **(decoded.get("screener_overrides") or {}),
        }
        # NORMALIZE the effective settings to the metric store's unprefixed keys. The merged
        # base+gene dict carries ``screener_``-prefixed keys (gene namespace); without this the
        # engine's per-bar gate (metric_store.screen_universe_for_day, which reads UNPREFIXED keys)
        # silently ignored every criterion except ``market_cap_max`` — the screener-settings-opt
        # bug. This makes the optimizer gate apply the SAME criteria as the standalone/UI path.
        eff_norm = normalize_screener_settings(eff)
        # A genome outside the DECLARED ranges (warm-start seed from another job, stored pin) is refused
        # BEFORE the run, not discovered as a guard failure mid-job (universe_superset.ScreenerGenomeOutOfRange).
        from ba2_providers.screener.universe_superset import check_genes_in_declared_ranges
        if hoisted.get("screener_panel"):
            from ba2_providers.screener import live_sim as _lsx
            _lsx.require_complete_settings(eff_norm, where="trial screener settings")
        check_genes_in_declared_ranges(decoded.get("screener_overrides") or {},
                                       hoisted.get("screener_declared_ranges"), where="genome")
        screener_runtime = {
            "store": hoisted["screener_store"],
            "settings": eff_norm,
            "cadence_days": hoisted.get("screener_cadence_days", 7),
            **({"criteria_version": hoisted["screener_criteria"], "panel": hoisted["screener_panel"],
                "panel_fingerprint": hoisted["screener_panel_fp"]}
               if hoisted.get("screener_panel") else {}),
            # Defence-in-depth on the classic per-bar gate (daily_engine._screened_symbols_for_bar)
            # — see excluded_instruments above. Redundant with the enabled_instruments intersection
            # below for a non-bypass expert, but threaded through so this gate can never be the one
            # place an excluded symbol slips back in.
            "excluded_symbols": excluded_instruments,
            **({"universe_restriction": hoisted["screener_universe_restriction"]}
               if hoisted.get("screener_universe_restriction") else {}),
            **({"wheel_panel": hoisted["screener_wheel_panel"],
                "wheel_panel_fingerprint": hoisted["screener_wheel_panel_fp"]}
               if hoisted.get("screener_wheel_panel") else {}),
        }
        # CANDIDATE BOUND (non-bypass): restrict the loaded universe to the symbols THIS trial's
        # screen can EVER select over the run's VISIBLE scans (``screened_symbol_union_visible`` with
        # the trial's own eff settings: its own filters, sort AND max_stocks cut), intersected with
        # the job's static universe. The per-bar gate selects exactly a subset of this, so results
        # are IDENTICAL to loading the whole static universe -- but the engine preloads and analyses
        # only what this genome can trade (the dominant screener-opt memory + CPU cost), which is
        # what keeps the per-trial cost near the old small list's now that the static universe is the
        # true superset (``ba2_providers.screener.universe_superset``). Exact per-trial bound, no
        # gene-tightening assumption. Bypass experts keep the full static universe (they rank the
        # whole screened universe off the store themselves).
        #
        # THE INTERSECTION IS WHERE A PICK USED TO VANISH SILENTLY: a symbol the genome's gate
        # selects that is not in the static universe was dropped here (and again by the engine's
        # ``entry_universe`` filter) with nothing said. It is now loud: the engine counts every such
        # gate selection against ``enabled_instruments`` (``results["screener_universe"]``) and, under
        # the superset rule, REFUSES the run (``ScreenerUniverseRefusal``, job-fatal). A failure to
        # compute the bound propagates; it never falls back to loading the band.
        if not bypass and not hoisted.get("screener_gate_only"):
            _sd = str(backtest_cfg["start_date"])[:10]
            _ed = str(backtest_cfg["end_date"])[:10]
            if hoisted.get("screener_panel"):
                # ONE code path with the gate and the static superset (screener_gate): the same selection
                # function, "now" replaced by the session's [low, high], no max_stocks cut.
                from app.services.backtest import screener_gate as _sg
                from ba2_common.core.ohlcv_history import resolve_job_history_source as _job_hist
                _union = set(_sg.prune_symbols(
                    _sg.get_panel(hoisted["screener_panel"], hoisted["screener_panel_fp"],
                                  history_source=_job_hist(backtest_cfg)), _sd, _ed, eff_norm, excluded_instruments,
                    intraday=_is_intraday_interval(backtest_cfg.get("execution_interval")),
                    restrict_to=hoisted.get("screener_universe_restriction")))
            else:
                from app.services.backtest.history_source import load_job_store
                _df = load_job_store(hoisted["screener_store"], backtest_cfg)
                _union = set(_ms.screened_symbol_union_visible(
                    _df, _sd, _ed, eff_norm, excluded_instruments,
                    intraday=_is_intraday_interval(backtest_cfg.get("execution_interval"))))
            screener_candidate = [s for s in backtest_cfg["enabled_instruments"] if s in _union]
            # The universe guard (engine): REFUSE under the superset rule; a STORED block from before
            # the rule keeps its frozen list and only WARNS (counts + log), see rerun_handler.
            screener_universe_guard = ("refuse" if backtest_cfg.get("screener_universe_rule") == _SUPERSET_RULE_ID
                                       else "warn")

    if not isinstance(option_trade_records, bool):
        raise TypeError(f"option_trade_records must be True or False, got "
                        f"{option_trade_records!r}")

    # UNIQUE per-trial id: parallel trials each name their OWN per-run sqlite, so they never
    # collide on the same file (WinError 32 / cross-thread session). The run-level id is a base.
    import uuid as _uuid
    trial_id = f"{backtest_cfg['backtest_id']}-{_uuid.uuid4().hex[:8]}"

    # SCHEDULE-DAY genes (schedule:<day>): when the param space collected them, THIS individual's
    # decoded per-day toggles replace the run-level static days entirely — time-of-day stays
    # static (pulled from the run-level override, unaffected by the genes) since only the day
    # selection is being optimized for now.
    base_run_sched = backtest_cfg.get("run_schedule_override")
    manage_schedule_override = backtest_cfg.get("manage_schedule_override")
    gene_times = _schedule_times_from_decoded(decoded)
    if decoded.get("schedule_days") or gene_times:
        days = decoded.get("schedule_days") or (base_run_sched or {}).get("days")
        if not days:
            raise ValueError("a decision-time gene needs the run's entry days (schedule:<day> "
                             "genes or a run_schedule_override with days): refusing to guess")
        run_schedule_override = {
            "days": days,
            # THE DECISION-TIME GENE wins; else the run-level time when the run states one; else
            # the shared default decision time (a new run only: stored rows reconstruct through
            # schedule_genes with their own time).
            "times": (gene_times["entry"] if gene_times
                      else entry_times_for((base_run_sched or {}).get("times"), stored_row=stored_row,
                                           intraday=_is_intraday_interval(backtest_cfg.get("execution_interval")))),
        }
    else:
        run_schedule_override = base_run_sched
    if gene_times:
        # The open-positions MANAGE pass is retimed from the same gene (live deploys both
        # schedules at the one stored time; see tools/import_deploy_payload.py). Days stay the
        # run's own.
        if not (manage_schedule_override or {}).get("days"):
            raise ValueError("a decision-time gene needs backtest.manage_schedule_override with "
                             "days to retime: refusing to leave the manage pass on another time")
        manage_schedule_override = {"days": dict(manage_schedule_override["days"]),
                                    "times": gene_times["manage"]}

    return {
        "backtest_id": trial_id,
        # Which OHLCV history the trial reads (see above). In the whitelist: a key missing here is
        # silently dropped and the trial would read the legacy history whatever the job says.
        OHLCV_HISTORY_SOURCE_KEY: history_source,
        ESTIMATES_SOURCE_KEY: estimates_source,      # whitelist: a dropped key would refuse in the engine
        "name": backtest_cfg.get("name", f"opt-trial-{trial_id}"),
        "start_date": backtest_cfg["start_date"],
        "end_date": backtest_cfg["end_date"],
        "enabled_instruments": (
            list(screener_candidate) if screener_candidate is not None
            else list(backtest_cfg["enabled_instruments"])
        ),
        "experts": experts_out,
        "initial_capital": float(backtest_cfg["initial_capital"]),
        # Carried WHOLE (not rebuilt key by key), so every account knob the run states reaches
        # the trial's BacktestAccount -- including ``short_borrow_rate_pa`` (plan 2026-09-24 S4),
        # which the account reads from here and results echo. Rebuilding this block key by key
        # would reintroduce the whitelist trap for all of them (test_short_borrow_cost pins it).
        "account_settings": backtest_cfg["account_settings"],
        "warmup_days": int(backtest_cfg["warmup_days"]),
        "seed": int(backtest_cfg["seed"]),
        "subtype": backtest_cfg.get("subtype"),
        # Cadence (weekly entry) + intraday fill clock carry through to each trial's engine.
        "run_schedule_override": run_schedule_override,
        "manage_schedule_override": manage_schedule_override,
        "execution_interval": backtest_cfg.get("execution_interval", "1d"),
        # Per-trade profit cap (% of cost basis): the GA ranks on the ADJUSTED fitness so one
        # lucky, non-reproducible mega-winner can't win the search. None = no cap. Carried from
        # the run-level optimize backtest block into every trial.
        "profit_cap_pct": backtest_cfg.get("profit_cap_pct"),
        # Portfolio-share cap (% of net profit any single trade may contribute) — same robustness
        # role as profit_cap_pct, bounding one trade's share of TOTAL return. Carried per-trial.
        "profit_share_cap_pct": backtest_cfg.get("profit_share_cap_pct"),
        # Optional trade-frequency fitness scale (down-weight statistically thin few-trade configs).
        "fitness_trade_scale": backtest_cfg.get("fitness_trade_scale"),
        "fitness_trade_scale_cap": backtest_cfg.get("fitness_trade_scale_cap"),
        "fitness_trade_scale_target": backtest_cfg.get("fitness_trade_scale_target"),
        # Optional win-rate fitness factor (2 * win_rate_fraction; 50% win = 1.0x break-even).
        "fitness_win_rate_factor": backtest_cfg.get("fitness_win_rate_factor"),
        # Spread-STRESS level (bps). This dict is a WHITELIST -- it rebuilds the per-trial config
        # key by key rather than copying backtest_cfg -- so a knob missing HERE is silently dead
        # no matter how correctly it was parsed, stored and echoed upstream. That is exactly what
        # happened on the first stressed grid: --stress-spread-bps reached the optimize process
        # and the run config, but never the trial config, so build_results echoed 0.0 and every
        # "stressed" job was scored unstressed.
        "stress_spread_bps": backtest_cfg.get("stress_spread_bps"),
        # Robustness-adjusted ranking (concentration + monte carlo + spread). Must be listed HERE
        # for the same reason as the line above -- this dict is a whitelist, so a knob absent from
        # it is inert while every log upstream still claims the run is robustness-ranked.
        "robust_fitness": backtest_cfg.get("robust_fitness"),
        # RUN-LEVEL trade-frequency objective (grid 2's lower floor for the long-dated option
        # keys, ba2test_launcher._apply_option_trade_floor). Same whitelist reason as the two
        # lines above: omitted here, the floor would be parsed, stored, echoed by the launcher
        # and then silently replaced per trial by the expert/platform default -- every
        # long-dated genome disqualified by a floor the run had explicitly lowered, with
        # nothing in any log to say so. None (every existing job) leaves
        # ``_car_trade_thresholds_for_experts`` on its expert/default resolution exactly.
        "car_hard_min_trades_per_year": backtest_cfg.get("car_hard_min_trades_per_year"),
        "car_min_trades_per_year": backtest_cfg.get("car_min_trades_per_year"),
        # Per-calendar-year trade floor override (strategy_fitness._year_gate); same whitelist reason.
        "car_min_trades_each_year": backtest_cfg.get("car_min_trades_each_year"),
        # Optimizer-decoded TradeRule lists (unified rule model, migration 028): the engine
        # seeds the ENTER_MARKET / OPEN_POSITIONS rulesets 1:1 from these (one EventAction per
        # rule, all actions + continue_processing verbatim; disabled rules/actions already
        # pruned by decode_params).
        "entry_rules": decoded.get("entry_rules"),
        "exit_rules": decoded.get("exit_rules"),
        # Pure-option ENTRY action (no equity leg): forwarded run-level so daily_backtest_handler.
        # _build_experts seeds the enter ruleset with it. None for equity strategies (unchanged).
        "entry_action": entry_action,
        # "Allow short" -> seed the symmetric SHORT enter rule + RM sell gate (mirrors the
        # single-backtest path). Carried from the run-level optimize backtest block.
        "enable_short": bool(backtest_cfg.get("enable_short")),
        # OPTIONS seam: a non-None path here flags an options trial — run_daily_backtest builds
        # the HistoricalOptionsProvider from it and injects it into the BacktestAccount so the
        # option exit rule (and its option_strike_param/option_dte genes) can fetch a chain. None for an
        # equity-only trial (byte-identical to the prior behaviour).
        "options_cache_db": options_cache_db,
        # Run-level store selection, RESOLVED on the master (see above) so the trial config is
        # self-describing and survives the trip to a remote worker. Never None.
        "options_store": options_store,
        "options_parquet_root": backtest_cfg.get("options_parquet_root"),
        "options_risk_free_rate": backtest_cfg.get("options_risk_free_rate"),
        # SCREENER seam: the per-individual effective screener settings + store path the engine
        # uses to gate entries to the per-day screened universe. None for non-screener runs.
        "screener_runtime": screener_runtime,
        # SCREENER UNIVERSE GUARD ("refuse" | "warn" | None): whether the engine REFUSES, only
        # WARNS, or does not check that every symbol the per-decision gate selects is in this
        # run's loaded universe. In the whitelist (this dict is rebuilt key by key).
        "screener_universe_guard": screener_universe_guard,
        **({"screener_static_universe": list(backtest_cfg["enabled_instruments"])}
           if screener_universe_guard and screener_candidate is not None else {}),
        # MARKET-CONDITION entry gates (design 2026-09-15 sections 4.1/4.5). Same whitelist reason
        # as stress_spread_bps and robust_fitness above -- this dict rebuilds the trial config key
        # by key, so a knob missing HERE is inert however correctly it was parsed upstream. Both
        # keys are load-bearing and neither can stand without the other:
        #   * ``market_condition_profiles`` decides whether the resolver is installed at all.
        #     Empty, install_backtest_market_conditions REFUSES a run whose rules carry market
        #     leaves (rather than letting every gate read no_context and place zero entries).
        #   * ``market_condition_manifests`` pins the prepared snapshot PER PROFILE that every
        #     trial of the run reads. Missing one on an optimizer trial, the seam raises:
        #     computing 128-session indicators per trial, per worker, off whatever each host's
        #     cache holds is not a fallback (section 4.5), and a feature-cache miss must never
        #     become a fitness value.
        #   Decoded through the ONE reader of both shapes, so a genome persisted before Task 10
        #   (singular ``market_condition_profile``/``_manifest``) re-runs unchanged.
        **_market_condition_trial_pins(backtest_cfg),
        # STAGE-2 STYLE record (ba2test_launcher, plan 2026-09-25 Task 7): the resolved style
        # spec (members, overrides, price-cap policy, content sha, source path) a style job was
        # built from. Same whitelist reason as above: carried so every trial, re-run and top-N
        # persist of a style job says which style it is. Written ONLY when the run has one, so
        # every other trial config keeps its exact shape. (Its member-scoped assigned-stock
        # hold, ``hold_assigned_stock_tags``, rides in ``account_settings``, carried whole.)
        **({"option_style": backtest_cfg["option_style"]}
           if "option_style" in backtest_cfg else {}),
        # SPY regime gates (--benchmark-regime-gates): the run-level opt-in the backtest handler
        # reads to build and publish the SPY regime calendar. Written ONLY when on, so the trial
        # config of every existing run stays key-for-key identical. The calendar itself is NOT
        # shipped: each worker builds it from its own local cache, like StressedCalendar.
        **({"benchmark_regime_gates": True} if backtest_cfg.get("benchmark_regime_gates") else {}),
        # This config was assembled by the OPTIMIZER (GA trial, re-run, robustness variant or
        # top-N persist), not by the single-backtest path. The market-condition seam reads it to
        # tell "a research run may compute on a miss" from "a search may not".
        "_ga_trial": True,
        # OUTPUT SHAPE (see the docstring): whether option trade rows carry the trade record.
        # In the whitelist because a knob missing here is dead; read by run_daily_backtest,
        # which REFUSES an options run that does not state it.
        "option_trade_records": option_trade_records,
    }


def _run_ml_trial_backtest(
    backtest_cfg: Dict[str, Any], decoded: Dict[str, Any]
) -> Dict[str, Any]:
    """Legacy ML-expert single-asset adapter (``backtest_handler.run_backtest``).

    Lazily imported so torch is only pulled when ``engine == 'ml'`` is explicitly
    requested with a real model/datasets present.
    """
    from app.services.backtest_handler import run_backtest, _empty_results
    import pandas as pd

    db = SessionLocal()
    try:
        from app.models import Dataset, TrainedModel

        model = db.query(TrainedModel).filter(
            TrainedModel.id == backtest_cfg["model_id"]
        ).first()
        pred = db.query(Dataset).filter(
            Dataset.id == backtest_cfg["prediction_dataset_id"]
        ).first()
        exe = db.query(Dataset).filter(
            Dataset.id == backtest_cfg["execution_dataset_id"]
        ).first()
        if not (model and pred and exe):
            return _empty_results(float(backtest_cfg.get("initial_capital", 10000.0)))
        pred_df = pd.read_csv(pred.file_path)
        exec_df = pd.read_csv(exe.file_path)
        for df in (pred_df, exec_df):
            if "Date" in df.columns:
                df["Date"] = pd.to_datetime(df["Date"])
        # The legacy 'ml' engine was explicitly OUT OF SCOPE for the entry-actions migration
        # AND for the unified rule model (migration 028): the Strategy no longer stores the
        # condition trees this engine consumes, so this path runs the STATIC historical
        # defaults (5.0/2.0 bracket, no optimizer-substituted trees) — the same values
        # backtest_handler.run_backtest's single-run path uses. Condition/rule genes have no
        # effect on 'ml'-engine trials (they already effectively didn't).
        strategy_params = {
            "initial_tp_percent": 5.0,
            "initial_sl_percent": 2.0,
        }
        return run_backtest(
            model=model,
            pred_df=pred_df,
            exec_df=exec_df,
            strategy_params=strategy_params,
            initial_capital=float(backtest_cfg.get("initial_capital", 10000.0)),
            position_sizing_type=backtest_cfg.get("position_sizing_type", "percent"),
            position_sizing_value=backtest_cfg.get("position_sizing_value", 10.0),
            commission=backtest_cfg.get("commission", 0.0),
            slippage=backtest_cfg.get("slippage", 0.0),
            buy_entry_conditions=None,
            sell_entry_conditions=None,
            exit_conditions=None,
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# brute force + checkpoint persistence
# ---------------------------------------------------------------------------
def _brute_force_combos(param_space: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every combination of the stepped ranges, in ``itertools.product`` order over the space's
    key order. THE order of a brute-force search: the serial loop walks it, the batched path
    reports and tie-breaks in it."""
    import itertools

    axes: Dict[str, list] = {}
    for name, spec in param_space.items():
        vals, v = [], spec["min"]
        while v <= spec["max"] + 1e-9:
            vals.append(int(round(v)) if spec["type"] == "int" else round(v, 10))
            v += spec["step"]
        axes[name] = vals
    names = list(axes.keys())
    return [dict(zip(names, combo)) for combo in itertools.product(*(axes[n] for n in names))]


def _evaluate_brute_force_batch(
    combos: List[Dict[str, Any]],
    key_for,
    batch_fitness,
    all_results: list,
) -> Dict[str, Any]:
    """Evaluate a brute-force grid as ONE batch through the GA's *batch_fitness* (local slot
    pools or DistributedEvaluator) and return ``{"best_params", "best_fitness"}`` exactly as the
    serial loop in :func:`_run_brute_force` would have found them.

    Why the result is the serial one, whatever order the trials finish in:

    * DEDUPE BY TRIAL KEY FIRST. The serial loop scores a combo whose canonical trial key it has
      already seen from the memo, without a second run or a second ``all_results`` row. A batch
      checks the memo only before dispatch, so two such combos would BOTH run. Only the first
      occurrence of each key is sent; the later ones take its fitness.
    * ``all_results`` IN PRODUCT ORDER. The batch appends rows as trials complete; the rows this
      call added are re-sorted into the first-occurrence order of their keys, which is the order
      the serial loop appends them in. (Rows a batch does not record -- a crashed trial -- are
      absent in either order.)
    * BEST BY A PRODUCT-ORDER SCAN with the serial loop's own strict ``>``: a tie keeps the
      earlier combo. The live ``best`` the batch pushes for the UI follows completion order and
      is display-only.

    Failures: inside the batch a crashed trial scores ZERO_TRADE_SENTINEL (and writes no row), a
    stalled one STALLED_SENTINEL (a ``status: stalled`` row), a fatal one aborts the job
    (_FatalTrialError). ``unmeasured`` counts the unique combos left without a measured row
    (:func:`is_measured_result`); the caller fails the job when it is non-zero, as the serial loop
    fails on the first trial error. Exact because the memo is empty when the grid's single batch
    starts: every unique key is dispatched, so a missing row means the trial did not measure.
    """
    first_pos: Dict[str, int] = {}
    unique: List[Dict[str, Any]] = []
    keys: List[str] = []
    for flat in combos:
        key = key_for(flat)
        keys.append(key)
        if key not in first_pos:
            first_pos[key] = len(unique)
            unique.append(flat)
    start = len(all_results)
    fits = batch_fitness(unique)
    added = all_results[start:]
    all_results[start:] = sorted(added, key=lambda r: first_pos.get(r.get("key"), len(unique)))
    from app.services.strategy_fitness import is_measured_result
    measured = {r.get("key") for r in all_results[start:] if is_measured_result(r)}
    unmeasured = sum(1 for flat in unique if key_for(flat) not in measured)
    best: Dict[str, Any] = {"fitness": None, "params": None}
    for flat, key in zip(combos, keys):
        fit = fits[first_pos[key]]
        if best["fitness"] is None or fit > best["fitness"]:
            best = {"fitness": fit, "params": flat}
    return {"best_params": best["params"], "best_fitness": best["fitness"],
            "unmeasured": unmeasured, "n_unique": len(unique)}


def _run_brute_force(
    opt: Any,
    db: Any,
    task_id: str,
    param_space: Dict[str, Any],
    fitness_function,
    all_results: list,
) -> Dict[str, Any]:
    """Exhaustive search over the stepped ranges (itertools.product) for tiny spaces, SERIALLY
    in this process: the path for a job with parallelIndividuals <= 1 and no worker selected.
    A job that asks for local slots or remote workers is evaluated as one batch instead (see
    _evaluate_brute_force_batch), with the same result.

    Has its own completion logic entirely separate from the GA path (no per-generation
    callback either — it's a flat loop, not generational), so the completion push below is
    this path's ONLY sync point; a brute-force run's failure path is NOT separate from the
    GA's, though: ``fitness_function`` raising here propagates straight out to
    ``handle_strategy_optimization``'s own try/except, which already routes any failure
    through the shared ``_fail()`` helper (itself already wired to push_optimization) — so no
    separate failure-push is needed here.
    """
    best = {"fitness": None, "params": None}
    for flat in _brute_force_combos(param_space):
        fit = fitness_function(flat)
        if best["fitness"] is None or fit > best["fitness"]:
            best = {"fitness": fit, "params": flat}
    opt.status = "completed"
    opt.completed_at = datetime.now()
    opt.progress = 100.0
    opt.best_params = best["params"]
    opt.best_fitness = best["fitness"]
    opt.all_results = all_results
    db.commit()
    push_optimization(opt, db)
    return {
        "status": "completed",
        "optimization_id": opt.id,
        "best_fitness": best["fitness"],
        "best_params": best["params"],
    }


def checkpoint_task_id(opt_name: Optional[str], opt_id: int) -> str:
    """The key a GA checkpoint is stored under, STABLE ACROSS RE-RUNS of the same job.

    Deliberately keyed on the optimization NAME, not its row id: re-running an interrupted job
    INSERTS a new StrategyOptimization row (the aborted goal2020 job was 248, its relaunch 249),
    so an id-keyed checkpoint could never be found by the very run that needs it. The name is what
    the grid driver already treats as job identity when it decides what to skip.

    Hashed because ``TaskQueue.task_id`` is String(50) and job names run longer than that
    (``scr-large-FMPRating-S1-goal2020-riskatr-from2022`` is 47 chars before any prefix).
    """
    import hashlib

    key = (opt_name or f"opt-{opt_id}").strip()
    return "ckpt-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]


def _checkpoint_exhausted(ckpt: dict, n_generations: int) -> bool:
    """True when a checkpoint has no work left in it.

    A checkpoint written AFTER the final generation is exhausted. A PARTIAL one written DURING
    the final generation is not -- it still has unevaluated individuals, and discarding it would
    throw away exactly the work partial checkpointing exists to save.
    """
    if not ckpt:
        return False
    gen = int(ckpt.get("generation", -1))
    if ckpt.get("partial"):
        return gen >= int(n_generations)
    return gen + 1 >= int(n_generations)


def _report_trial_result(on_result, idx: int, fitness: float) -> None:
    """Hand ONE landed trial straight back to the GA, before the batch loop moves on.

    This is what makes a mid-generation checkpoint possible: ``execute_jobs`` already yields per
    trial, but the GA used to see nothing until the whole list came back, so an interrupted
    generation looked entirely unevaluated. With this, the GA assigns fitness incrementally and
    the population is checkpointable at any instant.

    Best-effort by contract. ``on_result`` writes a checkpoint; a failing write (full disk, a
    locked DB) must never abort an otherwise healthy generation, and callers that supply no
    callback at all must pay nothing.
    """
    if on_result is None:
        return
    try:
        on_result(idx, fitness)
    except Exception as e:  # noqa: BLE001 -- progress reporting must never fail a batch
        logger.warning(f"on_result callback failed (ignored): {e}")


#: Expert settings that change what every genome SCORES without being a gene, and that a job can
#: carry or not under the SAME name -- today the launcher's ``option_fixed_settings`` (see
#: ba2test_launcher._EXPERT_OPT; a test pins that every key there is listed here). A checkpoint
#: written under DeterministicScorer macro_short_side="same" must not seed a "mirror" run: the
#: genes are identical, only their scores mean something else, so the gene-space fingerprint
#: alone cannot see it.
#:
#: Mapped to the expert's DEFAULT (pinned against get_settings_definitions by test): a value equal
#: to the default scores exactly like an absent key, so it is not folded -- an explicit "same"
#: from a UI-built config must not orphan a checkpoint written without the key.
#: ``rank_universe`` (MLForecast, strategy MLR): the ranked symbol set; the same genes score differently on another one.
#: ``yc_scale`` (DeterministicScorer, 2026-11-09): mapped to 0.005, NOT the definition's new 0.5 -- the value an
#: UNSTATED key resolves to in the backtest engine (``ba2_common.core.legacy_setting_defaults``). Every job before the
#: change ran 0.005 and keeps its fingerprint; a new job states 0.5 and can never resume a 0.005 checkpoint.
CHECKPOINT_IDENTITY_EXPERT_SETTINGS = {"macro_short_side": "same", "rank_universe": "", "yc_scale": 0.005}


def checkpoint_expert_settings_identity(backtest_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """{"<ExpertClass>.<key>": value} for every CHECKPOINT_IDENTITY_EXPERT_SETTINGS key the run's
    expert settings carry with a NON-default value. A run that carries none gets {} -- and an
    unchanged fingerprint."""
    out: Dict[str, Any] = {}
    for spec in (backtest_cfg or {}).get("experts") or []:
        if not isinstance(spec, dict):
            continue
        settings = spec.get("settings") or {}
        for key, default in CHECKPOINT_IDENTITY_EXPERT_SETTINGS.items():
            if key in settings and settings[key] != default:
                out[f"{spec.get('class')}.{key}"] = settings[key]
    return out


def _screener_identity(screener_opt: Optional[Dict[str, Any]]) -> Optional[str]:
    """``<criteria>/<behaviour>/<panel fingerprint>`` of a live-simulation screener job (None otherwise): what the gate
    DEFINES and which data it ran on are part of the job's identity."""
    so = screener_opt or {}
    if not so.get("criteria_version"):
        return None
    return f"{so['criteria_version']}/{so.get('behaviour')}/{so.get('panel_fingerprint')}"


def checkpoint_fingerprint(param_space: Dict[str, Any], ga: Dict[str, Any],
                           expert_settings: Optional[Dict[str, Any]] = None,
                           rm_toggles_unpinned: Optional[List[str]] = None,
                           screener_universe_rule: Optional[str] = None,
                           screener_criteria: Optional[str] = None,
                           ohlcv_history_source: Optional[str] = None,
                           estimates_source: Optional[str] = None,
                           option_history_source: Optional[str] = None) -> str:
    """Identity of the SEARCH ITSELF -- a checkpoint may only be resumed into a matching one.

    A GA checkpoint is a list of chromosomes plus an RNG state; both are meaningless against a
    different gene space. Adding the 4 regime-overlay genes to ``_RM_OPT`` on 2026-08-04 changed
    every classic expert's chromosome LENGTH, so an older checkpoint restored into the new space
    would misread each locus -- silent corruption, not a crash. Population size matters for the
    same reason (elitism/selection slice a fixed-length list), and generations because the
    restored counter is compared against it.

    Gene ORDER is included (not just the set): ``encode_params`` maps by position.

    ``expert_settings`` (see ``checkpoint_expert_settings_identity``) joins the payload ONLY when
    non-empty, so every run that carries none keeps the fingerprint its checkpoints already have.

    The GA's ``latticeAnchor`` joins it the same way -- ONLY when it is not the legacy ``"zero"``:
    the same chromosome decodes to a different genome under the other anchor, so a min-anchored
    search must never resume a zero-anchored checkpoint (or vice versa), while every existing
    job's fingerprint stays exactly what its checkpoints carry.

    The early-stopping minimum relative improvement joins it the same way -- ONLY when set, so a
    legacy-rule job keeps its fingerprint byte for byte. A checkpoint is not unreadable under a
    different stopping rule, but the run it continues would be a different experiment (the
    patience clock and its baseline are derived under the rule in force), so -- like any other
    fingerprint mismatch -- ``_load_checkpoint`` DISCARDS it (with a warning) and the search
    restarts from generation 0; it is never resumed under the other rule. (The grid driver's
    job-name digest carries the flag too, so in practice the checkpoint KEY already differs.)

    ``rm_toggles_unpinned`` (the ATR-grid run policy, design §3.2) joins it the same way -- ONLY
    when non-empty -- so a legacy/pinned-policy job's fingerprint is unchanged. In practice the
    gene space already differs under the policy (use_atr_stop becomes searched, the regime and
    weekend-schedule genes drop), which alone would move ``genes`` above; this is named
    explicitly so the identity does not rely on that incidental shape and so a checkpoint written
    under one policy can never be resumed into the other even if some future gene space happened
    to coincide.

    ``screener_universe_rule`` (``backtest.screener_universe_rule``, e.g. ``superset-v1``) joins it the
    same way -- ONLY when stamped, so a job from before the rule keeps its fingerprint byte for byte. The
    static universe a screener job searches over is part of its identity: a checkpoint (and the
    population of genomes in it, scored on the OLD cap-ranked top-50 list) must never be resumed into a
    run on the corrected superset universe, or the other way round.

    ``screener_criteria`` (``backtest.screener_opt.criteria_version``, e.g. ``live-daily-v2``) joins it the
    same way: the DEFINITION of what the gate selects (live-simulation daily criteria vs the old weekly store
    gate) is part of the job's identity; a checkpoint scored under one must never be resumed under the other.

    ``ohlcv_history_source`` (``backtest.ohlcv_history_source``) joins it the same way, but ONLY when it is not
    the legacy ``fmp``: the price history a genome was scored on is part of its identity, so an ``alpaca`` job
    never resumes an ``fmp`` job's checkpoint, while every job from before the switch keeps its fingerprint.
    """
    import hashlib
    import json

    payload = {
        "genes": [[name, sorted((spec or {}).items(), key=lambda kv: kv[0])]
                  for name, spec in param_space.items()],
        "population": ga.get("populationSize"),
        "generations": ga.get("generations"),
    }
    if expert_settings:
        payload["expert_settings"] = sorted(expert_settings.items())
    if rm_toggles_unpinned:
        payload["rm_toggles_unpinned"] = sorted(rm_toggles_unpinned)
    if screener_universe_rule:
        payload["screener_universe_rule"] = screener_universe_rule
    if screener_criteria:
        payload["screener_criteria"] = screener_criteria
    if ohlcv_history_source is not None and ohlcv_history_source != LEGACY_HISTORY_SOURCE:
        payload["ohlcv_history_source"] = check_history_source(ohlcv_history_source)
    if estimates_source is not None and check_estimates_source(estimates_source) != "fmp":
        # Where the analyst estimates come from is part of what a genome was scored on (fmp refuses
        # historical estimate reads, alphavantage serves point-in-time ones): a checkpoint never crosses.
        # Joined ONLY when it is not the legacy fmp, like ohlcv_history_source: every job from before the
        # setting existed read fmp, and keeps its fingerprint (resumes are not broken by the new flag).
        payload["estimates_source"] = check_estimates_source(estimates_source)
    if option_history_source is not None and check_option_history_source(option_history_source) != LEGACY_OPTION_HISTORY_SOURCE:
        # Which vendor's option history a genome was scored on is part of its identity. Joined ONLY when
        # it is not the legacy thetadata (and never for a run without a parquet option vendor, where the
        # caller passes None), so every job from before the switch keeps its fingerprint.
        payload["option_history_source"] = option_history_source
    lattice_anchor = _resolve_lattice_anchor(ga)
    if lattice_anchor != "zero":
        payload["lattice_anchor"] = lattice_anchor
    early_stop_min_rel = _resolve_early_stop_min_rel(ga)
    if early_stop_min_rel is not None:
        payload["early_stop_min_rel"] = early_stop_min_rel
    if "seedPopulation" in ga:
        # A seeded run is a different experiment from an unseeded (or differently seeded) one with the same
        # gene space: its generation-0 population differs, so a checkpoint must never cross.
        payload["seed_population"] = hashlib.sha1(json.dumps(
            ga["seedPopulation"], sort_keys=True, default=str).encode("utf-8")).hexdigest()
    blob = json.dumps(payload, sort_keys=False, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


# Relative gap between a top-N re-run's own fitness and the GA score it was chosen for, beyond
# which the two are treated as DIFFERENT STRATEGIES rather than the same one measured twice.
#
# RELATIVE, because this code ranks metrics on very different scales. 0.1% is far above the
# float-summation noise a re-run can legitimately show (pool ordering moves the last bits) and far
# below any gap a real config difference produces -- the documented screener-hoisted-state case
# moved fitness by tens of percent.
RERUN_FITNESS_TOL_REL = 1e-3

# Absolute floor so a ga_fitness of exactly 0 still compares (a relative tolerance of 0 would
# make every non-zero re-run infinitely divergent, and every zero one a division by zero).
_RERUN_FITNESS_TOL_ABS = 1e-9


def _numeric(v: Any) -> Optional[float]:
    """*v* as a float if it is a real number, else None. ``bool`` is not a number here."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def rerun_fitness_divergence(
    ga_fitness: Any, rerun_fitness: Any, *, tol_rel: float = RERUN_FITNESS_TOL_REL
) -> Optional[Dict[str, Any]]:
    """None when a re-run reproduces the score its genome was ranked on; else the discrepancy.

    A top-N genome from the GA's FINAL generation is persisted from the results the GA itself
    computed, so it agrees by construction. Any EARLIER genome is RE-RUN from a config rebuilt
    out of the STORED ``optimization_config`` with the screener hoisted state RE-DERIVED at
    re-run time -- either of which can have moved since the run. When it has, the persisted row
    carries plausible metrics for a strategy that is no longer the one that earned the fitness,
    and nothing on the row says so. (The handler already documents one such case: without
    re-applying the hoisted state "the persisted top-N silently diverge from their fitness".)

    Comparing the two numbers cannot say WHICH field drifted, but it says that one did -- which
    is the difference between a silent wrong answer and a loud one worth investigating.

    Returns ``{ga_fitness, rerun_fitness, delta, pct, tol}``. ``pct`` is None against a zero
    base. Unknown inputs (no ``ga_fitness`` on a pre-migration-030 row, a non-numeric) yield
    None: unknown is not the same as divergent, and this check must never cost a persisted row.
    """
    ga = _numeric(ga_fitness)
    rerun = _numeric(rerun_fitness)
    if ga is None or rerun is None:
        return None
    delta = rerun - ga
    tol = max(abs(ga) * float(tol_rel), _RERUN_FITNESS_TOL_ABS)
    if abs(delta) <= tol:
        return None
    return {
        "ga_fitness": ga,
        "rerun_fitness": rerun,
        "delta": delta,
        "pct": (100.0 * delta / ga) if ga else None,
        "tol": tol,
    }


# How many of the best ``all_results`` entries ride along in a checkpoint. Bounded so the
# checkpoint column cannot grow with the run: it is rewritten once per generation (and every
# ``partial_checkpoint_every`` trials on top of that), so an unbounded copy of a 40x8 search
# would mean rewriting hundreds of entries dozens of times.
#
# 20 comfortably covers the ``--save-top N`` the grids actually use (5). MEASURED on opt 489
# (186 trials): one entry is 1,949 bytes, a top-10 slice is 19 KB and the WHOLE all_results is
# 359 KB, against a checkpoint column already carrying 64 KB of population + RNG state. The
# note this replaced -- "carrying all_results would embed every trial's trades JSON" -- misread
# the schema: an entry's ``trades`` is an int COUNT, not the trade list.
CHECKPOINT_ELITE_COUNT = 20


def _elite_slice(all_results: Optional[List[Dict[str, Any]]], n: int) -> List[Dict[str, Any]]:
    """The ``n`` best entries of *all_results* by fitness, highest first.

    Never raises: a failed trial records ``fitness: None`` and must sort as worst rather than
    blowing up a checkpoint write, because a checkpoint failure costs hours of compute.
    """
    if not all_results:
        return []
    ranked = sorted(
        all_results,
        key=lambda r: (r.get("fitness") if isinstance(r.get("fitness"), (int, float)) else -1e18),
        reverse=True,
    )
    return ranked[:n]


def _seed_all_results_from_checkpoint(
    ckpt: Optional[Dict[str, Any]], all_results: List[Dict[str, Any]]
) -> None:
    """APPEND a resumed checkpoint's carried elites onto this run's ``all_results``, in place.

    Appends rather than replaces so it composes with whatever the resumed run has already
    recorded. Duplicates are harmless: ``_persist_top_backtests`` de-duplicates on rounded
    fitness, and an elite that survives into a later generation is re-recorded there anyway.

    Tolerates a missing or malformed ``top_results``: every checkpoint written before this
    change lacks the key (including the ones on disk for jobs still queued), and the worst
    acceptable outcome for a resume is the old thinner candidate pool -- never a crashed job
    that throws away the generations it was resuming.
    """
    if not isinstance(ckpt, dict):
        return
    carried = ckpt.get("top_results")
    if not isinstance(carried, list):
        return
    all_results.extend(r for r in carried if isinstance(r, dict))


def _checkpoint_verdict(db: Any, ckpt: Dict[str, Any], opt: Any,
                        lineage: Optional[List[int]]) -> Tuple[str, Any]:
    """What a starting run does with the checkpoint stored under its job name:
    ``("use", writer_row_id)``, ``("retire", why)`` or ``("refuse", why)``.

    ``lineage`` = the resume lineage under ``--resume-interrupted`` (None for a plain launch).

    | checkpoint written by                         | plain launch           | --resume-interrupted |
    |-----------------------------------------------|------------------------|----------------------|
    | this row, same run token (a retry)            | use                    | use                  |
    | the interrupted row / a row it continues      | -                      | use (strict checks)  |
    | a dead earlier run of this name, row terminal | use                    | retire               |
    | ... row still running / pending (not claimed) | refuse (claim it)      | retire               |
    | a row that is gone, or whose id was reused    | retire (orphan)        | retire               |
    | a row whose run is LIVE or cannot be judged   | refuse                 | refuse               |
    | legacy (no writer recorded)                   | use if exactly one other row of the name, else retire | retire |

    "Dead earlier run" under --resume-interrupted means another row of the name is not the one
    being resumed: impossible after assess() unless that row was retired, so its checkpoint is
    not this job's state. The caller then applies the fingerprint / identity / exhausted checks."""
    from app.services import optimization_resume as _resume
    wid = ckpt.get("optimization_id")
    if wid is None:
        if lineage is not None:
            return "retire", "names no writer (written before checkpoints did), so it cannot be " \
                             "proven to be the interrupted row's"
        w = _checkpoint_writer(db, ckpt, opt)
        if w is None:
            return "retire", "is orphaned: a legacy checkpoint with no other row of this name"
        w_status = db.query(StrategyOptimization.status).filter(StrategyOptimization.id == w).scalar()
        if w_status in _resume.INTERRUPTIBLE_STATUSES:
            return "refuse", (f"is a legacy checkpoint of optimization {w}, which is still "
                              f"{w_status!r}: continue that row with `ba2-test optimize` (it claims "
                              f"it) or give it up with {_resume.ABANDON_CMD} --id {w}")
        return "use", w
    wid = int(wid)
    if _resume.checkpoint_owned_by(db, ckpt, [wid]) is None:
        return "retire", (f"is orphaned: its writer optimization {wid} no longer exists, or that id "
                          f"now belongs to another run (run token mismatch)")
    if wid == opt.id or (lineage is not None and wid in lineage):
        return "use", wid
    state, why = _resume.judge_runner(_resume.runner_of(db, wid))
    if state != _resume.DEAD:
        return "refuse", f"belongs to optimization {wid}, whose run is {state.upper()} ({why})"
    name, status = db.query(StrategyOptimization.name, StrategyOptimization.status).filter(
        StrategyOptimization.id == wid).first()
    if lineage is None and name == opt.name:
        if status in _resume.INTERRUPTIBLE_STATUSES:
            # Continuing it here would leave that row non-terminal beside this one: it must be
            # CLAIMED first (the launcher does that for a dead row; --resume-interrupted too).
            return "refuse", (f"belongs to optimization {wid}, which is still {status!r} (its run "
                              f"is dead): continue it with `ba2-test optimize` (it claims the row) "
                              f"or give it up with {_resume.ABANDON_CMD} --id {wid}")
        return "use", wid
    return "retire", (f"was written by optimization {wid} ({name!r}), a dead run that is not this "
                      f"job's " + ("interrupted run" if lineage is not None else
                                   "previous run (it was retired)"))


def _note_discarded_checkpoint(db: Any, opt: Any, task_id: str, ckpt: Dict[str, Any],
                               why: str) -> None:
    """RETIRE a checkpoint this run will not use: its payload moves to a task row of its own
    (kept, never deleted), and this row records what, whose and why (``discardedCheckpoints``)."""
    retired = _retire_checkpoint(task_id, why)
    note = {"task_id": task_id, "retired_as": retired, "generation": ckpt.get("generation"),
            "partial": ckpt.get("partial"), "written_by": ckpt.get("optimization_id"),
            "run_token": ckpt.get("run_token"), "why": why, "at": datetime.now().isoformat()}
    opt.optimization_config = {**(opt.optimization_config or {}), "discardedCheckpoints": [
        *((opt.optimization_config or {}).get("discardedCheckpoints") or []), note]}
    db.commit()
    logger.warning(f"strategy_optimization {opt.id}: DISCARDING checkpoint {task_id} (generation "
                   f"{note['generation']}, written by optimization {note['written_by']!r}): it "
                   f"{why}. Retired (payload kept) as task {retired}; starting clean.")


def _retire_checkpoint(task_id: str, why: str) -> str:
    """Move the checkpoint stored under ``task_id`` to a new COMPLETED task row
    ``<task_id>-r<8 hex>`` (payload kept) and empty the original. Returns the new task id. Raises
    on failure: a checkpoint is never lost quietly."""
    import uuid
    db = SessionLocal()
    try:
        t = db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()
        if t is None or not t.checkpoint_data:
            raise ValueError(f"no checkpoint stored under {task_id}")
        rid = f"{task_id}-r{uuid.uuid4().hex[:8]}"
        db.add(TaskQueue(task_id=rid, task_type="strategy_optimization", name=rid,
                         description=f"RETIRED GA checkpoint of {task_id}: {why}",
                         status=TaskStatus.COMPLETED.value, checkpoint_data=t.checkpoint_data))
        t.checkpoint_data = None
        t.status = TaskStatus.COMPLETED.value
        db.commit()
        return rid
    finally:
        db.close()


def _checkpoint_writer(db: Any, ckpt: Dict[str, Any], opt: Any) -> Optional[int]:
    """The EXISTING row of this job's name whose run wrote ``ckpt`` (never ``opt`` itself), or None
    (orphaned: deleted, or retired by a resume that already continues it). A checkpoint written
    before checkpoints named their writer is attributed to the one other row of the job's name,
    when there is exactly one."""
    from app.services import optimization_resume as _resume
    wid = ckpt.get("optimization_id")
    if wid is not None:
        found = db.query(StrategyOptimization.name).filter(
            StrategyOptimization.id == int(wid)).scalar()
        if found != opt.name or int(wid) == opt.id:
            return None
        # a deleted row's id reused by a new row of this name: the run token tells them apart
        return _resume.checkpoint_owned_by(db, ckpt, [int(wid)])
    ids = [i for (i,) in db.query(StrategyOptimization.id).filter(
        StrategyOptimization.name == opt.name, StrategyOptimization.id != opt.id).all()]
    return ids[0] if len(ids) == 1 else None


def _seed_from_interrupted_row(db: Any, stale_id: int, all_results: List[Dict[str, Any]],
                               memo: Any, best: Dict[str, Any]) -> set:
    """Carry an interrupted row's trials into a resumed run, in place: every record onto
    ``all_results`` (in their original order), every MEASURED one into the trial memo (exactly
    what the killed runner had memoized: a stalled record is kept but not memoized, as in the
    live loop) and into the live ``best``. Returns the memoized keys. Raises ``ValueError`` when
    the row is missing or its record is unusable."""
    from app.services.strategy_fitness import is_measured_result
    row = db.query(StrategyOptimization).filter(StrategyOptimization.id == stale_id).first()
    if row is None:
        raise ValueError("the interrupted row does not exist")
    records = row.all_results or []
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise ValueError("its all_results is not a list of trial records")
    keys = set()
    for r in records:
        all_results.append(r)
        if is_measured_result(r) and r.get("key"):
            fit = float(r["fitness"])
            memo.put(r["key"], fit)
            keys.add(r["key"])
            if best["fitness"] is None or fit > best["fitness"]:
                best["fitness"], best["params"] = fit, r.get("params")
    return keys


def _assert_checkpoint_metric_matches(ckpt: Dict[str, Any], metric: str,
                                      job_name: Optional[str], task_id: str) -> None:
    """Never mix the new soft-count objective with an old population's scores.

    Legacy checkpoints did not record the metric. Preserve their existing resume
    behavior for legacy objectives; they cannot have used the new soft30 metric.
    Newly written checkpoints require a matching canonical metric in both directions.
    """
    from app.services.strategy_fitness import METRICS_CATALOG, _OCT_SOFT30_KEY

    def canonical(value: str) -> str:
        value = value.lower()
        for item in METRICS_CATALOG:
            if value == item["key"] or value in item["aliases"]:
                return item["key"]
        return value

    previous = ckpt.get("fitness_metric")
    current = canonical(metric)
    if previous is None and current != _OCT_SOFT30_KEY:
        return
    if previous is not None and canonical(previous) == current:
        return
    raise ValueError(
        f"checkpoint {task_id} for job {job_name!r} has fitness_metric={previous!r}, "
        f"requested {metric!r}. Give the job a NEW name (--name / --name-suffix / "
        "STAGE1_SUFFIX) to keep populations scored under different objectives separate."
    )


def _assert_checkpoint_robustness_matches(ckpt: Dict[str, Any], robust_on: bool,
                                          job_name: Optional[str], task_id: str) -> None:
    """REFUSE to resume a checkpoint that was scored under a different fitness objective.

    A GA checkpoint is found by the JOB NAME (checkpoint_task_id), never by the row id, so a
    relaunch of an interrupted job picks up the population it left behind. That is exactly right
    for a restart and exactly wrong across a change of objective: the robustness adjustment
    RESCALES the metric (concentration x monte-carlo x spread), so a population whose elites were
    ranked raw and whose new individuals are ranked robust carries two incomparable objectives at
    once -- and nothing in the row, the log or the results would say so. The gene-space
    ``fingerprint`` cannot catch it: the genes are identical, only their scores mean something
    different.

    A checkpoint written BEFORE 2026-09-17 has no such key. Missing is read as **False**, because
    that is what those runs actually did (the flag was opt-in and no grid driver passed it), so an
    old checkpoint resumed under the new default refuses loudly instead of silently changing
    objective mid-search.
    """
    was = bool(ckpt.get("robust_fitness"))
    if was == bool(robust_on):
        return
    missing = "robust_fitness" not in ckpt
    # Built OUTSIDE the f-string: a string literal cannot span lines inside an f-string
    # expression before Python 3.12 (PEP 701), and this repo runs 3.11 -- as written it was a
    # SyntaxError that made this whole module unimportable, taking the GA and 19 test files
    # with it. Same message, same conditional.
    absent_note = (" (key absent -- every checkpoint written before 2026-09-17 ranked on the RAW "
                   "metric, so it is read as False)") if missing else ""
    raise ValueError(
        f"checkpoint {task_id} for job {job_name!r} was scored with robust_fitness="
        f"{was}{absent_note}, but this run is configured "
        f"with robust_fitness={bool(robust_on)}. Resuming would mix two incomparable objectives in "
        f"one population (the robustness adjustment rescales the metric; the gene-space "
        f"fingerprint cannot see it). Two ways out: pass --no-robust-fitness to match the "
        f"checkpoint (or --robust-fitness if the checkpoint is the robust one), or give the job a "
        f"NEW name (STAGE1_SUFFIX / --name-suffix / --name) so the search starts fresh under the "
        f"objective you want."
    )


def _save_checkpoint(task_id: str, checkpoint_data: Dict[str, Any]) -> None:
    """Persist a GA checkpoint to ``TaskQueue.checkpoint_data``, CREATING the row if absent.

    The row-creation is the whole fix. Checkpointing was inert for every CLI-driven run because
    ``ba2-test optimize`` calls the handler directly instead of enqueuing, so no TaskQueue row
    with that task_id existed -- and this function used to be ``if t: ...``, i.e. a silent no-op
    that ran once per generation, wrote nothing, and logged nothing. (The old comment blamed
    CLI jobs sharing one task_id and clobbering each other's checkpoints; that was wrong -- with
    no row, nothing was ever written to clobber.)
    """
    db = SessionLocal()
    try:
        t = db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()
        if t is None:
            t = TaskQueue(
                task_id=task_id,
                task_type="strategy_optimization",
                name=task_id,
                description="GA checkpoint holder for a directly-invoked (CLI) optimization",
                # RUNNING, never PENDING: a PENDING row is claimable by the queue worker, which
                # would re-dispatch this job while it is already running here.
                status=TaskStatus.RUNNING.value,
            )
            db.add(t)
        t.checkpoint_data = checkpoint_data
        db.commit()
    except Exception as e:  # noqa: BLE001 -- a checkpoint failure must never kill the run
        logger.warning(f"checkpoint save failed for {task_id}: {e}")
        db.rollback()
    finally:
        db.close()


def _clear_checkpoint(task_id: str) -> None:
    """Drop a finished job's checkpoint so a later re-run starts clean instead of resuming
    from the last generation of a search that already completed."""
    db = SessionLocal()
    try:
        t = db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()
        if t is not None:
            t.checkpoint_data = None
            # Also retire the holder row: left RUNNING it would show up forever as a phantom
            # in-flight task in the queue UI. (It is never CLAIMABLE either way -- the queue
            # only claims QUEUED rows -- so this is presentation, not safety.)
            t.status = TaskStatus.COMPLETED.value
            db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"checkpoint clear failed for {task_id}: {e}")
        db.rollback()
    finally:
        db.close()


def _load_checkpoint(task_id: str, fingerprint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Load a GA checkpoint, refusing one whose search space no longer matches.

    ``fingerprint=None`` skips the check (queue-driven callers that predate it); a stored
    checkpoint with NO fingerprint is likewise accepted, so pre-existing checkpoints keep working.
    """
    db = SessionLocal()
    try:
        t = db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()
        ckpt = t.checkpoint_data if (t and t.checkpoint_data) else None
        if not ckpt:
            return None
        stored = ckpt.get("fingerprint")
        if fingerprint and stored and stored != fingerprint:
            logger.warning(
                f"discarding checkpoint for {task_id}: it was written for a different search "
                f"(fingerprint {stored} != {fingerprint}) — starting from generation 0")
            return None
        return ckpt
    finally:
        db.close()


def assert_population_screener_genes_in_range(optimizer: Any, population: list) -> None:
    """Refuse, AT JOB SETUP, a warm-start population holding a screener gene outside the declared range the
    static universe was derived from (the declared ranges are the optimizer's own ``screener:*`` gene ranges).
    The superset is derived from them, so a seed outside would select names the job never loaded."""
    from ba2_providers.screener.universe_superset import check_genes_in_declared_ranges
    declared = {k[len("screener:"):]: {"min": v["min"], "max": v["max"]}
                for k, v in optimizer.param_ranges.items() if k.startswith("screener:") and v.get("type") != "choice"}
    if not declared:
        return
    names = list(optimizer.param_ranges.keys())
    for n, ind in enumerate(population):
        vals = {names[i][len("screener:"):]: ind[i] for i in range(len(names))
                if names[i].startswith("screener:") and ind[i] is not None}
        check_genes_in_declared_ranges(vals, declared, where=f"warm-start individual #{n}")


def _record_chain_lineage(db, opt: StrategyOptimization, lineage: Dict[str, Any]) -> None:
    """Write the ``seededFrom`` block on the new row (reassigned: JSON columns are not mutation-tracked)."""
    opt.optimization_config = {**(opt.optimization_config or {}), SEEDED_FROM_KEY: lineage}
    db.commit()


def _build_seed_population(seeds: Any, optimizer: GeneticOptimizer, target: int) -> list:
    """Generation 0 from ``ga["seedPopulation"]``: every seed strict-encoded (a ValueError names
    the seed index and gene), then ``optimizer.seeded_population`` pads with the GA's own seeded
    RNG and balances stratified genes. Seeds come first, unmodified."""
    if not isinstance(seeds, list) or not seeds or not all(isinstance(s, dict) for s in seeds):
        raise ValueError("must be a non-empty list of gene dicts")
    if len(seeds) > target:
        raise ValueError(f"{len(seeds)} seeds exceed populationSize {target}")
    encoded = []
    for i, seed in enumerate(seeds):
        try:
            encoded.append(optimizer.encode_params_strict(seed))
        except ValueError as e:
            raise ValueError(f"seed #{i}: {e}") from e
    return optimizer.seeded_population(encoded, target)


_ENTRY_RULE_GENE = re.compile(r"^entry:(?!.*:a\d+:enabled$).+:enabled$")


def _require_an_entry_rule(population: list, param_names: list, rng: Any,
                           n_protected: int = 0) -> int:
    """In place: every individual after the first ``n_protected`` (the seeds) whose rule-level
    ``entry:<rid>:enabled`` genes are ALL 0 gets one of them, chosen with ``rng``, set to 1.
    Returns how many were repaired. Raises ValueError when the space has no such gene."""
    idx = [i for i, n in enumerate(param_names) if _ENTRY_RULE_GENE.match(n)]
    if not idx:
        raise ValueError("the parameter space has no entry:<rule>:enabled gene")
    repaired = 0
    for ind in population[n_protected:]:
        if all(int(round(ind[i])) == 0 for i in idx):
            ind[rng.choice(idx)] = 1
            repaired += 1
    return repaired


def _build_warm_start_population(
    source_opt: StrategyOptimization, optimizer: GeneticOptimizer, target_size: int
) -> Optional[list]:
    """Seed a NEW job's starting population from a DIFFERENT, already-run optimization's
    individuals -- a warm start, not a resume: this job still runs its OWN fresh
    --generations budget from generation 0 (and can use a different --seed), it just starts
    from evolved genomes instead of random ones.

    ``StrategyOptimization.all_results`` accumulates ``{params, fitness, trades}`` for every
    DISTINCT individual evaluated across the WHOLE source run (all generations, deduplicated
    by the trial memo) -- there's no per-generation tag, so the LAST ``target_size`` entries
    (append order = evaluation order) are used as an approximation of its final generation.
    Real GA checkpointing (``_save_checkpoint``/``resume_from_checkpoint``) would give an
    exact final population, but it's a no-op for CLI-driven runs today (the CLI's ``optimize``
    command calls this handler directly under a single shared, non-unique task_id
    ("cli-optimize"), so every CLI job's checkpoint clobbers the previous one's before it can
    ever be read back) -- all_results is reliable regardless of how the source job ran.

    Returns encoded chromosomes (``GeneticOptimizer.encode_params`` per individual, most-recent
    first, padded with fresh random individuals up to ``target_size`` if the source had fewer),
    or None if the source has no results to seed from.
    """
    results = source_opt.all_results or []
    if not results:
        return None
    tail = results[-target_size:] if len(results) > target_size else list(results)
    # Source genes this job does not search are DROPPED: the chromosome has no slot for them, so they can never act
    # as a trial override (a job's fixed settings, e.g. the --pin-ds-score-weights DS weights, apply instead). Said
    # loudly, never silently: a warm start from a differently-shaped job is an approximation the log must show.
    dropped = sorted({k for e in tail for k in (e.get("params") or {}) if k not in optimizer.param_ranges})
    if dropped:
        logger.warning(f"warm start from optimization {source_opt.id} ({source_opt.name!r}): {len(dropped)} source "
                       f"gene(s) are not in this job's gene space and are DROPPED (this job's own settings apply "
                       f"instead): {dropped}")
    has_stratified = any(c.get("stratify") for c in optimizer.param_ranges.values())
    if has_stratified:
        # A seed from a job without the decision-time gene must not silently become "the first
        # time": the missing value is completed so generation 0 is balanced (see
        # ``GeneticOptimizer.seeded_population``), padding included.
        return optimizer.seeded_population(
            [optimizer.encode_params(e.get("params") or {}, allow_missing_stratified=True)
             for e in tail], target_size)
    population = [optimizer.encode_params(e.get("params") or {}) for e in tail]
    assert_population_screener_genes_in_range(optimizer, population)
    while len(population) < target_size:
        population.append(optimizer.toolbox.individual())
    return population[:target_size]
