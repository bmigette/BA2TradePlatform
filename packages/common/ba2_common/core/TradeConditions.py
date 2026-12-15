"""
TradeConditions - Core component for evaluating trading conditions

This module provides base classes and implementations for evaluating various trading conditions
that can be used in rulesets and automated trading decisions.
"""

from abc import ABC, abstractmethod
from typing import List, Optional, Any, Dict, Callable, Type
from datetime import date, datetime, time as _time, timezone, timedelta
import operator
import numpy as np
import threading
from collections import OrderedDict

from ba2_common.core.interfaces import AccountInterface
from ba2_common.core.models import TradingOrder, ExpertRecommendation
from ba2_common.core.types import OrderRecommendation, ExpertEventType, RiskLevel, TimeHorizon
from ba2_common.core.db import get_db
from ba2_common.core.rsi import wilder_rsi
from ba2_common.logger import logger
from sqlmodel import select
from ba2_common.core.failure_modes import absorb_if_benign
from ba2_common.core.replay import replay_now
from ba2_common.core.replay.context import current_capture
from ba2_common.core import benchmark_regime as _br
# The established vocabulary for "the broker's position fetch FAILED" — reused rather
# than re-invented so the engine, the live service, the UI and the conditions all raise
# and catch the same class. See its docstring for the 2026-07-03 incident.
from ba2_common.core.portfolio_allocation import PositionFetchFailed
# The earnings-event STAMP CONTRACT (design 2026-08-31 leaps-grid S9): the key paths the
# ranking expert writes and the two O_ERN timing conditions below read back. Shared with
# TradeActions, which stamps the event date onto the entry order at submit.
from ba2_common.core.knowability import EARNINGS_ANNOUNCE_HORIZON_DAYS
from ba2_common.core.earnings_stamp import (
    order_event_date,
    stamped_days_to_earnings,
)
# The style-group member tag (plan 2026-09-25 option-stage2-build): stamped on the entry order
# row by TradeActions, read back by EntryTagCondition below.
from ba2_common.core.entry_tag import order_entry_tag, validate_entry_tag_comparison
# Market-condition entry gates (design 2026-09-15 option-market-condition-genes): the profile
# registry the condition classes are GENERATED from, and the evaluation-scoped context type.
from ba2_common.core.market_conditions import (
    PROFILES as _MC_PROFILES,
    STATUS_MISSING_SESSION as _MC_STATUS_MISSING_SESSION,
    STATUS_NO_CONTEXT as _MC_STATUS_NO_CONTEXT,
    STATUS_VALID as _MC_STATUS_VALID,
    field_codes as _mc_field_codes,
    field_spec as _mc_field_spec,
    OPERATORS_BY_KIND as _mc_operators_by_kind,
)
from ba2_common.core.market_condition_context import MarketConditionContext


# --- Provider-injection seam -------------------------------------------------
# ba2_common must NOT import ba2_providers (or fmpsdk). The few conditions that
# need market data resolve a provider through a host-injected resolver. The live
# platform / backtest calls set_provider_resolver(get_provider) at startup; until
# then any data-driven condition raises a loud, explicit error rather than
# silently importing a provider package.
_provider_resolver = None

#: Returned by ``TradeCondition._simulated_as_of_date`` when the account ADVERTISES a
#: simulated clock (``_as_of_date``) that could not be read. Deliberately distinct from
#: ``None``, which means "live — there is no simulated clock and the wall clock is correct".
#: Collapsing the two would let a broken backtest clock silently degrade into wall-clock
#: reads, which is the lookahead this sentinel exists to prevent.
AS_OF_UNAVAILABLE = object()


def set_provider_resolver(fn):
    """Inject the provider resolver used by data-driven conditions.

    fn(category: str, name: str, **kwargs) -> provider instance, matching the
    ba2_providers.get_provider signature. Injected by the host app at startup.
    """
    global _provider_resolver
    _provider_resolver = fn


def get_provider_resolver():
    """Return the injected provider resolver (or None if not configured)."""
    return _provider_resolver


# --- Market-condition context seam --------------------------------------------
# The market-condition gates need an evaluation-scoped MarketConditionContext (decision time,
# session, reader, ...). Neither create_condition nor TradeActionEvaluator threads anything but
# ``account``, so -- exactly like the provider seam above -- the host installs a resolver:
#   fn(account, instrument_name, expert_recommendation) -> Optional[MarketConditionContext]
# It is called LAZILY, only from MarketConditionCompare.evaluate(): a ruleset with no market
# leaves never reaches it, so the gates being off costs no clock or market-data read. With no
# resolver (or a resolver returning None) the gate is UNKNOWN (status ``no_context``) and never
# passes -- there is deliberately no fallback to an end-of-day helper.
_market_condition_context_resolver: Optional[Callable[..., Optional[MarketConditionContext]]] = None

#: Reason recorded when no context could be resolved for a market-condition gate.
NO_MARKET_CONDITION_CONTEXT_REASON = "market-condition profile not wired for this process"


def set_market_condition_context_resolver(fn) -> None:
    """Install (or, with None, remove) the market-condition context resolver.

    fn(account, instrument_name, expert_recommendation) -> Optional[MarketConditionContext].
    Injected by the backtest / live host; the previous resolver is replaced.
    """
    global _market_condition_context_resolver
    _market_condition_context_resolver = fn


def get_market_condition_context_resolver():
    """Return the installed market-condition context resolver (or None)."""
    return _market_condition_context_resolver


#: Every entry into :func:`resolve_market_condition_context` in this process, installed resolver
#: or not. THE NO-IMPACT EVIDENCE (plan Task 9): a run with the profile off must not merely
#: produce the same numbers, it must never reach this code at all -- identical results with the
#: gates quietly evaluating would be a much worse outcome than a diff. ``tools/backtest_parity.py``
#: prints it per child, so "the resolver was never called" is a measurement rather than a belief.
_market_condition_resolver_calls = 0


def market_condition_resolver_calls() -> int:
    """How many market-condition leaf evaluations asked for a context in this process.

    KEPT DELIBERATELY, not a debug leftover. The increment is one CPython integer add on a
    module global -- tens of nanoseconds against the ~0.9 us an evaluated gate costs, and ZERO
    on a profile-less run, which never reaches this function at all. In exchange, "the gates
    were never reached" is a number a parity child prints rather than an inference from the
    absence of a warning. Removing it would save nothing measurable and cost the only direct
    evidence for the no-impact claim.
    """
    return _market_condition_resolver_calls


def reset_market_condition_resolver_calls() -> None:
    """Zero the counter (test isolation; a benchmark's warm-up phase)."""
    global _market_condition_resolver_calls
    _market_condition_resolver_calls = 0


def resolve_market_condition_context(account, instrument_name: str,
                                     expert_recommendation) -> Optional[MarketConditionContext]:
    """Resolve the context for one evaluation; None when no resolver is installed or the
    resolver has no context for it. A resolver returning anything else is a wiring defect and
    raises (it must never be mistaken for a usable context)."""
    global _market_condition_resolver_calls
    _market_condition_resolver_calls += 1
    fn = _market_condition_context_resolver
    if fn is None:
        return None
    ctx = fn(account, instrument_name, expert_recommendation)
    if ctx is not None and not isinstance(ctx, MarketConditionContext):
        raise TypeError(
            f"market-condition context resolver returned {type(ctx).__name__}, "
            f"expected MarketConditionContext or None")
    return ctx



# ---------------------------------------------------------------------------------------------
# Per-process memo of measurements that depend ONLY on finished daily history
# ---------------------------------------------------------------------------------------------
#: ``(id(provider), symbol, measurement, lookback_days, session)`` -> the computed number, or ``None``
#: (the UNKNOWN outcome). ``session`` is the clamped fetch end ``_as_of_fetch_end()`` returns (the
#: simulated bar's day in a backtest), so a later session can never serve an earlier decision or
#: vice versa. LIVE, where that is None by design, is never memoised (see ``_finished_measure``). Only the history part is memoised: the CURRENT price is read fresh on every
#: evaluation, never cached. Bounded LRU; the backtest engine clears it between runs (next to
#: ``reset_benchmark_regime``). The code path is identical live and in a backtest.
_FINISHED_MEASURE_MEMO: "OrderedDict" = OrderedDict()
_FINISHED_MEASURE_MEMO_MAX = 8192
_FINISHED_MEASURE_MEMO_LOCK = threading.Lock()
FINISHED_MEASURE_STATS = {"evaluations": 0, "computations": 0}
#: Test/diagnostic switch: False bypasses the memo entirely (the uncached path).
FINISHED_MEASURE_MEMO_ENABLED = True


def reset_finished_measure_memo() -> None:
    """Clear the memo and counters. Call between runs so one trial cannot inherit another's values."""
    with _FINISHED_MEASURE_MEMO_LOCK:
        _FINISHED_MEASURE_MEMO.clear()
        FINISHED_MEASURE_STATS["evaluations"] = 0
        FINISHED_MEASURE_STATS["computations"] = 0


def _wall_today() -> date:
    """The live "today" of a condition, read through the evaluation-clock seam.

    No capture context (production, an unrecorded pass): exactly ``date.today()``. Under capture
    the instant is a ``replay_now()`` read (recorded in order; the recorded read in replay) and the
    date is its LOCAL calendar day -- the same day ``date.today()`` names, so recording changes no
    decision. UNDER REPLAY the day is the calendar day of the recorded instant in the RECORDING
    host's timezone (``branch_flags["host_timezone"]`` of the pass), not the replaying host's: the
    same recording must name the same day on any machine. A replay record without a timezone is a
    loud ``ReplayMiss``.
    """
    context = current_capture()
    if context is None:
        return date.today()
    if context.is_replay:
        from ba2_common.core.replay.clock import wall_today_in_recorded_timezone
        return wall_today_in_recorded_timezone(replay_now())
    return replay_now().astimezone().date()


def _is_missing(value) -> bool:
    """True for None and for NaN, without importing pandas/numpy into ba2_common.

    ``x != x`` is the NaN identity and holds for float('nan'), numpy scalars and pandas NA
    alike. Written out because ``if not value`` would also swallow a legitimate 0 -- and a
    zero VOLUME is a real measurement (the name did not trade), which the callers must be able
    to tell apart from a missing one.
    """
    if value is None:
        return True
    try:
        return bool(value != value)
    except Exception:  # noqa: BLE001 - an exotic type that cannot be compared is not a number
        return True


def _get_provider(category, name, **kwargs):
    """Resolve a provider via the injected resolver; raise if not configured."""
    if _provider_resolver is None:
        raise RuntimeError(
            "TradeConditions provider resolver not configured. The host app must "
            "call ba2_common.core.TradeConditions.set_provider_resolver(get_provider) "
            "at startup before evaluating data-driven conditions."
        )
    return _provider_resolver(category, name, **kwargs)


#: Host seam: ``fn(account_id) -> OHLCV provider`` of the HISTORY a LIVE account's rule conditions read (the
#: account's ``ohlcv_history_source``; live wires ``account_history.history_provider_for_account``). Unwired (the
#: test platform, a replay, the packages alone) a condition asks the provider resolver for ``LIVE_OHLCV_PROVIDER``,
#: and a backtest's resolver returns the run's own history whatever name is asked.
_account_history_provider_resolver: Optional[Callable[[int], Any]] = None


def set_account_history_provider_resolver(fn: Optional[Callable[[int], Any]]) -> None:
    global _account_history_provider_resolver
    _account_history_provider_resolver = fn


def get_account_history_provider_resolver() -> Optional[Callable[[int], Any]]:
    return _account_history_provider_resolver


def _history_ohlcv_provider(account) -> Any:
    """The daily-history provider a rule condition reads its window from (realised volatility, relative
    volume, distance from the recent high).

    Until 2026-11-12 these sites asked for ``"yfinance"`` by name. Live that meant Yahoo's DIVIDEND-adjusted
    bars while the backtest of the same rule read the run's split-adjusted history: two price bases for one
    condition, and a refused cache top-up at every ex-dividend larger than the guard's tolerance (IBM
    2026-11-10, SCCO 2026-11-03), which failed every entry rule on the symbol. Now the ACCOUNT's history
    source answers, the same source its experts decide on. A failing resolver propagates: there is no
    fallback to another vendor's prices."""
    if _account_history_provider_resolver is not None:
        return _account_history_provider_resolver(account.id)
    from ba2_common.core.backtest_context import LIVE_OHLCV_PROVIDER
    return _get_provider("ohlcv", LIVE_OHLCV_PROVIDER)


class TradeCondition(ABC):
    """
    Base class for all trading conditions.
    
    Provides common functionality for evaluating trading conditions based on:
    - Account state
    - Instrument information  
    - Current trade recommendation
    - Existing orders
    """
    
    def __init__(self, account: AccountInterface, instrument_name: str, 
                 expert_recommendation: ExpertRecommendation, existing_order: Optional[TradingOrder] = None):
        """
        Initialize the trade condition.
        
        Args:
            account: Account interface for accessing account data
            instrument_name: Name of the instrument being evaluated
            expert_recommendation: The expert recommendation being evaluated
            existing_order: Optional existing order related to this evaluation
        """
        self.account = account
        self.instrument_name = instrument_name
        self.expert_recommendation = expert_recommendation
        self.existing_order = existing_order
        
    @abstractmethod
    def evaluate(self) -> bool:
        """
        Evaluate the condition and return True/False.
        
        Returns:
            bool: True if condition is met, False otherwise
        """
        pass
    
    @abstractmethod
    def get_description(self) -> str:
        """
        Get a human-readable description of what this condition checks.
        
        Returns:
            str: Description of the condition
        """
        pass
    
    def get_previous_recommendations(self, expert_instance_id: int, limit: int = 10) -> List[ExpertRecommendation]:
        """
        Get previous recommendations for this expert and instrument.
        
        Args:
            expert_instance_id: ID of the expert instance
            limit: Maximum number of recommendations to return
            
        Returns:
            List of previous recommendations ordered by creation date (newest first)
        """
        try:
            from ba2_common.core.trade_store import inmem_trades_active
            if inmem_trades_active():
                # BT store: ExpertRecommendation is an in-mem model (see trade_store.
                # IN_MEM_MODELS) — a raw ``select()`` bypasses it and would silently return
                # nothing (rows never touch the real :memory: SQLite table). The per-run
                # store only ever holds THIS backtest's recommendations, so an unfiltered
                # fetch-then-filter-in-Python is cheap (unlike the unbounded live table).
                from ba2_common.core.db import get_all_instances
                matches = [
                    r for r in get_all_instances(ExpertRecommendation)
                    if r.instance_id == expert_instance_id and r.symbol == self.instrument_name
                ]
                matches.sort(key=lambda r: r.created_at, reverse=True)
                return matches[:limit]

            with get_db() as session:
                statement = (
                    select(ExpertRecommendation)
                    .where(
                        ExpertRecommendation.instance_id == expert_instance_id,
                        ExpertRecommendation.symbol == self.instrument_name
                    )
                    .order_by(ExpertRecommendation.created_at.desc())
                    .limit(limit)
                )

                recommendations = session.exec(statement).all()
                return list(recommendations)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error getting previous recommendations: {e}", exc_info=True)
            return []
    
    def get_current_position(self) -> Optional[float]:
        """
        Get current position quantity for the instrument.

        ``get_positions()`` is TRI-STATE (see ``ReadOnlyAccountInterface.get_positions``):
        a list of positions, ``[]`` for a CONFIRMED flat account, and ``None`` when the
        FETCH ITSELF FAILED. This method collapses only the first two into a quantity;
        the third is raised, because "we could not find out" must never be reported with
        the same value as "we looked and there is nothing".

        It used to return ``None`` for both. During a positions outage that made
        ``has_account_position()`` False and ``HasNoPositionAccountCondition`` TRUE, so a
        live "when there is no position, BUY" ruleset opened a DUPLICATE position on top
        of one the broker was already holding. Same family as the 2026-07-03 incident, in
        the opposite direction: there an unverified book mass-CLOSED, here it BUYS.

        Returns:
            Position quantity (positive long / negative short) for this instrument, or
            ``None`` when the fetch SUCCEEDED and this instrument is simply not held.

        Raises:
            PositionFetchFailed: the position book is UNVERIFIED. Callers must decide,
                and every caller must decide NOT to act.
        """
        try:
            positions = self.account.get_positions()
        except Exception as e:
            # A transport failure (OSError covers ConnectionError / socket.gaierror / timeouts)
            # is a GENUINE runtime condition at this site, named per failure_modes' "say what
            # you expect" rule; anything else is a defect and still propagates under enforce.
            absorb_if_benign(e, OSError)
            logger.error(
                f"Position fetch RAISED for {self.instrument_name}: {e} — the account's "
                f"position book is unverified", exc_info=True)
            raise PositionFetchFailed(
                f"get_positions() raised while checking {self.instrument_name}: {e}") from e

        if positions is None:
            # The documented failure signal. Every broker adapter is required to report an
            # outage this way rather than as [] (a lie that reads as "the account is flat").
            logger.error(
                f"Position fetch FAILED for {self.instrument_name}: "
                f"{type(self.account).__name__}.get_positions() returned None "
                f"(fetch failure, NOT a flat account) — position-dependent conditions "
                f"must refuse to fire")
            raise PositionFetchFailed(
                f"get_positions() returned None while checking {self.instrument_name}")

        for position in positions:
            # Dict-shaped books are real (some adapters/tests hand back plain dicts). The old
            # `hasattr(position, 'symbol')` test silently skipped every one of them and
            # answered "no position" — its own silent wrong answer.
            if isinstance(position, dict):
                symbol, qty = position.get('symbol'), position.get('qty')
            else:
                symbol, qty = getattr(position, 'symbol', None), getattr(position, 'qty', None)
            if symbol == self.instrument_name:
                return qty
        return None


    def get_current_price(self) -> Optional[float]:
        """
        Get current market price for the instrument.

        Returns:
            Current price or None if unavailable
        """
        try:
            return self.account.get_instrument_current_price(self.instrument_name)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error getting current price: {e}", exc_info=True)
            return None

    # --- the evaluation clock -------------------------------------------------------
    # A condition that reads the WALL CLOCK in a backtest does not merely lose accuracy,
    # it fabricates signal: the simulated bar can be years before ``date.today()``, and a
    # historical fetch left unclamped returns the whole run window, so a "recent high" or
    # a "days to earnings" is computed from the simulated FUTURE. Both helpers below are
    # duck-typed on the account's ``_as_of_date``, so LIVE behaviour is byte-identical (no
    # ``_as_of_date`` -> nothing changes).

    def _simulated_as_of_date(self) -> Any:
        """The BACKTEST bar's calendar date, ``None`` in live, or ``AS_OF_UNAVAILABLE``.

        ``BacktestAccount`` exposes its simulated bar via ``_as_of_date()``; a live account
        has no such attribute and its wall clock IS the right answer.

        This deliberately does NOT fall back to ``date.today()`` when the accessor exists
        but fails or returns None: for a CONDITION the wall clock is the lookahead bug itself,
        so the caller must treat the condition as unevaluable rather than measure against a
        date the simulation never reached.
        """
        accessor = getattr(self.account, "_as_of_date", None)
        if not callable(accessor):
            return None  # live: no simulated clock
        try:
            as_of = accessor()
        except Exception as e:  # noqa: BLE001 — a broken sim clock must not read as "live"
            # Deliberately NOT absorb_if_benign: this is not error absorption, it is a
            # measurement that failed, translated into the tri-state result the callers
            # already handle — the same discipline as DaysToExpiryCondition._resolve_expiry
            # returning (None, reason). Re-raising here would escape evaluate()'s own
            # absorb_if_benign in strict mode and abort the WHOLE rule evaluation for the
            # bar, taking every other gate with it, to report one unreadable clock.
            logger.error(
                f"Simulated clock (_as_of_date) failed for {self.instrument_name}; refusing "
                f"to substitute the wall clock: {e}", exc_info=True)
            return AS_OF_UNAVAILABLE
        if as_of is None:
            logger.error(
                f"Simulated clock (_as_of_date) returned None for {self.instrument_name}; "
                f"refusing to substitute the wall clock")
            return AS_OF_UNAVAILABLE
        return as_of.date() if isinstance(as_of, datetime) else as_of

    def _as_of_fetch_end(self):
        """``(end_date, ok)`` — the as-of ceiling for a historical market-data fetch.

        ``end_date`` is ``None`` in LIVE. That is not laziness: ``end_date=None`` is the
        spelling ``MarketDataProviderInterface._is_latest_request`` recognises as "give me
        the latest", which is what permits the parquet cache top-up. Passing an explicit
        end-of-day stamp instead would suppress the top-up whenever the local date is behind
        UTC (US evenings), so live keeps the exact call it makes today.

        In a BACKTEST it is the END of the simulated bar's day, so the bar itself is included
        whatever time of day its rows are stamped, and nothing after it can be.

        ``ok`` is False only when a simulated clock exists and could not be read — the caller
        must then not fetch at all.
        """
        as_of = self._simulated_as_of_date()
        if as_of is AS_OF_UNAVAILABLE:
            return None, False
        if as_of is None:
            return None, True
        return datetime.combine(as_of, _time.max, tzinfo=timezone.utc), True

    def _finished_measure(self, measure: str, lookback_days: int, compute):
        """``(value, ok)``: ``compute(df)`` over the clamped daily OHLCV frame, memoised per
        (provider, symbol, measure, lookback, session).

        ``compute`` returns a float, or ``None`` for UNKNOWN (it logs why). ``ok`` is False only when
        the simulated clock is unreadable (nothing is fetched). A raised exception is NOT memoised.
        The price part of a condition never goes through here."""
        end_date, clock_ok = self._as_of_fetch_end()
        if not clock_ok:
            return None, False
        provider = _history_ohlcv_provider(self.account)
        # LIVE (end_date None) IS NEVER MEMOISED: the live frame is whatever the provider returns
        # now, so a transient empty answer would stay UNKNOWN for the whole day and a frame that
        # moves intraday would be frozen at its first read. Only a CLAMPED session is a pure
        # function of (symbol, session), which is the backtest/GA case the memo exists for.
        memoise = FINISHED_MEASURE_MEMO_ENABLED and end_date is not None
        key = (id(provider), self.instrument_name, measure, lookback_days, end_date)
        FINISHED_MEASURE_STATS["evaluations"] += 1
        if memoise:
            with _FINISHED_MEASURE_MEMO_LOCK:
                if key in _FINISHED_MEASURE_MEMO:
                    _FINISHED_MEASURE_MEMO.move_to_end(key)
                    return _FINISHED_MEASURE_MEMO[key], True
        FINISHED_MEASURE_STATS["computations"] += 1
        df = provider.get_ohlcv_data(self.instrument_name, interval="1d", end_date=end_date,
                                     lookback_days=lookback_days)
        value = compute(df)
        if memoise:
            with _FINISHED_MEASURE_MEMO_LOCK:
                _FINISHED_MEASURE_MEMO[key] = value
                while len(_FINISHED_MEASURE_MEMO) > _FINISHED_MEASURE_MEMO_MAX:
                    _FINISHED_MEASURE_MEMO.popitem(last=False)
        return value, True

    def _evaluation_date(self) -> Optional[date]:
        """The condition's "today" as a concrete ``date``, or ``None`` when unmeasurable.

        The simulated bar in a backtest, ``date.today()`` in live. ``None`` only when the
        account advertises a simulated clock that could not be read — in which case the
        caller must report the condition UNEVALUABLE rather than measure a duration against
        a date the simulation never reached.

        Use this (not ``date.today()``) for anything that counts days: in a backtest the
        wall clock is not "now", it is years after the last bar, so a wall-clock duration is
        the same wrong number on every bar of every year.
        """
        as_of = self._simulated_as_of_date()
        if as_of is AS_OF_UNAVAILABLE:
            return None
        if as_of is not None:
            return as_of
        return _wall_today()


    def has_expert_position(self) -> bool:
        """
        Check if this expert has an open position for this instrument by checking transactions.
        
        Returns:
            True if expert has open transactions for this instrument, False otherwise
        """
        try:
            from ba2_common.core.trade_store import transactions_where
            from ba2_common.core.types import TransactionStatus

            expert_id = self.expert_recommendation.instance_id

            # Check for open transactions for this expert and instrument
            open_transactions = transactions_where(
                expert_id=expert_id, symbol=self.instrument_name,
                status=TransactionStatus.OPENED)
            return len(open_transactions) > 0

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error checking expert position for {self.instrument_name}: {e}", exc_info=True)
            return False
    
    def get_actual_value_display(self) -> Optional[str]:
        """
        Get a human-readable string of the actual value evaluated by this condition.

        Returns:
            Formatted string of the actual value, or None if not available
        """
        return None

    def has_account_position(self) -> bool:
        """
        Check if there's an open position for this instrument at the account level.
        This is the original account-level position check behavior.

        DELIBERATELY NOT TOTAL. ``PositionFetchFailed`` propagates instead of being
        flattened into ``False``, because a bool cannot carry "unknown" and every
        collapse of unknown-to-a-bool picks a direction that is wrong half the time:
        ``False`` fires "no position -> BUY" (duplicate position), ``True`` fires
        "has position -> CLOSE" (blind close). Callers must handle the third state
        explicitly and refuse to act.

        Returns:
            True if the account holds a non-zero position in this instrument.

        Raises:
            PositionFetchFailed: the position book is UNVERIFIED — see
                :meth:`get_current_position`.
        """
        position = self.get_current_position()
        return position is not None and position != 0


