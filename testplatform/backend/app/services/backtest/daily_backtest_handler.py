"""``daily_backtest`` task handler (Phase 2 Task 5).

Contract matches the existing handlers (``handle_backtest`` etc.):
``handler(task_id: str, payload: dict) -> result dict``; a returned ``{'status':'failed',...}``
marks the task failed (``TaskQueueService._process_task``). The handler:

  1. validates the payload fail-early (no-defaults rule, ``backend/CLAUDE.md``);
  2. loads the host ``Backtest`` row (the results row), sets it ``running``;
  3. wires the ba2 seams, opens a per-run backtest TRADING DB, seeds the AccountDefinition +
     ExpertInstance rows, builds the ``BacktestAccount`` + the (clean) expert instances;
  4. runs ``DailyBacktestEngine`` (the real ba2trade order path), polling ``is_task_paused``
     and pushing ``update_progress`` via the engine's progress callback;
  5. converts the finished account to the metric blob (``results.build_results``) and persists
     every metric column + the equity/drawdown/trades JSON onto the ``Backtest`` row,
     ``status='completed'``.

Two distinct DBs (per the replan): the ``Backtest`` RESULTS row lives in the host
``app.models.database.SessionLocal`` DB; the TRADING rows (TradingOrder/Transaction/...) live
in the separate per-run ``ba2_common.core.db`` sqlite (``backtest_trading_db``).
"""
from __future__ import annotations

import copy
import logging
import os
import pathlib
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from ba2_common.core.deploy_parity import (
    BacktestRunFacts, forced_expert_settings, member_hold_tags_fact)
from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
from ba2_common.core.estimates_source import ESTIMATES_SOURCE_KEY
from ba2_common.core import estimates_source as _estimates_source_mod  # called through the module (tests patch it)
from ba2_common.core.ohlcv_history import OHLCV_HISTORY_SOURCE_KEY, resolve_job_history_source
from ba2_common.core.types import is_option_action

from app.models.backtest import Backtest
from app.models.database import SessionLocal
from app.services.backtest.equity_cap import validate_equity_cap
from app.services.backtest.history_source import (
    job_history_provider, load_job_store, refuse_option_job_on_unsupported_source)
from app.services.task_queue import get_task_queue

logger = logging.getLogger(__name__)


# The options-history floor is a PER-VENDOR fact, and this guard must use the floor of the
# vendor whose history the run's store actually holds. Alpaca stops at a measured 2024-01-18;
# dxfeed (via TastyTrade) reaches back to 2022-10-01. Enforcing one vendor's number globally
# refuses windows the other can serve, and enforcing the LOWER of them would be worse still:
# a floor that claims data exists where the store is empty produces a backtest that trades on
# nothing and reports it as a result.
#
# SINGLE SOURCE OF TRUTH per vendor: ``ba2_providers.options.options_history_floor`` asks the
# provider CLASS for its own limit (imported at call time to keep this module's import cheap).
# This used to be a second, independent `date(2024, 2, 1)` literal, then an import of one
# global constant from fetch_options; both spellings said "options" where they meant "Alpaca".


def backtest_options_provider(config: Optional[Dict[str, Any]] = None) -> str:
    """Which VENDOR's history the backtest's option store actually holds.

    STILL ESTABLISHED FROM THE READ PATH — it is now derived from WHICH READER the run builds
    rather than hard-coded, which is the same claim made honestly once there are two. The map
    lives in ``options_store.STORE_VENDOR`` so the store and its vendor cannot drift apart:

      * ``sqlite``  -> ``alpaca``. ``options_provider.HistoricalOptionsProvider`` over an
        ``OptionsHistoryCache``, whose only writer is ``fetch_options.build_cache``, hard-wired
        to Alpaca (``TradingClient`` discovery + ``OptionHistoricalDataClient`` bars).
        THE DEFAULT.
      * ``parquet`` -> ``tastytrade``. ``parquet_options_provider.ParquetOptionsProvider`` over
        ``CACHE_FOLDER/TastyTradeOptionsProvider/<SYM>/exp=<DATE>/``, written by
        ``tools/warm_options_history.py`` from dxfeed via TastyTrade.

    A single run still cannot span two vendors: ``build_options_provider`` builds exactly ONE
    reader and this answers for that one. A floor naming a vendor the store does not hold is
    precisely the lie this seam exists to prevent, so the selection (``options_store``, env
    ``BACKTEST_OPTIONS_STORE``, default ``sqlite``) is the ONLY input here — there is still no
    knob that moves the vendor independently of the store being read.

    Corroborated on the shared sqlite cache
    (``~/Documents/ba2/common/cache/options/options_history.sqlite``): 0 bars dated before
    2024-01-18, earliest bar 2024-02-01, and a SINGLE chain snapshot in the whole file —
    2024-02-01. (This docstring previously named three, 2024-02-01 / 2026-03-23 / 2026-06-09;
    that count was wrong. The store's measured shape is recorded once, in
    ``ba2_common.core.option_selector._publishes_spread`` — cite that, do not re-derive it.)
    Either way there is no 2023 in it. The parquet tree measured 2026-08-28 holds 686
    underlyings / 9,587 partitions over 2023-01-03..2023-03-31, i.e. exactly the window the
    sqlite cannot serve.
    """
    from app.services.backtest.options_store import STORE_VENDOR, resolve_options_store

    return STORE_VENDOR[resolve_options_store(config)]


def validate_options_window(start, uses_options: bool,
                            provider: Optional[str] = None) -> None:
    """Reject option backtests starting before the SERVING vendor's options-history floor.

    ``provider`` names the vendor whose history the run's option store holds; it defaults to
    ``backtest_options_provider()``. An unknown vendor raises inside
    ``options_history_floor`` rather than being waved through on an unmeasured floor.

    A missing/empty cache still fails fast at read time via ``OptionsCacheMiss``; this is the
    earlier, cheaper refusal for a window no vendor could have covered at all.
    """
    if not uses_options:
        return
    if isinstance(start, datetime):
        d = start.date()
    elif isinstance(start, date):
        d = start
    else:
        d = date.fromisoformat(str(start)[:10])
    from ba2_providers.options import options_history_floor

    vendor = provider or backtest_options_provider()
    floor = options_history_floor(vendor)
    if d < floor:
        raise ValueError(
            f"Options backtests served by {vendor!r} require start >= {floor.isoformat()} "
            f"({vendor} options history floor); got {d.isoformat()}. Other vendors have "
            f"other floors, but the one that applies is the floor of the store THIS run "
            f"reads — see daily_backtest_handler.backtest_options_provider.")


def assert_backtestable_risk_mode(class_name: str, resolved_settings: Dict[str, Any]) -> None:
    """Fail loud if a classic-path expert is configured for the SMART (agentic) risk manager.

    Parity scope is LOCKED to classic-RM + bypass experts (see
    ``docs/plans/2026-07-02-live-backtest-engine-unification.md``): the backtest has no
    faithful, deterministic emulation of the live SmartRiskManager, so silently running a
    ``smart`` expert through the classic sizing/entry path would model a DIFFERENT policy
    than live. Refuse with a clear error instead of producing misleading results.
    (AI-driven / LLM experts — e.g. TradingAgents — are already excluded upstream by
    ``_SUPPORTED_EXPERTS``; this guards the one remaining silent case: a supported classic
    expert whose ``risk_manager_mode`` setting is ``smart``.)
    """
    mode = str((resolved_settings or {}).get("risk_manager_mode") or "classic").strip().lower()
    if mode == "smart":
        raise ValueError(
            f"Backtest does not model the Smart (agentic) risk manager for '{class_name}' "
            f"(risk_manager_mode='smart'). Backtest parity scope is classic-RM + bypass "
            f"experts only — set risk_manager_mode='classic' to backtest this expert. See "
            f"docs/plans/2026-07-02-live-backtest-engine-unification.md."
        )


def strategy_uses_options(cfg: Dict[str, Any]) -> bool:
    """True iff ANY exit/RM rule names an OPTION action (``is_option_action``).

    A strategy's exit/RM rules can now carry an option action (buy_call, sell_covered_call,
    open_bull_call_spread, ...) instead of an equity action (close / adjust_stop_loss). When
    any such rule is present the run is an OPTIONS run: the handler derives an
    ``options_cache_db`` so the Plan-1 seam builds + injects the HistoricalOptionsProvider and
    validates the Feb-2024 window. When none is present the run is equity-only (unchanged).

    The option action can live under the canonical evaluator key ``action_type``, the API/UI
    alias ``action``, or the (forward-compat) ``option_strategy`` key — checked in that
    precedence. Rules are read from ``exit_rules`` (the canonical handler key) else the
    API-shaped ``exit_conditions`` alias. Non-dict rules are ignored (no crash).

    ALSO True when ``cfg["entry_action"]`` names an option action — a pure-option ENTRY (the
    enter_market ruleset fires the option directly, no equity leg), which is an options run even
    when no exit rule names an option.

    Rules in the unified TradeRule shape (an ``actions`` LIST per rule) are scanned per-action;
    legacy single-action rows (action fields on the rule itself) keep working."""
    def _names_option(cfg_like: Dict[str, Any]) -> bool:
        a = cfg_like.get("option_strategy") or cfg_like.get("action_type") or cfg_like.get("action")
        return bool(a and is_option_action(str(a)))

    ea = cfg.get("entry_action")
    if isinstance(ea, dict) and _names_option(ea):
        return True
    for key in ("exit_rules", "exit_conditions", "entry_rules"):
        for rule in (cfg.get(key) or []):
            if not isinstance(rule, dict):
                continue
            if _names_option(rule):
                return True
            for action in (rule.get("actions") or []):
                if isinstance(action, dict) and _names_option(action):
                    return True
    return False


# Default offline options-cache filename, placed under the same datasets/cache dir family the
# OHLCV/screener caches use (``datasets/cache``; overridable via ``BACKTEST_OPTIONS_CACHE_DB``
# for an explicit path, or ``BACKTEST_CACHE_DIR`` for just the directory). The cache itself is
# built once by ``ba2-test fetch-options`` — a missing/empty cache fails fast at read time with
# OptionsCacheMiss (the build-the-cache message), never a silent empty chain.
_DEFAULT_OPTIONS_CACHE_FILENAME = "options_cache.sqlite"


