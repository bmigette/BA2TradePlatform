"""Custom daily multi-asset backtest engine.

Drives the REAL ba2trade decision/order path against the simulated ``BacktestAccount``,
with NO ``TradeManager`` import — the thin driver loop is re-implemented here from the
SAME packaged pieces the live ``TradeManager.process_expert_recommendations_after_analysis``
uses (BA2TradePlatform/.../core/TradeManager.py lines ~901-1190):

  per bar (a single simulated trading day ``as_of``):
    1. advance the virtual clock + BUST the per-account price cache (the gotcha);
    2. resolve the universe for the bar (static enabled_instruments, filtered to bars);
    3. for each (expert, settings):
         a. build the Phase-1 ``BacktestContext`` (providers / settings / account / as_of);
         b. for each symbol: ``rec = expert.analyze_as_of(as_of, ctx)`` — the SAME _gather+
            _process the live ``run_analysis`` runs — then, for a non-skip / non-HOLD
            actionable recommendation, persist an ``ExpertRecommendation`` row in the
            backtest DB and run it through the enter_market ruleset via
            ``TradeActionEvaluator.evaluate(...).execute(submit_to_broker=False)`` (creates a
            PENDING qty=0 ``TradingOrder``, exactly like live);
         c. once per expert: ``TradeRiskManagement(indicator_provider=<pandas indicators>)
            .review_and_prioritize_pending_orders(expert_instance_id)`` sizes the pending
            orders (classic RM + ``position_sizing.compute_risk_based_quantity`` /
            ``get_latest_atr``), then ``account.submit_order(order)`` for each sized order;
    4. ``account.refresh_orders()`` (the fill engine) + ``account.refresh_transactions()``
       (inherited WAITING->OPENED->CLOSED lifecycle) roll the bar's order/transaction state;
    4c. for a ``classic_options`` sleeve ONLY: ``update_sleeve_breaker`` — the SAME shared
       transition the live exit pass calls — ratchets the sleeve's peak equity and trips or
       re-arms its drawdown breaker, whose latch the entry gate then reads on the next bar.
       An equity trial never reaches it (see ``_option_sleeves``);
    5. ``account.snapshot_equity(as_of)`` records the per-bar equity curve point.

The decision logic is NOT perturbed: ``analyze_as_of`` is byte-identical to the Phase-1
golden path; the engine only wires the as_of clock + the order/RM driver around it.

Determinism: ``random``/``numpy`` are seeded from ``config["seed"]`` before the loop so a
run is reproducible (same cache + same params + same seed => identical equity curve).

Reuses (does NOT redefine):
  * ``ba2_common.core.backtest_context.BacktestContext`` + ``LiveProviderBundle`` (Phase 1).
  * ``ba2_common.core.TradeActionEvaluator.TradeActionEvaluator`` (enter/exit ruleset).
  * ``ba2_common.core.TradeRiskManagement.TradeRiskManagement`` (classic RM + sizing).
  * ``app.services.backtest.seam_wiring.make_indicator_provider`` (ATR injection seam).
  * the host ``BacktestAccount`` (submit_order / refresh_orders / refresh_transactions).
"""
from __future__ import annotations

import bisect
import random
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timezone
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

import numpy as np

from ba2_common.core.ohlcv_history import resolve_job_history_source
from ba2_common.core.schedule_genes import schedule_refusal_message, schedule_weekday_enabled
from ba2_common.core.utils import as_utc_key
from ba2_common.core.suspension_events import is_suspended
from ba2_common.core.backtest_context import BacktestContext, LiveProviderBundle
from ba2_common.core import estimates_source as _estimates_source_mod  # called through the module (tests patch it)
from ba2_common.core.db import add_instance, get_instance
from ba2_common.core.models import ExpertRecommendation, TradingOrder, Transaction
from ba2_common.core.trade_cycle import (
    ENTRY_ROUTE_OPTION, MixedEntryActionsRefused, entry_route, record_max_loss_stop,
    stamp_safeguard_anchor)
from ba2_common.core.types import (
    AnalysisUseCase,
    OrderDirection,
    OrderRecommendation,
    OrderStatus,
    OrderType,
    RiskLevel,
    TimeHorizon,
    TransactionStatus,
)
from ba2_common.core.OptionRiskManagement import (
    option_risk_manager_enabled, update_sleeve_breaker,
)
from ba2_common.core.benchmark_regime import set_benchmark_regime
from ba2_common.core.market_state_scope import run_market_state_scope
from ba2_common.core.TradeConditions import reset_finished_measure_memo
from ba2_common.core.regime_overlay import set_stressed
from ba2_common.logger import logger

from app.services.backtest.entry_gate_bt import EntryGateRecord
from app.services.backtest.seam_wiring import make_indicator_provider, make_atr_cache_indicator_provider


# ---------------------------------------------------------------------------
# Clock + universe hooks
# ---------------------------------------------------------------------------
def _reraise_option_basis_refusal(e: BaseException) -> None:
    """Re-raise the refusals that must END the run out of the engine's per-symbol / per-expiry /
    per-bar ``except Exception`` handlers: the option path's split-basis refusals (plan Part E) AND
    ``StaleAnchorPrice`` (the intraday anchor-price guard: a plain-float or look-ahead anchor reaching
    an order level or a size). The second kind is not a bad symbol: it means the code path builds
    levels from the wrong price, so swallowing it as "one WARNING and a dropped entry" would return a
    quietly reduced-universe result.

    Those handlers turn a failure into a log line so one bad symbol cannot abort a bar. A
    basis refusal is not that: it means every strike, greek and intrinsic value the run
    would produce is in the wrong basis, so it must END the run loudly -- exactly like the
    hermetic cache misses those handlers already re-raise. Only the option path can raise
    these, so an equity run never reaches this.

    ``UntaggedAssignmentRefused`` (stage-2 E2) ends the run for the same reason: a
    member-scoped run assigned a position with no member tag, so whether its stock is held
    (a wheel) or liquidated cannot be known, and every later bar would simulate a guess."""
    from ba2_common.core.assignment_hold import UntaggedAssignmentRefused
    from ba2_common.core.split_basis import SplitBasisRefused
    from ba2_common.core.knowability import StaleAnchorPrice
    from app.services.backtest.option_basis_guard import OptionSpotBasisMismatch
    from app.services.backtest.backtest_account import ComboSettlementRefused
    if isinstance(e, (SplitBasisRefused, OptionSpotBasisMismatch, ComboSettlementRefused,
                      StaleAnchorPrice, UntaggedAssignmentRefused)):
        raise e


def trading_days(start: datetime, end: datetime, price_source) -> List[Any]:
    """The backtest clock = the union of dataset bar keys in ``[start, end]``.

    Using the price source's own bar keys (not a synthetic calendar) keeps the clock
    aligned to available data: no phantom bars when nothing traded. Returns sorted bar
    keys — ``date`` for a daily source, ``datetime`` for an intraday source (so the
    loop steps once per intraday bar). Filtering is done on datetimes so a date key and
    a datetime key compare consistently against the ``[start, end]`` bounds.
    """
    lo = _to_dt(start)
    hi_intraday = getattr(price_source, "is_intraday", False)
    # For an intraday source compare to the exact end timestamp; for a daily source
    # keep the inclusive end-of-day bound (a date key compares within [lo_date, hi_date]).
    hi = _to_dt(end) if hi_intraday else _to_dt(end).replace(hour=23, minute=59, second=59)
    return [d for d in price_source.all_dates() if lo <= _to_dt(d) <= hi]


def resolve_universe(as_of: datetime, config: Dict[str, Any], price_source) -> List[str]:
    """v1 universe: the static ``enabled_instruments`` list, filtered to symbols that
    actually have a bar on ``as_of`` (a symbol with no bar today cannot be analysed/priced).

    Phase 3 replaces the body with the historical-screener reconstruction; the hook
    (signature + filter) is built now so the swap is body-only.
    """
    universe = config["enabled_instruments"]
    if getattr(price_source, "is_intraday", False):
        # INTRADAY clock: a symbol is decidable when a price is KNOWABLE at ``as_of`` (the close of
        # its latest bar that has ended, same or last finished session), NOT only when it printed
        # a bar stamped exactly at ``as_of``. A thin name that did not trade in this one 5-minute
        # window is still analysed live; its order fills at its next bar's open, whenever that
        # opens (BacktestAccount.refresh_orders reads ``next_bar``).
        idx = price_source._dp_index                     # per-tick cut-offs + cursor: no bisect per symbol
        return [s for s in universe if idx(s) >= 0]
    return [s for s in universe if price_source.bar_at(s, as_of) is not None]


#: A run in which MORE than this share of an expert's analysis passes raised (and were swallowed per
#: symbol / per bar by the loops below) is REFUSED at the end of the run: its trades and fitness would
#: measure a broken expert (a basket that fails every day trades nothing and looks like "no edge").
MAX_FAILED_ANALYSIS_SHARE = 0.05
#: ...judged only once an expert has made this many passes (a 2-pass fixture failing once is not a rate).
MIN_ANALYSIS_PASSES_FOR_REFUSAL = 20


def _is_estimates_unavailable(exc: Optional[BaseException]) -> bool:
    """``ba2_common.core.estimates_pit.EstimatesUnavailable`` (by MRO name: no import in the hot path)."""
    return exc is not None and any(k.__name__ == "EstimatesUnavailable" for k in type(exc).__mro__)


class AnalysisFailureRefusal(RuntimeError):
    """The run's analysis passes failed too often for its result to mean anything.

    JOB-FATAL: the GA master aborts the whole optimization on the first trial that raises it
    (``strategy_optimization_handler.JOB_FATAL_ERROR_TYPES``). The structured fields travel in the message
    (expert, passes, failed, share, first error) because a worker returns the TYPE NAME and the text."""

    def __init__(self, message: str, *, expert_id: Any = None, passes: int = 0, failed: int = 0,
                 first_error: Any = None):
        super().__init__(message)
        self.expert_id, self.passes, self.failed, self.first_error = expert_id, passes, failed, first_error


#: A run in which MORE than this share of its entries WITH A STOP could not re-base that stop to the fill
#: (no stamped anchor and no reference price: the stop kept its pre-fill level) is REFUSED: the result
#: would measure stops that live does not have. With every level stamping its anchor this is zero.
MAX_UNANCHORED_STOP_SHARE = 0.05
#: ...judged only from this many entries with a stop on (a 3-entry fixture is not a rate).
MIN_STOP_ENTRIES_FOR_REBASE_REFUSAL = 20


class FillRebaseRefusal(RuntimeError):
    """Too many entries' stops could not be re-based to their fill for the result to mean anything.
    JOB-FATAL (``app.services.job_fatal``)."""



class ScreenerUniverseRefusal(RuntimeError):
    """The per-decision screener gate selected symbols that are NOT in the run's static universe.

    JOB-FATAL (``job_fatal.JOB_FATAL_ERROR_TYPES``): under the superset rule
    (``ba2_providers.screener.universe_superset``) the static universe contains every symbol any genome's
    gate can select, so a non-zero count means the superset logic is wrong again (or the cache/exclusion
    handling changed the list): every genome's result would silently omit tradable picks. The counts travel
    in the message because a worker returns the TYPE NAME and the text."""

    def __init__(self, message: str, *, gate_selected: int = 0, outside: int = 0, examples: Any = None):
        super().__init__(message)
        self.gate_selected, self.outside, self.examples = gate_selected, outside, examples


_FIRST_BAR_WARNED: set = set()   # schedule times already warned about in this process


class _BacktestProviderBundle(LiveProviderBundle):
    """``LiveProviderBundle`` whose ``price_at_date`` is the price KNOWABLE at the decision.

    The inherited read is "the last DAILY close <= as_of". On an intraday clock that is wrong in
    the one way that matters: with daily bars stamped at midnight it is the decision session's
    own FINISHED close at 09:30 (and, once daily reads honour knowability, merely yesterday's
    close, which is not what live's quote returns at 09:30 either). On an intraday clock this
    answers from the run's own intraday series via ``AsOfPriceSource.decision_price`` -- the
    close of the latest bar that has ENDED at the decision instant. On a daily clock it is the inherited read, unchanged.
    """

    def __init__(self, get_provider: Callable[..., Any], price_source: Any, estimates_source: str):
        super().__init__(get_provider, estimates_source=estimates_source)
        self._price_source = price_source

    def price_at_date(self, symbol: str, as_of: Optional[datetime]) -> Optional[float]:
        if as_of is not None and self._price_source.is_intraday:
            return self._price_source.decision_price(symbol, as_of)
        return super().price_at_date(symbol, as_of)


def _screened_symbols_for_bar(
    screener_runtime: Optional[Dict[str, Any]], as_of_dt: datetime,
    cache: Optional[Dict[str, List[str]]],
    *, intraday: bool, gate: Optional[Any] = None, wheel: Optional[Any] = None,
) -> Optional[List[str]]:
    """The dynamic per-day universe of symbols ALLOWED TO ENTER on this bar.

    Returns ``None`` when this run carries no screener (the common case — the gate is then a
    cheap no-op and behaviour is byte-identical to a non-screener run). Otherwise resolves the
    run's effective screener settings against the precomputed metric store AS-OF this bar: the
    LATEST scan date <= the bar (the scan cadence is weekly by default, so the universe holds
    constant between scans). The returned list gates ENTRIES only — open-position management /
    exits are NOT restricted (handled at the call site).

    PERF: the screened set only changes per SCAN DATE (weekly), not per 5-min bar — so (1) the
    as-of scan date is resolved via an O(log n) bisect over the store's memoised sorted scan
    dates (NOT a per-bar ``df['date'] <= day`` object comparison over the whole store, which was
    ~28% of a screener backtest), and (2) the screen for a scan date is computed ONCE and reused
    for every bar in that period via ``cache`` (the engine passes its per-run dict). Without the
    cache (e.g. unit tests) it still returns the correct set, just recomputed each call.

    ``screener_runtime`` = ``{"store": <metric-store dir>, "settings": {screener thresholds}
    [, "excluded_symbols": [...]]}``; the store is memoised per worker by ``load_store``.
    ``excluded_symbols`` (optional) is the launcher's per-run ``--exclude-symbols`` list
    (``backtest_cfg['excluded_instruments']``, threaded here by
    ``strategy_optimization_handler._build_daily_trial_config``) — a defence-in-depth filter on
    the CLASSIC per-bar gate. The engine's own ``entry_universe`` is already intersected with
    ``resolve_universe`` (config['enabled_instruments'], which the launcher already excludes
    from), so for a classic (non-bypass) expert this is redundant with that intersection; it is
    threaded through anyway so this gate is never the one place an excluded symbol could slip
    back in if the two paths ever diverge.
    """
    if not screener_runtime:
        return None
    if screener_runtime.get("criteria_version"):
        # LIVE-SIMULATION gate (criteria live-daily-v2): the DAILY panel gate, evaluated for the decision's
        # own morning.  The weekly store path below is the LEGACY gate, reachable only by a run that carries
        # no criteria_version (a stored pre-simulation row); the two never share a job identity.
        if gate is None:
            raise RuntimeError("screener_runtime carries criteria_version but no PanelGate was built")
        return gate.symbols(as_of_dt)
    from ba2_providers.screener import metric_store as ms

    store = screener_runtime["store"]
    df = ms.load_store(store)
    days = ms.scan_dates(df, store_key=store)
    # THE scan visible at this decision (``metric_store.visible_scan_date``): on an intraday clock a
    # scan dated S is visible iff every session dated <= S has finished at the decision (a Saturday
    # scan from Monday's open, a Wednesday scan only after Wednesday's close); on a daily clock the
    # scan dated <= the bar's date, as before. ``intraday`` is REQUIRED: no caller may default it.
    day = ms.visible_scan_date(days, as_of_dt, intraday=intraday)
    if day is None:
        return []
    # SAME read-side staleness rule as every other store reader (one helper, no divergence).
    ms.check_scan_freshness(as_of_dt.strftime("%Y-%m-%d"), days[-1], days)
    settings = screener_runtime["settings"]
    if wheel is not None:
        # GATE-ONLY + wheel panel (the option matrix): the store gate selects on everything BUT the wheel keys (its
        # own selection unchanged), then ``wheel`` (screener_gate.WheelGate) drops the names failing the filters at
        # the decision. Without a wheel gate the keys stay in and the store gate REFUSES them (never ignores them).
        from ba2_providers.screener.wheel_filters import WHEEL_KEYS
        settings = {k: v for k, v in settings.items() if k not in WHEEL_KEYS}
    if cache is not None and day in cache:
        syms = cache[day]
    else:
        syms = ms.screen_universe_for_day(df, day, settings, screener_runtime.get("excluded_symbols"))
        if cache is not None:
            cache[day] = syms
    return wheel.filter(syms, as_of_dt) if wheel is not None else syms


def _to_dt(d: Any) -> datetime:
    """Normalise a date/datetime/str bar key to a tz-naive ``datetime`` for comparison.

    A ``date`` key becomes that day's midnight; a tz-aware datetime is converted to
    naive UTC. Lets daily (date) and intraday (datetime) clocks be range-filtered uniformly.
    """
    if isinstance(d, datetime):
        return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d
    if isinstance(d, date):
        return datetime(d.year, d.month, d.day)
    if isinstance(d, str):
        return _to_dt(datetime.fromisoformat(d))
    raise TypeError(f"Cannot normalise {d!r} ({type(d)}) to a datetime")


def _as_date(d: Any) -> date:
    """Normalise a datetime/date to a calendar ``date`` (the bar-index key type)."""
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    if isinstance(d, str):
        return datetime.fromisoformat(d).date()
    raise TypeError(f"Cannot normalise {d!r} ({type(d)}) to a date")


def _is_session_close(days: List[Any], i: int) -> bool:
    """Is ``days[i]`` the LAST bar of its trading session (the next bar is another day, or
    there is none)? Always True on a daily clock. Used for once-per-session charges (the short
    borrow accrual). A US session never crosses midnight in ET or UTC, so the calendar day of
    the bar key is the session."""
    return i + 1 >= len(days) or _as_date(days[i + 1]) != _as_date(days[i])


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class _BarDateContext(NamedTuple):
    """The per-bar date-context the schedule check needs, computed ONCE per bar.

    ``_schedule_allows_entry`` ran per expert AND per bar and recomputed
    ``as_of_dt.weekday()`` + ``as_of_dt.strftime("%H:%M")`` every call — on a 5-minute clock
    that strftime alone was a dominant per-bar cost (profiled). Precomputing these once per bar
    in the engine loop and passing the context in removes the redundant work without changing
    which bars are entry bars.

      * ``weekday``: ``as_of_dt.weekday()`` (Mon=0 .. Sun=6) — index into ``_WEEKDAYS``.
      * ``hhmm``: ``"HH:MM"`` of the bar (the intraday ``times`` match key).
      * ``nth_weekday``: the 1-based occurrence of this weekday within its month
        (``(day - 1) // 7 + 1`` -> 1st/2nd/3rd/4th/5th such weekday). Precomputed for a
        future monthly "Nth weekday" schedule mode; the current schedule format has no such
        mode, so it does not (yet) affect gating.
    """
    weekday: int
    hhmm: str
    nth_weekday: int


def _bar_date_context(as_of_dt: datetime) -> _BarDateContext:
    """Compute the per-bar date-context (see ``_BarDateContext``) once for a bar."""
    return _BarDateContext(
        weekday=as_of_dt.weekday(),
        hhmm=as_of_dt.strftime("%H:%M"),
        nth_weekday=(as_of_dt.day - 1) // 7 + 1,
    )


def _schedule_allows_entry(as_of_dt: datetime, schedule: Optional[Dict[str, Any]],
                           is_intraday: bool,
                           ctx: Optional[_BarDateContext] = None) -> bool:
    """Whether ``as_of_dt`` is a scheduled ENTRY bar for an expert.

    Honours the common ``execution_schedule_enter_market`` setting
    ``{"days": {monday..sunday: bool}, "times": ["HH:MM", ...]}``: the expert only
    analyses for NEW positions on enabled weekdays (and, on an intraday clock, only on
    bars whose clock time matches one of ``times`` — so a 5m fill clock still runs the
    expert just once/day). Fills + open-position management run EVERY bar regardless;
    this gate is the "run at" cadence, decoupled from the fill clock.

    A missing/empty schedule means "every bar" (legacy behaviour). On a daily clock the
    ``times`` are ignored (the single daily bar represents the whole session).

    ``ctx`` is the precomputed per-bar date-context (``_bar_date_context(as_of_dt)``). The
    engine builds it ONCE per bar and passes it to every per-expert call so the weekday /
    HH:MM are not recomputed per expert per bar. When omitted (external/legacy callers) it is
    computed on the fly — behaviour is identical either way.
    """
    if not schedule:
        return True
    if ctx is None:
        ctx = _bar_date_context(as_of_dt)
    days = schedule.get("days") or {}
    wd = _WEEKDAYS[ctx.weekday]
    if not schedule_weekday_enabled(days, wd):      # ONE rule, shared with the live scheduler
        return False
    if not is_intraday:
        return True
    times = schedule.get("times") or []
    if not times:
        return True
    return ctx.hhmm in set(times)