class FlagCondition(TradeCondition):
    """
    Base class for flag-based (boolean) conditions.
    """
    pass


class CompareCondition(TradeCondition):
    """
    Base class for comparison-based conditions.
    """
    
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, operator_str: str, value: float,
                 existing_order: Optional[TradingOrder] = None):
        """
        Initialize comparison condition.
        
        Args:
            account: Account interface
            instrument_name: Instrument name
            expert_recommendation: Expert recommendation
            operator_str: Comparison operator ('>', '<', '>=', '<=', '==', '!=')
            value: Value to compare against
            existing_order: Optional existing order
        """
        super().__init__(account, instrument_name, expert_recommendation, existing_order)
        self.operator_str = operator_str
        self.value = value
        self.calculated_value = None  # Store the actual calculated value
        
        # Map operator strings to functions
        self.operator_map = {
            '>': operator.gt,
            '<': operator.lt,
            '>=': operator.ge,
            '<=': operator.le,
            '==': operator.eq,
            '!=': operator.ne
        }
        
        if operator_str not in self.operator_map:
            raise ValueError(f"Invalid operator: {operator_str}")
            
        self.operator_func = self.operator_map[operator_str]
    
    def get_calculated_value(self) -> Optional[float]:
        """
        Get the last calculated value from condition evaluation.

        Returns:
            The calculated value or None if not yet evaluated
        """
        return self.calculated_value

    def get_actual_value_display(self) -> Optional[str]:
        """Return formatted calculated value. Subclasses override for specific formatting."""
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}"


# Flag Condition Implementations

class BearishCondition(FlagCondition):
    """Check if market sentiment is bearish."""

    def evaluate(self) -> bool:
        try:
            # Check if current recommendation is bearish (SELL)
            return self.expert_recommendation.recommended_action == OrderRecommendation.SELL

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating bearish condition: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        """Get description of bearish condition."""
        return f"Check if current recommendation is bearish (SELL) for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        return f"Recommendation: {action.value}" if action else None


class BullishCondition(FlagCondition):
    """Check if market sentiment is bullish."""

    def evaluate(self) -> bool:
        try:
            # Check if current recommendation is bullish (BUY)
            return self.expert_recommendation.recommended_action == OrderRecommendation.BUY

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating bullish condition: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        """Get description of bullish condition."""
        return f"Check if current recommendation is bullish (BUY) for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        return f"Recommendation: {action.value}" if action else None


class HasNoPositionCondition(FlagCondition):
    """Check if this expert has no open position for the instrument (expert-level check based on transactions)."""

    def evaluate(self) -> bool:
        self._has_position = self.has_expert_position()
        return not self._has_position

    def get_description(self) -> str:
        """Get description of no position condition."""
        return f"Check if this expert has no open position for {self.instrument_name} (based on transactions)"

    def get_actual_value_display(self) -> Optional[str]:
        has_pos = getattr(self, '_has_position', None)
        if has_pos is None:
            return None
        return f"Position found: {'Yes' if has_pos else 'No'}"


class HasPositionCondition(FlagCondition):
    """Check if this expert has an open position for the instrument (expert-level check based on transactions)."""

    def evaluate(self) -> bool:
        self._has_position = self.has_expert_position()
        return self._has_position

    def get_description(self) -> str:
        return f"Check if this expert has an open position for {self.instrument_name} (based on transactions)"

    def get_actual_value_display(self) -> Optional[str]:
        has_pos = getattr(self, '_has_position', None)
        if has_pos is None:
            return None
        return f"Position found: {'Yes' if has_pos else 'No'}"


class HasBuyPositionCondition(FlagCondition):
    """Check if this expert has an open BUY (long) position for the instrument."""
    def evaluate(self) -> bool:
        try:
            from ba2_common.core.trade_repository import get_trade_repository
            from ba2_common.core.types import OrderDirection

            # Repository, never a raw select(): Transaction is an IN_MEM_MODEL, so under the
            # backtest store a select() returns EMPTY instead of raising and this condition
            # would be permanently False in every GA trial while working live. See
            # trade_repository's module docstring for the measured case.
            open_txns = get_trade_repository().open_transactions(
                expert_id=self.expert_recommendation.instance_id,
                symbol=self.instrument_name, side=OrderDirection.BUY,
            )
            self._has_position = len(open_txns) > 0
            return self._has_position
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error checking BUY position for {self.instrument_name}: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if this expert has an open BUY position for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        has_pos = getattr(self, '_has_position', None)
        if has_pos is None:
            return None
        return f"BUY position found: {'Yes' if has_pos else 'No'}"


class HasSellPositionCondition(FlagCondition):
    """Check if this expert has an open SELL (short) position for the instrument."""
    def evaluate(self) -> bool:
        try:
            from ba2_common.core.trade_repository import get_trade_repository
            from ba2_common.core.types import OrderDirection

            # See HasBuyPositionCondition: raw select() is blind to the in-memory BT store.
            open_txns = get_trade_repository().open_transactions(
                expert_id=self.expert_recommendation.instance_id,
                symbol=self.instrument_name, side=OrderDirection.SELL,
            )
            self._has_position = len(open_txns) > 0
            return self._has_position
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error checking SELL position for {self.instrument_name}: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if this expert has an open SELL position for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        has_pos = getattr(self, '_has_position', None)
        if has_pos is None:
            return None
        return f"SELL position found: {'Yes' if has_pos else 'No'}"


# Account-level Position Conditions
class AccountPositionCondition(FlagCondition):
    """Shared fail-safe wiring for the two account-level position conditions.

    Both are FALSE when the position book is unverified. That is the only direction
    that is safe for both of them at once: an outage must not read as "no position"
    (which opens a duplicate on top of a real holding) NOR as "has position" (which
    closes against a book nobody confirmed). Triggers are ANDed and never negated by
    the evaluator, so a False condition simply means the rule does not fire.
    """

    def _has_account_position_or_none(self) -> Optional[bool]:
        """True/False when the book is CONFIRMED, None when the fetch failed."""
        self._fetch_failed = False
        try:
            self._has_position = self.has_account_position()
        except PositionFetchFailed as e:
            self._fetch_failed = True
            self._has_position = None
            logger.error(
                f"{type(self).__name__} for {self.instrument_name} evaluates FALSE: the "
                f"account position book is UNVERIFIED ({e}). An unverified book is not an "
                f"empty book — refusing to act rather than guess.")
        return self._has_position

    def get_actual_value_display(self) -> Optional[str]:
        if getattr(self, '_fetch_failed', False):
            # Must not read like a confirmed "No" — that conflation is the bug.
            return "Account position: UNKNOWN (broker position fetch failed)"
        has_pos = getattr(self, '_has_position', None)
        if has_pos is None:
            return None
        return f"Account position found: {'Yes' if has_pos else 'No'}"


class HasNoPositionAccountCondition(AccountPositionCondition):
    """Check if there's no open position for the instrument at the account level."""

    def evaluate(self) -> bool:
        has_position = self._has_account_position_or_none()
        if has_position is None:
            return False        # unknown != "no position"
        return not has_position

    def get_description(self) -> str:
        """Get description of account-level no position condition."""
        return f"Check if account has no open position for {self.instrument_name} (account-level)"


class HasPositionAccountCondition(AccountPositionCondition):
    """Check if there's an open position for the instrument at the account level."""

    def evaluate(self) -> bool:
        has_position = self._has_account_position_or_none()
        if has_position is None:
            return False        # unknown != "has position"
        return has_position

    def get_description(self) -> str:
        return f"Check if account has an open position for {self.instrument_name} (account-level)"

# Time Horizon Flag Conditions
class LongTermCondition(FlagCondition):
    """Check if expert recommendation is long term."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.time_horizon == TimeHorizon.LONG_TERM
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating long term condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if expert recommendation for {self.instrument_name} is LONG_TERM"

    def get_actual_value_display(self) -> Optional[str]:
        horizon = getattr(self.expert_recommendation, 'time_horizon', None)
        return f"Time horizon: {horizon.value}" if horizon else "Time horizon: N/A"

class MediumTermCondition(FlagCondition):
    """Check if expert recommendation is medium term."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.time_horizon == TimeHorizon.MEDIUM_TERM
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating medium term condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if expert recommendation for {self.instrument_name} is MEDIUM_TERM"

    def get_actual_value_display(self) -> Optional[str]:
        horizon = getattr(self.expert_recommendation, 'time_horizon', None)
        return f"Time horizon: {horizon.value}" if horizon else "Time horizon: N/A"

class ShortTermCondition(FlagCondition):
    """Check if expert recommendation is short term."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.time_horizon == TimeHorizon.SHORT_TERM
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating short term condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if expert recommendation for {self.instrument_name} is SHORT_TERM"

    def get_actual_value_display(self) -> Optional[str]:
        horizon = getattr(self.expert_recommendation, 'time_horizon', None)
        return f"Time horizon: {horizon.value}" if horizon else "Time horizon: N/A"


# Current Rating Flag Conditions
class CurrentRatingPositiveCondition(FlagCondition):
    """Check if current recommendation is positive (BUY)."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.recommended_action == OrderRecommendation.BUY
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating current rating positive condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if current recommendation for {self.instrument_name} is BUY (positive)"

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        return f"Current rating: {action.value}" if action else None


class CurrentRatingNeutralCondition(FlagCondition):
    """Check if current recommendation is neutral (HOLD)."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.recommended_action == OrderRecommendation.HOLD
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating current rating neutral condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if current recommendation for {self.instrument_name} is HOLD (neutral)"

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        return f"Current rating: {action.value}" if action else None


class CurrentRatingNegativeCondition(FlagCondition):
    """Check if current recommendation is negative (SELL)."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.recommended_action == OrderRecommendation.SELL
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating current rating negative condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if current recommendation for {self.instrument_name} is SELL (negative)"

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        return f"Current rating: {action.value}" if action else None


class CurrentRatingOverweightCondition(FlagCondition):
    """Check if current recommendation is OVERWEIGHT."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.recommended_action == OrderRecommendation.OVERWEIGHT
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating current rating overweight condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if current recommendation for {self.instrument_name} is OVERWEIGHT"

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        return f"Current rating: {action.value}" if action else None


class CurrentRatingUnderweightCondition(FlagCondition):
    """Check if current recommendation is UNDERWEIGHT."""
    def evaluate(self) -> bool:
        try:
            return self.expert_recommendation.recommended_action == OrderRecommendation.UNDERWEIGHT
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating current rating underweight condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if current recommendation for {self.instrument_name} is UNDERWEIGHT"

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        return f"Current rating: {action.value}" if action else None


# Risk Level Flag Conditions
class HighRiskCondition(FlagCondition):
    """Check if expert recommendation has high risk."""
    def evaluate(self) -> bool:
        try:
            return getattr(self.expert_recommendation, 'risk_level', None) == RiskLevel.HIGH
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating high risk condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if expert recommendation for {self.instrument_name} has HIGH risk"

    def get_actual_value_display(self) -> Optional[str]:
        risk = getattr(self.expert_recommendation, 'risk_level', None)
        return f"Risk level: {risk.value}" if risk else "Risk level: N/A"


class MediumRiskCondition(FlagCondition):
    """Check if expert recommendation has medium risk."""
    def evaluate(self) -> bool:
        try:
            return getattr(self.expert_recommendation, 'risk_level', None) == RiskLevel.MEDIUM
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating medium risk condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if expert recommendation for {self.instrument_name} has MEDIUM risk"

    def get_actual_value_display(self) -> Optional[str]:
        risk = getattr(self.expert_recommendation, 'risk_level', None)
        return f"Risk level: {risk.value}" if risk else "Risk level: N/A"


class LowRiskCondition(FlagCondition):
    """Check if expert recommendation has low risk."""
    def evaluate(self) -> bool:
        try:
            return getattr(self.expert_recommendation, 'risk_level', None) == RiskLevel.LOW
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating low risk condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if expert recommendation for {self.instrument_name} has LOW risk"

    def get_actual_value_display(self) -> Optional[str]:
        risk = getattr(self.expert_recommendation, 'risk_level', None)
        return f"Risk level: {risk.value}" if risk else "Risk level: N/A"


class NewTargetHigherCondition(FlagCondition):
    """Check if new expert target is higher than current TP (with 2% tolerance)."""
    
    TOLERANCE_PERCENT = 2.0  # 2% tolerance
    
    def evaluate(self) -> bool:
        try:
            # Initialize tracking variables
            self.current_tp_price = None
            self.new_target_price = None
            self.percent_diff = None
            
            if not self.existing_order:
                logger.debug(f"No existing order for new target higher evaluation")
                return False
            
            # Get current TP price from transaction
            # First check metadata for current_target_price (set by adjust_tp TradeAction)
            # Fallback to transaction.take_profit if metadata not available
            current_tp_price = None
            if self.existing_order.transaction_id:
                from ba2_common.core.db import get_instance
                from ba2_common.core.models import Transaction
                transaction = get_instance(Transaction, self.existing_order.transaction_id)
                if transaction:
                    # Try to get current_target_price from metadata first
                    if transaction.meta_data and "TradeConditionsData" in transaction.meta_data:
                        current_tp_price = transaction.meta_data["TradeConditionsData"].get("current_target_price")
                        if current_tp_price is not None:
                            logger.debug(f"Using current_target_price from transaction metadata: ${current_tp_price:.2f}")
                    
                    # Fallback to take_profit field if metadata not available
                    if current_tp_price is None and transaction.take_profit:
                        current_tp_price = transaction.take_profit
                        logger.debug(f"Using take_profit from transaction field (metadata not available): ${current_tp_price:.2f}")
            
            if current_tp_price is None:
                logger.debug(f"No current TP price available for order {self.existing_order.id}")
                return False
            
            # Calculate new expert target price
            if not self.expert_recommendation:
                logger.debug(f"No expert recommendation for new target evaluation")
                return False
            
            if not hasattr(self.expert_recommendation, 'price_at_date') or not hasattr(self.expert_recommendation, 'expected_profit_percent'):
                logger.error(f"Expert recommendation missing price_at_date or expected_profit_percent")
                return False
            
            base_price = self.expert_recommendation.price_at_date
            expected_profit = self.expert_recommendation.expected_profit_percent
            
            # Calculate new target based on recommendation direction
            from ba2_common.core.types import OrderRecommendation
            if self.expert_recommendation.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                new_target_price = base_price * (1 + expected_profit / 100)
            elif self.expert_recommendation.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                new_target_price = base_price * (1 - expected_profit / 100)
            else:
                logger.debug(f"Recommendation action is HOLD, cannot calculate target")
                return False
            
            # Calculate percent difference (new_target vs current_tp)
            percent_diff = ((new_target_price - current_tp_price) / current_tp_price) * 100
            
            # Store values for external access
            self.current_tp_price = current_tp_price
            self.new_target_price = new_target_price
            self.percent_diff = percent_diff
            
            # Check if new target is higher by more than tolerance
            is_higher = percent_diff > self.TOLERANCE_PERCENT
            
            logger.info(f"New target comparison for {self.instrument_name}: current_TP=${current_tp_price:.2f}, new_target=${new_target_price:.2f}, diff={percent_diff:+.2f}%, is_higher={is_higher} (tolerance={self.TOLERANCE_PERCENT}%)")
            
            return is_higher
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating new target higher condition: {e}", exc_info=True)
            # Clear tracking variables on error
            self.current_tp_price = None
            self.new_target_price = None
            self.percent_diff = None
            return False
    
    def get_description(self) -> str:
        """Get description of new target higher condition."""
        return f"Check if new expert target is higher than current TP for {self.instrument_name} (>{self.TOLERANCE_PERCENT}% tolerance)"

    def get_actual_value_display(self) -> Optional[str]:
        pct = getattr(self, 'percent_diff', None)
        if pct is not None:
            return f"Target diff: {pct:+.2f}% (current TP: ${self.current_tp_price:.2f}, new: ${self.new_target_price:.2f})"
        return None


class NewTargetLowerCondition(FlagCondition):
    """Check if new expert target is lower than current TP (with 2% tolerance)."""
    
    TOLERANCE_PERCENT = 2.0  # 2% tolerance
    
    def evaluate(self) -> bool:
        try:
            # Initialize tracking variables
            self.current_tp_price = None
            self.new_target_price = None
            self.percent_diff = None
            
            if not self.existing_order:
                logger.debug(f"No existing order for new target lower evaluation")
                return False
            
            # Get current TP price from transaction
            # First check metadata for current_target_price (set by adjust_tp TradeAction)
            # Fallback to transaction.take_profit if metadata not available
            current_tp_price = None
            if self.existing_order.transaction_id:
                from ba2_common.core.db import get_instance
                from ba2_common.core.models import Transaction
                transaction = get_instance(Transaction, self.existing_order.transaction_id)
                if transaction:
                    # Try to get current_target_price from metadata first
                    if transaction.meta_data and "TradeConditionsData" in transaction.meta_data:
                        current_tp_price = transaction.meta_data["TradeConditionsData"].get("current_target_price")
                        if current_tp_price is not None:
                            logger.debug(f"Using current_target_price from transaction metadata: ${current_tp_price:.2f}")
                    
                    # Fallback to take_profit field if metadata not available
                    if current_tp_price is None and transaction.take_profit:
                        current_tp_price = transaction.take_profit
                        logger.debug(f"Using take_profit from transaction field (metadata not available): ${current_tp_price:.2f}")
            
            if current_tp_price is None:
                logger.debug(f"No current TP price available for order {self.existing_order.id}")
                return False
            
            # Calculate new expert target price
            if not self.expert_recommendation:
                logger.debug(f"No expert recommendation for new target evaluation")
                return False
            
            if not hasattr(self.expert_recommendation, 'price_at_date') or not hasattr(self.expert_recommendation, 'expected_profit_percent'):
                logger.error(f"Expert recommendation missing price_at_date or expected_profit_percent")
                return False
            
            base_price = self.expert_recommendation.price_at_date
            expected_profit = self.expert_recommendation.expected_profit_percent
            
            # Calculate new target based on recommendation direction
            from ba2_common.core.types import OrderRecommendation
            if self.expert_recommendation.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                new_target_price = base_price * (1 + expected_profit / 100)
            elif self.expert_recommendation.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                new_target_price = base_price * (1 - expected_profit / 100)
            else:
                logger.debug(f"Recommendation action is HOLD, cannot calculate target")
                return False
            
            # Calculate percent difference (new_target vs current_tp)
            percent_diff = ((new_target_price - current_tp_price) / current_tp_price) * 100
            
            # Store values for external access
            self.current_tp_price = current_tp_price
            self.new_target_price = new_target_price
            self.percent_diff = percent_diff
            
            # Check if new target is lower by more than tolerance
            is_lower = percent_diff < -self.TOLERANCE_PERCENT
            
            logger.info(f"New target comparison for {self.instrument_name}: current_TP=${current_tp_price:.2f}, new_target=${new_target_price:.2f}, diff={percent_diff:+.2f}%, is_lower={is_lower} (tolerance={self.TOLERANCE_PERCENT}%)")
            
            return is_lower
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating new target lower condition: {e}", exc_info=True)
            # Clear tracking variables on error
            self.current_tp_price = None
            self.new_target_price = None
            self.percent_diff = None
            return False
    
    def get_description(self) -> str:
        """Get description of new target lower condition."""
        return f"Check if new expert target is lower than current TP for {self.instrument_name} (<-{self.TOLERANCE_PERCENT}% tolerance)"

    def get_actual_value_display(self) -> Optional[str]:
        pct = getattr(self, 'percent_diff', None)
        if pct is not None:
            return f"Target diff: {pct:+.2f}% (current TP: ${self.current_tp_price:.2f}, new: ${self.new_target_price:.2f})"
        return None


class RatingChangeCondition(FlagCondition):
    """Check if rating changed from one recommendation type to another."""
    
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, from_rating: OrderRecommendation,
                 to_rating: OrderRecommendation, existing_order: Optional[TradingOrder] = None):
        """
        Initialize rating change condition.
        
        Args:
            account: Account interface
            instrument_name: Instrument name
            expert_recommendation: Current expert recommendation
            from_rating: Expected previous rating
            to_rating: Expected current rating
            existing_order: Optional existing order
        """
        super().__init__(account, instrument_name, expert_recommendation, existing_order)
        self.from_rating = from_rating
        self.to_rating = to_rating
    
    def evaluate(self) -> bool:
        try:
            recommendations = self.get_previous_recommendations(
                self.expert_recommendation.instance_id, limit=2)
            if len(recommendations) < 2:
                self._previous_action = None
                self._current_action = None
                return False

            previous = recommendations[1]  # Second most recent
            current = recommendations[0]   # Most recent

            self._previous_action = previous.recommended_action
            self._current_action = current.recommended_action

            return (previous.recommended_action == self.from_rating and
                   current.recommended_action == self.to_rating)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating rating change condition ({self.from_rating} -> {self.to_rating}): {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        """Get description of rating change condition."""
        return f"Check if rating changed from {self.from_rating.value} to {self.to_rating.value} for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        prev = getattr(self, '_previous_action', None)
        curr = getattr(self, '_current_action', None)
        if prev is not None and curr is not None:
            return f"Rating: {prev.value} -> {curr.value}"
        return "Rating: insufficient history"


# Convenience classes for specific rating changes (optional - can be removed if not needed)
class RatingNegativeToNeutralCondition(RatingChangeCondition):
    """Check if rating changed from negative to neutral."""
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, 
                        OrderRecommendation.SELL, OrderRecommendation.HOLD, existing_order)


class RatingNegativeToPositiveCondition(RatingChangeCondition):
    """Check if rating changed from negative to positive."""
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, 
                        OrderRecommendation.SELL, OrderRecommendation.BUY, existing_order)


class RatingNeutralToNegativeCondition(RatingChangeCondition):
    """Check if rating changed from neutral to negative."""
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, 
                        OrderRecommendation.HOLD, OrderRecommendation.SELL, existing_order)


class RatingNeutralToPositiveCondition(RatingChangeCondition):
    """Check if rating changed from neutral to positive."""
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, 
                        OrderRecommendation.HOLD, OrderRecommendation.BUY, existing_order)


class RatingPositiveToNegativeCondition(RatingChangeCondition):
    """Check if rating changed from positive to negative."""
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, 
                        OrderRecommendation.BUY, OrderRecommendation.SELL, existing_order)


class RatingPositiveToNeutralCondition(RatingChangeCondition):
    """Check if rating changed from positive to neutral."""
    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation,
                        OrderRecommendation.BUY, OrderRecommendation.HOLD, existing_order)


# Ordinal rank of the 5 trading grades, bearish -> bullish. ERROR/unknown grades
# are deliberately absent so any transition involving them yields no signal.
_RATING_RANK = {
    OrderRecommendation.SELL: 0,
    OrderRecommendation.UNDERWEIGHT: 1,
    OrderRecommendation.HOLD: 2,
    OrderRecommendation.OVERWEIGHT: 3,
    OrderRecommendation.BUY: 4,
}


class RatingDirectionCondition(FlagCondition):
    """Base for rating_upgraded / rating_downgraded: compares the ordinal rank of
    the two most recent recommendations for this instance + instrument."""

    def _rank_delta(self) -> Optional[int]:
        recommendations = self.get_previous_recommendations(
            self.expert_recommendation.instance_id, limit=2)
        if len(recommendations) < 2:
            self._previous_action = None
            self._current_action = None
            return None
        previous = recommendations[1].recommended_action
        current = recommendations[0].recommended_action
        self._previous_action = previous
        self._current_action = current
        if previous not in _RATING_RANK or current not in _RATING_RANK:
            return None
        return _RATING_RANK[current] - _RATING_RANK[previous]

    def get_actual_value_display(self) -> Optional[str]:
        prev = getattr(self, '_previous_action', None)
        curr = getattr(self, '_current_action', None)
        if prev is not None and curr is not None:
            return f"Rating: {prev.value} -> {curr.value}"
        return "Rating: insufficient history"


class RatingUpgradedCondition(RatingDirectionCondition):
    """True when the latest recommendation's grade rank rose vs the previous one."""
    def evaluate(self) -> bool:
        try:
            delta = self._rank_delta()
            return delta is not None and delta > 0
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating rating upgraded condition: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        return f"Check if rating was upgraded (rank increased) for {self.instrument_name}"


class RatingDowngradedCondition(RatingDirectionCondition):
    """True when the latest recommendation's grade rank fell vs the previous one."""
    def evaluate(self) -> bool:
        try:
            delta = self._rank_delta()
            return delta is not None and delta < 0
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating rating downgraded condition: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        return f"Check if rating was downgraded (rank decreased) for {self.instrument_name}"


# The 5-grade scale RE-CENTRED ON HOLD, which is what makes it comparable against a fixed
# threshold of 0: SELL -2, UNDERWEIGHT -1, HOLD 0, OVERWEIGHT +1, BUY +2. DERIVED from
# ``_RATING_RANK`` rather than retyped, so the two orderings cannot drift apart -- and ERROR
# stays absent here for the same reason it is absent there: a grade the scale does not know
# yields NO signal, never a plausible-looking zero.
_REC_DIRECTION_CODE = {
    grade: rank - _RATING_RANK[OrderRecommendation.HOLD]
    for grade, rank in _RATING_RANK.items()
}