def default_options_cache_db() -> str:
    """Path to the offline options cache used when a strategy needs options but the payload
    did not pin ``options_cache_db``. ``BACKTEST_OPTIONS_CACHE_DB`` overrides the full path;
    else ``<BACKTEST_CACHE_DIR>/options_cache.sqlite`` when that env is set, otherwise the
    shared options cache dir under ba2_common (``~/Documents/ba2/common/options``) — never the
    repo/CWD. The directory is created on demand so the path is usable (the cache builder/reader
    opens the sqlite there)."""
    explicit = os.environ.get("BACKTEST_OPTIONS_CACHE_DB")
    if explicit:
        return explicit
    backtest_cache_dir = os.environ.get("BACKTEST_CACHE_DIR")
    if backtest_cache_dir:
        cache_dir = pathlib.Path(backtest_cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        return str(cache_dir / _DEFAULT_OPTIONS_CACHE_FILENAME)
    # Canonical shared options cache: the SAME file ``ba2-test fetch-options`` writes and the
    # distributed workers expect (``ba2_common.config.OPTIONS_CACHE_DB`` ->
    # ``.../options/options_history.sqlite``). Previously this returned a sibling
    # ``options_cache.sqlite`` in the same dir, so a locally-built cache was never found by a
    # local optimize run — reconciled here to one canonical path.
    from ba2_common.config import OPTIONS_CACHE_DB
    pathlib.Path(OPTIONS_CACHE_DB).parent.mkdir(parents=True, exist_ok=True)
    return OPTIONS_CACHE_DB


# Payload keys the handler REQUIRES (validated fail-early, no defaults).
# ``enabled_instruments`` is NOT in this list: it is either supplied directly (static
# universe) or RESOLVED from the offline screener cache (screener universe) in
# ``_build_config``; the post-resolution non-empty check lives there so a screener run is
# not rejected for lacking a static symbol list.
REQUIRED_KEYS = [
    "backtest_id",
    "experts",
    "start_date",
    "end_date",
    "initial_capital",
    "commission",
    "slippage",
    "fill_model",
    "seed",
]

# The clean (no-LLM) experts this phase ships. The payload's ``experts`` list names a subset
# of these by class name; anything else is rejected fail-early (a typo must not silently no-op).
_SUPPORTED_EXPERTS = {
    "FMPEarningsDrift": "ba2_experts.FMPEarningsDrift",
    "FMPInsiderClusterBuy": "ba2_experts.FMPInsiderClusterBuy",
    # FMP analyst price-target consensus ("FMPConsensus"). Backtestable: analyze_as_of +
    # no-lookahead as_of reconstruction (grades-historical + v4/price-target history), no LLM.
    "FMPRating": "ba2_experts.FMPRating",
    # BYPASS expert (piece 1): FactorRanker declares ``bypasses_classic_rm`` — it does NOT use
    # the enter/exit ruleset or the classic RM, and rebalances to target weights via its own
    # FactorPortfolioManager. ``_build_experts`` detects the marker and skips ruleset seeding /
    # RM-gate enabling for it; the engine routes its targets straight to the portfolio manager.
    "FactorRanker": "ba2_experts.FactorRanker",
    # PremiumSeller (BYPASS options expert) was removed from this map 2026-08-31 with the
    # expert's deletion (operator decision; option-model plan Task 12). A historical payload
    # naming it is rejected fail-early like any other unknown expert, by design.
    # Classic (non-bypass) signal experts, also no-LLM + analyze_as_of-driven:
    #  * FinnHubRating — analyst recommendation-trend rating (needs the ``finnhub_api_key`` setting;
    #    no LLM). Recommendation trends are disk-cached (backtest-only) like the FMP histories.
    #  * FMPSenateTraderWeight / FMPSenateTraderCopy — US congressional-trade signal (FMP). Copy
    #    declares ``required_instrument_selection_method: "expert"`` (it surfaces its own names),
    #    so it is best run with a screener/expert universe rather than a narrow static list.
    "FinnHubRating": "ba2_experts.FinnHubRating",
    "FMPSenateTraderWeight": "ba2_experts.FMPSenateTraderWeight",
    "FMPSenateTraderCopy": "ba2_experts.FMPSenateTraderCopy",
    # Deterministic multi-section scorer (technical/fundamental/analyst/macro), pure
    # local math, no LLM. Backtestable: analyze_as_of + point-in-time statements
    # (provider filing-date filter) + causal OHLCV slicing. Macro degrades to the
    # index-trend input when FRED is not wired into the backtest bundle.
    "DeterministicScorer": "ba2_experts.DeterministicScorer",
    "ETFTrend": "ba2_experts.ETFTrend",
    # Research-only RSI pullback reversion (like ETFTrend: backtest-registered, not live).
    "PullbackReversion": "ba2_experts.PullbackReversion",
    # Research-only ML forecast expert over a precomputed forecast store (ml_forecast design 2026-10-25).
    "MLForecast": "ba2_experts.MLForecast",
    # Earnings-EVENT ranker (grid 2's O_ERN chain, design 2026-08-31 §9). Ranks upcoming
    # earnings events from the FMP disk cache (past_earnings_quarterly x OHLCV) and stamps
    # the event date + days-to-earnings onto its recommendations, which is what the strategy's
    # rec_days_to_earnings / days_after_event timing gates read. No LLM, analyze_as_of-driven.
    "FMPEarningsEvent": "ba2_experts.FMPEarningsEvent",
}


# Max indicator/lookback window (in trading BARS) each expert needs warmed up before the
# first trading bar. The classic-RM ATR (~14) is the floor; FactorRanker's 12-1 month
# momentum needs a full year. An expert may override via a ``BACKTEST_WARMUP_BARS`` class attr.
_EXPERT_WARMUP_BARS = {
    "FactorRanker": 252,          # momentum_12_1 lookback (12 months)
    "FMPRating": 10,
    "FMPEarningsDrift": 10,
    "FMPInsiderClusterBuy": 10,
    "FinnHubRating": 10,          # recommendation-trend rating; no long OHLCV lookback
    "FMPSenateTraderWeight": 10,  # recent congressional trades; ATR floor governs warmup
    "FMPSenateTraderCopy": 10,
    "DeterministicScorer": 260,   # 12-1 momentum (252) + SMA200 trend inputs
    "ETFTrend": 274,              # 252-bar momentum + previous-month anchor buffer
    # = PullbackReversion.BACKTEST_WARMUP_BARS (must agree, pinned by its tests): covers the
    # expert's 427-day fetch window (420-day lookback + 7-day listing slack) at 1.45 days/bar.
    "PullbackReversion": 295,
    # 620 = the class's own BACKTEST_WARMUP_BARS. Its features are computed over PAST earnings
    # events (min_hist_events of them), and events are quarterly: 4+ quarters of history plus
    # the earnings-day move measured off OHLCV needs ~2.5 years of bars. The table and the
    # class attribute must AGREE -- ``derive_warmup_days`` prefers the class and falls back to
    # this table on an import failure, so a disagreement is a silently different warmup on the
    # exact runs where the import is broken. Pinned equal by
    # test_option_grid_foundations.test_the_earnings_expert_warmup_table_matches_the_class.
    "FMPEarningsEvent": 620,
    # = MLForecast.BACKTEST_WARMUP_BARS: ATR14 over a 60-calendar-day window at 1.45 days/bar.
    "MLForecast": 42,
}
_WARMUP_FLOOR_DAYS = 60           # never warm up less than this (ATR + safety)
_BARS_TO_CALDAYS = 1.45           # trading bars -> calendar days (≈252 bars/year -> ~365 days)


def derive_warmup_days(expert_specs: List[Any]) -> int:
    """Calendar-day warmup window derived from the run's experts' max bar lookback.

    Looks up each expert's lookback (the class's ``BACKTEST_WARMUP_BARS`` if present, else
    the ``_EXPERT_WARMUP_BARS`` table, else a small default), takes the max, converts BARS ->
    calendar days, and floors at ``_WARMUP_FLOOR_DAYS``. Used when the payload does not pin
    ``warmup_days`` so indicators (200-EMA, 252-bar momentum, ...) get enough history.
    """
    max_bars = 14  # ATR-14 floor
    for spec in expert_specs or []:
        name = spec.get("class") if isinstance(spec, dict) else spec
        bars = _EXPERT_WARMUP_BARS.get(name, 20)
        mod_path = _SUPPORTED_EXPERTS.get(name)
        if mod_path:
            try:
                import importlib
                cls = getattr(importlib.import_module(mod_path), name)
                bars = int(getattr(cls, "BACKTEST_WARMUP_BARS", bars))
            except Exception:  # noqa: BLE001 — fall back to the table value
                pass
        max_bars = max(max_bars, bars)
    return max(_WARMUP_FLOOR_DAYS, int(max_bars * _BARS_TO_CALDAYS) + 10)


class _Paused(Exception):
    """Raised from the progress callback when the task is paused OR cancelled (``reason`` says
    which; the backtest row is closed as failed with a clear message, and the handler returns
    that reason so the queue keeps the task PAUSED / CANCELLED instead of finalising it)."""

    def __init__(self, msg: str, reason: str = "paused"):
        super().__init__(msg)
        self.reason = reason


def handle_daily_backtest(task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run a daily multi-asset expert backtest and persist the ``Backtest`` results row."""
    # --- validate fail-early (no defaults) ---------------------------------
    for key in REQUIRED_KEYS:
        if payload.get(key) is None:
            return {"status": "failed", "error": f"payload.{key} is required"}

    backtest_id = payload["backtest_id"]
    tq = get_task_queue()
    db = SessionLocal()
    try:
        bt = db.query(Backtest).filter(Backtest.id == backtest_id).first()
        if bt is None:
            return {"status": "failed", "error": f"Backtest {backtest_id} not found"}

        bt.status = "running"
        bt.started_at = datetime.now()
        db.commit()

        try:
            config = _build_config(payload)
        except (KeyError, ValueError) as e:
            _fail(db, bt, str(e))
            return {"status": "failed", "error": str(e)}
        record_option_spread_model(db, bt, config)

        def progress(pct: float, msg: str) -> None:
            reason = tq.stop_reason(task_id)
            if reason:
                raise _Paused(msg, reason)
            tq.update_progress(task_id, pct, msg)

        results = run_daily_backtest(config, progress_cb=progress)

        _persist_results(db, bt, results)
        bt.status = "completed"
        bt.completed_at = datetime.now()
        db.commit()
        logger.info(
            f"Daily backtest {backtest_id} completed: {results.get('total_trades', 0)} trades, "
            f"return={results.get('total_return')}%"
        )
        return {"status": "completed", "backtest_id": backtest_id, "results": results}

    except _Paused as e:
        # Leave the row 'running' status untouched? No — surface paused as a failure so the
        # row is not stuck; the queue handles re-queue on resume independently.
        _fail(db, bt, f"{e.reason}: {e}")
        return {"status": e.reason}
    except Exception as e:  # noqa: BLE001 — any engine failure must fail the row, not crash the worker
        logger.error(f"Daily backtest {backtest_id} failed: {e}", exc_info=True)
        try:
            row = db.query(Backtest).filter(Backtest.id == backtest_id).first()
            if row is not None:
                _fail(db, row, str(e))
        except Exception:  # noqa: BLE001
            pass
        return {"status": "failed", "error": str(e)}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
# The metric-store key normalizer now lives in ba2_providers.screener.metric_store (next to the
# gate that consumes the keys — single source of truth, so the optimizer path can reuse it too).
# Kept as a thin re-export so existing call sites in this module are unchanged.
from ba2_providers.screener.metric_store import normalize_screener_settings as _metric_store_settings


def _resolve_screener_store(universe: Dict[str, Any]) -> str:
    """The metric-store dir for a screener run: the explicit ``universe.screener_store`` if given,
    else the canonical default ``SCREENER_STORE_DIR`` (where ``ba2-test build-screener-metrics``
    writes). Validates the dir exists so a missing store fails with an actionable message instead
    of a cryptic empty-union error — and so a single screener BT 'just works' against the default
    store without the caller having to pass the path."""
    from ba2_common.config import SCREENER_STORE_DIR
    store = universe.get("screener_store") or SCREENER_STORE_DIR
    if not os.path.isdir(store):
        raise ValueError(
            f"screener metric_store not found at {store!r} — build it first, e.g.: "
            f"ba2-test build-screener-metrics --store {store} --start <YYYY-MM-DD> "
            f"--end <YYYY-MM-DD> --market-cap-min <N>"
        )
    return store


def _refuse_symbol_universe(universe: Dict[str, Any]) -> None:
    """The standalone screener run is gated by the legacy weekly store, which cannot restrict the screen to a fixed list
    (``screener_symbol_universe``, an option job's candidate list): running it unrestricted would be a different
    strategy than the one exported, so it REFUSES."""
    if (universe.get("screener_settings") or {}).get("screener_symbol_universe"):
        raise ValueError("universe.screener_settings.screener_symbol_universe is set: the standalone screener backtest "
                         "(legacy weekly store gate) cannot apply it. Re-run the optimization's stored row (rerun_handler) "
                         "or run the exported expert live.")


def _build_screener_runtime(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """For a ``universe.mode=='screener'`` run, build the per-bar gate config the engine reads.

    ``{store, settings, cadence_days}`` — identical shape to the optimizer's
    ``strategy_optimization_handler._build_daily_trial_config``. The engine's
    ``_screened_symbols_for_bar`` resolves ``metric_store.screen_universe_as_of`` at each bar
    (point-in-time, cached), restricting entries to that bar's survivors. None for non-screener
    runs -> the engine gate is a no-op (byte-identical to a static run).
    """
    universe = payload.get("universe") or {}
    if universe.get("mode") != "screener":
        return None
    _refuse_symbol_universe(universe)
    return {
        "store": _resolve_screener_store(universe),
        "settings": _metric_store_settings(universe.get("screener_settings") or {}),
        "cadence_days": int(universe.get("screener_cadence_days") or 7),
    }


def _as_bool(v) -> bool:
    """Payload booleans, without the `bool("false") is True` trap.

    `hold_assigned_stock` is not a cost knob like `option_spread_pct` -- flipping it changes
    WHICH STRATEGY the run represents (a wheel vs a naked-call simulation), so a form-encoded,
    env-sourced or YAML-sourced "false"/"0" quietly enabling it is not a rounding error.
    """
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _build_config(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Parse + assemble the engine run config from the validated payload.

    ``account_settings`` is the BacktestAccount's resolved config dict (the no-defaults keys
    the account reads: starting_cash / commission_per_trade / slippage_bps / fill_model).
    Raises ValueError on a bad date / unsupported expert (fail-early).
    """
    start_date = _parse_dt(payload["start_date"], "start_date")
    end_date = _parse_dt(payload["end_date"], "end_date")
    if end_date < start_date:
        raise ValueError("payload.end_date must be on or after start_date")

    expert_specs = payload["experts"]
    if not isinstance(expert_specs, list) or not expert_specs:
        raise ValueError("payload.experts must be a non-empty list")
    for spec in expert_specs:
        name = spec.get("class") if isinstance(spec, dict) else spec
        if name not in _SUPPORTED_EXPERTS:
            raise ValueError(
                f"unsupported expert '{name}'; supported: {sorted(_SUPPORTED_EXPERTS)}"
            )

    enabled_instruments = _resolve_enabled_instruments(payload, start_date, end_date)

    # Lazy, like the BacktestAccount import in run_daily_backtest (keeps this module light).
    from app.services.backtest.backtest_account import resolve_short_borrow_rate_pa

    initial_capital = float(payload["initial_capital"])
    # Optional FIXED-notional equity ceiling. Absent/None = off (every path byte-identical to
    # before). Validated HERE, at config time, so a bad value fails the run up front instead of
    # surfacing mid-simulation; a cap above the initial capital is legitimate (the account may
    # grow into it) and is logged rather than refused.
    equity_cap = validate_equity_cap(
        payload.get("equity_cap"),
        initial_capital=initial_capital,
        log=logger.info,
    )
    account_settings = {
        "starting_cash": initial_capital,
        "equity_cap": equity_cap,
        "commission_per_trade": float(payload["commission"]),
        "slippage_bps": float(payload["slippage"]),
        "fill_model": str(payload["fill_model"]),
        # Optional (default 0.0 = exact no-op): round-trip bid-ask spread, modeled properly at
        # the fill-engine level (widens LIMIT/TP trigger thresholds + degrades MARKET/STOP fill
        # prices) -- see BacktestAccount._slip/_limit_trigger_price. Distinct from the Monte
        # Carlo robustness suite's spread_bps/spread_sweep_bps (a post-hoc pnl_pct haircut over
        # ALREADY-decided trades, robustness.py's apply_spread_cost) -- this one can change
        # WHICH exit a trade takes, not just its realized pnl.
        "spread_bps": float(payload.get("spread_bps") or 0.0),
        # Annual borrow rate on open SHORT equity positions (plan 2026-09-24 S4). RESOLVED here
        # (absent -> the 0.5%/yr default, a stated value validated) so the config carries the
        # decision the account charges, and results echo it. A long-only run pays nothing.
        "short_borrow_rate_pa": resolve_short_borrow_rate_pa(payload),
        # OPTION bid-ask spread: the model key (plan Part F) plus the legacy percent-of-premium
        # knobs -- see _option_spread_settings and BacktestAccount._option_half_spread.
        **_option_spread_settings(payload),
        # Optional (default False = exact no-op): keep stock delivered by a short-option
        # assignment instead of liquidating it at the next bar's open. Only a strategy whose
        # own rules manage that stock may set it -- the WHEEL. The launcher decides this
        # per-strategy (ba2test_launcher._hold_assigned_stock); this is the API/CLI create
        # path's passthrough so a payload can carry it too. See
        # BacktestAccount.get_settings_definitions for what holding costs.
        "hold_assigned_stock": _as_bool(payload.get("hold_assigned_stock")),
        # Its MEMBER-SCOPED form (plan 2026-09-25 stage-2 E2): the entry tags of the style
        # members whose assigned stock is held. Passed through verbatim -- BacktestAccount
        # validates it (assignment_hold.resolve_assigned_stock_hold_policy) at construction --
        # and written ONLY when the payload names it, so every other config keeps its shape.
        **({"hold_assigned_stock_tags": payload["hold_assigned_stock_tags"]}
           if payload.get("hold_assigned_stock_tags") is not None else {}),
        # Optional, BACKTEST-ONLY (plan 2026-09-24 Task 11): size opening option orders within
        # the fill engine's volume cap. Written ONLY when on, so every config that does not
        # ask for it keeps its exact shape (and every older run reproduces).
        **({"option_size_within_fill_volume": True}
           if _as_bool(payload.get("option_size_within_fill_volume")) else {}),
    }

    # warmup_days: longest indicator/lookback window the experts need preloaded before
    # start_date. If the payload sets it explicitly, honour that; otherwise DERIVE it from
    # the experts' max indicator lookback (in bars -> calendar days) so e.g. a 200-EMA or
    # FactorRanker's 252-bar momentum actually has its lookback. This is a fetch-window
    # sizing knob, NOT a trading parameter, so deriving it never affects a decision.
    warmup_days = (int(payload["warmup_days"]) if payload.get("warmup_days") is not None
                   else derive_warmup_days(expert_specs))

    # Options seam (Plan-2 Task 6): an exit/RM rule may now name an OPTION action. Detect that
    # from the payload's rules; when the strategy uses options and no explicit cache path was
    # supplied, derive the default offline options-cache path. A non-None ``options_cache_db``
    # is the Plan-1 seam trigger: ``run_daily_backtest`` builds + injects the
    # HistoricalOptionsProvider from it. Validate the Feb-2024 options-history floor here so an
    # out-of-window options run fails early with a clear message. Equity-only runs (no option
    # rule) keep ``options_cache_db`` None and skip validation — behaviour is byte-identical.
    #
    # WHICH store serves that run is a separate, explicit choice (``options_store``; default
    # ``sqlite``) — see options_store.py. It selects the READER and therefore the VENDOR whose
    # history floor is enforced below, which is why it is resolved here rather than left to
    # run_daily_backtest.
    from app.services.backtest.options_store import resolve_options_store

    options_store = resolve_options_store(payload)
    options_cache_db = payload.get("options_cache_db")
    uses_options = strategy_uses_options(payload)
    if uses_options and not options_cache_db:
        options_cache_db = default_options_cache_db()
    if options_cache_db:
        _default_option_spread_model(account_settings, payload.get("backtest_id"))
    validate_options_window(start_date, uses_options or bool(options_cache_db),
                            backtest_options_provider(payload))
    # WHICH OHLCV history the run reads (ohlcv_history.py): the payload's stamp, else the legacy
    # source. The caller stamps a NEW run (the CLI's --ohlcv-history-source); a payload without a
    # stamp is a stored/legacy one and runs on fmp, never on a silently different history.
    history_source = resolve_job_history_source(payload)
    refuse_option_job_on_unsupported_source(
        {OHLCV_HISTORY_SOURCE_KEY: history_source},
        uses_options=uses_options or bool(options_cache_db), where="_build_config")

    # WHERE the run's analyst estimates come from. No default: a run that does not name it refuses
    # (estimates_source.py); the engine builds its provider bundle from this.
    estimates_source = _estimates_source_mod.resolve_job_estimates_source(payload)

    return {
        OHLCV_HISTORY_SOURCE_KEY: history_source,
        ESTIMATES_SOURCE_KEY: estimates_source,
        "backtest_id": payload["backtest_id"],
        "name": payload.get("name", f"daily-backtest-{payload['backtest_id']}"),
        "start_date": start_date,
        "end_date": end_date,
        "enabled_instruments": enabled_instruments,
        "experts": expert_specs,
        "initial_capital": initial_capital,
        "account_settings": account_settings,
        "warmup_days": warmup_days,
        "seed": int(payload["seed"]),
        "subtype": payload.get("subtype"),
        # Entry cadence (optimizer/CLI seam): {"days": {weekday: bool}, "times": [...]}.
        # None/absent -> analyse every bar (legacy). The engine's _entry_schedule honours it.
        "run_schedule_override": payload.get("run_schedule_override"),
        # Open-positions MANAGEMENT cadence (separate from entry, mirrors live). The engine's
        # _manage_schedule honours it; None/absent -> falls back to the entry schedule (legacy).
        "manage_schedule_override": payload.get("manage_schedule_override"),
        # Optimizer/API condition trees: when a buy-entry tree is present the engine builds the
        # enter ruleset FROM it (_build_experts -> seed_ruleset_from_tree) so the condition
        # thresholds + on/off toggles gate entries; else it falls back to the bullish+flat
        # default. The optimizer builds its config dict directly (bypassing _build_config), so
        # these forwards are what carry the trees through the API/CLI create path. sell_tree /
        # exit_rules are plumbed through for the engine's follow-up consumption.
        "buy_tree": payload.get("buy_tree"),
        "sell_tree": payload.get("sell_tree"),
        "exit_rules": payload.get("exit_rules"),
        # Entry-time TP/SL bracket: a list of rule dicts in the SAME shape ``exit_rules`` rows
        # use (adjust_take_profit/adjust_stop_loss actions gated on the SAME condition as the
        # buy/sell action, live parity with BUY_Longterm_70pctConfidence_10pctProfit). Seeded
        # onto the enter ruleset via ``seed_ruleset_from_tree(..., entry_actions=...)`` —
        # opt-in: absent/empty means no bracket, exactly like an empty exit_rules list means no
        # exit management.
        "entry_rules": payload.get("entry_rules"),
        # Intraday fill clock (e.g. "1h"/"15m"); 1d default. Decoupled from entry cadence.
        "execution_interval": payload.get("execution_interval", "1d"),
        # Options seam: path to the offline OptionsHistoryCache sqlite (built via
        # ``ba2-test fetch-options``). Present -> the run uses options: run_daily_backtest
        # builds a HistoricalOptionsProvider from it, injects it into the BacktestAccount,
        # and the Feb-2024 window is validated. Set explicitly in the payload OR DERIVED above
        # when the strategy's exit/RM rules name an option action; absent/None -> equity-only
        # (unchanged).
        "options_cache_db": options_cache_db,
        # WHICH store serves the run: "sqlite" (default, the Alpaca OptionsHistoryCache — every
        # recorded backtest number came from it) or "parquet" (the TastyTrade/dxfeed tree).
        # THE RESOLVED VALUE, not the raw payload key: the config must carry the DECISION, not
        # leave every later process to re-derive it from an environment it may not share. This
        # used to be ``payload.get("options_store")``, i.e. None whenever the store came from
        # ``BACKTEST_OPTIONS_STORE`` — and a distributed trial ships only {config, ...}
        # (worker_client.run_trial), so the env never travelled. A remote worker then silently
        # re-resolved to the SQLITE default while the master believed the job was on parquet.
        # Silently, because the fallback is a valid store: the run produces numbers, they are
        # just from the wrong vendor's history.
        "options_store": options_store,
        "options_parquet_root": payload.get("options_parquet_root"),
        "options_risk_free_rate": payload.get("options_risk_free_rate"),
        # Screener (universe.mode=='screener'): per-bar metric_store entry gate (point-in-time,
        # cached) — same mechanism the optimizer uses. None for static runs (engine gate no-op).
        "screener_runtime": _build_screener_runtime(payload),
        # The universe above is the union of THIS run's own screen over the visible scans, so the gate
        # can never select outside it: the guard REFUSES if it ever does (None for static runs).
        "screener_universe_guard": ("refuse" if (payload.get("universe") or {}).get("mode") == "screener"
                                    else None),
        # A standalone (API/CLI) backtest is PERSISTED: its option trade rows carry the option
        # trade record (see results.require_option_trade_records).
        "option_trade_records": True,
    }


def _resolve_enabled_instruments(
    payload: Dict[str, Any], start_date: datetime, end_date: datetime
) -> List[str]:
    """Resolve the run's instrument list: static symbols OR the screener metric_store union.

    Two universe shapes are supported (discriminated by ``payload['universe']['mode']``):

      * static (default, or ``universe.mode == 'static'``): the explicit ``enabled_instruments``
        list the payload carries — behaviour unchanged.
      * screener (``universe.mode == 'screener'``): the CANDIDATE superset is the symbol union of
        the prebuilt ``metric_store`` parquet (``universe.screener_store``, built via
        ``ba2-test build-screener-metrics``). The engine then GATES entries PER BAR to the
        point-in-time screened set via ``screener_runtime`` (see ``_build_screener_runtime``) —
        the SAME path the optimizer uses. (Replaces the old offline ``ScreenerHistoryCache``
        static-union, which was both non-dynamic AND a lookahead — it admitted names that only
        passed the screen LATER in the range.)
    """
    universe = payload.get("universe") or {}
    mode = universe.get("mode")

    if mode == "screener":
        from ba2_providers.screener import metric_store as ms

        store = _resolve_screener_store(universe)  # explicit path, else default SCREENER_STORE_DIR
        # Candidate universe = the symbols THIS run's screen can ever select (the union of the
        # per-bar screen over the window), NOT the whole store. The store is the loosest-bound
        # superset of every gene (e.g. 868 symbols) but a given run selects far fewer (~26) —
        # preloading the full store loads/holds OHLCV for ~800 never-touched symbols (huge memory
        # + load time, and one data-less symbol aborts the run). The per-bar screener_runtime gate
        # still restricts entries each bar; this only bounds what OHLCV gets loaded.
        _refuse_symbol_universe(universe)
        df = load_job_store(store, payload)  # refuses a store built from the other OHLCV history
        settings = _metric_store_settings(universe.get("screener_settings") or {})
        # The scans the per-decision gate can resolve to (visible_scan_window), not "last scan <= start":
        # on an intraday clock the first decision of start_day reads the scan dated BEFORE it.
        from ba2_providers.screener.universe_superset import interval_is_intraday
        instruments = ms.screened_symbol_union_visible(
            df, start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d"), settings,
            intraday=interval_is_intraday(payload.get("execution_interval", "1d")),
        )
        if not instruments:
            raise ValueError(
                f"screener metric_store {store!r} selected zero symbols for the window/settings "
                f"(check screener_settings / build the store via ba2-test build-screener-metrics)"
            )
        return instruments

    # Static universe (default): the explicit instrument list (fail-early if absent/empty).
    instruments = payload.get("enabled_instruments")
    if not instruments:
        raise ValueError("payload.enabled_instruments is required for a static universe")
    return list(instruments)


# ---------------------------------------------------------------------------
# Engine run (the per-run trading DB scope)
# ---------------------------------------------------------------------------
# Benchmark whose daily closes define the market regime. SPY: the classifier was measured on it
# and it is already in the OHLCV cache for every run.
_REGIME_BENCHMARK = "SPY"
# The classifier needs 20 (vol window) + 504 (rank lookback) DAILY closes before it will answer,
# so the benchmark series must start well before the run does -- the run's own warmup_days is
# derived from indicator lookbacks and is far shorter. 800 sessions of slack in calendar days.
_REGIME_LOOKBACK_DAYS = 1200

# Worker-process memo of the Alpaca cache's exchange suspension events, keyed on the file's identity so a rebuilt cache is re-read.
_SUSPENSION_EVENTS_MEMO: Dict[Any, Any] = {}


_DELISTING_TERMINALS_MEMO: Dict[Any, Any] = {}


def _delisting_terminals_for(config: Dict[str, Any]) -> Dict[str, Any]:
    """The cache's terminal values of delistings (``load_delisting_terminals``); ``{}`` for any source but ``alpaca`` or a cache
    without ``_meta/delisting_terminals.json`` (every delisting then closes at the last close, as before).  Read after
    ``_suspension_events_for`` has verified the certificate; the loader refuses a file stamped with another suspensions build."""
    from ba2_common.core.suspension_events import TERMINALS_FILE, load_delisting_terminals
    from app.services.backtest.history_source import job_history_cache_dir

    if resolve_job_history_source(config) != "alpaca":
        return {}
    cache_dir = job_history_cache_dir(config)
    path = os.path.join(cache_dir, TERMINALS_FILE)
    if not os.path.isfile(path):
        return {}
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if key not in _DELISTING_TERMINALS_MEMO:
        _DELISTING_TERMINALS_MEMO.clear()
        _DELISTING_TERMINALS_MEMO[key] = load_delisting_terminals(cache_dir)
    return _DELISTING_TERMINALS_MEMO[key]


def _suspension_events_for(config: Dict[str, Any]) -> Dict[str, Any]:
    """The run's exchange suspension / delisting events (``ba2_common.core.suspension_events``).

    ``{}`` for any source but ``alpaca`` -- FMP carries OTC prices, so an FMP run is byte-identical to before.  An ``alpaca`` run
    REFUSES (``AlpacaCacheNotCertified``) unless the cache's gate certificate covers its current manifest and suspensions.json:
    every GA worker reads its OWN local cache copy (the same ``run_daily_backtest`` runs in workers), and a copy without the
    events (or with older ones) would otherwise trade without the liquidations the master applies.  A malformed file raises."""
    from ba2_common.core.suspension_events import SUSPENSIONS_FILE, load_suspension_events
    from app.services.backtest.history_source import job_history_cache_dir, verify_alpaca_cache_certified

    if resolve_job_history_source(config) != "alpaca":
        return {}
    cache_dir = job_history_cache_dir(config)
    verify_alpaca_cache_certified(cache_dir)           # raises AlpacaCacheNotCertified: the events below are the certified ones
    path = os.path.join(cache_dir, SUSPENSIONS_FILE)
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if key not in _SUSPENSION_EVENTS_MEMO:
        _SUSPENSION_EVENTS_MEMO.clear()
        _SUSPENSION_EVENTS_MEMO[key] = load_suspension_events(cache_dir)
    return _SUSPENSION_EVENTS_MEMO[key]


# Worker-process memo: the calendar is market-wide and identical for every GA individual of a
# run, so building it once per (benchmark, source, window) instead of once per trial keeps it off the hot
# path entirely. Keyed on the window because a grid may run several date ranges in one worker, and on the
# HISTORY SOURCE because one worker may serve an fmp job and an alpaca job: the two closes differ, and a
# calendar built from one must never be reused for the other. (Before 2026-10-24 this key had no source;
# for a single-source worker the change is behaviour-neutral.)
_REGIME_CALENDAR_MEMO: Dict[Any, Any] = {}
_BENCHMARK_CALENDAR_MEMO: Dict[Any, Any] = {}


def _benchmark_daily_series(raw_ohlcv: Any, start_date: Any, end_date: Any):
    """``(dates, closes)`` of the benchmark's DAILY history for a run window, or None when the cache
    has none. ONE read serves the overlay calendar and the benchmark-regime calendar so their inputs
    are identical."""
    from datetime import timedelta

    from app.services.backtest.price_source import MemoizedOHLCVProvider

    # A SEPARATE bounded reader: the run's own MemoizedOHLCVProvider is clamped to
    # [start - warmup_days, end] at the EXECUTION interval, which is both too short and
    # (on an intraday run) the wrong granularity for a 504-DAILY-bar rank window.
    bench = MemoizedOHLCVProvider(
        raw_ohlcv,
        start_date - timedelta(days=_REGIME_LOOKBACK_DAYS),
        end_date,
        interval="1d",
        cached_only=True,
    )
    df = bench.get_ohlcv_data(_REGIME_BENCHMARK, interval="1d")
    if df is None or not len(df):
        return None
    return df["Date"].tolist(), df["Close"].tolist()


def _build_regime_calendar(raw_ohlcv: Any, start_date: Any, end_date: Any, history_source: str):
    """The run's ``StressedCalendar``, or None when the benchmark's history is unavailable.

    Returning None is NOT silently fine: ``DailyBacktestEngine.run`` refuses to start when any
    expert has the regime overlay enabled and the calendar is missing, so an unreadable benchmark
    can never turn the overlay genes into dead search space (the ``use_atr_stop`` failure mode).
    Runs that don't use the overlay are unaffected and just carry None.
    """
    from ba2_common.core.regime_overlay import StressedCalendar

    key = (_REGIME_BENCHMARK, history_source, str(start_date), str(end_date))
    if key in _REGIME_CALENDAR_MEMO:
        return _REGIME_CALENDAR_MEMO[key]

    cal = None
    try:
        series = _benchmark_daily_series(raw_ohlcv, start_date, end_date)
        if series is not None:
            dates, closes = series
            cal = StressedCalendar(dates, closes)
            logger.info(
                f"Regime calendar built from {len(dates)} {_REGIME_BENCHMARK} daily closes "
                f"({dates[0]} -> {dates[-1]})")
        else:
            logger.warning(f"Regime calendar: no {_REGIME_BENCHMARK} daily bars in the cache")
    except Exception as e:  # noqa: BLE001 -- a missing benchmark must not break non-overlay runs
        logger.warning(f"Regime calendar unavailable ({type(e).__name__}: {e})")

    _REGIME_CALENDAR_MEMO[key] = cal
    return cal


def _build_benchmark_regime_calendar(raw_ohlcv: Any, start_date: Any, end_date: Any,
                                     history_source: str):
    """The run's ``BenchmarkRegimeCalendar`` (SPY trend + vol regime), or None when SPY history is
    unreadable. None is fatal for a gated run (``DailyBacktestEngine._check_regime_calendar``), so an
    unreadable benchmark cannot turn the ``spy-*`` genes into dead search space."""
    from ba2_common.core.benchmark_regime import BENCHMARK_SYMBOL, BenchmarkRegimeCalendar

    key = (BENCHMARK_SYMBOL, history_source, str(start_date), str(end_date))
    if key in _BENCHMARK_CALENDAR_MEMO:
        return _BENCHMARK_CALENDAR_MEMO[key]

    cal = None
    try:
        series = _benchmark_daily_series(raw_ohlcv, start_date, end_date)
        if series is not None:
            dates, closes = series
            cal = BenchmarkRegimeCalendar(dates, closes)
            logger.info(
                f"Benchmark regime calendar built from {len(dates)} {BENCHMARK_SYMBOL} daily closes "
                f"({dates[0]} -> {dates[-1]}, source {history_source})")
        else:
            logger.warning(f"Benchmark regime calendar: no {BENCHMARK_SYMBOL} daily bars in the "
                           f"{history_source} cache")
    except Exception as e:  # noqa: BLE001 -- surfaced by the engine refusal if the run is gated
        logger.warning(f"Benchmark regime calendar unavailable ({type(e).__name__}: {e})")

    _BENCHMARK_CALENDAR_MEMO[key] = cal
    return cal


def _config_uses_benchmark_regime(config: Any) -> bool:
    """True when the run is gated on the SPY regime: the launcher flag, or ANY benchmark leaf
    anywhere in the config (run-level rules, expert settings, JSON-encoded rule trees). The leaf walk
    is what makes a stored-row re-run (no flag in its config) still get its calendar."""
    from ba2_common.core.benchmark_regime import TREND_FIELD, VOL_FIELD
    from app.services.backtest.seam_wiring import named_field_leaves_in

    if isinstance(config, dict) and config.get("benchmark_regime_gates"):
        return True
    return bool(named_field_leaves_in(config, {TREND_FIELD, VOL_FIELD}))


def _config_uses_downtrend_overlay(config: Any) -> bool:
    """True when ANY expert in the run has ``downtrend_overlay_enabled`` switched on.

    The down-trend trigger of the regime overlay reads the published SPY benchmark regime
    (``regime_overlay.is_downtrend_now``), which is built only for a run that needs it. Reading the
    expert settings here (the same dicts the engine builds its experts from) makes the calendar
    exist whenever the trigger CAN fire, with the spy gate flag off. Settings may arrive as 0/1/"1"
    from the GA, hence ``coerce_bool``.
    """
    from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool

    if not isinstance(config, dict):
        return False
    for spec in config.get("experts") or []:
        settings = spec.get("settings") if isinstance(spec, dict) else None
        if not settings or "downtrend_overlay_enabled" not in settings:
            continue
        if coerce_bool(settings["downtrend_overlay_enabled"]):
            return True
    return False


def _run_needs_benchmark_regime(config: Any) -> bool:
    """The benchmark calendar is required when the run is gated on SPY OR a down-trend overlay is on."""
    return _config_uses_benchmark_regime(config) or _config_uses_downtrend_overlay(config)


def _benchmark_calendar_for_run(raw_ohlcv: Any, config: Dict[str, Any]):
    """The benchmark calendar when this run needs it, else None WITHOUT touching the cache."""
    if not _run_needs_benchmark_regime(config):
        return None
    return _build_benchmark_regime_calendar(
        raw_ohlcv, config["start_date"], config["end_date"], resolve_job_history_source(config))


_SPREAD_KEYS = ("option_spread_model", "option_spread_pct", "option_spread_min_tick")
#: Where a STANDALONE row records its option spread model (``Backtest.strategy_params``, the
#: camelCase shape ``_build_standalone_rerun_config`` reads back).
STORED_SPREAD_MODEL_KEY = "optionSpreadModel"


def _default_option_spread_model(account_settings: Dict[str, Any], backtest_id: Any) -> None:
    """An OPTIONS run from the API/UI that states no spread at all gets the CURRENT model,
    explicitly.

    The frontend sends no spread keys, and the account refuses an options run whose model is
    unstated (no silent zero spread). So the create path -- and a standalone re-run of a row
    that never recorded one -- names ``SPREAD_MODEL_VERSION`` here, in the config itself, logs
    that it did, and the caller writes it onto the row (``record_option_spread_model``) so the
    choice is visible and a later re-run reproduces it. A payload that states ANY spread key is
    left exactly as stated (and the account validates it).
    """
    if any(k in account_settings for k in _SPREAD_KEYS):
        return
    from ba2_common.core.option_spread_model import SPREAD_MODEL_VERSION
    account_settings["option_spread_model"] = SPREAD_MODEL_VERSION
    logger.info(
        "Backtest %s: options run states no spread model; applying the current model %r "
        "(recorded on the row).", backtest_id, SPREAD_MODEL_VERSION)


def record_option_spread_model(db: Any, bt: Any, config: Dict[str, Any]) -> None:
    """Write the run's option spread model onto a STANDALONE row's ``strategy_params``.

    Only when the row does not already record one and the run config names one (an options
    run). Optimization-derived rows are skipped: their config lives on the optimization and
    already carries the launcher's explicit model.
    """
    if getattr(bt, "optimization_id", None):
        return
    model = (config.get("account_settings") or {}).get("option_spread_model")
    sp = dict(bt.strategy_params or {})
    if model is None or sp.get(STORED_SPREAD_MODEL_KEY) == model:
        return
    sp[STORED_SPREAD_MODEL_KEY] = model
    bt.strategy_params = sp
    db.commit()


def _option_spread_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The option-spread slice of ``account_settings`` from an API/CLI payload.

    Passes through ONLY what the payload states -- ``option_spread_model`` and the legacy
    ``option_spread_pct``/``option_spread_min_tick`` -- and invents nothing. In particular an
    absent knob is NOT written as 0.0: that would be a silent zero-spread run. An options run
    whose payload states no spread keys at all gets the current model written explicitly (and
    recorded) by ``_build_config``; one that states an incomplete set is refused by
    ``BacktestAccount._resolve_spread_model``. An equity run needs none of these keys.
    """
    out: Dict[str, Any] = {}
    if payload.get("option_spread_model") is not None:
        out["option_spread_model"] = str(payload["option_spread_model"])
    for key in ("option_spread_pct", "option_spread_min_tick"):
        if payload.get(key) is not None:
            out[key] = float(payload[key])
    return out


def apply_option_spread_record(results: Dict[str, Any], account: Any) -> None:
    """Stamp the run's option spread model (and quote-vs-fallback fill counts) on ``results``.

    Only for an OPTIONS run (the account carries an option reader): an equity run's results
    stay byte-identical.
    """
    if getattr(account, "has_options_provider", False):
        results.update(account.option_spread_record())


def run_daily_backtest(
    config: Dict[str, Any],
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Run ONE daily multi-asset backtest synchronously, in-process, and return the
    results metric blob (the ``results.build_results`` shape).

    This is the SYNCHRONOUS core extracted from ``handle_daily_backtest`` so it can be
    called directly (e.g. by the joint genetic optimizer fitness function, which must
    NOT enqueue a sub-task under ``max_workers=1``). It opens the per-run trading DB,
    seeds the account + experts, runs ``DailyBacktestEngine``, and converts the finished
    account into the full metric blob.

    Determinism: the engine seeds ``random``/``numpy`` from ``config["seed"]`` at the start
    of ``run()`` so a run is byte-reproducible (same cache + same config + same seed =>
    identical equity curve / metrics).

    Args:
        config: the engine run config dict (the shape ``_build_config`` produces). Required
            keys: ``backtest_id``, ``account_settings``, ``enabled_instruments``,
            ``start_date``, ``end_date``, ``warmup_days``, ``experts``, ``seed``.
        progress_cb: optional ``callable(pct: float, msg: str)`` invoked once per bar
            (the handler wires pause/progress through it). Defaults to a no-op so a direct
            in-process call (the optimizer) needs no task queue.

    Returns:
        The results dict (``build_results`` output): total_trades / win_rate / total_return /
        sharpe_ratio / max_drawdown / profit_factor / ... + equity_curve / drawdown_curve /
        trades.
    """
    from ba2_common.core.db import activity_logging_disabled
    from ba2_common.logger import file_logging_disabled
    from ba2_providers.fmp_common import frozen_ttl_cache, hermetic_fmp_history

    from app.services.backtest.backtest_account import BacktestAccount
    from app.services.backtest.backtest_db import (
        backtest_trading_db,
        seed_account_definition,
    )
    from datetime import timedelta

    from app.services.backtest.daily_engine import DailyBacktestEngine
    from app.services.backtest.price_source import (
        AsOfClampedOHLCVProvider,
        AsOfPriceSource,
        MemoizedOHLCVProvider,
    )
    from app.services.backtest.results import build_results, require_option_trade_records
    from app.services.backtest.seam_wiring import (
        clear_backtest_market_conditions,
        install_backtest_market_conditions,
        make_indicator_provider,
        normalize_market_condition_keys,
        set_backtest_history_source,
        set_backtest_ohlcv_override,
        wire_backtest_seams,
    )

    progress = progress_cb or (lambda pct, msg: None)

    # Accept ISO string dates: the joint optimizer's _build_daily_trial_config forwards the
    # dates straight from the JSON optimization_config (strings), and AsOfPriceSource.preload
    # does start - timedelta. Coerce once here so every caller (CLI/API/optimizer) is safe.
    config = {
        **config,
        "start_date": _parse_dt(config["start_date"], "start_date"),
        "end_date": _parse_dt(config["end_date"], "end_date"),
        # The OHLCV history this run reads, resolved ONCE (unstamped = the legacy fmp; an unknown
        # stamp refuses) and written back so every later reader of this config agrees.
        OHLCV_HISTORY_SOURCE_KEY: resolve_job_history_source(config),
        # Where the run's analyst estimates come from (named by the job, never defaulted).
        ESTIMATES_SOURCE_KEY: _estimates_source_mod.resolve_job_estimates_source(config),
        # Per-day DYNAMIC screener universe (screener-settings optimization). The optimizer's
        # trial config sets ``screener_runtime`` ({"store", "settings"[, "cadence_days"]}); the
        # engine reads it (``self._screener_runtime``) to gate ENTRIES to the per-day screened
        # universe. Forwarded explicitly here so the engine constructor receives it; absent/None
        # on every non-screener run -> the engine's entry gate is a no-op (behaviour unchanged).
        "screener_runtime": config.get("screener_runtime"),
        # Market-condition entry gates (design 2026-09-15): absent on every existing config, which
        # means no profile -- nothing is installed and no adapter is imported for the run. That
        # default is DELIBERATE back-compat (every persisted config predates the keys), not a
        # hidden fallback: install_backtest_market_conditions refuses a profile-less run whose
        # rules contain market-condition leaves, so a config that LOST the pin fails loudly
        # instead of evaluating every gate as no_context and placing zero entries.
        # Normalised ONCE here, to the plural shape, so no later reader has to know which of the
        # two shapes (Task 10 plural, or the legacy singular pair every persisted run carries)
        # this particular config arrived in.
        **normalize_market_condition_keys(config),
    }
    if "multi_expert" in config:   # optional block: a multi-expert run only
        # The run's OWN copy: seeding a live member appends its rule-import notes to its block
        # (_build_live_member_expert), which must never reach the caller's config.
        config["multi_expert"] = copy.deepcopy(config["multi_expert"])

    # Free the PREVIOUS run's OHLCV memo if this run's working set (universe + window + interval)
    # differs. The memo is kept across one job's GA population (the big perf win) but the pool
    # workers + the master process are long-lived across jobs, so without this they accumulate every
    # band's universe (504-symbol large-cap, then 814-symbol mid-cap, then small-cap, ...) and never
    # free it — the worker memory leak. This chokepoint covers ALL callers (remote/local pool
    # workers, the master's in-process top-N persist, parallel=1, standalone) in one place.
    from app.services.backtest.price_source import evict_memo_if_working_set_changed
    evict_memo_if_working_set_changed((
        tuple(sorted(config.get("enabled_instruments") or [])),
        config.get("execution_interval", "1d"),
        str(config["start_date"]), str(config["end_date"]),
        int(config.get("warmup_days") or 0),
        config[OHLCV_HISTORY_SOURCE_KEY],
    ))

    # Options seam: a present ``options_cache_db`` flags an options run. Validate the SERVING
    # VENDOR's options-history floor BEFORE the run starts (clear error vs. silently empty
    # chains); which vendor that is follows from which store the run reads (``options_store``,
    # default ``sqlite`` -> Alpaca). Equity-only runs (no cache db) are unaffected.
    #
    # The READER itself is built further down, once ``ps`` exists: the parquet backend needs a
    # spot source for its Black-Scholes greeks and the run's AsOfPriceSource is it. The sqlite
    # backend ignores that argument and is constructed exactly as before.
    options_cache_db = config.get("options_cache_db")
    uses_options = bool(options_cache_db)
    validate_options_window(config["start_date"], uses_options,
                            backtest_options_provider(config))
    # OUTPUT SHAPE, stated by the caller: an options run must say whether its trade rows carry
    # the option trade record -- refused HERE, before the run, rather than after hours of it.
    if uses_options:
        require_option_trade_records(config)

    resolver = wire_backtest_seams()
    account_id = 1

    # Backtest perf, scoped to the whole run (live path unaffected):
    #   * frozen_ttl_cache()      — FMP fundamentals are fetched once per symbol and reused
    #                               for every as_of bar (no 15-min TTL re-fetch mid-run).
    #   * activity_logging_disabled() — silence the per-bar ActivityLog write churn (from
    #                               TradeActionEvaluator / TradeRiskManagement), which would
    #                               otherwise serialize thousands of writes through the DB lock.
    # The per-run trading DB is RAM-only by default (fast GA fitness path); a tagged top-N
    # re-run sets ``persist_trading_db`` so its full instance/analysis rows are kept on disk.
    _persist_db = bool(config.get("persist_trading_db", False))
    # hermetic_fmp_history(): a backtest must run from PRE-WARMED caches only (0 network fetches);
    # a missing per-symbol history raises FMPHistoryCacheMiss instead of silently fetching mid-run.
    # file_logging_disabled(): file logging is LIVE-only — suppress the rotating FILE handlers for
    # this run so in-process re-run worker THREADS (serve) never race on RotatingFileHandler
    # rollover/close ("I/O operation on closed file"). STDOUT still logs.
    with backtest_trading_db(config["backtest_id"], in_memory=not _persist_db), \
            frozen_ttl_cache(), hermetic_fmp_history(), activity_logging_disabled(), \
            file_logging_disabled():
        seed_account_definition(account_id, config["account_settings"])

        # Time-machine price source backed by the FMP OHLCV provider (as_of-aware).
        # execution_interval governs the FILL clock granularity (default 1d). Intraday
        # values (e.g. "1h", "15m") give finer open/close fill detection; it is decoupled
        # from whatever interval the experts request via the provider seam in _gather.
        interval = config.get("execution_interval", "1d")
        # Memoize each symbol's full [start - warmup, end] OHLCV series in process memory ONCE
        # and serve every get_ohlcv_data call as an in-memory slice. The worker process stays
        # alive across the whole GA population, so this load is paid ~once per worker instead of
        # re-reading + re-parsing the disk cache on every bar (the dominant cost — ~370s of an
        # 836s 6-month profile). Used by the fill-engine preload, the expert price/data path
        # (via the seam override below) AND the clamped indicator/ATR path.
        # The job's own history (fmp | alpaca): the ONE place the raw provider is chosen. Option
        # runs on a source other than fmp refuse here, before any bar is read.
        refuse_option_job_on_unsupported_source(
            config, uses_options=bool(config.get("options_cache_db")), where="run_daily_backtest")
        raw_ohlcv = job_history_provider(config)
        set_backtest_history_source(resolve_job_history_source(config))
        fetch_start = config["start_date"] - timedelta(days=int(config["warmup_days"]))
        # cached_only=True: a backtest is HERMETIC — serve bars from the on-disk caches only and
        # raise a clear BacktestCacheMiss (aggregated by preload) for any symbol absent from every
        # cache layout, instead of network-fetching mid-run (429 backoff -> multi-minute hang) or
        # silently skipping it. Pre-cache with `ba2-test fetch-cache` / `build-screener-metrics`.
        ohlcv = MemoizedOHLCVProvider(
            raw_ohlcv, fetch_start, config["end_date"], interval=interval, cached_only=True
        )

        ps = AsOfPriceSource(ohlcv_provider=ohlcv, interval=interval)
        # The ONE knowability rule for daily data lives on the price source (the clock owner);
        # binding makes every DAILY read through the memoized provider obey it on an intraday
        # clock (no-op on a daily clock). See AsOfPriceSource.knowable_daily_end.
        ohlcv.bind_price_source(ps)
        # CROSS-INTERVAL BASIS PREFLIGHT (job start, on THIS process: a worker's cache can differ from the
        # master's). An intraday-clock job, or an options job whose drawdown refinement reads 5-minute bars,
        # must find every symbol's intraday cache on the daily cache's price level; otherwise it raises
        # IntradayBasisMismatch / IntradayBasisStale (job-fatal) before the first bar is loaded. Once per
        # process per (universe, window): see intraday_basis_preflight.
        from app.services.backtest.intraday_basis_preflight import require_for_config
        basis_report = require_for_config(config, provider=type(raw_ohlcv).__name__)
        ps.preload(
            config["enabled_instruments"],
            config["start_date"],
            config["end_date"],
            warmup_days=config["warmup_days"],
        )

        # ONE option reader, chosen explicitly and defaulting to sqlite (options_store.py).
        # Built here rather than above only because the parquet backend derives its greeks
        # from ``ps``'s underlying closes; for the sqlite backend this is the same
        # ``HistoricalOptionsProvider(options_cache_db)`` construction as before, and for an
        # equity-only run it is still None.
        #
        # An options run ALSO gets the verified split basis of its universe (plan Part E:
        # option strikes are as traded, these closes are split-adjusted); building it refuses
        # the run here, before the first bar, when any symbol's basis cannot be stated. An
        # equity-only run gets (None, None) and reads nothing extra.
        from app.services.backtest.options_store import build_options_run

        options_provider, split_basis = build_options_run(
            config, price_source=ps, ohlcv_provider=ohlcv)

        account = BacktestAccount(
            account_id, ps, config["account_settings"], options_provider=options_provider,
            split_basis=split_basis,
            # The STATED value on an options run (refused above when absent); an equity run
            # never builds an option record, so True there changes nothing.
            option_trade_records=(require_option_trade_records(config) if uses_options
                                  else True),
        )
        account.set_suspension_events(_suspension_events_for(config))
        account.set_delisting_terminals(_delisting_terminals_for(config))
        resolver.register_account(account_id, account)

        if "multi_expert" in config:   # optional block: present only on a multi-expert run (any member count)
            experts = _build_member_experts(config, resolver, account_id)
            if len(config["multi_expert"]["members"]) > 1:
                account.enable_shared_book()
        else:
            experts = _build_experts(config, resolver, account_id)

        # Route the expert's OHLCV fetches (LiveProviderBundle.ohlcv / price_at_date) through the
        # memoized provider too. The expert self-clamps (it passes end_date=as_of), so the memo's
        # in-memory slice is as_of-correct without an extra wrapper.
        set_backtest_ohlcv_override(ohlcv)
        try:
            # The resolver is the handle the run's telemetry reads its rows through; None on
            # every profile-less run, which is what makes the block below a no-op there.
            market_condition_resolver = install_backtest_market_conditions(config, ps)
            market_condition_record = None
            if market_condition_resolver is not None:
                from app.services.backtest.market_condition_bt import MarketConditionRunRecord
                # EXPLICIT, no default: ``config`` was normalised at the top of this function
                # and ``install_backtest_market_conditions`` read the same key with ``[...]``
                # to decide whether to install at all, so a resolver existing means the key
                # exists and names a registered profile. A second ``or "none"`` here would only
                # be able to mislabel a run whose gates were on.
                market_condition_record = MarketConditionRunRecord(
                    market_condition_resolver,
                    profiles=config["market_condition_profiles"],
                    manifests=config["market_condition_manifests"])
            # Clamp the indicator/ATR OHLCV fetches to the backtest clock: PandasIndicatorCalc
            # and get_latest_atr fetch with end_date=now(), which would leak future bars into the
            # ATR/indicators used for sizing + rule conditions. The clamp follows ps.set_clock();
            # the inner memoized provider serves the actual bars from memory.
            indicator_provider = make_indicator_provider(
                ohlcv_provider=AsOfClampedOHLCVProvider(ohlcv, ps)
            )

            engine = DailyBacktestEngine(
                account=account,
                experts=experts,
                price_source=ps,
                config=config,
                progress_cb=progress,
                indicator_provider=indicator_provider,
                regime_calendar=_build_regime_calendar(
                    raw_ohlcv, config["start_date"], config["end_date"],
                    resolve_job_history_source(config)),
                benchmark_calendar=_benchmark_calendar_for_run(raw_ohlcv, config),
                benchmark_regime_required=_run_needs_benchmark_regime(config),
                market_condition_record=market_condition_record,
            )
            # EVENT-data half of the knowability rule: on an intraday clock the readers admit an
            # item only from the instant it was public (ba2_common.core.knowability); the flag is
            # thread-local and lives exactly as long as this run.
            from ba2_common.core.knowability import intraday_decisions
            with intraday_decisions(ps.is_intraday, scan_cutoff=ps.scan_cutoff_date):
                engine.run()
            # NO SILENT FAILURE at the result level: an expert whose analysis passes mostly raised
            # (and were skipped per symbol / per bar) traded nothing for a reason that is not the
            # strategy. Refuse the run (no result, no fitness; a GA trial reports "trial failed").
            engine.refuse_if_analysis_failing()
            # Same discipline for the fill-time stop/target re-base: one summary line, and a refusal
            # when too many stops had no anchor to re-base from.
            fill_rebase = engine.refuse_if_rebase_unanchored()
            # ...and at the universe level: a gate selection outside the loaded static universe is a pick
            # the run could never trade (the screener-universe bug). Refused (job-fatal) under the
            # superset rule; a legacy frozen list only warns.
            engine.refuse_if_screener_universe_outside()

            # build_results consumes the SAME account (get_balance_history / get_filled_trades).
            results = build_results(account, config)
            # Funded entries the account refused at submit (cancelled, as live). Only when there
            # were any, so a run without a refusal keeps exactly the results it had.
            from app.services.backtest.daily_engine import refused_entries_result
            refused_record = refused_entries_result(engine)
            if refused_record is not None:
                results["refused_entries"] = refused_record
            if ps.is_intraday:
                # What the intraday-clock rule dropped, so a REDUCED universe / lost decision is
                # visible in the persisted result (intraday runs only; absent on a daily clock).
                results["intraday_clock"] = {
                    **engine.intraday_counters,
                    **account.intraday_counters,
                    "sessions_without_decision_bar": dict(
                        getattr(engine, "sessions_without_decision_bar", {})),
                }
            # How option fills were priced (plan Part F). Options runs only, so an equity
            # run's results are exactly what they were.
            apply_option_spread_record(results, account)
            # Which risk-free rate the option greeks and Black-Scholes marks used: the as-of
            # FRED DGS3MO series, or an explicit constant the run chose. Options runs only.
            from app.services.backtest.options_store import apply_risk_free_rate_record
            apply_risk_free_rate_record(results, account)
            if market_condition_record is not None:
                # RESEARCH METADATA, added after the metrics are computed so it cannot reach
                # any of them: the per-run counters, and the entry state attached to the trades
                # it explains (design section 7's attribution input). With the profile off the
                # record is None, no key is added, and ``results`` is what it has always been.
                from app.services.backtest.market_condition_bt import apply_market_condition_block
                apply_market_condition_block(results, market_condition_record)
            # Stamp this run's trade-frequency objective so compute_fitness scores the expert on
            # ITS cadence, not the platform default. Done here because run_daily_backtest is the
            # single chokepoint every path goes through (trial worker, master top-N persist,
            # parallel=1), so both compute_fitness call sites get it without touching either.
            results["analysis_failures"] = engine.analysis_failures_record()
            # Entry-gate counts: STYLE jobs only (their run config carries ``option_style``), so
            # every other lane's stored results and trial rows keep their shape.
            _eg_rec = engine.entry_gate_record() if "option_style" in config else None
            if _eg_rec is not None:
                results["entry_gate_record"] = _eg_rec
            # Whether the entry's stop/target were re-based to the real fill (as live does) and what
            # that did; ``fill_rebase_enabled`` is False only under the measurement hook.
            results["fill_rebase_enabled"] = bool(fill_rebase["enabled"])
            results["fill_rebase"] = fill_rebase
            # Trades closed by their stop/target on the bar the entry FILLED on (review 2026-11-09):
            # before that fix the fill bar was never tested, so these trades survived into the next bar.
            results["fill_bar_exits"] = dict(engine.account.fill_bar_exit_counters)
            _su_rec = engine.screener_universe_record()
            if _su_rec is not None:
                results["screener_universe"] = _su_rec
            if getattr(engine, "_screen_gate", None) is not None:
                engine._screen_gate.assert_complete()                  # job-fatal: a selectable name without bars
                _gd = engine._screen_gate.diagnostics()
                (logger.warning if _gd["no_price_candidate_decisions"] or _gd["outside_preload_candidate_decisions"] else logger.info)(
                    f"screener gate: {_gd['no_price_candidate_decisions']} candidate decisions without a price "
                    f"({_gd['no_price_symbol_count']} symbols), {_gd['outside_preload_candidate_decisions']} outside the preloaded set")
            if getattr(engine, "_members", None) is not None:
                # A >1-member run: each member's OWN panel gate gets the same job-fatal completeness check (the run
                # level carries no screener_runtime there).
                for _mg in engine.member_screen_gates():
                    _mg.assert_complete()
            _sg_rec = screener_gate_results(engine, config)
            if _sg_rec is not None:
                results["screener_gate"] = _sg_rec
            if "multi_expert" in config:   # optional block: present only on a multi-expert run (any member count)
                from app.services.backtest.multi_expert import member_attribution
                # EXTENDS the Task 11c rows (id, label, class, source, notes); never drops the notes.
                results["multi_expert"] = member_attribution(engine, account, config)
            results.update(_car_trade_thresholds_for_experts(config))
            if basis_report is not None:
                # Recorded on the result: what was judged, and every symbol that could NOT be (never ok).
                results["intraday_basis_preflight"] = basis_report.to_dict()
            _record = _decision_time_record(engine, config)
            if _record is not None:
                results["decision_time"] = _record
            return results
        finally:
            # Drop the per-run OHLCV override so it never leaks into a later (non-backtest) call.
            set_backtest_ohlcv_override(None)
            set_backtest_history_source(None)
            clear_backtest_market_conditions()


def screener_gate_results(engine: Any, config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``results["screener_gate"]``: WHICH definition and WHICH data the run was gated by, or None without a panel
    gate. A >1-member run (``engine._members``) records each panel-gated member apart, keyed by its instance id
    (``{"members": {id: {"label", ...}}}``); the run level carries no screener_runtime there."""
    members = getattr(engine, "_members", None)
    if members is not None:
        per = {str(iid): {"label": m.label, "criteria_version": m.screener_runtime["criteria_version"],
                          "panel": m.screener_runtime.get("panel"),
                          "panel_fingerprint": m.screener_runtime.get("panel_fingerprint"), "behaviour": "post-fix",
                          **(m.screen_gate.diagnostics() if m.screen_gate is not None else {})}
               for iid, m in members.items() if m.screener_runtime and m.screener_runtime.get("criteria_version")}
        return {"members": per} if per else None
    _sr = config.get("screener_runtime") or {}
    if not _sr.get("criteria_version"):
        return None
    return {"criteria_version": _sr["criteria_version"], "panel_fingerprint": _sr.get("panel_fingerprint"),
            "behaviour": "post-fix",
            **(engine._screen_gate.diagnostics() if getattr(engine, "_screen_gate", None) is not None else {})}


def _decision_time_record(engine, config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``decision_time`` section of a persisted result: the time(s) each pass ran at and how
    many scheduled (session, time) pairs had NO bar (a 15:30 schedule on a 13:00 half day), so a
    stored row shows the decisions it never made. None on a daily clock or without schedule times
    (every run before the decision-time gene keeps the result shape it had)."""
    if config.get("execution_interval", "1d") == "1d":
        return None
    entry = (config.get("run_schedule_override") or {}).get("times")
    manage = (config.get("manage_schedule_override") or {}).get("times")
    if not entry and not manage:
        return None
    return {"entry_times": list(entry or []), "manage_times": list(manage or []),
            "sessions_without_decision_bar": dict(engine.sessions_without_decision_bar)}


def _car_trade_thresholds_for_experts(config: Dict[str, Any]) -> Dict[str, float]:
    """This run's trade-frequency objective, from the experts it names.

    An expert may declare ``car_hard_min_trades_per_year`` / ``car_min_trades_per_year`` to be
    judged on its own cadence instead of the platform default (12/yr floor, full credit at 30/yr).
    A multi-section scorer that gates on agreement trades far less often than a screener expert,
    and on the default objective a perfectly good monthly config is DISQUALIFIED rather than
    ranked -- but changing the default for everyone re-scales the fitness of every config between
    floor and ramp, which would make a grid incomparable with its own completed jobs.

    Mirrors ``_max_remote_slots_for_experts``'s resolution (same _SUPPORTED_EXPERTS lookup). With
    several experts naming a value the TIGHTEST wins, so a mixed run can never be scored more
    leniently than its strictest member. Returns {} when nobody declares one -- the fitness reader
    then falls back to its module defaults, i.e. pre-existing behaviour exactly.

    AN EXPLICIT RUN-LEVEL VALUE WINS OVER THE EXPERT SCAN, and it is the one place the
    "tightest wins" rule is deliberately not applied. The cadence a config can reach is set by
    the STRUCTURE's holding period, not by the expert: the same expert driving a 400-DTE LEAPS
    call and a 35-DTE long call produces trade rates an order of magnitude apart, and no class
    attribute on the expert can tell those two runs apart. So a run that states its objective
    (``ba2test_launcher._apply_option_trade_floor``, grid 2's long-dated keys) has stated it
    ON PURPOSE, and taking the max with an expert's number would silently discard exactly the
    lowering it exists to perform. Absent (every existing run) -> the expert scan below,
    unchanged.
    """
    import importlib

    out: Dict[str, float] = {}
    for key in ("car_hard_min_trades_per_year", "car_min_trades_per_year",
                "car_min_trades_each_year"):
        explicit = config.get(key)
        if explicit is not None:
            out[key] = float(explicit)
            continue
        best = None
        for spec in config.get("experts", []) or []:
            class_name = spec.get("class") if isinstance(spec, dict) else spec
            module_path = _SUPPORTED_EXPERTS.get(class_name)
            if not module_path:
                continue
            try:
                expert_cls = getattr(importlib.import_module(module_path), class_name)
            except Exception:  # noqa: BLE001 — detection must never break a run
                continue
            val = getattr(expert_cls, key, None)
            if val is not None:
                best = float(val) if best is None else max(best, float(val))
        if best is not None:
            out[key] = best
    return out


def _run_facts(config: Dict[str, Any],
               expert_settings: Optional[Dict[str, Any]] = None) -> BacktestRunFacts:
    """The facts the forced-settings table is a function of, read off a TRIAL config.

    The export side reads the same facts off the persisted
    ``optimization_config['backtest']`` block, where two of them are spelled differently
    (``hold_assigned_stock`` lives under ``account_settings`` on both, ``enable_short`` is
    top-level on both). Naming them here is what makes the two reads provably the same read.

    ``expert_settings`` is THIS expert's resolved settings, and the two RM toggles are read
    from there rather than from the run: they are per-expert genes, and the table's forced
    values are applied over ``decision_settings`` below, so reading them from anywhere else
    would let the override contradict the settings it is overriding. Today
    ``INERT_RM_TOGGLES`` is merged last into every spec, so this reads False for every run on
    record and nothing moves; the day that pin is lifted, the gene's real value flows through
    with no edit here.

    Through ``coerce_bool`` because that is the whole reason these two were pinned: the GA
    passes genes as integers and a bool once round-tripped through the settings writer as the
    JSON string ``"1"``, which ``bool()`` reads as True and ``bool("0")`` reads as True as well.
    """
    account_settings = config.get("account_settings") or {}
    settings = expert_settings or {}

    def _toggle(key: str) -> bool:
        if key not in settings:
            return False
        try:
            return coerce_bool(settings[key])
        except ValueError:
            logger.warning(f"{key}={settings[key]!r} is not a boolean spelling; treating the "
                           f"run as having it OFF, which is what every run on record did")
            return False

    return BacktestRunFacts(
        enable_short=bool(config.get("enable_short")),
        hold_assigned_stock=bool(account_settings.get("hold_assigned_stock")),
        hold_assigned_stock_tags=member_hold_tags_fact(
            account_settings.get("hold_assigned_stock_tags")),
        entry_action=config.get("entry_action"),
        use_atr_stop=_toggle("use_atr_stop"),
        regime_overlay_enabled=_toggle("regime_overlay_enabled"),
    )


def _is_trade_rules(rules) -> bool:
    return any(isinstance(r, dict) and isinstance(r.get("actions"), list)
               for r in (rules or []))


def _seed_enter_for(config: Dict[str, Any], nm: str) -> int:
    """Seed the ENTER ruleset named ``nm`` from ``config``'s rules and return its id. Lifted verbatim from
    ``_build_experts`` (multi-expert backtest, design 2026-12-10): ``config`` is the run config on a single-expert
    run and the member's own config view on a multi-expert run."""
    from app.services.backtest.default_rulesets import (
        seed_enter_long_ruleset,
        seed_enter_long_short_ruleset,
        seed_entry_ruleset_from_rules,
        seed_ruleset_from_tree,
    )

    # UNIFIED RULE MODEL (migration 028): ``entry_rules``/``exit_rules`` carrying TradeRule
    # lists (rows with an ``actions`` LIST) seed their rulesets 1:1 — one EventAction per rule,
    # all actions + continue_processing verbatim, no implicit base gates (builders/converters
    # make bullish+flat explicit). The LEGACY shapes (buy_tree/sell_tree condition trees, the
    # flat entry-bracket list, single-action exit rows) keep working through the historical
    # seeding path until every caller is migrated.
    buy_tree = config.get("buy_tree")
    entry_rules = config.get("entry_rules")
    enable_short = bool(config.get("enable_short"))
    # Pure-option ENTRY (legacy path): when set, the enter_market ruleset fires this option
    # action directly (no equity leg) — the engine submits it directly, because the fired
    # rule's actions are all option actions (per-entry ``trade_cycle.entry_route``, E1).
    # On the unified model an option entry is just an entry rule whose action is the option.
    entry_action = config.get("entry_action")

    if _is_trade_rules(entry_rules):
        return seed_entry_ruleset_from_rules(entry_rules, name=nm)
    # entry_rules == [] (present, non-None, but every rule pruned) is a REAL decision on
    # the GA-optimizer path -- decode_params only ever emits `[]` when the Strategy has an
    # actual unified-model entry_rules template that the genome pruned down to nothing
    # (every buy-N branch disabled), never as a stand-in for "not configured". That must
    # seed a ruleset with ZERO entry rules, not silently fall through to the generic
    # "bullish+flat -> buy" default below -- `if ... or entry_rules:` treated `[]` as
    # falsy, so a fully-pruned genome got quietly re-armed with an unrelated default
    # ruleset, corrupting both the GA's fitness signal for that individual AND the
    # persisted top-N re-run (real trades recorded against a genome that had explicitly
    # disabled every entry path).
    #
    # The standalone/API path's entry_rules is a DIFFERENT thing (an optional entry-time
    # TP/SL bracket riding ON TOP of buy_tree, "absent/empty means no bracket" -- see the
    # field's comment in _build_config) and always co-occurs with a real buy_tree/
    # entry_action there, so gate on their absence to keep that path's `[]` meaning
    # unchanged.
    if entry_rules == [] and not buy_tree:
        # ``and not entry_action`` USED TO BE PART OF THIS GUARD, and it was the sharper
        # half of the same bug (2026-09-02 review, V4). On an OPTION run ``entry_action`` is
        # always truthy -- it is carried run-level for every option key -- so a genome that
        # pruned every member of its entry group fell through to the branch below and got
        # RE-ARMED with ``entry_action`` on a bare permissive gate: the run traded a
        # strategy the genome had explicitly switched off, corrupting both its fitness and
        # the persisted top-N re-run. The empty list is the genome's decision on this path
        # whether or not an option template exists, so honour it -- and say so, loudly,
        # because "this individual has no entry path" is a real result that should never
        # again be indistinguishable from a re-armed default.
        if entry_action:
            logger.error(
                f"_seed_enter({nm!r}): entry_rules is EXPLICITLY EMPTY (every rule pruned) "
                f"while a run-level entry_action is present. Seeding a ruleset with ZERO "
                f"entry rules -- the run-level option entry_action is NOT used to re-arm "
                f"this individual. It will take no entries by construction."
            )
        return seed_entry_ruleset_from_rules(entry_rules, name=nm)
    if buy_tree or entry_action or entry_rules:
        return seed_ruleset_from_tree(buy_tree, name=nm, enable_short=enable_short,
                                      entry_action=entry_action, entry_actions=entry_rules)
    # Nothing configured at all (no buy_tree/entry_action/entry_rules -- entry_rules is
    # None here, i.e. this Strategy has no unified-model template): the legacy "bullish +
    # flat -> buy" convenience default for a bare-minimum standalone/API backtest. On the
    # GA-optimizer path this should be UNREACHABLE (every optimized Strategy has a real
    # entry_rules template by the time it reaches here) -- log loudly if it ever fires so a
    # similar silent-fallback bug can't hide again the way the entry_rules==[] one did.
    logger.warning(
        f"_seed_enter({nm!r}): no buy_tree/entry_action/entry_rules configured -- "
        "falling back to the generic bullish+flat default ruleset. Expected for a bare "
        "standalone/API backtest; NOT expected on the GA-optimizer path."
    )
    return (seed_enter_long_short_ruleset(name=nm) if enable_short
            else seed_enter_long_ruleset(name=nm))


def _seed_exit_for(config: Dict[str, Any], nm: str) -> Optional[int]:
    """Seed the OPEN_POSITIONS ruleset named ``nm`` from ``config``'s rules (None when it has none). Lifted
    verbatim from ``_build_experts``; see ``_seed_enter_for`` (whose comment explains the rule shapes)."""
    from app.services.backtest.default_rulesets import (
        seed_exit_ruleset_from_rules,
        seed_open_positions_ruleset,
    )

    exit_rules = config.get("exit_rules")
    entry_rules = config.get("entry_rules")

    if _is_trade_rules(exit_rules):
        return seed_exit_ruleset_from_rules(exit_rules, name=nm)
    if exit_rules == [] and entry_rules is not None:
        # Same reasoning as _seed_enter: on the GA-optimizer path an explicitly empty
        # exit_rules (alongside a present entry_rules, i.e. this trial IS on the unified-
        # model path) means "every exit rule pruned", not "not configured" -- seed an
        # empty OPEN_POSITIONS ruleset rather than silently returning None (no exit
        # management at all is still a real, distinct outcome the fitness should see).
        return seed_exit_ruleset_from_rules(exit_rules, name=nm)
    return seed_open_positions_ruleset(exit_rules, name=nm) if exit_rules else None


def _build_one_expert(config: Dict[str, Any], spec: Any, idx: int, resolver: Any, account_id: int, *,
                      virtual_equity_pct: float, priority: int,
                      extra_overrides: Dict[str, Any]) -> Tuple[Any, int, Dict[str, Any], Optional[int]]:
    """ONE expert of ``config``: seed its row (share, priority), construct it, persist its settings, register it.
    ``config`` is the run config for a single-expert run and the MEMBER's own config view for a multi-expert run
    (its rules, schedule and run facts). ``extra_overrides`` are merged into the spec's settings BEFORE
    ``_expert_decision_settings`` (empty on every single-expert run).

    Returns the ``(expert_instance, expert_instance_id, settings_dict, ruleset_id)`` tuple described on
    ``_build_experts``."""
    import importlib

    from app.services.backtest.backtest_db import seed_expert_instance
    from app.services.backtest.default_rulesets import seed_enter_long_ruleset

    if isinstance(spec, dict):
        class_name = spec["class"]
        overrides = {**(spec.get("settings", {}) or {}), **extra_overrides}
    else:
        class_name = spec
        overrides = dict(extra_overrides)

    module_path = _SUPPORTED_EXPERTS[class_name]
    module = importlib.import_module(module_path)
    expert_cls = getattr(module, class_name)

    # BYPASS expert (piece 1b): an expert that declares ``bypasses_classic_rm`` does NOT
    # use the enter/exit ruleset or the classic RM. For it we seed NO enter ruleset and
    # enable NO RM gates — it rebalances to target weights via its own
    # FactorPortfolioManager (the engine routes its analyze_as_of targets there directly).
    bypass = bool(getattr(expert_cls, "bypasses_classic_rm", False))

    # LIVE-PARITY (gap #4): the LIVE RM-skip decision keys off
    # ``expert_uses_risk_manager`` (WorkerQueue.py:1473), while the backtest routes off
    # ``bypasses_classic_rm``. For the LOCKED parity scope (classic-RM + bypass only) these two
    # signals MUST agree — a self-executing expert (uses_risk_manager=False) must also declare
    # bypasses_classic_rm, and vice-versa. Fail loud if they diverge, so a future expert that
    # sets only one flag can't silently run a different policy in backtest vs live.
    from ba2_common.core.utils import expert_uses_risk_manager
    self_executes = not expert_uses_risk_manager(expert_cls)
    if bypass != self_executes:
        raise ValueError(
            f"Expert '{class_name}' has inconsistent RM-routing flags: "
            f"bypasses_classic_rm={bypass} but expert_uses_risk_manager="
            f"{not self_executes}. Backtest routes on bypasses_classic_rm while live's RM-skip "
            f"keys off expert_uses_risk_manager — they must agree (set both). See "
            f"docs/plans/2026-07-02-live-backtest-engine-unification.md gap #4.")

    if bypass:
        ruleset_id: Optional[int] = None
        expert_id = seed_expert_instance(
            account_id=account_id,
            expert_class_name=class_name,
            # The ExpertInstance FK is non-nullable; seed a ruleset row to satisfy it even
            # though the engine never evaluates it for a bypass expert.
            enter_market_ruleset_id=seed_enter_long_ruleset(
                name=f"backtest-bypass-{class_name}-{idx}"
            ),
            virtual_equity_pct=virtual_equity_pct,
            priority=priority,
            instance_id=idx,
        )
    else:
        ruleset_id = _seed_enter_for(config, f"backtest-enter-{class_name}-{idx}")
        open_ruleset_id = _seed_exit_for(config, f"backtest-open-positions-{class_name}-{idx}")
        expert_id = seed_expert_instance(
            account_id=account_id,
            expert_class_name=class_name,
            enter_market_ruleset_id=ruleset_id,
            open_positions_ruleset_id=open_ruleset_id,
            virtual_equity_pct=virtual_equity_pct,
            priority=priority,
            instance_id=idx,
        )

    # The expert's declared decision settings: its own defaults + payload overrides.
    decision_settings = _expert_decision_settings(expert_cls, overrides)

    # LOCKED parity scope: refuse a Smart-RM (agentic) classic-path expert — no faithful
    # backtest emulation exists (bypass experts skip the RM entirely, so smart is moot there).
    if not bypass:
        assert_backtestable_risk_mode(class_name, decision_settings)

    expert = expert_cls(expert_id)
    if bypass:
        # No RM gates: a bypass expert never goes through TradeRiskManagement. It DOES need
        # its own universe (FactorRanker resolves it from the ``enabled_instruments``
        # setting), so seed that from the run's universe; persist the decision settings so
        # any self.settings read on the rebalance path matches the engine's _process dict.
        bypass_settings: Dict[str, Any] = {
            "enabled_instruments": (
                {sym: {} for sym in config["enabled_instruments"]},
                "json",
            ),
        }
        for k, v in decision_settings.items():
            bypass_settings[k] = (v, _setting_type(v))
        expert.save_settings(bypass_settings)
    else:
        # Persist the decision settings, THEN force the RM trade-permission gates so they
        # ALWAYS win. These are backtest INVARIANTS: a backtest simulates automated trading,
        # so opening/modification must be enabled and buys allowed. The interface defaults
        # (and the UI settings panel) default these to False — and decision_settings carries
        # whatever the payload sent — so applying the gates AFTER the merge is essential.
        # Applying them BEFORE (the previous order) let a form-sent
        # allow_automated_trade_opening=False overwrite the gate and silently drop EVERY
        # order -> 0 trades for any UI-started backtest. enable_sell follows enable_short.
        gate_settings: Dict[str, Any] = {}
        for k, v in decision_settings.items():
            gate_settings[k] = (v, _setting_type(v))
        # THE ONE TABLE (ba2_common.core.deploy_parity). Written here and READ BY THE
        # EXPORT PAYLOAD, so a gate forced onto a trial's expert cannot be added here
        # without the deploy carrying it to the live ExpertInstance -- the review's V3.
        for k, v in forced_expert_settings(_run_facts(config, decision_settings)).items():
            gate_settings[k] = (v, _setting_type(v))
        expert.save_settings(gate_settings)

    resolver.register_expert(expert_id, expert)
    return (expert, expert_id, decision_settings, ruleset_id)


def _build_experts(
    config: Dict[str, Any], resolver: Any, account_id: int
) -> List[Tuple[Any, int, Dict[str, Any], int]]:
    """Construct + register the (clean) expert instances and seed their backtest DB rows.

    Returns the ``(expert_instance, expert_instance_id, settings_dict, ruleset_id)`` tuples the
    ``DailyBacktestEngine`` iterates. Each expert:
      * gets a seeded ExpertInstance row (account_id + enter ruleset) so the inherited
        decision/RM code resolves it by id;
      * is constructed from its ba2_experts class (``__init__`` runs ``_load_expert_instance``);
      * has its automated-trading gates enabled (``allow_automated_trade_opening``/``enable_buy``)
        so the RM actually sizes + submits the pending orders;
      * is registered on the resolver so the inherited code (and the RM) finds it.

    ``settings_dict`` (fed to ``_process`` via the engine's BacktestContext) is the expert's
    declared decision settings: explicit overrides from the payload spec, else the declared
    defaults from ``get_settings_definitions`` (these are the expert's OWN defaults — not the
    host adding hidden config — so the no-defaults rule is honoured).
    """
    out: List[Tuple[Any, int, Dict[str, Any], int]] = []
    for idx, spec in enumerate(config["experts"], start=1):
        out.append(_build_one_expert(config, spec, idx, resolver, account_id,
                                     virtual_equity_pct=100.0, priority=1, extra_overrides={}))
    return out


# ---------------------------------------------------------------------------
# Multi-expert members (plan 2026-12-10, Task 10)
# ---------------------------------------------------------------------------

def member_order(blocks: List[Dict[str, Any]]) -> List[int]:
    """Instance ids in the order members run on each bar: descending priority (live ``ExpertPriority``), ties by
    spec position = instance id. Live has NO tie-break (equal priorities process concurrently); spec order is the
    deterministic stand-in and the report says so."""
    return [b["instance_id"] for b in sorted(blocks, key=lambda b: (-int(b["priority"]), int(b["instance_id"])))]


def _build_member_experts(config: Dict[str, Any], resolver: Any,
                          account_id: int) -> List[Tuple[Any, int, Dict[str, Any], Optional[int]]]:
    """The multi-expert counterpart of ``_build_experts``: one seeded instance per member (share, reserve, priority,
    enabled), returned in ``member_order``. Seeded in spec order, so instance id = spec position.

    ONE member: seeds exactly what ``_build_experts`` would (same config, id 1), with the member's share and priority
    and its reserve row (0.0 on a parity run, which ``overalloc_reserved_by_others`` excludes as its own).
    MORE than one: each stored-row member is built from its OWN config view (the run config overlaid by its
    ``member_config``: rules, schedule, screener), with its OWN universe as ``enabled_instruments`` (a bypass expert
    seeds its universe setting from it; the run level carries the union)."""
    from ba2_common.core.interfaces.MarketExpertInterface import OVERALLOC_MIN_RES_PCT
    blocks = config["multi_expert"]["members"]
    multi = len(blocks) > 1
    built: Dict[int, Tuple[Any, int, Dict[str, Any], Optional[int]]] = {}
    for b in blocks:
        if b["live"] is not None:
            t = _build_live_member_expert(b, resolver, account_id)
        else:
            member_cfg = config
            extra: Dict[str, Any] = {}
            if multi:
                member_cfg = {**config, **copy.deepcopy(b["member_config"]),
                              "enabled_instruments": list(b["symbols"])}
                # The run level carries no schedule on a >1-member run: each member's own goes into its settings,
                # where the engine's _entry_schedule/_manage_schedule read it (the same keys a deploy writes).
                if member_cfg.get("run_schedule_override"):       # optional per-member key
                    extra["execution_schedule_enter_market"] = member_cfg["run_schedule_override"]
                if member_cfg.get("manage_schedule_override"):    # optional per-member key
                    extra["execution_schedule_open_positions"] = member_cfg["manage_schedule_override"]
            t = _build_one_expert(member_cfg, member_cfg["experts"][0], b["instance_id"], resolver, account_id,
                                  virtual_equity_pct=float(b["virtual_equity_pct"]), priority=int(b["priority"]),
                                  extra_overrides=extra)
        t[0].save_settings({OVERALLOC_MIN_RES_PCT: (float(b["overalloc_min_res_pct"]), "float")})
        built[b["instance_id"]] = t
    return [built[iid] for iid in member_order(blocks)]


def _build_live_member_expert(block: Dict[str, Any], resolver: Any,
                              account_id: int) -> Tuple[Any, int, Dict[str, Any], Optional[int]]:
    """A LIVE member: its rules imported as-is (live link order), its setting rows copied verbatim (so its
    per-symbol ``enabled_instruments`` dict travels whole), its settings resolved by its own reader exactly as live
    resolves them (``resolve_all_settings``). No backtest-forced settings: the live values stand."""
    import importlib

    from ba2_common.core.db import add_instance
    from ba2_common.core.models import ExpertSetting
    from ba2_common.core.rules_export_import import RulesImporter
    from app.services.backtest.backtest_db import seed_expert_instance
    from app.services.backtest.default_rulesets import seed_enter_long_ruleset

    live = block["live"]
    name = live["class_name"]
    iid = int(block["instance_id"])
    cls = getattr(importlib.import_module(_SUPPORTED_EXPERTS[name]), name)
    bypass = bool(getattr(cls, "bypasses_classic_rm", False))

    def imported(body: Optional[Dict[str, Any]], slot: str) -> Optional[int]:
        if body is None:
            return None
        rid, warnings = RulesImporter.import_ruleset({"ruleset": copy.deepcopy(body)})
        for w in warnings:      # e.g. a rule name another member's import already took: renamed or reused
            note = (f"{block['label']} (live instance {live['instance_id']}): {slot} ruleset import: {w}")
            logger.warning(f"multi-expert {note}")
            block["notes"].append(note)          # the run's own copy of the block (run_daily_backtest)
        return rid

    enter_id = imported(live["enter_ruleset"], "enter")
    if enter_id is None:
        if not bypass:      # read_live_instance refuses this; re-checked so a hand-built block cannot slip past
            raise ValueError(f"live member {iid} ({name}): a classic expert has no enter ruleset")
        # The ExpertInstance FK is non-nullable; a bypass expert never evaluates it (as _build_one_expert).
        enter_id = seed_enter_long_ruleset(name=f"backtest-live-bypass-{name}-{iid}")
    open_id = imported(live["open_positions_ruleset"], "open-positions")
    seeded = seed_expert_instance(account_id=account_id, expert_class_name=name, enter_market_ruleset_id=enter_id,
                                  open_positions_ruleset_id=open_id,
                                  virtual_equity_pct=float(block["virtual_equity_pct"]),
                                  instance_id=iid, priority=int(block["priority"]))
    for row in live["setting_rows"]:
        add_instance(ExpertSetting(instance_id=seeded, **copy.deepcopy(row)))
    expert = cls(seeded)
    settings = expert.resolve_all_settings()
    if not bypass:
        assert_backtestable_risk_mode(name, settings)
    resolver.register_expert(seeded, expert)
    return (expert, seeded, settings, None if bypass else enter_id)


def new_job_expert_settings(class_name: str, settings: Dict[str, Any]) -> Dict[str, Any]:
    """The expert settings a NEW job records: ``settings`` plus the CURRENT definition default of
    every setting whose default changed after results were produced
    (``ba2_common.core.legacy_setting_defaults``). Without it the job's config would not state the
    key, and ``_expert_decision_settings`` reads an unstated changed key as the LEGACY value.

    Call it where a job/run config is CREATED (launcher optimize/optimize-batch, the optimize and
    backtest APIs), never on a stored config. Experts without a changed default come back
    unchanged (a copy), without being resolved."""
    import importlib
    from ba2_common.core.legacy_setting_defaults import materialise_current_defaults

    def _definitions(name: str) -> Dict[str, Any]:
        module = importlib.import_module(_SUPPORTED_EXPERTS[name])
        return getattr(module, name).get_settings_definitions()

    return materialise_current_defaults(class_name, settings, _definitions)


def new_job_expert_specs(specs: List[Any]) -> List[Any]:
    """A NEW job's ``experts`` list with :func:`new_job_expert_settings` applied to each spec. A bare
    class-name spec becomes ``{"class", "settings"}`` only when that expert has a changed default;
    every other spec is returned as given (an unknown class is left for the handler to refuse)."""
    out: List[Any] = []
    for spec in specs:
        if isinstance(spec, dict) and spec.get("class"):
            settings = spec.get("settings") or {}
            stated = new_job_expert_settings(spec["class"], settings)
            out.append(spec if stated == settings else {**spec, "settings": stated})
        elif isinstance(spec, str):
            stated = new_job_expert_settings(spec, {})
            out.append({"class": spec, "settings": stated} if stated else spec)
        else:
            out.append(spec)
    return out


def _expert_decision_settings(expert_cls: Any, overrides: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve the expert's decision settings dict: declared defaults overlaid by overrides.

    Pulls each ``_SETTING_KEYS`` entry from the class's ``get_settings_definitions`` default,
    then applies the payload overrides. The defaults belong to the EXPERT (its own contract),
    not the host — fail-early if a key has neither a default nor an override.

    A key whose definition default CHANGED after results were produced
    (``ba2_common.core.legacy_setting_defaults``) and that the config does not state resolves
    its LEGACY value: such a config predates the change (new jobs state the current default),
    so a re-run, TOP-N rebuild or resumed job reproduces what was measured.
    """
    from ba2_common.core.legacy_setting_defaults import pin_legacy_setting_defaults
    overrides = pin_legacy_setting_defaults(expert_cls.__name__, overrides)
    defs = expert_cls.get_settings_definitions()
    keys = getattr(expert_cls, "_SETTING_KEYS", tuple(defs.keys()))
    settings: Dict[str, Any] = {}
    for key in keys:
        if key in overrides:
            settings[key] = overrides[key]
        elif key in defs and "default" in defs[key]:
            settings[key] = defs[key]["default"]
        else:
            raise ValueError(
                f"{expert_cls.__name__} setting '{key}' has no default and no payload override"
            )
    # Pass through any EXPLICIT overrides that aren't among the expert's own decision keys —
    # e.g. the classic-RM sizing settings (risk_per_trade_pct / atr_multiplier / min_stop_loss_pct
    # / max_virtual_equity_per_instrument_percent) optimized via model:* but read by the RM off
    # the expert (get_setting_with_interface_default), not declared on the expert itself. An
    # override is an intentional caller/optimizer instruction, so it must reach the saved settings.
    for k, v in overrides.items():
        if k not in settings:
            settings[k] = v
    return settings


def _setting_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "str"


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def _persist_results(db: Any, bt: Backtest, results: Dict[str, Any]) -> None:
    """Map the results metric blob onto the ``Backtest`` row's columns + JSON blobs.

    Mirrors ``handle_backtest``'s assignment block so the SAME columns + ``to_dict`` camelCase
    contract + UI consume the daily-engine output unchanged.
    """
    # Basic trade metrics
    bt.total_trades = results["total_trades"]
    bt.winning_trades = results["winning_trades"]
    bt.losing_trades = results["losing_trades"]
    bt.win_rate = results["win_rate"]

    # Return metrics
    bt.total_return = results["total_return"]
    bt.adjusted_total_return = results.get("adjusted_total_return")
    # The GA's composite score, if this row came from an optimizer top-N persist. It arrives on
    # the CONFIG (the optimizer knows it), not in `results` (the engine does not compute it), so
    # it is set by the caller below rather than mapped here.
    bt.annualized_return = results.get("annualized_return")
    bt.buy_hold_return = results.get("buy_hold_return")

    # Risk metrics
    bt.sharpe_ratio = results["sharpe_ratio"]
    bt.sortino_ratio = results.get("sortino_ratio")
    bt.calmar_ratio = results.get("calmar_ratio")
    bt.volatility = results.get("volatility")

    # Drawdown metrics
    bt.max_drawdown = results["max_drawdown"]
    bt.avg_drawdown = results.get("avg_drawdown")
    bt.max_drawdown_duration = results.get("max_drawdown_duration")

    # Trade quality metrics
    bt.profit_factor = results["profit_factor"]
    bt.expectancy = results.get("expectancy")
    bt.sqn = results.get("sqn")
    bt.avg_trade = results.get("avg_trade")
    bt.best_trade = results.get("best_trade")
    bt.worst_trade = results.get("worst_trade")

    # Duration metrics
    bt.avg_trade_duration = results["avg_trade_duration"]
    bt.exposure_time = results.get("exposure_time")

    # Equity metrics
    bt.final_equity = results["final_equity"]
    bt.equity_peak = results.get("equity_peak")

    # Curves + trades (JSON blobs the UI reads as equityCurve/drawdownCurve/trades).
    bt.equity_curve = results["equity_curve"]
    bt.drawdown_curve = results["drawdown_curve"]
    bt.trades = results["trades"]
    bt.results = {k: v for k, v in results.items()
                  if k not in ("equity_curve", "drawdown_curve", "trades")}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _parse_dt(value: Any, field: str) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as e:
        raise ValueError(f"payload.{field} is not a valid ISO date: {value!r} ({e})")


def _fail(db: Any, bt: Backtest, message: str) -> None:
    bt.status = "failed"
    bt.error_message = message[:1000]
    bt.completed_at = datetime.now()
    db.commit()