# ---------------------------------------------------------------------------
# BYPASS experts run their ENTRY pass on entry bars and rebalance through
# FactorRanker's FactorPortfolioManager. (The spec §3.3 seams that let an expert
# declare its own manager class — ``portfolio_manager_classpath`` — and a
# manage-bar exit pass — ``manages_between_entries`` — were deleted 2026-08-31
# with their sole producer, PremiumSeller; option-model plan Task 12.)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Option expiry / exercise / assignment
# ---------------------------------------------------------------------------
def option_expiry_outcome(opt_type, side, *, strike, spot, qty, multiplier=100):
    """THEORETICAL outcome of one option position at expiry. Pure. Long ITM -> exercise;
    short ITM -> assigned; OTM -> worthless. ITM: call when spot>strike, put when spot<strike.

    NOTE: the engine settles through ``BacktestAccount.settle_single_leg_expiry``, which
    applies the no-orphaned-stock backtest policy on top of this theoretical outcome (a
    long ITM is NEVER exercised — always settled for cash at intrinsic;
    shorts always physically assign, with the assigned stock liquidated at the next bar's
    open). This helper remains the pure ITM/side contract."""
    from ba2_common.core.types import OptionRight, OrderDirection
    itm = (spot > strike) if opt_type == OptionRight.CALL else (spot < strike)
    if not itm:
        return {"action": "worthless"}
    long = side == OrderDirection.BUY
    if opt_type == OptionRight.CALL:
        share_side = "buy" if long else "sell"
    else:
        share_side = "sell" if long else "buy"
    return {"action": "exercise" if long else "assigned", "side": share_side,
            "shares": int(qty) * multiplier, "price": float(strike)}


# ---------------------------------------------------------------------------
# Recommendation -> ExpertRecommendation row
# ---------------------------------------------------------------------------
def rec_is_unpriced(rec: Any) -> bool:
    """True for a recommendation that carries a decision (not a skip, not an ERROR) but no price: the
    expert's ``_decision_price`` found none at this instant (a thin name with no ended bar, a quote that
    could not be read). Nothing can be decided or persisted for it."""
    # a wrong-SHAPE return (a list from a per-symbol expert) is not "unpriced": it keeps failing loudly
    # in the converter (``rec.signal``), it must not be swallowed here.
    return (hasattr(rec, "signal") and not getattr(rec, "skip", False)
            and getattr(rec, "signal", None) != OrderRecommendation.ERROR
            and getattr(rec, "current_price", None) is None)


def _recommendation_to_expert_recommendation(
    rec: Any,
    *,
    expert_instance_id: int,
    symbol: str,
    as_of: datetime,
    allow_hold: bool = False,
    subtype: Optional["AnalysisUseCase"] = None,
) -> Optional[int]:
    """Persist a Phase-1 ``Recommendation`` value object as an ``ExpertRecommendation`` row
    in the backtest DB and return its id (or ``None`` if not actionable).

    Mirrors live ``run_analysis`` step 6 (BA2TradePlatform core) which maps the value
    object to an ``ExpertRecommendation`` row. SKIP and HOLD are NOT persisted as actionable
    rows (the live enter loop filters ``recommended_action != HOLD`` and skips SKIP), so the
    engine returns ``None`` for them — they leave the ledger untouched this bar.

    The row's ``instance_id`` MUST equal the ExpertInstance id so the inherited
    ``_create_transaction_for_order`` derives the correct ``Transaction.expert_id`` (which
    the ruleset position conditions and the RM query by).
    """
    if getattr(rec, "skip", False):
        return None
    if rec_is_unpriced(rec):
        # No decision price: ``ExpertRecommendation.price_at_date`` is NOT nullable and a fabricated
        # price must never be written. Not persisted, exactly like a ``skip`` (the callers count it).
        return None
    action = rec.signal
    if action == OrderRecommendation.ERROR:
        return None
    # HOLD is normally not staged (the enter loop skips it), but the OPEN_POSITIONS pass
    # persists it (allow_hold=True) so exit conditions — days_opened / profit_loss_percent /
    # bearish-vs-not — have a recommendation row to read for a held symbol, exactly like the
    # live OPEN_POSITIONS analysis creates one.
    if action == OrderRecommendation.HOLD and not allow_hold:
        return None

    # expected_profit_percent / confidence are required (non-nullable) on the row; the
    # RM prioritises by expected_profit_percent. Live uses 0.0 when the expert leaves it
    # unset, but our clean experts populate it — fall back to 0.0 only if genuinely None.
    expected_profit = rec.expected_profit_percent
    if expected_profit is None:
        expected_profit = 0.0

    row = ExpertRecommendation(
        instance_id=expert_instance_id,
        market_analysis_id=None,
        symbol=symbol,
        recommended_action=action,
        expected_profit_percent=float(expected_profit),
        # The expert's recommended TP price (FMPRating's analyst target etc.); None for
        # experts with no price target -> the bracket falls back to expected_profit_percent.
        target_price=(None if getattr(rec, "target_price", None) is None
                      else float(rec.target_price)),
        price_at_date=float(rec.current_price),
        details=rec.details or "",
        confidence=(None if rec.confidence is None else float(rec.confidence)),
        risk_level=RiskLevel.MEDIUM,
        time_horizon=TimeHorizon.MEDIUM_TERM,
        # Stamp which use-case produced this rec so the OPEN_POSITIONS manage pass can select it
        # by subtype (gap #5). None for un-stamped callers -> the manage selection's all-rec
        # fallback still finds it.
        subtype=subtype,
        data=(dict(rec.raw_outputs) if rec.raw_outputs else None),
        created_at=as_of,
    )
    return add_instance(row)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------
def refused_entries_result(engine: Any) -> Optional[Dict[str, Any]]:
    """``results["refused_entries"]`` for a finished run: every funded entry the account refused at
    submit (cancelled, as live), or None when there were none -- so a run without a refusal keeps
    exactly the results it had."""
    refused = engine.refused_entries
    if not refused:
        return None
    return {"count": len(refused), "first": refused[:20]}


def _new_su_counters() -> Dict[str, Any]:
    return {"decisions": 0, "gate_selected": 0, "outside_static_universe": 0, "outside_pruned_only": 0,
            "first_examples": [], "_last_allowed": None}


def _check_su_mode(mode: Any) -> None:
    if mode not in (None, "refuse", "warn"):
        raise ValueError(f"screener_universe_guard must be 'refuse', 'warn' or None, got {mode!r}")


def _count_screener_selection(g: Dict[str, Any], loaded: frozenset, static: frozenset, allowed: List[str],
                              as_of_dt: datetime) -> None:
    """Count one gate selection against a loaded universe (``loaded``) and the static universe it was pruned from
    (``static``). The gate memoises its answer per decision key (screen day / time), so a repeated answer is the SAME
    list object: it is counted once per decision, not at every bar that asks."""
    if g["_last_allowed"] is allowed:
        return
    g["_last_allowed"] = allowed
    g["decisions"] += 1
    g["gate_selected"] += len(allowed)
    for sym in allowed:
        if sym in loaded:
            continue
        if sym in static:
            g["outside_pruned_only"] += 1           # inside the job's static universe: the PRUNE is wrong
            kind = "outside_pruned_inside_static"
        else:
            g["outside_static_universe"] += 1       # outside the static universe: the SUPERSET is wrong
            kind = "outside_static"
        if len(g["first_examples"]) < 10 and all(e["symbol"] != sym for e in g["first_examples"]):
            g["first_examples"].append({"symbol": sym, "as_of": str(as_of_dt), "kind": kind})


def _su_record(mode: str, g: Dict[str, Any]) -> Dict[str, Any]:
    return {"mode": mode, "decisions": g["decisions"], "gate_selected": g["gate_selected"],
            "outside_static_universe": g["outside_static_universe"] + g["outside_pruned_only"],
            "outside_static_only": g["outside_static_universe"],
            "outside_pruned_inside_static": g["outside_pruned_only"],
            "first_examples": list(g["first_examples"])}


@dataclass
class _MemberRuntime:
    """One member of a >1-member multi-expert run (design 2026-12-10): its own symbols, its own screener gate and its
    own screener-universe guard (counted against ITS loaded universe, not the run's union, which is weaker: a symbol
    another member lists would satisfy it)."""
    instance_id: int
    label: str
    symbols: frozenset
    screener_runtime: Optional[Dict[str, Any]]
    screen_gate: Any = None
    wheel_gate: Any = None
    screened_cache: Dict[str, List[str]] = field(default_factory=dict)
    su_mode: Optional[str] = None
    su_static: frozenset = frozenset()
    su: Dict[str, Any] = field(default_factory=_new_su_counters)

    @classmethod
    def build(cls, block: Dict[str, Any], price_source: Any, config: Dict[str, Any]) -> "_MemberRuntime":
        """The member's runtime from its block, built exactly as ``DailyBacktestEngine.__init__`` builds the run-level
        one from a single-expert config (same gates, same store/history check, same guard validation)."""
        mc = block["member_config"]
        rt = mc.get("screener_runtime")        # optional, exactly as config.get("screener_runtime") in __init__
        gate = wheel = None
        if rt and rt.get("criteria_version"):
            from app.services.backtest.screener_gate import PanelGate
            gate = PanelGate(rt, price_source, intraday=price_source.is_intraday,
                             history_source=resolve_job_history_source(config))
        if rt and rt.get("wheel_panel"):
            from app.services.backtest.screener_gate import WheelGate
            wheel = WheelGate(rt, intraday=price_source.is_intraday,
                              history_source=resolve_job_history_source(config))
        if rt and rt.get("store"):
            from ba2_providers.screener import metric_store as _ms
            _ms.require_store_history_source(rt["store"], resolve_job_history_source(config))
        # The guard, as the run level reads it: absent = not a screener-universe job (not "forgotten").
        mode = mc["screener_universe_guard"] if "screener_universe_guard" in mc else None
        _check_su_mode(mode)
        symbols = frozenset(block["symbols"])
        static = (frozenset(mc["screener_static_universe"])
                  if mode and "screener_static_universe" in mc else symbols)
        return cls(int(block["instance_id"]), str(block["label"]), symbols, rt, gate, wheel,
                   su_mode=mode, su_static=static)


@contextmanager
def _own_room(expert: Any) -> Iterator[None]:
    """>1-member observation only: inside, ``expert``'s balance breakdown reports its OWN room (virtual - used) as
    available, i.e. the account's clamps (shared buying power, other members' reserve, the margin ceiling) lifted,
    and is otherwise the live breakdown read at that instant. Restored on exit, whatever happens inside."""
    had_own = "_available_balance_breakdown" in vars(expert)
    real = expert._available_balance_breakdown

    def own_room(*args: Any, **kwargs: Any) -> Any:
        b = real(*args, **kwargs)
        return None if b is None else b._replace(available=b.virtual - b.used)

    expert._available_balance_breakdown = own_room
    try:
        yield
    finally:
        if had_own:
            expert._available_balance_breakdown = real
        else:
            del expert._available_balance_breakdown