class RecommendationDirectionCondition(CompareCondition):
    """The expert's direction call AS A SIGNED NUMBER -- ``rec_direction``.

    ``calculated_value`` is the recommendation's grade on the 5-grade scale re-centred on
    HOLD (``_REC_DIRECTION_CODE``): SELL -2, UNDERWEIGHT -1, HOLD 0, OVERWEIGHT +1, BUY +2.

    WHY THIS EXISTS BESIDE ``BullishCondition`` / ``BearishCondition``
    -----------------------------------------------------------------
    Those are FLAG conditions: the field is authored into the leaf, so a rule can only switch
    the gate off, never flip it. A pure-option strategy's entry direction was therefore fixed
    at build time -- a long call could be tested on the BUY signal or on no signal at all, but
    never on the SELL signal, so the contrarian arm of every structure was unreachable by
    construction. As a NUMBER the same question becomes an ordering against a fixed threshold
    of 0, and the optimizer's three-way mode gene (``off`` / ``below`` / ``above``) spans
    exactly "no direction filter", "bearish only" and "bullish only" -- one gene where the
    flag needed one gene to say strictly less.

    EQUIVALENCE AT THE THRESHOLD 0. ``> 0`` is true for BUY and OVERWEIGHT, ``< 0`` for SELL
    and UNDERWEIGHT, and both are false for HOLD. On the 3-grade experts (DeterministicScorer,
    FMPRating) that is exactly ``bullish`` / ``bearish``. On a 5-grade expert (FactorRanker,
    FinnHubRating) it is DELIBERATELY WIDER: the question this field answers is "which way is
    the expert leaning", and an OVERWEIGHT that read as "not bullish" would have to read as
    HOLD instead -- claiming the expert has no view when it has a weak one. The two flags stay
    exactly as they are for anyone who wants the strict ``== BUY`` reading.

    UNEVALUABLE, NOT ZERO. ERROR -- and any grade the scale does not carry -- leaves
    ``calculated_value`` at None and makes ``evaluate()`` return False for EVERY operator,
    the ``RecommendationDaysToEarningsCondition`` / ``DaysToExpiryCondition`` discipline. 0 is
    already a meaningful reading here (it IS HOLD), so an unevaluable grade folded into it
    would be indistinguishable from a real neutral call, and a failed analysis would gate the
    same way a considered "no view" does.
    """

    def evaluate(self) -> bool:
        try:
            action = getattr(self.expert_recommendation, 'recommended_action', None)
            code = _REC_DIRECTION_CODE.get(action)
            if code is None:
                # WARNING, not debug: unlike rec_days_to_earnings (absent on every
                # non-event expert, so a per-symbol-per-bar warning would be noise), every
                # recommendation carries a graded action. Getting here means ERROR or a
                # grade outside the 5-grade scale, which is an expert that failed.
                logger.warning(
                    f"rec_direction for {self.instrument_name} is unevaluable: recommended "
                    f"action {action!r} is not one of the 5 trading grades")
                self.calculated_value = None
                return False

            self.calculated_value = code
            return self.operator_func(code, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating rec_direction condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if the expert's direction call for {self.instrument_name} "
                f"(SELL -2 .. BUY +2) is {self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        action = getattr(self.expert_recommendation, 'recommended_action', None)
        if self.calculated_value is None:
            return None
        return f"{action.value} ({int(self.calculated_value):+d})"


# Numeric Condition Implementations

class ExpectedProfitTargetPercentCondition(CompareCondition):
    """Compare expected profit target percentage."""

    def evaluate(self) -> bool:
        try:
            expected_profit = self.expert_recommendation.expected_profit_percent

            # If no expected profit data, we cannot evaluate
            if expected_profit is None:
                logger.debug(f"No expected profit data available for {self.instrument_name}")
                self.calculated_value = None
                return False

            self.calculated_value = expected_profit  # Store calculated value
            return self.operator_func(expected_profit, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating expected profit target condition: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        """Get description of expected profit target condition."""
        return f"Check if expected profit target percent for {self.instrument_name} is {self.operator_str} {self.value}%"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}%"


class PercentToCurrentTargetCondition(CompareCondition):
    """Compare percent from current price to current TP target price."""
    
    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                logger.debug(f"No existing order for percent to current target evaluation")
                self.calculated_value = None
                return False
            
            # Get current market price
            current_price = self.get_current_price()
            if current_price is None:
                logger.error(f"Cannot get current price for {self.instrument_name}")
                self.calculated_value = None
                return False
            
            # Get current TP price from transaction or order
            current_tp_price = None
            
            # First try to get from transaction's take_profit field
            if self.existing_order.transaction_id:
                from ba2_common.core.db import get_instance
                from ba2_common.core.models import Transaction
                transaction = get_instance(Transaction, self.existing_order.transaction_id)
                if transaction and transaction.take_profit:
                    current_tp_price = transaction.take_profit
                    logger.debug(f"Current TP from transaction: ${current_tp_price:.2f}")
            
            # If no TP in transaction, we can't evaluate
            if current_tp_price is None:
                logger.debug(f"No current TP price available for order {self.existing_order.id}")
                self.calculated_value = None
                return False
            
            # Calculate percent to current target
            percent_to_current_target = ((current_tp_price - current_price) / current_price) * 100
            
            self.calculated_value = percent_to_current_target  # Store calculated value
            
            logger.info(f"Percent to CURRENT target for {self.instrument_name}: current=${current_price:.2f}, TP=${current_tp_price:.2f}, distance={percent_to_current_target:+.2f}%")
            
            return self.operator_func(percent_to_current_target, self.value)
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating percent to current target condition: {e}", exc_info=True)
            self.calculated_value = None
            return False
    
    def get_description(self) -> str:
        """Get description of percent to current target condition."""
        return f"Check if percent from current price to current TP for {self.instrument_name} is {self.operator_str} {self.value}%"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class NewTargetPercentCondition(CompareCondition):
    """Compare percent change from current TP to new expert target (positive if higher, negative if lower)."""
    
    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                logger.debug(f"No existing order for new target percent evaluation")
                self.calculated_value = None
                return False
            
            # Get current TP price from transaction
            # First check metadata for current_target_price (set by adjust_tp TradeAction)
            # Fallback to transaction.take_profit if metadata not available
            current_tp_price = None
            if self.existing_order.transaction_id:
                from ba2_common.core.db import get_instance
                from ba2_common.core.models import Transaction
                transaction = get_instance(Transaction, self.existing_order.transaction_id)
                if transaction:
                    # Try to get current_target_price from metadata first
                    if transaction.meta_data and "TradeConditionsData" in transaction.meta_data:
                        current_tp_price = transaction.meta_data["TradeConditionsData"].get("current_target_price")
                        if current_tp_price is not None:
                            logger.debug(f"Using current_target_price from transaction metadata: ${current_tp_price:.2f}")
                    
                    # Fallback to take_profit field if metadata not available
                    if current_tp_price is None and transaction.take_profit:
                        current_tp_price = transaction.take_profit
                        logger.debug(f"Using take_profit from transaction field (metadata not available): ${current_tp_price:.2f}")
            
            if current_tp_price is None:
                logger.debug(f"No current TP price available for order {self.existing_order.id}")
                self.calculated_value = None
                return False
            
            # Calculate new expert target price
            if not self.expert_recommendation:
                logger.debug(f"No expert recommendation for new target evaluation")
                self.calculated_value = None
                return False
            
            if not hasattr(self.expert_recommendation, 'price_at_date') or not hasattr(self.expert_recommendation, 'expected_profit_percent'):
                logger.error(f"Expert recommendation missing price_at_date or expected_profit_percent")
                self.calculated_value = None
                return False
            
            base_price = self.expert_recommendation.price_at_date
            expected_profit = self.expert_recommendation.expected_profit_percent
            
            # Calculate new target based on recommendation direction
            from ba2_common.core.types import OrderRecommendation
            if self.expert_recommendation.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                new_target_price = base_price * (1 + expected_profit / 100)
            elif self.expert_recommendation.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                new_target_price = base_price * (1 - expected_profit / 100)
            else:
                logger.debug(f"Recommendation action is HOLD, cannot calculate target")
                self.calculated_value = None
                return False
            
            # Calculate percent difference: positive if new target higher, negative if lower
            new_target_percent = ((new_target_price - current_tp_price) / current_tp_price) * 100
            
            self.calculated_value = new_target_percent  # Store calculated value
            
            logger.info(f"New target percent for {self.instrument_name}: current_TP=${current_tp_price:.2f}, new_target=${new_target_price:.2f}, change={new_target_percent:+.2f}%")
            
            return self.operator_func(new_target_percent, self.value)
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating new target percent condition: {e}", exc_info=True)
            self.calculated_value = None
            return False
    
    def get_description(self) -> str:
        """Get description of new target percent condition."""
        return f"Check if new target percent change for {self.instrument_name} is {self.operator_str} {self.value}%"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class PercentToNewTargetCondition(CompareCondition):
    """Compare percent from current price to new expert target price.

    Works for both enter_market (no existing order) and open_positions rulesets.
    Calculates: (expert_target - current_price) / current_price * 100
    For BUY: positive means target is above current price (upside)
    For SELL: negative means target is below current price (downside potential)
    """

    def evaluate(self) -> bool:
        try:
            # Get current market price
            current_price = self.get_current_price()
            if current_price is None:
                logger.error(f"Cannot get current price for {self.instrument_name}")
                self.calculated_value = None
                return False
            
            # Calculate new expert target price from current recommendation
            if not self.expert_recommendation:
                logger.debug(f"No expert recommendation for new target evaluation")
                self.calculated_value = None
                return False
            
            if not hasattr(self.expert_recommendation, 'price_at_date') or not hasattr(self.expert_recommendation, 'expected_profit_percent'):
                logger.error(f"Expert recommendation missing price_at_date or expected_profit_percent")
                self.calculated_value = None
                return False
            
            base_price = self.expert_recommendation.price_at_date
            expected_profit = self.expert_recommendation.expected_profit_percent
            
            # Calculate new target based on recommendation direction
            from ba2_common.core.types import OrderRecommendation
            if self.expert_recommendation.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                new_target_price = base_price * (1 + expected_profit / 100)
            elif self.expert_recommendation.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                new_target_price = base_price * (1 - expected_profit / 100)
            else:
                logger.debug(f"Recommendation action is HOLD, cannot calculate target")
                self.calculated_value = None
                return False
            
            # Calculate percent to new target
            percent_to_new_target = ((new_target_price - current_price) / current_price) * 100
            
            self.calculated_value = percent_to_new_target  # Store calculated value
            
            logger.info(f"Percent to NEW target for {self.instrument_name}: current=${current_price:.2f}, new_target=${new_target_price:.2f} (base=${base_price:.2f}, profit={expected_profit:.1f}%), distance={percent_to_new_target:+.2f}%")
            
            return self.operator_func(percent_to_new_target, self.value)
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating percent to new target condition: {e}", exc_info=True)
            self.calculated_value = None
            return False
    
    def get_description(self) -> str:
        """Get description of percent to new target condition."""
        return f"Check if percent from current price to new expert target for {self.instrument_name} is {self.operator_str} {self.value}%"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class PercentOpenToNewTargetCondition(CompareCondition):
    """Compare percent from open price to new expert target price.

    For open_positions rulesets only (requires existing order with open price).
    Calculates: (expert_target - open_price) / open_price * 100
    Answers: "how much profit does the expert target represent from my entry?"
    """

    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                logger.debug(f"No existing order for percent open-to-target evaluation")
                self.calculated_value = None
                return False

            # Get open price from transaction
            from ba2_common.core.trade_store import get_or_none
            from ba2_common.core.models import Transaction

            transaction_id = getattr(self.existing_order, 'transaction_id', None)
            if not transaction_id:
                logger.warning(f"Order {self.existing_order.id} has no transaction_id")
                self.calculated_value = None
                return False

            transaction = get_or_none(Transaction, transaction_id)

            if not transaction or not transaction.open_price:
                logger.warning(f"Transaction {transaction_id} not found or has no open_price")
                self.calculated_value = None
                return False

            open_price = transaction.open_price

            # Calculate expert target price from recommendation
            if not self.expert_recommendation:
                logger.debug(f"No expert recommendation for open-to-target evaluation")
                self.calculated_value = None
                return False

            if not hasattr(self.expert_recommendation, 'price_at_date') or not hasattr(self.expert_recommendation, 'expected_profit_percent'):
                logger.error(f"Expert recommendation missing price_at_date or expected_profit_percent")
                self.calculated_value = None
                return False

            base_price = self.expert_recommendation.price_at_date
            expected_profit = self.expert_recommendation.expected_profit_percent

            from ba2_common.core.types import OrderRecommendation
            if self.expert_recommendation.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                new_target_price = base_price * (1 + expected_profit / 100)
            elif self.expert_recommendation.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                new_target_price = base_price * (1 - expected_profit / 100)
            else:
                logger.debug(f"Recommendation action is HOLD, cannot calculate target")
                self.calculated_value = None
                return False

            # Calculate percent from open price to expert target
            percent_open_to_target = ((new_target_price - open_price) / open_price) * 100

            self.calculated_value = percent_open_to_target

            logger.info(f"Percent open-to-target for {self.instrument_name}: open=${open_price:.2f}, target=${new_target_price:.2f} (base=${base_price:.2f}, profit={expected_profit:.1f}%), delta={percent_open_to_target:+.2f}%")

            return self.operator_func(percent_open_to_target, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating percent open-to-target condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return f"Check if percent from open price to new expert target for {self.instrument_name} is {self.operator_str} {self.value}%"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


def _get_transaction_for_order(existing_order):
    """Look up the Transaction linked to existing_order (None if not found)."""
    from ba2_common.core.models import Transaction

    transaction_id = getattr(existing_order, 'transaction_id', None)
    if not transaction_id:
        logger.warning(f"Order {existing_order.id} has no transaction_id — cannot compute P&L via transaction")
        return None

    try:
        from ba2_common.core.trade_store import get_or_none
        transaction = get_or_none(Transaction, transaction_id)
    except Exception as e:
        absorb_if_benign(e)
        logger.error(f"Error fetching transaction {transaction_id}: {e}", exc_info=True)
        return None

    if not transaction:
        logger.warning(f"Transaction {transaction_id} not found for order {existing_order.id}")
        return None

    return transaction


def _get_pnl_via_transaction(existing_order, current_price) -> Optional[Dict]:
    """
    Look up the Transaction linked to existing_order and calculate P&L using
    TransactionHelper.calculate_pnl — the same formula as the Live Trades page.
    Returns the pnl dict {'amount', 'percent'} or None on failure.
    """
    from ba2_common.core.TransactionHelper import TransactionHelper

    transaction = _get_transaction_for_order(existing_order)
    if transaction is None:
        return None

    return TransactionHelper.calculate_pnl(transaction, current_price)


def _get_option_pnl_via_transaction(account, existing_order) -> Optional[Dict]:
    """
    P&L of an OPTION position, priced off the option premium and scaled by the
    contract multiplier.

    For an option transaction open_price is the per-share PREMIUM, so comparing
    it against the underlying share price (what get_current_price() returns for
    the underlying symbol) overstates P&L by orders of magnitude. Instead the
    current premium comes from the account's option quote: long (BUY) positions
    mark at the bid, short (SELL) at the ask, each falling back to last when
    that side of the quote is missing. Returns the pnl dict {'amount', 'percent'}
    or None when no premium or multiplier is obtainable (never a fabricated price).
    """
    from ba2_common.core.TransactionHelper import TransactionHelper
    from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
    from ba2_common.core.types import OrderDirection

    if not isinstance(account, OptionsAccountInterface):
        logger.warning(f"Account does not support options; cannot compute option P&L for order {existing_order.id}")
        return None

    transaction = _get_transaction_for_order(existing_order)
    if transaction is None:
        return None

    try:
        quote = account.get_option_quote(existing_order.contract_symbol)
    except Exception as e:
        absorb_if_benign(e)
        logger.error(f"Error fetching option quote for {existing_order.contract_symbol}: {e}", exc_info=True)
        return None
    if quote is None:
        logger.warning(f"No option quote for {existing_order.contract_symbol} — cannot compute option P&L")
        return None

    if transaction.side == OrderDirection.BUY:
        current_premium = quote.bid if quote.bid is not None else quote.last
    else:
        current_premium = quote.ask if quote.ask is not None else quote.last
    if current_premium is None:
        logger.warning(f"Option quote for {existing_order.contract_symbol} has no usable premium (bid/ask/last all None)")
        return None

    # The multiplier is carried from the originating order onto the transaction
    # at creation (100 for standard options); refuse to guess when it is missing.
    multiplier = transaction.multiplier or existing_order.multiplier
    if not multiplier:
        logger.warning(f"No contract multiplier on transaction {transaction.id} or order {existing_order.id} — cannot compute option P&L")
        return None

    return TransactionHelper.calculate_option_pnl(transaction, current_premium, multiplier)


def _get_spread_pnl_via_transaction(account, existing_order) -> Optional[Dict]:
    """
    P&L of a MULTI-LEG option structure (spread/strangle/condor/butterfly/...), priced
    off the structure's NET premium.

    The parent order of a multi-leg combo has asset_class OPTION but NO contract_symbol
    (the contract lives on each child leg), so the single-leg path
    (_get_option_pnl_via_transaction) does not apply — and the legacy equity path
    compared the UNDERLYING price against the parent's net-premium open_price, producing
    astronomic percentages (~+4900% for a $3.75 debit on a $190 stock, ~-7500% for a
    credit) that fired any TP/SL on the FIRST evaluation (the B9 defect: debit spreads
    TP'd after 1 bar at a real +1-12%; credit spreads could never TP and any SL fired
    instantly).

    The P&L is computed from the transaction's PER-CONTRACT view over EVERY executed
    option order (entry legs, MLEG-close legs, standalone single-leg closes, synthetic
    expiry closes):
        amount = cash_collected + cost_to_flatten_held_legs
    where cash_collected is the signed premium cash of all executed fills (sells +,
    buys −) — so a leg closed individually mid-life contributes its REALIZED P&L — and
    the still-held contracts are marked to flatten from the account's option quotes
    exactly like the single-leg path (long at bid, short at ask, last fallback). For an
    untouched structure this reduces to (net_current − open_net) x qty x multiplier with
    net_current = Σ sign x current_premium x leg_ratio. The parent transaction's
    open_price is the entry net premium per structure (positive = debit, negative =
    credit — normalised here via the parent's side, so a stored absolute value prices
    identically). Then:
        percent = amount / (|open_net| x |qty| x multiplier) x 100
    which reduces to "% of credit captured" for a SELL parent (net premium halving =
    +50%) and to the debit multiple for a BUY parent. Returns None (decline to
    evaluate — never a fabricated number) when a held-leg quote/multiplier is missing,
    no executed option orders exist, the structure is already flat (nothing left to
    manage), or the entry net premium is ~0 (even-money structure: the percent basis is
    undefined).
    """
    from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
    from ba2_common.core.trade_store import orders_where
    from ba2_common.core.types import AssetClass, OrderDirection, OrderStatus

    if not isinstance(account, OptionsAccountInterface):
        logger.warning(f"Account does not support options; cannot compute structure P&L for order {existing_order.id}")
        return None

    transaction = _get_transaction_for_order(existing_order)
    if transaction is None:
        return None

    executed = OrderStatus.get_executed_statuses()
    cash_collected = 0.0          # signed premium cash per share: sells +, buys −
    remaining: Dict[str, float] = {}  # contract_symbol -> signed qty (BUY +)
    for o in orders_where(transaction_id=transaction.id):
        if getattr(o, "asset_class", None) != AssetClass.OPTION or not o.contract_symbol:
            continue
        if o.status not in executed:
            continue
        if o.open_price is None:
            logger.warning(f"Executed option order {o.id} ({o.contract_symbol}) has no fill price — cannot compute structure P&L")
            return None
        o_qty = float(o.filled_qty or o.quantity or 0.0)
        if o_qty <= 0:
            continue
        sign = 1.0 if o.side == OrderDirection.BUY else -1.0
        cash_collected += -sign * float(o.open_price) * o_qty
        remaining[o.contract_symbol] = remaining.get(o.contract_symbol, 0.0) + sign * o_qty

    if not remaining:
        logger.warning(f"No executed option legs for multi-leg parent order {existing_order.id} — cannot compute structure P&L")
        return None

    structures = abs(float(existing_order.quantity or 0.0))
    if structures <= 0:
        logger.warning(f"Multi-leg parent order {existing_order.id} has no structure quantity — cannot compute structure P&L")
        return None

    # Signed cash inflow of flattening every still-held contract at current quotes.
    flatten_cash = 0.0
    any_held = False
    for contract, net in remaining.items():
        if abs(net) < 1e-9:
            continue
        any_held = True
        try:
            quote = account.get_option_quote(contract)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error fetching option quote for leg {contract}: {e}", exc_info=True)
            return None
        if quote is None:
            logger.warning(f"No option quote for leg {contract} — cannot compute structure P&L")
            return None
        if net > 0:  # long leg: mark at the bid (what selling it back yields)
            leg_premium = quote.bid if quote.bid is not None else quote.last
        else:        # short leg: mark at the ask (what buying it back costs)
            leg_premium = quote.ask if quote.ask is not None else quote.last
        if leg_premium is None:
            logger.warning(f"Option quote for leg {contract} has no usable premium (bid/ask/last all None)")
            return None
        # Flatten trade of signed qty -net at the mark: long net>0 -> sell -> +net*prem;
        # short net<0 -> buy back -> net*prem (negative cash). One expression covers both.
        flatten_cash += net * leg_premium

    if not any_held:
        # Every leg already resolved individually — nothing left to manage; the
        # transaction closes itself via refresh (per-contract balance).
        return None

    multiplier = transaction.multiplier or existing_order.multiplier
    if not multiplier:
        logger.warning(f"No contract multiplier on transaction {transaction.id} or order {existing_order.id} — cannot compute structure P&L")
        return None

    open_net = abs(float(transaction.open_price or 0.0))
    if transaction.side != OrderDirection.BUY:
        open_net = -open_net
    if abs(open_net) < 1e-9:
        logger.warning(f"Even-money / zero net premium on multi-leg parent order {existing_order.id} — structure P&L% undefined")
        return None

    qty = abs(float(transaction.quantity or 0.0)) or structures
    pnl_amount = (cash_collected + flatten_cash) * multiplier
    pnl_pct = pnl_amount / (abs(open_net) * qty * multiplier) * 100
    return {'amount': round(pnl_amount, 2), 'percent': round(pnl_pct, 4)}


def _get_pnl_for_condition(condition) -> Optional[Dict]:
    """
    P&L of the condition's existing_order: single-leg option orders are priced off the
    option premium (see _get_option_pnl_via_transaction), multi-leg option structures
    off the structure's net premium (see _get_spread_pnl_via_transaction), equity
    orders off the instrument's current price (legacy behavior, unchanged).
    """
    from ba2_common.core.types import AssetClass

    existing_order = condition.existing_order
    if getattr(existing_order, 'asset_class', None) == AssetClass.OPTION:
        if existing_order.contract_symbol:
            # A ROLLED short put (design 2026-12-15 csp-roll §7): the entry order's contract is
            # FLAT, so the position is priced the way a structure is -- every executed leg's
            # cash plus the held put marked to flatten, over the ORIGINAL credit. Only a
            # cash-secured put entry is asked (its own option_strategy), so no other single-leg
            # position reads anything new.
            if getattr(existing_order, "option_strategy", None) == "cash_secured_put":
                from ba2_common.core.OptionRiskManagement import is_rolled_short_put
                if is_rolled_short_put(_get_transaction_for_order(existing_order)):
                    return _get_spread_pnl_via_transaction(condition.account, existing_order)
            return _get_option_pnl_via_transaction(condition.account, existing_order)
        return _get_spread_pnl_via_transaction(condition.account, existing_order)

    current_price = condition.get_current_price()
    if current_price is None:
        return None

    return _get_pnl_via_transaction(existing_order, current_price)


class ProfitLossAmountCondition(CompareCondition):
    """Compare profit/loss amount using the same formula as the Live Trades page."""

    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                self.calculated_value = None
                return False

            pnl = _get_pnl_for_condition(self)
            if pnl is None:
                self.calculated_value = None
                return False

            self.calculated_value = pnl['amount']
            return self.operator_func(pnl['amount'], self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating profit loss amount condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return f"Check if profit/loss amount for {self.instrument_name} is {self.operator_str} ${self.value}"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"${self.calculated_value:.2f}"


class ProfitLossPercentCondition(CompareCondition):
    """Compare profit/loss percentage using the same formula as the Live Trades page."""

    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                self.calculated_value = None
                return False

            pnl = _get_pnl_for_condition(self)
            if pnl is None:
                self.calculated_value = None
                return False

            self.calculated_value = pnl['percent']
            return self.operator_func(pnl['percent'], self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating profit loss percent condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return f"Check if profit/loss percentage for {self.instrument_name} is {self.operator_str} {self.value}%"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}%"


class LossPctOfMaxLossCondition(CompareCondition):
    """Unrealized LOSS as a percentage of the position's persisted DEFINED maximum loss.

    value = -pnl_amount / (max_loss_per_contract x contracts) x 100 -- POSITIVE while
    losing, +100 when the whole defined risk is gone, NEGATIVE while profitable (so a
    ``>`` stop can never fire on a winner). Scale-free by construction: the denominator
    carries the same contract count the P&L already does, so 1 contract and 5 read the
    same percentage -- the property a %-of-credit stop (``opt_sl``) does not have.

    THE DENOMINATOR IS READ BACK, NEVER RECONSTRUCTED. ``TradeActions._submit_option_order``
    persisted ``max_loss_per_contract`` onto the parent order's ``data`` beside
    ``option_reserve`` (design 2026-08-29 S8.2), and ONLY when ``option_payoff.max_loss``
    returned MEASURED. A structure with no measured max loss (a short call; a broken
    quote) has NO key, which is "contracts that support it" enforced by the data: this
    condition then refuses to evaluate rather than special-casing structure shapes here.

    UNKNOWN NEVER FIRES -- the ``DaysToExpiryCondition`` discipline. An absent key, a
    zero/negative/stringly-typed/NaN persisted value, an unknowable contract count, or a
    P&L that cannot be resolved each leave ``calculated_value`` None and ``evaluate()``
    False for EVERY operator. The two defaults specifically refused:

    * absence read as some number -> a stop fires on a position whose risk was never
      measured (the worst available failure: it closes positions on sight);
    * unevaluable read as 0 % -> any ``<`` gate fires for every position we merely
      failed to price, while looking configured.
    """

    def _defined_risk_dollars(self) -> Optional[float]:
        """``max_loss_per_contract x contracts`` in dollars, or None -- no measurement.

        The number-or-None reading reuses ``option_payoff._numeric``, the module rule for
        "is this a usable quantity" (rejects bool, str, NaN, infinity) -- the persisted
        value must never be *parsed* into firing, only read.
        """
        from ba2_common.core.option_payoff import _numeric

        order = self.existing_order
        data = getattr(order, "data", None)
        per_contract = _numeric((data or {}).get("max_loss_per_contract"))
        if per_contract is None or per_contract <= 0:
            return None
        contracts = _numeric(getattr(order, "filled_qty", None))
        if contracts is None or contracts == 0:
            contracts = _numeric(getattr(order, "quantity", None))
        if contracts is None or contracts == 0:
            return None
        return per_contract * abs(contracts)

    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                self.calculated_value = None
                return False

            # Denominator FIRST: it is a pure row read, while the P&L fetches option
            # quotes -- and a structure that never persisted a max loss should cost
            # nothing per bar.
            denominator = self._defined_risk_dollars()
            if denominator is None:
                self.calculated_value = None
                return False

            pnl = _get_pnl_for_condition(self)
            if pnl is None:
                self.calculated_value = None
                return False

            self.calculated_value = -pnl['amount'] / denominator * 100.0
            return self.operator_func(self.calculated_value, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating loss_pct_of_max_loss condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if unrealized loss for {self.instrument_name} is "
                f"{self.operator_str} {self.value}% of the structure's max loss")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}% of max loss"


class ProfitMultipleOfPremiumCondition(CompareCondition):
    """Current structure value as a MULTIPLE of the entry premium paid (LONG/debit only).

    value = current_structure_value / entry_premium. ``_get_pnl_for_condition`` (single-leg
    via ``TransactionHelper.calculate_option_pnl``, multi-leg via
    ``_get_spread_pnl_via_transaction``) already computes ``pnl_pct = pnl_amount /
    (entry_premium x contracts x multiplier) x 100`` for both paths, and
    ``current_structure_value = entry_premium + pnl_amount / (contracts x multiplier)``, so:

        multiple = current_structure_value / entry_premium = 1 + pnl_pct / 100

    SCALE-FREE by the same construction as ``LossPctOfMaxLossCondition``: the denominator
    the P&L machinery divides by already carries the same contract count the numerator
    does, so 1 contract and 5 contracts read the identical multiple.

    A "multiple of premium PAID" is only a coherent number for a DEBIT entry (a long
    option, or a net-debit spread) -- there is no such multiple for a credit RECEIVED. The
    persisted ``open_price`` is always an absolute magnitude (see
    ``_get_spread_pnl_via_transaction``'s docstring: "a stored absolute value prices
    identically"); the SIGN lives entirely in ``transaction.side`` -- BUY == debit ==
    positive premium, SELL == credit == negative. So this condition refuses to evaluate,
    NEVER firing in EITHER operator direction, whenever the transaction is not a BUY.
    That check is a pure row read, done BEFORE the P&L fetch (which hits live option
    quotes) -- mirroring ``LossPctOfMaxLossCondition``'s "denominator first" ordering, so a
    credit structure costs nothing extra per bar.

    UNKNOWN NEVER FIRES -- the ``DaysToExpiryCondition``/``LossPctOfMaxLossCondition``
    discipline. No ``existing_order``, no resolvable transaction, a credit (SELL) entry, or
    a P&L ``_get_pnl_for_condition`` cannot resolve (missing quote, missing multiplier, an
    already-flat structure) each leave ``calculated_value`` None and ``evaluate()`` False
    for EVERY operator. The two defaults specifically refused:

    * a credit structure reads as firing (denominator sign mishandled) -> a TP fires on a
      position that never paid a premium to be "worth a multiple of";
    * unevaluable read as 0 -> ``profit_multiple_of_premium < N`` fires on sight for any
      position we merely failed to price.

    This is a PROFIT-side gate (like ``profit_loss_percent``'s ``>`` reading), never a
    stop -- see ``TradeActionEvaluator._LOSS_SIDE_STOP_OPERATORS``, which deliberately
    omits it so a rule naming this field classifies DISCRETIONARY, not forced.
    """

    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                self.calculated_value = None
                return False

            from ba2_common.core.types import OrderDirection

            transaction = _get_transaction_for_order(self.existing_order)
            if transaction is None:
                self.calculated_value = None
                return False

            # Side FIRST -- a pure row read, cheaper than the option-quote fetch
            # _get_pnl_for_condition does, and a credit entry never qualifies.
            if transaction.side != OrderDirection.BUY:
                self.calculated_value = None
                return False

            pnl = _get_pnl_for_condition(self)
            if pnl is None:
                self.calculated_value = None
                return False

            self.calculated_value = 1.0 + pnl['percent'] / 100.0
            return self.operator_func(self.calculated_value, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating profit_multiple_of_premium condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if current value for {self.instrument_name} is "
                f"{self.operator_str} {self.value}x the entry premium paid")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}x"


# Confidence Condition Implementation
class ConfidenceCondition(CompareCondition):
    """Compare expert confidence value."""
    def evaluate(self) -> bool:
        try:
            confidence = getattr(self.expert_recommendation, 'confidence', None)
            if confidence is None:
                logger.debug(f"No confidence value available for {self.instrument_name}")
                self.calculated_value = None
                return False
            
            self.calculated_value = confidence  # Store calculated value
            return self.operator_func(confidence, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating confidence condition: {e}", exc_info=True)
            return False
    def get_description(self) -> str:
        return f"Check if expert confidence for {self.instrument_name} is {self.operator_str} {self.value}"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.1f}%"


class DaysOpenedCondition(CompareCondition):
    """Compare time since the position was opened (in days).

    The reference "now" is the recommendation's ``created_at`` (the SIMULATED as-of bar
    in a backtest, ≈ wall-clock in live) — NOT ``datetime.now()`` — so the value is
    correct under the backtest clock and never leaks wall time (mirrors the sibling
    ``DaysSinceLastCloseCondition``).

    The OPEN reference is the transaction's ``open_date`` (sim-stamped by the backtest
    account on OPEN; real-time in live), looked up via the entry order's
    ``transaction_id``. It falls back to ``existing_order.created_at`` only when no
    sim-stamped ``open_date`` is available, since the order row's ``created_at`` is
    wall-clock and would collapse ``days_opened`` to ~0 in a backtest.
    """

    def _open_reference(self) -> Optional[datetime]:
        """Sim-correct open time: transaction.open_date, else order.created_at."""
        txn_id = getattr(self.existing_order, "transaction_id", None)
        if txn_id is not None:
            try:
                # Repository, not session.get(): the transaction lives in the in-memory store
                # during a RAM-only backtest, where a raw lookup returns None and would silently
                # fall back to the order's wall-clock created_at (collapsing days_opened to ~0).
                from ba2_common.core.trade_repository import get_trade_repository
                txn = get_trade_repository().transaction(txn_id)
                open_date = txn.open_date if txn is not None else None
                if open_date is not None:
                    return open_date
            except Exception as e:  # noqa: BLE001
                absorb_if_benign(e)
                logger.debug(f"DaysOpenedCondition: open_date lookup failed for "
                             f"transaction {txn_id}: {e}")
        return self.existing_order.created_at

    def evaluate(self) -> bool:
        try:
            if not self.existing_order or not self.existing_order.created_at:
                self.calculated_value = None
                return False

            # Sim-aware "now": the recommendation's as-of bar in a backtest, wall-clock
            # in live. Falls back to wall-clock only if no recommendation timestamp.
            now = getattr(self.expert_recommendation, "created_at", None) or replay_now()
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)

            opened_at = self._open_reference()
            if opened_at is None:
                self.calculated_value = None
                return False
            if opened_at.tzinfo is None:
                opened_at = opened_at.replace(tzinfo=timezone.utc)

            days_opened = (now - opened_at).total_seconds() / 86400  # 86400 seconds in a day

            self.calculated_value = days_opened  # Store calculated value

            return self.operator_func(days_opened, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating days opened condition: {e}", exc_info=True)
            self.calculated_value = None
            return False
    
    def get_description(self) -> str:
        """Get description of days opened condition."""
        return f"Check if days since {self.instrument_name} order was opened is {self.operator_str} {self.value} days"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.1f} days"


class DaysSinceLastCloseCondition(CompareCondition):
    """Calendar days since this expert last CLOSED a transaction on the symbol.

    A cooldown gate: pair with ``>`` so an entry is allowed only once enough days have
    elapsed since the last exit on the symbol (stops re-buying the same name immediately
    after every close). ``_profit_sign`` narrows WHICH close counts:
        0  -> any close,  +1 -> only a profitable close,  -1 -> only a losing close.

    The reference "now" is the recommendation's ``created_at`` (the simulated as-of bar in a
    backtest, ≈ wall-clock in live) — NOT ``datetime.now()`` — so the value is correct under
    the backtest clock and never leaks wall time. When no qualifying close exists the value is
    a large sentinel (1e9) so a ">" cooldown passes (no prior trade -> entry allowed).

    That sentinel is ONLY for a KNOWABLE "never closed". If a close exists but cannot be
    classified — no P&L to read its profit sign from, or no ``close_date`` to age it — the
    condition goes UNEVALUABLE (``calculated_value = None``, ``evaluate()`` False) instead.
    Reusing 1e9 there answers "infinitely long ago" to a question nobody measured, and the
    cooldown then never fires.
    """

    _profit_sign = 0  # 0=any, +1=profitable only, -1=losing only

    def evaluate(self) -> bool:
        try:
            from ba2_common.core.trade_repository import get_trade_repository

            expert_id = getattr(self.expert_recommendation, "instance_id", None)
            now = getattr(self.expert_recommendation, "created_at", None) or replay_now()
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)

            # MEASURED FAILURE (2026-07-30): this used a raw select(Transaction), which the
            # in-memory backtest store does not serve — with a close 3 days old and a ">15 day"
            # cooldown it returned the 1e9 "never closed" sentinel, so the gate was INERT for
            # every GA trial and the optimizer tuned a gene that did nothing. Live (SQLite) the
            # gate DID fire, so a deployed config behaved unlike its own backtest: the same
            # genome scored 103 trades / 17.55% annualised in-memory vs 169 / 0.20% on disk.
            from ba2_common.core.trade_repository import LAST_CLOSE_UNCLASSIFIABLE

            most_recent, reason = get_trade_repository().last_closed_transaction_with_reason(
                expert_id=expert_id, symbol=self.instrument_name,
                profit_sign=self._profit_sign,
            )

            if most_recent is None:
                if reason == LAST_CLOSE_UNCLASSIFIABLE:
                    # "COULD NOT DETERMINE" IS NOT "NEVER CLOSED". The 1e9 sentinel says
                    # "infinitely long ago", which makes a ">N day" cooldown pass — so a
                    # close the repository could not classify (no close price recorded, so
                    # no profit sign; or no close_date, so no age) silently DISABLED the
                    # gate. The sentinel is only honest for a knowable "never". Go
                    # unevaluable instead of inventing a measurement.
                    logger.error(
                        f"days-since-last-close for {self.instrument_name}: a close EXISTS "
                        f"but cannot be classified (profit_sign={self._profit_sign}); the "
                        f"cooldown is UNDETERMINABLE. Not using the 'never closed' sentinel "
                        f"— that would silently pass the gate."
                    )
                    self.calculated_value = None
                    return False
                self.calculated_value = 1e9  # never closed (qualifying) -> "infinitely" long ago
                return self.operator_func(self.calculated_value, self.value)

            close_date = most_recent.close_date
            if close_date.tzinfo is None:
                close_date = close_date.replace(tzinfo=timezone.utc)
            days = max((now - close_date).total_seconds() / 86400.0, 0.0)
            self.calculated_value = days
            return self.operator_func(days, self.value)
        except Exception as e:  # noqa: BLE001
            absorb_if_benign(e)
            logger.error(f"Error evaluating days-since-last-close for {self.instrument_name}: {e}",
                         exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        kind = {0: "", 1: " profitable", -1: " losing"}[self._profit_sign]
        return (f"Check if days since {self.instrument_name}'s last{kind} close is "
                f"{self.operator_str} {self.value} days")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        if self.calculated_value >= 1e9:
            return "no prior close"
        return f"{self.calculated_value:.1f} days"


class DaysSinceLastProfitableCloseCondition(DaysSinceLastCloseCondition):
    """Calendar days since this expert last closed the symbol for a PROFIT (pnl > 0)."""
    _profit_sign = 1


class DaysSinceLastLosingCloseCondition(DaysSinceLastCloseCondition):
    """Calendar days since this expert last closed the symbol for a LOSS (pnl < 0)."""
    _profit_sign = -1


class InstrumentAccountShareCondition(CompareCondition):
    """Compare current instrument value as percentage of expert virtual equity."""
    
    def evaluate(self) -> bool:
        try:
            # Get current position value
            position_value = self._get_instrument_position_value()
            if position_value is None:
                logger.debug(f"No position value available for {self.instrument_name}")
                self.calculated_value = None
                return False
            
            # Get expert virtual equity
            virtual_equity = self._get_expert_virtual_equity()
            if virtual_equity is None or virtual_equity <= 0:
                logger.error(f"Invalid virtual equity for expert {self.expert_recommendation.instance_id} ({self.instrument_name}): virtual_equity={virtual_equity}")
                self.calculated_value = None
                return False
            
            # Calculate share percentage
            share_percent = (position_value / virtual_equity) * 100.0
            
            self.calculated_value = share_percent  # Store calculated value
            
            logger.debug(f"Instrument {self.instrument_name} share: {share_percent:.2f}% "
                        f"(position_value=${position_value:.2f}, virtual_equity=${virtual_equity:.2f})")
            
            return self.operator_func(share_percent, self.value)
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating instrument account share condition: {e}", exc_info=True)
            return False
    
    def _get_instrument_position_value(self) -> Optional[float]:
        """
        Get this expert's share of the instrument's market value.

        Uses the expert's own OPENED transactions (not the broker-level position)
        to avoid counting shares held by other experts.
        """
        try:
            expert_instance_id = self.expert_recommendation.instance_id

            from ba2_common.core.trade_repository import get_trade_repository

            # Repository, not a raw select(): blind to the in-memory BT store otherwise, which
            # would report a 0% instrument share for every position in a backtest.
            transactions = get_trade_repository().open_transactions(
                expert_id=expert_instance_id, symbol=self.instrument_name,
            )

            if not transactions:
                return 0.0

            total_qty = sum(abs(t.quantity) for t in transactions if t.quantity)
            if total_qty == 0:
                return 0.0

            current_price = self.get_current_price()
            if current_price is None:
                logger.error(f"Cannot get current price for {self.instrument_name}")
                return None

            return total_qty * current_price

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error getting instrument position value: {e}", exc_info=True)
            return None

    def _get_expert_virtual_equity(self) -> Optional[float]:
        """
        Get expert's total virtual equity (allocated capital, not just free cash).

        Uses get_virtual_balance() = tradable balance × virtual_equity_pct so that
        a fully-invested expert still has a sensible denominator.
        """
        try:
            expert_instance_id = self.expert_recommendation.instance_id

            from ba2_common.core.instance_resolver import get_instance_resolver
            expert = get_instance_resolver().get_expert_instance(expert_instance_id)
            if not expert:
                logger.error(f"Expert instance {expert_instance_id} not found")
                return None

            virtual_balance = expert.get_virtual_balance()
            if virtual_balance is None:
                logger.error(f"Could not get virtual balance for expert {expert_instance_id}")
                return None

            return virtual_balance

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error getting expert virtual equity: {e}", exc_info=True)
            return None
    
    def get_description(self) -> str:
        return f"Check if {self.instrument_name} position value as % of expert virtual equity is {self.operator_str} {self.value}%"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}%"


# Option-related Conditions

class PercentBelowRecentHighCondition(CompareCondition):
    """Compare how far (in percent) the current price is below the recent high.

    Calculates: (recent_high - current_price) / recent_high * 100
    A larger positive value means a deeper pullback from the recent high.
    Useful for "buy the dip" option entries.
    """

    RECENT_WINDOW = 20  # bars (days) used to compute the recent high

    def evaluate(self) -> bool:
        try:
            current_price = self.get_current_price()
            if current_price is None:
                logger.error(f"Cannot get current price for {self.instrument_name}")
                self.calculated_value = None
                return False

            # CLAMP THE FETCH TO THE EVALUATION BAR. Without end_date the backtest's
            # MemoizedOHLCVProvider — which discards lookback_days — returns the ENTIRE
            # [start - warmup, run end] window, so tail(RECENT_WINDOW) below was the high of
            # the last 20 days of the whole RUN: a number out of the simulated future that
            # fabricates dips that never happened. ``_finished_measure`` clamps the fetch
            # (``_as_of_fetch_end``) and memoises the high per symbol per session.
            def _high(df):
                if df is None or df.empty:
                    logger.warning(f"No OHLCV data for {self.instrument_name}")
                    return None
                high = float(df.tail(self.RECENT_WINDOW)["High"].max())
                if high <= 0:
                    logger.warning(f"Invalid recent high for {self.instrument_name}: {high}")
                    return None
                return high

            recent_high, clock_ok = self._finished_measure(
                f"high{self.RECENT_WINDOW}", self.RECENT_WINDOW * 2 + 10, _high)
            if not clock_ok or recent_high is None:
                self.calculated_value = None
                return False

            self.calculated_value = (recent_high - current_price) / recent_high * 100

            logger.info(
                f"Percent below recent high for {self.instrument_name}: "
                f"current=${current_price:.2f}, recent_high=${recent_high:.2f}, "
                f"below={self.calculated_value:+.2f}%")

            return self.operator_func(self.calculated_value, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating percent below recent high condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} is {self.operator_str} {self.value}% "
                f"below its recent {self.RECENT_WINDOW}-day high")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class _PullbackHistoryCondition(CompareCondition):
    """Base of the pullback entry gates (goal2027 design 2026-11-10, part 3): reads the FINISHED
    daily closes through the clamped OHLCV provider (``_as_of_fetch_end``, as
    ``PercentBelowRecentHighCondition``) and "now" from the ACCOUNT price, never from a bar.

    Missing or too-short history, a corrupt close or an unreadable clock leave
    ``calculated_value`` None and the condition False for every operator (UNKNOWN, never a
    default value).
    """

    #: Closes the measurement needs, and the calendar-day fetch that covers them with margin.
    MIN_CLOSES = 0
    LOOKBACK_DAYS = 0

    def _finished_close_measure(self, measure: str, compute_from_closes):
        """``(value, ok)`` of ``compute_from_closes(closes)`` over the finished daily closes,
        memoised per symbol per session (``_finished_measure``). ``value`` None = UNKNOWN."""
        def _compute(df):
            if df is None or df.empty or "Close" not in df:
                logger.warning(f"No OHLCV data for {self.instrument_name}")
                return None
            closes = df["Close"].to_numpy(dtype=float)
            if len(closes) < self.MIN_CLOSES:
                logger.warning(f"Only {len(closes)} finished daily closes for {self.instrument_name}; "
                               f"{type(self).__name__} needs {self.MIN_CLOSES}")
                return None
            if not np.isfinite(closes).all() or (closes <= 0).any():
                logger.warning(f"Invalid close in the history of {self.instrument_name}")
                return None
            return compute_from_closes(closes)

        return self._finished_measure(measure, self.LOOKBACK_DAYS, _compute)


class PullbackRsiCondition(_PullbackHistoryCondition):
    """Wilder RSI(``PERIOD``) of the finished daily closes (shared ``ba2_common.core.rsi``).

    One subclass per period (2-5): a rule leaf carries no second parameter, so the period is
    part of the field name (``pullback_rsi_<n>``). An RSI that is undefined (no price change in
    the whole history) is UNKNOWN.
    """

    PERIOD = 0
    RSI_WINDOW = 100      # bound the recursion: a backtest's memoized provider ignores lookback_days
    MIN_CLOSES = 60       # decay of the recursion's seed: 0.8**60 is negligible even at period 5
    LOOKBACK_DAYS = 150

    def evaluate(self) -> bool:
        try:
            def _rsi(closes):
                try:
                    return float(wilder_rsi(closes[-self.RSI_WINDOW:], self.PERIOD))
                except ValueError as e:
                    logger.warning(f"RSI({self.PERIOD}) undefined for {self.instrument_name}: {e}")
                    return None

            value, ok = self._finished_close_measure(f"rsi{self.PERIOD}w{self.RSI_WINDOW}", _rsi)
            if not ok or value is None:
                self.calculated_value = None
                return False
            self.calculated_value = value
            logger.info(f"RSI({self.PERIOD}) for {self.instrument_name}: {self.calculated_value:.2f}")
            return self.operator_func(self.calculated_value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating pullback RSI condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if the RSI({self.PERIOD}) of {self.instrument_name} is "
                f"{self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.1f}"


class PullbackRsi2Condition(PullbackRsiCondition):
    PERIOD = 2


class PullbackRsi3Condition(PullbackRsiCondition):
    PERIOD = 3


class PullbackRsi4Condition(PullbackRsiCondition):
    PERIOD = 4


class PullbackRsi5Condition(PullbackRsiCondition):
    PERIOD = 5


class PriceVsSma200Condition(_PullbackHistoryCondition):
    """(current price - SMA200) / SMA200 * 100: the SMA200 is the mean of the last 200 FINISHED
    daily closes, the price is the ACCOUNT's current price (the same call live and in a
    backtest). Fewer than 200 closes is UNKNOWN."""

    SMA_WINDOW = 200
    MIN_CLOSES = 200
    LOOKBACK_DAYS = 400

    def evaluate(self) -> bool:
        try:
            current_price = self.get_current_price()
            if current_price is None:
                logger.error(f"Cannot get current price for {self.instrument_name}")
                self.calculated_value = None
                return False
            sma, ok = self._finished_close_measure(
                f"sma{self.SMA_WINDOW}", lambda closes: float(closes[-self.SMA_WINDOW:].mean()))
            if not ok or sma is None:
                self.calculated_value = None
                return False
            self.calculated_value = (current_price - sma) / sma * 100
            logger.info(f"Price vs SMA200 for {self.instrument_name}: price=${current_price:.2f}, "
                        f"sma200=${sma:.2f}, diff={self.calculated_value:+.2f}%")
            return self.operator_func(self.calculated_value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating price vs SMA200 condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} is {self.operator_str} {self.value}% "
                f"from its 200-day average")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class PercentAboveRecentLowCondition(CompareCondition):
    """Compare how far (in percent) the current price is above the recent low.

    Calculates: (current_price - recent_low) / recent_low * 100
    A larger positive value means a stronger rebound from the recent low.
    """

    RECENT_WINDOW = 20  # bars (days) used to compute the recent low

    def evaluate(self) -> bool:
        try:
            current_price = self.get_current_price()
            if current_price is None:
                logger.error(f"Cannot get current price for {self.instrument_name}")
                self.calculated_value = None
                return False

            # CLAMP THE FETCH TO THE EVALUATION BAR — see PercentBelowRecentHighCondition.
            # Unclamped, tail(RECENT_WINDOW) reads the last 20 bars of the whole RUN.
            end_date, clock_ok = self._as_of_fetch_end()
            if not clock_ok:
                self.calculated_value = None
                return False

            # Resolve the OHLCV provider via the host-injected resolver
            # (ba2_common never imports ba2_providers).
            df = _history_ohlcv_provider(self.account).get_ohlcv_data(
                self.instrument_name, interval="1d", end_date=end_date,
                lookback_days=self.RECENT_WINDOW * 2 + 10)
            if df is None or df.empty:
                logger.warning(f"No OHLCV data for {self.instrument_name}")
                self.calculated_value = None
                return False

            recent_low = float(df.tail(self.RECENT_WINDOW)["Low"].min())
            if recent_low <= 0:
                logger.warning(f"Invalid recent low for {self.instrument_name}: {recent_low}")
                self.calculated_value = None
                return False

            self.calculated_value = (current_price - recent_low) / recent_low * 100

            logger.info(
                f"Percent above recent low for {self.instrument_name}: "
                f"current=${current_price:.2f}, recent_low=${recent_low:.2f}, "
                f"above={self.calculated_value:+.2f}%")

            return self.operator_func(self.calculated_value, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating percent above recent low condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} is {self.operator_str} {self.value}% "
                f"above its recent {self.RECENT_WINDOW}-day low")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class PriceVsTargetLowCondition(CompareCondition):
    """Compare current price vs. FMPRating's analyst LOW price target.

    Calculates: (current_price - target_low) / target_low * 100. Positive means price is
    ABOVE the low (most conservative) analyst estimate. Reads target_low from
    expert_recommendation.data["FMPRating"] (persisted by FMPRating.run_analysis for every
    recommendation) - decoupled from the expert's BUY/SELL/HOLD rating so an option entry can
    gate on price positioning independent of the directional signal.
    """

    def evaluate(self) -> bool:
        try:
            current_price = self.get_current_price()
            if current_price is None:
                self.calculated_value = None
                return False
            fmp_data = (self.expert_recommendation.data or {}).get("FMPRating") \
                if self.expert_recommendation is not None else None
            target_low = fmp_data.get("target_low") if fmp_data else None
            if target_low is None or target_low <= 0:
                self.calculated_value = None
                return False
            self.calculated_value = (current_price - target_low) / target_low * 100
            return self.operator_func(self.calculated_value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating price vs target low condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} price is {self.operator_str} {self.value}% "
                f"vs analyst LOW target")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class PriceVsTargetHighCondition(CompareCondition):
    """Compare current price vs. FMPRating's analyst HIGH price target.

    Calculates: (current_price - target_high) / target_high * 100. Positive means price is
    ABOVE the high (most bullish) analyst estimate - i.e. overextended even by the most
    optimistic analyst's number. This is the condition that lets an entry fire a bearish
    structure (e.g. a long put) purely on price positioning, regardless of whether the
    expert's own rating still says BUY.
    """

    def evaluate(self) -> bool:
        try:
            current_price = self.get_current_price()
            if current_price is None:
                self.calculated_value = None
                return False
            fmp_data = (self.expert_recommendation.data or {}).get("FMPRating") \
                if self.expert_recommendation is not None else None
            target_high = fmp_data.get("target_high") if fmp_data else None
            if target_high is None or target_high <= 0:
                self.calculated_value = None
                return False
            self.calculated_value = (current_price - target_high) / target_high * 100
            return self.operator_func(self.calculated_value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating price vs target high condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} price is {self.operator_str} {self.value}% "
                f"vs analyst HIGH target")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class PriceVsTargetConsensusCondition(CompareCondition):
    """Compare current price vs. FMPRating's analyst CONSENSUS (median) price target.

    Calculates: (current_price - target_consensus) / target_consensus * 100.
    """

    def evaluate(self) -> bool:
        try:
            current_price = self.get_current_price()
            if current_price is None:
                self.calculated_value = None
                return False
            fmp_data = (self.expert_recommendation.data or {}).get("FMPRating") \
                if self.expert_recommendation is not None else None
            target_consensus = fmp_data.get("target_consensus") if fmp_data else None
            if target_consensus is None or target_consensus <= 0:
                self.calculated_value = None
                return False
            self.calculated_value = (current_price - target_consensus) / target_consensus * 100
            return self.operator_func(self.calculated_value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating price vs target consensus condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} price is {self.operator_str} {self.value}% "
                f"vs analyst CONSENSUS target")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:+.2f}%"