class DailyBacktestEngine:
    """Daily multi-asset simulator driving the real ba2trade order path.

    Args (keyword-only):
        account: the wired ``BacktestAccount`` (already registered on the resolver).
        experts: list of ``(expert_instance, expert_instance_id, expert_settings, ruleset_id)``
            tuples. ``expert_instance`` is a ba2_experts object (e.g. ``FMPEarningsDrift``)
            registered on the resolver under ``expert_instance_id``; ``expert_settings`` is the
            resolved settings dict fed to ``_process`` (the optimizer-override seam);
            ``ruleset_id`` is the enter_market ruleset to evaluate (seeded in the backtest DB);
            it is ignored (and may be ``None``) for a BYPASS expert that declares
            ``bypasses_classic_rm`` — such an expert rebalances to target weights via its own
            FactorPortfolioManager instead of the enter/exit ruleset + classic RM.
        price_source: the ``AsOfPriceSource`` (the virtual clock + bar store).
        config: the run config dict (validated fail-early by the handler). Required keys read
            here: ``start_date``, ``end_date``, ``enabled_instruments``, ``seed``. Optional:
            ``subtype``.
        progress_cb: ``callable(pct: float, msg: str)`` invoked once per bar (the handler
            wires pause/progress through it). Defaults to a no-op.
        indicator_provider: the injected indicators provider for ATR sizing. Defaults to
            ``make_indicator_provider()`` (the ohlcv/'fmp'-backed pandas indicator calc).
    """

    #: >1-member multi-expert runtimes (set in ``__init__``). The class default keeps an engine double built with
    #: ``__new__`` (unit tests of single methods) on the single-expert path.
    _members: Optional[Dict[int, "_MemberRuntime"]] = None

    def __init__(
        self,
        *,
        account: Any,
        experts: List[Tuple[Any, int, Dict[str, Any], int]],
        price_source: Any,
        config: Dict[str, Any],
        progress_cb: Optional[Callable[[float, str], None]] = None,
        indicator_provider: Any = None,
        regime_calendar: Any = None,
        market_condition_record: Any = None,
        benchmark_calendar: Any = None,
        benchmark_regime_required: bool = False,
    ) -> None:
        self.account = account
        self.experts = experts
        self.price = price_source
        self.config = config
        self.progress_cb = progress_cb or (lambda pct, msg: None)
        self.seed = config["seed"]
        self._indicator_provider = indicator_provider
        # Precomputed benchmark stress flags (ba2_common.core.regime_overlay.StressedCalendar),
        # or None when the benchmark history was unreadable. run() refuses to start in the
        # None case IF any expert enables the overlay -- see _check_regime_calendar.
        self._regime_calendar = regime_calendar
        # SPY trend/vol regime for the ``spy-trend`` / ``spy-vol`` entry gates
        # (ba2_common.core.benchmark_regime.BenchmarkRegimeCalendar), published per bar through its own
        # seam. ``benchmark_regime_required`` is True when the run is gated: a missing calendar is then
        # fatal (_check_regime_calendar); otherwise the run pays nothing and the seam stays None.
        self._benchmark_calendar = benchmark_calendar
        self._benchmark_regime_required = bool(benchmark_regime_required)
        # Per-day dynamic screener universe (screener-settings optimization). The optimizer's
        # trial config sets ``screener_runtime`` ({"store", "settings"[, "cadence_days"]}); when
        # absent (every non-screener run) this is None and the per-bar entry gate is a no-op, so
        # behaviour is byte-identical to before.
        self._screener_runtime = config.get("screener_runtime")
        # Per-run memo for the screener entry gate: {resolved_scan_date: [symbols]}. The screened
        # set only changes per scan date (weekly cadence), so it's computed once per scan date and
        # reused for every bar in that period (vs recomputing the full-store filter every 5min bar).
        self._screened_cache: Dict[str, List[str]] = {}
        # Symbols already reported as suspended-and-undecidable (one log line each; _bar_universes).
        self._suspension_noted: set = set()
        # The live-simulation gate (daily panel), built once per run; None for the legacy weekly gate.
        self._screen_gate = None
        if self._screener_runtime and self._screener_runtime.get("criteria_version"):
            from app.services.backtest.screener_gate import PanelGate
            self._screen_gate = PanelGate(self._screener_runtime, price_source, intraday=price_source.is_intraday,
                                          history_source=resolve_job_history_source(config))
        # GATE-ONLY wheel filters (the option matrix): built once per run when the runtime carries a wheel panel.
        self._wheel_gate = None
        if self._screener_runtime and self._screener_runtime.get("wheel_panel"):
            from app.services.backtest.screener_gate import WheelGate
            self._wheel_gate = WheelGate(self._screener_runtime, intraday=price_source.is_intraday,
                                         history_source=resolve_job_history_source(config))
        if self._screener_runtime and self._screener_runtime.get("store"):
            # the legacy weekly gate, the ATR cache and the bypass experts read the metric store: it must come
            # from the job's OHLCV history (also under the panel gate, which still carries a store)
            from ba2_providers.screener import metric_store as _ms_hist
            _ms_hist.require_store_history_source(self._screener_runtime["store"],
                                                  resolve_job_history_source(config))
        # SCREENER UNIVERSE GUARD. ``screener_universe_guard`` is "refuse" | "warn" | absent/None. Absent by
        # design for every run that is not a screener-universe job (no gate, a gate-only run, a bypass
        # expert), so its absence means "not applicable", not "forgotten" (CLAUDE.md no-defaults rule is
        # about required config). Counts every gate selection against the run's LOADED universe.
        self._su_mode = config["screener_universe_guard"] if "screener_universe_guard" in config else None
        _check_su_mode(self._su_mode)
        self._su_loaded = frozenset(config["enabled_instruments"]) if self._su_mode else frozenset()
        # The job's STATIC universe (when the trial config carries it next to the per-trial pruned list that is
        # ``enabled_instruments``): lets a violation say WHICH set was wrong.  Absent = both are the same list.
        self._su_static = (frozenset(config["screener_static_universe"])
                           if self._su_mode and "screener_static_universe" in config else self._su_loaded)
        self._su = _new_su_counters()
        # BYPASS-expert (FactorRanker) per-run manager cache. The portfolio manager
        # holds only run-CONSTANT state (the resolver expert/account instances + ids), so building
        # it ONCE per expert avoids an ExpertInstance DB query on every rebalance bar.
        # (``_bypass_veq_pct`` lived here too until 2026-08-06; it existed solely to feed the
        # per-bar stop pass its equity, and went with it.)
        self._bypass_pm: Dict[int, Any] = {}
        # Adds the bypass manager refused under its per-symbol max-loss rule, over the run
        # (RECORDED, NOT SCORED; see FactorRanker.portfolio.ProtectiveStopError).
        self._refused_adds = 0
        # Counters of the intraday-clock rule, published in ``results["intraday_clock"]``:
        #   undecidable_symbol_days       -- (decision day x symbol) pairs dropped from an ENTRY pass
        #                                    because no price was knowable at the decision (halted /
        #                                    stale / no bars): the universe the experts really saw
        # (the sessions on which a scheduled time had no bar at all, i.e. no decision that day, are
        # ``self.sessions_without_decision_bar``, published next to these.)
        #   manage_skipped_no_price_symbol_ticks / entry_skipped_no_price_symbol_ticks -- (tick x symbol)
        #                                    pairs whose recommendation carried no price (nothing decided)
        self.intraday_counters: Dict[str, int] = {"undecidable_symbol_days": 0,
                                                  "manage_skipped_no_price_symbol_ticks": 0,
                                                  "entry_skipped_no_price_symbol_ticks": 0}
        # Every funded entry the account refused at submit, cancelled through the shared live
        # compensation (``_fail_refused_entry``). Published as results["refused_entries"].
        self.refused_entries: List[Dict[str, Any]] = []
        # Analysis passes per expert: {"passes": n, "failed": m, "first_error": str|None}. A pass is
        # one ``analyze_as_of`` call (per symbol for a classic expert, per bar for a basket / bypass
        # expert); "failed" = it raised and the loop swallowed it. Published in
        # ``results["analysis_failures"]``; ``refuse_if_analysis_failing`` enforces the threshold.
        self.analysis_failures: Dict[int, Dict[str, Any]] = {}

        # ENTRY ROUTING IS PER FIRED ENTRY (plan 2026-09-25 option-stage2-build, E1), decided in
        # ``_stage_recommendation_candidate`` by the SHARED ``trade_cycle.entry_route`` -- the
        # same call live ``TradeManager`` makes. It used to be ONE run-global flag derived from
        # ``config["entry_action"]`` (``_entry_is_option``), which could not run a style expert
        # mixing an equity-entry member (O_CC / O_PP) with option-entry members. Every launcher
        # key's entry rules route exactly as that flag did (all-option on an option key, all-
        # equity otherwise), so pure-option and pure-equity runs are unchanged.

        # The option sleeves whose drawdown breaker this run transitions per bar, as
        # (expert, expert_instance_id). Filled in by ``run()`` from the SAME
        # ``option_risk_manager_enabled`` dispatch the entry gate uses, and EMPTY for every
        # equity run -- which is what keeps the option risk manager out of an equity trial
        # entirely rather than merely making it cheap.
        self._option_sleeves: List[Tuple[Any, int]] = []

        # UNCOVERED-ASSIGNED telemetry (M8): per symbol, the current consecutive streak of
        # bars on which a covered call was asked for and declined, plus the running max and
        # total. See ``_record_uncovered_assigned`` for why this state is worth carrying.
        self._uncovered_assigned_streak: Dict[str, int] = {}
        self._uncovered_assigned_max: Dict[str, int] = {}
        self._uncovered_assigned_total: Dict[str, int] = {}
        self._uncovered_assigned_reasons: Dict[str, str] = {}

        # MARKET-CONDITION telemetry (design 2026-09-15 sections 6 and 7), or None.
        # ``install_backtest_market_conditions`` returns a resolver only when the run carries a
        # profile, and the handler builds the record from it; every other run passes None and
        # the three call sites below are one ``is None`` test each. This is what keeps a
        # profile-less run's blob and counters the ones it has always produced.
        self._mc = market_condition_record
        # ENTRY-GATE counter (read-only; which leaf blocks entry recommendations). Always on: it only
        # reads ``evaluator.rule_evaluations`` after the evaluation. None disables it (zero-effect test).
        self._eg: Optional[EntryGateRecord] = EntryGateRecord()
        # MULTI-EXPERT (design 2026-12-10): None on every run with fewer than two members -- that run takes exactly the
        # code path it always took; every use below is one ``is None`` test, never inside a per-symbol loop.
        self._members: Optional[Dict[int, _MemberRuntime]] = None
        self.conflicts: List[Dict[str, Any]] = []
        self.capital_samples: Dict[int, List[float]] = {}
        self._lock_seen: set = set()      # WASHTRADE_LOCKED order ids already logged as a conflict
        _multi = config.get("multi_expert")      # optional block (absent = single-expert run)
        if _multi is not None and len(_multi["members"]) > 1:
            # The screener gate and its guard are PER MEMBER here (``_MemberRuntime``); a run-level copy would be
            # silently ignored by every member, so it refuses.
            stray = [k for k in ("screener_runtime", "screener_universe_guard", "screener_static_universe")
                     if k in config and config[k] is not None]
            if stray:
                raise ValueError(f"multi-expert run with {len(_multi['members'])} members carries run-level {stray}; "
                                 f"on such a run they belong in each member's member_config")
            self._members = {int(b["instance_id"]): _MemberRuntime.build(b, price_source, config)
                             for b in _multi["members"]}
            self.capital_samples = {iid: [] for iid in self._members}

    def _bypass_manager(self, expert_id: int) -> Any:
        """Lazily build + cache the portfolio manager for a bypass expert (run-constant).

        Always FactorRanker's FactorPortfolioManager (the per-expert manager-class seam
        went with PremiumSeller, 2026-08-31 — see the module-level note).

        The manager is stable for the whole run; it reads live account state on every call.
        """
        pm = self._bypass_pm.get(expert_id)
        if pm is None:
            from ba2_experts.FactorRanker.portfolio import FactorPortfolioManager

            pm = FactorPortfolioManager(expert_id)
            self._bypass_pm[expert_id] = pm
        return pm

    # -- the loop -----------------------------------------------------------
    def _check_regime_calendar(self) -> None:
        """Refuse to run an overlay-enabled genome with no benchmark history.

        Without this the overlay would degrade to "never stressed" -> every regime_*_scale a
        no-op -> the GA spends a whole grid searching four genes that cannot change an outcome.
        That is precisely how ``use_atr_stop`` was searched for months against dead code, and the
        only defence is to make the missing input fatal instead of quiet.
        """
        from ba2_common.core.regime_overlay import overlay_enabled

        if self._benchmark_regime_required and self._benchmark_calendar is None:
            wanted = [eid for _expert, eid, _s, _r in self.experts]
            raise RuntimeError(
                f"the run needs the SPY benchmark regime (spy-trend / spy-vol gates, or "
                f"downtrend_overlay_enabled) for expert "
                f"instance(s) {wanted} but no benchmark regime calendar could be built: no SPY daily "
                f"history could be read from the {resolve_job_history_source(self.config)} cache; the "
                f"gates would read unknown everywhere and the GA would search dead genes. "
                f"Pre-cache SPY daily bars and re-run.")
        if self._regime_calendar is not None:
            return
        wanted = [eid for expert, eid, _s, _r in self.experts if overlay_enabled(expert)]
        if wanted:
            raise RuntimeError(
                f"regime_overlay_enabled is set on expert instance(s) {wanted} but no benchmark "
                f"regime calendar could be built — the overlay would silently do nothing. "
                f"Pre-cache the benchmark's daily bars (`ba2-test fetch-cache`) and re-run."
            )

    def _warn_benchmark_warmup(self) -> None:
        """One WARNING when the first decision day has no benchmark regime yet (warm-up): those bars
        read unknown (a gate never passes on unknown), so the effective window is shorter than
        configured. Says the first date a regime exists. NOT a refusal: warm-up is legitimate; only
        TOTAL absence is fatal."""
        cal = self._benchmark_calendar
        if cal is None:
            return
        start = self.config["start_date"]
        if cal.at(start).trend is not None and cal.at(start).vol is not None:
            return
        first = None
        for d in cal._dates:
            r = cal.at(d)
            if r.trend is not None or r.vol is not None:
                first = d
                break
        logger.warning(
            f"benchmark regime: no regime is known at the run start {start}; the first date a regime "
            f"exists is {first} (trend/vol need 210/524 SPY sessions of history). Gated entries read "
            f"unknown (never pass) until then.")

    def run(self) -> Dict[str, Any]:
        """Run the full simulation and return a results dict (Task 5 ``build_results`` shape).

        Task 4 returns a minimal results payload (equity_history + filled trades) so the
        loop is independently testable; Task 5's ``build_results`` consumes the SAME account
        (``get_balance_history``/``get_filled_trades``) to produce the final metrics blob.

        The per-bar market regime (``set_stressed`` / ``set_benchmark_regime``) is published into
        THIS run's own scope (``market_state_scope``), never the process-global: the serve master
        runs backtests as threads of one process, and a shared seam let one run size, validate and
        gate on another run's bar. Live (no scope) keeps the global. A fresh scope holds nothing
        published, so no run can inherit a previous or concurrent run's last bar.
        """
        with run_market_state_scope():
            return self._run_in_scope()

    def _run_in_scope(self) -> Dict[str, Any]:
        """The bar loop of :meth:`run`, inside the run's market-state scope."""
        # Determinism: seed BEFORE any decision so a run is byte-reproducible.
        random.seed(self.seed)
        np.random.seed(self.seed & 0xFFFFFFFF)

        # ATR injection seam: build once, reuse across bars/experts (also stashed on self so
        # _manage_open_positions can size any Sell orders the exit ruleset produces).
        #
        # PREFER the metric-store-backed ATR cache when this run carries a screener store: the
        # GA/optimize trial-worker path has no hermetic route to a live/as-of-clamped indicator
        # provider (unlike the single-backtest handler's AsOfClampedOHLCVProvider), so the plain
        # make_indicator_provider() fallback below would either hit the network mid-run or
        # silently return no ATR — the cache read is offline, hermetic, and as-of correct (see
        # MetricStoreATRProvider). Falls back to the live provider when no store is configured
        # (unchanged behaviour for static-universe runs).
        indicator_provider = self._indicator_provider
        if indicator_provider is None:
            store = (self._screener_runtime or {}).get("store") if self._screener_runtime else None
            indicator_provider = (
                make_atr_cache_indicator_provider(store, session_date_fn=self.price.scan_cutoff_date)
                or make_indicator_provider())
        self._indicator_provider = indicator_provider

        self._check_regime_calendar()
        self._warn_benchmark_warmup()
        self._validate_schedules_once()
        # The regime starts clean by construction (a fresh run scope, see run()); the measure memo
        # is cleared in case a PREVIOUS trial in this worker died mid-loop before its own reset.
        reset_finished_measure_memo()

        self._assert_daily_reads_are_clamped()
        days = trading_days(self.config["start_date"], self.config["end_date"], self.price)
        self._warn_if_deciding_on_the_first_bar(days)
        self._count_sessions_without_decision_bar(days)
        total = max(len(days), 1)
        # Progress throttle: the handler's progress_cb does DB work every call (a task-queue
        # pause-check + a progress write). On a 5-minute fill clock a 1-year/8-symbol run is
        # ~490k bars, so calling it per bar made progress alone ~36% of runtime (profiled).
        # Emit only when the integer percent advances (<=100 calls) plus the final bar. Progress
        # is side-effect-only, so throttling cannot change results (determinism preserved).
        last_pct = -1

        # Once-per-scheduled-DAY dedup for the expensive analyse+manage pass. On an intraday
        # clock with a weekday schedule but no explicit `times`, _schedule_allows_entry is True
        # for EVERY bar of an enabled day, which re-ran the expert analysis + open-position
        # management ~78x/day (profiled: ~90k date-parses, the dominant 5min cost). We run each
        # SUB-PASS once per (expert, calendar day); the OCO TP/SL fills still run EVERY bar via
        # refresh_orders below, so trade closes stay 5min-precise. Matches live (RM manages on
        # the analysis cadence, fills are continuous). SEPARATE sets per sub-pass: with one
        # shared set, whichever gate fired first in the day claimed the (expert, day) key and
        # STARVED the other pass whenever the entry and manage schedules pin different times
        # (the trap is closed: the sets are separate, so an entry time of 09:40 with a manage time
        # of 09:30 / 15:30 each run once per day; the entry-time sweep in test_intraday_daily_knowability.py runs the
        # engine at 09:30 / 09:35 / 09:40 / 09:45).
        analyzed_entry_days: set = set()
        analyzed_manage_days: set = set()

        # ----- skip-flat-bars -------------------------------------------------------------------
        # When NOTHING is open and NO order is working, no fill is possible until the next ANALYSIS
        # bar — so jump straight there instead of stepping every intraday bar doing nothing. This is
        # the big 5min win (and bigger still for a dynamic screener universe): a strategy that is
        # flat most of the time collapses ~59k bars to a handful. Trades are UNCHANGED (a fill needs
        # a working order) and Calmar/total-return/maxDD are identical (equity is constant cash while
        # flat). Precompute the analysis-bar indices once (bars where some expert may analyse/enter).
        import bisect as _bisect

        def _to_aware(a: Any) -> datetime:
            if isinstance(a, datetime):
                return a if a.tzinfo else a.replace(tzinfo=timezone.utc)
            return datetime(a.year, a.month, a.day, tzinfo=timezone.utc)

        _scheds = [self._entry_schedule(e) for e, _eid, _s, _r in self.experts]
        _is_intraday = self.price.is_intraday

        def _day_is_analysis(a: Any) -> bool:
            aw = _to_aware(a)
            _ctx = _bar_date_context(aw)  # compute the day's date-context ONCE, reuse per schedule
            return any(_schedule_allows_entry(aw, s, _is_intraday, _ctx) for s in _scheds)

        analysis_idx = [j for j, a in enumerate(days) if _day_is_analysis(a)]

        # THE option-sleeve gate, evaluated ONCE per run rather than once per bar. The check
        # is ``option_risk_manager_enabled`` over ``expert.settings`` -- byte for byte the
        # dispatch ``TradeActions._option_risk_manager`` uses for the ENTRY gate, so the bar
        # loop's breaker and the entry rails engage on exactly the same experts. An equity
        # trial leaves this list EMPTY and therefore makes ZERO calls to the option risk
        # manager per bar (pinned by call count, not by timing). ``risk_manager_mode`` cannot
        # change mid-run, so hoisting the check out of the loop changes no answer -- it only
        # keeps the hot path a single truthiness test.
        self._option_sleeves = [
            (expert, expert_id)
            for expert, expert_id, _settings, _ruleset in self.experts
            if option_risk_manager_enabled(getattr(expert, "settings", None),
                                           expert_instance_id=expert_id)
        ]

        i = 0
        n_days = len(days)
        last_dt: Optional[datetime] = None     # the last bar run, for the end-of-loop drain of the fill cuts
        while i < n_days:
            as_of = days[i]
            # Tz-AWARE UTC clock — the SAME contract the live path assumes: the experts'
            # _process does ``now = as_of or datetime.now(timezone.utc)`` and then subtracts
            # tz-aware report/transaction dates, so a NAIVE as_of would raise
            # "can't subtract offset-naive and offset-aware datetimes". Using aware UTC here
            # makes the backtest clock byte-identical to the live ``datetime.now(timezone.utc)``.
            # A daily key (date) becomes midnight UTC (historical behaviour); an intraday key
            # (datetime) keeps its time component so the bar timestamp is preserved.
            if isinstance(as_of, datetime):
                as_of_dt = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
            else:
                as_of_dt = datetime(as_of.year, as_of.month, as_of.day, tzinfo=timezone.utc)
            last_dt = as_of_dt

            # Per-bar date-context (weekday / HH:MM / nth-weekday) computed ONCE here and passed to
            # every per-expert _schedule_allows_entry call below, instead of recomputing weekday +
            # strftime per expert per bar (the dominant per-bar cost on a 5-minute clock).
            _date_ctx = _bar_date_context(as_of_dt)

            # 1. advance the clock + bust the per-account price cache (the gotcha).
            self.price.set_clock(as_of_dt)
            self._bust_price_cache()

            # 1c. (plan 2026-09-24 Task 1b) re-key option lots whose underlying split since they
            #     opened onto the ADJUSTED contract -- what OCC and the broker do on the ex-date.
            #     HERE, before any expert reads the book, so the ex-date's marks, quotes and exit
            #     rules already see the adjusted contract. A no-op without a split crossing.
            if hasattr(self.account, "apply_split_rekeys"):
                self.account.apply_split_rekeys()

            # 1b. publish this bar's market regime ONCE, market-wide. Everything downstream
            #     (TradeRiskManagement sizing/stops, the TP/SL adjust actions) reads it from the
            #     regime_overlay seam instead of classifying per symbol. Cheap: a bisect into the
            #     precomputed calendar. None (no calendar) publishes None = neutral, which
            #     _check_regime_calendar has already proven no expert depends on.
            #     The calendar's flag for day S is classified from S's CLOSE, so the lookup day is
            #     the newest session whose daily data is knowable at this decision.
            set_stressed(self._regime_calendar.at(self.price.scan_cutoff_date(as_of_dt))
                         if self._regime_calendar else None)
            #     The SPY benchmark regime rides the SAME lookup day (daily clock: this bar's date;
            #     intraday: the last FINISHED session), so a 09:30 decision never reads the day's own close.
            set_benchmark_regime(self._benchmark_calendar.at(self.price.scan_cutoff_date(as_of_dt))
                                 if self._benchmark_calendar else None)

            # 2. universe for the bar: resolved LAZILY (``_bar_universes``) by the first expert pass that
            #    needs it, so a tick on which no expert is scheduled pays nothing for it. The equity
            #    curve's marks never read it.
            universe = entry_universe = None

            # The fill engine reads working orders from BacktestAccount's in-memory order cache
            # (no per-bar DB query). That cache only goes stale when this bar CREATES new orders —
            # a bypass stop pass, an expert analysis/management pass, or a post-fill bracket
            # attach. Track that and reload the cache once, right before refresh_orders reads, so
            # the common no-event bars do zero order DB reads.
            book_dirty = False

            # 2.5 REMOVED 2026-08-06 — the per-bar bypass STOP pass used to live here.
            #
            #     It called back into EXPERT code (FactorPortfolioManager.apply_stop_losses) once
            #     per bar to price every held name, compare it against an equity-loss cap, and
            #     submit market sells. That is the exchange's job, not the expert's: a per-bar
            #     price check is precisely what a resting stop order IS, and the simulator already
            #     owns one (``refresh_orders`` fills ``stop_price`` orders every bar, stops first).
            #     Expert code re-implementing it produced a mechanism that existed ONLY in
            #     backtest — live FactorRanker had no stop at all, and 22 open positions across 6
            #     instances sat unprotected at the broker.
            #
            #     FactorRanker now attaches a resting SELL_STOP at entry (``_submit_buy`` ->
            #     ``protective_stop_price``), so Alpaca enforces it live and ``refresh_orders``
            #     fills it here — the same stop, one mechanism, both sides. Reinstating this pass
            #     would DOUBLE-EXIT: the resting stop fills AND this submits a second market sell.
            #
            #     Consequence for results: a stop now fills AT the stop price on the bar that
            #     touches it, not as a market order on the bar after a close-based check. Pre-2026-08-06
            #     FactorRanker backtest numbers are therefore not directly comparable.

            # 3. each expert: analyze_as_of -> persist rec -> ruleset -> RM -> submit.
            #    BYPASS experts (piece 1b): an expert that declares ``bypasses_classic_rm``
            #    (e.g. FactorRanker) does NOT use the enter/exit ruleset OR the classic risk
            #    manager. It emits {symbol: weight} target weights once per bar and rebalances
            #    via its own FactorPortfolioManager — so we route its targets DIRECTLY to the
            #    portfolio manager (which itself prices + submits orders), SKIPPING
            #    TradeActionEvaluator/TradeConditions, TradeRiskManagement and position_sizing.
            for expert, expert_id, settings, ruleset_id in self.experts:
                # Run-cadence gate: only ANALYSE for new positions on the expert's
                # scheduled entry bars (execution_schedule_enter_market). Between run
                # bars the loop still advances — fills + open-position management below
                # run every bar — but the expert no-ops (no new analysis/orders).
                # SEPARATE cadences (mirrors live, which schedules enter_market and
                # open_positions independently): ENTRY runs on the entry schedule (e.g. weekly),
                # MANAGEMENT of open positions on its own schedule (e.g. DAILY). A bar runs the pass
                # if EITHER gate allows; each sub-pass is then guarded by its own gate below.
                entry_ok = _schedule_allows_entry(
                    as_of_dt, self._entry_schedule(expert), self.price.is_intraday, _date_ctx)
                manage_ok = _schedule_allows_entry(
                    as_of_dt, self._manage_schedule(expert), self.price.is_intraday, _date_ctx)
                if not (entry_ok or manage_ok):
                    continue
                # Safety net: if a schedule pins weekdays but no `times`, the gate is True for EVERY
                # intraday bar of the day — run each (expensive) sub-pass at most ONCE per
                # (expert, calendar day) so 5min runs don't re-analyse 78x. (When `times` IS set,
                # only one bar/day passes, so this never triggers.) Dedup PER SUB-PASS: a manage
                # bar earlier in the day must not consume the entry pass's slot (or vice versa).
                _day_key = (expert_id, as_of_dt.date())
                if self.price.is_intraday:
                    if entry_ok and _day_key in analyzed_entry_days:
                        entry_ok = False
                    if manage_ok and _day_key in analyzed_manage_days:
                        manage_ok = False
                    if not (entry_ok or manage_ok):
                        continue
                if entry_ok or manage_ok:
                    if universe is None:
                        universe, entry_universe = self._bar_universes(as_of_dt)
                    # A >1-member run: THIS member's gate and guard, on every bar it runs a pass (entry OR manage) and
                    # for every expert type -- exactly the bars and experts on which a single-expert run evaluates
                    # its run-level gate in ``_bar_universes``. Only a classic member's entry pass reads the result.
                    member_universe = (entry_universe if self._members is None
                                       else self._member_entry_universe(expert_id, universe, as_of_dt))
                if entry_ok:
                    analyzed_entry_days.add(_day_key)
                    if self.price.is_intraday:
                        self.intraday_counters["undecidable_symbol_days"] += (
                            len(self.config["enabled_instruments"]) - len(universe))
                if manage_ok:
                    analyzed_manage_days.add(_day_key)
                book_dirty = True  # an analysis/management pass runs -> orders may be created
                if getattr(expert, "bypasses_classic_rm", False):
                    # Bypass experts rebalance on their ENTRY cadence only (FactorRanker
                    # byte-identical). The manage-bar exit pass (manages_between_entries)
                    # was deleted with its sole producer, PremiumSeller — 2026-08-31.
                    if entry_ok:
                        self._run_bypass_expert_bar(expert, expert_id, settings, as_of_dt)
                    continue
                if getattr(expert, "analyzes_as_basket", False):
                    # Basket experts (e.g. FMPSenateTraderWeight/FMPSenateTraderCopy) call
                    # analyze_as_of ONCE per bar for the whole universe, returning
                    # List[Recommendation] instead of one Recommendation per symbol — but,
                    # UNLIKE a bypass expert, they still go through the full classic pipeline
                    # (TradeActionEvaluator/TradeConditions ruleset eval, one ExpertRecommendation
                    # row per symbol, TradeRiskManagement sizing) per recommendation item. Run
                    # only on entry bars (mirrors the classic per-symbol branch below). NO
                    # `continue` here (unlike the bypass branch above): a basket expert's
                    # OPEN_POSITIONS management is NOT folded into its entry pass the way a
                    # bypass expert's rebalance-IS-the-management is — it must fall through to
                    # the shared `if manage_ok: self._manage_open_positions(...)` below exactly
                    # like the classic per-symbol branch does, or exit conditions (Adjust-TP/SL/
                    # Close/Sell) would never evaluate for a basket expert on ANY bar.
                    if entry_ok:
                        self._run_basket_expert_bar(
                            expert, expert_id, settings, ruleset_id, as_of_dt
                        )
                elif entry_ok:
                    # _run_expert_bar now self-sizes + submits equity entries via the temp-list flow
                    # (_size_and_submit_candidates) — only funded orders are persisted + submitted, so
                    # there is no separate _size_and_submit DB pass over qty=0 rows here anymore.
                    self._run_expert_bar(
                        expert, expert_id, settings, ruleset_id, member_universe, as_of_dt
                    )

                # Manage EXISTING positions through the OPEN_POSITIONS ruleset (real RM/evaluator) on
                # the MANAGE cadence — identical to live. Adjust-TP/SL/Close/Sell per the exit
                # conditions; no-op when the expert has no open_positions ruleset configured.
                if manage_ok:
                    self._manage_open_positions(expert, expert_id, settings, as_of_dt)

            # The analysis/bypass passes above create orders via ba2_common's DB-backed RM/submit
            # path; reload the account's order cache so the fill engine sees them this bar.
            if book_dirty:
                self.account.invalidate_order_cache()

            # 4..4b. fills on THIS bar, the settlement passes (assignment
            #     liquidation / option expiry / margin call) and the transaction
            #     roll — extracted into _fills_and_settlements so the bar tail is
            #     testable on its own.
            self._fills_and_settlements(as_of_dt)

            # 4b-bis. borrow cost on open SHORT equity positions, once per trading session, on
            #     the session's LAST bar (every bar on a daily clock), so the fee is charged on
            #     the short held into the close at the mark the curve records. Before the option
            #     breaker and the snapshot, so both measure the post-fee equity. The account owns
            #     the rate and the maths (BacktestAccount.accrue_short_borrow); a long-only run
            #     holds no short and this touches nothing.
            if _is_session_close(days, i):
                accrue = getattr(self.account, "accrue_short_borrow", None)
                if accrue is not None:
                    accrue(as_of_dt)

            # 4c. the option sleeve's drawdown circuit breaker, once per bar, for a
            #     ``classic_options`` expert and no other. Until 2026-09-01 the breaker
            #     TRANSITIONED only in the live tree (``option_lifecycle_service``, off
            #     ``JobManager``), so a backtest never ratcheted the peak, never tripped and
            #     never re-armed: ``RAIL_BREAKER_HALTED`` was unreachable here and a
            #     classic_options backtest was systematically MORE PERMISSIVE than live.
            #     This is the same shared function live calls -- one implementation, two
            #     callers -- and it reads the sleeve's equity through
            #     ``sleeve_true_equity`` -> ``ReadOnlyAccountInterface.true_equity``, NOT
            #     through ``AccountSnapshot.equity`` (review 2026-08-30 dev-merge, FIX 6:
            #     the earlier wording named the snapshot and would invite putting it back).
            #     The distinction is the whole point of the 2026-09-01 fix: on
            #     ``BacktestAccount`` the snapshot resolves to
            #     ``deployed_equity() = min(cap, equity())``, and that clamp is ONE-SIDED --
            #     it compresses peaks and never troughs, so a capped account falling
            #     100k -> 64k reports a 0.0 % drawdown and never stands down. Live, where
            #     there is no cap, ``true_equity`` and the snapshot are the same number and
            #     nothing changes. The sizing rails keep the capped reader
            #     (``sleeve_equity``); only this LOSS measurement looks past it.
            #
            #     HERE, deliberately: after the expiry settlement and the margin-call
            #     liquidation have marked this bar and BEFORE ``snapshot_equity``, so the
            #     breaker measures exactly the equity the reported curve records. The entry
            #     pass (step 3) reads the latch on the NEXT bar, which is the same ordering
            #     live has (the exit pass transitions; the next entry cycle is gated).
            if self._option_sleeves:
                self._update_option_breakers()

            # 5. record per-bar equity / drawdown point.
            self.account.snapshot_equity(as_of_dt)
            if self._members is not None:
                self._drain_fill_cuts(as_of_dt)    # >1 member: this bar's entry fills the shared cash cut
                if _is_session_close(days, i):
                    self._sample_member_capital()  # >1 member: each member's capital in use at the close

            # 5a. account wipeout (net_liquidating_value <= 0): a real account can't go
            #     negative, so continuing to simulate further bars/trades on top of a wiped
            #     book produces meaningless numbers (the -1900%-drawdown class of bug). Stop
            #     the run here — results.py/strategy_fitness.py read the flag and invalidate
            #     the trial rather than scoring it.
            if getattr(self.account, "_wiped_out", False):
                self._log(f"account wiped out @ {as_of_dt} — stopping run early")
                break

            pct = (i + 1) / total * 100.0
            pct_i = int(pct)
            if pct_i != last_pct or (i + 1) == total:
                last_pct = pct_i
                self.progress_cb(pct, f"bar {as_of:%Y-%m-%d}")

            # Advance: step to the NEXT bar while there is something to fill (open position or
            # working order); otherwise (flat) jump straight to the next analysis bar.
            if self._has_activity():
                i += 1
            else:
                _k = _bisect.bisect_right(analysis_idx, i)
                i = analysis_idx[_k] if _k < len(analysis_idx) else n_days

        if self._members is not None and last_dt is not None:
            # >1 member: every exit path of the loop (its end, the wipeout break) drains any cut queued after the
            # bar's own drain at step 5, so no cut is lost from the conflict log. A no-op when none is queued.
            self._drain_fill_cuts(last_dt)

        # The published regime lives in this run's scope and ends with it (run()); the measure memo
        # is process-wide and the GA reuses a worker across individuals -- clear it.
        reset_finished_measure_memo()
        # Task 13: the same ledger check once more at run end (open_at_end rows are priced from
        # the transactions, the final equity from the ledger).
        if (hasattr(self.account, "check_option_ledger")
                and getattr(self.account, "has_options_provider", False)):
            self.account.check_option_ledger(context="run end")
        return self._build_minimal_results()

    def _has_activity(self) -> bool:
        """True if a fill is possible next bar: an OPEN position OR a working/waiting order. When
        False the run is flat — the loop can jump to the next analysis bar (no fills until then).
        Cheap: reuses the account's cached order list + positions (no DB round-trip)."""
        try:
            if self.account.get_positions():
                return True
        except Exception:  # noqa: BLE001 — be conservative: unknown -> step densely
            return True
        # A HELD OPTION LOT is activity too. ``get_positions()`` is the equity ledger only, so an
        # option-only book with no working order used to read as flat and the loop jumped from
        # entry day to entry day: the manage pass never ran in between (exits late), the curve
        # was sampled on entry days only, and expiry settled on the next VISITED bar at that
        # bar's spot. Live manages open positions on its own daily cadence, so stepping every
        # bar while a lot is open is the parity behaviour (findings 2026-09-24 §5.1 bug 3).
        # An equity run never holds a lot, so its visited-bar sequence is unchanged.
        if self.account.has_open_option_positions():
            return True
        try:
            from ba2_common.core.types import OrderStatus
            active = set(OrderStatus.get_active_statuses())
            # Any working/waiting order means a fill is still possible. Scan the O(active) working
            # set (the active-status query) rather than materialising EVERY order ever created. The
            # cache may hold instances that went terminal IN PLACE this bar (the active query ran
            # before they filled), so keep the explicit status filter — identical to the old check,
            # just over the small active set instead of the full one.
            return any(getattr(o, "status", None) in active for o in self.account._active_orders())
        except Exception:  # noqa: BLE001
            return True

    # -- run-cadence --------------------------------------------------------
    def _validate_schedules_once(self) -> None:
        """Refuse, ONCE and up front, a run whose entry/manage schedule has an unknown day key.

        The live scheduler refuses such a schedule (``JobManager._schedule_is_runnable``); the bar
        loop would otherwise read the typo'd day at its default and score a cadence live would never
        run. Called at run setup, never per bar and never mid-trial; all known schedule writers emit
        exactly seven lower-case keys, so a valid run cannot trip it (pinned in
        ``test_schedule_weekday_shared``)."""
        for expert, expert_id, _s, _r in self.experts:
            for label, schedule in (("entry", self._entry_schedule(expert)),
                                    ("manage", self._manage_schedule(expert))):
                refusal = schedule_refusal_message(schedule)
                if refusal:
                    raise ValueError(f"Backtest refused: expert {expert_id}'s {label} {refusal}")

    def _bar_universes(self, as_of_dt: datetime):
        """``(universe, entry_universe)`` for the bar: the decidable symbols, and that set intersected
        with the per-day dynamic screener gate (entries only; management is never gated)."""
        universe = resolve_universe(as_of_dt, self.config, self.price)
        events = getattr(getattr(self, "account", None), "_suspension_events", None)   # a __new__ engine double has no account
        if events:
            # No (re-)entry while a symbol is suspended from its exchange (it has no bars anyway on a daily clock; an
            # intraday clock can still see a price older than the suspension).  The resume session is NOT filtered.
            # The events table holds every delisted symbol of the cache (thousands), far more than a bar's universe, so
            # it is never scanned per bar: a C-level key intersection, then the rule on the few universe names with events.
            session = as_of_dt.date()
            blocked = {s for s in events.keys() & universe if is_suspended(s, session, events)}
            if blocked:
                fresh = blocked - self._suspension_noted                      # one line per symbol, not one per bar
                if fresh:
                    self._suspension_noted |= fresh
                    logger.warning("[backtest] %s: not decidable (suspended from their exchange, no entry until they "
                                   "resume): %s", as_of_dt, ", ".join(sorted(fresh)))
                universe = [s for s in universe if s not in blocked]
        entry_universe = universe
        if self._screener_runtime:
            allowed = _screened_symbols_for_bar(
                self._screener_runtime, as_of_dt, self._screened_cache,
                intraday=self.price.is_intraday, gate=getattr(self, "_screen_gate", None),
                wheel=getattr(self, "_wheel_gate", None))
            if allowed is not None:
                if self._su_mode:
                    self._note_screener_selection(allowed, as_of_dt)
                allowed_set = set(allowed)
                entry_universe = [s for s in universe if s in allowed_set]
        return universe, entry_universe

    def _member_entry_universe(self, expert_id: int, universe: List[str], as_of_dt: datetime) -> List[str]:
        """A >1-member run: the bar's decidable universe cut to THIS member's symbols, then its own screener gate
        (and its own screener-universe guard). Basket experts analyse their own universe; bypass experts resolve
        theirs from their ``enabled_instruments`` setting (seeded from the member's symbols)."""
        m = self._members[expert_id]
        mine = [s for s in universe if s in m.symbols]
        allowed = _screened_symbols_for_bar(m.screener_runtime, as_of_dt, m.screened_cache,
                                            intraday=self.price.is_intraday, gate=m.screen_gate, wheel=m.wheel_gate)
        if allowed is None:
            return mine
        if m.su_mode:
            _count_screener_selection(m.su, m.symbols, m.su_static, allowed, as_of_dt)
        allowed_set = set(allowed)
        return [s for s in mine if s in allowed_set]

    def member_screen_gates(self) -> List[Any]:
        """Every member's panel gate (a >1-member run), for the handler's end-of-run completeness check; empty
        otherwise (the run-level gate is checked through ``_screen_gate`` as before)."""
        if self._members is None:
            return []
        return [m.screen_gate for m in self._members.values() if m.screen_gate is not None]

    def _note_screener_selection(self, allowed: List[str], as_of_dt: datetime) -> None:
        """Count one gate selection against the run's loaded universe (``_count_screener_selection``)."""
        _count_screener_selection(self._su, self._su_loaded, self._su_static, allowed, as_of_dt)

    def screener_universe_record(self) -> Optional[Dict[str, Any]]:
        """``results["screener_universe"]``, or None when the guard does not apply to this run. A >1-member run
        records each guarded member apart (``{"members": {instance_id: record + label}}``)."""
        if self._members is not None:
            per = {str(iid): {"label": m.label, **_su_record(m.su_mode, m.su)}
                   for iid, m in self._members.items() if m.su_mode}
            return {"members": per} if per else None
        if not self._su_mode:
            return None
        return _su_record(self._su_mode, self._su)

    def refuse_if_screener_universe_outside(self) -> None:
        """RAISE ``ScreenerUniverseRefusal`` when the gate selected any symbol outside the loaded
        universe and the guard is 'refuse'; with 'warn' (a stored pre-superset row that keeps its frozen
        list) log ONE loud WARNING with the counts instead.  The message says WHICH set was violated.
        A >1-member run judges each guarded member against ITS loaded universe, under its own mode."""
        if self._members is not None:
            for m in self._members.values():
                if m.su_mode:
                    self._refuse_or_warn_su(m.su_mode, _su_record(m.su_mode, m.su), len(m.symbols),
                                            f"member {m.label} (instance {m.instance_id}): ")
            return
        rec = self.screener_universe_record()
        self._refuse_or_warn_su(self._su_mode, rec, len(self._su_loaded), "")

    def _refuse_or_warn_su(self, mode: Optional[str], rec: Optional[Dict[str, Any]], n_loaded: int,
                           who: str) -> None:
        if rec is None or not rec["outside_static_universe"]:
            return
        which = []
        if rec["outside_pruned_inside_static"]:
            which.append(f"{rec['outside_pruned_inside_static']} selected symbols are outside this trial's PRUNED "
                         f"preload but inside the job's static universe (the per-trial prune is wrong)")
        if rec["outside_static_only"]:
            which.append(f"{rec['outside_static_only']} selected symbols are outside the job's STATIC universe "
                         f"(the superset derivation is wrong)")
        whose = "the member's" if who else "the run's"
        msg = (f"{who}{rec['outside_static_universe']} of {rec['gate_selected']} screener gate selections over "
               f"{rec['decisions']} decisions are NOT in {whose} loaded universe "
               f"({n_loaded} symbols loaded) and could never be traded: " + "; ".join(which) +
               f"; first: {rec['first_examples']}")
        if mode == "refuse":
            raise ScreenerUniverseRefusal(
                f"Backtest refused: {msg}.", gate_selected=rec["gate_selected"], outside=rec["outside_static_universe"],
                examples=rec["first_examples"])
        logger.warning(f"[daily_engine] SCREENER UNIVERSE (legacy frozen list, results are NOT "
                       f"comparable with a superset-universe run): {msg}")

    def _analysis_pass(self, expert_id: int) -> None:
        rec = self.__dict__.setdefault("analysis_failures", {}).setdefault(expert_id, {"passes": 0, "failed": 0, "first_error": None})
        rec["passes"] += 1

    def _analysis_failed(self, expert_id: int, what: str, exc: Optional[BaseException] = None) -> None:
        rec = self.analysis_failures[expert_id]
        if _is_estimates_unavailable(exc):
            # The symbol's analysis failed because the estimates source has no estimate for it (owner,
            # 2026-11-07: fail the analysis, keep the symbol in the universe). A coverage fact of the source
            # (~26% of the broad universe on Alpha Vantage), not a broken expert: counted and reported apart,
            # outside the failed share that refuses the run.
            rec["estimates_unavailable"] = rec.get("estimates_unavailable", 0) + 1
            if rec.get("first_estimates_unavailable") is None:
                rec["first_estimates_unavailable"] = what[:500]
            return
        rec["failed"] += 1
        if rec["first_error"] is None:
            rec["first_error"] = what[:500]

    def analysis_failures_record(self) -> Dict[str, Any]:
        """The ``analysis_failures`` blob: totals plus the per-expert counts and first error."""
        passes = sum(r["passes"] for r in self.analysis_failures.values())
        failed = sum(r["failed"] for r in self.analysis_failures.values())
        unavailable = sum(r.get("estimates_unavailable", 0) for r in self.analysis_failures.values())
        first = next((r["first_error"] for r in self.analysis_failures.values() if r["first_error"]), None)
        out = {"passes": passes, "failed": failed, "first_error": first,
               "by_expert": {str(k): dict(v) for k, v in self.analysis_failures.items()}}
        if unavailable:
            out["estimates_unavailable"] = unavailable
        return out

    def entry_gate_record(self) -> Optional[Dict[str, Any]]:
        """``{rule: {"n", "met", "b": {leaf: first-false count}, "order": [leaf...]}}`` of the ENTRY
        evaluations, or None when none ran (see ``entry_gate_bt``)."""
        return self._eg.record() if self._eg is not None else None

    def refuse_if_analysis_failing(self) -> None:
        """ONE summary WARNING when any pass failed; RAISE when an expert's failed share exceeds
        ``MAX_FAILED_ANALYSIS_SHARE`` (judged from ``MIN_ANALYSIS_PASSES_FOR_REFUSAL`` passes on).
        An expert that analyses fine and emits no BUY has ZERO failed passes: not a failure."""
        rec = self.analysis_failures_record()
        if rec.get("estimates_unavailable"):
            first_eu = next((r.get("first_estimates_unavailable") for r in self.analysis_failures.values()
                             if r.get("first_estimates_unavailable")), None)
            logger.warning(
                f"[daily_engine] ESTIMATES UNAVAILABLE: {rec['estimates_unavailable']} of {rec['passes']} "
                f"analysis passes failed for want of an estimate (not counted toward the failed-share "
                f"refusal); first: {first_eu}")
        if not rec["failed"]:
            return
        logger.warning(
            f"[daily_engine] ANALYSIS FAILURES: {rec['failed']} of {rec['passes']} analysis passes "
            f"raised and were skipped; first: {rec['first_error']}")
        for expert_id, r in self.analysis_failures.items():
            if (r["passes"] >= MIN_ANALYSIS_PASSES_FOR_REFUSAL
                    and r["failed"] / r["passes"] > MAX_FAILED_ANALYSIS_SHARE):
                raise AnalysisFailureRefusal(
                    f"Backtest refused: expert {expert_id}: {r['failed']} of {r['passes']} analysis "
                    f"passes failed ({r['failed'] / r['passes']:.0%} > {MAX_FAILED_ANALYSIS_SHARE:.0%}); "
                    f"the result would measure a broken expert, not the strategy. First error: "
                    f"{r['first_error']}",
                    expert_id=expert_id, passes=r["passes"], failed=r["failed"],
                    first_error=r["first_error"])

    def refuse_if_rebase_unanchored(self) -> Dict[str, Any]:
        """The fill-time re-base's summary line, and the refusal. ONE log line per run (WARNING when
        any stop had no usable anchor or relied on the fallback chain, INFO otherwise); RAISES
        ``FillRebaseRefusal`` when entries whose stop could not be re-based exceed
        ``MAX_UNANCHORED_STOP_SHARE`` of the entries with a stop (judged from
        ``MIN_STOP_ENTRIES_FOR_REBASE_REFUSAL`` on). Returns the record."""
        rec = self.account.fill_rebase_record()
        line = (f"[daily_engine] fill re-base ({'ON' if rec['enabled'] else 'OFF - measurement hook'}): "
                f"{rec['entries_with_levels']} entries with levels, {rec['entries_with_stop']} with a stop, "
                f"{rec['stop_rebased']} stops re-based, {rec['tp_floored']} targets floored, "
                f"{rec['fallback_reference']} stops on the fallback reference chain, "
                f"{rec['no_reference']} stops with NO usable reference")
        if rec["no_reference"] or rec["fallback_reference"]:
            logger.warning(line)
        else:
            logger.info(line)
        n = rec["entries_with_stop"]
        if (n >= MIN_STOP_ENTRIES_FOR_REBASE_REFUSAL
                and rec["no_reference"] / n > MAX_UNANCHORED_STOP_SHARE):
            raise FillRebaseRefusal(
                f"Backtest refused: {rec['no_reference']} of {n} entries with a stop "
                f"({rec['no_reference'] / n:.0%} > {MAX_UNANCHORED_STOP_SHARE:.0%}) had no anchor to "
                f"re-base the stop to the fill; those stops stayed at their pre-fill level, which live "
                f"does not do")
        return rec

    def _assert_daily_reads_are_clamped(self) -> None:
        """An intraday run's OHLCV reader MUST be bound to THIS run's price source, otherwise every
        daily read the experts make returns the decision session's own finished bar (the +404%
        defect). Refuses to start rather than run unclamped. No-op on a daily clock and when the
        run has no per-run OHLCV reader (fixture runs that preload bars)."""
        if not getattr(self.price, "is_intraday", False):
            return
        from app.services.backtest.seam_wiring import _current_ohlcv_override

        reader = _current_ohlcv_override()
        if reader is None or not hasattr(reader, "bind_price_source"):
            return
        if getattr(reader, "_ps", None) is not self.price:
            raise RuntimeError(
                "intraday backtest started with an OHLCV reader that is not bound to the run's price "
                "source (MemoizedOHLCVProvider.bind_price_source): daily reads would return the "
                "decision session's own bar. Refusing to run.")

    def _warn_if_deciding_on_the_first_bar(self, days: List[Any]) -> None:
        """ONE WARNING per run when an entry schedule time equals the first bar of a session.

        The decision price is the close of the latest bar that has ENDED at the decision instant,
        so a decision on the session's first bar sees only the PREVIOUS session's last bar -- the
        cache has no pre-market bars -- while a live run at that instant reads the opening quote.
        Not refused (stored rows scheduled at the open must still re-run); the run is merely not
        what live would do. No-op on a daily clock."""
        if not getattr(self.price, "is_intraday", False):
            return
        first_bar_hhmm = set()
        seen_days = set()
        for d in days:
            day = d.date()
            if day not in seen_days:
                seen_days.add(day)
                first_bar_hhmm.add(d.strftime("%H:%M"))
        for expert, _eid, _settings, _ruleset in self.experts:
            sched = self._entry_schedule(expert) or {}
            hit = sorted(set(sched.get("times") or ()) & first_bar_hhmm)
            if hit:
                # ONCE PER PROCESS (a GA worker is one job's process, running many trials): the
                # same schedule time would otherwise print one warning per trial.
                if tuple(hit) in _FIRST_BAR_WARNED:
                    return
                _FIRST_BAR_WARNED.add(tuple(hit))
                logger.warning(
                    f"[daily_engine] entry schedule time {hit} equals the first bar of a session: "
                    f"a decision at the session open sees the PRIOR session's close (no pre-market "
                    f"bars; the price is the last bar that has ended), but live sees the opening "
                    f"quote. Use a time >= the first bar + one bar (ba2_common.core.knowability."
                    f"DEFAULT_DECISION_TIME).")
                return

    def _count_sessions_without_decision_bar(self, days: List[Any]) -> None:
        """COUNT (and log, once per run) the scheduled sessions on which a scheduled time has no
        bar, so the pass for that time NEVER RUNS that session.

        The case this exists for: a decision time late in the day (15:30) on a SHORT session. A
        half day closes at 13:00, its last 5-minute bar is 12:55, so a 15:30 schedule matches no
        bar and the session gets no entry decision (and no manage pass at that time). The engine
        has always skipped such a session silently (the loop only visits bars that exist); this
        makes the skip explicit, counted and loud. It is deliberately NOT a refusal -- a
        half-day skip is the conservative behaviour (no entry on a closed market) -- and it does
        not change a decision, a fill or the results.

        LIVE DIFFERS: JobManager fires a CronTrigger at the stored time with no session check
        (``JobManager._parse_schedule``), so on a half day live would run the 15:30 pass against
        a closed market. That asymmetry is reported in the feature notes, not hidden here.

        ``self.sessions_without_decision_bar`` = ``{"entry": n, "manage": n}`` (sessions x times).
        No-op on a daily clock."""
        self.sessions_without_decision_bar = {"entry": 0, "manage": 0}
        if not getattr(self.price, "is_intraday", False):
            return
        bars_by_day: Dict[Any, set] = {}
        for d in days:
            bars_by_day.setdefault(d.date(), set()).add((d.hour, d.minute))
        examples: Dict[str, List[str]] = {"entry": [], "manage": []}
        for expert, _eid, _settings, _ruleset in self.experts:
            for label, sched in (("entry", self._entry_schedule(expert)),
                                 ("manage", self._manage_schedule(expert))):
                times = (sched or {}).get("times") or []
                if not times:
                    continue
                wanted = [(t, (int(t[:2]), int(t[3:]))) for t in times]
                enabled = (sched or {}).get("days") or {}
                for day, hm in bars_by_day.items():
                    if not schedule_weekday_enabled(enabled, _WEEKDAYS[day.weekday()]):
                        continue
                    for t, key in wanted:
                        if key not in hm:
                            self.sessions_without_decision_bar[label] += 1
                            if len(examples[label]) < 5:
                                examples[label].append(f"{day} {t}")
        if any(self.sessions_without_decision_bar.values()):
            # A GA trial (``_ga_trial``) logs at DEBUG: thousands of trials would repeat the same
            # line. The MASTER aggregates the counter the trials return and warns ONCE per job
            # (strategy_optimization_handler). A single backtest has no master, so it warns here.
            (logger.debug if self.config.get("_ga_trial") else logger.warning)(
                f"[daily_engine] SESSIONS WITHOUT A DECISION BAR: "
                f"{self.sessions_without_decision_bar} (scheduled session x time with no bar at "
                f"that time, e.g. a 15:30 decision on a 13:00 half day): the pass does not run "
                f"on those sessions. First examples: {examples}")

    def _entry_schedule(self, expert: Any) -> Optional[Dict[str, Any]]:
        """The expert's ``execution_schedule_enter_market`` (common base setting), or None.

        An optional ``run_schedule_override`` on the run config wins (so the optimizer can
        drive the cadence as a parameter). None/empty -> every bar (legacy)."""
        override = self.config.get("run_schedule_override")
        if override:
            return override
        try:
            return expert.get_setting_with_interface_default("execution_schedule_enter_market")
        except Exception:  # noqa: BLE001 — a stub/unschedulable expert -> run every bar
            return None

    def _manage_schedule(self, expert: Any) -> Optional[Dict[str, Any]]:
        """The open-positions MANAGEMENT cadence, separate from entry — mirrors live, which
        schedules ``open_positions`` independently (typically far more often, e.g. DAILY).

        A ``manage_schedule_override`` on the run config wins (the optimizer drives it daily); else
        the expert's ``execution_schedule_open_positions``; else falls back to the ENTRY schedule
        (legacy: manage on the same cadence as entry, preserving old single-backtest behaviour)."""
        override = self.config.get("manage_schedule_override")
        if override:
            return override
        try:
            sched = expert.get_setting_with_interface_default("execution_schedule_open_positions")
            if sched:
                return sched
        except Exception:  # noqa: BLE001
            pass
        return self._entry_schedule(expert)

    # -- per-expert, per-bar ------------------------------------------------
    def _run_expert_bar(
        self,
        expert: Any,
        expert_id: int,
        settings: Dict[str, Any],
        ruleset_id: int,
        universe: List[str],
        as_of: datetime,
    ) -> bool:
        """Analyse every universe symbol for one expert and stage PENDING orders.

        Returns True iff at least one PENDING order was created (so the caller knows to run
        the risk manager). Per-symbol failures are logged and skipped (a bad symbol must not
        abort the whole bar) — matching the live loop's per-recommendation try/except.
        """
        from ba2_common.core.TradeActionEvaluator import TradeActionEvaluator

        providers = self._provider_bundle()
        created_any = False
        # TEMP-ORDER-LIST FLOW (equity entries): instead of persisting a qty=0 PENDING order per
        # passing symbol and letting the RM size + DELETE the unfunded (churn), we build a transient
        # candidate per passing symbol, size them ALL in one in-memory RM pass, then persist + submit
        # ONLY the funded ones. Each entry: (transient_candidate_order, evaluator, symbol, recommendation).
        equity_candidates: List[Any] = []

        for symbol in universe:
            # The per-symbol expert decision: ``analyze_as_of`` -> ``_gather`` reads
            # ``self._gather_symbol`` (the live ``run_analysis`` sets it before _gather), so
            # the engine must pin the symbol on the shared expert object each iteration.
            # The STUB experts in the unit tests ignore it; the real ba2_experts require it.
            try:
                expert._gather_symbol = symbol
            except Exception:  # noqa: BLE001 — a stub without the attr is fine
                pass
            ctx = BacktestContext(
                providers=providers,
                settings=settings,
                as_of=as_of,
                account=self.account,
                subtype=self.config.get("subtype"),
            )
            self._analysis_pass(expert_id)
            try:
                rec = expert.analyze_as_of(as_of, ctx)
            except Exception as e:  # noqa: BLE001 — one symbol must not abort the bar
                # A hermetic cache miss (un-prewarmed data) must ABORT loudly, NOT be silently
                # skipped per-symbol — otherwise a missing pre-warm degrades results invisibly.
                from app.services.backtest.price_source import BacktestCacheMiss
                from ba2_providers.fmp_common import FMPHistoryCacheMiss
                from ba2_providers.macro.fred_series import MacroAvailabilityUnknown
                if isinstance(e, (BacktestCacheMiss, FMPHistoryCacheMiss,
                                  MacroAvailabilityUnknown)):
                    raise
                _reraise_option_basis_refusal(e)
                self._log(f"analyze_as_of failed for {symbol} @ {as_of:%Y-%m-%d}: {e}")
                self._analysis_failed(expert_id, f"{symbol} @ {as_of:%Y-%m-%d}: {e}", e)
                continue

            if self._stage_recommendation_candidate(
                rec, expert=expert, expert_id=expert_id, symbol=symbol,
                ruleset_id=ruleset_id, as_of=as_of, equity_candidates=equity_candidates,
            ):
                created_any = True

        # Temp-list RM sizing for the bar's equity candidates: size ALL in one in-memory pass, then
        # persist + submit ONLY the funded (qty>0). Unfunded candidates are never written to the DB
        # (no qty=0 churn, no delete) — the requested order-flow redesign.
        if equity_candidates:
            created_any = self._size_and_submit_candidates(
                expert_id, equity_candidates, as_of) or created_any

        return created_any

    def _stage_recommendation_candidate(
        self,
        rec: Any,
        *,
        expert: Any,
        expert_id: int,
        symbol: str,
        ruleset_id: int,
        as_of: datetime,
        equity_candidates: List[Any],
    ) -> bool:
        """Persist ONE ``Recommendation`` for ``symbol`` and run it through the ruleset/RM gates.

        Extracted from ``_run_expert_bar``'s per-symbol loop body (everything from
        ``_recommendation_to_expert_recommendation`` through the ``equity_candidates.append``
        call) so both the classic per-symbol loop (``_run_expert_bar``) and the basket
        per-list-item loop (``_run_basket_expert_bar``) share the EXACT SAME downstream
        machinery: persist the ``ExpertRecommendation`` row, re-read it DB-attached, evaluate
        the enter ruleset via ``TradeActionEvaluator``, apply the live-parity dup-position and
        equity gates, then either execute an OPTION entry directly or append an EQUITY entry
        candidate to ``equity_candidates`` for the caller's batched RM sizing pass.

        For an OPTION entry this returns True iff an order was actually submitted (mirroring
        ``_run_expert_bar``'s ``created_any`` bump); for an EQUITY entry it always returns False
        (the candidate is appended, not submitted — ``created_any`` for THAT case is driven by
        the caller's own ``_size_and_submit_candidates`` call after the whole loop finishes).

        BEHAVIOR-PRESERVING EXTRACTION: this is a verbatim lift of ``_run_expert_bar``'s old
        per-symbol loop body, INCLUDING its exception-handling shape — ``_recommendation_to_
        expert_recommendation``/``get_instance`` remain UNGUARDED here (any exception there
        propagates to the caller), and only the ``TradeActionEvaluator``-onward section keeps
        its own try/except (logged + skipped). ``_run_expert_bar`` calls this helper exactly as
        it inlined this code before (no new try/except at its call site either) — so the classic
        per-symbol path's behavior for a malformed ``rec`` (e.g. a list fed to a non-basket
        expert, the exact shape Task 1 of the senate-basket-dispatch plan documented) is
        UNCHANGED: it still propagates out of ``_run_expert_bar``/``engine.run()`` uncaught.
        ``_run_basket_expert_bar``'s per-list-item loop is the one that adds a wrapping
        try/except AROUND ITS CALL to this helper (see that method) — because a basket expert
        feeds this helper once per LIST ITEM instead of once per trusted per-symbol
        ``analyze_as_of`` call, and a single malformed item must not crash the whole bar there.
        """
        from ba2_common.core.TradeActionEvaluator import TradeActionEvaluator
        from ba2_common.core.db import get_instance as _get_instance

        from ba2_common.core.hold_entry import evaluate_hold_entries
        if rec_is_unpriced(rec):
            self.intraday_counters["entry_skipped_no_price_symbol_ticks"] += 1
            self._log(f"entry {symbol} @ {as_of:%Y-%m-%d %H:%M}: recommendation carries no price; not staged")
            return False
        rec_id = _recommendation_to_expert_recommendation(
            rec, expert_instance_id=expert_id, symbol=symbol, as_of=as_of,
            subtype=AnalysisUseCase.ENTER_MARKET,
            allow_hold=evaluate_hold_entries(getattr(expert, "settings", {})),
        )
        if rec_id is None:
            return False  # SKIP / HOLD / ERROR — nothing to stage.

        # Re-read the persisted row so the evaluator/actions see a DB-attached object
        # carrying its id (BuyAction links the order to expert_recommendation.id).
        recommendation = _get_instance(ExpertRecommendation, rec_id)
        if recommendation is None:
            return False

        if self._mc is not None:
            # ELIGIBLE = a recommendation that actually reached the entry ruleset. Counted
            # HERE, before any condition runs, because design section 6 wants the denominator
            # the gate rejections are a fraction OF -- a SKIP/HOLD the expert never emitted and
            # a symbol the screener never offered are not gate rejections and are not counted.
            self._mc.note_eligible()

        try:
            evaluator = TradeActionEvaluator(
                account=self.account,
                instrument_name=symbol,
                existing_transactions=None,
            )
            action_summaries = evaluator.evaluate(
                instrument_name=symbol,
                expert_recommendation=recommendation,
                ruleset_id=ruleset_id,
                existing_order=None,
            )
            if self._eg is not None:
                try:
                    self._eg.note_rules(evaluator.rule_evaluations)
                except (TypeError, KeyError, AttributeError, ValueError) as e:
                    # Telemetry must never cost a real entry: log once, stop counting this run
                    # (its record is then absent, never partial).
                    logger.error(f"entry-gate counter disabled for this run: {e}", exc_info=True)
                    self._eg = None
            if self._mc is not None:
                # Classify this recommendation's market leaves. NOTE the evaluator's default
                # ``evaluate_all_conditions=False``: it stops at the FIRST failing condition,
                # and the market gates are appended at the END of the entry AND list, so a
                # recommendation rejected by an earlier leaf records no market row at all.
                # ``market_evaluated`` is therefore "reached a market gate", which is the
                # honest denominator for the gate's own reject/unknown split.
                self._mc.note_conditions(evaluator.condition_evaluations)
            if not action_summaries or any("error" in s for s in action_summaries):
                return False  # conditions not met / evaluation error -> no order this symbol.

            if self._mc is not None:
                # THE ENTRY RULE FIRED: record the measurement the decision was made on, before
                # the dup/equity gates (which are account bookkeeping, not a different market).
                # One memoised read of a row the gates have just read.
                self._mc.note_entry(self.account, symbol, recommendation)

            # LIVE-PARITY DUP-POSITION GATE (mirrors TradeManager.process_expert_recommendations_
            # after_analysis:1130-1144): after the enter ruleset passes but BEFORE executing,
            # skip if an OPENED/WAITING transaction already exists for this (expert, symbol).
            # The ruleset's has_no_position flag only counts OPENED, so a not-yet-filled WAITING
            # entry from a prior bar could otherwise stack a duplicate the live engine blocks.
            # (No-op for standard strategies whose entries fill before the next analysis bar.)
            if self._has_open_or_waiting_position(expert_id, symbol):
                self._log(f"entry dup-gate: {symbol} already OPENED/WAITING for expert "
                          f"{expert_id} @ {as_of:%Y-%m-%d} — skip")
                return False

            # LIVE-PARITY EQUITY GATE (mirrors TradeManager.process_expert_recommendations_
            # after_analysis:1146-1155): before staging an entry, skip if the expert lacks
            # sufficient available equity (available_balance >= minimum_equity_threshold_percent
            # of virtual balance, default 5%). Calls the SAME shared
            # MarketExpertInterface.has_sufficient_equity_for_trading the live path uses — no
            # re-implementation. The virtual balance it reads is the expert's share of the account's
            # EQUITY in both runtimes (BacktestAccount._plain_balance), the same base BT sizing
            # uses, so the gate stays consistent with sizing. Stub experts without the method are
            # treated as allowed.
            equity_check = getattr(expert, "has_sufficient_equity_for_trading", None)
            if callable(equity_check):
                try:
                    ok_equity, equity_reason = equity_check()
                except Exception as e:  # noqa: BLE001 — a wiring gap must not silently over-block
                    _reraise_option_basis_refusal(e)
                    self._log(f"equity-gate check errored for {symbol} @ {as_of:%Y-%m-%d} "
                              f"(treating as allowed): {e}")
                    ok_equity = True
                if not ok_equity:
                    self._log(f"entry equity-gate: {symbol} skipped for expert {expert_id} "
                              f"@ {as_of:%Y-%m-%d} — {equity_reason}")
                    if self._members is not None:
                        # >1 member: refused BY THE ACCOUNT only when the member's own room would have passed.
                        self._note_gate_refusal(expert, expert_id, symbol, as_of, equity_check)
                    return False

            # PER-ENTRY ROUTING (E1): the actions THIS fired rule produced decide the path, via
            # the shared router live TradeManager also calls. O(actions) per fired entry.
            try:
                route = entry_route(s["action_type"] for s in action_summaries)
            except MixedEntryActionsRefused as e:
                # Refused LOUDLY, as live does: neither path can size both halves.
                logger.error(f"[daily_engine] entry REFUSED for {symbol} (expert {expert_id}) "
                             f"@ {as_of:%Y-%m-%d}: {e}")
                return False
            if route == ENTRY_ROUTE_OPTION:
                # OPTION entry: the option action sizes + submits ITSELF in execute (no equity
                # leg, no RM candidate sizing) — submit directly, like the open-positions path.
                # >1 member: the account's clamp as the option action will see it (its capital headroom reads the
                # equity base), read BEFORE the entry spends anything.
                clamp = (self._observed_clamp(expert, expert_id, as_of, "option", equity_base=True)
                         if self._members is not None else None)
                results = evaluator.execute(submit_to_broker=True)
                placed = any(r.get("success") and (r.get("data") or {}).get("order_id") for r in results)
                if clamp is not None:
                    self._note_option_entry(as_of, expert_id, symbol, results, placed, clamp)
                return placed

            # EQUITY entry: stage a TRANSIENT candidate (NOT persisted) for the temp-list RM
            # pass via the shared trade_cycle builder (same shape live uses).
            equity_candidates.append((self._entry_candidate(evaluator, recommendation), evaluator, symbol,
                                      recommendation))
            return False
        except Exception as e:  # noqa: BLE001
            _reraise_option_basis_refusal(e)
            self._log(f"ruleset eval/execute failed for {symbol} @ {as_of:%Y-%m-%d}: {e}")
            return False

    # -- basket-dispatch experts (analyzes_as_basket) ------------------------
    def _run_basket_expert_bar(
        self,
        expert: Any,
        expert_id: int,
        settings: Dict[str, Any],
        ruleset_id: int,
        as_of: datetime,
    ) -> bool:
        """Run ONE bar for a BASKET expert (``analyzes_as_basket = True``, e.g.
        ``FMPSenateTraderWeight``/``FMPSenateTraderCopy``): ``analyze_as_of`` is called ONCE for
        the bar and returns ``List[Recommendation]`` (one per qualifying symbol), instead of
        being called once per universe symbol and returning a single ``Recommendation``.

        UNLIKE a BYPASS expert (``bypasses_classic_rm``), a basket expert KEEPS the full classic
        pipeline per symbol — ``TradeActionEvaluator``/``TradeConditions`` ruleset evaluation,
        one persisted ``ExpertRecommendation`` row per symbol, ``TradeRiskManagement`` position
        sizing — nothing about position sizing or ruleset evaluation changes; only HOW MANY
        symbols' worth of ``Recommendation`` come out of one ``analyze_as_of`` call. Each item
        in the returned list is fed through the EXACT SAME ``_stage_recommendation_candidate``
        helper ``_run_expert_bar``'s per-symbol loop uses.

        Because there is only ONE ``analyze_as_of`` call for the whole bar, a raised exception
        from ``analyze_as_of`` itself aborts the WHOLE bar for this expert — there is no
        "skip this symbol, try the next" for the GATHER step any more (that granularity only
        exists once the list comes back). A hermetic cache miss still re-raises (must abort
        loudly, matching every other analyze_as_of call site in this engine). Each
        recommendation ITEM returned by the list, however, is staged through
        ``_stage_recommendation_candidate``, which has its own try/except — a single
        malformed/bad list item must not crash the whole bar (see the senate-basket-dispatch
        plan's Task 1 finding: an earlier UNGUARDED per-item
        ``_recommendation_to_expert_recommendation`` call crashed ``engine.run()`` outright,
        after only the first symbol, when fed a list — this method's whole point is to not
        reproduce that bug in the new dispatch mode).

        Each list item MUST self-identify its symbol via ``rec.raw_outputs["symbol"]`` (there is
        no ``for symbol in universe:`` loop here to infer it from). A missing/falsy symbol is
        logged and that item is skipped — never guessed.

        Returns True iff at least one PENDING order was created, mirroring ``_run_expert_bar``'s
        return contract.
        """
        ctx = BacktestContext(
            providers=self._provider_bundle(),
            settings=settings,
            as_of=as_of,
            account=self.account,
            subtype=self.config.get("subtype"),
        )
        self._analysis_pass(expert_id)
        try:
            recs = expert.analyze_as_of(as_of, ctx)
        except Exception as e:  # noqa: BLE001 — the whole bar aborts (no per-symbol granularity
                                 # left at the gather step for a basket expert)
            from app.services.backtest.price_source import BacktestCacheMiss
            from ba2_providers.fmp_common import FMPHistoryCacheMiss
            from ba2_providers.macro.fred_series import MacroAvailabilityUnknown
            if isinstance(e, (BacktestCacheMiss, FMPHistoryCacheMiss,
                                  MacroAvailabilityUnknown)):
                raise
            _reraise_option_basis_refusal(e)
            self._log(f"basket analyze_as_of failed for expert {expert_id} @ {as_of:%Y-%m-%d}: {e}")
            self._analysis_failed(expert_id, f"basket @ {as_of:%Y-%m-%d}: {e}", e)
            return False

        # TYPE GUARD: a basket expert's analyze_as_of MUST return List[Recommendation] (one per
        # qualifying symbol), not a single Recommendation. A single Recommendation is truthy, so
        # `if not recs:` alone would NOT catch it here, and `for rec in recs:` would then raise an
        # uncaught TypeError ('Recommendation' object is not iterable) that propagates out of
        # engine.run(), aborting the whole run -- reproducing, one layer up, the exact failure
        # class Task 1 of the senate-basket-dispatch plan documented (a shape mismatch between
        # what analyze_as_of returns and what the caller expects, left unguarded). This is a real
        # risk for a future dual-mode analyze_as_of (Task 5's planned symbol-pinned vs.
        # basket-mode branching) that could accidentally take the wrong branch. Log + skip the
        # bar, same "log+skip, don't crash the run" convention every other failure mode in this
        # method already uses.
        if not isinstance(recs, list):
            self._log(f"basket analyze_as_of for expert {expert_id} @ {as_of:%Y-%m-%d} must "
                      f"return a list, got {type(recs).__name__} — skipping bar")
            return False

        if not recs:
            return False

        created_any = False
        equity_candidates: List[Any] = []
        for rec in recs:
            try:
                raw = getattr(rec, "raw_outputs", None) or {}
                symbol = raw.get("symbol")
            except Exception as e:  # noqa: BLE001 — a malformed list item must not crash the bar
                _reraise_option_basis_refusal(e)
                self._log(f"basket recommendation item malformed for expert {expert_id} "
                          f"@ {as_of:%Y-%m-%d}: {e}")
                continue
            if not symbol:
                self._log(f"basket recommendation missing raw_outputs['symbol'] for expert "
                          f"{expert_id} @ {as_of:%Y-%m-%d} — skip")
                continue

            # PER-ITEM GUARD (the correction to the plan's Step 3 text — see the class docstring
            # above and the senate-basket-dispatch plan's Task 1 finding): unlike
            # ``_run_expert_bar``'s call into ``_stage_recommendation_candidate`` (left UNGUARDED,
            # matching its pre-extraction behavior), THIS call site wraps the helper because a
            # basket expert feeds it once per LIST ITEM rather than once per trusted per-symbol
            # ``analyze_as_of`` call. ``_stage_recommendation_candidate`` itself leaves
            # ``_recommendation_to_expert_recommendation``/``get_instance`` unguarded (see its
            # docstring), so without this wrapper a single malformed item (e.g. missing
            # ``.signal``) would still crash the WHOLE bar for every other qualifying symbol —
            # reproducing Task 1's bug in a new location instead of fixing it. A hermetic cache
            # miss still re-raises (must abort loudly); everything else is logged + skipped.
            try:
                if self._stage_recommendation_candidate(
                    rec, expert=expert, expert_id=expert_id, symbol=symbol,
                    ruleset_id=ruleset_id, as_of=as_of, equity_candidates=equity_candidates,
                ):
                    created_any = True
            except Exception as e:  # noqa: BLE001 — one bad list item must not abort the whole bar
                from app.services.backtest.price_source import BacktestCacheMiss
                from ba2_providers.fmp_common import FMPHistoryCacheMiss
                from ba2_providers.macro.fred_series import MacroAvailabilityUnknown
                if isinstance(e, (BacktestCacheMiss, FMPHistoryCacheMiss,
                                  MacroAvailabilityUnknown)):
                    raise
                _reraise_option_basis_refusal(e)
                self._log(f"basket item staging failed for {symbol} @ {as_of:%Y-%m-%d}: {e}")
                continue

        if equity_candidates:
            created_any = self._size_and_submit_candidates(
                expert_id, equity_candidates, as_of) or created_any

        return created_any

    # -- open-positions management (live-identical, packaged evaluator) ------
    def _manage_open_positions(
        self,
        expert: Any,
        expert_id: int,
        settings: Dict[str, Any],
        as_of: datetime,
    ) -> None:
        """Evaluate the expert's OPEN_POSITIONS ruleset for each held position on an analysis bar.

        A faithful, thin mirror of the live
        ``TradeManager.process_open_positions_recommendations``: for every symbol this expert
        currently holds, run a fresh OPEN_POSITIONS-subtype analysis, persist the recommendation
        (even HOLD), then drive the SAME packaged ``TradeActionEvaluator`` (open_positions use
        case, ``existing_transactions=...``) + ``execute()`` — so Adjust-TP/Adjust-SL/Close/Sell
        actions are produced by the real RM/action code, not re-implemented here. The engine only
        provides the loop (it cannot import the live TradeManager). RM sizing runs afterwards for
        any pending (Sell) orders; Adjust/Close act directly on the account.
        """
        from ba2_common.core.TradeActionEvaluator import TradeActionEvaluator
        from ba2_common.core.db import get_instance as _get_instance
        from ba2_common.core.models import ExpertInstance
        from ba2_common.core.types import AnalysisUseCase

        instance = _get_instance(ExpertInstance, expert_id)
        open_ruleset_id = getattr(instance, "open_positions_ruleset_id", None) if instance else None
        if not open_ruleset_id:
            return

        held = self._held_transactions(expert_id)  # {symbol: [Transaction, ...]}
        if not held:
            return

        providers = self._provider_bundle()
        created_any = False
        for symbol, txns in held.items():
            try:
                expert._gather_symbol = symbol
            except Exception:  # noqa: BLE001
                pass
            ctx = BacktestContext(
                providers=providers, settings=settings, as_of=as_of,
                account=self.account, subtype=AnalysisUseCase.OPEN_POSITIONS,
                # Basket experts (analyzes_as_basket=True, e.g. FMPSenateTraderWeight/Copy)
                # dual-mode dispatch analyze_as_of on context.extra["symbol"] alone -- the
                # attribute pin above is the OLD convention their dispatch no longer reads.
                # Without this, every OPEN_POSITIONS call for a basket expert silently took
                # the basket branch and returned List[Recommendation] where this loop expects
                # one Recommendation, crashing at _recommendation_to_expert_recommendation's
                # `rec.signal` (confirmed: killed every trial in the 2026-07-19 Senate matrix
                # run once a trial opened its first position).
                extra={"symbol": symbol},
            )
            self._analysis_pass(expert_id)
            try:
                rec = expert.analyze_as_of(as_of, ctx)
            except Exception as e:  # noqa: BLE001 — one symbol must not abort the bar
                # A hermetic cache miss (un-prewarmed data) must ABORT loudly, NOT be silently
                # skipped per-symbol — otherwise a missing pre-warm degrades results invisibly.
                # Mirrors the ENTER_MARKET path's handling (see above); this OPEN_POSITIONS
                # path had been missing it (found 2026-07-15 while auditing the senate
                # trader-skill feature's hermeticity).
                from app.services.backtest.price_source import BacktestCacheMiss
                from ba2_providers.fmp_common import FMPHistoryCacheMiss
                from ba2_providers.macro.fred_series import MacroAvailabilityUnknown
                if isinstance(e, (BacktestCacheMiss, FMPHistoryCacheMiss,
                                  MacroAvailabilityUnknown)):
                    raise
                _reraise_option_basis_refusal(e)
                self._log(f"open-pos analyze failed for {symbol} @ {as_of:%Y-%m-%d}: {e}")
                self._analysis_failed(expert_id, f"open-pos {symbol} @ {as_of:%Y-%m-%d}: {e}", e)
                continue
            if rec_is_unpriced(rec):
                # A HELD symbol with no decidable price at this tick: nothing can be decided for it, so
                # its rule-based manage step is skipped for THIS tick, counted. The position stays open;
                # its resting stop / take-profit keep working on bars that print, and the equity mark is
                # the last ended bar. No fabricated price, no entry-price substitute.
                self.intraday_counters["manage_skipped_no_price_symbol_ticks"] += 1
                self._log(f"open-pos {symbol} @ {as_of:%Y-%m-%d %H:%M}: no decidable price; manage step "
                          f"skipped for this tick")
                continue
            rec_id = _recommendation_to_expert_recommendation(
                rec, expert_instance_id=expert_id, symbol=symbol, as_of=as_of, allow_hold=True,
                subtype=AnalysisUseCase.OPEN_POSITIONS,
            )
            if rec_id is None:
                continue
            recommendation = _get_instance(ExpertRecommendation, rec_id)
            if recommendation is None:
                continue
            existing_order = self._oldest_entry_order(txns)
            try:
                evaluator = TradeActionEvaluator(
                    account=self.account, instrument_name=symbol, existing_transactions=txns
                )
                summaries = evaluator.evaluate(
                    instrument_name=symbol, expert_recommendation=recommendation,
                    ruleset_id=open_ruleset_id, existing_order=existing_order,
                )
                if not summaries or any("error" in s for s in summaries):
                    continue
                # submit_to_broker=True (matches live process_open_positions_recommendations with
                # allow_automated_trade_modification): Close/Adjust-TP/SL act DIRECTLY on the
                # position/legs (no RM sizing); a Sell that stages a PENDING order is sized below.
                results = evaluator.execute(submit_to_broker=True)
                self._record_uncovered_assigned(symbol, results, as_of)
                if any(r.get("success") and (r.get("data") or {}).get("order_id") for r in results):
                    created_any = True
            except Exception as e:  # noqa: BLE001
                _reraise_option_basis_refusal(e)
                self._log(f"open-pos eval/execute failed for {symbol} @ {as_of:%Y-%m-%d}: {e}")
                continue

        if created_any:
            self._size_and_submit(expert_id, self._indicator_provider, as_of)

    #: Consecutive bars a symbol has been UNCOVERED-ASSIGNED before this is shouted about.
    #: Not a liquidation trigger -- selling assigned shares is a strategy decision the
    #: operator owns -- just the point at which a WARNING per bar stops being enough.
    UNCOVERED_ASSIGNED_ALARM_BARS = 5

    def _record_uncovered_assigned(self, symbol: str, results: Any, as_of: datetime) -> None:
        """Count the bars on which the wheel wanted a covered call and did not get one.

        THE STATE THIS MEASURES is a reachable steady one, and it is silent by construction
        without this: on a bar holding assigned shares with no written call, ``cc_sell``
        MATCHES (its trigger is ``has_assigned_shares``), so ``wheel_stock_guard`` halts the
        ruleset behind it and no other rule can act. The assignment liquidation is a no-op
        under ``hold_assigned_stock``, the lot carries no bracket, and there is no end-of-run
        flatten -- so if ``SellCoveredCallAction`` declines, the sleeve holds naked-long stock
        for as long as the decline persists.

        RECORDED, NOT SCORED. It lands in the results payload beside the other telemetry so a
        run can be read for it afterwards; nothing here feeds fitness, because a wheel that
        cannot write a call this week is not thereby a worse genome -- it is a genome whose
        result needs explaining.
        """
        from ba2_common.core.TradeActions import COVERED_CALL_DECLINE_KEY

        reason = next((str((r.get("data") or {}).get(COVERED_CALL_DECLINE_KEY))
                       for r in (results or [])
                       if isinstance(r, dict) and (r.get("data") or {}).get(
                           COVERED_CALL_DECLINE_KEY)), None)
        if reason is None:
            # A call was written (or nothing asked for one): the streak, if any, is over.
            self._uncovered_assigned_streak.pop(symbol, None)
            return
        streak = self._uncovered_assigned_streak.get(symbol, 0) + 1
        self._uncovered_assigned_streak[symbol] = streak
        self._uncovered_assigned_total[symbol] = (
            self._uncovered_assigned_total.get(symbol, 0) + 1)
        self._uncovered_assigned_max[symbol] = max(
            self._uncovered_assigned_max.get(symbol, 0), streak)
        self._uncovered_assigned_reasons[symbol] = reason
        if streak == self.UNCOVERED_ASSIGNED_ALARM_BARS:
            # ONCE, on the bar it crosses -- not every bar after, which would bury it.
            logger.error(
                f"[daily_engine] {symbol} has held ASSIGNED SHARES with NO covered call for "
                f"{streak} consecutive bars (as of {as_of:%Y-%m-%d}); latest reason: "
                f"{reason}. Nothing in the ruleset can act on this position while it lasts. "
                f"No liquidation is taken -- that is a strategy decision.")

    def _uncovered_assigned_metric(self) -> Dict[str, Any]:
        """The results-payload shape. Empty dicts for a run that never held assigned stock,
        so an equity run's payload gains nothing but the key."""
        return {
            "max_consecutive": max(self._uncovered_assigned_max.values(), default=0),
            "total_bars": sum(self._uncovered_assigned_total.values()),
            "by_symbol": {
                sym: {"max_consecutive": self._uncovered_assigned_max.get(sym, 0),
                      "total_bars": count,
                      "last_reason": self._uncovered_assigned_reasons.get(sym)}
                for sym, count in sorted(self._uncovered_assigned_total.items())
            },
        }

    def _held_transactions(self, expert_id: int) -> Dict[str, List[Any]]:
        """{symbol: [OPENED Transaction, ...]} for this expert.

        OPENED only (not WAITING): a WAITING transaction has not opened, so there is nothing to
        exit -- managing it now would cancel the entry before it ever opens. Live manages the
        same book: both runtimes filter through the SHARED ``entry_order.positions_to_manage``
        (plan 2026-09-25 option-stage2-build, Task 8 review asymmetry (a)).

        Excludes a transaction that already has a closing order WORKING (submitted on an
        earlier bar, not yet filled/canceled) — see
        ``ReadOnlyAccountInterface.has_pending_closing_order`` (shared with live's
        ``TradeManager.process_open_positions_recommendations``). Without this, exit rules get
        re-evaluated on this transaction every bar the close is still in flight and can submit
        ANOTHER closing order for the same position; each one credits cash for contracts that
        may already be gone, compounding into runaway equity (the 2026-07-21 options-grid
        trillion-scale fitness anomaly).
        """
        from ba2_common.core.entry_order import positions_to_manage
        from ba2_common.core.trade_store import transactions_where
        from ba2_common.core.types import TransactionStatus

        out: Dict[str, List[Any]] = {}
        rows = transactions_where(expert_id=expert_id, status=TransactionStatus.OPENED)
        for t in positions_to_manage(rows, self.account):
            out.setdefault(t.symbol, []).append(t)
        return out

    def _has_open_or_waiting_position(self, expert_id: int, symbol: str) -> bool:
        """True if this expert already holds an OPENED or WAITING transaction for ``symbol``.

        The live-parity duplicate-position gate (mirrors TradeManager's enter_market safety
        check, which queries OPENED+WAITING). Unlike ``_held_transactions`` (OPENED-only, for
        MANAGEMENT), the dup gate must also count a WAITING (not-yet-filled) entry so a second
        entry can't stack on it before it fills — exactly as live blocks it.

        ONE definition for both runtimes: ``trade_cycle.open_or_waiting_position``, which live
        ``TradeManager`` calls too (plan 2026-09-25 option-stage2-build, Task 8 review I1)."""
        from ba2_common.core.trade_cycle import open_or_waiting_position

        return open_or_waiting_position(expert_id, symbol) is not None

    def _oldest_entry_order(self, txns: List[Any]) -> Optional[Any]:
        """The ``existing_order`` this symbol's exits are evaluated against: the entry order of
        the oldest OPENED transaction -- the row ``EntryTagCondition`` reads the member tag off.

        ONE definition for both runtimes: ``entry_order.oldest_entry_order``, which live
        ``TradeManager.process_open_positions_recommendations`` calls too (plan 2026-09-25
        option-stage2-build, Task 8 review I1). An OPENED position with no entry order row
        raises ``EntryOrderUnresolved`` and ends the run: its exits could never evaluate."""
        from ba2_common.core.entry_order import oldest_entry_order

        return oldest_entry_order(txns)

    def _run_bypass_expert_bar(
        self,
        expert: Any,
        expert_id: int,
        settings: Dict[str, Any],
        as_of: datetime,
    ) -> None:
        """Run ONE bar for a BYPASS expert (piece 1b): rebalance to target weights.

        A bypass expert (``getattr(expert, 'bypasses_classic_rm', False)`` is True, e.g.
        FactorRanker) resolves its OWN universe internally, so ``analyze_as_of`` is called
        ONCE for the bar (not per-symbol). The returned recommendation carries
        ``raw_outputs['targets']`` — the ``{symbol: weight}`` book — which is routed DIRECTLY
        through ``FactorPortfolioManager(expert_id).rebalance(targets)``. That manager prices
        each name off the account, diffs the targets against the expert's current holdings, and
        calls ``account.submit_order`` for each delta. The classic decision path is SKIPPED in
        full: NO TradeActionEvaluator/TradeConditions, NO ExpertRecommendation row, NO
        TradeRiskManagement / position_sizing.

        A skip / empty-targets recommendation is a no-op for the bar (nothing to rebalance).
        A per-bar failure is logged and swallowed (one bad bar must not abort the run) — EXCEPT
        a hermetic cache miss (un-prewarmed data), which ABORTS loudly instead: silently
        swallowing it would degrade results invisibly rather than surfacing the missing
        prewarm. Matches the classic (ENTER_MARKET) path's per-bar try/except exactly.
        """
        ctx = BacktestContext(
            providers=self._provider_bundle(),
            settings=settings,
            as_of=as_of,
            account=self.account,
            subtype=self.config.get("subtype"),
        )
        self._analysis_pass(expert_id)
        try:
            rec = expert.analyze_as_of(as_of, ctx)
        except Exception as e:  # noqa: BLE001 — one bar must not abort the run
            from app.services.backtest.price_source import BacktestCacheMiss
            from ba2_providers.fmp_common import FMPHistoryCacheMiss
            from ba2_providers.macro.fred_series import MacroAvailabilityUnknown
            if isinstance(e, (BacktestCacheMiss, FMPHistoryCacheMiss,
                                  MacroAvailabilityUnknown)):
                raise
            _reraise_option_basis_refusal(e)
            self._log(f"bypass analyze_as_of failed @ {as_of:%Y-%m-%d}: {e}")
            self._analysis_failed(expert_id, f"bypass @ {as_of:%Y-%m-%d}: {e}", e)
            return

        if getattr(rec, "skip", False):
            return
        raw = getattr(rec, "raw_outputs", None) or {}
        targets = raw.get("targets")
        if not targets:
            return  # no target weights this bar -> nothing to rebalance.

        try:
            # Reuse the run-constant portfolio manager (built once; see _bypass_manager).
            pm = self._bypass_manager(expert_id)
            pm.rebalance(targets)
            # A refused add is a rule decision the manager already skipped and logged, exactly
            # as live; the run carries on and counts it.
            self._refused_adds += len(pm.last_refused_adds)
            # >1 member: a rebalance sizes off its slice of EQUITY, never the account's spendable balance, so the shared
            # cash can only cut an add at its FILL; those are logged from the fill pass (``_drain_fill_cuts``).
        except Exception as e:  # noqa: BLE001 — a rebalance failure must not kill the run
            _reraise_option_basis_refusal(e)
            self._log(f"bypass rebalance failed for expert {expert_id} @ {as_of:%Y-%m-%d}: {e}")

    # -- option expiry / exercise / assignment ------------------------------
    def _fills_and_settlements(self, as_of_dt: datetime) -> None:
        """Steps 4..4b of one bar: fills, settlement passes, and the transaction roll.

        Extracted verbatim from ``run()`` so the bar tail is testable on its own.
        """
        # 4. fills on THIS bar's working orders; roll order state into transactions.
        #     A transaction changes state when one of its orders fills, when a bracket
        #     crosses, OR when an option DAY-limit EXPIRES unfilled (refresh_orders folds
        #     the expiry sweep into its signal — the roll is what releases the parent
        #     WAITING Transaction so the dup gate frees the symbol; F1). On a bar with none
        #     of those the roll + bracket pass are no-ops; on a 5-minute fill clock almost
        #     every bar qualifies, and the roll (incl. the ba2_common base
        #     sync_transaction_orders) + bracket pass were ~half of per-bar runtime
        #     (profiled), so gate them on the change signal.
        filled = self.account.refresh_orders()
        if filled:
            self.account.refresh_transactions()
        # 4-bis. SHARED BOOK only (>1 member): the live wash-trade retry, after the fill pass that may have cleared a
        #     blocker; a re-submitted order fills on the next bar's pass. One ``is None`` test on every other run.
        if self._members is not None and self._retry_washtrade_locks(as_of_dt):
            self.account.invalidate_order_cache()

        # Settlement change signal (review 2026-08-30 F8). The three passes below run
        # AFTER the roll above and write synthetic FILLED orders of their own — the
        # assignment paths in particular book a closing fill on an offsetting EQUITY
        # transaction and rely on the roll to CLOSE it. Gating the roll on ``filled``
        # alone left that transaction OPENED on a quiet bar until any later fill
        # anywhere, and ``_has_open_or_waiting_position`` locked the symbol out of
        # re-entry for an arbitrary time (O_CC/O_WHEEL arms). Mirror of the F1
        # precedent: each pass reports whether it changed the book, and a second roll
        # runs after 4a-bis when any did. A fills-only bar keeps the single roll above.
        settled = False

        # 4a-pre. Post-assignment liquidation from a PRIOR bar's expiry: a short option
        #     is always PHYSICALLY assigned, and the assigned stock is unmanaged in a
        #     backtest — close ALL of it at THIS bar's open (before this bar's expiries
        #     settle). One dict check when nothing is pending; equity-only runs never
        #     schedule any.
        #
        #     THIS RUNS AFTER THE MANAGE PASS (step 3), which is why the wheel needs
        #     ``hold_assigned_stock``: the overlay writes a covered call against the
        #     assigned shares in step 3 and this would sell them on the same bar,
        #     leaving a naked short call. With the switch on nothing is ever scheduled,
        #     so this stays the same single dict check.
        if hasattr(self.account, "process_pending_assignment_liquidations"):
            try:
                if self.account.process_pending_assignment_liquidations():
                    settled = True
            except Exception as e:  # noqa: BLE001 — cleanup failure must not abort the run
                _reraise_option_basis_refusal(e)
                self._log(f"assignment liquidation failed @ {as_of_dt}: {e}")

        # 4a. resolve any option positions reaching expiry on THIS bar (no-orphaned-stock
        #     backtest policy — see BacktestAccount.settle_single_leg_expiry): OTM ->
        #     worthless; ITM long -> NEVER exercised, settled for cash at intrinsic
        #     from the expiry close — no shares; ITM short -> ALWAYS physically
        #     assigned (shares at the strike), with the assigned stock liquidated at
        #     the next bar's open (4a-pre above).
        #     Defined-risk combos unit-settle as a group instead. Runs after the
        #     transaction roll (so freshly-OPENED option positions are visible) and before
        #     snapshot_equity (so the resulting equity position is marked this bar).
        #     Date-driven (an option can expire on a no-fill bar), so it runs every bar —
        #     but get_option_positions() short-circuits to [] for equity-only runs (no
        #     options provider), so this is ~free there. Early American assignment is NOT
        #     modelled — options resolve at expiry.
        if self._apply_option_expiry(as_of_dt):
            settled = True

        # 4a-ter. Exchange suspension / delisting (Alpaca history cache only): a position in a symbol
        #     suspended from its exchange is CLOSED at its last exchange close and its working orders
        #     are cancelled (BacktestAccount.liquidate_suspended_positions).  Before the margin check so
        #     that sees the book without the stale-marked position.  An account with no events (the FMP
        #     source, any cache without _meta/suspensions.json) pays one truthiness check.
        if getattr(self.account, "_suspension_events", None):
            if self.account.liquidate_suspended_positions(as_of_dt):
                settled = True

        # 4a-bis. Broker-style maintenance-margin check + forced liquidation. After marking
        #     this bar, if net-liquidating-value has fallen below the book's maintenance-margin
        #     requirement (or below zero), force-close the unbounded SHORT exposure at the
        #     current bar so equity cannot blow arbitrarily negative (the -256% drawdown).
        #     Gated behind the account's own breach check (no work on healthy bars), so it adds
        #     no per-bar DB churn on the common no-breach path. Runs BEFORE snapshot_equity so
        #     the bounded post-liquidation equity is what the curve records.
        if getattr(self.account, "supports_options", False) and hasattr(
            self.account, "maybe_margin_call_liquidation"
        ):
            try:
                if self.account.maybe_margin_call_liquidation():
                    settled = True
                    self.account.invalidate_order_cache()
                    if self._members is not None:
                        self._note_conflict(as_of_dt, "margin_call_liquidation", None)
            except Exception as e:  # noqa: BLE001 — a liquidation failure must not abort the run
                _reraise_option_basis_refusal(e)
                self._log(f"margin-call liquidation failed @ {as_of_dt}: {e}")

        # 4b. (removed) The engine no longer attaches a baseline "Position protection" TP/SL
        #     bracket on entry. Exits are driven SOLELY by the strategy's exit conditions
        #     (adjust_take_profit / adjust_stop_loss / close / sell), evaluated by the SAME
        #     shared engine the LIVE platform uses — where TP/SL are CREATED on demand when an
        #     adjust rule fires (AlpacaAccount.adjust_tp_sl creates/updates), not pre-bracketed.
        #     A strategy with no exit conditions therefore holds (matches live). If the roll
        #     touched orders this bar, reload the cache so the next bar's fill engine sees them.
        # F8: the settlement passes wrote synthetic FILLED orders — roll them into
        # their transactions NOW (same bar), not on the next unrelated fill. After
        # 4a-bis so ONE roll covers all three passes; a fills-only bar keeps the single
        # roll at the top (no double roll), and a no-event bar still rolls nothing.
        if settled:
            self.account.refresh_transactions()
        if filled or settled:
            self.account.invalidate_order_cache()

    def _retry_washtrade_locks(self, as_of_dt: datetime) -> bool:
        """The live TradeManager retry, per bar, on a shared book: the SAME ba2_common function
        (``washtrade.retry_locked_order``). A re-submitted order fills on the next fill pass (live: within the next
        refresh cycle). Age is SIMULATED time since the order's creation (``BacktestAccount.order_sim_created_at``),
        as live ages it from ``created_at`` (``TradeManager._washtrade_lock_age_hours``): a lock that is re-submitted
        and locked again keeps its age. Returns whether any lock was re-submitted or expired (the order cache is then
        stale). ``_lock_seen`` (the ids already logged as locked) is pruned to the current locked set every pass."""
        from ba2_common.core.washtrade import RETRY_STILL_LOCKED, retry_locked_order
        changed = False
        locked = list(self.account._orders_filtered(statuses={OrderStatus.WASHTRADE_LOCKED}))
        self._lock_seen &= {o.id for o in locked}
        for o in locked:
            if o.id not in self._lock_seen:
                self._lock_seen.add(o.id)
                self._note_conflict(as_of_dt, "washtrade_locked", self._order_member(o), symbol=o.symbol,
                                    order_id=o.id)
            created = self.account.order_sim_created_at(o)
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            outcome = retry_locked_order(self.account, o, age_hours=(as_of_dt - created).total_seconds() / 3600.0,
                                         expire=self._expire_lock, log=logger)
            if outcome != RETRY_STILL_LOCKED:
                changed = True
                self._lock_seen.discard(o.id)
                self._note_conflict(as_of_dt, f"washtrade_{outcome}", self._order_member(o), symbol=o.symbol,
                                    order_id=o.id)
        return changed

    @staticmethod
    def _expire_lock(order, blocker, age_hours) -> None:
        """The backtest's give-up for a lock past the max age: live's (``TradeManager._expire_washtrade_locked_order``)
        -- the unsent entry is cancelled and its WAITING transaction failed, with live's reason text."""
        from ba2_common.core.trade_cycle import fail_unsent_entry
        from ba2_common.core.washtrade import washtrade_expiry_reason
        fail_unsent_entry(order, washtrade_expiry_reason(blocker, age_hours))

    def _order_member(self, order) -> Optional[int]:
        """The member (expert instance id) an order belongs to, through its transaction; None without one."""
        txn = get_instance(Transaction, order.transaction_id) if order.transaction_id else None
        return txn.expert_id if txn is not None else None

    def _entry_candidate(self, evaluator: Any, recommendation: Any) -> Any:
        """The TRANSIENT equity entry candidate for a fired rule, through the shared trade_cycle builder (the shape
        live stages). One definition for the staging and for the >1-member own-room sizing (``_note_sizing_cuts``)."""
        from ba2_common.core.trade_cycle import build_entry_candidate, fired_entry_lot_size, fired_entry_share_cap
        return build_entry_candidate(recommendation, self.account.id,
                                     lot_size=fired_entry_lot_size(evaluator),
                                     share_cap=fired_entry_share_cap(evaluator))

    def _capital_clamp(self, expert: Any, expert_id: int, *, equity_base: bool = False) -> Optional[Dict[str, Any]]:
        """When the ACCOUNT (shared cash / buying power, another member's reserve, the margin ceiling) cuts this
        member below its own room (virtual - used), say by how much and why; None when it does not.

        Read from the SAME live sizing functions the member's entries are sized by (``_available_balance_breakdown``,
        ``_get_actual_available_balance``, ``overalloc_reserved_by_others``), observed from here and never changed.
        OBSERVATION ONLY: a figure it cannot read is logged at ERROR and returned as ``{"reason": "unreadable"}``,
        never raised -- live sizing treats an unreadable balance as a refusal of that entry and carries on, so the
        observer must not abort a run the sizing would have continued. Asked on a >1-member run only."""
        from ba2_common.core.interfaces.MarketExpertInterface import (CapitalUnmeasurable,
                                                                      overalloc_reserved_by_others)
        b = expert._available_balance_breakdown(equity_base=equity_base)
        if b is None:
            return self._clamp_unreadable(expert_id, "its available balance is unreadable (see the log)")
        own_room = b.virtual - b.used
        if b.available >= own_room - 0.01:
            return None
        try:
            cash = expert._get_actual_available_balance(self.account, expert_id=expert_id)
        except Exception as e:  # noqa: BLE001 -- observation only: its policy lets a non-OSError propagate
            _reraise_option_basis_refusal(e)        # a run-ending refusal still ends the run; only a read error is unreadable
            return self._clamp_unreadable(expert_id, f"the account's actual balance is unreadable: "
                                                     f"{type(e).__name__}: {e}")
        try:
            reserved = overalloc_reserved_by_others(self.account, exclude_expert_id=expert_id,
                                                    equity_base=equity_base)
        except CapitalUnmeasurable as e:
            return self._clamp_unreadable(expert_id, f"another member's reserve is unmeasurable: {e}")
        if cash is not None and cash < own_room:
            reason = "shared cash / buying power" + (" and other members' reserve" if reserved > 0 else "")
        elif reserved > 0 and cash is not None and cash - reserved < own_room:
            reason = "other members' reserve"
        else:
            reason = "account margin ceiling"
        return {"own_room": own_room, "available": b.available, "cash": cash, "reserved_by_others": reserved,
                "reason": reason}

    @staticmethod
    def _clamp_unreadable(expert_id: int, why: str) -> Dict[str, Any]:
        logger.error(f"[daily_engine] multi-expert: member {expert_id}'s capital clamp is unreadable: {why}")
        return {"reason": "unreadable", "detail": why}

    def _observed_clamp(self, expert: Any, expert_id: int, as_of: datetime, stage: str, *,
                        equity_base: bool = False) -> Optional[Dict[str, Any]]:
        """``_capital_clamp`` for one decision point: an unreadable clamp is RECORDED (``clamp_unreadable``, with the
        stage) and nothing is attributed to it (None); otherwise the clamp, or None when the account cuts nothing."""
        clamp = self._capital_clamp(expert, expert_id, equity_base=equity_base)
        if clamp is not None and clamp["reason"] == "unreadable":
            self._note_conflict(as_of, "clamp_unreadable", expert_id, stage=stage, **clamp)
            return None
        return clamp

    def _note_sizing_cuts(self, expert_id: int, candidates: List[Any], funded: List[Any], as_of: datetime) -> None:
        """>1 member, after the RM sized the member's candidates: when the account cuts the member's room, size the
        SAME candidates again from the member's OWN room (the live RM unchanged, its balance read with the account's
        clamps lifted -- ``_own_room``) and log each one the account cut: ``entry_clamped`` (funded below what it
        wanted) or ``entry_refused`` (nothing, where its own room would have funded it). A candidate its own room
        would not fund either is the member's own rules, never a conflict. The second sizing is on fresh transient
        candidates and changes nothing; it runs only while a clamp is in force."""
        from ba2_common.core.failure_modes import must_measure
        from ba2_common.core.instance_resolver import get_instance_resolver
        from ba2_common.core.TradeRiskManagement import TradeRiskManagement
        expert = get_instance_resolver().get_expert_instance(expert_id)    # the object the RM sized with
        clamp = self._observed_clamp(expert, expert_id, as_of, "sizing")
        if clamp is None:
            return
        rm = TradeRiskManagement(indicator_provider=self._indicator_provider, as_of=as_of)
        fresh = [(self._entry_candidate(ev, rec), rec) for _c, ev, _sym, rec in candidates]
        with _own_room(expert):
            # the RM returns FUNDED candidates only, each with its quantity set (size_candidate_orders)
            wanted = {c.symbol: must_measure(c.quantity, f"own-room sized {c.symbol} quantity")
                      for c in rm.size_candidate_orders(expert_id, fresh)}
        got = {c.symbol: must_measure(c.quantity, f"funded {c.symbol} quantity") for c in funded}
        for _c, _ev, sym, _rec in candidates:
            want, have = wanted.get(sym, 0.0), got.get(sym, 0.0)
            if have < want - 1e-9:
                self._note_conflict(as_of, "entry_clamped" if have > 0 else "entry_refused", expert_id, symbol=sym,
                                    quantity=have, wanted=want, stage="sizing", **clamp)

    def _note_gate_refusal(self, expert: Any, expert_id: int, symbol: str, as_of: datetime,
                           equity_check: Callable[[], Any]) -> None:
        """>1 member, the minimum-equity gate refused an entry: ``entry_refused`` when the account cut the member's
        room AND the SAME gate passes on its own room; a member whose own room is below the gate refused it itself."""
        clamp = self._observed_clamp(expert, expert_id, as_of, "equity_gate")
        if clamp is None:
            return
        with _own_room(expert):
            ok_own, _why = equity_check()
        if ok_own:
            self._note_conflict(as_of, "entry_refused", expert_id, symbol=symbol, quantity=0.0, stage="equity_gate",
                                **clamp)

    #: Message fragments of the option action's CAPITAL refusals (``TradeActions._fit_debit_to_capital`` and
    #: ``_reserve_refusal``), the only option refusals the account's clamp can cause.
    _OPTION_CAPITAL_REFUSALS = ("Insufficient option capital", "exceeds the expert's capital headroom")

    def _note_option_entry(self, as_of: datetime, expert_id: int, symbol: str, results: List[Dict[str, Any]],
                           placed: bool, clamp: Dict[str, Any]) -> None:
        """>1 member, an option entry while the account cut the member's room. The option action sizes itself from
        its capital headroom (the clamped figure) and says when that headroom CUT its size
        (``data["capital_headroom_cut"]``) or refused it for capital (``_OPTION_CAPITAL_REFUSALS``): only those are
        logged, carrying the action's own note. It does not report whether its own room alone would also have cut it
        (the entry cannot be sized twice: it submits), so an option record means "cut while the account clamped"."""
        if placed:
            cut = next(((r.get("data") or {})["capital_headroom_cut"] for r in results
                        if r.get("success") and "capital_headroom_cut" in (r.get("data") or {})), None)
            if cut is not None:
                self._note_conflict(as_of, "entry_clamped", expert_id, symbol=symbol, stage="option",
                                    action_note=cut, **clamp)
            return
        refusal = next((str(r.get("message")) for r in results if not r.get("success")
                        and any(f in str(r.get("message")) for f in self._OPTION_CAPITAL_REFUSALS)), None)
        if refusal is not None:
            self._note_conflict(as_of, "entry_refused", expert_id, symbol=symbol, quantity=0.0, stage="option",
                                action_note=refusal, **clamp)

    def _drain_fill_cuts(self, as_of_dt: datetime) -> None:
        """>1 member: the entry fills the account's cash-secured guards cut on this bar (``BacktestAccount.fill_cuts``)
        as conflicts. A BYPASS member's (FactorRanker sizes its rebalance off its slice of equity, so the shared cash
        can only bind at the fill) is ``rebalance_under_clamp``; any other member's is ``fill_clamped``."""
        cuts = self.account.fill_cuts
        if not cuts:
            return
        bypass = {eid for e, eid, _s, _r in self.experts if getattr(e, "bypasses_classic_rm", False)}
        for c in cuts:
            txn = get_instance(Transaction, c["transaction_id"]) if c["transaction_id"] else None
            iid = txn.expert_id if txn is not None else None
            unowned: Dict[str, Any] = {}
            if iid is None or iid not in self._members:
                # Labelled, never a silent ``member: None``: the cut is real, no member can be charged with it.
                why = (f"order {c['order_id']} has no transaction" if txn is None
                       else f"transaction {txn.id} belongs to no member (expert_id {iid})")
                logger.warning(f"[daily_engine] multi-expert: an unattributable fill cut at {as_of_dt}: {why}: {c}")
                unowned = {"member": "(unattributed)", "unattributed": why}
            self._note_conflict(as_of_dt, "rebalance_under_clamp" if iid in bypass else "fill_clamped", iid,
                                reason="shared cash at the fill", **c, **unowned)
        cuts.clear()

    def _sample_member_capital(self) -> None:
        """Each member's capital in use at the session close: the SAME used-balance function live sizing reads
        (WAITING/OPENED/CLOSING transactions), unadjusted for losses."""
        from ba2_common.core.interfaces.MarketExpertInterface import (capital_transactions,
                                                                      used_balance_for_transactions)
        for iid in self._members:
            self.capital_samples[iid].append(
                used_balance_for_transactions(self.account, capital_transactions(iid), loss_adjusted=False))

    def _note_conflict(self, as_of_dt: datetime, kind: str, instance_id: Optional[int], **detail) -> None:
        """Append one entry to the run's conflict log (a >1-member run)."""
        m = self._members.get(instance_id) if instance_id is not None else None
        self.conflicts.append({"at": as_of_dt.isoformat(), "kind": kind, "instance_id": instance_id,
                               "member": m.label if m else None, **detail})

    def _apply_option_expiry(self, as_of: datetime) -> bool:
        """Resolve every held option position that has reached its expiry.

        Returns True when at least one position/combo actually settled (synthetic
        orders/transactions were written) — ``_fills_and_settlements`` feeds this into
        the transaction-roll change signal (review 2026-08-30 F8).

        For each held option whose ``expiry <= as_of.date()`` the engine reads the
        underlying's close OF THE EXPIRY DATE (``_expiry_close``), converted into the basis
        the lot was traded in (``BacktestAccount.lot_basis_price``, Task 1a); defined-risk
        combos unit-settle as a group, everything else
        settles per leg via ``BacktestAccount.settle_single_leg_expiry`` (the
        no-orphaned-stock backtest policy):

          * worthless -> close the option transaction at premium 0 (realise the entry P&L).
          * ITM long -> NEVER exercised: settled for cash at INTRINSIC from the same expiry
            close the combos use — no share position, cash credited at intrinsic.
          * ITM short -> ALWAYS physically assigned (shares at the STRIKE); the assigned
            stock is unmanaged in a backtest, so it is liquidated in full at the next
            bar's open (``process_pending_assignment_liquidations``) — unless the run sets
            ``hold_assigned_stock``, in which case the shares are HELD for the strategy's
            own rules to manage (the wheel's covered-call overlay).

        Early American assignment is NOT modelled — options resolve at expiry only.

        A missing underlying close skips the position (logged). Per-position failures are
        caught + logged so one bad expiry cannot abort the run (matching the per-bar style).
        """
        as_of_date = as_of.date() if isinstance(as_of, datetime) else as_of
        settled_any = False
        positions = self.account.get_option_positions()
        # Task 13: the lot ledger must agree with this view BEFORE it is settled (the view is
        # what expiry acts on, the ledger what the mark/margin/cover read). Loud on mismatch;
        # never repaired here. Reuses the view just read -- no extra query.
        if hasattr(self.account, "check_option_ledger"):
            self.account.check_option_ledger(positions, context=f"expiry pass {as_of_date}")

        # DEFINED-RISK multi-leg combos (butterfly / verticals / iron condor) must settle as a
        # UNIT — leg-by-leg share assignment does NOT preserve the combo's bounded payoff and
        # blows equity past defined risk (the -473%/-171% O_BF blow-up). Group the EXPIRING legs
        # by their transaction and settle each defined-risk combo once via the net-payoff path;
        # everything else (single-leg + undefined-risk legs) keeps the per-leg share path below.
        combo_groups: Dict[Any, list] = {}
        per_leg: list = []
        for pos in positions:
            if pos.expiry is None or pos.expiry > as_of_date:
                continue
            strat = None
            try:
                strat = self.account.defined_risk_combo_strategy(pos)
            except Exception:  # noqa: BLE001 — classification failure -> fall back to per-leg
                strat = None
            if strat is not None:
                txn = self.account._option_transaction_for_contract(pos.contract_symbol)
                key = getattr(txn, "id", None)
                if key is not None:
                    combo_groups.setdefault(key, []).append(pos)
                    continue
            per_leg.append(pos)

        # Unit-settle each defined-risk combo once.
        for legs in combo_groups.values():
            try:
                dated = self._expiry_close(legs[0].underlying, legs[0].expiry, as_of_date)
                if dated is None:
                    self._log(
                        f"option expiry: no underlying close for {legs[0].underlying} "
                        f"(combo {legs[0].contract_symbol}) @ {as_of_date} — skipped"
                    )
                    continue
                # The strikes are AS TRADED; the close is split-adjusted (plan Part E2) -- and
                # converted into the basis each leg was TRADED in (Task 1a), which for one
                # combo must be a single basis: its legs fill together, all-or-none.
                spots = {float(self.account.lot_basis_price(
                    leg.contract_symbol, leg.underlying, dated[0], dated[1])) for leg in legs}
                if len(spots) != 1:
                    from ba2_common.core.split_basis import SplitBasisRefused
                    raise SplitBasisRefused(
                        f"defined-risk combo {[leg.contract_symbol for leg in legs]} on "
                        f"{legs[0].underlying} holds legs in different share bases (expiry "
                        f"spots {sorted(spots)}): one net payoff cannot be stated for it")
                spot = spots.pop()
                if self.account.settle_defined_risk_combo_expiry(legs, float(spot)):
                    settled_any = True
            except Exception as e:  # noqa: BLE001 — one bad expiry must not abort the run
                _reraise_option_basis_refusal(e)
                self._log(f"combo option expiry failed @ {as_of_date}: {e}")

        for pos in per_leg:
            try:
                dated = self._expiry_close(pos.underlying, pos.expiry, as_of_date)
                if dated is None:
                    self._log(
                        f"option expiry: no underlying close for {pos.underlying} "
                        f"({pos.contract_symbol}) @ {as_of_date} — skipped"
                    )
                    continue
                # The account applies the no-orphaned-stock backtest policy (long ITM ->
                # sell-to-close, never exercise / short ITM -> physical assignment with the
                # stock liquidated at the next bar's open) — see
                # BacktestAccount.settle_single_leg_expiry. The spot is AS TRADED in the
                # basis the lot was traded in (Task 1a), not the settlement bar's.
                spot = self.account.lot_basis_price(
                    pos.contract_symbol, pos.underlying, dated[0], dated[1])
                if self.account.settle_single_leg_expiry(pos, float(spot)):
                    settled_any = True
            except Exception as e:  # noqa: BLE001 — one bad expiry must not abort the run
                _reraise_option_basis_refusal(e)
                self._log(
                    f"option expiry failed for {pos.contract_symbol} @ {as_of_date}: {e}"
                )
        return settled_any

    def _expiry_close(self, underlying: str, expiry, as_of_date):
        """``(adjusted close, its date)`` the expiry of ``expiry`` settles against, or None.

        The EXPIRY DATE's close (Task 1a), not the settlement bar's: the engine can reach an
        expiry on a later bar (an expiry on a day the underlying has no bar), and the payoff
        is fixed by the market at expiry. On the expiry bar itself this is the bar's own close
        -- the read this pass always made -- forward-filled when the underlying has no bar on
        it; for an expiry already past, the last close ON OR BEFORE the expiry date. Never a
        close after the clock: on an intraday clock the expiry day's later bars are future."""
        if expiry is None or expiry >= as_of_date:
            close = self.price.close_at(underlying)
            if close is not None:
                return close, as_of_date
            return self.price.close_asof_dated(underlying)
        return self.price.close_asof_dated(underlying, datetime.combine(expiry, dtime.max))

    def _update_option_breakers(self) -> None:
        """Transition every ``classic_options`` sleeve's drawdown breaker for this bar.

        ONE line of real work per sleeve, and it is a call into the SHARED
        ``OptionRiskManagement.update_sleeve_breaker`` -- the function the live exit pass
        calls. The engine deliberately owns no breaker arithmetic of its own: a backtest-only
        copy of the transition is precisely the divergence this wiring exists to remove, and
        ``test_the_backtest_engine_carries_no_option_risk_manager_of_its_own`` fails if one
        appears here.

        Never aborts the run. A sleeve whose equity cannot be read leaves the breaker BLIND
        (``update_breaker`` says so and refuses to report a drawdown it did not measure), and
        an unexpected failure is logged and the bar continues -- a bookkeeping fault must not
        invalidate a trial that has already traded.
        """
        for expert, expert_id in self._option_sleeves:
            try:
                update_sleeve_breaker(expert=expert, account=self.account,
                                      expert_instance_id=expert_id)
            except Exception as e:  # noqa: BLE001 — see the docstring
                _reraise_option_basis_refusal(e)
                self._log(f"option breaker update failed for expert {expert_id}: {e}")

    def _size_and_submit(self, expert_id: int, indicator_provider: Any,
                         as_of_dt: Optional[datetime] = None) -> None:
        """Classic RM sizes the PENDING orders, then submit each sized order to the sim.

        This is the live ``process_expert_recommendations_after_analysis`` tail (lines
        ~1167-1190): ``TradeRiskManagement.review_and_prioritize_pending_orders`` sets each
        order's quantity (via ``compute_risk_based_quantity`` / ``get_latest_atr`` using the
        injected indicator provider), then ``account.submit_order(order)`` sends the sized
        ones. ATR injection is the exact Phase-0 seam: ``TradeRiskManagement(indicator_provider=...)``.

        ``as_of_dt`` is the SIMULATED bar clock, passed as ``TradeRiskManagement(as_of=...)`` so
        any ATR fetch is as-of this bar (not wall-clock now()) — required for an offline/cache-
        backed indicator_provider to resolve the correct historical ATR row, not today's.
        """
        from ba2_common.core.TradeRiskManagement import TradeRiskManagement

        rm = TradeRiskManagement(indicator_provider=indicator_provider, as_of=as_of_dt)
        try:
            updated_orders = rm.review_and_prioritize_pending_orders(expert_id)
        except Exception as e:  # noqa: BLE001 — RM failure for one expert must not kill the run
            _reraise_option_basis_refusal(e)
            self._log(f"risk manager failed for expert {expert_id}: {e}")
            return

        for order in updated_orders:
            if order.quantity and order.quantity > 0:
                # The try decides "refused or not, and why"; the compensation runs ONCE, after it
                # (see _size_and_submit_candidates).
                refused: Optional[str] = None
                try:
                    # Effective protective stop: shared TIGHTER-WINS reconciliation of the RULESET
                    # entry-bracket SL (on the transaction) vs the RM SAFEGUARD (order.stop_price,
                    # what the position was SIZED off). See position_sizing.reconcile_protective_stop.
                    from ba2_common.core.position_sizing import reconcile_protective_stop
                    txn = get_instance(Transaction, order.transaction_id) if order.transaction_id else None
                    # Captured ONCE: the reconcile and the max-loss record read the same value,
                    # whatever submit_order does to the order in between.
                    safeguard = order.stop_price or None
                    sl_price = reconcile_protective_stop(
                        ruleset_sl=(txn.stop_loss if txn else None),
                        safeguard_sl=safeguard,
                        is_long=(order.side == OrderDirection.BUY))
                    stamp_safeguard_anchor(
                        order, (txn.stop_loss if txn else None), safeguard, sl_price,
                        lambda: self.account.get_instrument_current_price(order.symbol))
                    submitted = self.account.submit_order(order, sl_price=sl_price)
                    # Additive metadata: the stop the size was keyed off, written once as the
                    # transaction's max-loss stop (never raises; see record_max_loss_stop).
                    if submitted:
                        record_max_loss_stop(order, safeguard)
                        # a ruleset without TP/SL has no transaction until the submit created it
                        stamp_safeguard_anchor(
                            order, (txn.stop_loss if txn else None), safeguard, sl_price,
                            lambda: self.account.get_instrument_current_price(order.symbol))
                    else:
                        refused = f"the sized order {order.id} submit returned nothing"
                except Exception as e:  # noqa: BLE001
                    _reraise_option_basis_refusal(e)
                    self._log(f"submit_order failed for order {order.id}: {e}")
                    refused = f"submit raised for order {order.id}: {e}"
                if refused is not None:
                    # The RM pass sized a PERSISTED order: refused, it must not stay PENDING and
                    # fillable (same ending as the candidate path and as live). Outside the try: a
                    # compensation that raises stops the run instead of being read as a refusal.
                    self._fail_refused_entry(order, refused, as_of_dt)

    def _size_and_submit_candidates(self, expert_id: int, candidates: List[Any],
                                    as_of: datetime) -> bool:
        """Temp-order-list entry flow: size the bar's TRANSIENT equity candidates in ONE in-memory
        RM pass, then persist + submit ONLY the funded ones — no qty=0 DB churn, no unfunded deletes.

        ``candidates`` is a list of ``(candidate_order, evaluator, symbol, recommendation)``. The
        RM (``size_candidate_orders``) sets ``candidate.quantity`` (+ ``candidate.stop_price`` for
        risk_atr sizing) on the funded transient orders. For each funded symbol we then run the SAME
        ``evaluator.execute()`` that the DB path used (persisting the real order + transaction + TP/SL
        legs), stamp the pre-computed funded quantity + tighter-wins protective stop onto the persisted
        order, and submit. Unfunded candidates are dropped by the RM and never touch the DB.

        Returns True iff at least one order was funded, persisted and submitted.
        """
        from ba2_common.core.TradeRiskManagement import TradeRiskManagement

        by_symbol = {c[2]: c for c in candidates}
        rm = TradeRiskManagement(indicator_provider=self._indicator_provider, as_of=as_of)
        try:
            funded = rm.size_candidate_orders(expert_id, [(c[0], c[3]) for c in candidates])
        except Exception as e:  # noqa: BLE001 — RM failure for one expert must not kill the run
            _reraise_option_basis_refusal(e)
            self._log(f"candidate risk manager failed for expert {expert_id}: {e}")
            return False
        if self._members is not None:
            # >1 member: each candidate the account sized BELOW what the member's own room would have given it.
            self._note_sizing_cuts(expert_id, candidates, funded, as_of)

        created_any = False
        for cand in funded:
            entry = by_symbol.get(cand.symbol)
            if entry is None or not (cand.quantity and cand.quantity > 0):
                continue
            _cand, evaluator, symbol, _rec = entry
            # Per iteration, BEFORE the try: the compensation below acts on `order`, and a name left
            # bound by the previous symbol would cancel the wrong entry (same rule as the live loop).
            # The try decides only "refused or not, and why"; the compensation runs ONCE, after it,
            # so a compensation that itself raises propagates (a run that cannot cancel a refused
            # order must stop) instead of being caught here and attempted a second time.
            order = None
            refused: Optional[str] = None
            try:
                # Persist the real order + transaction + TP/SL bracket (execute is byte-identical to
                # the old flow; we just call it ONLY for funded symbols now).
                results = evaluator.execute(submit_to_broker=False)
                order_id = next((r["data"]["order_id"] for r in results
                                 if r.get("success") and (r.get("data") or {}).get("order_id")), None)
                if not order_id:
                    continue
                order = get_instance(TradingOrder, order_id)
                if order is None:
                    continue
                order.quantity = cand.quantity  # the RM-sized quantity computed on the candidate
                # Shared TIGHTER-WINS reconciliation: RM safeguard (cand.stop_price, what the size
                # was keyed off) vs the ruleset entry-bracket SL (on the transaction).
                from ba2_common.core.position_sizing import reconcile_protective_stop
                txn = get_instance(Transaction, order.transaction_id) if order.transaction_id else None
                # Captured ONCE, as at the other submit tail.
                safeguard = cand.stop_price or None
                sl_price = reconcile_protective_stop(
                    ruleset_sl=(txn.stop_loss if txn else None),
                    safeguard_sl=safeguard,
                    is_long=(order.side == OrderDirection.BUY))
                stamp_safeguard_anchor(
                    order, (txn.stop_loss if txn else None), safeguard, sl_price,
                    lambda: self.account.get_instrument_current_price(order.symbol))
                submitted = self.account.submit_order(order, sl_price=sl_price)
                # Additive metadata: the stop the size was keyed off (the RM safeguard), written
                # once as the transaction's max-loss stop. Same shared helper as the live funded
                # loop; it never raises.
                if submitted:
                    created_any = True
                    record_max_loss_stop(order, safeguard)
                    stamp_safeguard_anchor(          # the transaction may only exist since the submit
                        order, (txn.stop_loss if txn else None), safeguard, sl_price,
                        lambda: self.account.get_instrument_current_price(order.symbol))
                else:
                    refused = f"the funded entry submit for {symbol} returned nothing"
            except Exception as e:  # noqa: BLE001
                _reraise_option_basis_refusal(e)
                self._log(f"funded submit failed for {symbol} @ {as_of:%Y-%m-%d}: {e}")
                refused = f"submit raised for {symbol}: {e}"
            # `order` is None when execute() itself failed: nothing persisted, nothing to cancel.
            if refused is not None and order is not None:
                self._fail_refused_entry(order, refused, as_of)
        return created_any

    def _fail_refused_entry(self, order: Any, reason: str, as_of: Optional[datetime]) -> None:
        """End a funded entry the account refused (or that never reached the simulated broker)
        exactly as live does: ``trade_cycle.fail_unsent_entry``, the body of live
        ``TradeManager._fail_unsent_entry`` -- the order is CANCELED (never left PENDING, so the fill
        engine can never fill it), its WAITING_TRIGGER legs cancelled, a WAITING transaction FAILED.

        Before 2026-11-17 the engine only logged the refusal. The order stayed PENDING: in the
        in-memory trade store it was the stored object, carried its sized quantity and was FILLED on
        the next bar; on SQLite the stored row was still at quantity 0 and was "filled" as a
        zero-share trade whose transaction then sat in CLOSING forever. Loud on purpose: the engine
        log (``_log`` reaches a pool worker, where logging is disabled) and the shared helper's own
        warning both name the order."""
        from ba2_common.core.trade_cycle import fail_unsent_entry

        when = f" @ {as_of:%Y-%m-%d %H:%M}" if as_of is not None else ""
        compensated = fail_unsent_entry(order, reason)
        line = (f"REFUSED entry {order.symbol} (order {getattr(order, 'id', None)}, qty "
                f"{order.quantity}){when} "
                + ("CANCELLED, as live" if compensated
                   else "could NOT be cancelled (see the preceding error)")
                + f": {reason}")
        self._log(line if compensated else f"!! {line}")
        # Published in results["refused_entries"] (run_daily_backtest; absent when there were
        # none). A GA pool child drops every stdlib log line (_worker_init), so the FIRST refusal of
        # a run also goes to the worker's own log file; the rest are counted in the results.
        if not self.refused_entries:
            from app.services.backtest.price_source import _worker_log
            _worker_log(f"[daily_engine] {line} (further refusals of this run are counted in "
                        f"results['refused_entries'])")
        self.refused_entries.append({
            "symbol": order.symbol, "order_id": getattr(order, "id", None),
            "quantity": order.quantity, "at": as_of.isoformat() if as_of is not None else None,
            "cancelled": bool(compensated), "reason": reason})

    # -- helpers ------------------------------------------------------------
    def _provider_bundle(self) -> Any:
        """The as_of-aware ProviderBundle fed to each expert's ``_gather``.

        Reuses Phase-1's ``LiveProviderBundle`` over the host's ba2_providers registry
        (resolved via the same ``TradeConditions`` provider resolver wired in Task 1). The
        providers are as_of-aware (the engine threads ``as_of`` into ``analyze_as_of``), so
        the bundle is constructed once and shared across bars.
        """
        bundle = getattr(self, "_bundle_cache", None)
        if bundle is None:
            from ba2_common.core.TradeConditions import _get_provider

            bundle = _BacktestProviderBundle(
                lambda category, name, **kw: _get_provider(category, name, **kw),
                self.price,
                _estimates_source_mod.resolve_job_estimates_source(self.config),   # the run's explicit estimates source; no default
            )
            self._bundle_cache = bundle
        return bundle

    def _bust_price_cache(self) -> None:
        """Pop the per-account entry from the inherited wall-clock price cache.

        Belt-and-braces with ``BacktestAccount.get_instrument_current_price`` (which already
        bypasses the cache): any inherited caller that still routes through the cached path
        gets a fresh as-of price every bar instead of a stale virtual-day-N value.
        """
        cache = getattr(type(self.account), "_GLOBAL_PRICE_CACHE", None)
        if isinstance(cache, dict):
            cache.pop(self.account.id, None)

    def _build_minimal_results(self) -> Dict[str, Any]:
        """Task-4 results payload: the equity history + filled trades from the account.

        Task 5's ``build_results`` produces the full Backtest metric blob from the SAME
        account; this minimal dict keeps the engine independently testable and gives the
        handler a consistent return shape until Task 5 lands.
        """
        return {
            "equity_history": self.account.get_balance_history(),
            "trades": self.account.get_filled_trades(),
            "final_equity": self.account.equity(close_mark=True),
            "initial_capital": float(self.account._cfg["starting_cash"]),
            # RECORDED, NOT SCORED -- see ``_record_uncovered_assigned``.
            "uncovered_assigned_bars": self._uncovered_assigned_metric(),
            # RECORDED, NOT SCORED: bypass adds refused under the per-symbol max-loss rule.
            "refused_adds": self._refused_adds,
        }
        # NOTE: the market-condition block is NOT emitted here. ``run_daily_backtest`` discards
        # this payload and builds the persisted one from the account, so a copy here would be a
        # second, always-unread encoding of the same counters -- and one that could not carry
        # the entry-state binding, which needs the finished trade list. The single writer is
        # ``market_condition_bt.apply_market_condition_block``; the record itself is reachable
        # as ``engine._mc`` for an engine-level test.

    @staticmethod
    def _log(msg: str) -> None:
        logger.warning(f"[daily_engine] {msg}")