class IVRankCondition(CompareCondition):
    """Compare the implied-volatility rank (0-100) of the underlying.

    IV rank is the percentile of the current ATM IV against the account's stored
    trailing ATM-IV history. Requires an options-capable account.
    """

    # Minimum trailing ATM-IV samples required to compute a rank. Lower than the
    # account default so a rank is available early in an instrument's history.
    IV_RANK_MIN_SAMPLES = 5

    #: Display-only reason the rank is unavailable (None when a rank exists or no reason is known).
    unavailable_reason: Optional[str] = None

    def evaluate(self) -> bool:
        self.unavailable_reason = None
        try:
            from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface

            if not isinstance(self.account, OptionsAccountInterface):
                logger.warning(
                    f"Account does not support options; cannot compute IV rank for "
                    f"{self.instrument_name}")
                self.calculated_value = None
                self.unavailable_reason = "account does not support options"
                return False

            rank = self.account.get_iv_rank(
                self.instrument_name, min_samples=self.IV_RANK_MIN_SAMPLES)
            if rank is None:
                logger.warning(f"IV rank unavailable for {self.instrument_name}")
                self.calculated_value = None
                try:
                    self.unavailable_reason = self.account.iv_rank_unavailable_reason(
                        self.instrument_name)
                except Exception as reason_err:  # display-only; must never break evaluation
                    logger.debug(f"iv_rank_unavailable_reason failed: {reason_err}")
                    self.unavailable_reason = None
                return False

            self.calculated_value = rank

            logger.info(f"IV rank for {self.instrument_name}: {rank:.1f}")

            return self.operator_func(rank, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating IV rank condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if the IV rank of {self.instrument_name} is "
                f"{self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            if self.unavailable_reason:
                return f"unavailable: {self.unavailable_reason}"
            return None
        return f"{self.calculated_value:.1f}"


class RelativeVolumeCondition(CompareCondition):
    """Current bar volume as a MULTIPLE of its own trailing average (1.0 == normal).

    ``calculated_value = volume[as-of bar] / mean(volume over the BASELINE_WINDOW bars BEFORE
    it)``. 2.0 means the name is trading at twice its recent pace — the classic unusual-
    activity / participation confirmation for an entry.

    THE UNDERLYING'S VOLUME, NOT A CONTRACT'S. Most individual option contracts print zero on
    most days (measured over 13.7M cached bars: p10=1, p25=3, p50=14 contracts/day, and that
    is only the rows that exist), so a contract-level ratio is undefined far more often than it
    is informative. The underlying always prints. (The contract-level equivalent worth having
    is volume / OPEN INTEREST, which this codebase cannot compute today: ``open_interest`` is
    NULL on every cached option row — see ``option_selector.passes_liquidity``.)

    THREE PROPERTIES THIS CONDITION MUST HAVE, each of which is a bug if lost:

    1. **The baseline EXCLUDES the current bar.** Include it and the average absorbs the very
       spike the gate exists to detect: a 10x day against a 20-bar window that contains it
       computes 10 / ((19 x 1 + 10) / 20) = 6.9, and the distortion grows exactly as the
       signal does. The slice is ``[-(W+1):-1]``.
    2. **The baseline does NOT reach forward.** The fetch is clamped to the evaluation bar via
       ``_as_of_fetch_end`` — the backtest's memoized provider DISCARDS ``lookback_days`` and
       would otherwise return the whole run window, i.e. an average computed from the
       simulated future. That exact lookahead was already found in
       ``percent_below_recent_high``.
    3. **Insufficient history or a zero-volume average is UNKNOWN, never 1.0.** Defaulting to
       "normal" makes the gate silently free-passing on every newly-listed symbol and on every
       symbol whose feed dropped out — and 1.0 is plausible enough that nobody would look.
       ``calculated_value`` stays None and ``evaluate()`` returns False for every operator.
    """

    #: Trailing bars averaged for the baseline (the current bar is NOT one of them).
    BASELINE_WINDOW = 20

    def evaluate(self) -> bool:
        try:
            # CLAMP THE FETCH TO THE EVALUATION BAR — see PercentBelowRecentHighCondition.
            end_date, clock_ok = self._as_of_fetch_end()
            if not clock_ok:
                self.calculated_value = None
                return False

            df = _history_ohlcv_provider(self.account).get_ohlcv_data(
                self.instrument_name, interval="1d", end_date=end_date,
                lookback_days=self.BASELINE_WINDOW * 2 + 10)
            if df is None or df.empty or "Volume" not in df:
                logger.warning(f"No OHLCV volume data for {self.instrument_name}")
                self.calculated_value = None
                return False

            volumes = df["Volume"]
            # INTRADAY BACKTEST CLOCK: the daily history is the FINISHED sessions only (the memoized
            # provider clamps it), so "the current bar" is not in it. Today's volume is what has
            # traded so far (the sum of the intraday bars ended at the decision), the baseline is
            # the last W finished sessions. Live reads today's forming daily bar the same way.
            # A daily clock / live keeps the as-of bar = last bar of the series.
            so_far = getattr(self.account, "intraday_volume_so_far", None)
            applicable, so_far_volume = so_far(self.instrument_name) if callable(so_far) else (False, None)
            if applicable:
                if so_far_volume is None:
                    logger.warning(f"No intraday volume so far for {self.instrument_name}")
                    self.calculated_value = None
                    return False
                if len(volumes) < self.BASELINE_WINDOW:
                    logger.warning(
                        f"Only {len(volumes)} finished sessions for {self.instrument_name}; "
                        f"relative volume needs {self.BASELINE_WINDOW}")
                    self.calculated_value = None
                    return False
                current = so_far_volume
                baseline = list(volumes.iloc[-self.BASELINE_WINDOW:])
            else:
                # W baseline bars PLUS the current one. A shorter history is UNKNOWN: averaging
                # whatever is there would compare a spike against two quiet days and call it 10x.
                if len(volumes) < self.BASELINE_WINDOW + 1:
                    logger.warning(
                        f"Only {len(volumes)} bars for {self.instrument_name}; "
                        f"relative volume needs {self.BASELINE_WINDOW + 1}")
                    self.calculated_value = None
                    return False
                current = volumes.iloc[-1]
                baseline = list(volumes.iloc[-(self.BASELINE_WINDOW + 1):-1])
            # A NaN anywhere in the window is UNKNOWN, not something to skip past: pandas'
            # mean() drops NaNs silently, so a window with 18 of 20 bars missing would average
            # the surviving two and report a confident ratio against them.
            if _is_missing(current) or any(_is_missing(v) for v in baseline):
                logger.warning(f"Missing volume bar(s) for {self.instrument_name}")
                self.calculated_value = None
                return False
            current = float(current)
            average = sum(float(v) for v in baseline) / len(baseline)
            # A zero (or negative) average is not "normal volume", it is no measurement at all:
            # a halted/unlisted name, or a feed that zero-filled the column.
            if average <= 0 or current < 0:
                logger.warning(
                    f"Unusable volume for {self.instrument_name}: current={current}, "
                    f"{self.BASELINE_WINDOW}-bar average={average}")
                self.calculated_value = None
                return False

            self.calculated_value = current / average

            logger.info(
                f"Relative volume for {self.instrument_name}: current={current:,.0f}, "
                f"{self.BASELINE_WINDOW}-bar average={average:,.0f}, "
                f"ratio={self.calculated_value:.2f}x")

            return self.operator_func(self.calculated_value, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating relative volume condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} volume is {self.operator_str} "
                f"{self.value}x its trailing {self.BASELINE_WINDOW}-bar average")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}x"


class IVToRealizedVolCondition(CompareCondition):
    """ATM implied volatility divided by the underlying's REALISED volatility.

    ``calculated_value = atm_iv / realized_vol``, both annualised fractions. This is the
    variance risk premium made explicit, and it is the actual edge in premium selling: you are
    paid IMPLIED and you pay out REALISED. A ratio of 1.3 means options are priced 30 % above
    what the stock has actually been doing; below 1.0 the options are cheap relative to the
    realised move, which is the long-premium case.

    Distinct from ``iv_rank``, which compares a symbol's IV to its OWN history: a name can sit
    at IV rank 90 and still be fairly priced if it is genuinely moving, and at rank 20 while
    still paying a fat premium over a dead tape.

    Realised vol is the annualised sample stdev of daily log returns over the
    ``REALIZED_WINDOW`` bars ending at the evaluation bar (the fetch is clamped by
    ``_as_of_fetch_end``, so it can never reach into the simulated future).

    UNKNOWN IS NEVER A NUMBER HERE, in either direction:

    * a non-options account, or no ATM IV, or an IV outside
      ``OptionsAccountInterface.plausible_atm_iv``'s 1 %-500 % band (the shared definition, so
      live and backtest cannot fork on it),
    * fewer than ``REALIZED_WINDOW + 1`` closes, or a non-positive close,
    * a realised vol below ``MIN_MEASURABLE_REALIZED_VOL``,

    all leave ``calculated_value`` None and make ``evaluate()`` False for every operator. The
    last one matters most: a near-zero denominator does not mean "options are infinitely rich",
    it means the tape was flat or the feed repeated a close, and dividing by it would hand a
    ``>`` gate a spectacular pass on exactly the names with no usable data.
    """

    #: Trading days of returns in the realised-vol estimate.
    REALIZED_WINDOW = 20
    #: Trading days per year, for annualising the daily stdev.
    TRADING_DAYS_PER_YEAR = 252
    #: Floor on a realised vol that can be a DENOMINATOR. Same reasoning (and same 1 %
    #: threshold) as MIN_PLAUSIBLE_ATM_IV: below this the number is a flat tape or a repeated
    #: close, not a measurement, and the ratio it produces is unbounded noise.
    MIN_MEASURABLE_REALIZED_VOL = 0.01

    def _atm_iv(self) -> Optional[float]:
        """The account's current ATM IV, validated by the SHARED plausibility bound."""
        from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface

        if not isinstance(self.account, OptionsAccountInterface):
            logger.warning(
                f"Account does not support options; cannot compute IV/realised vol for "
                f"{self.instrument_name}")
            return None
        return OptionsAccountInterface.plausible_atm_iv(
            self.account.get_atm_implied_volatility(self.instrument_name))

    def _realized_vol(self) -> Optional[float]:
        """Annualised realised volatility over the window ENDING at the evaluation bar."""
        import math as _math

        end_date, clock_ok = self._as_of_fetch_end()
        if not clock_ok:
            return None
        df = _history_ohlcv_provider(self.account).get_ohlcv_data(
            self.instrument_name, interval="1d", end_date=end_date,
            lookback_days=self.REALIZED_WINDOW * 2 + 10)
        if df is None or df.empty or "Close" not in df:
            logger.warning(f"No OHLCV close data for {self.instrument_name}")
            return None
        closes = df["Close"].iloc[-(self.REALIZED_WINDOW + 1):]
        # N returns need N+1 closes. Fewer is UNKNOWN, not a stdev over whatever exists:
        # a 3-bar sample's stdev is noise wearing a volatility's units.
        if len(closes) < self.REALIZED_WINDOW + 1:
            logger.warning(
                f"Only {len(closes)} closes for {self.instrument_name}; realised vol needs "
                f"{self.REALIZED_WINDOW + 1}")
            return None
        values = [float(c) for c in closes]
        if any(_is_missing(c) or c <= 0 for c in values):
            logger.warning(f"Non-positive or missing close for {self.instrument_name}")
            return None
        rets = [_math.log(values[i] / values[i - 1]) for i in range(1, len(values))]
        n = len(rets)
        mean = sum(rets) / n
        var = sum((r - mean) ** 2 for r in rets) / (n - 1)   # sample stdev (ddof=1)
        return _math.sqrt(var) * _math.sqrt(self.TRADING_DAYS_PER_YEAR)

    def evaluate(self) -> bool:
        try:
            iv = self._atm_iv()
            if iv is None:
                logger.warning(f"ATM IV unavailable for {self.instrument_name}")
                self.calculated_value = None
                return False

            rv = self._realized_vol()
            if rv is None:
                self.calculated_value = None
                return False
            if rv < self.MIN_MEASURABLE_REALIZED_VOL:
                logger.warning(
                    f"Realised vol {rv:.4f} for {self.instrument_name} is below the "
                    f"{self.MIN_MEASURABLE_REALIZED_VOL} measurable floor; IV/RV is unknown, "
                    f"not infinite")
                self.calculated_value = None
                return False

            self.calculated_value = iv / rv

            logger.info(
                f"IV/realised vol for {self.instrument_name}: iv={iv:.3f}, rv={rv:.3f}, "
                f"ratio={self.calculated_value:.2f}")

            return self.operator_func(self.calculated_value, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating IV/realised vol condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if {self.instrument_name} implied/realised volatility is "
                f"{self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{self.calculated_value:.2f}"


class DaysToEarningsCondition(CompareCondition):
    """Compare the number of calendar days until the underlying's next earnings.

    ``calculated_value = (next_earnings_date - the evaluation bar).days``. Useful for timing
    volatility plays (e.g. buy a straddle a few days before earnings) or for AVOIDING entries
    that would straddle an earnings event.

    The clock
    ---------
    "Today" is ``self._evaluation_date()`` — the SIMULATED bar in a backtest, the wall clock
    in live — never ``date.today()``. It used to be ``date.today()`` on both sides, which in
    a backtest measured the distance from the REAL-WORLD today to the next earnings:
    identical on every simulated bar of every year, and a live-vs-backtest divergence on a
    documented entry gate.

    The calendar
    ------------
    The date comes from FMP's QUARTERLY earnings calendar (``get_past_earnings``, which
    despite its name wraps ``historical_earning_calendar``: every row carries the actual
    announcement ``report_date`` and the endpoint also returns already-SCHEDULED future
    prints). It used to come from ``get_earnings_estimates``, which never passes a period
    parameter to ``/api/v3/analyst-estimates`` — that endpoint defaults to ANNUAL, so
    ``frequency="quarterly"`` was decorative and the "next earnings" was the next fiscal
    YEAR end. Measured against the on-disk cache, on a 2024-03-15 bar: MSFT 2024-04-25 (41d)
    truth vs 2024-06-30 (107d) annual; AAPL 2024-05-02 (48d) vs 2024-09-27 (196d); NVDA
    2024-05-22 (68d) vs 2025-01-25 (316d). Combined with the wall clock the gate was a
    per-symbol CONSTANT (MSFT 310d, AAPL 34d, NVDA 154d on every bar), which is why the
    documented ``iv_rank<=30 and days_to_earnings<=5 -> open_straddle`` rule could never fire.

    There is NO estimates fallback: a symbol whose calendar shows no report within the
    knowability horizon (30 days) has "no scheduled report".

    Unknown is never a value: with no usable evaluation date or no upcoming earnings from
    either source, ``calculated_value`` stays None and ``evaluate()`` returns False for every
    operator.

    NOT the condition a CHAINED earnings strategy should use. When the entry runs behind an
    expert that already ranked the event (``FMPEarningsEvent``), the gate belongs on
    ``rec_days_to_earnings`` -- the distance THAT expert stamped on the recommendation --
    so the timing and the rank cannot disagree (design 2026-08-31 leaps-grid S9). This one
    stays the answer for UNCHAINED uses: any expert, no stamp required.
    """

    #: How far past the evaluation bar a scheduled report date is VISIBLE: the knowability
    #: horizon (``knowability.EARNINGS_ANNOUNCE_HORIZON_DAYS``, 30 days). The cached calendar
    #: holds the realized date of every future print, but companies announce a date only
    #: ~2-6 weeks ahead, so reading further would give a backtest dates live cannot know.
    #: Beyond it the condition sees "no scheduled report". Same reader live and in backtest.
    EARNINGS_HORIZON_DAYS = EARNINGS_ANNOUNCE_HORIZON_DAYS
    #: Calendar rows to pull. The provider returns rows <= end_date newest-first, so this
    #: only needs to span [bar, bar + horizon] plus a little history.
    EARNINGS_CALENDAR_PERIODS = 8

    @staticmethod
    def _parse_day(value):
        """A ``date`` from a 'YYYY-MM-DD' string / date / datetime, or None."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if not value:
            return None
        try:
            return datetime.strptime(str(value), "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

    def _next_scheduled_report(self, provider, symbol: str, as_of: date):
        """Earliest quarterly report date on or after ``as_of`` from the earnings CALENDAR.

        Earnings day itself counts as 0 days away, so the bound is inclusive.
        """
        horizon = datetime.combine(as_of + timedelta(days=self.EARNINGS_HORIZON_DAYS),
                                   _time.max, tzinfo=timezone.utc)
        result = provider.get_past_earnings(
            symbol, frequency="quarterly", end_date=horizon,
            lookback_periods=self.EARNINGS_CALENDAR_PERIODS, format_type="dict",
        )
        rows = (result or {}).get("earnings") or []
        upcoming = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            # report_date is the announcement; fiscal_date_ending is the period it covers.
            # The gate is about the EVENT, so the announcement wins when both are present.
            d = self._parse_day(row.get("report_date")) or \
                self._parse_day(row.get("fiscal_date_ending"))
            if d is not None and as_of <= d <= as_of + timedelta(days=self.EARNINGS_HORIZON_DAYS):
                upcoming.append(d)
        return min(upcoming) if upcoming else None

    def _next_earnings_date(self, symbol: str, as_of: date):
        """Best-effort next earnings date for ``symbol`` as of ``as_of``, or None.

        Resolves the company-details provider via the host-injected provider resolver
        (ba2_common never imports fmpsdk / ba2_providers). Isolated so tests can monkeypatch
        it without any network I/O. Best effort: any failure, missing provider or missing
        data yields None and the condition simply does not fire.
        """
        try:
            if get_provider_resolver() is None:
                logger.warning(
                    "TradeConditions provider resolver not configured; "
                    "cannot fetch next earnings date")
                return None
            provider = _get_provider("fundamentals_details", "fmp")

            # No fallback: a report beyond the knowability horizon (or none in the calendar) is
            # "no scheduled report". The annual analyst-estimate period is a fiscal-year end,
            # not a report date, and is not readable at a historical as_of.
            return self._next_scheduled_report(provider, symbol, as_of)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error fetching next earnings date for {symbol}: {e}", exc_info=True)
            return None

    def evaluate(self) -> bool:
        try:
            as_of = self._evaluation_date()
            if as_of is None:
                # A backtest account whose simulated clock is unreadable. Substituting
                # date.today() here is exactly the bug this condition was fixed for.
                logger.warning(
                    f"days_to_earnings for {self.instrument_name} is unevaluable: no usable "
                    f"evaluation date")
                self.calculated_value = None
                return False

            next_earnings = self._next_earnings_date(self.instrument_name, as_of)
            if next_earnings is None:
                logger.warning(f"No upcoming earnings date for {self.instrument_name}")
                self.calculated_value = None
                return False

            days = (next_earnings - as_of).days
            self.calculated_value = days

            logger.info(
                f"Days to earnings for {self.instrument_name}: {days} "
                f"(next earnings {next_earnings.isoformat()})")

            return self.operator_func(days, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating days to earnings condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if days until {self.instrument_name}'s next earnings is "
                f"{self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{int(self.calculated_value)}d"


class RecommendationDaysToEarningsCondition(CompareCondition):
    """Days to earnings AS THE RANKING EXPERT STAMPED IT -- the chained-entry timing gate.

    ``calculated_value = expert_recommendation.data["FMPEarningsEvent"]["days_to_earnings"]``,
    read back, never recomputed. This is ``O_ERN``'s entry gene (``rec_days_to_earnings <= X``,
    X searched 1-5 -- design 2026-08-31 leaps-grid S9).

    WHY THIS EXISTS BESIDE ``DaysToEarningsCondition``
    -------------------------------------------------
    The design's TIMING SPLIT is: the EXPERT owns the ranking, the STRATEGY owns the timing,
    and there is ONE timing knob. ``FMPEarningsEvent`` already resolved the event date to
    score the symbol at that bar; it stamps the distance it measured. A strategy that gated
    on a SECOND, independently fetched calendar read could disagree with the rank it is
    acting on -- a different date (the calendar moves, a print is delayed, the annual-estimate
    fallback fires), or the same date measured against a different clock. So the chained gate
    reads the STAMP and nothing else.

    ``DaysToEarningsCondition`` (``days_to_earnings``) is NOT changed and NOT deprecated: it
    fetches the FMP calendar itself and is the answer for UNCHAINED uses -- any expert, no
    stamp required (e.g. "do not open anything that would straddle an earnings print").
    Making THAT condition stamp-first-with-a-calendar-fallback was considered and rejected:
    a fallback is exactly the second timing source this split exists to remove, it cannot
    satisfy "absent stamp never fires" (it would fire off the calendar instead), and it would
    silently change the meaning of every ruleset already using the field.

    WHY THE STAMPED INTEGER AND NOT ``stamped event_date - the evaluation bar``
    -----------------------------------------------------------------------
    The recommendation carries BOTH, so the distance could be recomputed here against
    this bar instead of read. Rejected, and the difference is worth stating because it is
    not zero:

    * In a BACKTEST the two are identical by construction -- the recommendation is
      produced on the SAME simulated bar the entry rule then evaluates -- so the choice
      buys nothing there and costs a subtraction per symbol per bar.
    * In LIVE they diverge exactly when an analysis is older than the evaluation (a
      skipped or failed scheduled run, or a manage pass reusing an earlier
      recommendation). The stamp then reads the distance AS OF THE ANALYSIS DAY, which is
      LARGER than the true remaining distance -- and against this field's ``<=`` gate a
      larger number REFUSES the entry. The stale reading is the conservative one: it
      declines to open a pre-earnings straddle on a signal that has aged, rather than
      opening it a day or two late off a rank nobody recomputed. Recomputing would take
      that trade.
    * And recomputing re-introduces a second clock into the one place the timing split
      exists to keep single-sourced. The integer IS what the rank was computed against.

    ``days_after_event`` makes the opposite choice (it recomputes from a stamped DATE)
    for the opposite reason: an exit has no "the analysis is stale" reading -- the event
    is in the past and the number must grow every day the position stays on.

    ABSENT STAMP NEVER FIRES -- the ``DaysToExpiryCondition`` / ``LossPctOfMaxLoss``
    discipline, and here it is load-bearing rather than defensive. Every recommendation from
    every other expert has no ``FMPEarningsEvent`` payload, so if absence read as ``0`` the
    gate ``rec_days_to_earnings <= 5`` would pass for the ENTIRE universe and the strategy
    would buy a straddle on everything while looking timed. ``calculated_value`` therefore
    stays ``None`` and ``evaluate()`` returns False for EVERY operator when the stamp is
    missing, non-dict, or not a real number (bool/str/NaN are refused, not parsed).
    """

    def evaluate(self) -> bool:
        try:
            days = stamped_days_to_earnings(self.expert_recommendation)
            if days is None:
                # DEBUG, not warning: on any non-event expert this is the normal case for
                # every symbol on every bar, and a warning per symbol per bar is noise.
                logger.debug(
                    f"rec_days_to_earnings for {self.instrument_name} is unevaluable: the "
                    f"recommendation carries no FMPEarningsEvent days_to_earnings stamp")
                self.calculated_value = None
                return False

            self.calculated_value = days
            return self.operator_func(days, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating rec_days_to_earnings condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if the expert's stamped days-to-earnings for {self.instrument_name} "
                f"is {self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{int(self.calculated_value)}d"


class DaysAfterEventCondition(CompareCondition):
    """Calendar days SINCE the stamped event -- the exit half of the O_ERN timing split.

    ``calculated_value = (the evaluation bar) - (the event date the ENTRY order carries)``.
    ``O_ERN``'s exit gene is ``days_after_event >= Y``, Y searched 0-2 (design 2026-08-31
    leaps-grid S9): hold the straddle through the print, then take whatever the move and the
    vol crush left, Y days later.

    THE REFERENCE DATE COMES OFF THE ORDER, NOT THE RECOMMENDATION
    --------------------------------------------------------------
    By exit time the recommendation in hand is a DIFFERENT, later one -- possibly for the
    NEXT quarter's print, possibly from another expert entirely. The date that matters is
    the one the position was opened for, so ``TradeActions._submit_option_order`` carries it
    forward onto the parent order's ``data["earnings_event_date"]`` at submit, beside
    ``max_loss_per_contract`` and ``option_reserve``. Same seam, same read-back-never-
    reconstruct rule (design 2026-08-29 S8.2). The alternative -- re-reading the entry
    recommendation through ``TradingOrder.expert_recommendation_id`` -- was rejected: it is a
    row fetch per open position per bar for a value that never changes after entry.

    THE DATE CONVENTION, PINNED
    ---------------------------
    Two ``date`` objects subtracted -- no timezone arithmetic, no wall clock, no partial
    days. "Today" is ``self._evaluation_date()``: the SIMULATED bar in a backtest, the wall
    clock in live (``DaysToExpiryCondition``'s clock, for the same reason -- a backtest's
    wall clock is years past the last bar). The event day itself reads ``0``; the next
    calendar day reads ``1``. So on a Monday event, ``days_after_event >= 1`` first passes on
    the Tuesday bar, and ``>= 0`` passes on the Monday bar itself. Negative before the event
    -- a real state, since the entry is taken 1-5 days BEFORE the print -- and NOT clamped,
    because clamping to 0 would make ``>= 0`` fire the moment the position opened.

    UNKNOWN NEVER FIRES, in either direction. No order, no ``data`` dict, no
    ``earnings_event_date``, an unparseable one, or an unreadable simulated clock each leave
    ``calculated_value`` ``None`` and ``evaluate()`` False for EVERY operator. Absence is the
    normal case for every position not opened off an earnings-event recommendation, and the
    default specifically refused is "absent reads as today" (``0``), which would fire
    ``>= 0`` on sight and flatten every option position in the book.

    FORCED, NOT DISCRETIONARY, when it closes an option structure -- registered in
    ``TradeActionEvaluator._FORCED_EXIT_EVENT_TYPES`` beside ``days_to_expiry``. See the
    note there for why this time exit is classified opposite to ``days_opened``.
    """

    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                self.calculated_value = None
                return False

            # Row read FIRST: a position with no event stamp -- every equity position and
            # every option position from any other expert -- must cost nothing per bar.
            event_day = order_event_date(self.existing_order)
            if event_day is None:
                self.calculated_value = None
                return False

            as_of = self._evaluation_date()
            if as_of is None:
                # A backtest account whose simulated clock is unreadable. Substituting
                # date.today() here is the DaysToEarningsCondition bug, in a position exit.
                logger.warning(
                    f"days_after_event for {self.instrument_name} is unevaluable: no usable "
                    f"evaluation date")
                self.calculated_value = None
                return False

            self.calculated_value = (as_of - event_day).days
            return self.operator_func(self.calculated_value, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating days_after_event condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if calendar days since {self.instrument_name}'s stamped event is "
                f"{self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"{int(self.calculated_value)}d after event"


class EntryTagCondition(CompareCondition):
    """Which style-group MEMBER opened the evaluated position (``entry_tag`` on its entry order).

    ANDed into every exit rule a style expert emits (ba2test_launcher O_STYLE, plan 2026-09-25
    option-stage2-build), so one OPEN_POSITIONS ruleset carries each member's OWN exits. The
    tag is read BACK off the entry order row (``entry_tag.order_entry_tag``), where
    ``_OptionEntryAction._submit_option_order`` stamped it -- the same read-back-never-
    reconstruct seam as ``days_after_event``. Shared by live and backtest.

    UNKNOWN NEVER FIRES: no order, no row data or no tag -> ``calculated_value`` None and False
    for EVERY operator (``!=`` included). That is safe by construction -- an untagged position
    is not a style position, so no member's exit may close it. The wheel's stock phase is
    scoped like every other exit: the assigned stock lot inherits the assigned put's member
    tag (``assignment_hold.assigned_stock_entry_data``) and a covered-call / protective-put
    overlay inherits the covered position's, so a member's stock-phase and overlay rules only
    ever see that member's own shares.

    A LABEL, NOT A QUANTITY. Only ``==`` / ``!=`` (``ENTRY_TAG_OPERATORS``), and the rule value
    must itself be a tag (a positive integer): an ordering operator or a value like ``2.5``
    would be a gate that can never mean what it says, so both are REFUSED at construction
    rather than evaluated to a permanent, quiet False. A corrupted STORED tag raises from the
    read-back and propagates (a ValueError is not a benign type under BA2_ERROR_MODE=enforce).
    """

    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, operator_str: str, value: float,
                 existing_order: Optional[TradingOrder] = None):
        # The SAME check the rule converter runs (rule_builders.triggers_from_condition_tree),
        # so a comparison that converted is one the engine accepts, and vice versa.
        tag = validate_entry_tag_comparison(operator_str, value,
                                            where=f"entry_tag condition on {instrument_name}")
        super().__init__(account, instrument_name, expert_recommendation, operator_str,
                         float(tag), existing_order)

    def evaluate(self) -> bool:
        try:
            if not self.existing_order:
                self.calculated_value = None
                return False
            tag = order_entry_tag(self.existing_order)
            if tag is None:
                self.calculated_value = None
                return False
            self.calculated_value = float(tag)
            return self.operator_func(self.calculated_value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating entry_tag condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if the style-group member that opened {self.instrument_name}'s "
                f"position (entry_tag) is {self.operator_str} {int(self.value)}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"member tag {int(self.calculated_value)}"


class StructureShareCondition(CompareCondition):
    """Gate a style member's ENTRY on its own share of the sleeve (plan 2026-11-06).

    ``share = committed(member) / sleeve_equity * 100``; the rule passes while ``share <op>
    value`` (the style builder authors ``<``). ANDed LAST into each member's entry rule, so it
    only runs on candidates that passed every other gate, and a False lets the NEXT member's
    rule be tried for the symbol (a rail refusal would not).

    WHICH member: the entry tag of the rule's OWN entry action, injected by
    ``TradeActionEvaluator._evaluate_conditions`` through :meth:`bind_event_action` (the only
    condition with that hook; every other condition is untouched). The candidate's own size is
    not known yet (strike/qty/max_loss are computed in ``_submit_option_order``): a member may
    overshoot X by one entry, bounded by its sizing gene.

    The arithmetic, the cache and the "unmeasurable" rule live in
    ``OptionRiskManagement.member_share`` -- ONE function for live and backtest. UNKNOWN NEVER
    PASSES: no member tag, no decision time, an expert that does not run the option risk manager
    (its ``record_submitted`` charges would never reach the cache), or any unmeasurable input
    -> False and an ERROR log naming why (and the transaction). A corrupted stored tag
    propagates (``ValueError``, not benign under BA2_ERROR_MODE=enforce).

    THE CYCLE CLOCK (cache stamp). The per-cycle share cache needs ONE stamp per decision
    cycle. No cycle-level clock is shared by live and backtest without invasive changes: in a
    backtest every recommendation of a bar carries the bar time (``created_at=as_of``), but live
    each symbol has its own MarketAnalysis and recommendation, created seconds apart inside
    one TradeManager pass. So the stamp is the recommendation's ``created_at`` FLOORED TO THE
    MINUTE in BOTH runtimes (backtest bar times are minute-aligned already, so a backtest is
    unchanged; a live pass finishes within a minute, so its candidates share one build). A
    mismatch only ever REBUILDS from the book and pending charges, so a pass that straddles a
    minute boundary costs one extra build, never a wrong answer; within a minute the cache is
    kept current by ``record_submitted``.
    """

    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, operator_str: str, value: float,
                 existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, operator_str,
                         float(value), existing_order)
        self.rule_entry_tag: Optional[int] = None

    def bind_event_action(self, event_action) -> None:
        """Called by the evaluator with the EventAction this condition belongs to."""
        from ba2_common.core.entry_tag import entry_tag_of_actions

        # A rule whose entry actions disagree on the tag raises ValueError here ON PURPOSE: it is
        # a builder bug, enforce mode wants it loud, and it aborts that rule's evaluation.
        self.rule_entry_tag = entry_tag_of_actions(getattr(event_action, "actions", None))

    def evaluate(self) -> bool:
        self.calculated_value = None
        try:
            tag = self.rule_entry_tag
            if tag is None:
                logger.error(f"structure_share on {self.instrument_name}: the rule has no entry "
                             f"action carrying an entry_tag, so no member's share can be "
                             f"measured -- the condition is FALSE")
                return False
            rec = self.expert_recommendation
            instance_id = getattr(rec, "instance_id", None)
            created_at = getattr(rec, "created_at", None)
            if instance_id is None or created_at is None:
                logger.error(f"structure_share on {self.instrument_name}: the recommendation "
                             f"carries no instance_id/created_at (instance_id={instance_id!r}, "
                             f"created_at={created_at!r}) -- the condition is FALSE")
                return False
            as_of = created_at.replace(second=0, microsecond=0)     # the cycle clock, see class doc
            from ba2_common.core import OptionRiskManagement as orm
            from ba2_common.core.instance_resolver import get_instance_resolver

            expert = get_instance_resolver().get_expert_instance(instance_id)
            if expert is None or not orm.option_risk_manager_enabled(
                    getattr(expert, "settings", None), expert_instance_id=instance_id):
                logger.error(f"structure_share on {self.instrument_name}: expert {instance_id} "
                             f"does not run risk_manager_mode='classic_options', so in-flight "
                             f"entries are never recorded and a share cannot be kept -- the "
                             f"condition is FALSE")
                return False
            reading = orm.member_share(self.account, instance_id, tag, as_of)
            if reading.share_pct is None:
                logger.error(f"structure_share on {self.instrument_name}: member {tag}'s share "
                             f"is UNMEASURABLE ({'; '.join(reading.unmeasurable)}) -- the "
                             f"condition is FALSE, never read as zero")
                return False
            self.calculated_value = reading.share_pct
            return self.operator_func(reading.share_pct, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating structure_share condition: {e}", exc_info=True)
            self.calculated_value = None
            return False

    def get_description(self) -> str:
        return (f"Check if the member's committed capital as a share of the sleeve for "
                f"{self.instrument_name}'s entry (structure_share) is {self.operator_str} "
                f"{self.value:g}%")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return None
        return f"member {self.rule_entry_tag}: {self.calculated_value:.1f}% of sleeve"


class DaysToExpiryCondition(CompareCondition):
    """Calendar days of option life REMAINING: ``expiry - the evaluation date``.

    The complement of ``DaysOpenedCondition``, which counts days ELAPSED. They are NOT
    interchangeable: the grid tunes the entry DTE window as its own gene, so "21 days
    after opening" lands on a different remaining life for every trial. Until this
    existed, roll-at-DTE was reachable only from the hardcoded ``OptionPortfolioManager``
    (so only ``PremiumSeller`` could roll, and the GA could not optimise the roll point
    for anything else), and a 0DTE structure had no exit criterion at all.

    Sign: positive while the structure is alive, ``0`` on the expiry date itself, and
    NEGATIVE past it. Past-expiry is a real (and alarming) state for a still-open
    structure; clamping it to 0 would make ``days_to_expiry > 0`` answer "still alive".

    Unknown is never a value
    ------------------------
    Follows ``option_lifecycle``'s ``LIFECYCLE_UNKNOWN`` discipline (and its ``_dte``
    helper specifically). When the expiry cannot be determined the condition is
    UNEVALUABLE: ``calculated_value`` stays ``None``, ``evaluate()`` returns False for
    EVERY operator, and ``get_actual_value_display()`` renders the REASON rather than a
    number, so an audit row can never show a plausible DTE for a measurement we did not
    make. The two defaults it refuses:

    * ``0`` — would satisfy ``days_to_expiry <= N`` and flatten, on sight, every position
      whose expiry we happen not to see. The worst available failure mode.
    * ``+inf`` / a large sentinel — would make the exit permanently inert while looking
      configured. That is precisely the dead roll-DTE gene an entire GA campaign tuned.

    (A ``DaysSinceLastCloseCondition``-style ``1e9`` sentinel is right THERE — "never
    closed" is a real, knowable fact — and wrong here: "no expiry recorded" is ignorance
    about a structure that definitely has one.)

    Where the expiry comes from
    ---------------------------
    Every source is consulted and they must AGREE; the union is the candidate set, the
    same way ``option_lifecycle._dte`` builds it:

    1. ``Transaction.expiry``  — the structure's declared intent.
    2. the parent ``TradingOrder.expiry`` — NULL for every multi-leg before it started
       being stamped, which is exactly why roll-at-DTE never fired.
    3. the HELD legs — netted per contract over the executed option orders (BUY ``+``,
       SELL ``-``), so a leg bought back to close stops counting and its stale expiry
       cannot manufacture a permanent contradiction. Historical rows carry no stamp on
       either row above, so the legs are what keeps them measurable.

    Empty candidate set -> unevaluable. More than one distinct date -> unevaluable: a
    structure whose own rows disagree about when it expires has no DTE, and picking
    ``min()`` (closes early) or ``max()`` (never closes) would be inventing one.
    A leg with no expiry at all simply adds no information and never vetoes the legs
    that have one.

    The one exception, and it is DECLARED
    -------------------------------------
    Multi-expiry structures were refused at submit time, so disagreement could only ever be
    corruption. A strategy listed in ``option_expiry.MULTI_EXPIRY_OPTION_STRATEGIES`` (PMCC
    today; calendars in phase 2) may now legitimately span two expiries, and for those the
    disagreement is resolved by a NAMED rule rather than refused.

    **This condition reads the LONG leg.** It backs the ``opt_dte`` exit, which asks whether
    the structure still has life — the roll FLOOR. ``option_lifecycle._dte`` asks the other
    question, the roll WINDOW, and reads the SHORT leg. Naming them is the whole point: with
    two expiries "the DTE" is not a quantity until somebody says which leg they mean.

    Nothing changes for a single-expiry structure: one candidate is one answer, and the leg
    rule is never exercised. Pre-existing rows that disagree stay unevaluable, because their
    strategy is not declared.

    The "today" is the account's decision session label (``_as_of_date`` below) -- the
    date the option ENTRY counted its DTE from -- never ``date.today()``, so the value is
    deterministic under a frozen clock and correct in backtest. The comparison is by DATE,
    so every bar of one session reports the same DTE.
    """

    #: Rendered instead of a number when the measurement could not be made.
    unknown_reason: Optional[str] = None

    @staticmethod
    def _as_date(value):
        """A ``date`` from a ``date``/``datetime`` (mirrors ``option_lifecycle._as_date``)."""
        if isinstance(value, datetime):
            return value.date()
        return value

    def _as_of_date(self):
        """The evaluation DATE: the account's decision session label, or None when the account
        cannot give one.

        ``OptionsAccountInterface.decision_label`` -- the SAME date an option entry anchors its
        DTE window on (``TradeActions._OptionEntryAction._today``), so the exit measures the
        remaining life on the clock the entry was selected on (BT/live option parity): N(D)
        for backtest bar D, the New York date of the decision instant live. Before, this read
        the recommendation's ``created_at`` as a UTC date: D in a backtest (one session
        behind the entry), and the NEXT day for a live evening decision. An account with no
        ``decision_label`` (not an options account) has no reference point: unevaluable,
        never the wall clock."""
        return self.decision_label_of(self.account)

    @staticmethod
    def decision_label_of(account):
        """``account.decision_label()``, or None for an account that has none. The ONE
        reference date every DTE condition counts from (this one, the short-leg roll window,
        the covered-call floor)."""
        label_of = getattr(account, "decision_label", None)
        if not callable(label_of):
            return None
        return label_of()

    @staticmethod
    def _as_of_to_date(as_of):
        if isinstance(as_of, datetime):
            if as_of.tzinfo is None:
                as_of = as_of.replace(tzinfo=timezone.utc)
            return as_of.astimezone(timezone.utc).date()
        return as_of

    def _held_legs(self, transaction_id):
        """The still-HELD legs of ``transaction_id``, as ``option_expiry.ExpiryLeg``.

        Netted per contract symbol over the EXECUTED option orders exactly as
        ``_get_spread_pnl_via_transaction`` does — a contract whose signed quantity nets
        to zero is closed and contributes nothing.

        THE SIGNED NET QUANTITY IS CARRIED OUT, not just the dates. It is what tells a
        SHORT leg from a LONG one, and on a two-expiry structure the side IS the answer
        (see ``option_expiry``): this reader takes the LONG leg. Returning a bare set of
        dates, as this method used to, threw that away.
        """
        from ba2_common.core.option_expiry import ExpiryLeg
        from ba2_common.core.trade_store import orders_where
        from ba2_common.core.types import AssetClass, OrderDirection, OrderStatus

        if transaction_id is None:
            return []

        executed = OrderStatus.get_executed_statuses()
        net: Dict[str, float] = {}
        # contract -> EVERY distinct expiry its rows carry. Deliberately not "the first
        # one wins": an OCC symbol determines its expiry, so two different values on one
        # contract are corrupt data, and quietly keeping whichever row was read first is
        # the silent-default this class exists to refuse. Both land in the candidate set
        # and the caller's contradiction check turns them into a loud unknown.
        expiry_by_contract: Dict[str, set] = {}
        for o in orders_where(transaction_id=transaction_id):
            if getattr(o, "asset_class", None) != AssetClass.OPTION or not o.contract_symbol:
                continue
            if o.status not in executed:
                continue
            qty = abs(float(o.filled_qty or o.quantity or 0.0))
            if qty <= 0:
                continue
            sign = 1.0 if o.side == OrderDirection.BUY else -1.0
            net[o.contract_symbol] = net.get(o.contract_symbol, 0.0) + sign * qty
            if o.expiry is not None:
                expiry_by_contract.setdefault(o.contract_symbol, set()).add(
                    self._as_date(o.expiry))

        out = []
        for contract, qty in net.items():
            if abs(qty) > 1e-9:
                # One ExpiryLeg per date the contract carries. Normally exactly one; two is
                # the corrupt-data case the comment above describes, and emitting both keeps
                # it a loud contradiction instead of a silent first-row-wins.
                for expiry in sorted(expiry_by_contract.get(contract, set())):
                    out.append(ExpiryLeg(expiry=expiry, net_qty=qty))
        return out

    def _resolve_expiry(self):
        """(expiry, "") or (None, why it is unmeasurable). Never guesses.

        THE QUESTION THIS ANSWERS IS THE STRUCTURE EXIT — the roll FLOOR. ``opt_dte``
        closes a position when its life runs out, so on a two-expiry structure this reads
        the **LONG** leg (``option_expiry.EXPIRY_RULE_STRUCTURE_EXIT``): "is there still
        life to roll into?". Reading the short leg here would flatten a PMCC every time its
        overlay approached its own expiry, throwing away a LEAPS with a year left because a
        30-day call was expiring exactly on schedule.

        Its sibling reader, ``option_lifecycle._dte``, answers the roll WINDOW and therefore
        reads the SHORT leg. The two disagree on purpose; ``option_expiry`` carries the rule
        table and both are pinned in ``test_option_per_leg_dte_rules.py``.

        The strategy tag comes from the ``Transaction`` — the INTENT record — because that
        is where ``submit_option_order`` stamps it and where it survives the individual
        orders. Only a strategy DECLARED in ``option_expiry.MULTI_EXPIRY_OPTION_STRATEGIES``
        gets the leg rule; for everything else disagreeing sources remain a contradiction,
        exactly as before.
        """
        from ba2_common.core.option_expiry import (
            EXPIRY_RULE_STRUCTURE_EXIT, resolve_structure_expiry)

        order = self.existing_order
        if order is None:
            return None, ("no open position on this evaluation — there is no option "
                          "life to measure")

        # The STRUCTURE-LEVEL candidates, plural: the transaction's declared intent and the
        # parent order's stamp are two independent sources that can contradict each other
        # with no legs involved at all, and that contradiction must not be collapsed.
        declared = []
        strategy = None
        txn_id = getattr(order, "transaction_id", None)
        if txn_id is not None:
            from ba2_common.core.models import Transaction
            from ba2_common.core.trade_store import get_or_none
            txn = get_or_none(Transaction, txn_id)
            if txn is not None:
                strategy = txn.option_strategy
                if txn.expiry is not None:
                    declared.append(self._as_date(txn.expiry))

        order_expiry = getattr(order, "expiry", None)
        if order_expiry is not None:
            declared.append(self._as_date(order_expiry))
        # A ROLLED short put (design 2026-12-15 csp-roll §7): the transaction's declared expiry
        # and the entry order's both name the contract the roll bought back, so the HELD leg
        # is the record. Asked only for a cash-secured put, so nothing else reads an order.
        if declared and strategy is not None and txn_id is not None:
            from ba2_common.core.OptionRiskManagement import is_rolled_short_put
            if is_rolled_short_put(txn):
                declared = []

        resolution = resolve_structure_expiry(
            self._held_legs(txn_id),
            strategy=strategy,
            rule=EXPIRY_RULE_STRUCTURE_EXIT,
            declared_expiries=declared,
        )

        if resolution.missing:
            return None, (f"no expiry on the transaction, the order or any held leg of "
                          f"{self.instrument_name} — the remaining option life cannot be "
                          f"determined")
        if resolution.expiry is None:
            listed = ", ".join(str(e) for e in resolution.conflict)
            return None, (f"conflicting expiries on one {self.instrument_name} structure "
                          f"({listed}) — its remaining life is undefined")
        return resolution.expiry, ""

    def evaluate(self) -> bool:
        try:
            self.calculated_value = None
            self.unknown_reason = None

            as_of = self._as_of_date()
            if as_of is None:
                # Substituting the wall clock here is the lookahead bug DaysOpenedCondition's
                # docstring was written about; refusing is the only honest option.
                self.unknown_reason = ("the account has no decision session label — "
                                       "'days remaining' has no reference point")
                logger.warning(f"days_to_expiry for {self.instrument_name} is unevaluable: "
                               f"{self.unknown_reason}")
                return False

            expiry, blind = self._resolve_expiry()
            if expiry is None:
                self.unknown_reason = blind
                logger.warning(f"days_to_expiry for {self.instrument_name} is unevaluable: "
                               f"{blind}")
                return False

            days = (expiry - as_of).days
            self.calculated_value = days

            if days < 0:
                logger.warning(
                    f"{self.instrument_name} structure is {abs(days)} day(s) PAST its "
                    f"expiry {expiry.isoformat()} and still open")
            else:
                logger.debug(f"Days to expiry for {self.instrument_name}: {days} "
                             f"(expiry {expiry.isoformat()}, as of {as_of.isoformat()})")

            return self.operator_func(days, self.value)

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating days-to-expiry for {self.instrument_name}: {e}",
                         exc_info=True)
            self.calculated_value = None
            self.unknown_reason = f"error computing the remaining option life: {e}"
            return False

    def get_description(self) -> str:
        return (f"Check if days until {self.instrument_name}'s option expiry is "
                f"{self.operator_str} {self.value}")

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            reason = getattr(self, "unknown_reason", None)
            # Never None-and-silent, and never a number: the audit row must say that this
            # was not measured, and which input was missing.
            return f"unknown ({reason})" if reason else None
        days = int(self.calculated_value)
        if days < 0:
            return f"{days} DTE (expired {abs(days)}d ago)"
        return f"{days} DTE"


class _TwoExpiryLegCondition(CompareCondition):
    """Shared base for the three conditions that read ONE NAMED LEG of a structure.

    A diagonal's legs answer different questions, so "the DTE" and "the delta" are not
    quantities until a reader says which leg it means — the discipline ``option_expiry``
    exists to enforce, extended from expiries to every per-leg measurement.

    All three build the structure through ``OptionRiskManagement.build_structure``, the SAME
    function the live exit pass uses, so the rule-level reader and ``option_lifecycle.decide``
    are looking at one book built one way. Each then calls a pure function in
    ``option_lifecycle`` for the measurement itself: the selection and the arithmetic have one
    implementation, and only the wording of the "unknown because…" message belongs to the
    reader (the ``option_expiry`` rule again — a result, not a message).

    UNKNOWN NEVER FIRES, the ``DaysToExpiryCondition`` discipline verbatim: an unmeasurable
    input leaves ``calculated_value`` at ``None``, ``evaluate()`` returns False for EVERY
    operator, and the audit row renders the REASON instead of a plausible number. On these
    three that matters more than usual, because two of them drive a ROLL: a reader that
    answered "0 DTE" for a structure it could not see would roll every overlay on sight.
    """

    #: Rendered instead of a number when the measurement could not be made.
    unknown_reason: Optional[str] = None

    def _structure(self):
        """(the structure as a value, "") or (None, why it is unmeasurable)."""
        from ba2_common.core.OptionRiskManagement import build_structure
        from ba2_common.core.models import Transaction
        from ba2_common.core.trade_store import get_or_none

        order = self.existing_order
        if order is None:
            return None, "no open position on this evaluation — there is no structure to read"
        txn_id = getattr(order, "transaction_id", None)
        if txn_id is None:
            return None, (f"the open {self.instrument_name} order carries no transaction — "
                          f"its legs cannot be assembled")
        txn = get_or_none(Transaction, txn_id)
        if txn is None:
            return None, (f"transaction {txn_id} is not readable — {self.instrument_name}'s "
                          f"legs cannot be assembled")
        structure = build_structure(txn)
        if structure is None:
            return None, (f"transaction {txn_id} has no executed option leg on record — "
                          f"there is no structure to read")
        return structure, ""

    def _quote_for(self, contract_symbol: str):
        """The account's quote for ONE contract, or ``None``. Never raises into ``evaluate``."""
        try:
            return self.account.get_option_quote(contract_symbol)
        except Exception as e:  # noqa: BLE001 — a quote hiccup is unmeasurable, not a crash
            absorb_if_benign(e)
            logger.debug(f"get_option_quote failed for {contract_symbol}: {e}")
            return None

    def _unevaluable(self, field: str, reason: str) -> bool:
        self.calculated_value = None
        self.unknown_reason = reason
        logger.warning(f"{field} for {self.instrument_name} is unevaluable: {reason}")
        return False

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            reason = getattr(self, "unknown_reason", None)
            return f"unknown ({reason})" if reason else None
        return self._render(self.calculated_value)

    def _render(self, value) -> str:
        return f"{value:.2f}"


class ShortLegDaysToExpiryCondition(_TwoExpiryLegCondition):
    """Calendar days of life left on the SHORT leg — THE ROLL WINDOW.

    ``option_expiry.EXPIRY_RULE_ROLL_WINDOW``, reached through
    ``option_lifecycle.roll_window_dte`` — the same function ``decide`` calls, so the grid's
    roll rule and the live pass agree about when an overlay is due by construction rather than
    by review.

    Its sibling ``days_to_expiry`` reads the LONG leg and answers the OTHER question (the roll
    FLOOR: is there still life to roll into). The two disagree on purpose, and naming them is
    the point — with two expiries "the DTE" is not a quantity until somebody says which leg.

    On a SINGLE-expiry structure both read the same date, so this is simply "days to expiry"
    there; the rule table in ``option_expiry`` only bites when the legs actually differ.

    Sign is ``DaysToExpiryCondition``'s: positive while alive, ``0`` on the expiry date,
    NEGATIVE past it — a real and alarming state for a structure still holding a short.
    """

    def evaluate(self) -> bool:
        try:
            self.calculated_value = None
            self.unknown_reason = None
            from ba2_common.core.option_lifecycle import roll_window_dte

            # The account's decision session label, as DaysToExpiryCondition (BT/live parity).
            as_of = DaysToExpiryCondition.decision_label_of(self.account)
            if as_of is None:
                return self._unevaluable(
                    "short_leg_days_to_expiry",
                    "the account has no decision session label — 'days remaining' has no "
                    "reference point")
            structure, blind = self._structure()
            if structure is None:
                return self._unevaluable("short_leg_days_to_expiry", blind)
            days, blind = roll_window_dte(structure, as_of)
            if days is None:
                return self._unevaluable("short_leg_days_to_expiry", blind)
            self.calculated_value = days
            return self.operator_func(days, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating short_leg_days_to_expiry for "
                         f"{self.instrument_name}: {e}", exc_info=True)
            self.calculated_value = None
            self.unknown_reason = f"error computing the overlay's remaining life: {e}"
            return False

    def _render(self, value) -> str:
        days = int(value)
        return f"{days} DTE on the short leg" if days >= 0 else \
            f"{days} DTE on the short leg (expired {abs(days)}d ago)"

    def get_description(self) -> str:
        return (f"Check if days until the SHORT leg of {self.instrument_name}'s structure "
                f"expires is {self.operator_str} {self.value}")


class CreditDecayedPctCondition(_TwoExpiryLegCondition):
    """How much of the SHORT overlay's own credit has decayed, as a percent.

    Design 2026-08-31 leaps-grid §4's buyback trigger: "roll loop at short expiry/buyback
    trigger (% of credit decayed)". ``0`` the day the overlay was sold, ``100`` when it can be
    bought back for nothing, NEGATIVE when it has gone against the position and costs more
    than it brought in. The arithmetic is ``option_lifecycle.credit_decay_pct`` — shared with
    ``decide``, one definition.

    THE BASIS IS THE LEG'S OWN ENTRY PREMIUM, not the structure's net. After one roll the
    structure's net premium is a year-old LEAPS debit mixed with several overlays' credits,
    and dividing by that would make the trigger drift with the position's history instead of
    measuring the overlay in front of it.

    Unevaluable — and so never firing, in either direction — when the overlay cannot be
    priced, when there is no held short leg, or when it was sold for nothing (an undefined
    percentage, never 100 %). "We could not price the overlay" and "the overlay is worthless"
    are the two facts this codebase spends its effort keeping apart, and here they differ by a
    roll nobody asked for.
    """

    def evaluate(self) -> bool:
        try:
            self.calculated_value = None
            self.unknown_reason = None
            from ba2_common.core.option_lifecycle import held_short_leg, pmcc_credit_decay

            structure, blind = self._structure()
            if structure is None:
                return self._unevaluable("credit_decayed_pct", blind)
            short = held_short_leg(structure)
            if short is None:
                return self._unevaluable(
                    "credit_decayed_pct",
                    "no held short leg — there is no overlay whose credit could have decayed")
            # ONE quote, for the one contract the answer depends on. Building the whole
            # chain map here would price the LEAPS on every bar for nothing.
            quote = self._quote_for(short.contract_symbol)
            decayed, blind = pmcc_credit_decay(
                structure, {short.contract_symbol: quote} if quote is not None else {})
            if decayed is None:
                return self._unevaluable("credit_decayed_pct", blind)
            self.calculated_value = decayed
            return self.operator_func(decayed, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating credit_decayed_pct for {self.instrument_name}: "
                         f"{e}", exc_info=True)
            self.calculated_value = None
            self.unknown_reason = f"error pricing the overlay against its own credit: {e}"
            return False

    def _render(self, value) -> str:
        return f"{value:.2f}% of the overlay's credit decayed"

    def get_description(self) -> str:
        return (f"Check if the decayed fraction of the short overlay's credit on "
                f"{self.instrument_name} is {self.operator_str} {self.value}%")


class LongLegDeltaCondition(_TwoExpiryLegCondition):
    """The ABSOLUTE delta of the LONG leg — the LEAPS.

    Design 2026-08-31 leaps-grid §4's third structure exit: "or (PMCC) LEAPS delta < ~0.50
    (searched on/off)". A stock replacement is a stock replacement because its delta is near
    1; once the underlying has fallen far enough that the long tracks it at half a share, the
    position that is open is not the position that was opened, and the remaining premium is
    worth more sold than held.

    ABSOLUTE delta, so the same threshold reads the same way on a put-side long if one ever
    exists — the convention ``option_selector`` already ranks on.

    Unevaluable when no quote carries a delta. That is not hypothetical: an account whose data
    source publishes no greeks answers ``None`` for every contract, and this condition then
    never fires in either direction rather than reading a missing greek as a collapsed one.
    """

    def evaluate(self) -> bool:
        try:
            self.calculated_value = None
            self.unknown_reason = None
            from ba2_common.core.option_lifecycle import held_long_leg

            structure, blind = self._structure()
            if structure is None:
                return self._unevaluable("long_leg_delta", blind)
            long_leg = held_long_leg(structure)
            if long_leg is None:
                return self._unevaluable(
                    "long_leg_delta",
                    "no held long leg — this structure has no cover whose delta to read")
            quote = self._quote_for(long_leg.contract_symbol)
            delta = getattr(quote, "delta", None) if quote is not None else None
            if delta is None:
                return self._unevaluable(
                    "long_leg_delta",
                    f"no delta for the long leg {long_leg.contract_symbol} — how closely it "
                    f"still tracks {self.instrument_name} cannot be measured")
            self.calculated_value = abs(float(delta))
            return self.operator_func(self.calculated_value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating long_leg_delta for {self.instrument_name}: {e}",
                         exc_info=True)
            self.calculated_value = None
            self.unknown_reason = f"error reading the long leg's delta: {e}"
            return False

    def _render(self, value) -> str:
        return f"{value:.4f} |delta| on the long leg"

    def get_description(self) -> str:
        return (f"Check if the LONG leg's absolute delta on {self.instrument_name} is "
                f"{self.operator_str} {self.value}")


class ShortLegDeltaCondition(_TwoExpiryLegCondition):
    """The ABSOLUTE delta of the held SHORT leg -- the "tested" trigger.

    Design 2026-12-15 csp-roll §8: a short put whose |delta| has grown is being tested, and the
    defensive roll (``roll_short_put_out``) may move it out in time before assignment. The
    sibling of ``LongLegDeltaCondition``, reading the leg ``option_lifecycle.held_short_leg``
    names (the NEAREST-expiry held short), so it means the same thing on a single-leg short put
    and on a two-expiry structure.

    Unevaluable (never fires, in either direction) with no held short leg, no quote, no delta,
    or a reading outside [0, 1] -- an absolute delta above 1 is bad data, never "very tested".
    That last rule is what lets the grid's 1.10 threshold mean OFF.
    """

    def evaluate(self) -> bool:
        try:
            self.calculated_value = None
            self.unknown_reason = None
            from ba2_common.core.option_lifecycle import held_short_leg

            structure, blind = self._structure()
            if structure is None:
                return self._unevaluable("short_leg_delta", blind)
            short = held_short_leg(structure)
            if short is None:
                return self._unevaluable(
                    "short_leg_delta",
                    "no held short leg — this structure has no short whose delta to read")
            quote = self._quote_for(short.contract_symbol)
            delta = getattr(quote, "delta", None) if quote is not None else None
            if delta is None:
                return self._unevaluable(
                    "short_leg_delta",
                    f"no delta for the short leg {short.contract_symbol} — how tested it is "
                    f"cannot be measured")
            value = abs(float(delta))
            if not np.isfinite(value) or value > 1.0:
                return self._unevaluable(
                    "short_leg_delta",
                    f"the short leg {short.contract_symbol} reports delta {delta!r}, outside "
                    f"[-1, 1] — bad data, not a measurement")
            self.calculated_value = value
            return self.operator_func(value, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating short_leg_delta for {self.instrument_name}: {e}",
                         exc_info=True)
            self.calculated_value = None
            self.unknown_reason = f"error reading the short leg's delta: {e}"
            return False

    def _render(self, value) -> str:
        return f"{value:.4f} |delta| on the short leg"

    def get_description(self) -> str:
        return (f"Check if the SHORT leg's absolute delta on {self.instrument_name} is "
                f"{self.operator_str} {self.value}")


class OptionRollCountCondition(_TwoExpiryLegCondition):
    """How many ROLL tickets have EXECUTED on the evaluated position.

    Design 2026-12-15 csp-roll §8: the cap a roll rule reads (``option_roll_count < N``),
    derived from order history (``OptionRiskManagement.executed_roll_orders``) every time, so
    there is no counter to drift and an unfilled ticket counts nothing. ``0`` for a position
    never rolled. Unevaluable only when there is no transaction to read.
    """

    def evaluate(self) -> bool:
        try:
            self.calculated_value = None
            self.unknown_reason = None
            from ba2_common.core.OptionRiskManagement import executed_roll_orders

            order = self.existing_order
            if order is None:
                return self._unevaluable("option_roll_count",
                                         "no open position on this evaluation")
            txn_id = getattr(order, "transaction_id", None)
            if txn_id is None:
                return self._unevaluable(
                    "option_roll_count",
                    f"the open {self.instrument_name} order carries no transaction — its roll "
                    f"history cannot be read")
            count = len(executed_roll_orders(txn_id))
            self.calculated_value = count
            return self.operator_func(count, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating option_roll_count for {self.instrument_name}: {e}",
                         exc_info=True)
            self.calculated_value = None
            self.unknown_reason = f"error reading the roll history: {e}"
            return False

    def _render(self, value) -> str:
        return f"{int(value)} roll(s) executed"

    def get_description(self) -> str:
        return (f"Check if the number of rolls executed on {self.instrument_name}'s position is "
                f"{self.operator_str} {self.value}")


class HasOptionPositionCondition(FlagCondition):
    """Check if this expert has an open option position for the underlying."""

    def evaluate(self) -> bool:
        try:
            from ba2_common.core.trade_repository import get_trade_repository

            # The old select().join() is unavailable under the in-memory store (its join helper
            # is in-mem ONLY), so the repository expresses it as open-transactions -> their
            # orders, giving live and backtest one implementation.
            rows = get_trade_repository().open_option_orders(
                expert_id=self.expert_recommendation.instance_id,
                underlying=self.instrument_name,
            )
            self._has = len(rows) > 0
            return self._has

        except Exception as e:
            absorb_if_benign(e)
            logger.error(
                f"Error checking option position for {self.instrument_name}: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        return f"Check if this expert has an open option position for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        has = getattr(self, '_has', None)
        if has is None:
            return None
        return f"Option position found: {'Yes' if has else 'No'}"


class CoveredCallDaysToExpiryCondition(CompareCondition):
    """Calendar days of life left on the COVERED CALL this expert wrote on the underlying.

    WHY THIS IS NOT ``days_to_expiry``. That condition resolves its option through
    ``existing_order.transaction_id``, and on an equity-entry overlay key it is handed the
    STOCK: both runtimes evaluate the OPEN_POSITIONS ruleset once per SYMBOL against the
    OLDEST entry order (``daily_engine._manage_open_positions``; live
    ``TradeManager.process_open_positions_recommendations``), and ``SellCoveredCallAction``
    writes the call on its own transaction. The anchored transaction therefore carries no
    option legs, the expiry is unmeasurable, and ``days_to_expiry`` is INERT on ``O_CC`` and
    on the wheel's covered-call phase — emitted, searched by the GA, and never able to fire.
    That was MEASURED end to end (``tests/backtest/test_covered_call_engine.py``: the written
    call expired worthless with the rule live and with it removed, identically).

    So this one resolves the written call the way ``HasCoveredCallCondition`` resolves its
    existence — through ``trade_repository.held_covered_calls`` (expert + underlying) — and
    ``close_option`` with ``close_target='covered_call'`` closes THAT call through the SAME
    resolver. One lookup, one contract, both runtimes.

    THE STANDING RULE this is the first instance of: an option exit condition anchored on the
    evaluated transaction is inert for a stock-anchored overlay key. Overlay keys must use
    repository-resolved conditions.

    Sign and unknown-discipline are ``DaysToExpiryCondition``'s, verbatim: positive while the
    call is alive, ``0`` on its expiry date, NEGATIVE past it; and an unmeasurable input
    leaves ``calculated_value`` at ``None``, returns False for EVERY operator, and renders the
    REASON rather than a plausible number. The three unmeasurable cases are all real:

    * NO covered call is held — the overlay has not written one yet, or it has already been
      bought back. "Nothing to close" is not "0 days left";
    * a held call whose ``expiry`` was never recorded;
    * TWO different expiries held at once. That is a contradiction, not a quantity: picking
      ``min()`` closes the wrong contract early and ``max()`` never closes at all, and the
      close action refuses the same shape for the same reason.
    """

    #: Rendered instead of a number when the measurement could not be made.
    unknown_reason: Optional[str] = None

    def _unevaluable(self, reason: str) -> bool:
        self.calculated_value = None
        self.unknown_reason = reason
        logger.warning(f"covered_call_days_to_expiry for {self.instrument_name} is "
                       f"unevaluable: {reason}")
        return False

    def evaluate(self) -> bool:
        try:
            self.calculated_value = None
            self.unknown_reason = None
            # The account's decision session label, as DaysToExpiryCondition (BT/live parity).
            as_of = DaysToExpiryCondition.decision_label_of(self.account)
            if as_of is None:
                return self._unevaluable(
                    "the account has no decision session label — 'days remaining' has no "
                    "reference point")

            from ba2_common.core.failure_modes import UnmeasuredValue
            from ba2_common.core.trade_repository import get_trade_repository
            try:
                rows = get_trade_repository().held_covered_calls(
                    expert_id=self.expert_recommendation.instance_id,
                    underlying=self.instrument_name)
            except UnmeasuredValue as e:
                # NAMED, not left to the broad handler below: under BA2_ERROR_MODE=enforce
                # that one re-raises anything it does not name, and an unmeasured executed
                # quantity is a RUNTIME condition this reader must answer for, not a defect
                # that should take the bar down. The answer is unevaluable -- never a fire.
                return self._unevaluable(str(e))
            if not rows:
                return self._unevaluable(
                    f"no covered call is held on {self.instrument_name} — there is no "
                    f"written call whose remaining life could be measured")
            expiries = {DaysToExpiryCondition._as_of_to_date(o.expiry)
                        for o in rows if o.expiry is not None}
            if not expiries:
                return self._unevaluable(
                    f"the covered call(s) held on {self.instrument_name} carry no recorded "
                    f"expiry — their remaining life is unknown, not zero")
            if len(expiries) > 1:
                return self._unevaluable(
                    f"{len(expiries)} different expiries are held as covered calls on "
                    f"{self.instrument_name} ({sorted(expiries)}) — 'the' remaining life is "
                    f"not a quantity, and neither min() nor max() would be an answer")
            days = (next(iter(expiries)) - as_of).days
            self.calculated_value = days
            return self.operator_func(days, self.value)
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating covered_call_days_to_expiry for "
                         f"{self.instrument_name}: {e}", exc_info=True)
            self.calculated_value = None
            self.unknown_reason = f"error computing the covered call's remaining life: {e}"
            return False

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            reason = getattr(self, "unknown_reason", None)
            return f"unknown ({reason})" if reason else None
        days = int(self.calculated_value)
        return (f"{days} DTE on the covered call" if days >= 0
                else f"{days} DTE on the covered call (expired {abs(days)}d ago)")

    def get_description(self) -> str:
        return (f"Check if days until the covered call written on {self.instrument_name} "
                f"expires is {self.operator_str} {self.value}")


class HasCoveredCallCondition(FlagCondition):
    """Check if this expert has an open covered call (short CALL) on the underlying."""

    def evaluate(self) -> bool:
        try:
            from ba2_common.core.trade_repository import get_trade_repository
            from ba2_common.core.types import OptionRight, OrderDirection

            # See HasOptionPositionCondition for why this goes through the repository.
            rows = get_trade_repository().open_option_orders(
                expert_id=self.expert_recommendation.instance_id,
                underlying=self.instrument_name,
                option_type=OptionRight.CALL, side=OrderDirection.SELL,
                option_strategy="covered_call",
            )
            self._has = len(rows) > 0
            return self._has

        except Exception as e:
            absorb_if_benign(e)
            logger.error(
                f"Error checking covered call for {self.instrument_name}: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        return f"Check if this expert has an open covered call for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        has = getattr(self, '_has', None)
        if has is None:
            return None
        return f"Covered call found: {'Yes' if has else 'No'}"


class HasProtectivePutCondition(FlagCondition):
    """Check if this expert has an open protective put (long PUT) on the underlying."""

    def evaluate(self) -> bool:
        try:
            from ba2_common.core.trade_repository import get_trade_repository
            from ba2_common.core.types import OptionRight, OrderDirection

            # See HasOptionPositionCondition for why this goes through the repository.
            rows = get_trade_repository().open_option_orders(
                expert_id=self.expert_recommendation.instance_id,
                underlying=self.instrument_name,
                option_type=OptionRight.PUT, side=OrderDirection.BUY,
                option_strategy="protective_put",
            )
            self._has = len(rows) > 0
            return self._has

        except Exception as e:
            absorb_if_benign(e)
            logger.error(
                f"Error checking protective put for {self.instrument_name}: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        return f"Check if this expert has an open protective put for {self.instrument_name}"

    def get_actual_value_display(self) -> Optional[str]:
        has = getattr(self, '_has', None)
        if has is None:
            return None
        return f"Protective put found: {'Yes' if has else 'No'}"


class HasAssignedSharesCondition(FlagCondition):
    """True when this expert holds stock it did NOT buy — the leg of an assigned short put.

    ``has_buy_position`` cannot express this. It fires on ANY open equity long the expert
    holds, so a wheel's covered-call overlay hung off it writes calls over ordinary stock
    the same expert bought outright, capping upside on a position that was never meant to
    be covered. That is the whole reason the assignment writes
    ``meta_data["origin"] = "csp_assignment"`` — until this condition existed nothing read
    it back.

    Deliberately a CONDITION rather than a narrowing of
    ``_OptionEntryAction._held_equity_shares``: coverage and eligibility are different
    questions. A covered call written over 100 assigned + 100 bought shares is still fully
    covered, so the SIZING input must keep counting every share whatever its provenance
    (narrowing it would under-size genuinely covered positions — the same bug, quieter).
    Whether the overlay should fire at all is a ruleset decision, and rulesets speak in
    conditions. Opt-in: existing rulesets are untouched; a wheel ANDs this into its trigger.
    """

    def evaluate(self) -> bool:
        try:
            from ba2_common.core.trade_repository import get_trade_repository
            from ba2_common.core.types import OrderDirection, TXN_ORIGIN_CSP_ASSIGNMENT

            # Repository, never a raw select(): Transaction is an IN_MEM_MODEL, so under the
            # backtest store a select() returns EMPTY instead of raising (see
            # HasBuyPositionCondition).
            open_txns = get_trade_repository().open_transactions(
                expert_id=self.expert_recommendation.instance_id,
                symbol=self.instrument_name, side=OrderDirection.BUY,
            )
            self._has = any(
                isinstance(t.meta_data, dict)
                and t.meta_data.get("origin") == TXN_ORIGIN_CSP_ASSIGNMENT
                for t in open_txns
            )
            return self._has
        except Exception as e:
            absorb_if_benign(e)
            logger.error(
                f"Error checking assigned shares for {self.instrument_name}: {e}", exc_info=True)
            return False

    def get_description(self) -> str:
        return (f"Check if this expert holds {self.instrument_name} shares acquired by "
                f"option assignment")

    def get_actual_value_display(self) -> Optional[str]:
        has = getattr(self, '_has', None)
        if has is None:
            return None
        return f"Assigned shares found: {'Yes' if has else 'No'}"


class MarketConditionCompare(CompareCondition):
    """Base of the GENERATED market-condition gates (one subclass per registered field; see
    ``market_condition_condition_class``). Design 2026-09-15 §4.1/§5/§7.

    Reads the observation for ``FIELD`` from the evaluation's ``MarketConditionContext``
    (resolved lazily through the seam above) at the context's ``prior_session``. NUMERIC
    fields accept only strict ``<``/``>`` (equality passes neither); CATEGORICAL fields only
    ``==`` against the float code. Any other operator raises ``ValueError`` at construction.

    UNKNOWN NEVER PASSES: no context (``no_context``), no feature row (``missing_session``) or
    any non-``valid`` observation -> ``calculated_value`` None, ``evaluate()`` False, and
    ``last_status``/``last_reason`` say why. The recorder is called only on a valid read.

    WIRING DEFECTS RAISE (they are never an "unknown" the GA could learn "mode=off wins" from):
    a resolver returning a non-context (``TypeError``), a feature row that does not carry
    ``FIELD`` (``LookupError`` -- leaves are placed by profile, so this is a launcher/reader
    bug), and any exception from the reader or recorder.

    EXCEPT ON A LIVE EXIT PASS (``market_condition_live.current_exit_pass()`` is set): there an
    exception from ``reader.observe`` and the missing-field ``LookupError`` read UNKNOWN
    (``no_context``, the cause in the reason) instead of raising, because one raising leaf
    aborts the whole ruleset evaluation for the symbol and skips every stop, take-profit and
    close rule of the position. They are still defects, so they stay LOUD: an ERROR with the
    traceback once per (expert, field, exception type) per process, then a WARNING each time.
    The entry pass and the backtest are unchanged: both still raise.
    """

    #: Canonical market-condition field name (== ExpertEventType value). Set by the factory.
    FIELD: str = ""
    #: "numeric" | "categorical" -- the FieldSpec kind. Set by the factory.
    KIND: str = ""
    #: Operators this field's leaves may use. Set by the factory from KIND.
    ALLOWED_OPERATORS: frozenset = frozenset()

    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, operator_str: str, value: float,
                 existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, operator_str, value,
                         existing_order)
        if not self.FIELD or not self.ALLOWED_OPERATORS:
            raise TypeError(f"{type(self).__name__} has no FIELD/ALLOWED_OPERATORS: build it "
                            f"with market_condition_condition_class(field)")
        if operator_str not in self.ALLOWED_OPERATORS:
            raise ValueError(f"{self.FIELD} ({self.KIND}) accepts only "
                             f"{sorted(self.ALLOWED_OPERATORS)}, got {operator_str!r}")
        self.last_status: Optional[str] = None
        self.last_reason: str = ""

    def _unknown(self, status: str, reason: str) -> bool:
        self.calculated_value = None
        self.last_status = status
        self.last_reason = reason
        logger.debug("Market condition %s for %s is unknown (%s): %s",
                     self.FIELD, self.instrument_name, status, reason)
        return False

    def _unknown_on_exit_pass(self, exc: BaseException) -> bool:
        """Call ONLY from an ``except`` block handling ``exc``. Outside a live exit pass,
        re-raise it unchanged (entry pass, backtest, ruleset test page). On an exit pass, read
        unknown with the cause in the reason, loudly (see the class docstring)."""
        from ba2_common.core.market_condition_live import current_exit_pass

        exit_pass = current_exit_pass()
        if exit_pass is None:
            raise
        # DELIBERATELY broad, named so it survives BA2_ERROR_MODE=enforce: on an exit pass no
        # market-condition defect may stop the position's other exit rules. The refusals
        # failure_modes never absorbs still propagate.
        absorb_if_benign(exc, Exception)
        expert_id = exit_pass.expert_instance_id
        reason = (f"market-condition leaf {self.FIELD} for {self.instrument_name} could not be "
                  f"evaluated on the open-positions pass of expert instance {expert_id} "
                  f"({type(exc).__name__}: {exc}): a market-condition wiring defect; the gate is "
                  f"unknown and never passes, every other exit rule still runs")
        key = (expert_id, self.FIELD, type(exc).__name__)
        with _exit_pass_leaf_errors_lock:
            first = key not in _exit_pass_leaf_errors_reported
            _exit_pass_leaf_errors_reported.add(key)
        if first:
            logger.error(reason, exc_info=exc)
        else:
            logger.warning(reason + " (repeat of an error already logged with its traceback)")
        return self._unknown(_MC_STATUS_NO_CONTEXT, reason)

    def evaluate(self) -> bool:
        global _warned_no_market_condition_resolver
        ctx = resolve_market_condition_context(self.account, self.instrument_name,
                                               self.expert_recommendation)
        if ctx is None:
            if _market_condition_context_resolver is None and not _warned_no_market_condition_resolver:
                _warned_no_market_condition_resolver = True
                logger.warning(
                    "Market-condition leaf %s evaluated with NO context resolver installed: "
                    "every market-condition gate in this process is unknown and never passes "
                    "(%s)", self.FIELD, NO_MARKET_CONDITION_CONTEXT_REASON)
            resolver = _market_condition_context_resolver
            if resolver is not None:
                # A resolver IS installed but has no context for this evaluation (live: a leaf
                # outside a market-condition decision scope). Never raise -- exit rulesets must keep
                # running -- but say so ONCE per cause instead of a DEBUG line per evaluation.
                reason = getattr(resolver, "no_context_reason", None) or \
                    "the installed market-condition resolver has no context for this evaluation"
                # PER-SYMBOL FIRST. A resolver can refuse ONE symbol for a reason of its
                # own -- live, a pinned snapshot that carries no rows for it -- and
                # collapsing that into the resolver's one class-level sentence is how
                # "this sleeve stopped entering NVDA in March" stays invisible. The
                # generic reason is the fallback, not the only answer.
                reason_for = getattr(resolver, "no_context_reason_for", None)
                per_symbol = reason_for(self.instrument_name) if callable(reason_for) else None
                if per_symbol:
                    reason = per_symbol
                # Keyed on (field, reason), not the field alone: the reasons are bounded
                # (one per uncovered symbol plus the generic one), and one WARNING per
                # distinct CAUSE is the point of warning at all.
                warned_key = (self.FIELD, reason)
                if warned_key not in _warned_no_market_condition_context_fields:
                    _warned_no_market_condition_context_fields.add(warned_key)
                    logger.warning("Market-condition leaf %s (%s): %s",
                                   self.FIELD, self.instrument_name, reason)
                return self._unknown(_MC_STATUS_NO_CONTEXT, reason)
            return self._unknown(_MC_STATUS_NO_CONTEXT, NO_MARKET_CONDITION_CONTEXT_REASON)
        session = ctx.prior_session
        try:
            values = ctx.reader.observe(self.instrument_name, session)
            if values is None:
                return self._unknown(_MC_STATUS_MISSING_SESSION,
                                     f"no feature row for {self.instrument_name} at {session}")
            by_field = values.by_field()
            # INSIDE the guard: a composite row resolves a live chain profile's field LAZILY (the
            # read happens here, not in observe), and its failure must meet the same exit-pass
            # contract as a failing observe -- unknown on a live exit pass, raised otherwise.
            obs = by_field.get(self.FIELD)
        except Exception as e:
            return self._unknown_on_exit_pass(e)   # re-raises unless on a live exit pass
        if obs is None:
            try:
                raise LookupError(
                    f"feature row for {self.instrument_name} at {session} carries no "
                    f"{self.FIELD!r} (row fields: {sorted(by_field)!r}) -- the reader was not "
                    f"built for this field's profile")
            except LookupError as e:
                return self._unknown_on_exit_pass(e)   # re-raises unless on a live exit pass
        if obs.status != _MC_STATUS_VALID:
            return self._unknown(obs.status, obs.reason)
        self.calculated_value = obs.value
        self.last_status = obs.status
        self.last_reason = obs.reason
        if ctx.recorder is not None:
            ctx.recorder(self.instrument_name, session, values)
        return self.operator_func(obs.value, self.value)

    def _code_name(self, code) -> Optional[str]:
        """The categorical value name for ``code``; None for numeric fields (no registry read)."""
        if self.KIND != "categorical":
            return None
        for name, c in _mc_field_codes(self.FIELD).items():  # memoised; cleared on registration
            if float(c) == float(code):
                return name
        return None

    def get_description(self) -> str:
        shown = self.value
        name = self._code_name(self.value)
        if name is not None:
            shown = f"{name} ({float(self.value):g})"
        return f"Check if {self.instrument_name} {self.FIELD} is {self.operator_str} {shown}"

    def get_actual_value_display(self) -> Optional[str]:
        if self.calculated_value is None:
            return f"unknown ({self.last_status})" if self.last_status else None
        name = self._code_name(self.calculated_value)
        if name is not None:
            return name
        return f"{self.calculated_value:.4g}"


_warned_no_market_condition_resolver = False
#: ``(field, reason)`` pairs already warned about for "resolver installed, no context":
#: one WARNING per distinct CAUSE per process, not per field -- a per-symbol coverage
#: reason is a different failure from "no decision scope is open".
_warned_no_market_condition_context_fields: set = set()

#: ``(expert instance id, field, exception type name)`` whose exit-pass leaf evaluation error was
#: already logged at ERROR with its traceback (``MarketConditionCompare._unknown_on_exit_pass``).
#: Per PROCESS: a persistent wiring defect logs its traceback once, then WARNING lines.
_exit_pass_leaf_errors_reported: set = set()
_exit_pass_leaf_errors_lock = threading.Lock()

#: Re-exported, not re-typed. The table lives beside ``FieldSpec`` in ``market_conditions``
#: because the rule EDITOR has to offer exactly what this class accepts: a second copy here is a
#: list that drifts, and the drift is invisible until a deployed rule raises at condition
#: construction on a Monday morning.
_OPERATORS_BY_KIND = _mc_operators_by_kind

#: Memo keyed by the FieldSpec itself, so a field re-registered with a different spec (e.g. a
#: different kind) never gets a stale class back.
_MARKET_CONDITION_CLASSES: Dict[Any, Type[MarketConditionCompare]] = {}


def _class_name_for_field(field: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in field.split("_") if p) + "Condition"


def market_condition_condition_class(field: str) -> Type[MarketConditionCompare]:
    """The (memoised) ``MarketConditionCompare`` subclass for a REGISTERED field, e.g.
    ``underlying_adx_14`` -> ``UnderlyingAdx14Condition``. KeyError for an unknown field.

    The memo is keyed by the FieldSpec, not the field name: ANY spec change on re-registration
    yields a NEW class, and a second ``register_market_condition_conditions()`` then hits the
    CONDITION_MAP conflict guard on purpose (a changed field must not silently keep serving
    rules built against the old spec).

    The class is also bound as a module global under its own name, so it pickles by
    reference (GA workers spawn on Windows; distributed payloads pickle). If that name is
    unbound, or bound to a generated class for the SAME field, it is (re)bound so the latest
    class pickles; bound to anything else (e.g. a hand-written condition class whose name a
    field happens to generate) raises ``ValueError`` rather than silently keeping the wrong one."""
    spec = _mc_field_spec(field)  # KeyError naming the known fields
    cls = _MARKET_CONDITION_CLASSES.get(spec)
    if cls is not None:
        return cls
    name = _class_name_for_field(spec.name)
    bound = globals().get(name)
    if bound is not None and not (isinstance(bound, type) and issubclass(bound, MarketConditionCompare)
                                  and bound.FIELD == spec.name):
        raise ValueError(f"market-condition field {spec.name!r} generates class name {name!r}, which "
                         f"is already bound in {__name__} to {bound!r}")
    cls = type(name, (MarketConditionCompare,), {
        "FIELD": spec.name,
        "KIND": spec.kind,
        "ALLOWED_OPERATORS": _OPERATORS_BY_KIND[spec.kind],
        "__doc__": f"Market-condition gate on {spec.name} ({spec.kind}); see MarketConditionCompare.",
        "__module__": __name__,
        "__qualname__": name,
    })
    _MARKET_CONDITION_CLASSES[spec] = cls
    globals()[name] = cls
    return cls


# Factory function to create conditions based on event type

# (from_rating, to_rating) for the six 3-bucket rating TRANSITION events, all served by
# RatingChangeCondition. Module level (not rebuilt per call) and importable, so the
# "every registered condition is reachable from a rule" invariant test can read the
# REAL registry rather than a copy of it that could drift.
RATING_CHANGE_CONDITIONS: Dict[ExpertEventType, tuple] = {
    ExpertEventType.F_RATING_NEGATIVE_TO_NEUTRAL: (OrderRecommendation.SELL, OrderRecommendation.HOLD),
    ExpertEventType.F_RATING_NEGATIVE_TO_POSITIVE: (OrderRecommendation.SELL, OrderRecommendation.BUY),
    ExpertEventType.F_RATING_NEUTRAL_TO_NEGATIVE: (OrderRecommendation.HOLD, OrderRecommendation.SELL),
    ExpertEventType.F_RATING_NEUTRAL_TO_POSITIVE: (OrderRecommendation.HOLD, OrderRecommendation.BUY),
    ExpertEventType.F_RATING_POSITIVE_TO_NEGATIVE: (OrderRecommendation.BUY, OrderRecommendation.SELL),
    ExpertEventType.F_RATING_POSITIVE_TO_NEUTRAL: (OrderRecommendation.BUY, OrderRecommendation.HOLD),
}

# ExpertEventType -> the TradeCondition subclass that implements it. The REGISTRY: every
# event type a rule can name must appear here (or in RATING_CHANGE_CONDITIONS above), and
# every entry here must have a rule_builders.FIELD_EVENT / FLAG_FIELD_EVENT mapping or a
# rule leaf naming it is silently dropped before the engine ever sees it. That invariant is
# enforced by tests/test_condition_registry_coverage.py.
class BenchmarkRegimeCompare(CompareCondition):
    """Base of the SPY benchmark regime gates (``SpyTrendRegimeCondition``/``SpyVolRegimeCondition``).
    Plan 2026-10-24-spy-regime-gate.

    ONE set-membership leaf: ``field == mode code`` (the code a ``benchmark_regime`` mode table
    names; ``above_200`` accepts both ``up`` and ``pullback``). It reads the regime the host
    published through ``benchmark_regime.set_benchmark_regime`` -- the backtest from its
    precomputed calendar, live from FINISHED SPY sessions -- never a per-instrument feature row,
    so there is no context, reader or recorder here.

    UNKNOWN NEVER PASSES and says why: nothing published (``no_regime``, with the host's failure
    reason when it set one) or this axis unclassifiable (``insufficient_history``, the axis
    reason). A stale mode code raises at construction, not at the first evaluation.
    """

    #: Canonical field name (== ExpertEventType value). Set by the subclass.
    FIELD: str = ""
    #: Axis word used in the description. Set by the subclass.
    AXIS: str = ""

    def __init__(self, account: AccountInterface, instrument_name: str,
                 expert_recommendation: ExpertRecommendation, operator_str: str, value: float,
                 existing_order: Optional[TradingOrder] = None):
        super().__init__(account, instrument_name, expert_recommendation, operator_str, value,
                         existing_order)
        if not self.FIELD:
            raise TypeError(f"{type(self).__name__} has no FIELD: use SpyTrendRegimeCondition or "
                            f"SpyVolRegimeCondition")
        if operator_str != "==":
            raise ValueError(f"{self.FIELD} (categorical) accepts only ['=='], got {operator_str!r}")
        self.mode = _br.mode_for_code(self.FIELD, value)   # ValueError on an unknown code
        self.state: Optional[str] = None
        self.last_status: Optional[str] = None
        self.last_reason: str = ""

    def _unknown(self, status: str, reason: str) -> bool:
        self.calculated_value = None
        self.state = None
        self.last_status = status
        self.last_reason = reason
        logger.debug("Benchmark regime %s for %s is unknown (%s): %s",
                     self.FIELD, self.instrument_name, status, reason)
        return False

    def evaluate(self) -> bool:
        regime = _br.get_benchmark_regime()
        if regime is None:
            why = _br.get_benchmark_regime_failure() or "the host published none for this decision"
            return self._unknown("no_regime", f"no benchmark regime is published for this decision: {why}")
        axis = "trend" if self.FIELD == _br.TREND_FIELD else "vol"
        state = getattr(regime, axis)
        if state is None:
            return self._unknown("insufficient_history",
                                 getattr(regime, f"{axis}_reason") or f"{self.FIELD} is unknown")
        self.state = state
        self.calculated_value = float(_br.CODES_BY_FIELD[self.FIELD][state])
        self.last_status = "valid"
        self.last_reason = ""
        return _br.state_matches(self.FIELD, self.value, state)

    def get_description(self) -> str:
        members = ", ".join(sorted(_br.MODE_STATES[self.FIELD][self.mode]))
        return f"Check if the SPY {self.AXIS} regime is {self.mode} ({members})"

    def get_actual_value_display(self) -> Optional[str]:
        if self.state is not None:
            return self.state
        return f"unknown ({self.last_status})" if self.last_status else None


class SpyTrendRegimeCondition(BenchmarkRegimeCompare):
    FIELD = _br.TREND_FIELD
    AXIS = "trend"


class SpyVolRegimeCondition(BenchmarkRegimeCompare):
    FIELD = _br.VOL_FIELD
    AXIS = "volatility"


CONDITION_MAP: Dict[ExpertEventType, type] = {
    ExpertEventType.F_BEARISH: BearishCondition,
    ExpertEventType.F_BULLISH: BullishCondition,
    ExpertEventType.F_HAS_NO_POSITION: HasNoPositionCondition,
    ExpertEventType.F_HAS_POSITION: HasPositionCondition,
    ExpertEventType.F_HAS_BUY_POSITION: HasBuyPositionCondition,
    ExpertEventType.F_HAS_SELL_POSITION: HasSellPositionCondition,
    ExpertEventType.F_HAS_NO_POSITION_ACCOUNT: HasNoPositionAccountCondition,
    ExpertEventType.F_HAS_POSITION_ACCOUNT: HasPositionAccountCondition,
    ExpertEventType.F_LONG_TERM: LongTermCondition,
    ExpertEventType.F_MEDIUM_TERM: MediumTermCondition,
    ExpertEventType.F_SHORT_TERM: ShortTermCondition,
    ExpertEventType.F_CURRENT_RATING_POSITIVE: CurrentRatingPositiveCondition,
    ExpertEventType.N_REC_DIRECTION: RecommendationDirectionCondition,
    ExpertEventType.F_CURRENT_RATING_OVERWEIGHT: CurrentRatingOverweightCondition,
    ExpertEventType.F_CURRENT_RATING_NEUTRAL: CurrentRatingNeutralCondition,
    ExpertEventType.F_CURRENT_RATING_UNDERWEIGHT: CurrentRatingUnderweightCondition,
    ExpertEventType.F_CURRENT_RATING_NEGATIVE: CurrentRatingNegativeCondition,
    ExpertEventType.F_RATING_UPGRADED: RatingUpgradedCondition,
    ExpertEventType.F_RATING_DOWNGRADED: RatingDowngradedCondition,
    ExpertEventType.F_HIGHRISK: HighRiskCondition,
    ExpertEventType.F_MEDIUMRISK: MediumRiskCondition,
    ExpertEventType.F_LOWRISK: LowRiskCondition,
    ExpertEventType.F_NEW_TARGET_HIGHER: NewTargetHigherCondition,
    ExpertEventType.F_NEW_TARGET_LOWER: NewTargetLowerCondition,
    ExpertEventType.N_EXPECTED_PROFIT_TARGET_PERCENT: ExpectedProfitTargetPercentCondition,
    ExpertEventType.N_PERCENT_TO_CURRENT_TARGET: PercentToCurrentTargetCondition,
    ExpertEventType.N_PERCENT_TO_NEW_TARGET: PercentToNewTargetCondition,
    ExpertEventType.N_NEW_TARGET_PERCENT: NewTargetPercentCondition,
    ExpertEventType.N_PROFIT_LOSS_AMOUNT: ProfitLossAmountCondition,
    ExpertEventType.N_PROFIT_LOSS_PERCENT: ProfitLossPercentCondition,
    ExpertEventType.N_LOSS_PCT_OF_MAX_LOSS: LossPctOfMaxLossCondition,
    ExpertEventType.N_PROFIT_MULTIPLE_OF_PREMIUM: ProfitMultipleOfPremiumCondition,
    ExpertEventType.N_DAYS_OPENED: DaysOpenedCondition,
    ExpertEventType.N_DAYS_SINCE_LAST_CLOSE: DaysSinceLastCloseCondition,
    ExpertEventType.N_DAYS_SINCE_LAST_PROFITABLE_CLOSE: DaysSinceLastProfitableCloseCondition,
    ExpertEventType.N_DAYS_SINCE_LAST_LOSING_CLOSE: DaysSinceLastLosingCloseCondition,
    ExpertEventType.N_CONFIDENCE: ConfidenceCondition,
    ExpertEventType.N_PRICE_VS_TARGET_LOW_PERCENT: PriceVsTargetLowCondition,
    ExpertEventType.N_PRICE_VS_TARGET_HIGH_PERCENT: PriceVsTargetHighCondition,
    ExpertEventType.N_PRICE_VS_TARGET_CONSENSUS_PERCENT: PriceVsTargetConsensusCondition,
    ExpertEventType.N_INSTRUMENT_ACCOUNT_SHARE: InstrumentAccountShareCondition,
    ExpertEventType.N_PERCENT_OPEN_TO_NEW_TARGET: PercentOpenToNewTargetCondition,
    ExpertEventType.N_PERCENT_BELOW_RECENT_HIGH: PercentBelowRecentHighCondition,
    ExpertEventType.N_PULLBACK_RSI_2: PullbackRsi2Condition,
    ExpertEventType.N_PULLBACK_RSI_3: PullbackRsi3Condition,
    ExpertEventType.N_PULLBACK_RSI_4: PullbackRsi4Condition,
    ExpertEventType.N_PULLBACK_RSI_5: PullbackRsi5Condition,
    ExpertEventType.N_PRICE_VS_SMA200_PERCENT: PriceVsSma200Condition,
    ExpertEventType.N_PERCENT_ABOVE_RECENT_LOW: PercentAboveRecentLowCondition,
    ExpertEventType.N_IV_RANK: IVRankCondition,
    ExpertEventType.N_RELATIVE_VOLUME: RelativeVolumeCondition,
    ExpertEventType.N_IV_TO_REALIZED_VOL: IVToRealizedVolCondition,
    ExpertEventType.N_DAYS_TO_EARNINGS: DaysToEarningsCondition,
    ExpertEventType.N_REC_DAYS_TO_EARNINGS: RecommendationDaysToEarningsCondition,
    ExpertEventType.N_DAYS_AFTER_EVENT: DaysAfterEventCondition,
    ExpertEventType.N_ENTRY_TAG: EntryTagCondition,
    ExpertEventType.N_STRUCTURE_SHARE: StructureShareCondition,
    ExpertEventType.N_DAYS_TO_EXPIRY: DaysToExpiryCondition,
    ExpertEventType.N_SHORT_LEG_DAYS_TO_EXPIRY: ShortLegDaysToExpiryCondition,
    ExpertEventType.N_COVERED_CALL_DAYS_TO_EXPIRY: CoveredCallDaysToExpiryCondition,
    ExpertEventType.N_CREDIT_DECAYED_PCT: CreditDecayedPctCondition,
    ExpertEventType.N_LONG_LEG_DELTA: LongLegDeltaCondition,
    ExpertEventType.N_SHORT_LEG_DELTA: ShortLegDeltaCondition,
    ExpertEventType.N_OPTION_ROLL_COUNT: OptionRollCountCondition,
    ExpertEventType.F_HAS_OPTION_POSITION: HasOptionPositionCondition,
    ExpertEventType.F_HAS_COVERED_CALL: HasCoveredCallCondition,
    ExpertEventType.F_HAS_PROTECTIVE_PUT: HasProtectivePutCondition,
    ExpertEventType.F_HAS_ASSIGNED_SHARES: HasAssignedSharesCondition,
    # Not generated from PROFILES (the benchmark fields are no profile); see BenchmarkRegimeCompare.
    ExpertEventType.N_SPY_TREND_REGIME: SpyTrendRegimeCondition,
    ExpertEventType.N_SPY_VOL_REGIME: SpyVolRegimeCondition,
}


def register_market_condition_conditions() -> List[str]:
    """Map every field of every registered market-condition profile into ``CONDITION_MAP``
    (``ExpertEventType(field)`` -> its generated class). Idempotent; called at import for the
    profiles registered then, and re-callable after ``market_conditions.register_profile``.

    A field with no ``ExpertEventType`` member (enum members cannot be added at runtime) is
    SKIPPED with a WARNING and its name returned -- tests/test_market_condition_conditions.py
    fails for any registered field without a member, so a skip never survives CI. Raises if an
    event type is already mapped to a different class (a registry clash)."""
    skipped: List[str] = []
    fields = [f.name for prof in _MC_PROFILES.values() for f in prof.fields]
    for field in fields:
        try:
            event = ExpertEventType(field)
        except ValueError:
            logger.warning("Market-condition field %r has no ExpertEventType member; "
                           "no condition registered for it", field)
            skipped.append(field)
            continue
        cls = market_condition_condition_class(field)
        existing = CONDITION_MAP.get(event)
        if existing is not None and existing is not cls:
            raise ValueError(f"CONDITION_MAP[{event.name}] is already {existing.__name__}; "
                             f"refusing to replace it with {cls.__name__}")
        CONDITION_MAP[event] = cls
    return skipped


register_market_condition_conditions()

#: Explicit names for the ohlcv-v1 gates (the generated classes, not hand-written ones).
UnderlyingTrendSlopeCondition = market_condition_condition_class(ExpertEventType.N_UNDERLYING_TREND_SLOPE.value)
UnderlyingAdxCondition = market_condition_condition_class(ExpertEventType.N_UNDERLYING_ADX.value)
UnderlyingRealizedVolRatioCondition = market_condition_condition_class(ExpertEventType.N_UNDERLYING_RV_RATIO.value)


def create_condition(event_type: ExpertEventType, account: AccountInterface,
                    instrument_name: str, expert_recommendation: ExpertRecommendation,
                    existing_order: Optional[TradingOrder] = None,
                    operator_str: Optional[str] = None, value: Optional[float] = None) -> TradeCondition:
    """
    Factory function to create appropriate condition based on event type.
    """
    if event_type in RATING_CHANGE_CONDITIONS:
        from_rating, to_rating = RATING_CHANGE_CONDITIONS[event_type]
        return RatingChangeCondition(account, instrument_name, expert_recommendation,
                                   from_rating, to_rating, existing_order)
    condition_class = CONDITION_MAP.get(event_type)
    if not condition_class:
        raise ValueError(f"Unknown event type: {event_type}")
    if issubclass(condition_class, FlagCondition):
        return condition_class(account, instrument_name, expert_recommendation, existing_order)
    elif issubclass(condition_class, CompareCondition):
        if operator_str is None or value is None:
            raise ValueError(f"Operator and value required for numeric condition: {event_type}")
        return condition_class(account, instrument_name, expert_recommendation, operator_str, value, existing_order)
    else:
        raise ValueError(f"Unknown condition class type for: {event_type}")