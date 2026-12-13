"""``BacktestAccount`` — a simulated broker implementing the live ``AccountInterface``.

The whole point of the design (§5) is to reuse the live decision/sizing/order code
unchanged: the real expert -> ``Recommendation`` -> ``TradeConditions`` -> classic
``TradeRiskManagement`` -> ``position_sizing`` -> ``account.submit_order()`` path runs
against THIS simulated broker. ``BacktestAccount`` therefore inherits ALL of
``AccountInterface``'s concrete orchestration (``submit_order`` validation/persistence,
``refresh_transactions`` lifecycle, ``close_transaction*``, the ``_validate_*`` helpers,
wash-trade locks) and only implements the broker-specific abstracts.

Equities-only v1: it inherits ``AccountInterface`` (NOT ``OptionsAccountInterface``).

This module (Phase 2 Task 2) implements:
  * the in-memory ledger (cash / signed positions / equity snapshots),
  * the 12 ``ReadOnlyAccountInterface`` abstracts + ``get_settings_definitions``,
  * the price-cache override (the critical gotcha — see ``get_instrument_current_price``),
  * ``snapshot_equity`` (the engine calls it per bar to build the equity curve).

The 6 trading abstracts (``_submit_order_impl``, ``cancel_order``, ``modify_order``,
``adjust_tp``/``adjust_sl``/``adjust_tp_sl``) plus the ``refresh_orders`` FILL ENGINE
implement the full per-bar fill / TP-SL / OCO engine (Phase 2 Task 3). All 18 abstracts
are concrete so the class instantiates (``__abstractmethods__`` is empty).

The fill engine (``refresh_orders``) is the heart of the simulator. Each invocation:
  1. ACTIVATES dependent WAITING_TRIGGER legs whose parent order has reached its trigger
     status (the inherited ``submit_order`` stages TP/SL/OCO legs as WAITING_TRIGGER with
     ``depends_on_order``/``depends_order_status_trigger`` exactly like AlpacaAccount);
  2. EVALUATES every working order against the chosen bar — MARKET fills at next-bar
     open (±slippage), LIMIT fills only when the bar's range crosses the limit, STOP
     triggers when the bar's range crosses the stop (then fills at stop ±slippage);
  3. APPLIES fills to the cash/position ledger (commission charged per fill);
  4. CANCELS the OCO sibling when one OCO leg fills (so the transaction closes on the
     first leg and the other does not also execute).

Transaction lifecycle (WAITING->OPENED->CLOSED) is NOT re-implemented here: the inherited
``refresh_transactions`` derives it from order states. The engine calls
``refresh_orders()`` then ``refresh_transactions()`` per bar. ``refresh_transactions``
recognises a TP/SL close via ``"OCO-" in comment`` or ``order_type == OrderType.OCO`` on a
filled dependent leg, so our legs MUST carry that marker.

Field/enum names verified against the installed ba2_common:
  * TradingOrder cols: id, account_id, symbol, quantity, side (OrderDirection),
    order_type (OrderType), status (OrderStatus), filled_qty, open_price, limit_price,
    stop_price, broker_order_id, depends_on_order, depends_order_status_trigger,
    transaction_id, comment, created_at, ...
  * OrderStatus has classmethods get_terminal_statuses()/get_executed_statuses()/
    get_active_statuses()/get_unfilled_statuses() (NOT get_open_order_statuses — that one
    does not exist). WAITING_TRIGGER is in get_active_statuses() but NOT get_unfilled_statuses().
  * AccountDefinition cols: id, name, provider, description.
  * Transaction has NO entry_order_id column; the market-entry order is the TradingOrder
    with transaction_id == txn.id AND depends_on_order IS NULL.
"""
from __future__ import annotations

import bisect
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ba2_common.core.interfaces.AccountInterface import AccountInterface
from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
from ba2_common.core.models import TradingOrder, Transaction
from ba2_common.core.knowability import NoDecisionPrice
from ba2_common.core.types import (
    OrderStatus,
    OrderType,
    OrderDirection,
    OrderOpenType,
    TransactionStatus,
    AssetClass,
    OptionRight,
    OptionCloseReason,
)
from ba2_common.core.option_types import OptionPosition
from ba2_common.core.option_trade_record import (
    exit_record as option_exit_record, settlement_close_reason,
)
from ba2_common.core.market_calendar import backtest_decision_label, decision_data_session
from ba2_common.core.utils import as_utc_key
from ba2_common.core.suspension_events import is_suspended, symbols_to_liquidate, terminal_exit
from ba2_common.core.failure_modes import must_measure
from ba2_common.core.option_bs import bs_price
from ba2_common.core.option_payoff import PayoffLeg, position_value_bounds
from ba2_common.core import option_spread_model as _osm
from ba2_common.core.db import get_db, get_instance, add_instance, update_instance
from ba2_common.core.trade_store import orders_where, transactions_where
from ba2_common.core.assignment_hold import (
    assigned_stock_entry_data,
    holds_assigned_stock,
    resolve_assigned_stock_hold_policy,
)
from ba2_common.core.entry_order import entry_order_for_transaction
from ba2_common.core.entry_tag import order_entry_tag

from .price_source import AsOfPriceSource
from .options_provider import HistoricalOptionsProvider

import logging

logger = logging.getLogger(__name__)

# ``TradingOrder.data`` key marking a book-keeping fill that moved no cash commission (option
# expiry/assignment closes, the assignment-created stock lot, forced stock liquidations).
# ``get_round_trip_trades`` skips these when charging commission per fill. The post-assignment
# next-bar liquidation is NOT one of them: it pays an equity market fill's costs.
SYNTHETIC_FILL_KEY = "synthetic_fill"

#: The fill-time re-base counters (``BacktestAccount.fill_rebase_counters``), published in
#: ``results["fill_rebase"]``. ``no_reference`` = an entry with a stop and NO usable anchor (its stop
#: kept the pre-fill level): judged by ``DailyBacktestEngine.refuse_if_rebase_unanchored``.
#: ``fallback_reference`` = the stop carried no stamp and the entry-order chain supplied the anchor.
FILL_REBASE_COUNTER_KEYS = {
    "entries_with_levels": 0, "entries_with_stop": 0, "rebased": 0, "stop_rebased": 0,
    "tp_floored": 0, "fallback_reference": 0, "no_reference": 0,
}


class FillRebaseDisabled(RuntimeError):
    """The measurement hook ``BacktestAccount._MEASURE_NO_FILL_REBASE`` was on in an optimization or
    grid. JOB-FATAL: every trial would score a simulation that differs from live."""


def assert_fill_rebase_enabled() -> None:
    """Refuse to run a GA / grid trial with the fill re-base switched off (measurement hook only)."""
    if BacktestAccount._MEASURE_NO_FILL_REBASE is not False:
        raise FillRebaseDisabled(
            "BacktestAccount._MEASURE_NO_FILL_REBASE is on: the fill-time stop/target re-base is "
            "switched off, which is a measurement-only hook (tools/measure_variant.py +norebase) and "
            "must never be on in an optimization or grid")


class ComboSettlementRefused(RuntimeError):
    """A defined-risk combo cannot be settled at expiry (its held legs have no payoff bounds).
    The engine's per-expiry handler re-raises it (``_reraise_option_basis_refusal``): left to
    that handler's log line the legs would be marked forever and the settle retried daily."""


#: Child-leg statuses that mean the leg never became (or is no longer pending to become) part of
#: a held structure; ``_option_group_bounds`` leaves them out of the structure's legs.
_NEVER_HELD_LEG_STATUSES = frozenset({
    OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.REPLACED,
})


#: ``_owner_rank`` tiers (higher wins). See ``BacktestAccount._option_group_bounds``.
_OWNER_DEAD, _OWNER_CLOSING, _OWNER_PENDING_OPEN, _OWNER_FILLED_OPEN = 0, 1, 2, 3


def _owner_rank(order) -> int:
    """How good a claim ``order`` has to be the order that OPENED a held contract's lot.

    DECIDED BY WHAT WAS FILLED, not by the status the row ended in: an opening order that
    filled some contracts and was CANCELED afterwards still holds them (a cancel does not
    un-trade a print), so it outranks every order that filled nothing. Status only orders the
    rest: dead (never held), closing, still-pending opening."""
    intent = (getattr(order, "position_intent", None) or "").lower()
    opening = not intent or "open" in intent
    raw = getattr(order, "filled_qty", None)
    try:
        filled = float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        filled = 0.0
    if opening and filled > 0:
        return _OWNER_FILLED_OPEN
    status = getattr(order, "status", None)
    if status in _NEVER_HELD_LEG_STATUSES:
        return _OWNER_DEAD
    if not opening:
        return _OWNER_CLOSING
    if status in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED):
        return _OWNER_FILLED_OPEN
    return _OWNER_PENDING_OPEN


def _expiry_intrinsic(strike: float, is_call: bool, spot: float) -> float:
    """Per-share INTRINSIC value an option settles at on its expiry date, from the
    underlying settlement price ``spot``: ``max(0, spot - strike)`` for a call,
    ``max(0, strike - spot)`` for a put. The ONE formula both expiry paths use -- the
    single-leg settlement (``settle_single_leg_expiry``) and the defined-risk combo unit
    settlement (``settle_defined_risk_combo_expiry``) -- so the two cannot diverge."""
    strike, spot = float(strike), float(spot)
    return max(0.0, spot - strike) if is_call else max(0.0, strike - spot)


def _expiry_trigger(side: OrderDirection, itm: bool) -> OptionCloseReason:
    """The OCC event an expiring leg resolves by: OTM -> expired; ITM short -> assigned;
    ITM long -> exercised (the live OPEXP / OPASN / OPEXC)."""
    if not itm:
        return OptionCloseReason.EXPIRED_OTM
    return (OptionCloseReason.ASSIGNED if side == OrderDirection.SELL
            else OptionCloseReason.EXERCISED)


def _is_option_row(opening) -> bool:
    """True for an OPTION leg round-trip (the opening order trades a contract)."""
    return (getattr(opening, "asset_class", None) == AssetClass.OPTION
            and bool(getattr(opening, "contract_symbol", None)))


def _record_carrier(order, key: str, by_id: Dict[int, Any]):
    """The order whose ``data`` carries ``key`` for ``order``'s fill: the order itself (a
    single-leg ticket, a synthetic settlement close), else its multi-leg PARENT (whose leg
    children are what fills). None when neither carries one."""
    seen = 0
    while order is not None and seen < 2:
        if key in (getattr(order, "data", None) or {}):
            return order
        parent_id = getattr(order, "parent_order_id", None)
        order = by_id.get(parent_id) if parent_id is not None else None
        seen += 1
    return None


def _recorded_trigger(carrier) -> Optional[str]:
    """The ``exit_record`` trigger on ``carrier`` (None when there is no record)."""
    if carrier is None:
        return None
    record = (carrier.data or {}).get("exit_record")
    return record.get("trigger") if isinstance(record, dict) else None


def _record_leg(record: Dict[str, Any], contract_symbol: str) -> Optional[Dict[str, Any]]:
    """The leg snapshot of ``contract_symbol`` in ``record`` (None when it had no quote)."""
    for leg in record.get("legs") or ():
        if leg.get("contract_symbol") == contract_symbol:
            return leg
    return None


def _recommendation_confidence(carrier) -> Optional[float]:
    """The confidence (1-100) of the expert recommendation that opened ``carrier``'s entry,
    or None when the entry names none (a roll, a direct submit) or it cannot be found."""
    rec_id = getattr(carrier, "expert_recommendation_id", None)
    if rec_id is None:
        return None
    from ba2_common.core.models import ExpertRecommendation
    from ba2_common.core.trade_store import get_or_none
    rec = get_or_none(ExpertRecommendation, rec_id)
    conf = getattr(rec, "confidence", None) if rec is not None else None
    return float(conf) if conf is not None else None


def _attach_option_records(trades: List[Dict[str, Any]], carriers: Dict[int, tuple]) -> None:
    """Add the option trade record to each OPTION row, in place (plan Part C4).

    PER LEG ROW: ``entry_record = {"leg": <its entry snapshot>}`` and ``exit_record =
    {"trigger", "rule_id", "rule_name", "leg": <its exit snapshot>}`` (None for a row still
    open at run end). A leg is its own round trip and its own close, so its snapshots and its
    trigger ride its own row.

    ONCE PER RECORD, on the FIRST row that reads it (the ``attach_entry_states`` convention --
    the same structure-level dict on four condor legs is three copies of nothing):
    ``option_strategy``, ``recommendation_confidence``, and the entry record's ``version`` /
    ``structure`` / ``legs_without_quote`` (and its ``error`` when it is an error record). An
    entry with no record at all reads ``entry_record = None`` -- absent, never invented."""
    seen_entries = set()
    for row in trades:
        info = carriers.get(id(row))
        if info is None:
            continue
        entry_carrier, exit_carrier = info
        contract = row.get("contract_symbol")
        entry = (entry_carrier.data or {}).get("entry_record") if entry_carrier is not None else None
        entry_view = None
        if isinstance(entry, dict):
            entry_view = {"leg": _record_leg(entry, contract)}
            if id(entry_carrier) not in seen_entries:
                seen_entries.add(id(entry_carrier))
                row["option_strategy"] = getattr(entry_carrier, "option_strategy", None)
                row["recommendation_confidence"] = _recommendation_confidence(entry_carrier)
                entry_view = {"version": entry.get("version"),
                              "structure": entry.get("structure"),
                              "legs_without_quote": entry.get("legs_without_quote"),
                              **({"error": entry["error"]} if "error" in entry else {}),
                              "leg": entry_view["leg"]}
        row["entry_record"] = entry_view
        exit_rec = (exit_carrier.data or {}).get("exit_record") if exit_carrier is not None else None
        if isinstance(exit_rec, dict):
            # A row re-keyed at a split (Task 1b) is stated under its ORIGINAL contract, but its
            # exit traded the ADJUSTED one: that is the leg the exit record snapshots.
            rekey = row.get("split_rekey")
            exit_contract = rekey["to_contract"] if rekey else contract
            row["exit_record"] = {
                "trigger": exit_rec.get("trigger"), "rule_id": exit_rec.get("rule_id"),
                "rule_name": exit_rec.get("rule_name"),
                **({"error": exit_rec["error"]} if "error" in exit_rec else {}),
                "leg": _record_leg(exit_rec, exit_contract)}
        else:
            row["exit_record"] = None


class OptionLotBasisMismatch(RuntimeError):
    """An option fill would change a held lot that was opened in ANOTHER share basis (a split
    lies between them). A lot cannot hold two bases -- no single strike/spot pair values it --
    so the fill is refused by raising, never averaged in. The fill engine refuses such a bar
    first (``BacktestAccount._crossed_held_lot``), so reaching this is an engine defect; the
    named type lets an aborted trial be classified rather than read as a generic crash."""


class BracketSideMismatch(RuntimeError):
    """A transaction's NET filled quantity points the other way from its DECLARED side (a LONG over-sold
    to net short, or a SHORT over-covered to net long). ``_apply_bracket_exits`` would otherwise arm the
    opposite-side stop and quietly cover the excess, hiding the ledger bug that produced it. Raised on a
    SHARED book only (multi-expert: one member sold another's shares); a single-expert run logs and keeps
    its historical behaviour so GA results do not move."""


class StaleMarkToMarket(RuntimeError):
    """The mark-to-market memo served a value the current book no longer produces.

    Raised (never logged-and-continued) by the ``BT_MTM_AUDIT=1`` guard: a stale mark is a wrong
    available balance, which changes what the run trades. A run that hits this must fail, not
    finish on numbers derived from a book that had already moved."""


#: Set BT_MTM_AUDIT=1 to re-derive the mark on EVERY memo hit and raise on any disagreement.
#: Read once at import — a per-call env read would itself show up in the profile the memo exists
#: for. Off by default; the test suite and the acceptance backtests turn it on.
_MTM_AUDIT = os.environ.get("BT_MTM_AUDIT", "").strip().lower() in ("1", "true", "yes")


class _AttrDict(dict):
    """A dict whose keys are also attribute-accessible.

    Needed because the inherited ``_validate_position_size_limits`` reads
    ``account_info.equity`` (attribute access) while other callers use
    ``account_info["equity"]``. Supporting both keeps the inherited code working.
    """

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as e:
            raise AttributeError(name) from e

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


@dataclass
class _Position:
    """In-memory ledger position. ``qty`` is signed: positive long, negative short."""

    symbol: str
    qty: float = 0.0
    avg_price: float = 0.0
    realized_pl: float = 0.0


@dataclass
class _OptionLot:
    """In-memory option ledger lot. ``qty`` is signed CONTRACTS (long +, short -).

    ``multiplier`` (typically 100) and ``avg_price`` (premium per share) let the per-bar
    marking value the lot at premium-close x qty x multiplier and let the fall-back use
    the entry premium when no bar exists for the marking day.

    ``last_iv``/``last_iv_date`` (Task 3, the BS mark fallback): the contract's iv from
    the MOST RECENT bar that actually had one, and that bar's date. Updated ONLY from a
    REAL premium bar (``_option_positions_mtm``'s bar-exists branch) — never from a BS
    estimate, so this can never compound (BS pricing off a BS-implied "iv" that was never
    observed). Consulted by ``_bs_fallback_premium`` when the CURRENT bar is missing, and
    only within ``_BS_IV_STALENESS_DAYS`` of ``last_iv_date`` — see that constant.

    ``underlying``/``basis_factor``/``basis_date`` (plan 2026-09-24 Task 1a): the share
    basis the lot was TRADED in -- the run's as-traded factor on the day the lot opened, and
    that day. A strike is fixed in the basis of the day it traded, so a lot held across a
    split is valued with ``adjusted close x basis_factor``, never with the current bar's
    factor (which made a pre-split put gain, and a call lose, the split ratio). STORED rather
    than derived from ``_lot_order``: that index returns the FIRST order ever seen for an OCC
    string, which is the wrong order once a string is reused after a split. None on a lot
    built without a fill (fixtures): such a lot keeps the bar's own factor, as before.
    """

    contract_symbol: str
    qty: float = 0.0
    avg_price: float = 0.0
    multiplier: float = 100.0
    last_iv: Optional[float] = None
    last_iv_date: Optional[date] = None
    underlying: Optional[str] = None
    basis_factor: Optional[float] = None
    basis_date: Optional[date] = None


@dataclass(slots=True)
class _FillProbe:
    """Cheap, non-ORM stand-in for a ``TradingOrder`` used ONLY to test whether a bracket
    TP/SL price crossed on a bar. ``_evaluate_fill``/``_bar_for_fill`` read exactly
    ``symbol``/``order_type``/``side``/``limit_price``/``stop_price`` off the order they're
    given and nothing else, so this plain dataclass is a drop-in for the crossing test.

    Profiled ``_apply_bracket_exits`` on a 3-month backtest: constructing a real
    ``TradingOrder`` (full SQLModel/Pydantic field validation) for EVERY open position
    carrying a TP/SL on EVERY bar -- even though the overwhelming majority never cross --
    was ~29% of total wall time (24.6s of 85.3s, from 19,916 constructed objects). Swapping
    the probe to this dataclass skips that validation chain entirely; the real
    ``TradingOrder`` is only built on the rare bar where a leg actually fills (see below).
    """

    symbol: str
    side: OrderDirection
    order_type: OrderType
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None


@dataclass(frozen=True, slots=True)
class RestingBracketLeg:
    """One protective leg of an OPENED transaction, as the live broker would hold it while the position is open
    (SHARED BOOK only; multi-expert plan Task 13b). The lean simulator keeps a transaction's TP/SL on the
    transaction (``_apply_bracket_exits``), never as order rows, so without this view the wash-trade finder could
    never see another member's resting stop: the most common real blocker (docs/WASHTRADE-LOCK.md, 2026-08-03 and
    2026-09-22). Live's rows: an SL is a plain ``SELL_STOP`` (long) / ``BUY_STOP`` (short), a TP a ``SELL_LIMIT`` /
    ``BUY_LIMIT`` (``AlpacaAccount._insert_oco_order_legs`` / the standing exit-order shape); they are working
    (``ACCEPTED``) and depend on the transaction's entry. Never persisted, never filled: only the finder reads it.

    ``id`` is a label (``bracket-SL:txn<id>``), not an order id: it is what a lock / complex stamp names as the
    blocker, and no order can depend on it, exactly as no live order depends on another transaction's leg."""

    id: str
    symbol: str
    side: OrderDirection
    order_type: OrderType
    status: OrderStatus
    transaction_id: int
    depends_on_order: Optional[int]
    stop_price: Optional[float] = None
    limit_price: Optional[float] = None


# Per-share no-arbitrage tolerance for option-fill validation. The sparse options cache
# occasionally carries junk indicative prints (e.g. a call at $0.01 while spot is $159.85
# against a $105 strike — $54.85 of intrinsic); filling at such a premium and later
# settling/marking against the REAL underlying fabricates P&L (the OS1 $20k -> $7-18M
# blow-up). A fill premium violating a no-arbitrage bound by MORE than this tolerance is
# rejected as untradable (see BacktestAccount._arb_fill_reject_reason).
_ARB_FILL_TOLERANCE = 0.05

# Task 3 (BS mark fallback): the mid-life mark chain is bar close -> BS(bar iv) ->
# intrinsic/entry. BS needs an iv; on the bar the cache is missing one, the contract's
# OWN most-recently-observed iv is used, but only within this many CALENDAR days of the
# bar that carried it -- past that, the vol regime the iv described may no longer hold
# (an earnings gap, a vol crush, a multi-week illiquid stretch) and BS on a stale iv would
# manufacture false precision that intrinsic/entry (a cruder but honest floor) does not
# claim. 5 calendar days is a MODELLING JUDGMENT, not a measured number (documented per
# the numbers-discipline rule): it bridges the ordinary weekend-plus-a-sparse-day gap the
# 50-65% LEAPS-range bar density (design doc S1) implies is routine, without reaching back
# far enough to survive a real vol-regime change. Whoever tightens/loosens this should
# re-measure the cache's actual missing-bar run-length distribution first.
_BS_IV_STALENESS_DAYS = 5

# Maximum share of a premium bar's traded volume an option order may absorb and still
# fill on that bar — the standard backtest participation assumption. Without it an
# option order of ANY size fills at the bar's price regardless of liquidity (the
# options audit found 2,100 contracts of a CVX call filled at a bar whose total volume
# was 1 contract — a real order that size would move the market or not fill at all).
# An order needing more contracts than participation x bar volume does NOT fill that
# bar; it stays pending and retries the next (see BacktestAccount._option_fill_price).
_OPTION_FILL_MAX_VOLUME_PARTICIPATION = 0.10


def _option_fill_capacity(volume) -> float:
    """Contracts a premium bar of ``volume`` can absorb under the participation cap -- THE one
    definition, read by the fill engine (``_volume_cap_reject_reason``) and by the order-time
    sizing (``option_order_quantity_limit``), so the two cannot disagree on the number. A
    missing volume is 0 (nothing fills)."""
    return _OPTION_FILL_MAX_VOLUME_PARTICIPATION * (float(volume) if volume is not None else 0.0)


def _new_integrity_counters() -> Dict[str, Any]:
    return {"option_ledger_mismatches": {"count": 0, "examples": []},
            "option_clamp_fallbacks": 0,
            "option_clamp_fallback_examples": [],
            "option_mark_prints_corrected": 0,
            "option_mark_print_examples": [],
            "option_orders_volume_sized": 0,
            "option_orders_volume_refused": 0,
            "option_split_rekeys": 0,
            "option_split_rekey_refusals": 0,
            # Option FILL prints screened by ``_screen_open_print`` / the structure bound
            # check in ``_fill_multi_leg_parent`` (distinct order-days). ``rejected`` =
            # replaced + refused; ``unverified`` = a print the screen had no reference to
            # judge (accepted, but counted so it is never silent).
            "option_fill_prints_rejected": 0,
            "option_fill_prints_replaced": 0,
            "option_fill_prints_refused": 0,
            "option_fill_prints_unverified": 0,
            # Orders that actually FILLED at a replaced print (a replaced print may still
            # fail the limit / liquidity tests and never fill).
            "option_fills_at_replaced_print": 0,
            # CLOSING orders repriced from INTRINSIC (no trusted decision-bar iv); closing
            # STRUCTURES whose net broke the bounds and were repriced instead of refused;
            # market-type OPENING entries expired after a refused fill.
            "option_close_prints_fallback": 0,
            "option_close_structure_fallbacks": 0,
            "option_close_buyback_last_price": 0,
            "option_market_entries_expired": 0,
            "option_fill_print_examples": [],
            "option_structure_fills_refused": 0,
            "option_structure_fill_examples": []}


def _max_units_within(capacity: float, per_unit: float) -> int:
    """The largest whole count ``n`` with ``n * per_unit <= capacity`` -- decided by the SAME
    float comparison the fill engine makes (``required > capacity`` rejects), not by a
    division whose rounding could land one unit either side of it."""
    if per_unit <= 0 or capacity <= 0:
        return 0
    n = int(math.floor(capacity / per_unit))
    while n > 0 and n * per_unit > capacity:
        n -= 1
    while (n + 1) * per_unit <= capacity:
        n += 1
    return n

# ---------------------------------------------------------------------------
# OPTION BID-ASK SPREAD MODEL (2026-07-25) -- NOW THE ``legacy-pct`` MODEL ONLY
# ---------------------------------------------------------------------------
# Since plan 2026-09-22 Part F the DEFAULT option spread is the calibrated model
# (``option_spread_model = SPREAD_MODEL_VERSION``, ``ba2_common.core.option_spread_model``):
# the decision bar's real NBBO when valid, else a power law fitted on ThetaData EOD quotes;
# see ``_option_half_spread``. Everything in THIS block -- percent of premium, the min-tick
# floor, and the FILL-day thin-volume doubling below -- describes ``legacy-pct`` only, which a
# run gets solely by asking for it (``--option-spread-pct``/``--option-spread-min-tick`` or
# ``option_spread_model='legacy-pct'``) or by being a stored pre-Part-F config (5.0/0.02).
# The measurement that retired it: too cheap under $2 of premium (0.3-0.7x), too expensive
# above $10 (1.4-3x), and the doubling read the fill day's volume (a small look-ahead).
#
# WHY A SEPARATE MODEL FROM ``spread_bps``: the equity ``spread_bps`` knob is basis points OF
# PRICE, which is the right SHAPE for a stock and the wrong shape for an option. On a $100
# stock, 5 bps = $0.05 — realistic. On a $1.00 option premium, 5 bps = $0.0005 — about two
# orders of magnitude too small, since a real $1.00 contract quotes something like $0.95/$1.05
# (~10% of premium). Expressing a 5% option spread through ``spread_bps`` would require 500
# bps, which in the same run would also charge stocks 5% — catastrophically wrong. One shared
# knob cannot serve both asset classes, so options get their own PERCENT-OF-PREMIUM model.
#
# WHY IT MATTERS: the historical options cache carries NO usable quote. Verified over the
# 958,024 cached chain rows, every single one is either bid==ask (701,849) or has both NULL
# (256,175) — not one real spread exists. ``_option_fill_price`` reads the bar's open/close
# directly, so before this model an option round trip cost only ``slippage_bps`` of premium,
# i.e. essentially nothing. Multi-leg credit structures are the most exposed: an iron condor
# crosses the spread on 4 legs entering and 4 exiting, so charging ~0 is a large, systematic,
# one-directional overstatement of exactly the strategies the options grid searches.
#
# THE MODEL: full spread = max(min_tick, premium x pct), charged HALF per fill in the adverse
# direction (buys up, sells down), then widened for thin contracts. The absolute floor matters
# because percent-of-premium alone under-charges cheap contracts, which is where fabricated
# edge concentrates. The thin-volume multiplier reflects that quoted width scales inversely
# with activity; the threshold sits near the p75-p80 of the measured cache distribution
# (p10=1, p25=3, p50=14, p75=71, p90=319 contracts/day).
#
# WHERE IT APPLIES (corrected 2026-08-24): every option fill, LIMIT ones included. As first
# shipped the model only reached ``_option_fill_price``'s market-style branch, which multi-leg
# combo CHILDREN take (they carry no limit_price — the parent holds the net limit) but which
# NO single-leg order takes: TradeActions and PremiumSeller submit single legs as
# ``order_type="limit"``, always with a limit_price. So the wheel / 0DTE / long-option branch
# crossed no spread on either end while credit structures paid on all 8 leg-crossings — a
# systematic tilt in favour of exactly the single-leg premium sellers the grid evaluates. A
# limit now crosses the quote (``_option_cross``) and is re-tested against its limit.
#
# All of this is a MODELING ASSUMPTION, not observed data — it is a defensible estimate
# replacing an indefensible zero. Real quotes (e.g. ThetaData EOD bid/ask) should supersede it.
_OPTION_SPREAD_LIQUID_VOLUME = 100.0   # at/above this daily volume, no thin-widening
_OPTION_SPREAD_THIN_MULT = 2.0         # multiplier applied below that volume

#: Slack, in premium dollars per share, when comparing a multi-leg combo's achieved net
#: against the order's net limit (OPT-S7). The net is a sum of per-leg products, so a limit
#: set FROM those same quotes can miss itself by a float ulp; a broker would fill that. Well
#: below the $0.01 minimum option tick, so it can never let a genuinely worse net through.
_NET_LIMIT_TOLERANCE = 1e-9

#: ISOLATED OFF-MARKET OPEN PRINTS (plan: option fill prints, 2026-10-06).
#: A daily option bar carries no timestamp for its OPEN print, and a thin contract opens on a
#: stale or garbage trade (LRCX 2022-10-12: the 370 call "opened" at 5.06 inside a 5.06-13.35
#: day while its neighbour opened at 9.87 -- a bull call spread filled at a NEGATIVE debit).
#: The next-session open is accepted as a fill reference only while it is consistent with the
#: contract's OWN session evidence: the open must lie within (``_FILL_PRINT_REL_TOL`` of the
#: reference, floored at ``_FILL_PRINT_ABS_TOL`` dollars per share) of the interval spanned by
#: two Black-Scholes references repriced at the UNDERLYING'S OPEN -- one at the iv implied by the
#: fill day's own close (the session's end), one at the iv of the decision bar (the prior
#: close). Between those two, any real open is explained by an iv drift across the session;
#: outside both, it is an isolated print. Measured on 116k contract-days of the 90 stage-1
#: symbols (DTE 30-60, |K/S-1| <= 12%): 0.27% of opens are rejected at these tolerances,
#: 0.10% at 75%, 2.2% at 25%/$0.10; a delta-linear reference (no gamma, one iv) rejected 4%
#: of opens on days the underlying moved over 4% and was dropped for this one.
_FILL_PRINT_REL_TOL = 0.5
_FILL_PRINT_ABS_TOL = 0.25


# ---------------------------------------------------------------------------
# SHORT BORROW COST (plan 2026-09-24 equity short selling, Task S4)
# ---------------------------------------------------------------------------
# A short seller pays the lender a borrow fee for every day the shares are out. The account
# charges it once per trading session, at the session's last bar (``accrue_short_borrow``,
# called by the engine just before the equity snapshot), on the MARKET VALUE of every open
# short equity position: ``|qty| x mark x short_borrow_rate_pa / BORROW_SESSIONS_PER_YEAR``.
# The charge is debited from cash, exactly like a fill's commission, so it moves equity and
# the curve; the running total is reported as ``short_borrow_cost`` in the results, separate
# from spread.
#
# DAY COUNT: rate/252 per session. The account models no other interest (no margin interest,
# no interest on idle cash), so there is no existing convention to mirror; 252 trading
# sessions a year charges a position held for a full year exactly the annual rate. A weekend
# is NOT charged (a broker charges calendar days, so this undercharges a held short by
# roughly 365/252 on the calendar -- about 0.2%/yr of market value at the 0.5% default).
#
# DEFAULT 0.5%/yr: the easy-to-borrow large-cap rate (design section 4). A config that does
# not state the rate (every stored pre-S4 config, and account fixtures) gets the default; a
# long-only run holds no short, pays nothing, and is byte-identical at any rate.
DEFAULT_SHORT_BORROW_RATE_PA = 0.005
BORROW_SESSIONS_PER_YEAR = 252


def resolve_short_borrow_rate_pa(settings: Optional[Dict[str, Any]]) -> float:
    """The annual short borrow rate a run config states, validated.

    Absent or None -> ``DEFAULT_SHORT_BORROW_RATE_PA``. The absence is the documented default
    (design section 4), not a hidden one: configs written before the knob existed never short,
    so they pay nothing whatever the rate. A stated value must be a finite number >= 0; 0 is a
    legitimate "no borrow cost" run. A bool, a negative, NaN/Inf or a non-number is refused, so
    a mistyped rate cannot silently become a free (or a paying) short.
    """
    raw = settings.get("short_borrow_rate_pa") if settings else None
    if raw is None:
        return DEFAULT_SHORT_BORROW_RATE_PA
    if isinstance(raw, bool):
        raise TypeError(f"short_borrow_rate_pa must be a number, got {raw!r}")
    try:
        rate = float(raw)
    except (TypeError, ValueError):
        raise TypeError(f"short_borrow_rate_pa must be a number, got {raw!r}") from None
    if not math.isfinite(rate) or rate < 0:
        raise ValueError(f"short_borrow_rate_pa must be a finite annual rate >= 0 "
                         f"(0.005 = 0.5%/yr), got {raw!r}")
    return rate


class SpreadModelConfigError(ValueError):
    """An options run config that does not state a usable spread model
    (``BacktestAccount._resolve_spread_model``). A ``ValueError`` so existing catches still
    see it; NAMED because it is deterministic -- every GA trial of the run refuses the same
    way -- so ``strategy_optimization_handler`` treats it as FATAL instead of scoring 0."""


class BacktestAccount(AccountInterface, OptionsAccountInterface):
    """Simulated broker for daily multi-asset backtests.

    Inherits BOTH ``AccountInterface`` (the equity/orchestration contract) and
    ``OptionsAccountInterface`` (the options-capability mixin). The options READ methods
    delegate to an OPTIONAL injected ``HistoricalOptionsProvider`` clamped to the simulated
    as-of clock; when no provider is injected (the equity-only path) they degrade to
    empty/None so existing equity callers are unaffected.
    """

    # Class-level capability flags (mirror the live account contract).
    supports_trading = True
    supports_options = True

    #: A SHARED book: several experts trade this ONE account (multi-expert backtest, design 2026-12-10). False on
    #: every single-expert run, and every reader below is gated on it, so that run's code path is exactly what it was.
    #: Class-level so engine doubles built with __new__ read False too.
    shared_by_experts: bool = False

    def enable_shared_book(self) -> None:
        """Mark this account as shared by more than one expert (set once, before the first bar)."""
        self.shared_by_experts = True
        #: Entry fills the cash-secured guards CUT (or cancelled) on a shared book, oldest first. The engine drains
        #: them into its conflict log after each fill pass (``DailyBacktestEngine._drain_fill_cuts``).
        self.fill_cuts: List[Dict[str, Any]] = []

    def _note_fill_cut(self, order, wanted: float, got: float, unit: str) -> None:
        """SHARED BOOK ONLY (every caller tests ``shared_by_experts``): a cash-secured guard filled ``order`` at
        ``got`` of the ``wanted`` ``unit``s (0 = cancelled) because the shared cash could not pay for all of it."""
        self.fill_cuts.append({"order_id": order.id, "transaction_id": order.transaction_id,
                               "symbol": order.symbol, "wanted": float(wanted), "got": float(got), "unit": unit})

    def __init__(
        self,
        id: int,
        price_source: AsOfPriceSource,
        settings: Dict[str, Any],
        options_provider: Optional[HistoricalOptionsProvider] = None,
        split_basis: Any = None,
        option_trade_records: bool = True,
    ):
        # ReadOnlyAccountInterface.__init__ registers self.id in the _GLOBAL_PRICE_CACHE.
        super().__init__(id)
        # WHETHER option actions build the full trade record (``records_option_trades``).
        # ``run_daily_backtest`` ALWAYS passes the run's STATED ``option_trade_records`` (an
        # options run that does not state it is refused before this is built). The True
        # default serves only accounts built directly -- fixtures and harnesses, which are not
        # runs -- and records fully, exactly as every live account does.
        if not isinstance(option_trade_records, bool):
            raise TypeError(f"option_trade_records must be True or False, got "
                            f"{option_trade_records!r}")
        self._option_trade_records = option_trade_records
        self._price = price_source
        # OPTIONAL as-of-clamped options reader. None on the equity-only path (existing
        # equity callers pass no provider, so options reads degrade to empty/None).
        self._options = options_provider
        # The run's verified split basis (``option_split_basis.RunSplitBasis``): the option
        # path's conversion from this book's split-ADJUSTED closes/shares to the AS-TRADED
        # basis option strikes are quoted in (plan Part E). ``run_daily_backtest`` ALWAYS
        # passes one on an options run (``options_store.build_options_run``). ``None`` is the
        # identity -- the equity-only path, and fixture accounts whose symbols never split --
        # so no equity code path reads it.
        self._split_basis = split_basis
        # Resolved config dict (validated fail-early by the engine before the run):
        #   starting_cash, commission_per_trade, slippage_bps, fill_model.
        self._cfg = settings
        self._cash: float = float(settings["starting_cash"])
        # Optional fixed-notional cap. None = off; every path is then byte-identical to before.
        # Validated at config time (daily_backtest_handler), so a bad value never reaches here.
        # ``.get`` is correct rather than a hidden default: absence IS the off state, and 0.0
        # would be a very different (and catastrophic) instruction — see equity_cap.py.
        self._equity_cap: Optional[float] = settings.get("equity_cap")
        # Short borrow cost (see the SHORT BORROW COST block above ``resolve_short_borrow_rate_pa``).
        # Validated here, before the first bar, so a bad rate refuses the run up front.
        self._short_borrow_rate_pa: float = resolve_short_borrow_rate_pa(settings)
        # Running total of borrow charged (currency), reported as results' ``short_borrow_cost``.
        self._short_borrow_cost: float = 0.0
        # The session already charged: the once-per-session guard.
        self._borrow_session: Optional[date] = None
        # WHICH option spread model prices every option fill (plan Part F; see
        # ``_option_half_spread`` and ``_resolve_spread_model``). Resolved HERE, before the first
        # bar, on every OPTIONS run (a provider is injected), so an unstated or zero spread
        # refuses the run instead of silently pricing it. An equity-only account never resolves
        # it (``_spread_model`` is lazy), so equity configs need no spread keys at all.
        self._spread_model_cache: Optional[str] = None
        if options_provider is not None:
            self._spread_model_cache = self._resolve_spread_model(settings)
        # Where each option fill's half spread came from under the calibrated model (the as-of
        # real quote vs the fallback formula) -- reported in the run's results so a run priced
        # almost entirely by the fallback is visible as such. Stays zero under the legacy model.
        self._spread_sources: Dict[str, int] = {_osm.SOURCE_QUOTE: 0,
                                                _osm.SOURCE_MODEL: 0}
        # symbol -> signed-position ledger.
        self._positions: Dict[str, _Position] = {}
        # Exchange suspension / delisting events (set_suspension_events); {} = feature off (FMP source).
        self._suspension_events: Dict[str, Any] = {}
        # Terminal values of delistings (set_delisting_terminals); {} = every delisting at the last close.
        self._delisting_terminals: Dict[str, Any] = {}
        #: delisting exits by terminal kind this run (kind -> count); 'unknown' / 'stock_merger' = priced at the last close.
        self.delisting_exit_counts: Dict[str, int] = {}
        # The equity curve: one snapshot per simulated bar (engine appends via snapshot_equity).
        self._equity_snapshots: List[Dict[str, Any]] = []
        # Parallel ascending list of snapshot dates (snapshots are appended in clock order) so
        # _bars_between can bisect the count in a window instead of scanning every snapshot per
        # round-trip trade (was O(trades x snapshots) at results time).
        self._snapshot_dates: List[Any] = []
        # Monotonic synthetic broker-order-id counter.
        self._broker_seq = 0
        # Set True the first time snapshot_equity() sees net_liquidating_value <= 0 -- a real
        # (non-margin) account cannot go below zero equity, so a trial that gets here is
        # producing meaningless further simulation (unbounded, un-recoverable "equity" swings
        # that show up as e.g. a -1900% drawdown -- impossible for real capital). The engine's
        # main loop checks this flag and stops the run early; results.py/strategy_fitness.py
        # mark the trial as invalid rather than scoring it on the (nonsensical) numbers a
        # continued simulation would produce.
        self._wiped_out: bool = False
        # WHY the run was marked wiped out, and on which bar: "net_liquidation" (nlv <= 0) or
        # "equity_cap_drawdown" (a capped run's cumulative real P&L fell the whole cap from its
        # peak). None / None while the run is alive. results.py reports both.
        self._wiped_out_reason: Optional[str] = None
        self._wiped_out_date: Optional[datetime] = None
        # Running state for the cap-drawdown rule: the first recorded equity (the P&L base, as in
        # equity_cap.capped_drawdown_curve) and the running peak of cumulative P&L. Only touched
        # when a cap is configured.
        self._cap_dd_base: Optional[float] = None
        self._cap_dd_peak_pnl: float = 0.0
        # contract_symbol -> signed option lot (qty in CONTRACTS, multiplier 100). Kept
        # SEPARATE from ``self._positions`` (which is the equity ledger keyed by the plain
        # underlying symbol and multiplier-unaware) so option marking can value at
        # premium-close x qty x multiplier without disturbing equity fills/marking.
        self._option_positions: Dict[str, _OptionLot] = {}
        # order-id -> SIMULATED fill date (the virtual bar an order filled on). The
        # TradingOrder row's ``created_at`` is stamped by the DB with wall-clock
        # ``datetime.now()`` at row creation, which is NON-deterministic across runs; the
        # filled-trade history must use the SIMULATED clock instead so two identical runs
        # produce a byte-identical trade list (the reproducibility gate). Populated in
        # ``_apply_fill`` and read by ``_order_to_trade``.
        self._fill_dates: Dict[int, datetime] = {}
        # Transaction ids whose close_date/open_date have already been re-stamped to sim time
        # (so refresh_transactions only touches freshly-closed transactions, not all closed ones).
        self._stamped_closed_ids: set = set()
        # Transaction ids whose open_date has been re-stamped to its entry's SIM fill date.
        # The inherited lifecycle stamps open_date with WALL clock on WAITING->OPENED; we
        # overwrite it once with the simulated fill bar so days-opened math is sim-correct.
        self._stamped_open_ids: set = set()
        # In-memory cache of THIS account's TradingOrder rows (the per-bar fill engine reads
        # working orders on EVERY bar; on a 5-minute clock the DB round-trip dominated). None
        # means "reload on next read"; see _all_orders / invalidate_order_cache.
        self._order_cache: Optional[List[TradingOrder]] = None
        # Working-orders sublist: ONLY the active-status orders (the per-bar fill engine's working
        # set), as references to the SAME objects in _order_cache (so in-place fills/cancels are
        # visible in both — no divergence). The fill loop must iterate only these, not the
        # thousands of dead (filled/cancelled) orders a long churning run accumulates. Rebuilt
        # lazily from _order_cache and invalidated together with it.
        self._active_order_cache: Optional[List[TradingOrder]] = None
        self._active_set: Optional[frozenset] = None  # cached frozenset(OrderStatus.get_active_statuses())

        # Per-expert snapshot of OPENED transactions (expert_id -> {symbol: [(txn_id, open_price,
        # open_qty)]}), read by per-bar position managers. The OPENED set only changes when an
        # order fills, so this is cached here and dropped in _update_position (the universal ledger
        # fill path) — the same "cache + invalidate on mutation" discipline as _order_cache. See
        # opened_position_snapshot. Empty dict means "nothing cached yet".
        self._opened_txn_snapshot: Dict[int, Dict[str, List[tuple]]] = {}

        # Generation counter for the OPTIONS memoizations below (_option_group_bounds and the
        # _lot_order index) — the per-bar equity mark + margin check re-ran full get_orders()
        # scans O(orders x lots) on options runs. Bumped by invalidate_order_cache() (every
        # order-CREATION site already calls it) AND at the in-place mutation points the order
        # cache deliberately skips: a NEW option lot appearing at fill time
        # (_update_option_position) and a fill-time quantity cap/rescale
        # (_cap_single_leg_option_entry / _fill_multi_leg_parent) — those change what the
        # memos must report without any new order row.
        self._option_memo_gen: int = 0
        # BOOK GENERATION for the mark-to-market memo (``_open_positions_mtm``). Bumped by EVERY
        # mutation of the marked book: the order set (``invalidate_order_cache``), the equity
        # ledger (``_update_position``), the option ledger (``_update_option_position`` and the
        # settle/assign/liquidate paths via ``_zero_option_lot``), and every in-place order
        # quantity/status mutation that already moved ``_option_memo_gen`` — all of which funnel
        # through ``_bump_option_memo``/``_touch_book`` so a new mutation site cannot silently
        # keep the memo alive. See ``_open_positions_mtm`` for why the memo exists and
        # ``BT_MTM_AUDIT`` for the guard that proves it never serves a stale book.
        #
        # CASH IS DELIBERATELY NOT IN IT: the memo covers the POSITION mark only, and
        # ``equity() = cash + mark``, so a cash movement needs no bump (and gets none).
        self._book_gen: int = 0
        # (book_gen, clock, marked value) memo for _open_positions_mtm.
        self._mtm_memo: Optional[tuple] = None
        # The same memo for the DECISION-time mark (intraday clock: positions marked at the
        # decision price, not at the clock bar's close); see _equity_mark_price.
        self._mtm_memo_decision: Optional[tuple] = None
        # Counters of the intraday-clock rule (published in results["intraday_clock"]).
        # undecidable_price_reads: single-symbol price reads that found no knowable price (a basket
        # member without a decision price is dropped; see MarketExpertInterface._decision_price).
        self.intraday_counters: Dict[str, int] = {"entries_refused_next_bar_other_session": 0,
                                                  "undecidable_price_reads": 0}
        # (generation, contract_group, group_bounds) memo for _option_group_bounds.
        self._group_bounds_memo: Optional[tuple] = None
        # contract_symbol -> the order carrying the contract's terms (first row with a strike,
        # same first-match rule the un-memoized scan used). Rebuilt when the generation moves.
        self._lot_order_index: Optional[Dict[str, TradingOrder]] = None
        self._lot_order_index_gen: int = -1
        # F8 (no-orphaned-stock expiry): symbol -> SIGNED share count created by a short-option
        # physical assignment (+ = long stock from an assigned short put, - = short stock
        # from an assigned naked short call). Option strategies never manage the resulting
        # stock, so process_pending_assignment_liquidations closes ALL of it at the NEXT
        # bar's open (broker post-assignment liquidation; no orphaned stock in backtests).
        # Stays EMPTY for an assignment whose stock the run HOLDS -- ``hold_assigned_stock``
        # (every assignment) or ``hold_assigned_stock_tags`` (only the listed members'; plan
        # 2026-09-25 stage-2 E2). Decided per assignment by the SHARED
        # ``assignment_hold.holds_assigned_stock``, reading ``self._cfg`` then (assignments are
        # rare; nothing is gained by caching it, and a cached copy would silently ignore a
        # config change). Resolved once HERE too, so a malformed or ambiguous policy is refused
        # when the run is built, not at its first assignment weeks into the simulation.
        resolve_assigned_stock_hold_policy(self._cfg)
        self._pending_assignment_sells: Dict[str, float] = {}
        # OPT-L1 exit half: (symbol, reason) pairs the PLEDGED-COVER lock has already
        # explained at ERROR in this run. The lock fires REPEATEDLY by design (a staged
        # TP/SL re-arms on every bar its level is crossed — the measured BAC case stood
        # for 40 consecutive bars), so the full explanation is logged once per symbol per
        # reason and the recurrences drop to DEBUG. See _pledged_share_lock.
        self._pledged_lock_logged: set = set()
        # Task 1a: (contract_symbol, basis_date) of every lot already reported as held across
        # a split -- the crossing is checked on every bar the lot is read, and logged ONCE.
        self._split_crossed_lots: set = set()
        # Task 1a review: order ids whose fill was refused because the underlying SPLIT between
        # the order's decision day and its fill day (logged once per order), and the as-traded
        # factor of every option fill's own day by order id -- the basis a round-trip row's
        # entry is in (``option_basis_factor`` on the row; results.py's intraday refinement).
        self._split_refused_orders: set = set()
        self._option_fill_basis: Dict[int, float] = {}
        # Task 1b: keys of the split re-key refusals / deferrals already logged (a lot waiting
        # for its adjusted contract is re-checked on every bar and must be explained ONCE).
        self._split_rekey_logged: set = set()
        # (contract, basis_date) of lots whose re-key can NEVER succeed -- their order rows do
        # not reconcile with the lot, and no fill can repair that (a fill on a crossed lot is
        # refused). Skipped instead of re-planned on every bar until expiry.
        self._split_rekey_never: set = set()
        # RUN COUNTERS for the option-integrity events of plan 2026-09-24 Tasks 1b / 11 / 13,
        # published in the results (``option_integrity_stats`` -> results.py). A GA trial child
        # runs under ``logging.disable(logging.ERROR)`` (price_source._worker_init), which drops
        # ERROR and everything below it, so the log lines alone are invisible exactly where most
        # runs happen; these numbers are not.
        self._option_integrity: Dict[str, Any] = _new_integrity_counters()
        # OPT-B4 (option TIF DAY): order id -> the SIMULATED calendar date the option order
        # was staged on. ``TradingOrder.created_at`` is stamped with the WALL clock by the ORM
        # and is therefore useless for ageing in a backtest. Read only by
        # ``_expire_stale_option_limits``; entries are dropped as they expire.
        self._option_order_day: Dict[int, Any] = {}
        # Count of option fills REJECTED by the no-arbitrage guard (_arb_fill_reject_reason)
        # — junk indicative premium prints the run skipped instead of filling at.
        self.rejected_arb_fills: int = 0
        # Count of option fills REJECTED by the volume-participation cap
        # (_OPTION_FILL_MAX_VOLUME_PARTICIPATION) — bars too thinly traded to absorb the
        # order's size, so the order stays pending instead of filling at a price the
        # market could not have absorbed.
        self.rejected_illiquid_fills: int = 0

    # ======================================================================
    # Settings
    # ======================================================================
    @classmethod
    def get_settings_definitions(cls) -> Dict[str, Any]:
        """Account settings schema. No defaults: the engine validates fail-early.

        (``get_settings_definitions`` is resolved-non-abstract on the MRO so it does not
        block instantiation, but we implement it for a proper settings surface.)
        """
        return {
            "starting_cash": {
                "type": "float",
                "required": True,
                "description": "Initial simulated cash",
            },
            "commission_per_trade": {
                "type": "float",
                "required": True,
                "description": "Flat $ commission applied per fill",
            },
            "slippage_bps": {
                "type": "float",
                "required": True,
                "description": "Slippage in basis points applied to market/stop fills (worsening)",
            },
            "assume_stop_fills_at_price": {
                "type": "bool",
                "required": False,
                "description": "When True, a triggered STOP is assumed to fill at exactly its "
                               "stop price even if the bar GAPPED through it. Only true for a "
                               "stop-LIMIT; a plain stop is a market order and fills at the "
                               "open on a gap. Setting this hides gap risk -- losses on "
                               "overnight/earnings gaps are understated. Default False "
                               "(accurate). LIMIT orders are unaffected: they always fill at "
                               "their price or better, gap or not.",
            },
            "option_spread_pct": {
                "type": "float",
                "required": False,
                "description": "LEGACY-PCT MODEL ONLY: option bid-ask spread as a PERCENT OF "
                               "PREMIUM (full width; half charged per fill in the adverse "
                               "direction), doubled when the FILL bar's volume is under 100 and "
                               "floored at option_spread_min_tick. Read only when "
                               "option_spread_model is 'legacy-pct' (or absent on a stored "
                               "pre-Part-F config, which must then carry non-zero values). "
                               "Must be ABSENT under the calibrated model. 0.0 is a zero-spread "
                               "run and is accepted only with option_spread_model='legacy-pct' "
                               "stated explicitly.",
            },
            "option_spread_model": {
                "type": "str",
                "required": False,
                "description": "How option fills pay the bid-ask spread (plan 2026-09-22 Part "
                               "F). SPREAD_MODEL_VERSION (e.g. 'pow-2026-09-22', the launcher "
                               "default): the DECISION bar's real NBBO half-spread when it has a "
                               "valid quote (bid > 0, ask > bid; floored at half a tick), else "
                               "the calibrated premium/volume power law on that bar -- the fill "
                               "day is never read. 'legacy-pct': the old percent-of-premium "
                               "formula from option_spread_pct/option_spread_min_tick (both "
                               "required). An OPTIONS run must state one; see "
                               "_resolve_spread_model. Recorded in the run's results.",
            },
            "option_size_within_fill_volume": {
                "type": "bool",
                "required": False,
                "description": "BACKTEST-ONLY (plan 2026-09-24 Task 11). When True, an OPENING "
                               "option order is sized down at ORDER time to what the fill "
                               "engine's volume-participation cap (10% of a premium bar's "
                               "volume, per leg) can fill, read on the DECISION bar; a cap of 0 "
                               "places no order and says why. Without it an order larger than "
                               "the cap simply expires unfilled. Live is unaffected (a broker "
                               "fills a small order whatever the day's volume). Defaults to "
                               "False (exact no-op): older option runs reproduce.",
            },
            "hold_assigned_stock": {
                "type": "bool",
                "required": False,
                "description": "When True, stock created by a short-option assignment is "
                               "KEPT instead of being liquidated at the next bar's open. "
                               "Exists for the WHEEL, which is the only strategy whose "
                               "rules manage the assigned shares (its covered-call overlay "
                               "is gated on has_assigned_shares): the manage pass runs "
                               "BEFORE the liquidation on the following bar, so with this "
                               "off every wheel position is written as a covered call and "
                               "sold naked on the same bar. What it COSTS: the "
                               "no-orphaned-stock policy stops applying, so assigned shares "
                               "no option rule manages will ride to the end of the run "
                               "(marked to market, reported open_at_end) — exercised ITM "
                               "longs riding to 67-85% of final equity was the OS1 blow-up. "
                               "Only turn it on for a strategy that actually manages stock. "
                               "Defaults to False (exact no-op, pre-2026-08-27 behaviour).",
            },
            "hold_assigned_stock_tags": {
                "type": "list",
                "required": False,
                "description": "MEMBER-SCOPED form of hold_assigned_stock (plan 2026-09-25 "
                               "stage-2 E2): the entry tags of the style-expert members "
                               "whose assigned stock is KEPT (the wheel). Every other "
                               "member's assignment is liquidated at the next bar's open, as "
                               "without the setting. Decided per assignment from the entry "
                               "tag of the option position that was assigned; an untagged "
                               "assignment in such a run is REFUSED (the run ends). May not "
                               "be combined with hold_assigned_stock=True. Absent (the "
                               "default) = hold_assigned_stock alone decides, byte-identical.",
            },
            "option_spread_min_tick": {
                "type": "float",
                "required": False,
                "description": "LEGACY-PCT MODEL ONLY: absolute floor on the percent-of-"
                               "premium spread, in premium dollars (full width). Same rules as "
                               "option_spread_pct: absent under the calibrated model, 0.0 only "
                               "with option_spread_model='legacy-pct' stated explicitly.",
            },
            "spread_bps": {
                "type": "float",
                "required": False,
                "description": "Round-trip bid-ask spread in basis points, modeled properly "
                               "(not just a pnl haircut): MARKET/STOP fills get an EXTRA "
                               "half-spread price degradation on top of slippage; LIMIT fills "
                               "(the TP leg) get their TRIGGER threshold widened by half-spread "
                               "-- the underlying market must move further to realistically "
                               "cross the spread, so a marginal TP can miss entirely and the "
                               "trade resolves via SL/timeout instead, not just at a worse "
                               "price. Default 0.0 (exact no-op, existing behaviour unchanged).",
            },
            "short_borrow_rate_pa": {
                "type": "float",
                "required": False,
                "description": "Annual borrow rate charged on open SHORT equity positions "
                               "(0.005 = 0.5%/yr, the default when absent). Accrued once per "
                               "trading session at rate/252 x the short's market value, "
                               "debited from cash and reported as short_borrow_cost. 0 = no "
                               "borrow cost. A long-only run pays nothing at any rate.",
            },
            "fill_model": {
                "type": "str",
                "required": True,
                "description": "Fill model: 'next_bar_open' (default) | 'same_bar_close'",
            },
        }

    # ======================================================================
    # Ledger internals
    # ======================================================================
    def _touch_book(self) -> None:
        """Record that the MARKED BOOK changed, so ``_open_positions_mtm`` recomputes.

        Every mutation of the positions/orders the mark reads funnels through here (or through
        ``_bump_option_memo``, which calls it). A missed bump is a CORRECTNESS bug, not a
        performance miss: a stale mark is a wrong available balance, which changes trading
        decisions. ``BT_MTM_AUDIT=1`` re-derives the mark on every memo hit and raises on any
        disagreement -- run a real backtest under it after touching any ledger path.
        """
        self._book_gen += 1

    def _bump_option_memo(self) -> None:
        """Invalidate the options memos (``_option_group_bounds`` / the ``_lot_order`` index)
        AND the mark-to-market memo. Single funnel: every site that used to write
        ``self._option_memo_gen += 1`` calls this, so the two can never drift apart."""
        self._option_memo_gen += 1
        self._book_gen += 1

    def _zero_option_lot(self, lot: "_OptionLot") -> None:
        """Retire an option lot (expiry settlement, assignment, margin-call buy-back).

        The ONE place a lot is zeroed, so the book generation cannot be forgotten at any of the
        three settlement paths that do it. (The lot object is kept rather than removed -- other
        readers rely on ``qty == 0`` lots still being present.)"""
        lot.qty = 0.0
        lot.avg_price = 0.0
        self._touch_book()

    def _open_positions_mtm(self, decision: bool = False) -> float:
        """Mark-to-market value of all open positions at the current bar's close — MEMOISED.

        ``decision=True`` (INTRADAY clock only; identical to the default on a daily clock) marks
        the equity positions at the price KNOWABLE at the decision instant instead of the clock
        bar's close, which prints a bar later: the value a SIZER may see. The recorded equity
        curve (``snapshot_equity``) and the final equity keep the bar close.

        THE MEMO (2026-09-21). Every entry candidate that reaches the live-parity equity gate
        calls ``has_sufficient_equity_for_trading`` -> ``get_available_balance`` -> this, which
        re-marks the WHOLE open option book: it walks the order set to resolve each structure's
        defined-risk bounds and re-prices every leg (bar lookup, no-arb clamp, Black-Scholes
        fallback). The cost is (entry candidates) x (open positions), and BOTH grow with how
        much a genome trades, so it is quadratic in trade count -- measured as the reason the
        heaviest option genomes run ~100x slower than the thin ones and straggle every GA
        generation (profile: 132.7s of a 409s run, 54ms per equity check).

        The book is invariant between mutations, so the mark is memoised on
        ``(self._book_gen, clock)``: the book generation (bumped by every position/order/
        settlement mutation -- see ``_touch_book``) and the simulated clock (``set_clock`` once
        per bar, so the memo never spans bars). No time-based expiry and no tolerance: a memo
        that could serve a changed book would silently produce a wrong available balance.

        The mark itself (below, in ``_compute_open_positions_mtm``) is unchanged.

        Signed value (long positions positive, short positions negative). A held symbol
        with no EXACT bar at the current clock tick is valued at its last-known close
        (forward-fill) — NOT $0 — because the clock is the union of every symbol's
        timestamps, so a held symbol routinely lacks a bar on ticks driven by other symbols
        (and on gaps / half-days / split days). Dropping it to $0 made positions vanish from
        the equity curve and produced spurious 90%+ drawdowns (corrupting max_drawdown /
        Calmar / Sharpe). Final fallback is the entry price for a never-yet-priced symbol.
        Equity positions are valued at the equity bar's close; OPTION positions are
        valued separately at the current premium close x qty x multiplier (with a
        fall-back to the entry premium when there is no premium bar for the day).
        """
        # The clock is the memo's other key half. A price source with no clock set yet (bare
        # unit-test doubles, and the window before the engine's first set_clock) simply does not
        # memoise -- there is no bar to key on and the un-memoised path is the old behaviour.
        current = getattr(self._price, "current", None)
        clock = current() if current is not None else None
        decision = bool(decision) and bool(getattr(self._price, "is_intraday", False))
        if clock is None:
            return self._compute_open_positions_mtm(decision)
        memo = self._mtm_memo_decision if decision else self._mtm_memo
        if memo is not None and memo[0] == self._book_gen and memo[1] == clock:
            if _MTM_AUDIT:
                fresh = self._compute_open_positions_mtm(decision)
                if fresh != memo[2]:
                    raise StaleMarkToMarket(
                        f"[backtest] the mark-to-market memo served {memo[2]!r} at book "
                        f"generation {memo[0]} / clock {memo[1]}, but re-marking the book now "
                        f"gives {fresh!r}: some mutation of the position/order state did not "
                        f"bump the book generation (see BacktestAccount._touch_book)."
                    )
            return memo[2]
        value = self._compute_open_positions_mtm(decision)
        if decision:
            self._mtm_memo_decision = (self._book_gen, clock, value)
        else:
            self._mtm_memo = (self._book_gen, clock, value)
        return value

    def _compute_open_positions_mtm(self, decision: bool = False) -> float:
        """The actual mark — see ``_open_positions_mtm`` (its memoising caller) for the contract.

        Signed value (long positions positive, short positions negative). A held symbol
        with no EXACT bar at the current clock tick is valued at its last-known close
        (forward-fill) — NOT $0 — because the clock is the union of every symbol's
        timestamps, so a held symbol routinely lacks a bar on ticks driven by other symbols
        (and on gaps / half-days / split days). Dropping it to $0 made positions vanish from
        the equity curve and produced spurious 90%+ drawdowns (corrupting max_drawdown /
        Calmar / Sharpe). Final fallback is the entry price for a never-yet-priced symbol.
        Equity positions are valued at the equity bar's close; OPTION positions are
        valued separately at the current premium close x qty x multiplier (with a
        fall-back to the entry premium when there is no premium bar for the day).
        """
        total = 0.0
        for p in self._positions.values():
            if p.qty == 0:
                continue
            px = self._equity_mark_price(p, decision=decision)
            if px is not None:
                total += p.qty * px
        return total + self._option_positions_mtm()

    def _equity_mark_price(self, p: "_Position", decision: bool = False) -> Optional[float]:
        """The price an equity position is marked at: this bar's close, else the last known
        close (forward-fill), else the entry price for a never-priced symbol. The ONE mark
        both the equity curve (``_compute_open_positions_mtm``) and the short borrow accrual
        (``accrue_short_borrow``) use, so a short is charged on the value the curve shows.

        ``decision=True`` on an INTRADAY clock: the decision price (close of the latest bar that
        has ended at the clock) first, then the last ENDED close however old; raises when none ever
        ended. Never the clock bar's own close, never the entry price."""
        if decision and getattr(self._price, "is_intraday", False):
            px = self._price.decision_price(p.symbol, self._price.now())
            if px is None:
                # A HELD symbol with no decidable price: its last KNOWABLE close, however old (never
                # the clock bar's own close, never the entry price).
                px = self._price.last_ended_close(p.symbol, self._price.now())
            if px is None:
                raise ValueError(
                    f"cannot mark held position {p.symbol} at {self._price.now()}: no bar has ever "
                    f"ended for it")
            return px
        px = self._price.close_at(p.symbol)
        if px is None:
            px = self._price.close_asof(p.symbol)  # forward-fill: last known close
        if px is None:
            px = getattr(p, "avg_price", None)  # never-priced held symbol -> entry
        return px

    @property
    def short_borrow_rate_pa(self) -> float:
        """The annual borrow rate this run charges on open short equity positions."""
        return self._short_borrow_rate_pa

    @property
    def short_borrow_cost(self) -> float:
        """Total borrow charged so far, in account currency (a positive number)."""
        return self._short_borrow_cost

    def accrue_short_borrow(self, as_of: Any) -> float:
        """Charge ONE session's borrow on the open short equity positions; return the charge.

        The engine calls this once per bar, just before ``snapshot_equity``, and only on the
        LAST bar of a trading session (every bar on a daily clock), so the fee is charged on
        what is held into the close -- the short the broker lends overnight -- at the mark the
        curve records. A second call for the same session charges nothing (the guard below).

        Charge = sum(|qty| x mark) x rate / ``BORROW_SESSIONS_PER_YEAR``, debited from cash
        like a commission and added to ``short_borrow_cost``. Nothing is touched when the
        rate is 0 or no short is held, so a long-only run is byte-identical.

        OUT OF SCOPE, deliberately: short stock created by an option ASSIGNMENT that is
        queued for next-bar liquidation (``_pending_assignment_sells``). That stock exists
        for one overnight under the no-orphaned-stock policy; charging it would move every
        stored naked-short-call option backtest, which the short-selling plan forbids (no
        behaviour change for current rules). Assigned short stock a run HOLDS
        (``hold_assigned_stock``, or a member listed in ``hold_assigned_stock_tags``) is a real
        held short and is charged. The member-scoped hold keeps this consistent by
        construction: the per-assignment decision is what fills (or does not fill)
        ``_pending_assignment_sells``, so a liquidated member's short stock is exempt and a
        holding member's is charged, whichever members share the run.
        """
        session = as_of.date() if isinstance(as_of, datetime) else as_of
        if session == self._borrow_session:
            return 0.0
        self._borrow_session = session
        if self._short_borrow_rate_pa == 0.0:
            return 0.0
        short_value = 0.0
        for p in self._positions.values():
            if p.qty >= 0:
                continue
            # Assignment short stock queued for liquidation (see the docstring) is exempt.
            queued = self._pending_assignment_sells.get(p.symbol, 0.0)
            shares = -p.qty - (-queued if queued < 0 else 0.0)
            if shares <= 0:
                continue
            px = self._equity_mark_price(p)
            if px is None:  # a held position always has an entry price; never skip silently
                raise ValueError(f"[backtest] short {p.symbol} has no mark at {as_of}: "
                                 f"its borrow cost cannot be charged.")
            short_value += shares * float(px)
        if short_value <= 0.0:
            return 0.0
        charge = short_value * self._short_borrow_rate_pa / BORROW_SESSIONS_PER_YEAR
        if not math.isfinite(charge):
            raise ValueError(
                f"[backtest] non-finite short borrow charge at {as_of}: short market value "
                f"{short_value!r} x rate {self._short_borrow_rate_pa!r}.")
        # Cash only: the marked book is unchanged, so no _touch_book (see _book_gen's note).
        self._cash -= charge
        self._short_borrow_cost += charge
        return charge

    #: Option strategies whose leg combination is DEFINED-RISK: the structure can only ever be
    #: worth a bounded amount, so its mid-life mark-to-market has a theoretical no-arbitrage
    #: range. Marking each leg independently off the sparse/noisy options cache lets a single
    #: outlier premium print (x contracts x 100) blow the recorded equity/drawdown far outside
    #: that range (the O_BF -473% max_drawdown from a body-leg outlier); we clamp the GROUP's net
    #: MTM contribution to that range. NET-LONG (debit) combos are worth [0, width]; NET-SHORT
    #: (credit) combos are worth [-width, 0]. Undefined-risk structures (short strangle/straddle,
    #: put ratio, jade lizard — an uncovered short leg) are NOT clamped (the margin-liquidation
    #: path bounds those); single-leg and equity marks are unchanged.
    # Only strategies an action actually emits belong here — "debit_spread"/"credit_spread"
    # were dead entries (no builder emits them) implying coverage that didn't exist.
    DEFINED_RISK_LONG_STRATEGIES = frozenset(
        {"bull_call_spread", "bear_put_spread", "call_butterfly"}
    )
    DEFINED_RISK_SHORT_STRATEGIES = frozenset(
        {"bear_call_spread", "bull_put_spread", "iron_condor"}
    )

    def _option_positions_mtm(self) -> float:
        """Mark-to-market value of open OPTION lots at the current bar's premium close.

        Each lot contributes ``premium_close x signed_qty x multiplier`` (mirroring how an
        equity position contributes ``close x qty``, scaled by the contract multiplier).

        WHEN NO PREMIUM BAR EXISTS on the current bar, the entry premium (``avg_price``) is
        the STARTING mark and is then bounded by INTRINSIC — a floor, and the no-arb upper
        bound as a ceiling — for every lot, defined-risk or not (review 2026-08-30 F2 and
        its fast-follow; see the branches below). The pre-F2 prose here said the lot was
        simply "valued at its entry premium", which is what left a deep-ITM naked short
        frozen at its entry credit — the only found path around the dd>=100 wipeout
        sentinel — and a long call frozen at 5.00 on a collapsed 3.00 underlying. The
        entry premium still stands where intrinsic is below it (an option still OTM), and
        it is kept unchanged when SPOT itself cannot be read this tick: the fix is for the
        no-OPTION-bar case, not the no-equity-bar case.

        DEFINED-RISK multi-leg groups (butterflies / vertical spreads / iron condors) are
        marked as a GROUP and their net contribution is CLAMPED to the structure's theoretical
        no-arbitrage range (``[0, width]`` for a debit combo, ``[-width, 0]`` for a credit combo,
        ``width = strategy-aware defined-risk width x 100 x structures`` — see
        ``_defined_risk_width_per_structure``). This stops a single outlier
        premium print in the sparse cache from swinging recorded equity/drawdown outside what the
        structure can actually be worth. The clamp is a MARK-TO-MARKET display bound ONLY — it
        never moves cash, so realized P&L at expiry is unchanged.
        """
        if self._options is None:
            return 0.0
        # Per-GROUP structure bounds (strategy, ALL opening-leg strikes, structure count) resolved
        # once from the order set. The width MUST come from the ORIGINAL structure, not the
        # currently-held lots: once a leg is assigned/settled (e.g. the butterfly body converts to
        # short stock at expiry) the surviving lots alone give a wrong/loose width. Contract->group
        # mapping ties each held lot to its structure.
        contract_group, group_bounds = self._option_group_bounds()

        total = 0.0
        group_mtm: Dict[Any, float] = {}
        # Track, per defined-risk group, whether any SHORT leg is CURRENTLY held. The clamp
        # DIRECTION depends on the live composition, NOT the static strategy label: an iron condor
        # is a credit combo ([-width, 0]) only while its short legs are held; once the shorts are
        # closed/settled the surviving LONG legs are worth [0, +width] and their positive residual
        # must NOT be clamped to 0 (the O_IC id=449 1-bar transient: leftover long value erased ->
        # equity dipped negative for one bar).
        group_has_short: Dict[Any, bool] = {}
        group_lots: Dict[Any, List[Any]] = {}
        group_prints: Dict[Any, List[Any]] = {}
        for lot in self._option_positions.values():
            if lot.qty == 0:
                continue
            gkey = contract_group.get(lot.contract_symbol)
            gb = group_bounds.get(gkey) if gkey is not None else None
            is_defined_risk = gb is not None and (
                gb["strategy"] in self.DEFINED_RISK_LONG_STRATEGIES
                or gb["strategy"] in self.DEFINED_RISK_SHORT_STRATEGIES
            )

            # A bar under the lot's OCC string on a day in ANOTHER share basis belongs to a
            # different contract reusing the string after a split: "no bar" (Task 1a).
            bar = self._option_bar(lot.contract_symbol)
            if bar and bar.get("close") is not None:
                # A bar EXISTS but the sparse cache carries junk prints (the arb guard's
                # own documented class: a $0.01 call against $50+ of intrinsic). Clamp the
                # mark into the same no-arb bounds the guard enforces on fills — kept
                # as-is only when the bounds are unresolvable (no spot: fail-open, like
                # the guard). Sane prints are inside the bounds -> byte-identical.
                # (Review 2026-08-30 F1, the :537 mark twin.)
                px = bar["close"]
                bounds = self._lot_no_arb_bounds(lot.contract_symbol)
                if bounds is not None:
                    px = min(max(float(px), bounds[0]), bounds[1])
                # Task 3: a REAL bar is the one place ``last_iv`` is ever updated — a BS
                # estimate must never be allowed to feed a later BS estimate. Zero extra
                # BS work happens here (this IS the happy path; see the perf pin in
                # test_bs_mark_fallback.py).
                if is_defined_risk:
                    # A leg of a multi-leg group is cross-checked against its siblings below
                    # BEFORE its iv may feed a later BS fallback: an inconsistent print's iv
                    # must not become the iv the corrected mark is priced with.
                    group_prints.setdefault(gkey, []).append((lot, px, bar))
                else:
                    self._update_lot_last_iv(lot, bar)
            elif is_defined_risk:
                # (2a) NO premium bar for a defined-risk leg on this bar. Task 3 inserts a
                # BS(last-known-iv) stage AHEAD of the intrinsic floor: mark at INTRINSIC (not
                # the stale entry premium / 0) so an open combo whose sparse cache lacks a bar this
                # tick is not understated (the offsetting leftover-long value is preserved).
                px = self._bs_fallback_premium(lot)
                if px is None:
                    px = self._leg_intrinsic(lot.contract_symbol, gb)
                if px is None:
                    px = lot.avg_price
            else:
                # (2c) NO premium bar for a NON-defined-risk lot. Task 3 inserts a
                # BS(last-known-iv) stage AHEAD of the intrinsic-floor fallback that
                # extends to ALL option lots (review 2026-08-30 F2) as a FLOOR on the
                # entry-premium mark — for a SHORT the liability is max(intrinsic, entry)
                # (a deep-ITM naked short stops printing bars precisely when it matters;
                # frozen at its entry credit it was the only found path around the
                # dd>=100 wipeout sentinel), for a LONG the asset is likewise floored at
                # intrinsic. While intrinsic is below entry (e.g. still OTM) the entry
                # premium keeps the mark, exactly as before — but never ABOVE the
                # no-arb upper bound (fast-follow to F2: a long call on a COLLAPSED
                # underlying — spot 3.00, entry debit 5.00, no bar — must mark 3.00,
                # not stay frozen at 5.00; the same cap the bar-exists clamp above
                # applies). When SPOT itself is unresolvable this tick, the
                # entry-premium mark is KEPT — the fix is for the no-OPTION-bar case,
                # not the no-equity-bar case.
                px = self._bs_fallback_premium(lot)
                if px is None:
                    px = lot.avg_price
                    bounds = self._lot_no_arb_bounds(lot.contract_symbol)
                    if bounds is not None:
                        px = bounds[0] if px is None else min(max(float(px), bounds[0]), bounds[1])
            if px is None:
                continue
            contribution = lot.qty * px * lot.multiplier

            if is_defined_risk:
                group_mtm[gkey] = group_mtm.get(gkey, 0.0) + contribution
                group_lots.setdefault(gkey, []).append(lot)
                if lot.qty < 0:
                    group_has_short[gkey] = True
            else:
                total += contribution

        # THE LEGS OF ONE GROUP MUST AGREE WITH EACH OTHER (item 8). The sparse cache can print a
        # leg stale or off-market while its siblings print normally; one such leg swings a
        # multi-leg book by thousands for a day and reverses the next (genome A, 2022-11-11: a
        # 70C close of 12.89 against 65C 17.00 / 72.5C 9.32 -- above the convexity bound -- cut
        # a butterfly's mark from 3,668 to 756 and back to 2,702 on the 14th). A print that
        # breaks the no-arbitrage relations between same-expiry, same-type strikes is replaced
        # through the SAME fallback chain a missing bar already uses (BS on the lot's prior
        # iv, then intrinsic, then entry), never a new default; counted and recorded.
        for gkey, entries in group_prints.items():
            def _fallback(lot, _gb=group_bounds[gkey]):
                p = self._bs_fallback_premium(lot)
                if p is None:
                    p = self._leg_intrinsic(lot.contract_symbol, _gb)
                return lot.avg_price if p is None else p

            # TWO PASSES. A convexity break blames the MIDDLE print; the monotone/width breaks
            # that same print causes against its neighbours must not blame the neighbours too.
            # So the middles are corrected first and the pair relations are re-validated on the
            # corrected set; only breaks that REMAIN are then attributed (lower volume).
            reasons = self._inconsistent_prints(entries, ("convexity",))
            fixed = {lot.contract_symbol: _fallback(lot) for lot, _px, _bar in entries
                     if lot.contract_symbol in reasons}
            # The corrected legs are model values now, not market prints: they take no part in
            # the re-validation (an intrinsic stand-in would itself "break" the width relation).
            second = self._inconsistent_prints(
                [e for e in entries if e[0].contract_symbol not in reasons], ("pair",))
            for lot, _px, _bar in entries:
                if lot.contract_symbol in second:
                    reasons[lot.contract_symbol] = second[lot.contract_symbol]
                    fixed[lot.contract_symbol] = _fallback(lot)
            for lot, px, bar in entries:
                if lot.contract_symbol not in reasons:
                    self._update_lot_last_iv(lot, bar)
                    continue
                new_px = fixed[lot.contract_symbol]
                self._count_print_correction(gkey, lot.contract_symbol, px, new_px,
                                             reasons[lot.contract_symbol])
                group_mtm[gkey] += lot.qty * (new_px - px) * lot.multiplier

        # Clamp each defined-risk group's net contribution to its no-arb range. (2b) The bound is
        # composition-aware: while a SHORT leg is held the combo carries credit downside so it is
        # bounded [-width, 0]; once only LONG legs remain (shorts closed/settled) the residual is a
        # net-long asset bounded [0, +width] — never floored below its true minimum, never erased.
        for gkey, mtm in group_mtm.items():
            gb = group_bounds[gkey]
            width = gb["width"]
            if width is not None:
                is_credit = gb["strategy"] in self.DEFINED_RISK_SHORT_STRATEGIES
                # A DEBIT/long structure (butterfly, verticals) is a net-long asset worth
                # [0, width] regardless of its internal short legs. A CREDIT structure (iron
                # condor, credit/bear-call spread) is worth [-width, 0] ONLY WHILE its short legs
                # are still held; once the shorts are closed/settled the surviving LONG legs are a
                # net-long asset worth [0, width] — so their positive residual is preserved, not
                # erased (the O_IC id=449 1-bar transient).
                #
                # THE BOUNDS ARE THE VALUE RANGE OF THE LEGS STILL HELD (``position_value_bounds``,
                # the same payoff the entry ``max_loss`` stamp is measured from, and the same
                # legs the expiry settlement clamps), not ``[0, width]``. While the whole
                # structure is held that is its true range: the same number as the width rule
                # for every shape that obeyed it, but NEGATIVE below zero for a call butterfly
                # whose UPPER wing is wider than its lower one, which ``[0, width]`` floored at
                # zero and so hid until expiry. Once a leg has closed, the remainder's own range
                # applies (a long call left from a vertical is worth more than the width).
                # An infinite side means unbounded on that side: no clamp there.
                held = self._held_value_bounds(gkey, group_lots[gkey])
                if held is not None:
                    mtm = min(max(mtm, held[0]), held[1])
                elif is_credit and group_has_short.get(gkey, False):
                    mtm = max(min(mtm, 0.0), -width)          # credit exposure live: [-width, 0]
                else:
                    mtm = min(max(mtm, 0.0), width)           # long / long-only remainder: [0, width]
            total += mtm
        return total

    def _count_clamp_fallback(self, kind: str, detail: str) -> None:
        """A defined-risk clamp that could not use the payoff-derived bounds and fell back to
        the strategy-width rule. NEVER SILENT: counted (``option_clamp_fallbacks`` in the
        results) and warned once per distinct cause."""
        c = self._integrity()
        c["option_clamp_fallbacks"] += 1
        if len(c["option_clamp_fallback_examples"]) < 3:
            c["option_clamp_fallback_examples"].append(f"{kind}: {detail}")
        seen = self.__dict__.setdefault("_clamp_fallback_seen", set())
        if (kind, detail) not in seen:
            seen.add((kind, detail))
            logger.warning("[backtest] option clamp FELL BACK to the strategy-width bound "
                           "(%s): %s", kind, detail)

    #: Dollars per share a print may sit outside a no-arbitrage relation before it counts as
    #: inconsistent: the sparse cache rounds to a cent and American exercise can sit a hair
    #: off the European relations, and neither is a stale print.
    _PRINT_CONSISTENCY_TOL = 0.02

    def _inconsistent_prints(self, entries: List[Any],
                             kinds: Tuple[str, ...] = ("convexity", "pair")) -> Dict[str, str]:
        """Contracts of ONE group whose print breaks the no-arbitrage relations against their
        same-expiry, same-type siblings, as ``{contract_symbol: reason}``.

        For strikes ``K1 < K2 < K3`` of one expiry and type, calls ``C`` (puts ``P`` mirror
        the first two with the direction flipped):
          * monotone: ``C(K1) >= C(K2)`` (puts: ``P(K1) <= P(K2)``);
          * width: ``|price(K1) - price(K2)| <= K2 - K1``;
          * convexity: ``price(K2) <= w*price(K1) + (1-w)*price(K3)``, ``w = (K3-K2)/(K3-K1)``.
        A violated convexity blames the MIDDLE strike (the point the chord bounds); a violated
        monotone/width pair blames the leg with the LOWER bar volume (the less reliable print;
        the lower strike on a tie). ``entries`` is ``(lot, px, bar)``. Single-leg groups and
        groups with no two same-expiry, same-type legs return {} untouched.
        """
        by_series: Dict[Any, List[Any]] = {}
        for lot, px, bar in entries:
            o = self._lot_order(lot.contract_symbol)
            if o is None or o.strike is None or o.expiry is None or o.option_type is None:
                continue
            by_series.setdefault((o.expiry, o.option_type), []).append(
                (float(o.strike), float(px), float(bar.get("volume") or 0.0), lot.contract_symbol))
        tol = self._PRINT_CONSISTENCY_TOL
        bad: Dict[str, str] = {}
        for (_expiry, right), legs in by_series.items():
            if len(legs) < 2:
                continue
            legs.sort()
            is_call = right == OptionRight.CALL
            for (k1, p1, v1, c1), (k2, p2, v2, c2) in (
                    zip(legs, legs[1:]) if "pair" in kinds else ()):
                diff = (p1 - p2) if is_call else (p2 - p1)        # must lie in [0, k2 - k1]
                if diff < -tol or diff > (k2 - k1) + tol:
                    culprit = c1 if v1 < v2 or (v1 == v2) else c2
                    bad.setdefault(culprit, f"strike pair {k1:g}/{k2:g} breaks monotone/width "
                                            f"({p1:.2f} vs {p2:.2f})")
            for (k1, p1, _v1, _c1), (k2, p2, _v2, c2), (k3, p3, _v3, _c3) in (
                    zip(legs, legs[1:], legs[2:]) if "convexity" in kinds else ()):
                w = (k3 - k2) / (k3 - k1)
                if p2 > w * p1 + (1.0 - w) * p3 + tol:
                    bad.setdefault(c2, f"strikes {k1:g}/{k2:g}/{k3:g} break convexity "
                                       f"({p1:.2f}/{p2:.2f}/{p3:.2f})")
        return bad

    def _count_print_correction(self, gkey: Any, contract: str, old_px: float, new_px: float,
                                reason: str) -> None:
        """One leg-day whose inconsistent print was replaced (counted once per contract per
        engine date: the mark is read several times a bar)."""
        day = self._as_of_date()
        seen = self.__dict__.setdefault("_print_correction_seen", set())
        if (day, contract) in seen:
            return
        seen.add((day, contract))
        c = self._integrity()
        c["option_mark_prints_corrected"] += 1
        if len(c["option_mark_print_examples"]) < 3:
            c["option_mark_print_examples"].append(
                f"{day} {contract}: {old_px:.2f} -> {new_px:.2f} ({reason})")

    def _held_value_bounds(self, gkey: Any, lots: List[Any]):
        """``(lo, hi)`` dollars the legs of one defined-risk group that are STILL HELD can be
        worth at expiry (``option_payoff.position_value_bounds``), or None -- counted and
        warned via ``_count_clamp_fallback`` -- when a held leg cannot be expressed.
        Memoized on the held (contract, signed qty) set: it only changes when a leg closes."""
        memo = self.__dict__.setdefault("_held_bounds_memo", {})
        key = (gkey, tuple(sorted((l.contract_symbol, l.qty) for l in lots)))
        if key in memo:
            return memo[key]
        legs = []
        result = None
        for lot in lots:
            o = self._lot_order(lot.contract_symbol)
            if o is None or o.strike is None or o.option_type not in (OptionRight.CALL,
                                                                      OptionRight.PUT):
                legs = None
                break
            legs.append(PayoffLeg(
                kind=("call" if o.option_type == OptionRight.CALL else "put"),
                side=OrderDirection.BUY if lot.qty > 0 else OrderDirection.SELL,
                premium=0.0, strike=float(o.strike), ratio=abs(float(lot.qty)),
                multiplier=float(lot.multiplier)))
        if legs is None:
            self._count_clamp_fallback("held_legs_unresolvable",
                                       f"group {gkey}: a held lot has no resolvable order")
        else:
            try:
                result = position_value_bounds(legs)
            except ValueError as e:
                self._count_clamp_fallback("held_legs_invalid", f"group {gkey}: {e}")
        memo[key] = result
        return result

    def _leg_intrinsic(self, contract_symbol: str, group_bound: Dict[str, Any]) -> Optional[float]:
        """Per-share INTRINSIC value of an option leg at the current underlying close.

        Used to mark a held DEFINED-RISK leg when the sparse cache has no premium bar this tick:
        ``max(0, spot-strike)`` for a call, ``max(0, strike-spot)`` for a put. Resolves the leg's
        strike / option_type / underlying from its order (via the ``_lot_order`` index — no
        per-bar full-order scan); returns None if unresolvable (caller then falls back to the
        entry premium).
        """
        o = self._lot_order(contract_symbol)
        if o is None or o.option_type is None:
            return None
        underlying = getattr(o, "underlying_symbol", None) or o.symbol
        spot = self._lot_spot(contract_symbol, underlying)   # in the LOT's basis (Task 1a)
        if spot is None:
            return None
        if o.option_type == OptionRight.CALL:
            return max(0.0, float(spot) - float(o.strike))
        return max(0.0, float(o.strike) - float(spot))

    @staticmethod
    def _defined_risk_width_per_structure(strategy: Optional[str], strikes) -> Optional[float]:
        """Defined-risk width PER STRUCTURE, PER SHARE, for a combo's strike set.

        This is the span both the mid-life MTM clamp and the expiry safety clamp scale by
        ``multiplier x structures``, so it must be the structure's TRUE defined risk:

          * ``iron_condor`` (4 strikes k1<k2<k3<k4): ``max(k2-k1, k4-k3)`` — the wider WING.
            The widest adjacent gap is usually the BODY ``k3-k2``, which is not risk (both
            short strikes sit inside it) and made the bound ~2x too loose.
          * 2-strike verticals (bull_call/bear_put/bear_call/bull_put spread): the single gap.
          * ``call_butterfly`` (3 strikes k1<k2<k3): ``k2-k1`` — the LOWER gap. A long 1-2-1
            fly reaches its maximum expiry payoff at spot == k2, where the lower long is
            worth k2-k1 and the other two legs are worthless; the upper wing does not cap it.
            This was ``min(gaps)``, which is strictly BELOW the attainable payoff whenever
            the upper wing is the narrower one — and the clamp runs immediately before
            ``self._cash += net_payoff``, so it destroyed real simulated cash rather than
            merely mis-marking (OPT-S13). That orientation is produced deterministically, not
            by chance: the lower-wing picker tie-breaks to the FARTHER strike while
            ``select_wing`` breaks to the NEARER one, so on a $5 grid with a $100 body the
            GA's 7.5% wing yields 90/100/105 (a 50% truncation) and 12.5% yields 85/100/110
            (33%) — both widths are in the searched grid. Widening it lets nothing impossible
            through: above k3 the fly pays ``(k2-k1) - (k3-k2)``, whose magnitude can exceed
            k2-k1 only when the upper wing is more than TWICE the lower, and in that
            orientation ``min(gaps)`` and ``gaps[0]`` are the same number. Equal wings
            unchanged.
          * any other shape/strategy: the widest adjacent gap (defensive fallback — the
            pre-strategy-aware rule, looser but never tighter than a known shape's risk).

        Returns None when fewer than 2 distinct strikes (the structure cannot be bounded).
        """
        uniq = sorted({float(s) for s in strikes})
        if len(uniq) < 2:
            return None
        gaps = [b - a for a, b in zip(uniq, uniq[1:])]
        if strategy == "iron_condor" and len(uniq) == 4:
            return max(gaps[0], gaps[2])
        if strategy == "call_butterfly" and len(uniq) == 3:
            return gaps[0]
        if len(uniq) == 2:
            return gaps[0]
        return max(gaps)

    def _option_group_bounds(self):
        """Resolve, from the order set, the defined-risk structure bounds for held option lots.

        Returns ``(contract_group, group_bounds)`` where:
          * ``contract_group``: ``contract_symbol -> group_key`` for every held lot (group_key is
            the parent order id for a multi-leg spread, else the contract itself for single-leg).
          * ``group_bounds``: ``group_key -> {strategy, width}`` where ``width`` is the structure's
            theoretical max value = ``strategy-aware width x 100 x structures`` (see
            ``_defined_risk_width_per_structure``; None when it cannot be bounded, e.g. <2
            distinct strikes). ``structures`` is the parent order's ``quantity`` (number of
            structures), NOT a leg's contract count — a butterfly's body leg carries 2x the
            structure count, so using a leg qty would over-loosen the clamp.

        Width is derived from the FULL set of the structure's OPENING legs (all strikes), so it is
        stable even after a leg has been assigned/settled and dropped out of the held lots.

        MEMOIZED on ``_option_memo_gen`` (the equity mark + margin check call this every bar;
        the full order scans dominated options-run profiles). Every input change moves the
        generation: order rows via invalidate_order_cache(), new held lots / fill-time quantity
        caps via their own bumps (see __init__). Pure caching — results are byte-identical.
        """
        memo = self._group_bounds_memo
        if memo is not None and memo[0] == self._option_memo_gen:
            return memo[1], memo[2]

        held = self._option_positions
        orders = self.get_orders()  # ONE fetch reused by every pass below
        # parent order id -> (strategy, structure quantity, [opening strikes], multiplier)
        parent_info: Dict[int, Dict[str, Any]] = {}
        single_info: Dict[str, Dict[str, Any]] = {}
        children: List[Any] = []
        # contract_symbol -> the FIRST option order carrying it (same first-match rule the
        # per-lot rescan below used to re-derive for EVERY held lot: that was O(held x orders)
        # on top of the two passes, and the dominant own-time in the options profile).
        owner_of: Dict[str, Any] = {}
        owner_key: Dict[str, Tuple[int, float, int]] = {}
        # ONE pass: parent/single strategy+qty, the child legs (their strikes need the completed
        # parent set), and each held contract's owning order.
        for o in orders:
            if getattr(o, "asset_class", None) != AssetClass.OPTION:
                continue
            cs = getattr(o, "contract_symbol", None)
            if cs is not None:
                # WHICH ORDER OWNS A HELD CONTRACT. Not the FIRST order that names it: a DAY
                # entry that expired unfilled leaves its (CANCELED/EXPIRED) legs on the book,
                # and the engine re-selects the same contract the next day, so the first
                # order was routinely a dead attempt. The held lot was then attributed to a
                # parent with no live legs ("0 of 0 opening leg order(s)") and every
                # defined-risk bound fell back -- 2,713 of 2,713 mark/settle calls on the
                # stage-1 O_BULLCS winner (bt 79). The owner is the order that OPENED the lot:
                # the latest FILLED opening order, else a still-pending opening order (the
                # instant inside a fill), else any live order, else the first.
                # "Latest" is EXPLICIT, never the order ``get_orders()`` happens to return:
                # among filled opening orders the one filled last (fill time, then id); among
                # the rest the lowest id (the earliest claim, as before).
                rank = _owner_rank(o)
                stamp = self._fill_stamp(o)
                oid = o.id if o.id is not None else 0
                key = (rank, stamp, oid) if rank == _OWNER_FILLED_OPEN else (rank, 0.0, -oid)
                if cs not in owner_key or key > owner_key[cs]:
                    owner_of[cs] = o
                    owner_key[cs] = key
            if o.parent_order_id is None:
                # multi-leg PARENT (no contract) or a single-leg option order.
                if o.id is not None and getattr(o, "option_strategy", None):
                    if not cs:
                        parent_info.setdefault(
                            o.id,
                            {"strategy": o.option_strategy,
                             "qty": abs(float(o.quantity or 0.0)) or 1.0,
                             "strikes": [], "multiplier": float(o.multiplier or 100),
                             "legs": [], "leg_orders": 0},
                        )
                    else:  # single-leg option (its own group)
                        single_info[cs] = {
                            "strategy": o.option_strategy,
                            "qty": abs(float(o.quantity or 0.0)) or 1.0,
                            "strikes": [float(o.strike)] if o.strike is not None else [],
                            "multiplier": float(o.multiplier or 100),
                        }
            elif (getattr(o, "status", None) not in _NEVER_HELD_LEG_STATUSES
                  or _owner_rank(o) == _OWNER_FILLED_OPEN):
                # A cancelled / rejected / expired / still-unfilled child leg is not part of
                # the structure: counting it would make ``leg_orders`` disagree with the legs
                # that exist and push a healthy group into the width fallback.
                children.append(o)
        # opening child legs contribute their strikes to the parent group
        for o in children:
            if o.parent_order_id in parent_info:
                info = parent_info[o.parent_order_id]
                info["leg_orders"] += 1
                if o.strike is not None:
                    info["strikes"].append(float(o.strike))
                # The leg as the shared payoff evaluator sees it (value bounds below). A leg
                # that cannot be expressed (no strike / right / side / size) leaves the
                # structure's bounds UNDERIVABLE rather than computed from a partial leg set.
                if (o.strike is not None and o.option_type in (OptionRight.CALL, OptionRight.PUT)
                        and o.side in (OrderDirection.BUY, OrderDirection.SELL)
                        and o.quantity):
                    info["legs"].append(PayoffLeg(
                        kind=("call" if o.option_type == OptionRight.CALL else "put"),
                        side=o.side, premium=0.0, strike=float(o.strike),
                        ratio=abs(float(o.quantity)),
                        multiplier=float(o.multiplier or 100)))

        def _width(info):
            if info["qty"] <= 0:
                return None
            per = self._defined_risk_width_per_structure(info["strategy"], info["strikes"])
            if per is None:
                return None
            return per * info["multiplier"] * info["qty"]

        def _value_bounds(info):
            """``(lo, hi)`` dollars the WHOLE structure can be worth (see
            ``option_payoff.position_value_bounds``), or None when any opening leg could not
            be expressed. Leg ratios are the legs' own contract counts, so the result is
            already scaled by the structure quantity."""
            if "legs" not in info:
                return None                      # a single-leg option: not a defined-risk group
            if not info["legs"] or len(info["legs"]) != info["leg_orders"]:
                self._count_clamp_fallback(
                    "group_bounds_underivable",
                    f"{info['strategy']}: {len(info['legs'])} of {info['leg_orders']} opening "
                    f"leg order(s) could be expressed as payoff legs")
                return None
            try:
                return position_value_bounds(info["legs"])
            except ValueError as e:
                # One bad leg must not abort every bar's mark: counted, warned and the
                # group falls back to the strategy-width rule. LOUD, never silent.
                self._count_clamp_fallback("group_bounds_invalid",
                                           f"{info['strategy']}: {e}")
                return None

        contract_group: Dict[str, Any] = {}
        group_bounds: Dict[Any, Dict[str, Any]] = {}
        for cs in held:
            # the order that owns this contract routes it to its group (index built above)
            owner = owner_of.get(cs)
            if owner is None:
                continue
            if owner.parent_order_id is not None and owner.parent_order_id in parent_info:
                gkey = owner.parent_order_id
                info = parent_info[gkey]
            elif cs in single_info:
                gkey = cs
                info = single_info[cs]
            else:
                continue
            contract_group[cs] = gkey
            if gkey not in group_bounds:
                vb = _value_bounds(info)
                group_bounds[gkey] = {
                    "strategy": info["strategy"], "width": _width(info),
                    "lo": None if vb is None else vb[0],
                    "hi": None if vb is None else vb[1],
                }
        self._group_bounds_memo = (self._option_memo_gen, contract_group, group_bounds)
        return contract_group, group_bounds

    def equity(self, *, close_mark: bool = False) -> float:
        """Net liquidating value = cash + mark-to-market of open positions.

        A DECISION-time read by default (what sizing, margin and gates see): on an intraday clock
        the positions are marked at the decision price. ``close_mark=True`` is the recorded
        value (the bar's close): the final equity of a run."""
        return self._cash + self._open_positions_mtm(decision=not close_mark)

    def deployed_equity(self) -> float:
        """Equity the SIZER may see: ``min(cap, equity())``. Uncapped when no cap is set.

        Every money accessor routes through here so the cap is enforced at ONE seam. Capping
        inside the risk manager instead would leave buying power and margin reading the real
        balance, letting a margin account deploy twice the cap while appearing capped.
        """
        from app.services.backtest.equity_cap import deployed_equity as _deployed
        return _deployed(self.equity(), cap=self._equity_cap)

    # ======================================================================
    # Maintenance margin + forced liquidation (broker-style, bounds equity)
    # ======================================================================
    #: Reg-T maintenance margin fraction for a SHORT stock position (~30% of notional).
    SHORT_STOCK_MAINTENANCE_FRACTION = 0.30

    #: Strategies whose two naked short legs are margined as a TRUE Reg-T PAIR — the
    #: greater leg's naked margin + the OTHER leg's current premium — rather than as
    #: two independent naked shorts (operator decision 2026-08-31, replacing the
    #: review-F10 per-leg SUM).
    REG_T_PAIRED_STRATEGIES = frozenset({"short_strangle", "short_straddle"})

    def maintenance_margin_requirement(self) -> float:
        """Total maintenance-margin dollars this book must hold against its SHORT risk.

        The requirement is the sum of the (unbounded-risk) short positions' broker
        maintenance margins:

          * a held short strangle/straddle PAIR (one short call + one short put grouped
            by their opening order's ``option_strategy`` — see
            ``REG_T_PAIRED_STRATEGIES``) -> TRUE Reg-T:
            ``short_pair_margin_per_contract`` = the greater leg's naked margin + the
            OTHER leg's current premium x 100, per paired contract — the SAME shared
            formula the entry reserve prices, so entry and maintenance move together
            and a just-opened pair cannot instantly breach. Contracts that cannot be
            paired (a leg already bought back / liquidated / assigned, an asymmetric
            residual, an unresolvable strike/right/premium) fall through to the per-leg
            naked charge below — never a partial pair.
          * other short OPTION legs -> ``naked_margin_per_contract(strike, option_type=right, spot)``
            x contracts (Reg-T naked ~20% of notional less the DIRECTION-AWARE OTM amount —
            0 for an ITM short — floored 10%) — the SAME model the entry
            reserve uses, so the maintenance check is consistent with sizing.
          * short STOCK       -> ``SHORT_STOCK_MAINTENANCE_FRACTION`` (30%) x |qty| x price.

        LONG stock/options require NO extra maintenance here: their value is already funded and
        marked into equity (their downside is bounded by going to zero, which the mark reflects).
        This deliberately targets the naked-short blow-up (the -256% drawdown) rather than
        reproducing a full Reg-T long-side schedule.
        """
        req = 0.0
        # Contracts that belong to a DEFINED-RISK combo — their short legs are COVERED by the
        # combo's long legs (defined risk), so they carry NO naked-margin requirement and must be
        # excluded here (otherwise a butterfly's short body / an iron condor's short legs inflate
        # the requirement and trigger a false margin call that breaks the combo).
        defined_risk = self._defined_risk_contracts()
        # Short CALLs fully covered by long underlying shares (covered calls) carry ~zero
        # classic maintenance — exempt them like defined-risk legs.
        covered_calls = self._covered_short_call_contracts()
        # Reg-T PAIRS first: a held short strangle/straddle's two legs are priced
        # together (greater leg's naked margin + the other leg's premium), and the
        # paired contracts are CONSUMED so the per-lot loop below charges only what is
        # left unpaired.
        pair_req, paired_consumed = self._reg_t_paired_requirement(defined_risk, covered_calls)
        req += pair_req
        # Short option legs (net of contracts already priced as a Reg-T pair).
        for lot in self._option_positions.values():
            if lot.qty >= 0:
                continue  # only SHORT legs carry naked-margin risk here
            if lot.contract_symbol in defined_risk:
                continue  # covered short leg of a defined-risk combo -> no naked margin
            if lot.contract_symbol in covered_calls:
                continue  # short call covered by long shares -> no naked margin
            unpaired_qty = abs(lot.qty) - paired_consumed.get(lot.contract_symbol, 0.0)
            if unpaired_qty <= 0:
                continue  # fully priced by its Reg-T pair
            strike, spot, right = self._lot_strike_spot_right(lot.contract_symbol)
            if strike is None:
                # An unresolvable strike UNDERSTATES the requirement (this short leg
                # contributes nothing) — never silently.
                logger.warning(
                    "[backtest] maintenance margin: no order resolves a strike for held "
                    "short option lot %s — its margin contribution is SKIPPED "
                    "(requirement understated).",
                    lot.contract_symbol,
                )
                continue
            if right is None:
                # An unresolvable RIGHT must not understate the requirement either: charge
                # the worst case over both rights (and log it — the leg's order is malformed).
                logger.warning(
                    "[backtest] maintenance margin: no option_type resolves for held short "
                    "option lot %s — charging the WORST-CASE margin over both rights.",
                    lot.contract_symbol,
                )
                req += max(
                    self.naked_margin_per_contract(strike, option_type=OptionRight.CALL, spot=spot),
                    self.naked_margin_per_contract(strike, option_type=OptionRight.PUT, spot=spot),
                ) * unpaired_qty
                continue
            req += self.naked_margin_per_contract(strike, option_type=right, spot=spot) * unpaired_qty
        # Short stock.
        for p in self._positions.values():
            if p.qty >= 0:
                continue
            px = self._price.close_at(p.symbol)
            if px is None:
                px = self._price.close_asof(p.symbol)
            if px is None:
                px = p.avg_price
            if px:
                req += self.SHORT_STOCK_MAINTENANCE_FRACTION * abs(p.qty) * float(px)
        return req

    def _reg_t_paired_requirement(self, defined_risk: set, covered_calls: set):
        """(dollars, consumed) for every held short strangle/straddle PAIR.

        Pairs are resolved from the order-derived grouping ``_option_group_bounds``
        already maintains for the MTM clamp (parent order id + ``option_strategy`` —
        the transaction's strategy label travels on the opening parent order), so the
        maintenance model sees the same structure the entry opened. A group pairs only
        when it holds EXACTLY one short call and one short put whose strike, right and
        current premium all resolve; ``min(|call qty|, |put qty|)`` contracts are
        priced at ``short_pair_margin_per_contract`` (the greater leg's naked margin +
        the other leg's current premium — the entry reserve's own formula) and recorded
        in ``consumed`` (contract_symbol -> contracts), and the caller charges any
        residual per-leg. Anything unpairable contributes nothing here and falls back
        to the per-leg naked charge — the fallback is the plain single-leg model,
        never a partial pair.
        """
        consumed: Dict[str, float] = {}
        req = 0.0
        contract_group, group_bounds = self._option_group_bounds()
        for gkey, gb in group_bounds.items():
            if gb["strategy"] not in self.REG_T_PAIRED_STRATEGIES:
                continue
            legs: Dict[Any, tuple] = {}
            pairable = True
            for cs, g in contract_group.items():
                if g != gkey:
                    continue
                lot = self._option_positions.get(cs)
                if lot is None or lot.qty >= 0:
                    continue
                if cs in defined_risk or cs in covered_calls:
                    continue  # exempt legs keep their exemption; the rest goes per-leg
                strike, spot, right = self._lot_strike_spot_right(cs)
                if strike is None or right is None or right in legs:
                    pairable = False  # unresolvable leg, or two lots of one right
                    break
                legs[right] = (lot, strike, spot)
            if not pairable or OptionRight.PUT not in legs or OptionRight.CALL not in legs:
                continue
            put_lot, put_strike, spot = legs[OptionRight.PUT]
            call_lot, call_strike, _ = legs[OptionRight.CALL]
            put_prem = self._lot_maintenance_premium(put_lot)
            call_prem = self._lot_maintenance_premium(call_lot)
            if put_prem is None or call_prem is None:
                continue
            paired = min(abs(put_lot.qty), abs(call_lot.qty))
            if paired <= 0:
                continue
            req += self.short_pair_margin_per_contract(
                put_strike=put_strike, call_strike=call_strike,
                put_premium=put_prem, call_premium=call_prem, spot=spot) * paired
            consumed[put_lot.contract_symbol] = consumed.get(put_lot.contract_symbol, 0.0) + paired
            consumed[call_lot.contract_symbol] = consumed.get(call_lot.contract_symbol, 0.0) + paired
        return req, consumed

    def _lot_maintenance_premium(self, lot) -> Optional[float]:
        """Per-share CURRENT premium of a held lot, for the Reg-T pair's other-leg term.

        The same premium discipline the equity mark uses: the current bar's close
        clamped into the no-arb bounds when a bar exists; otherwise the entry premium
        floored at intrinsic and capped at the no-arb upper (the F2 mark rule).
        Never negative. None only when no number resolves at all — the caller then
        refuses to pair and the legs are charged per-leg instead.
        """
        bar = self._option_bar(lot.contract_symbol) if self._options else None
        bounds = self._lot_no_arb_bounds(lot.contract_symbol)
        px = None
        if bar and bar.get("close") is not None:
            px = float(bar["close"])
        elif lot.avg_price is not None:
            px = float(lot.avg_price)
        if bounds is not None:
            px = bounds[0] if px is None else min(max(px, bounds[0]), bounds[1])
        return None if px is None else max(px, 0.0)

    def _defined_risk_contracts(self) -> set:
        """Set of currently-held contract_symbols that belong to a DEFINED-RISK combo.

        Uses the same ``_option_group_bounds`` grouping as the MTM clamp. A leg is defined-risk
        when its group's ``option_strategy`` is one of the defined-risk structures (debit or
        credit) — its short exposure is covered by the combo's long legs, so it carries no naked
        margin and must never be liquidated in isolation (that would break the combo and leave a
        permanent cash imbalance beyond the defined risk).
        """
        contract_group, group_bounds = self._option_group_bounds()
        out: set = set()
        for cs, gkey in contract_group.items():
            gb = group_bounds.get(gkey)
            if gb and (
                gb["strategy"] in self.DEFINED_RISK_LONG_STRATEGIES
                or gb["strategy"] in self.DEFINED_RISK_SHORT_STRATEGIES
            ):
                out.add(cs)
        return out

    def _fill_stamp(self, order) -> float:
        """When ``order`` filled, as a sortable number (-inf when no fill time is recorded)."""
        when = self._fill_dates.get(order.id) if order.id is not None else None
        if when is None:
            return float("-inf")
        try:
            return float(when.timestamp())
        except (AttributeError, OverflowError, OSError, ValueError):
            return float("-inf")

    def _lot_order(self, contract_symbol: str) -> Optional[TradingOrder]:
        """The option ``TradingOrder`` carrying a held lot's contract terms.

        The lot ledger keeps only qty/premium; the strike / option_type / underlying live on
        the option ``TradingOrder``. Returns None when no order with a strike resolves (callers
        then skip or fall back rather than guessing).

        Served from a ``contract_symbol -> order`` index built ONCE per ``_option_memo_gen``
        (the per-lot full-order scan was O(orders x lots) per bar on options runs). Same
        first-row-with-a-strike rule as the un-indexed scan, so results are byte-identical.
        """
        if self._lot_order_index is None or self._lot_order_index_gen != self._option_memo_gen:
            idx: Dict[str, TradingOrder] = {}
            for o in self.get_orders():
                cs = o.contract_symbol
                if cs and o.strike is not None and cs not in idx:
                    idx[cs] = o
            self._lot_order_index = idx
            self._lot_order_index_gen = self._option_memo_gen
        return self._lot_order_index.get(contract_symbol)

    def _lot_strike_spot_right(self, contract_symbol: str):
        """(strike, underlying_spot, option_right) for a held option lot, from its FILLED order.

        Returns (None, None, None) when the order/strike cannot be resolved (the caller then
        skips that lot's margin contribution rather than guessing). The right may independently
        be None (malformed order row) — the caller then charges the worst case over both rights.
        """
        o = self._lot_order(contract_symbol)
        if o is None:
            return None, None, None
        spot = None
        if o.underlying_symbol:
            # The HELD lot's spot is in the basis the lot traded in (Task 1a): every caller
            # (MTM clamp, BS fallback, no-arb bounds, naked/Reg-T margin, liquidation) values
            # a lot the account holds.
            spot = self._lot_spot(contract_symbol, o.underlying_symbol)
        return float(o.strike), (float(spot) if spot is not None else None), o.option_type

    @staticmethod
    def _no_arb_premium_bounds(strike, is_call: bool, spot):
        """Per-share no-arbitrage premium bounds ``(intrinsic, upper)`` for one contract.

        THE single definition of the bounds the arb fill guard
        (``_arb_fill_reject_reason``) rejects junk prints against — floor at intrinsic
        (``max(0, spot-strike)`` call / ``max(0, strike-spot)`` put: nobody sells below
        immediate-exercise value), cap at the upper bound (a call can never cost more than
        the stock, a put never more than its strike). Every NON-fill consumer of the
        sparse premium cache (per-tick marks, expiry settlement, margin-liquidation
        buybacks) clamps into these same bounds via ``_clamp_premium_to_no_arb`` so a junk
        print is never realised into cash or equity (review 2026-08-30 F1) — one
        implementation, no drift.

        ``spot=None`` returns ``(None, upper-or-None)``: a put's upper bound (its strike)
        is spot-independent; nothing else is derivable without spot.
        """
        strike = float(strike)
        if spot is None:
            return None, (None if is_call else strike)
        spot = float(spot)
        intrinsic = max(0.0, (spot - strike) if is_call else (strike - spot))
        return intrinsic, (spot if is_call else strike)

    @classmethod
    def _clamp_premium_to_no_arb(cls, premium: float, strike, is_call: bool, spot) -> float:
        """A cache premium clamped into ``_no_arb_premium_bounds`` (identity when spot is
        None — without spot no bound is derivable and the print is kept as-is)."""
        lo, hi = cls._no_arb_premium_bounds(strike, is_call, spot)
        if lo is not None:
            premium = max(float(premium), lo)
        if hi is not None:
            premium = min(float(premium), hi)
        return premium

    def _lot_no_arb_bounds(self, contract_symbol: str):
        """``(intrinsic, upper)`` no-arb premium bounds for a HELD lot's contract at the
        current underlying close, or None when strike / option right / spot cannot be
        resolved (callers then keep their existing unbounded behaviour — the fix is for
        the junk/no-OPTION-bar case, not the no-equity-bar case)."""
        strike, spot, right = self._lot_strike_spot_right(contract_symbol)
        if strike is None or spot is None or right is None:
            return None
        return self._no_arb_premium_bounds(strike, right == OptionRight.CALL, spot)

    # ==================================================================
    # Task 3 — Black-Scholes mark fallback (bar close -> BS(bar iv) -> intrinsic/entry)
    # ==================================================================
    # BS PROVABLY NEVER TOUCHES A RISK NUMBER: ``_bs_fallback_premium``/``_bs_mark_rate``
    # are called ONLY from ``_option_positions_mtm`` (a display/equity mark) and
    # ``_liquidate_option_lot`` (a forced-close cash settlement at the current mark) —
    # never from ``maintenance_margin_requirement``, ``_lot_maintenance_premium`` (the
    # Reg-T PAIR premium term — deliberately left on the bar/entry/intrinsic discipline it
    # already had), ``short_pair_margin_per_contract``, or ``option_reserve_required`` (the
    # latter two live in a different module, ``OptionsAccountInterface.py``, and price
    # strictly off strike/spot/net_credit supplied at ORDER-SUBMIT time — they have no
    # bar/mark input for BS to reach through in the first place). Pinned structurally by
    # ``test_bs_mark_fallback.py``'s callers/import test.
    def options_risk_free_rate_source(self):
        """The run's ``RiskFreeRate``, held by its option reader (None without one)."""
        if self._options is None:
            return None
        return getattr(self._options, "risk_free_rate_source", None)

    def _bs_mark_rate(self) -> float:
        """The rate the option reader would invert a bar dated TODAY with -- the same
        ``RiskFreeRate`` object (``risk_free_rate_source``, resolved once per run by
        ``options_store.build_options_provider``), read for the engine clock's date.

        WHAT THAT GUARANTEES, precisely. On a given date the reader and the mark use one rate,
        so a close inverted to an iv and priced back with BS on THAT date reproduces the close
        exactly (pinned by ``test_option_risk_free_rate``). The mark itself runs on a day with
        NO bar, off the lot's last iv -- which was inverted at ITS bar's date rate, up to
        ``_BS_IV_STALENESS_DAYS`` earlier. Pricing that iv at today's rate is deliberate: the
        mark is today's value of the contract, and a few days' move in the bill rate is part of
        it, exactly as the spot and the DTE are today's. A flat rate would hide the difference
        only by being wrong on both days.

        REFUSES when the reader carries no rate (a fixture reader built without one): a mark
        priced at a rate nobody chose is the silent default this replaced."""
        source = self.options_risk_free_rate_source()
        if source is None:
            raise RuntimeError(
                "Black-Scholes mark needs the run's risk-free rate, and this run's option reader "
                "carries none (build it through options_store.build_options_provider, or pass "
                "risk_free_rate= explicitly)")
        return source.rate_on(self._as_of_date())

    def _update_lot_last_iv(self, lot: "_OptionLot", bar: Optional[Dict[str, Any]]) -> None:
        """Record ``bar``'s iv as the lot's LAST KNOWN iv (see ``_OptionLot``), for
        ``_bs_fallback_premium`` to consult on a later bar whose premium is missing.

        Only a REAL bar with a populated iv updates it — a missing bar, or a bar whose own
        greeks failed to invert (``iv`` is None: e.g. a junk/negative close), leaves the
        prior last-known value AND date untouched, so staleness is always measured from
        the last bar that genuinely carried one, never from a bar that merely existed."""
        if bar is None:
            return
        iv = bar.get("iv")
        if iv is None:
            return
        lot.last_iv = float(iv)
        lot.last_iv_date = self._as_of_date()

    def _bs_fallback_premium(self, lot: "_OptionLot") -> Optional[float]:
        """Black-Scholes MARK-FALLBACK premium for ``lot`` on a bar with NO premium bar —
        the middle stage of the Task 3 mark chain (bar close -> BS(bar iv) ->
        intrinsic/entry).

        Requires: the lot's strike/right/expiry/underlying resolvable from its order, and
        the underlying's spot resolvable (the SAME inputs ``_lot_no_arb_bounds`` needs —
        reused via ``_lot_strike_spot_right``, so a contract BS can't price is exactly one
        a no-arb bound also can't establish); the lot's OWN ``last_iv`` populated and
        within ``_BS_IV_STALENESS_DAYS`` of today (never another contract's iv, never a
        BS-estimated one — see ``_OptionLot``/``_update_lot_last_iv``); and a resolvable
        ``dte_days > 0`` (the ``option_bs`` DTE=0 convention — a contract expiring TODAY
        falls straight through to intrinsic, which already IS its correct price, so BS
        would add nothing).

        The result is clamped into the SAME no-arb bounds every other mark-chain stage
        uses (``_clamp_premium_to_no_arb``) before being returned — BS is a mark ESTIMATE,
        not a licence to skip the guard that protects every other stage (mutation (b)).

        Returns None on ANY missing/unresolvable/stale input — callers then fall through
        to their existing intrinsic/entry stage, unchanged from before this task. A degenerate
        INPUT never raises: it must degrade the mark chain, not the backtest. The one
        exception is the RATE (``_bs_mark_rate``): a run with no stated risk-free rate, or a
        FRED series that does not cover today, is a configuration error and refuses.
        """
        strike, spot, right = self._lot_strike_spot_right(lot.contract_symbol)
        if strike is None or spot is None or right is None:
            return None
        if lot.last_iv is None or lot.last_iv_date is None:
            return None
        if (self._as_of_date() - lot.last_iv_date).days > _BS_IV_STALENESS_DAYS:
            return None
        o = self._lot_order(lot.contract_symbol)
        if o is None or o.expiry is None:
            return None
        return self._bs_premium_clamped(
            strike, spot, right, o.expiry, lot.last_iv, self._as_of_date(), self._bs_mark_rate())

    def _bs_premium_clamped(self, strike, spot, right, expiry, iv, on_day, rate) -> Optional[float]:
        """Black-Scholes premium of one contract on ``on_day`` at ``spot`` and ``iv``, clamped
        into the no-arbitrage bounds -- THE ONE stage of the price fallback chain
        (bar close -> BS(last-known iv) -> intrinsic/entry) that prices a contract from an iv.

        Shared by the mark chain (``_bs_fallback_premium``: a held lot with no bar today) and
        the FILL chain (``_screen_open_print``: an open print rejected as off-market is repriced
        from the decision bar's iv at the fill day's open), so the two cannot disagree on how a
        model premium is made. None on any degenerate input (``bs_price``'s contract); the caller
        falls through to its next stage."""
        dte_days = (expiry - on_day).days
        price = bs_price(float(spot), float(strike), dte_days, float(iv), right, r=rate)
        if price is None:
            return None
        return self._clamp_premium_to_no_arb(price, strike, right == OptionRight.CALL, spot)

    def _covered_short_call_contracts(self) -> set:
        """Contract symbols of held SHORT CALL lots fully covered by LONG underlying shares.

        A short call covered share-for-share (long shares >= contracts x multiplier) has ~zero
        classic maintenance requirement — charging it naked margin overstates the requirement
        (false breach) and lets the margin call buy back a fully covered call. Covered lots are
        exempt from BOTH the requirement sum and the liquidation candidate set. When several
        short-call lots share one underlying, the shares are allocated GREEDILY (largest lot
        first) so the same shares never cover two lots; a lot is exempt only when FULLY covered.
        """
        by_underlying: Dict[str, List[_OptionLot]] = {}
        for lot in self._option_positions.values():
            if lot.qty >= 0:
                continue
            o = self._lot_order(lot.contract_symbol)
            if o is None or o.option_type != OptionRight.CALL or not o.underlying_symbol:
                continue
            by_underlying.setdefault(o.underlying_symbol, []).append(lot)
        covered: set = set()
        for underlying, lots in by_underlying.items():
            pos = self._positions.get(underlying)
            available = float(pos.qty) if (pos is not None and pos.qty > 0) else 0.0
            # A contract delivers 100 AS-TRADED shares; ``available`` counts this book's
            # split-adjusted shares (plan Part E3). 1.0 without a split in the window.
            k_bar = self._as_traded_factor(underlying) if available > 0 else 1.0
            for lot in sorted(lots, key=lambda l: abs(l.qty), reverse=True):
                needed = abs(lot.qty) * float(lot.multiplier or 100)
                # ...shares of the basis the call was WRITTEN in (Task 1a): a call written
                # before a 4:1 split still delivers 100 pre-split = 400 adjusted shares.
                k = self._lot_equity_factor(lot, k_bar) if available > 0 else k_bar
                if k != 1.0:
                    needed *= k
                if needed <= available:
                    covered.add(lot.contract_symbol)
                    available -= needed
        return covered

    def _ledger_shares_pledged_to_short_calls(self, underlying: str) -> Optional[int]:
        """Shares of ``underlying`` PLEDGED as cover by open SHORT CALL lots — or None.

        OPT-L1, THE SIMULATOR'S EXIT HALF. A broker LOCKS the shares collateralising a
        written call: while the covered call is open you cannot sell the stock, because
        that would leave a naked call with unbounded upside risk. This is the number that
        lock is measured against (see ``_pledged_share_lock``).

        TRI-STATE, and the whole point of the method. An int (INCLUDING 0) is MEASURED and
        the caller may sell against it; ``None`` is UNMEASURABLE and the caller must
        REFUSE. "We could not find out" is not "nothing is pledged" — that conflation is
        exactly how a covered call goes naked, and it is the house's dominant defect class.

        WHY THIS IS NOT ``_covered_short_call_contracts`` AND NOT THE INHERITED
        ``shares_pledged_to_short_calls``:

          * ``_covered_short_call_contracts`` answers a DIFFERENT question — "which lots
            are FULLY covered", allocated GREEDILY largest-lot-first, all-or-nothing per
            lot. It feeds the maintenance-margin sum and the margin-call candidate set, so
            its "unresolvable lot -> skip" behaviour is pinned by tests and must not move;
            and reusing it here would reproduce its greedy artifact (two lots on one
            underlying where the first claims the shares) as a phantom shortfall. The lock
            needs the per-underlying SUM, which is allocation-free.
          * ``OptionsAccountInterface.shares_pledged_to_short_calls`` (inherited, and
            correct — it is what refuses the LIVE close path, and it works on this class)
            reads the ORDER BOOK. That is the right source live, where an unfilled
            sell-to-open is a real in-flight obligation. Here it means a DB/transaction
            scan on a per-fill hot path, and the fill-time question is about the ledger
            AFTER this bar's earlier fills. This reads ``_option_positions`` directly:
            O(lots), hermetic, and the more accurate of the two at fill time. Both are
            conservative, so double-guarding the close path costs nothing.

        WHAT PLEDGES AND WHAT DOES NOT. Only SHORT CALL lots pledge SHARES. A short PUT
        obliges CASH (cash-secured) and places no claim on share inventory — counting it
        would refuse a sale nothing has a claim on, which silently disables exits and is
        the mirror error of the defect. LONG options pledge nothing: only the short side
        can be called away. Lots netted to ZERO are left in ``_option_positions`` rather
        than removed, so ``qty >= 0`` skips both the longs and the closed shorts.

        THE MULTIPLIER IS READ PER LOT AND NEVER ASSUMED (OPT-L7). An adjusted contract —
        post-split, post-merger — can deliver a different number of shares, so
        ``float(lot.multiplier or 100)`` (the shape used a few lines above, where a guess
        only perturbs a margin estimate) would under-report the pledge on precisely the
        contract whose oddity nobody remembers. Unreadable here means UNKNOWN.

        EVERY WAY THE ANSWER CAN FAIL, and ONE failure poisons the WHOLE answer rather
        than shrinking it — a partial sum is a smaller number that looks exactly like a
        measured one, and the caller would free the difference:

          * ``_lot_order`` returns None: no order row carries this contract's terms (or
            every row for it has a NULL strike, which the index refuses). The lot might be
            a short call on this ticker and we cannot rule it out.
          * the right is neither CALL nor PUT (a malformed/absent ``option_type``): it
            might be the call.
          * a short CALL with no ``underlying_symbol``: it might be on THIS ticker, so it
            has to poison every ticker's answer. There is deliberately no fall-back to
            ``o.symbol`` — on an option leg row that field can hold the OCC string, which
            would never match and would report the shares as free.
          * a short CALL on THIS ticker with no ``expiry``: whether it is still alive
            cannot be decided, and a lot that might be alive still pledges (see below).
          * a multiplier that is absent or <= 0: a missing field, not a contract that
            delivers no shares.

        AN EXPIRED CONTRACT PLEDGES NOTHING, AND SAYS SO LOUDLY. A call that has passed
        its expiry can no longer be assigned, so it holds no claim on any share — the
        broker released that cover at settlement. Counting it is not "conservative", it is
        WRONG in the disabling direction: measured on the O_CC reference run
        (GOOG,BAC,INTC,F,T / 2023-01-10..2023-03-28), BAC's pledge on 2023-03-08 came out
        at 600 shares against ONE live 200-share call, because two lots that had expired on
        2023-02-10 and 2023-03-03 were still being counted. 297 held minus a phantom 600
        left ZERO free, so the 293-share stop-loss was refused IN FULL on three consecutive
        bars instead of clamping to the 97 shares the design promises — the shares then rode
        to run end with no exit. On the same bar the platform's own order-book measure
        (``OptionsAccountInterface.shares_pledged_to_short_calls``) answered 200: two guards
        in one run disagreeing by 400 shares, with the ledger the wrong one.

        WHY AN EXPIRED LOT IS STILL IN THE LEDGER AT ALL is a separate, PRE-EXISTING
        bookkeeping fault, and this method is where it becomes visible, so it is named at
        ERROR (once per contract per run). ``_apply_option_expiry`` settles what
        ``get_option_positions()`` reports, and that view is derived from OPENED
        transactions; a lot whose option transaction was closed by some other route is
        therefore never settled and its ``_OptionLot.qty`` stays non-zero forever. Treating
        it as live cover would make the pledge PERMANENT — the contract can never expire
        again to release it — which is a frozen exit, not a safeguard. This does NOT repair
        the ledger (that is not this method's job and a silent repair here would hide the
        fault); it reports it and answers the question that was actually asked.

        STRICTLY ``expiry < today``. The engine settles a contract on the bar where
        ``expiry <= as_of`` (``daily_engine._apply_option_expiry``), and the bracket/fill
        paths that consult this lock run EARLIER in that same bar, so on the expiry day
        itself the call is still live and still pledges.

        ROUNDED UP, and paired with a round-DOWN on the holding at the call site: a
        fractional share cannot cover a contract, so both roundings must point at
        "less free inventory than the raw arithmetic suggests".
        """
        wanted = (underlying or "").strip().upper()
        if not wanted:
            logger.error(
                "[backtest] PLEDGED COVER: _ledger_shares_pledged_to_short_calls(%r) has no "
                "underlying to measure — reporting UNKNOWN rather than 'nothing is pledged', "
                "which is what a 0 would be read as.", underlying)
            return None

        total = 0.0
        for lot in self._option_positions.values():
            if lot.qty >= 0:
                continue  # long lots and bought-back (zeroed) shorts pledge nothing
            contract = lot.contract_symbol
            o = self._lot_order(contract)
            if o is None:
                logger.error(
                    "[backtest] PLEDGED COVER UNMEASURABLE for %s: the held SHORT lot %s "
                    "(%g contract(s)) has no resolvable option order — no row carries the "
                    "contract, or every row for it has a NULL strike. It may be a short CALL "
                    "on %s, so how many shares are pledged CANNOT be measured and must not be "
                    "read as zero. Repair the option order book; this is NOT a share shortfall.",
                    wanted, contract, lot.qty, wanted)
                return None
            right = o.option_type
            if right == OptionRight.PUT:
                continue  # a short put pledges CASH (cash-secured), never share inventory
            if right != OptionRight.CALL:
                logger.error(
                    "[backtest] PLEDGED COVER UNMEASURABLE for %s: the held SHORT lot %s "
                    "(%g contract(s)) reports option_type=%r — neither CALL nor PUT. It might "
                    "be the call whose cover is about to be sold, so the pledge is UNKNOWN.",
                    wanted, contract, lot.qty, right)
                return None
            under = (o.underlying_symbol or "").strip().upper()
            if not under:
                logger.error(
                    "[backtest] PLEDGED COVER UNMEASURABLE for %s: the held SHORT CALL lot %s "
                    "(%g contract(s)) names no underlying_symbol, so its pledge cannot be "
                    "attributed to a ticker — it might be on %s. (There is no fall-back to "
                    "order.symbol: on an option leg row that field holds the OCC string and "
                    "would never match, reporting the shares as free.)",
                    wanted, contract, lot.qty, wanted)
                return None
            if under != wanted:
                continue
            # ALIVE OR NOT? Only a call that can still be assigned has a claim on shares.
            expiry = o.expiry
            if expiry is None:
                logger.error(
                    "[backtest] PLEDGED COVER UNMEASURABLE for %s: the held SHORT CALL lot %s "
                    "(%g contract(s)) carries no expiry, so whether it is still alive — and "
                    "therefore whether it still holds a claim on %s shares — cannot be "
                    "decided. An undated contract is not an expired one; repair the option "
                    "order book. This is NOT a share shortfall.",
                    wanted, contract, lot.qty, wanted)
                return None
            if expiry < self._as_of_date():
                # PRE-EXISTING LEDGER FAULT, surfaced here rather than silently obeyed.
                # An expired call cannot be assigned, so it pledges nothing; but a lot that
                # is still on the ledger days after its expiry was never settled (see the
                # docstring — get_option_positions() only reports OPENED transactions), and
                # counting it would freeze this ticker's exits for the rest of the run.
                self._log_pledged_lock(
                    contract, "stale-expired-lot",
                    "[backtest] PLEDGED COVER: the option lot ledger still carries %s "
                    "(%g contract(s), a SHORT CALL on %s) even though it EXPIRED on %s and "
                    "today is %s. An expired call can no longer be assigned, so it pledges "
                    "NO shares and is excluded — counting it would lock %s's shares forever, "
                    "because the contract can never expire again to release them. The lot "
                    "should have been settled by the expiry pass: its option transaction is "
                    "no longer OPENED, so get_option_positions() never showed it to "
                    "_apply_option_expiry. Repair the option transaction bookkeeping; the "
                    "pledge itself is unaffected.",
                    (contract, lot.qty, wanted, expiry, self._as_of_date(), wanted))
                continue
            multiplier = lot.multiplier
            if multiplier is None or multiplier <= 0:
                logger.error(
                    "[backtest] PLEDGED COVER UNMEASURABLE for %s: the held SHORT CALL lot %s "
                    "(%g contract(s)) has multiplier=%r. A multiplier is a MISSING FIELD when "
                    "it is absent or <= 0, not a contract that delivers no shares — guessing "
                    "100 would under-report an adjusted (post-split) contract's pledge.",
                    wanted, contract, lot.qty, multiplier)
                return None
            total += abs(float(lot.qty)) * float(multiplier)
        # Round UP (the -1e-9 keeps an exact 100.0 at 100 rather than pushing it to 101):
        # a partial contract still calls away a whole block of shares.
        return int(math.ceil(total - 1e-9)) if total > 0 else 0

    def _pledged_share_lock(self, symbol: str, qty: float, *, context: str) -> float:
        """How many of ``qty`` shares of ``symbol`` may ACTUALLY be sold — the broker's lock.

        THE SELL-SIDE MIRROR of the CASH-SECURED safeguard in ``_apply_fill``. That one
        stops a BUY the account cannot fund; this one stops a SELL the account is not
        free to make, because the shares are pledged as cover for an open short call.

        MEASURED DEFECT (O_CC / GOOG,BAC,INTC,F,T / 2023-01-10..2023-03-28 / $100k /
        gates-off / 1d): four short calls carried for up to 40 bars with 4 shares held
        against 200 needed — genuinely naked calls with unbounded upside risk, produced
        with no error and no log line, because the equity exit rules (a staged trailing
        stop plus a time exit) sold the collateral out from under them. The GA arms that
        sell premium can therefore book premium against a risk profile no broker would
        permit, which in a benign window reads as free money.

        CLAMP, DO NOT BLANKET-REFUSE. A broker lets you sell the UNPLEDGED EXCESS: 297
        held with 200 pledged sells 97; 200 held with 200 pledged sells nothing. Refusing
        wholesale would disable legitimate exits on any ticker that happens to carry a
        covered call, which is its own (quieter) way of producing wrong numbers.

        THE ALTERNATIVE THAT WAS REJECTED: allow the sale and buy the call back on the
        next bar. That leaves real OVERNIGHT naked exposure — precisely the risk being
        modelled — so the lock is modelled instead.

        THREE SHORT-CIRCUITS, in cost order, and each one keeps a class of run
        bit-identical to before this method existed:

          1. no option lots at all -> equity-only runs pay one dict truth test;
          2. the account is not LONG the symbol -> a sell from flat or from a short OPENS
             or ADDS TO a short. There are no long shares to pledge and nothing to strip,
             so short selling is never touched;
          3. a MEASURED pledge of 0 -> return ``qty`` unchanged. In particular a
             long-to-short FLIP is left alone here, and only clamped when something is
             actually pledged (in which case forgoing the short leg is the conservative
             reading; the simulator's exits do not flip in practice).

        UNKNOWN IS A REFUSAL, NOT A ZERO: an unmeasurable pledge returns 0 (sell nothing)
        and says so, naming the lot that could not be measured, so an operator repairs the
        order book instead of hunting a phantom shortfall.

        THE LOG IS DEDUPED PER (symbol, reason) PER RUN, unlike the cash-secured block
        above. That one is documented as "never fires in a correct run"; this one fires
        REPEATEDLY BY DESIGN — a staged TP/SL re-arms on every bar the level is crossed,
        and the measured BAC case stood for 40 consecutive bars. One loud ERROR carrying
        the full explanation, then DEBUG, keeps a GA's logs readable without hiding the
        event.

        NOT EVERY SHARE-MUTATING PATH GOES THROUGH HERE, deliberately.
        ``_book_assignment_share_leg`` (the broker DELIVERING the stock on assignment) is
        exempt: it removes the shares AND the call together, and blocking it would
        deadlock the wheel, whose only exit IS being called away. ``_liquidate_stock_
        position`` is exempt by construction — its only caller iterates ``qty < 0``, so it
        is always a BUY-to-cover that RAISES the share count. This is also why the lock
        lives at the order/fill boundary and never in the shared ``_update_position``.
        """
        if qty <= 0 or not self._option_positions:
            return qty
        pos = self._positions.get(symbol)
        held = float(pos.qty) if pos is not None else 0.0
        if held <= 0:
            return qty  # selling from flat/short opens a short; nothing is pledged

        pledged = self._ledger_shares_pledged_to_short_calls(symbol)
        if pledged is None:
            self._log_pledged_lock(
                symbol, "unmeasurable",
                "[backtest] PLEDGED COVER: REFUSING to sell %g %s share(s) (%s) — how many "
                "are pledged as cover for open short calls could not be measured (the ERROR "
                "above names the unreadable lot). The account holds %g; selling any of them "
                "could strip an open short call of its cover, and an unmeasurable pledge must "
                "not be read as 'nothing is pledged'. Repair the option order book — this is "
                "NOT a shortfall and closing a position will not clear it.",
                (qty, symbol, context, held))
            return 0.0
        if pledged <= 0:
            return qty  # MEASURED zero: nothing has a claim, path unchanged
        # The pledge is AS-TRADED shares (contracts x 100); ``held`` is this book's
        # split-adjusted unit (plan Part E3). Identity without a split in the window.
        # Each held call in the basis it was WRITTEN in (Task 1a: a call written before a
        # split still delivers its pre-split share count) -- see pledged_shares_in_equity_units.
        pledged = self.pledged_shares_in_equity_units(symbol, pledged)

        # Round the holding DOWN against a pledge rounded UP: a fractional share cannot
        # cover a contract, so both roundings point at "less free inventory".
        free = max(0.0, float(math.floor(held)) - float(pledged))
        if qty <= free:
            return qty
        self._log_pledged_lock(
            symbol, "clamped" if free > 0 else "blocked",
            "[backtest] PLEDGED-COVER lock TRIPPED on %s (%s): a SELL of %g share(s) would "
            "leave %g of the %g this account holds, but %d are pledged as cover for open "
            "short calls — short by %g, which would leave a written call NAKED (unbounded "
            "upside risk a broker would not permit). %s Buy back or let the short call "
            "expire to release its cover. NOTE this can recur on every bar while the pledge "
            "stands (a staged TP/SL re-arms each bar it is crossed); further occurrences "
            "for %s are logged at DEBUG.",
            (symbol, context, qty, held - qty, held, pledged, pledged - (held - qty),
             (f"Clamping the sale to the {free:g} unpledged share(s)." if free > 0 else
              "NOTHING may be sold; the sale is refused in full."), symbol))
        return free

    def _log_pledged_lock(self, subject: str, reason: str, fmt: str, args: tuple) -> None:
        """LOUD once per (subject, reason) per run, DEBUG thereafter. See ``_pledged_share_lock``.

        ``subject`` is whatever the recurrence is keyed on: the TICKER for the lock's own
        refusal/clamp (one explanation per symbol, however many bars it stands for) and the
        CONTRACT for the stale-expired-lot report in
        ``_ledger_shares_pledged_to_short_calls`` (one per dead contract, not one per bar
        per ticker that happens to consult it).
        """
        key = (subject, reason)
        if key in self._pledged_lock_logged:
            logger.debug(fmt, *args)
            return
        self._pledged_lock_logged.add(key)
        logger.error(fmt, *args)

    def maybe_margin_call_liquidation(self) -> bool:
        """Force-liquidate SHORT positions when equity breaches maintenance margin.

        Mirrors a broker margin call: if net-liquidating-value (equity) is below the total
        maintenance requirement (or below zero), close the highest-margin SHORT positions at the
        current bar's premium/close — booking the realised loss to cash — until the requirement is
        satisfied or the book is flat. Returns True if ANY position was liquidated.

        Deterministic and cheap: it runs only after the (rare) breach check trips, and reuses the
        in-memory ledger close paths (no per-bar DB churn on healthy bars). Long positions are
        left untouched (their risk is bounded and already funded); only the unbounded SHORT risk
        is unwound. Logs a ``margin_call_liquidation`` line per closed position.

        OPTIONS-ONLY: this is a naked short-PREMIUM defense. Equity-only backtests (no options
        provider) never had a margin-call path — short-circuit here so their behaviour stays
        byte-identical and they pay zero per-bar cost (one attribute check).
        """
        if self._options is None:
            return False
        # Compute equity + requirement ONCE per breach check (each re-runs the option-book
        # scans; the old inline check computed equity twice and both run EVERY bar).
        eq = self.equity()
        req = self.maintenance_margin_requirement()
        if eq >= req and eq >= 0:
            return False

        liquidated = False
        # DEFINED-RISK combo legs are covered (defined risk) — never liquidate them in isolation
        # (that orphans the combo's long legs and leaves a permanent cash imbalance). Only unwind
        # genuinely NAKED short legs (short strangle/straddle/jade_lizard/put_ratio, single-leg
        # naked short).
        defined_risk = self._defined_risk_contracts()
        # Covered short CALLs are not naked either — never buy back a fully covered call to fix
        # a breach. The cover set is stable during the option loop (only option lots change
        # there, and long shares are never unwound — the stock loop below touches SHORT stock).
        covered_calls = self._covered_short_call_contracts()
        # Unwind naked short OPTION legs first (the unbounded-risk exposure), largest lot first,
        # re-checking the breach after each close so we stop as soon as margin is satisfied.
        # eq/req are recomputed ONCE per liquidation (each close changes both), not per
        # comparison.
        while True:
            if eq >= req and eq >= 0:
                break
            short_lots = [
                l for l in self._option_positions.values()
                if l.qty < 0
                and l.contract_symbol not in defined_risk
                and l.contract_symbol not in covered_calls
            ]
            if not short_lots:
                break
            lot = max(short_lots, key=lambda l: abs(l.qty))
            if not self._liquidate_option_lot(lot):
                break
            liquidated = True
            eq = self.equity()
            req = self.maintenance_margin_requirement()

        # Then unwind short STOCK if still breaching.
        while True:
            if eq >= req and eq >= 0:
                break
            shorts = [p for p in self._positions.values() if p.qty < 0]
            if not shorts:
                break
            pos = max(shorts, key=lambda p: abs(p.qty))
            if not self._liquidate_stock_position(pos):
                break
            liquidated = True
            eq = self.equity()
            req = self.maintenance_margin_requirement()

        return liquidated

    def _liquidate_option_lot(self, lot: "_OptionLot") -> bool:
        """Buy back a SHORT option lot at the current premium close; book cash + close the txn."""
        bar = self._option_bar(lot.contract_symbol) if self._options else None
        bounds = self._lot_no_arb_bounds(lot.contract_symbol)  # (intrinsic, upper) or None
        if bar and bar.get("close") is not None:
            # The blow-up bar's print can be junk (the arb guard's documented class):
            # a $0.01 buyback against $20 of intrinsic understates the blow-up, an
            # impossible above-upper print overstates it. Clamp into the same no-arb
            # bounds fills are guarded by; kept raw only when the bounds are
            # unresolvable (no spot: fail-open, like the guard). (Review 2026-08-30 F1.)
            #
            # A margin liquidation is a FORCED close: it crosses the modelled bid-ask
            # spread fully (a buyback lifts the ask, ``close + half``) exactly like every
            # other risk exit, THEN clamps into the no-arb bounds (review 2026-08-30 F7).
            # With no spread model configured ``_option_cross`` is the identity.
            # ``bar`` is the as-of bar here (the liquidation prices at today's close), so it
            # is also the decision bar the calibrated model reads its quote from.
            premium = self._option_cross(float(bar["close"]), True, bar, bar)
            if self._spread_model != _osm.LEGACY_PCT_MODEL:
                # A forced buyback is an option fill too: count where its spread came from.
                self._spread_sources[_osm.as_of_half_spread(bar, float(bar["close"]))[1]] += 1
            if bounds is not None:
                premium = min(max(premium, bounds[0]), bounds[1])
        else:
            # No premium bar on the liquidation bar. Task 3: try BS off the contract's own
            # LAST KNOWN iv first (already clamped into the same no-arb bounds by
            # ``_bs_fallback_premium``) — a genuine mark estimate, used as-is, not floored
            # at entry the way the cruder intrinsic/entry fallback below is. Only when BS
            # is unavailable (no bar ever seen, stale iv, unresolvable strike/spot/expiry)
            # does this fall to the pre-Task-3 rule: the entry premium books the buyback at
            # break-even — understating the loss at exactly the moment a breach implies the
            # premium moved against the short. Use INTRINSIC, floored at the entry premium
            # (a forced buyback is never booked BELOW entry mid-blow-up); the entry premium
            # remains the last resort when strike/spot/right are unresolvable.
            premium = self._bs_fallback_premium(lot)
            if premium is None:
                premium = lot.avg_price
                if bounds is not None and premium is not None:
                    premium = max(bounds[0], premium)
        if premium is None:
            return False
        contracts = abs(lot.qty)
        multiplier = lot.multiplier
        # WHICH transactions the buy-back closes (Task 13). The lot is per CONTRACT; two OPENED
        # transactions can hold the same contract. Booking the whole lot's close on the first
        # one (what _option_transaction_for_contract returns) over-closed it and left the other
        # OPENED with contracts the ledger no longer holds -- an orphan whose view kept being
        # settled and exited. So the close is DISTRIBUTED: each holding transaction gets a
        # close of exactly what it holds. With one holder (every run without a shared
        # contract) this is the old single booking, unchanged.
        holdings = [(t, q) for t, q in self._open_option_holdings(lot.contract_symbol)
                    if (q < 0) == (lot.qty < 0)]
        if not holdings:
            txn = self._option_transaction_for_contract(lot.contract_symbol)
            holdings = [(txn, lot.qty)] if txn is not None else []
        booked = sum(abs(q) for _t, q in holdings)
        if holdings and abs(booked - contracts) > 1e-9:
            logger.error(
                "[backtest] margin_call_liquidation of %s: the lot holds %g contract(s) but its "
                "OPENED transactions hold %g -- the option ledger and the transaction view "
                "disagree (see the ledger consistency check). Each transaction is closed for "
                "what it holds; the difference has no transaction to book on.",
                lot.contract_symbol, contracts, booked)
        # Buying back a short lot DEBITS cash (premium x contracts x multiplier).
        self._cash -= contracts * float(premium) * multiplier
        for txn, held in holdings:
            # Build the OptionPosition view for this leg so the close is recorded like an expiry
            # settlement (synthetic FILLED closing order for round-trip pairing).
            pos = self._option_position_for_lot(lot, txn, quantity=abs(held))
            if pos is not None:
                self._record_option_expiry_close(
                    txn, pos, float(premium), trigger=OptionCloseReason.FORCED_LIQUIDATION)
        self._zero_option_lot(lot)
        for txn, _held in holdings:
            if not self._all_legs_resolved(txn):
                continue
            from ba2_common.core.utils import close_transaction_with_logging

            txn.close_price = float(premium)
            if not txn.close_date:
                txn.close_date = self._price.now()
            close_transaction_with_logging(
                txn, account_id=self.id,
                close_reason=OptionCloseReason.FORCED_LIQUIDATION.value,
                additional_data={"contract_symbol": lot.contract_symbol},
            )
            update_instance(txn)
        logger.warning(
            "[backtest] margin_call_liquidation: bought back SHORT %g x %s @ %.4f (premium) "
            "to satisfy maintenance margin.", contracts, lot.contract_symbol, float(premium),
        )
        return True

    def _option_position_for_lot(self, lot: "_OptionLot", txn,
                                 quantity: Optional[float] = None) -> Optional[OptionPosition]:
        """An OptionPosition describing a held lot (for recording its liquidation close) --
        ``quantity`` contracts of it (default: the whole lot), for the part one transaction
        holds when several share the contract."""
        o = self._lot_order(lot.contract_symbol)
        if o is None:
            return None
        return OptionPosition(
            contract_symbol=lot.contract_symbol,
            underlying=o.underlying_symbol,
            option_type=o.option_type,
            strike=o.strike,
            expiry=o.expiry,
            side=(OrderDirection.BUY if lot.qty > 0 else OrderDirection.SELL),
            quantity=abs(lot.qty) if quantity is None else float(quantity),
            avg_entry_price=lot.avg_price,
            multiplier=lot.multiplier,
        )

    def _liquidate_stock_position(
        self, pos: "_Position", price: Optional[float] = None, comment: str = "margin_call_liquidation",
    ) -> bool:
        """Close a stock position at the current close (or at ``price``); book cash + realise P&L via the ledger.

        ``price``/``comment`` serve the exchange-suspension close (``liquidate_suspended_positions``): the
        last exchange close, and the reason the round-trip row carries.  The margin-call caller passes neither."""
        px = price
        if px is None:
            px = self._price.close_at(pos.symbol)
        if px is None:
            px = self._price.close_asof(pos.symbol)
        if px is None:
            return False
        closed_qty = abs(pos.qty)
        was_long = pos.qty > 0
        signed = -pos.qty  # opposite sign closes the position
        # Selling (signed<0) credits cash; buying-to-cover (signed>0) debits cash.
        self._cash -= signed * float(px)
        self._update_position(pos.symbol, signed, float(px))
        # Persist a synthetic FILLED closing order (the option-lot path already records one via
        # _record_option_expiry_close) so the equity jump shows up as a trade in
        # get_round_trip_trades/reports instead of an unexplained cash move.
        self._record_stock_liquidation_close(pos.symbol, closed_qty, was_long, float(px), comment=comment)
        if comment == "margin_call_liquidation":
            logger.warning(
                "[backtest] margin_call_liquidation: closed STOCK %g x %s @ %.4f to satisfy "
                "maintenance margin.", closed_qty, pos.symbol, float(px),
            )
        return True

    def set_suspension_events(self, events: Any) -> None:
        """Install the run's exchange suspension / delisting events (``ba2_common.core.suspension_events``).  Empty (the
        FMP source, or an Alpaca cache without the file) leaves every path exactly as it was."""
        self._suspension_events = dict(events)

    def set_delisting_terminals(self, terminals: Any) -> None:
        """Install ``ba2_common.core.suspension_events.load_delisting_terminals`` (what a holder received at a delisting)."""
        self._delisting_terminals = dict(terminals)

    def liquidate_suspended_positions(self, as_of: datetime) -> bool:
        """Close every held STOCK position whose symbol is suspended from its exchange on ``as_of``'s session, and cancel
        every working order of such a symbol; True when the book changed.

        The Alpaca feed has no bars while a symbol trades OTC (or after a delisting), so a position would be marked at its
        stale last close for months and jump on relisting.  It is instead CLOSED at the last exchange close (``close_asof``:
        no bar exists after ``last_session``, so that IS the last real close) on the first bar after the suspension starts,
        comment ``suspension_liquidation`` (``delisting_liquidation`` when the symbol never comes back), synthetic fill, no
        commission -- the same book-keeping as a margin-call stock close.  Working orders are cancelled so nothing waits on a
        bar that never comes (a market entry would otherwise fill at the relisted open).  The rule is
        ``suspension_events.symbols_to_liquidate`` / ``is_suspended`` (one pure function).  No events -> one truthiness check.

        A held symbol with no close at all raises (a live number is never invented).  Option legs are keyed by contract
        symbol and are not touched (options run on FMP only)."""
        events = self._suspension_events
        if not events:
            return False
        session = as_of.date()
        changed = False
        held = [p for p in self._positions.values() if p.qty != 0]
        for sym in symbols_to_liquidate([p.symbol for p in held], session, events):
            pos = self._positions[sym]
            dated = self._price.close_asof_dated(sym)
            if dated is None:
                raise ValueError(f"[backtest] {sym} is suspended at {as_of} but has no last close to liquidate at")
            px, bar_day = dated
            last_session = max(last for last, _r in events[sym] if last < session)
            if bar_day > last_session:
                raise ValueError(f"[backtest] {sym} is suspended after {last_session} but the price source has a bar of {bar_day}: "
                                 f"the suspension table does not match the cache it is run on (rebuild the cache)")
            gone = any(last < session and resume is None for last, resume in events[sym])   # the event in effect never resumes
            comment = "delisting_liquidation" if gone else "suspension_liquidation"
            if gone:
                # What the holder RECEIVED, not the last print: 0 for a worthless removal / bankruptcy ticker (SIVB 106 -> 0),
                # the per-share cash of a cash merger; unknown or stock-for-stock -> the last close, counted and logged.
                tprice, tkind = terminal_exit(sym, last_session, self._delisting_terminals)
                self.delisting_exit_counts[tkind] = self.delisting_exit_counts.get(tkind, 0) + 1
                if tprice is not None:
                    px, comment = tprice, {"worthless": "delisting_worthless", "bankruptcy_otc": "delisting_worthless",
                                           "cash_merger": "delisting_cash_merger"}[tkind]
                else:
                    logger.warning("[backtest] %s: delisting after %s has no terminal value (%s): closed at the last close %.4f",
                                   sym, last_session, tkind, float(px))
            qty = pos.qty
            self._liquidate_stock_position(pos, price=float(px), comment=comment)
            logger.warning(
                "[backtest] %s: closed STOCK %g x %s @ %.4f (last exchange close) -- suspended from its exchange on %s; "
                "cash now $%.2f.", comment, qty, sym, float(px), session, self._cash)
            changed = True
        for o in list(self._active_orders()):
            sym = o.symbol
            if sym in events and is_suspended(sym, session, events):
                self.cancel_order(o.id)
                logger.warning("[backtest] suspension: cancelled working order %s (%s %g x %s) -- %s is suspended from its "
                               "exchange on %s.", o.id, o.side, o.quantity, sym, sym, session)
                changed = True
        return changed

    def _record_stock_liquidation_close(
        self, symbol: str, qty: float, was_long: bool, px: float,
        comment: str = "margin_call_liquidation", *, commission_paid: bool = False,
    ) -> None:
        """Persist a synthetic FILLED closing order for a forced STOCK liquidation
        (margin call, or the post-assignment next-bar liquidation — ``comment`` names which).

        ``commission_paid``: the caller charged ``commission_per_trade`` on this fill (the
        assignment liquidation does, like any equity market fill). The order then does NOT
        carry ``SYNTHETIC_FILL_KEY`` -- that flag means "moved no commission", and
        ``get_round_trip_trades`` must charge the row exactly what the cash ledger paid.

        BOOK-KEEPING only (the caller already moved cash + ledger). Linked to the symbol's
        OPENED equity transaction when one resolves — the entry order's side must match the
        liquidated direction — carrying ``depends_on_order`` so the sim-dated close is never
        mistaken for the entry by ``_entry_order_for_transaction`` (same guard as
        ``_record_option_expiry_close``). When no transaction resolves the order is persisted
        unlinked; a transaction is never invented.
        """
        want_side = OrderDirection.BUY if was_long else OrderDirection.SELL
        txn_id = None
        entry_id = None
        txns = transactions_where(status=TransactionStatus.OPENED, symbol=symbol)
        for t in txns:
            entry = self._entry_order_for_transaction(t)  # account-scoped lookup
            if (
                entry is not None
                and getattr(entry, "asset_class", None) != AssetClass.OPTION
                and entry.side == want_side
            ):
                txn_id = t.id
                entry_id = entry.id
                break
        as_of = self._price.now()
        order = TradingOrder(
            account_id=self.id,
            symbol=symbol,
            quantity=abs(float(qty)),
            filled_qty=abs(float(qty)),
            side=(OrderDirection.SELL if was_long else OrderDirection.BUY),
            order_type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            open_price=float(px),
            transaction_id=txn_id,
            depends_on_order=entry_id,
            open_type=OrderOpenType.AUTOMATIC,
            broker_order_id=self._next_broker_id(),
            comment=comment,
            created_at=as_of,
            data=(None if commission_paid else {SYNTHETIC_FILL_KEY: True}),
        )
        new_id = add_instance(order)
        if new_id is not None:
            self._fill_dates[new_id] = as_of
        self.invalidate_order_cache()

    def snapshot_equity(self, as_of: datetime) -> Dict[str, Any]:
        """Append an equity-curve snapshot for ``as_of`` and return it.

        The engine calls this once per bar (after fills/transactions are rolled). Keys
        match ``ReadOnlyAccountInterface.get_balance_history``'s documented contract
        (date / net_liquidating_value / cash_balance / equity_value).

        Clamps a non-positive net_liquidating_value to 0.0 in the RECORDED point and sets
        ``self._wiped_out`` -- a real (non-margin) account cannot hold negative equity, so
        anything the sim computes past that point is unbounded and meaningless (this is what
        produces impossible drawdowns like -1900%). The engine's main loop stops the run as
        soon as this flag is set; see its docstring for the full story.

        A NON-FINITE (NaN/Inf) net_liquidating_value is a different animal and is REJECTED, not
        clamped: zero and negative equity are real, meaningful states, but NaN is arithmetic
        that went wrong (a NaN price/premium reaching the mark). Recording it let the run finish
        and score, because ``results._safe_float`` swapped every NaN equity point for the
        initial capital -- turning a broken run into a flat, zero-drawdown one whose calmar_ratio
        equals its annualised return. A run that produced nonsense must fail, not look flawless.
        """
        equity_value = self._open_positions_mtm()
        nlv = self._cash + equity_value
        if not math.isfinite(nlv):
            raise ValueError(
                f"[backtest] non-finite net_liquidating_value at {as_of}: cash={self._cash!r} "
                f"open-position MTM={equity_value!r}. A NaN/Inf equity point cannot be scored; "
                f"the run is rejected rather than silently coerced to a flat curve."
            )
        if nlv <= 0:
            self._mark_wiped_out("net_liquidation", as_of)
            nlv = 0.0
        if self._equity_cap is not None:
            self._check_cap_drawdown(nlv, as_of)
        snap = {
            "date": as_of,
            "net_liquidating_value": nlv,
            "cash_balance": self._cash,
            "equity_value": equity_value,
        }
        self._equity_snapshots.append(snap)
        self._snapshot_dates.append(as_of)
        return snap

    def _mark_wiped_out(self, reason: str, as_of: datetime) -> None:
        """Set the wipe-out flag. The FIRST cause wins; the engine stops on the same bar."""
        if not self._wiped_out:
            self._wiped_out = True
            self._wiped_out_reason = reason
            self._wiped_out_date = as_of

    def _check_cap_drawdown(self, nlv: float, as_of: datetime) -> None:
        """Equity-cap kill: cumulative real P&L down by the whole cap from its peak ends the run.

        The arithmetic is ``equity_cap.drawdown_reached_cap``, the same function behind the
        reported ``capped_drawdown_curve``; the P&L base is the FIRST recorded equity, exactly as
        there. ``nlv`` is the value being recorded (already clamped at 0).
        """
        from app.services.backtest.equity_cap import drawdown_reached_cap
        if self._cap_dd_base is None:
            self._cap_dd_base = nlv
        pnl = nlv - self._cap_dd_base
        self._cap_dd_peak_pnl = max(self._cap_dd_peak_pnl, pnl)
        if drawdown_reached_cap(pnl, self._cap_dd_peak_pnl, self._equity_cap):
            self._mark_wiped_out("equity_cap_drawdown", as_of)

    def _update_position(self, symbol: str, signed_qty: float, fill_px: float) -> None:
        """Apply a signed fill to the ledger.

        Increasing (same-sign) exposure updates the weighted-average price; reducing or
        flipping realises P&L on the closed portion. ``signed_qty`` is +buy / -sell.
        """
        # A fill changes this account's OPENED-transaction set, so drop the per-expert snapshot
        # (rebuilt lazily on the next read). This is the universal equity ledger fill path
        # (order fills + option assignment), mirroring invalidate_order_cache's discipline.
        if self._opened_txn_snapshot:
            self._opened_txn_snapshot = {}
        # The equity ledger IS part of the marked book (see _open_positions_mtm's memo).
        self._touch_book()

        pos = self._positions.get(symbol)
        if pos is None:
            pos = _Position(symbol=symbol)
            self._positions[symbol] = pos

        old_qty = pos.qty
        new_qty = old_qty + signed_qty

        if old_qty == 0 or (old_qty > 0) == (signed_qty > 0):
            # Opening or increasing in the same direction -> weighted-average price.
            total_cost = pos.avg_price * abs(old_qty) + fill_px * abs(signed_qty)
            denom = abs(new_qty)
            pos.avg_price = (total_cost / denom) if denom > 0 else 0.0
        else:
            # Reducing / closing / flipping -> realise P&L on the closed quantity.
            closing_qty = min(abs(signed_qty), abs(old_qty))
            direction = 1.0 if old_qty > 0 else -1.0
            pos.realized_pl += (fill_px - pos.avg_price) * closing_qty * direction
            if abs(signed_qty) > abs(old_qty):
                # Flipped through zero -> the remainder opens a new position at fill price.
                pos.avg_price = fill_px
            # If fully or partially closed without flipping, avg_price is unchanged.

        pos.qty = new_qty
        if pos.qty == 0:
            pos.avg_price = 0.0

    # ======================================================================
    # ReadOnlyAccountInterface abstracts (12)
    # ======================================================================
    def get_balance(self) -> Optional[float]:
        """Spendable cash, never more than the deployed equity allows.

        (The simulated cash ledger when no equity cap is configured — the historical
        behaviour, byte-identical.)

        ``min`` in both directions matters: the cap must not RAISE cash above what is actually
        held (money in open positions is not spendable), and cash must not exceed the cap when
        the account is sitting flat above it.
        """
        if self._equity_cap is None:
            return self._cash
        return min(self._cash, self.deployed_equity())

    def _plain_balance(self) -> float:
        """The balance every SIZING / THRESHOLD / CEILING reader starts from: the deployed EQUITY.

        ``ReadOnlyAccountInterface._plain_balance`` answers ``get_balance()``, which is EQUITY at
        every live broker (a filled purchase leaves it unchanged) but CASH here (``get_balance``
        above, which stays cash: the fill engine, the buying-power clamp and the cash ledger need
        it). The expert math then subtracts the open positions again as ``used``
        (``available = virtual - used``), so the backtest charged an open position TWICE where live
        charges it once ("finding 6", fixed 2026-10-07: it moved every classic stock backtest).

        This is the ONE seam: ``get_tradable_balance`` (the classic RM, the per-instrument cap, the
        min-balance thresholds, risk_atr), ``get_option_tradable_balance`` (the option buying-power
        gate), the margin ceiling and the capital mapping all start here, so the base is the same
        quantity in both runtimes -- the account's equity (cash + marks), clamped by the equity cap
        exactly as the snapshot's ``equity`` is. NOT ``true_equity()``: the cap is what may be spent.

        Cash can still never go negative: the expert's actual-available clamp reads the snapshot's
        ``buying_power`` (= cash, floored at 0; on a shared book net of working BUYs), not this figure.
        """
        value = float(self.deployed_equity())
        if not math.isfinite(value):
            raise ValueError(f"account {self.id} ({type(self).__name__}) computed a non-finite "
                             f"equity ({value!r}); cannot size with it")
        return value

    def true_equity(self) -> Optional[float]:
        """The UNCAPPED equity: ``equity()`` = cash + mark-to-market. Overrides the interface.

        ``ReadOnlyAccountInterface.true_equity`` answers ``get_account_snapshot().equity``,
        which on this account resolves to ``deployed_equity() = min(cap, equity())``. That is
        right for every SIZER -- the cap is what may be spent -- and wrong for anything
        measuring a LOSS, because the clamp is one-sided: it compresses peaks and never
        troughs. Under a 50k cap an account going 100k -> 64k (a true -36%) reports 50k on
        both bars and a 0.0% drawdown, so the option sleeve's circuit breaker would never
        trip in a backtest while tripping live at -20% on the identical path (review finding,
        2026-09-01). ``equity_cap.py`` records the same hazard for the metrics and ships
        ``capped_drawdown_curve`` rather than differencing the capped figure.

        This is the ONLY accessor on this account that looks past ``deployed_equity()``, and
        it exists for measurement, never for sizing:
        ``test_the_sizing_rails_still_read_the_CAPPED_equity`` fails if a rail is moved onto
        it.
        """
        return self.equity()

    def get_account_info(self) -> Dict[str, Any]:
        """Account info dict; exposes ``.equity`` (read by _validate_position_size_limits).

        ``multiplier``: the simulator runs UNLEVERED, and it says so on the SNAPSHOT
        rather than by overriding ``get_stock_margin_multiplier()``. Publishing the
        figure is the contract every margin accessor reads -- the base's
        tradable-balance path derives the multiplier from the snapshot, so an override
        of the public accessor is simply not consulted and a margin-enabled backtest
        would raise "published no usable stock margin multiplier". One published 1.0
        answers all of them: the accessor, the tradable balance, and the portfolio
        allocator, whose ``default_bp_factor`` now becomes 1.0 explicitly instead of by
        way of its "broker published no margin multiplier" warning -- numerically the
        same number, no longer a reported anomaly. Backtests that need leverage are run
        with a larger starting balance (operator decision, 2026-09-08 design).
        """
        eq = self.deployed_equity()
        cash = self.get_balance()
        # SHARED BOOK: a broker deducts open BUY orders from buying power at once (Alpaca), so another
        # expert's same-bar entry is visible to the next expert's sizing (plan 2026-12-10, Decision 4);
        # a single-expert run keeps cash, as always.
        bp = cash - self._working_buy_notional() if self.shared_by_experts else cash
        return _AttrDict(
            {
                "balance": cash,
                "cash": cash,
                "equity": eq,
                "buying_power": max(bp, 0.0),
                "multiplier": 1.0,
            }
        )

    def _working_buy_notional(self) -> float:
        """Cash this account's WORKING equity BUY orders still have to pay (shared book only).

        Primary orders only (a dependent leg is protective) and equity only (an option debit is
        reserved through ``reserved_option_buying_power``). Priced at the limit when there is one,
        else at the decision price: a working order with neither is refused loudly, never valued at 0.
        """
        from ba2_common.core.interfaces.ReadOnlyAccountInterface import WORKING_ORDER_STATUSES
        total = 0.0
        for o in self._orders_filtered(statuses=WORKING_ORDER_STATUSES):
            if (o.side != OrderDirection.BUY or o.depends_on_order
                    or getattr(o, "asset_class", None) == AssetClass.OPTION):
                continue
            # a working order with no fill reported yet has filled nothing; its quantity must be known
            filled = must_measure(o.filled_qty, f"working BUY order {o.id} filled_qty") if o.filled_qty is not None else 0.0
            remaining = must_measure(o.quantity, f"working BUY order {o.id} quantity") - filled
            if remaining <= 0:
                continue
            px = o.limit_price or self.get_instrument_current_price(o.symbol)
            if px is None:
                raise ValueError(f"working BUY order {o.id} on {o.symbol} has no price to hold buying power at")
            total += remaining * float(px)
        return total

    def get_positions(self) -> Any:
        """List of open ledger positions (non-zero qty)."""
        out: List[_AttrDict] = []
        for p in self._positions.values():
            if p.qty == 0:
                continue
            if getattr(self._price, "is_intraday", False):
                # A decision-time read (rules / conditions read position.current_price): the
                # price knowable now, not the clock bar's own close.
                cur = self._price.decision_price(p.symbol, self._price.now())
                if cur is None:
                    cur = self._price.last_ended_close(p.symbol, self._price.now())
                if cur is None:
                    raise ValueError(
                        f"cannot read held position {p.symbol} at {self._price.now()}: no bar has "
                        f"ever ended for it")
            else:
                cur = self._price.close_at(p.symbol)
                if cur is None:  # no exact bar this tick -> last-known close (not None/stale)
                    cur = self._price.close_asof(p.symbol)
            out.append(
                _AttrDict(
                    {
                        "symbol": p.symbol,
                        "qty": p.qty,
                        "quantity": p.qty,
                        "avg_price": p.avg_price,
                        "average_price": p.avg_price,
                        "current_price": cur,
                        "unrealized_pl": (None if cur is None else (cur - p.avg_price) * p.qty),
                        "realized_pl": p.realized_pl,
                    }
                )
            )
        return out

    def get_orders(self, status: Optional[Any] = None) -> Any:
        """Query ``TradingOrder`` rows for this account from the backtest DB.

        ``status`` filters by OrderStatus when provided (ALL / None returns everything).
        """
        statuses = ([status] if (status is not None and status != OrderStatus.ALL) else None)
        return orders_where(account_id=self.id, statuses=statuses)

    def invalidate_order_cache(self) -> None:
        """Drop the in-memory order cache so the next read reloads from the DB.

        The per-bar fill engine reads working orders on EVERY bar; querying them from the DB
        each time dominated the cost of a fine (5-minute) fill clock (profiled). We cache the
        account's orders and serve ``_orders_filtered`` from memory. The account's OWN per-bar
        mutations (fills / cancels / activation) happen IN PLACE on the cached objects, so the
        cache stays valid without a reload. It only goes stale when NEW orders may have been
        created — analysis / bypass passes, bracket attach, option settlement — and the engine
        calls this at exactly those points. Those bars are rare on a fine clock, so the hot
        no-event bars do ZERO order DB reads.
        """
        self._order_cache = None
        self._active_order_cache = None
        # Any order-set change also invalidates the options memos (_option_group_bounds /
        # the _lot_order index) — they are keyed on this generation, not recomputed per bar —
        # and the mark-to-market memo, whose defined-risk bounds are derived from the orders.
        self._bump_option_memo()

    def opened_position_snapshot(self, expert_id: int) -> Dict[str, List[tuple]]:
        """Expert-scoped snapshot of this account's OPENED transactions, cached + invalidated on
        every ledger fill (see ``_update_position``).

        Returns ``{symbol: [(transaction_id, open_price, open_qty), ...]}`` where ``open_qty`` is
        the transaction's net filled quantity (``Transaction.get_current_open_qty``). This is
        GENERAL account infrastructure (keyed by ``expert_id``, no expert-specific logic): a per-bar
        position manager — any expert's, classic or bypass — can read the OPENED set + cost basis
        without re-querying the DB on every bar. The set only changes when an order FILLS, which is
        exactly when ``_update_position`` drops the cache (same discipline as
        ``invalidate_order_cache``). On a 5-minute clock holding positions across thousands of
        bars this turns ~one OPENED ``SELECT`` + one ``get_current_open_qty`` query PER OPENED
        transaction PER BAR into one rebuild per fill.

        Built with the SAME query (no ``order_by``) + the SAME per-transaction qty computation the
        direct DB path used, so any consumer's results stay byte-identical to the un-cached path.
        """
        cached = self._opened_txn_snapshot.get(expert_id)
        if cached is not None:
            return cached

        snapshot: Dict[str, List[tuple]] = {}
        txns = transactions_where(expert_id=expert_id, status=TransactionStatus.OPENED)
        # Attributes are read immediately into plain tuples (safe for both the store objects and
        # the flag-off session-loaded rows); get_current_open_qty is computed ONCE here, not per bar.
        for t in txns:
            snapshot.setdefault(t.symbol, []).append(
                (t.id, t.open_price, t.get_current_open_qty())
            )

        self._opened_txn_snapshot[expert_id] = snapshot
        return snapshot

    def _all_orders(self) -> List[TradingOrder]:
        """This account's FULL TradingOrder set (incl. terminal), loaded once and cached.

        Kept ONLY for terminal-needing callers (``get_orders``/results/round-trip P&L) — it is
        NOT used in the per-bar fill path anymore (that goes through the O(active)
        ``_active_orders`` query). Because the fill engine mutates+persists the SEPARATE active
        instances, instances in THIS cache may be stale for orders that filled this run; callers
        that need current state must read fresh (see ``_active_orders``' instance note)."""
        if self._order_cache is None:
            self._order_cache = orders_where(account_id=self.id)
        return self._order_cache

    def _active_orders(self) -> List[TradingOrder]:
        """The working set: this account's ACTIVE-status orders, loaded by an ACTIVE-STATUS
        SQL query — O(active), independent of ``_all_orders`` (which materialises EVERY order
        ever created).

        This is what the per-bar fill loop iterates. A long churning run accumulates thousands
        of terminal (filled/cancelled) orders; the old design re-scanned ALL of them every bar
        (and reloaded the full set on each invalidation). Querying only the active statuses keeps
        the per-bar working set proportional to the (small) number of live orders, not the
        ever-growing total.

        INSTANCE NOTE (critical): these are SEPARATE instances from ``_all_orders`` — active-only.
        The fill engine mutates THESE instances in place and persists them. ``FILLED`` is NOT an
        active status, so once an order fills it drops OUT of this query's next reload; the full
        ``_all_orders`` cache may still hold a STALE pre-fill instance of it. Any per-bar caller
        that needs the CURRENT persisted state of a (possibly now-terminal) order must therefore
        read FRESH (``get_instance`` / a direct query) or via the active cache for active orders —
        never via a stale ``_all_orders`` instance. Orders that go terminal in place between
        invalidations stay referenced here but are excluded by the per-call status filter, so
        results are unchanged."""
        if self._active_order_cache is None:
            if self._active_set is None:
                self._active_set = frozenset(OrderStatus.get_active_statuses())
            self._active_order_cache = orders_where(
                account_id=self.id, statuses=OrderStatus.get_active_statuses())
        return self._active_order_cache

    def _orders_filtered(self, statuses=None, transaction_id=None) -> List[TradingOrder]:
        """This account's orders, filtered by status / transaction.

        Fast path (the per-bar fill engine): a status filter that's a SUBSET of the active
        statuses is served from the O(active) working set (``_active_orders``), so the loop
        never scans the thousands of terminal orders a long run accumulates. The active cache's
        objects are the SAME instances the fill engine mutates in place, so a fill/cancel/
        activation is immediately visible without a reload.

        Transaction-only filter (no statuses — ``_existing_legs`` / ``_cancel_oco_sibling``):
        read FRESH from the DB. Since the fill engine now persists its mutations on the SEPARATE
        active instances, the full ``_all_orders`` cache can hold STALE instances of orders that
        filled/cancelled this run; a fresh per-transaction query is needed so these callers see
        the current persisted leg statuses (and they only run on rare adjust/cancel/bracket
        events, so the query cost is negligible). A status filter that is NOT a subset of active
        (terminal-needing) likewise reads fresh."""
        if statuses is not None:
            sset = set(statuses)
            if self._active_set is None:
                self._active_set = frozenset(OrderStatus.get_active_statuses())
            if sset <= self._active_set:
                orders = [o for o in self._active_orders() if o.status in sset]
            else:
                # Terminal-needing: read fresh so persisted terminal state is reflected (the
                # cached full set may be stale). Rare path.
                rows = orders_where(account_id=self.id)
                orders = [o for o in rows if o.status in sset]
        else:
            # Transaction-only (no status filter): fresh read for current persisted state. Push
            # transaction_id into the filter so this loads ONLY the (few) legs of this transaction,
            # not every order ever created — keeps the rare adjust/cancel path O(legs).
            return orders_where(account_id=self.id, transaction_id=transaction_id)
        if transaction_id is not None:
            orders = [o for o in orders if o.transaction_id == transaction_id]
        return orders

    def get_order(self, order_id: str) -> Any:
        """Look up an order by broker_order_id, then by numeric PK as a fallback."""
        matches = orders_where(broker_order_id=str(order_id))
        if matches:
            return matches[0]
        if str(order_id).isdigit():
            from ba2_common.core import trade_store as _ts
            if _ts.inmem_trades_active():
                return _ts.store_get(TradingOrder, int(order_id))
            from sqlmodel import Session
            with Session(get_db().bind) as session:
                return session.get(TradingOrder, int(order_id))
        return None

    def symbols_exist(self, symbols: List[str]) -> Dict[str, bool]:
        """A symbol "exists" iff the backtest price store has bars for it."""
        return {s: self._price.has_symbol(s) for s in symbols}

    def _get_instrument_current_price_impl(self, symbol_or_symbols, price_type: str = "bid"):
        """The time machine: the as-of bar's close for the symbol(s).

        Single symbol -> float (raises if unavailable, per the live no-fallback rule).
        List -> {symbol: price-or-None}.
        """
        if getattr(self._price, "is_intraday", False):
            # INTRADAY clock: the price KNOWABLE at the decision (``AsOfPriceSource.decision_price``:
            # the close of the latest bar that has ENDED), the same price the experts decide on,
            # not the clock bar's own close (printed after the decision). Equity valuation reads
            # ``close_at`` / ``close_asof`` directly and is unaffected.
            now = self._price.now()
            if isinstance(symbol_or_symbols, (list, tuple, set)):
                return {s: self._price.decision_price(s, now) for s in symbol_or_symbols}
            px = self._price.decision_price(symbol_or_symbols, now)
            if px is None:
                self.intraday_counters["undecidable_price_reads"] += 1
                raise NoDecisionPrice(
                    f"No backtest price for {symbol_or_symbols} at {now}: no bar has ended in the "
                    f"current or the last finished session")
            return px
        if isinstance(symbol_or_symbols, (list, tuple, set)):
            return {s: self._price.close_at(s) for s in symbol_or_symbols}
        px = self._price.close_at(symbol_or_symbols)
        if px is None:
            raise NoDecisionPrice(
                f"No backtest price for {symbol_or_symbols} at {self._price.now()}"
            )
        return px

    def _is_washtrade_lock_candidate(self, trading_order) -> bool:
        """Wash-trade friction is a LIVE-broker rejection risk, deliberately NOT modeled here.

        The inherited check would mark an order WASHTRADE_LOCKED when an opposing order is
        working — but the sim has no TradeManager unlock loop, and the fill engine's
        active-status working set includes WASHTRADE_LOCKED anyway, so a "locked" order used
        to just fill regardless (a confusing half-state: live delays/holds, backtest fills).
        Disabling the check makes the divergence explicit and the order state consistent:
        the backtest behaves as live-after-unlock (the order executes).

        SHARED BOOK (multi-expert backtest, design 2026-12-10): ON, with live's rule -- one expert
        may sell a symbol while another has a buy working, so an order with TP/SL goes through as a
        complex order and one without is WASHTRADE_LOCKED; ``refresh_orders`` never fills a locked
        order and the engine re-submits it with the shared retry (``washtrade.retry_locked_order``).
        A single-expert run keeps the gate off, as above."""
        if not self.shared_by_experts:
            return False
        return super()._is_washtrade_lock_candidate(trading_order)

    def submit_order(self, trading_order, tp_price=None, sl_price=None, is_closing_order=False):
        """Submit an order through the inherited path, then drop the in-memory order cache.

        Every order (entry, exit, OCO/adjust leg) is created via this single entry point, so
        invalidating here keeps the cache correct for ANY caller — the engine AND direct/unit
        use — without each creation site having to know about the cache. The fill engine reads
        the fresh order on its next ``_orders_filtered`` call.
        """
        result = super().submit_order(
            trading_order, tp_price=tp_price, sl_price=sl_price, is_closing_order=is_closing_order
        )
        if self.shared_by_experts:
            # The SIMULATED creation time a wash-trade lock is aged from (live: 24 h from ``created_at``). The row's
            # own ``created_at`` is stamped with the WALL clock by the ORM, useless in a backtest; the first submit
            # is where AccountInterface.submit_order persists a new order, and a re-submit keeps the first time.
            oid = getattr(result, "id", None) or getattr(trading_order, "id", None)
            if oid is not None:
                self.__dict__.setdefault("_order_sim_created", {}).setdefault(oid, self._price.now())
        self.invalidate_order_cache()
        return result

    def order_sim_created_at(self, order) -> datetime:
        """The SIMULATED time ``order`` was first submitted on this SHARED book (its creation, in sim time).

        Raises when it was never submitted here: a WASHTRADE_LOCKED order can only come from ``submit_order``'s
        gate, so a lock without a creation time is a defect, never an age of 0 (which would disable the expiry)."""
        created = self.__dict__.get("_order_sim_created", {}).get(order.id)
        if created is None:
            raise RuntimeError(f"order {order.id} ({order.symbol}) has no simulated creation time: it was never "
                               f"submitted through this shared book's submit_order")
        return created

    def submit_option_order(self, *args, **kwargs):
        """Submit option order(s) through the inherited path, then drop the order cache.

        Option entries and closes persist new option TradingOrder rows here; invalidate so the
        fill engine's next read sees them (mirrors the equity ``submit_order`` override).
        """
        result = super().submit_option_order(*args, **kwargs)
        self.invalidate_order_cache()
        return result

    def refresh_positions(self) -> bool:
        """No-op: the ledger is local and always current. Returns True."""
        return True

    def refresh_orders(self) -> bool:
        """Per-bar fill engine (THE core of the simulator).

        Called by the engine once per simulated bar (after ``set_clock``). Steps:

          1. ACTIVATE dependent WAITING_TRIGGER legs whose parent reached its trigger
             status — they become ACCEPTED (live) so they can fill on later bars.
          2. EVALUATE every working order against the chosen bar and FILL it if triggered:
             MARKET -> next-bar open (±slippage); LIMIT -> only if the bar crosses the
             limit; STOP -> only if the bar crosses the stop (then fills at stop ±slippage).
          3. CANCEL the OCO sibling when one OCO/TP/SL leg fills (first-leg-wins close).

        TP/SL brackets of an OPEN transaction are tested in ``_apply_bracket_exits`` below. An
        entry that fills in THIS call is still WAITING here; the remainder of its fill bar
        (fill at the open -> the bar's high/low/close) is tested after the roll, in
        ``refresh_transactions`` (``_apply_fill_bar_brackets``), and later bars by the next calls.

        Step 0 is the OPTION DAY-ORDER sweep (``_expire_stale_option_limits``), which runs
        BEFORE the fill loop so an aged-out limit cannot trade on the bar it dies.

        Returns whether ANY order filled OR was terminalised this bar. The engine uses this to
        skip the transaction roll + bracket attach on no-change bars (both are no-ops there),
        which is the common case on a fine fill clock (5-minute) and a large share of per-bar
        runtime. A DAY-order expiry counts as a change: it terminalises an entry order with no
        fill, and the roll is what releases the parent WAITING Transaction.
        """
        as_of = self._price.now()
        # Step 0: the DAY-order sweep. Its return is the "book changed without a fill" half of
        # the signal below: an expiry terminalises an entry order, which is exactly the state
        # refresh_transactions needs to roll in order to release the parent WAITING Transaction
        # (the engine's dup gate reads it). OPT-B4 shipped the sweep but the engine still gated
        # the roll on fills only, so an expired entry left its WAITING transaction behind and
        # locked the symbol out of the rest of the run (F1, option-grid probe 2026-08-27).
        book_changed = self._expire_stale_option_limits(as_of)

        active = OrderStatus.get_active_statuses()
        # Working orders: entries (MARKET/LIMIT/STOP), plain exit sells, and option legs. TP/SL
        # brackets are NO LONGER order rows — they are checked directly in _apply_bracket_exits
        # below (lean simulator). SQL-filtered to active statuses so terminal orders aren't materialised.
        working = list(self._orders_filtered(statuses=active))
        if self.shared_by_experts:
            # A WASHTRADE_LOCKED order is UNSENT (not at the broker): it never fills; the engine re-submits it
            # (DailyBacktestEngine._retry_washtrade_locks). Only a shared book can hold one.
            working = [o for o in working if o.status != OrderStatus.WASHTRADE_LOCKED]
        # SL-before-TP: when a single bar's range spans BOTH the take-profit (limit) and the
        # stop-loss (stop) leg of an OCO pair, the intrabar order is ambiguous — fill the STOP
        # FIRST so the conservative worst-case (stop-loss) wins and cancels the TP sibling. A
        # stable sort puts every stop-bearing leg ahead of the pure-limit (TP) legs.
        working.sort(key=lambda o: 0 if getattr(o, "stop_price", None) else 1)
        filled = False  # whether ANY order filled this bar; the engine gates the transaction
        #                 roll + bracket attach on this (both are no-ops with no fill).
        for o in working:
            if self._is_single_leg_option(o):
                # OPTION single-leg (or option child carrying a contract): fill off the
                # cached premium bar, NOT the equity branch (whose bar is the underlying's).
                fill_px = self._option_fill_price(o, as_of)
                if fill_px is None:
                    continue
                # CASH-SECURED guard for a lone LONG (debit) option entry: cap the contract count
                # to what current cash affords at the ACTUAL fill premium so a debit buy can never
                # drive cash below zero (the debit analog of the margin-call liquidation). A
                # sell-to-open (credit) leg receives cash and is left to the margin path.
                if not self._cap_single_leg_option_entry(o, fill_px):
                    continue  # unaffordable at >=1 contract -> entry did not open
                self._apply_option_fill(o, fill_px, as_of)
                filled = True
                continue
            if getattr(o, "asset_class", None) == AssetClass.OPTION:
                # Option PARENT with no contract_symbol -> multi-leg (spread/straddle):
                # fill ALL legs all-or-none off their own premium bars on this bar.
                self._fill_multi_leg_parent(o, as_of)
                if o.status == OrderStatus.FILLED:  # all-or-none parent filled this bar
                    filled = True
                continue
            # Cheap PLAIN-FLOAT pre-check: most bars cross NO threshold, so skip the heavier
            # ORM ``_evaluate_fill`` unless THIS bar's range could actually trigger the order.
            # Uses the SAME fill bar ``_evaluate_fill`` would (``_bar_for_fill``); a None bar
            # means no fill (identical to ``_evaluate_fill`` returning None). The gate mirrors
            # ``_evaluate_fill``'s comparisons exactly, so it lets through precisely the orders
            # the full path would fill — the real fill decision stays in ``_evaluate_fill``.
            bar = self._bar_for_fill(o, as_of)
            if bar is None:
                continue
            if self._refuse_cross_session_market_entry(o, as_of):
                filled = True   # the order was terminalised: the engine must roll the transaction
                continue
            trig_hi, trig_lo = self._trigger_thresholds(o)
            if not (bar["high"] >= trig_hi or bar["low"] <= trig_lo):
                continue
            fill_px = self._evaluate_fill(o, as_of)
            if fill_px is None:
                continue
            self._apply_fill(o, fill_px, as_of)
            filled = True

        # LEAN bracket exits: check each OPEN transaction's take_profit/stop_loss directly against
        # this bar and synthesize the closing order when crossed (replaces WAITING_TRIGGER/OCO legs).
        if self._apply_bracket_exits(as_of):
            filled = True
        # An option DAY-order expiry changed the book WITHOUT a fill — the engine must still roll
        # transactions (see the Step 0 note above), so report it as a book change too.
        # A market-type entry the fill screen refused is terminalised inside the loop above.
        return filled or book_changed or self.__dict__.pop("_fill_book_changed", False)

    def _refuse_cross_session_market_entry(self, order, as_of) -> bool:
        """INTRADAY clock: a MARKET order that OPENS an equity position fills at the open of the
        next bar after the decision. For a thin symbol that bar can be in a LATER session (a
        decision on Tuesday from Monday's last print would fill at Friday's open, stamped Tuesday,
        with its TP/SL then tested on bars before the fill). A broker's DAY order dies at the close;
        so this terminalises such an entry (EXPIRED, counted in
        ``intraday_counters["entries_refused_next_bar_other_session"]``) instead of filling it.
        Closing orders are never refused. Returns True when the order was terminalised."""
        if not getattr(self._price, "is_intraday", False):
            return False
        if order.order_type != OrderType.MARKET or getattr(order, "asset_class", None) == AssetClass.OPTION:
            return False
        nxt = self._price.next_bar_date(order.symbol, as_of)
        if nxt is None or nxt.date() == as_of.date():
            return False
        pos = self._positions.get(order.symbol)
        sign = 1 if order.side == OrderDirection.BUY else -1
        if pos is not None and pos.qty != 0 and (pos.qty > 0) != (sign > 0):
            return False                    # reduces an existing position: a closing order
        order.status = OrderStatus.EXPIRED
        order.comment = (f"{(order.comment or '')} | day order expired: next bar {nxt} is not in the "
                         f"decision's session").strip(" |")
        update_instance(order)
        self.invalidate_order_cache()
        self.intraday_counters["entries_refused_next_bar_other_session"] += 1
        logger.warning("[backtest] equity market entry EXPIRED: %s %s decided %s, its next bar is %s "
                       "(another session)", order.side, order.symbol, as_of, nxt)
        return True

    def _expire_stale_option_limits(self, as_of) -> bool:
        """TIME-IN-FORCE DAY for option LIMIT orders (OPT-B4).

        Live forces ``TimeInForce.DAY`` on every option order (``AlpacaAccount``), and all 17
        option entry builders submit ``order_type="limit"``. The simulator had no TIF and no
        age handling at all, so a limit the premium never crossed stayed working for the whole
        life of the contract: it kept its ``option_reserve`` charged against buying power, it
        held its parent Transaction WAITING — which locks the symbol out of the rest of the run
        via the engine's dup gate — and it could still fill weeks later at a price the strategy
        quoted on a different bar. That let the GA quote aggressively and never pay for the
        misses, which changes WHICH TRADES EXIST.

        An option limit therefore gets exactly the session it was placed in. ``refresh_orders``
        runs after the bar's analysis pass, so the order placed on bar N is attempted within
        that same call; the first pass on a LATER calendar date terminalises it as EXPIRED. The
        sweep runs BEFORE the fill loop so an aged-out order cannot trade on the bar it dies.
        Multiple passes on one intraday date leave it alone — the boundary is the DATE, not the
        call.

        SCOPE, deliberately narrow:
          * MARKET option orders are NOT aged out. One that did not fill here did not meet a
            market refusal, it met a MISSING PREMIUM BAR; terminalising it would turn a data
            gap into a cancelled trade — a different, invented fact.
          * EQUITY orders are untouched. This is the option TIF, not a global one.
          * An option order whose submission bar is UNKNOWN (no ``_option_order_day`` entry —
            no current path produces one, since every option order is staged through
            ``_submit_option_order_impl``) is left working. An unknown age must not be read as
            an old one.

        A partially filled row keeps its ``filled_qty``: the contracts that traded are real, and
        ``reserved_option_buying_power_detail`` pro-rates a terminal row to exactly that part.

        Returns True when ANY order was terminalised — the caller (``refresh_orders``) folds
        that into its "the book changed" signal, because an EXPIRED entry order is exactly the
        state ``refresh_transactions``' WAITING->CLOSED arm reads to release the parent
        Transaction. Without the roll the dup gate keeps the symbol locked for the whole run.
        """
        if not self._option_order_day:
            return False
        today = as_of.date() if hasattr(as_of, "date") else as_of
        day_limits = (OrderType.BUY_LIMIT, OrderType.SELL_LIMIT)
        expired_any = False
        for o in self._orders_filtered(statuses=OrderStatus.get_active_statuses()):
            if getattr(o, "asset_class", None) != AssetClass.OPTION:
                continue
            if o.order_type not in day_limits:
                # A MARKET option order is never aged -- EXCEPT once its underlying has split
                # since it was decided (Task 1a review): its OCC string now names a different
                # (or no) contract and ``_option_fill_price`` refuses it for good, so left
                # working it would stay open (and reserve buying power) forever. A broker
                # cancels it; so does this.
                if self._market_order_across_split(o, today):
                    o.status = OrderStatus.CANCELED
                    o.comment = (f"{(o.comment or '')} | canceled: {o.underlying_symbol} split "
                                 f"since the order was decided").strip(" |")
                    update_instance(o)
                    self._option_order_day.pop(o.id, None)
                    expired_any = True
                continue
            placed = self._option_order_day.get(o.id)
            if placed is None or placed >= today:
                continue
            o.status = OrderStatus.EXPIRED
            o.comment = f"{(o.comment or '')} | day order expired {placed}".strip(" |")
            update_instance(o)
            self._option_order_day.pop(o.id, None)
            expired_any = True
            logger.warning(
                "[backtest] option DAY order expired unfilled: %s %s limit %s placed %s, "
                "now %s (live forces TimeInForce.DAY).",
                getattr(o, "side", None),
                getattr(o, "contract_symbol", None) or getattr(o, "option_strategy", None),
                getattr(o, "limit_price", None), placed, today,
            )
        if expired_any:
            self.invalidate_order_cache()
            self._bump_option_memo()
        return expired_any

    def _market_order_across_split(self, order, today) -> bool:
        """A working option order whose underlying's share basis on ``today`` differs from
        the one on the day it was staged (see ``_expire_stale_option_limits``)."""
        if self._split_basis is None:
            return False
        placed = self._option_order_day.get(order.id)
        underlying = getattr(order, "underlying_symbol", None)
        if placed is None or placed >= today or not underlying:
            return False
        if self._as_traded_factor(underlying, placed) == self._as_traded_factor(underlying, today):
            return False
        logger.warning(
            "[backtest] option MARKET order CANCELED: %s %s decided %s; %s split before %s, "
            "so its OCC string no longer names the contract it was decided on.",
            getattr(order, "side", None), getattr(order, "contract_symbol", None), placed,
            underlying, today)
        return True

    def _is_single_leg_option(self, order) -> bool:
        """True for an OPTION order that fills *independently* against a premium bar.

        That is a single-leg parent carrying a ``contract_symbol`` and NO ``parent_order_id``.
        Excluded:
          * a multi-leg PARENT (``asset_class == OPTION`` but NO ``contract_symbol``); its
            legs fill all-or-none via ``_fill_multi_leg_parent``.
          * a multi-leg CHILD leg (carries ``contract_symbol`` AND ``parent_order_id``); a
            child must fill ONLY through its parent's all-or-none path — never on its own —
            so it is excluded here to avoid double-filling.
        """
        return (
            getattr(order, "asset_class", None) == AssetClass.OPTION
            and bool(getattr(order, "contract_symbol", None))
            and getattr(order, "parent_order_id", None) is None
        )

    def _option_fill_day(self, order, as_of) -> Optional[date]:
        """The calendar day an option order's premium is read on, per ``fill_model``: the
        current bar's date for ``same_bar_close``, else the underlying's NEXT trading day
        (None when there is none). The trading calendar is the UNDERLYING's, not the
        contract's: a multi-leg CHILD's ``symbol`` is its OCC contract (which has no underlying
        bars). Shared by the fill price and the lot's basis day, so the two cannot disagree."""
        if self._cfg["fill_model"] == "same_bar_close":
            return as_of.date() if hasattr(as_of, "date") else as_of
        calendar_symbol = getattr(order, "underlying_symbol", None) or order.symbol
        fill_day = self._price.next_bar_date(calendar_symbol, as_of)
        if fill_day is None:
            return None
        if hasattr(fill_day, "date"):
            fill_day = fill_day.date()
        return fill_day

    def _order_decision_day(self, order, as_of) -> date:
        """The simulated day the order was DECIDED (staged) on -- ``_option_order_day`` -- or
        the current bar's date for an order with no recorded staging day."""
        placed = self._option_order_day.get(getattr(order, "id", None))
        if placed is not None:
            return placed
        return as_of.date() if hasattr(as_of, "date") else as_of

    def _split_between_decision_and_fill(self, order, as_of, fill_day) -> bool:
        """True (and the fill must be REFUSED) when the order's underlying split between the
        day the order was decided and its fill day.

        The order names an OCC string chosen in the DECISION day's share basis. On and after
        the ex-date that string is either absent or REUSED by a different contract (Task 0:
        AAPL201016P00250000 0.49 on 08-28, 120.40 on 08-31), so a fill there is a different
        trade -- a BUY decided 2020-08-28 under next_bar_open filled on 08-31 at the reused
        contract's 300.5, and a limit does not protect because the reused bar clears it. A
        broker cancels open orders on adjusted contracts, so refusing is parity-safe: a DAY
        limit then expires through ``_expire_stale_option_limits``, and a MARKET order (which
        that sweep otherwise never ages) is cancelled there for the same reason."""
        underlying = getattr(order, "underlying_symbol", None)
        if not underlying:
            return False
        decided = self._order_decision_day(order, as_of)
        k_decided = self._as_traded_factor(underlying, decided)
        k_fill = self._as_traded_factor(underlying, fill_day)
        if k_decided == k_fill:
            return False
        key = getattr(order, "id", None)
        if key not in self._split_refused_orders:
            self._split_refused_orders.add(key)
            logger.warning(
                "[backtest] option fill REFUSED: %s %s was decided on %s (share basis x%g) but "
                "would fill on %s (basis x%g) -- %s split %g:1 between them, so the OCC string "
                "now names a different (or no) contract. Brokers cancel open orders on "
                "adjusted contracts; the order does not fill and is left to expire.",
                getattr(order, "side", None), order.contract_symbol, decided, k_decided,
                fill_day, k_fill, underlying, k_decided / k_fill)
        return True

    def _option_fill_price(self, order, as_of, _force_fallback: Optional[str] = None) -> Optional[float]:
        """Premium per share for an option order on its fill bar, per ``fill_model``.

        The fill BAR is chosen exactly like the equity branch (``_bar_for_fill``): the
        underlying's trading calendar picks the day — ``same_bar_close`` uses the current
        bar's date; ``next_bar_open`` (default) uses the next trading day strictly after the
        current bar. The premium is then read for that day from the as-of options cache.
        Returns None when no provider, no fill day, no premium bar, no usable price, or a
        LIMIT whose price the bar never crosses (the order stays pending, exactly like the
        equity branch's non-crossing limit).

        LIMIT handling mirrors the equity path: the premium bar yields ONE reference price
        (open/close per ``fill_model``), which is a MID — so the order first CROSSES the
        modeled bid-ask spread (``_option_cross``: a buy lifts the ask ``px + half``, a sell
        hits the bid ``px - half``) and the limit is re-tested against THAT price — a
        BUY_LIMIT fills only when ``px + half <= limit``, a SELL_LIMIT only when
        ``px - half >= limit``. An order that no longer clears once the spread is crossed
        does NOT fill; it stays pending and retries the next bar. The fill is at the crossed
        price, which is by construction no worse than the limit (never worse, and no
        execution ``slippage_bps`` on a limit fill — see ``_option_cross``). A LIMIT-typed
        leg carrying NO ``limit_price`` (a multi-leg child — the PARENT holds the combo's
        net limit) falls through to the market-style fill.

        NO-ARBITRAGE guard: a resolved premium is validated against the underlying's own bar
        on the fill day (``_arb_fill_reject_reason``); a junk indicative print is rejected
        like a non-crossing limit — the order stays pending and retries the next bar (a
        multi-leg parent fills NOTHING this bar, per its all-or-none semantics).

        LIQUIDITY guard: the fill bar must also be able to ABSORB the order's size —
        required contracts (a multi-leg child leg already carries parent structures x leg
        ratio_qty, so ``order.quantity`` is the required contracts for both shapes) may not
        exceed ``_OPTION_FILL_MAX_VOLUME_PARTICIPATION`` of the bar's traded volume
        (``_volume_cap_reject_reason``). Rejected the same no-fill idiom as the arb guard:
        the order stays pending and retries the next bar, a multi-leg parent fills NOTHING
        this bar, and expiry settlement remains the backstop for exits.
        """
        if self._options is None:
            return None
        same_bar = self._cfg["fill_model"] == "same_bar_close"
        fill_day = self._option_fill_day(order, as_of)
        if fill_day is None:
            return None
        if self._split_basis is not None and self._split_between_decision_and_fill(
                order, as_of, fill_day):
            return None
        # A HELD lot's contract fills only on a bar in the lot's own share basis: after a split
        # a bar under the same OCC string is another contract reusing it (Task 1a), so a close
        # or an add does not fill -- the lot rides to expiry settlement in its own basis.
        bar = self._option_bar(order.contract_symbol, fill_day)
        if not bar:
            return None
        px = bar.get("close") if same_bar else bar.get("open")
        if px is None:
            return None
        px = float(px)
        # The DECISION bar the spread is read from (calibrated model only -- the legacy model
        # reads nothing extra, so a legacy run makes exactly the provider calls it always did).
        # Under same_bar_close the decision bar IS the fill bar (its closing quote is causal).
        as_of_bar = None
        if self._spread_model != _osm.LEGACY_PCT_MODEL:
            if same_bar:
                as_of_bar = bar
            else:
                as_of_day = as_of.date() if hasattr(as_of, "date") else as_of
                as_of_bar = self._option_bar(order.contract_symbol, as_of_day)
        # ISOLATED OFF-MARKET OPEN: the open is the one print a daily bar cannot timestamp, and
        # a thin contract opens on a stale or garbage trade. Screened against the contract's
        # own session evidence; a rejected print is repriced through the mark chain's BS stage
        # or the order is refused -- never filled at it (``_screen_open_print``).
        if not same_bar:
            screened = self._screen_open_print(order, px, fill_day, bar, as_of_bar, as_of,
                                               force_fallback=_force_fallback)
            if screened is None:
                self._expire_refused_market_entry(order)
                return None
            px = screened
        limit = getattr(order, "limit_price", None)
        ot = order.order_type
        if limit is not None and ot == OrderType.BUY_LIMIT:
            # CROSS FIRST, THEN RE-TEST. ``px`` is the bar's single reference premium (a
            # mid); a buy actually lifts the ASK. Testing the limit against the raw ``px``
            # let every single-leg option order — and they ALL carry a limit_price, unlike
            # multi-leg children — fill without paying the spread on either end.
            fill_px = self._option_cross(px, True, bar, as_of_bar)
            if fill_px > float(limit):
                return None
        elif limit is not None and ot == OrderType.SELL_LIMIT:
            fill_px = self._option_cross(px, False, bar, as_of_bar)   # a sell hits the BID
            if fill_px < float(limit):
                return None
        else:
            # Option-specific cost model (percent of premium), NOT the equity _slip. Multi-leg
            # combo CHILDREN are LIMIT-typed but carry no limit_price (the parent holds the net
            # limit), so they fall through to here — meaning iron condors / strangles / spreads
            # DO get charged the spread on every leg, which is the point.
            fill_px = self._option_slip(px, order.side == OrderDirection.BUY, bar, as_of_bar)
        reason = self._arb_fill_reject_reason(order, fill_px, fill_day, same_bar, bar)
        if reason is not None:
            self.rejected_arb_fills += 1
            logger.warning(
                "[backtest] arb-inconsistent option fill REJECTED: %s %s @ premium %.4f — "
                "%s. The order stays pending and retries the next bar (rejections so far: "
                "%d).",
                getattr(order, "side", None), order.contract_symbol, fill_px, reason,
                self.rejected_arb_fills,
            )
            return None
        # WHICH BAR'S VOLUME caps the fill. Default: the FILL bar's (the documented look-ahead
        # in _volume_cap_reject_reason's TODO, left as is so every existing run reproduces).
        # Under ``option_size_within_fill_volume`` (approved 2026-09-25): the DECISION bar's --
        # the bar the engine is on, the one ``option_order_quantity_limit`` sized the order
        # against -- so the order-time cap is exact under next_bar_open too and the fill-day
        # volume is never read. Under same_bar_close the two bars are the same bar.
        volume_bar = bar
        if self._cfg.get("option_size_within_fill_volume", False) and not same_bar:
            volume_bar = as_of_bar
            if volume_bar is None:           # the legacy spread model did not fetch it above
                as_of_day = as_of.date() if hasattr(as_of, "date") else as_of
                volume_bar = self._option_bar(order.contract_symbol, as_of_day)
            volume_bar = volume_bar or {}    # no decision bar: volume 0, nothing fills
        reason = self._volume_cap_reject_reason(order, volume_bar)
        if reason is not None:
            self.rejected_illiquid_fills += 1
            logger.warning(
                "[backtest] illiquid option fill REJECTED: %s %s qty %s — %s. The order "
                "stays pending and retries the next bar (rejections so far: %d).",
                getattr(order, "side", None), order.contract_symbol,
                getattr(order, "quantity", None), reason, self.rejected_illiquid_fills,
            )
            return None
        if self._spread_model != _osm.LEGACY_PCT_MODEL:
            self._spread_sources[_osm.as_of_half_spread(as_of_bar, px)[1]] += 1
        return fill_px

    @property
    def _spread_model(self) -> str:
        """The resolved option spread model (lazy: an equity-only account never asks)."""
        if self._spread_model_cache is None:
            self._spread_model_cache = self._resolve_spread_model(self._cfg)
        return self._spread_model_cache

    @staticmethod
    def _resolve_spread_model(settings: Dict[str, Any]) -> str:
        """The run's option spread model, from ``settings``. NO SILENT ZERO SPREAD.

        Every refusal is a ``SpreadModelConfigError`` (a ValueError): the run config is
        wrong, so every GA trial refuses identically and the optimizer aborts on it.

        * ``option_spread_model`` PRESENT:
            - the calibrated model (``SPREAD_MODEL_VERSION``): the legacy knobs must be absent
              (None) -- a percent the run would silently ignore is refused, not dropped;
            - ``legacy-pct``: BOTH legacy knobs must be present; 0.0 is allowed here and only
              here, because this is the explicit way to ask for a zero-spread run
              (``--option-spread-model legacy-pct --option-spread-pct 0 ...``);
            - anything else is refused.
        * ``option_spread_model`` ABSENT (a run config stored before plan Part F): legacy, but
          ONLY when both knobs are present and non-zero (the launcher stored 5.0/0.02) -- that
          reproduces the stored run's fills exactly. No knobs, one knob, or a 0.0 knob is
          refused: none of those can be told apart from a key dropped on the way, which would
          price every option fill at zero spread.
        """
        pct = settings.get("option_spread_pct")
        tick = settings.get("option_spread_min_tick")
        model = settings.get("option_spread_model")
        if model is not None:
            if model == _osm.LEGACY_PCT_MODEL:
                if pct is None or tick is None:
                    raise SpreadModelConfigError(
                        "option_spread_model='legacy-pct' needs BOTH option_spread_pct and "
                        f"option_spread_min_tick (got {pct!r} / {tick!r}).")
                return model
            if model in _osm.SPREAD_MODELS:
                if pct is not None or tick is not None:
                    raise SpreadModelConfigError(
                        f"option_spread_model={model!r} ignores the legacy "
                        f"option_spread_pct/option_spread_min_tick, but they are set "
                        f"({pct!r} / {tick!r}). Drop them, or select 'legacy-pct' explicitly.")
                return model
            raise SpreadModelConfigError(
                f"option_spread_model={model!r} is not a known spread model; expected one of "
                f"{_osm.SPREAD_MODELS}")
        if pct is None or tick is None or float(pct) == 0.0 or float(tick) == 0.0:
            raise SpreadModelConfigError(
                "an OPTIONS run must state its spread model: option_spread_model is absent and "
                f"the legacy knobs (option_spread_pct={pct!r}, option_spread_min_tick={tick!r}) "
                "do not identify a stored pre-Part-F run. Set option_spread_model (the launcher "
                f"default is {_osm.SPREAD_MODEL_VERSION!r}); a zero-spread run must say "
                "option_spread_model='legacy-pct' with the knobs at 0 explicitly.")
        return _osm.LEGACY_PCT_MODEL

    def _option_half_spread(self, premium: float, bar: dict,
                            as_of_bar: Optional[dict] = None) -> float:
        """Half the bid-ask spread one option fill pays, in premium dollars per share (>= 0).

        TWO MODELS, chosen per run (``option_spread_model``):

        * the CALIBRATED model (``ba2_common.core.option_spread_model``, plan Part F): the
          DECISION bar's real quote ``(ask - bid) / 2`` when ``as_of_bar`` carries a valid one,
          else the fitted power law on the as-of close and volume. ``bar`` (the FILL bar) is
          NOT READ AT ALL on this path -- neither its quote nor its volume -- which is what
          makes the charge causal. ``as_of_bar`` None (the contract has no bar on the decision
          day) models ``premium`` as a thin contract.
        * the LEGACY model (``legacy-pct``: explicit ``--option-spread-pct`` /
          ``--option-spread-min-tick``, or a pre-Part-F config): see the _OPTION_SPREAD_*
          block. It reads the FILL bar's volume for its thin-doubling and ignores
          ``as_of_bar``; returns 0.0 when ``option_spread_pct`` is unset/0 and
          ``option_spread_min_tick`` is 0 -- the exact no-op reproducing pre-2026-07-25 fills.
        """
        if self._spread_model != _osm.LEGACY_PCT_MODEL:
            return _osm.as_of_half_spread(as_of_bar, premium)[0]
        pct = float(self._cfg.get("option_spread_pct", 0.0) or 0.0)
        min_tick = float(self._cfg.get("option_spread_min_tick", 0.0) or 0.0)
        if pct <= 0 and min_tick <= 0:
            return 0.0
        full = max(min_tick, abs(premium) * pct / 100.0)
        volume = bar.get("volume")
        # Unknown volume is treated as THIN, not liquid: the participation cap already treats a
        # missing volume as 0, so assuming a tight quote here would contradict it.
        if volume is None or float(volume) < _OPTION_SPREAD_LIQUID_VOLUME:
            full *= _OPTION_SPREAD_THIN_MULT
        return full / 2.0

    def option_spread_record(self) -> Dict[str, Any]:
        """The run-results record of how option fills were priced: the model, and (calibrated
        model only) how many fills were charged the as-of real quote vs the fallback."""
        return {"option_spread_model": self._spread_model,
                "option_spread_fill_sources": dict(self._spread_sources)}

    def _option_cross(self, px: float, side_is_buy: bool, bar: dict,
                      as_of_bar: Optional[dict] = None) -> float:
        """Premium after CROSSING the modeled bid-ask spread — the LIMIT-fill cost.

        A buy lifts the ask (``px + half``), a sell hits the bid (``px - half``). This is
        ``_option_slip`` without ``slippage_bps``, and the split is deliberate and matches
        the equity path: generic execution slippage is a MARKET/STOP cost (``_slip``), while
        a LIMIT's realistic cost is having to cross the quote to trade at all (equity
        expresses the same thing by widening the limit's trigger threshold,
        ``_limit_trigger_price``). Options cross the price instead of widening a threshold
        because an option "bar" contributes ONE reference premium, not a [low, high] range
        the threshold could be tested against.

        Floored at zero on the sell side for the same reason as ``_option_slip``: a modeled
        spread wider than the premium must not pay the account to sell.
        """
        half = self._option_half_spread(px, bar, as_of_bar)
        return px + half if side_is_buy else max(0.0, px - half)

    def option_modelled_half_spread(self, contract_symbol: str) -> Optional[float]:
        """Half the modeled spread for ``contract_symbol`` on the CURRENT (as-of) bar, or None.

        THE ENTRY-QUOTE SEAM (F3). ``_OptionEntryAction`` duck-types this off the account to
        size its ``entry_cross`` concession (see ``ba2_common.core.option_entry_quote``): the
        entry may quote away from the mid by a fraction of the SAME spread the fill will
        charge, instead of quoting the analysis mid and then being asked to earn the whole
        spread back overnight. Public, unlike its ``_option_half_spread`` delegate, precisely
        because a caller outside this class is meant to read it — and it is the ONLY such
        caller, which is why no live account has it (a live account has real quotes; its
        builders already quote at the real touch, so live concedes nothing extra).

        AS-OF, NOT FILL-DAY, and that is the hermetic point: this answers with the bar the
        action can already see (the one it selected the contract from), never the bar the
        order will fill on; a quote set from the fill day's spread would be look-ahead.

        WHAT IT RETURNS is exactly the half spread ``_option_fill_price`` will charge when it
        prices the fill from this same as-of bar: under the calibrated model the bar's valid
        NBBO half-spread (even on a quote-only row with no close), else the fallback on its
        close and volume; under ``legacy-pct`` the percent-of-premium formula on its close (whose
        thin-widening then reads the FILL bar at fill time, so the two can differ there -- a
        known property of the legacy model only). A limit that does not fill and retries is
        re-priced from ITS new as-of bar, so the concession and a later fill can differ by a
        day's quote.

        None when there is no options provider, no as-of bar for the contract, or neither a
        valid quote (calibrated model) nor a close on it -- the caller then leaves the quote
        exactly as the builder priced it.
        """
        if self._options is None:
            return None
        bar = self._option_bar(contract_symbol)
        if not bar:
            return None
        if self._spread_model != _osm.LEGACY_PCT_MODEL:
            # The calibrated model answers from this SAME as-of bar the fill will read: its
            # real quote when valid (even on a quote-only row with no close), else the fallback
            # on its close -- exactly ``_option_half_spread(..., as_of_bar=bar)`` at fill time.
            q = _osm.quoted_half_spread(bar.get("bid"), bar.get("ask"))
            if q is not None:
                return q
        px = bar.get("close")
        if px is None:
            return None
        return self._option_half_spread(float(px), bar, bar)

    def _option_slip(self, px: float, side_is_buy: bool, bar: dict,
                     as_of_bar: Optional[dict] = None) -> float:
        """Option fill price after execution slippage + the modeled half bid-ask spread.

        Deliberately NOT ``_slip``: that adds the equity ``spread_bps`` (bps of price), whose
        shape is wrong for a premium and which would double-count against the option model
        here. ``slippage_bps`` (generic execution slippage) still applies to both asset
        classes. Never returns a negative premium — a spread wider than the premium itself
        would otherwise flip the sign on a deep-OTM contract, and the floor keeps a sell
        credit at worst zero rather than paying the account to sell.
        """
        bps = float(self._cfg["slippage_bps"]) / 10_000.0
        half = self._option_half_spread(px, bar, as_of_bar)
        return px * (1.0 + bps) + half if side_is_buy else max(0.0, px * (1.0 - bps) - half)

    def _volume_cap_reject_reason(self, order, bar: dict) -> Optional[str]:
        """Why a candidate option fill exceeds the fill bar's liquidity, else None.

        A fill is only plausible if the bar's traded volume could have absorbed the
        order: the required contracts must be at most
        ``_OPTION_FILL_MAX_VOLUME_PARTICIPATION`` of the bar's volume. The required
        contracts are simply ``abs(order.quantity)`` — for a single-leg order that IS
        the order quantity, and a multi-leg CHILD leg is created with quantity =
        parent structures x leg ratio_qty (OptionsAccountInterface.submit_option_order),
        so the same read covers both. ``_fill_multi_leg_parent`` prices every leg
        through here, so one illiquid leg already blocks the whole all-or-none combo
        (no partial fills). A missing/zero bar volume is treated as 0 — nothing fills
        that bar (conservative; the order retries the next bar and expiry settlement
        remains the backstop for exits, so a position cannot be stranded forever).
        Applies to entries AND non-expiry exits alike.
        """
        # TODO(plan 2026-09-22 bt-live-option-parity, Part F follow-ups): this cap reads the
        # FILL day's full-session volume -- the same small look-ahead Part F removed from the
        # spread charge. Left as is on purpose (behaviour unchanged); the causal alternative is
        # the decision bar's volume, and switching moves which fills happen, so it needs its
        # own measured change and re-pin.
        required = abs(float(order.quantity or 0.0))
        if required <= 0:
            return None
        volume = bar.get("volume")
        volume = float(volume) if volume is not None else 0.0
        capacity = _option_fill_capacity(volume)
        if required > capacity:
            return (
                f"order requires {required:g} contracts but bar volume {volume:g} allows "
                f"at most {capacity:g} "
                f"({_OPTION_FILL_MAX_VOLUME_PARTICIPATION:.0%} participation cap)"
            )
        return None

    def _count_fill_print(self, kind: str, order, fill_day, example: str) -> bool:
        """Record one screened fill print (``kind``: ``replaced`` / ``refused`` /
        ``unverified``), once per (order, fill day): an order that retries on the same bar
        must not count twice. Returns True when this was the first sight. NEVER SILENT: the
        counters are published in the results, the first three examples are kept, and a
        rejection is warned."""
        seen = self.__dict__.setdefault("_fill_print_seen", set())
        key = (kind, getattr(order, "id", None) or getattr(order, "contract_symbol", None),
               fill_day)
        if key in seen:
            return False
        seen.add(key)
        c = self._integrity()
        c[f"option_fill_prints_{kind}"] += 1
        if kind == "replaced" and getattr(order, "id", None) is not None:
            self.__dict__.setdefault("_replaced_print_days", {})[order.id] = fill_day
        if kind != "unverified":
            c["option_fill_prints_rejected"] += 1
            logger.warning("[backtest] option fill print %s: %s", kind.upper(), example)
            if len(c["option_fill_print_examples"]) < 3:
                c["option_fill_print_examples"].append(f"{kind}: {example}")
        return True

    def _screen_open_print(self, order, px: float, fill_day, bar: dict, as_of_bar,
                           as_of, force_fallback: Optional[str] = None) -> Optional[float]:
        """The premium an option fill may be priced from, given its OPEN print ``px``.

        ``px`` when it is consistent with the contract's own session evidence; a replacement
        when it is not; None -- REFUSE, the order does not fill -- when an OPENING order has no
        defensible replacement. A CLOSING order is never refused here (see below).

        WHY. A daily bar has no timestamp on its open, and a thin contract's open is routinely
        an isolated trade far from where the contract then traded (LRCX 2022-10-12: the 370 call
        "opened" at 5.06 inside a 5.06-13.35 session while the 385 opened at 9.87, so the bull
        call spread filled at a NEGATIVE debit of 4.43; CSCO 2023-12-01: a 50 call opened at 0.10
        against a prior bid of 0.43 and a session high of 0.44). The fill model prices every leg
        at its OWN open, so one such print is a free option.

        THE TEST (see ``_FILL_PRINT_REL_TOL`` for the measurement). Two references, both the
        contract repriced with Black-Scholes at the UNDERLYING'S OPEN on the fill day: one at the
        iv the fill day's own CLOSE implies (``bar['iv']``), one at the DECISION bar's iv
        (``as_of_bar['iv']``). A real open sits between them or near them -- the iv drifted across
        the session -- while an isolated print sits outside both. The print is rejected when it
        lies further than ``max(REL x reference, ABS)`` outside their interval.

        THE CLOSE-IMPLIED IV IS EVIDENCE FOR THAT DECISION ONLY. It never feeds a price: the
        replacement below is built from the DECISION bar's iv alone, which is known before the
        session opens (a fill priced from the session's own close would be look-ahead).

        THE REPLACEMENT is the decision-bar-iv reference (``_bs_premium_clamped``, the mark
        chain's BS stage), made CONSERVATIVE against the contract's own session range: a BUY
        never fills below the session's low, a SELL never above its high (``_adverse_clamp``). An
        OPENING order whose session has no usable [low, high], or that has no trusted decision-bar
        iv, is refused (a market-type one is expired like a DAY order, once).

        A CLOSING ORDER IS NEVER STUCK. With no trusted decision-bar iv it falls back through the
        mark chain's next stage, INTRINSIC at the underlying's open (and takes the BS price
        unclamped when the session range is unusable); counted ``option_close_prints_fallback``.
        ``force_fallback`` ('bs' | 'intrinsic') is the closing-STRUCTURE path
        (``_reprice_closing_legs``): the print is not judged, the leg is priced from that stage.

        NOT JUDGED (counted ``unverified``, print accepted): no reference could be built at all.
        Not applied under ``same_bar_close`` (the caller): the print IS the session's close.
        """
        strike = getattr(order, "strike", None)
        if strike is None:
            strike = bar.get("strike")
        right = getattr(order, "option_type", None)
        if right is None:
            raw = bar.get("option_type")
            right = (OptionRight.CALL if str(raw).lower() == "call" else
                     OptionRight.PUT if str(raw).lower() == "put" else None)
        expiry = getattr(order, "expiry", None)
        if expiry is None and bar.get("expiry"):
            expiry = date.fromisoformat(str(bar["expiry"])[:10])
        contract = getattr(order, "contract_symbol", None)
        closing = "close" in str(getattr(order, "position_intent", None) or "").lower()
        is_buy = getattr(order, "side", None) == OrderDirection.BUY
        label = (f"{fill_day} {getattr(order, 'side', None)} {contract}: open {px:.2f}")
        underlying = getattr(order, "underlying_symbol", None) or order.symbol
        spot_bar = self._price.bar_at(underlying, fill_day)
        rate_source = self.options_risk_free_rate_source()
        if (strike is None or right is None or expiry is None or spot_bar is None
                or rate_source is None):
            self._count_fill_print("unverified", order, fill_day,
                                   f"{label} (no terms / underlying open / rate to judge it)")
            return px
        spot = self.option_basis_price(underlying, float(spot_bar["open"]), fill_day)
        rate = rate_source.rate_on(fill_day)
        as_of_day = as_of.date() if hasattr(as_of, "date") else as_of
        if as_of_bar is None:
            as_of_bar = self._option_bar(contract, as_of_day)

        def _trusted_iv(day_bar, day, day_rate) -> Optional[float]:
            """A bar's iv, but only when it REPRODUCES that bar's own close at the underlying's
            close of its day (the way a real inversion does). An iv in another share basis (the
            sqlite store inverts against the split-adjusted FMP close), carried over from a
            different snapshot, or simply inconsistent with the print cannot be repriced at
            today's open without making a wrong reference -- it is no evidence, so unused."""
            if not day_bar or day_bar.get("iv") is None or day_bar.get("close") is None:
                return None
            u_bar = self._price.bar_at(underlying, day)
            if u_bar is None:
                return None
            u_close = self.option_basis_price(underlying, float(u_bar["close"]), day)
            model = self._bs_premium_clamped(strike, u_close, right, expiry, day_bar["iv"],
                                             day, day_rate)
            close_px = float(day_bar["close"])
            if model is None or abs(model - close_px) > max(0.03 * close_px, 0.05):
                return None
            return float(day_bar["iv"])

        # EVIDENCE ONLY (accept / reject): the fill day's close-implied iv. NEVER a price.
        close_iv = _trusted_iv(bar, fill_day, rate)
        # THE PRICE SOURCE: the decision bar's iv, known before the session opens.
        prior_iv = _trusted_iv(as_of_bar, as_of_day, rate_source.rate_on(as_of_day))
        close_ref = prior_ref = None
        if close_iv is not None:
            close_ref = self._bs_premium_clamped(strike, spot, right, expiry, close_iv,
                                                 fill_day, rate)
        if prior_iv is not None:
            prior_ref = self._bs_premium_clamped(strike, spot, right, expiry, prior_iv,
                                                 fill_day, rate)
        intrinsic = self._no_arb_premium_bounds(strike, right == OptionRight.CALL, spot)[0]

        def _positive(raw) -> Optional[float]:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return None
            return value if math.isfinite(value) and value > 0 else None

        def _fallback(reason: str) -> Optional[float]:
            """The replacement price per the chain above, or None (refuse an open)."""
            if force_fallback == "intrinsic":
                base, source = intrinsic, "intrinsic at the underlying's open"
            elif prior_ref is None and closing:
                base, source = intrinsic, "intrinsic at the underlying's open"
                if is_buy:
                    # A BUY-BACK of a short must not ignore time value: with no prior-iv BS to
                    # price it, the adverse stage is the LAST TRADED price (the decision bar's
                    # close), never below intrinsic.
                    last = _positive(as_of_bar.get("close")) if as_of_bar else None
                    if last is not None:
                        base = max(intrinsic, last)
                        source = ("last traded price (decision-bar close), never below intrinsic "
                                  "-- a buy-back keeps its time value")
                        self._integrity()["option_close_buyback_last_price"] += 1
            elif prior_ref is not None:
                base, source = prior_ref, "BS at the decision-bar iv, the underlying's open"
            else:
                return None
            clamped = self._adverse_clamp(base, is_buy, bar)
            if clamped is None:
                if not closing:
                    return None
                clamped = base            # a close never needs the range to be priced
            first = self._count_fill_print(
                "replaced", order, fill_day,
                f"{reason} -> repriced to {clamped:.2f} ({source}"
                + ("" if clamped == base else f", clamped into the session range from {base:.2f}")
                + ")")
            if closing and first and (prior_ref is None or force_fallback == "intrinsic"):
                self._integrity()["option_close_prints_fallback"] += 1
            return clamped

        if force_fallback is not None:
            return _fallback(f"{label} (closing structure repriced from the {force_fallback} stage)")

        refs = [r for r in (close_ref, prior_ref) if r is not None]
        if not refs:
            self._count_fill_print("unverified", order, fill_day,
                                   f"{label} (no iv on the fill or decision bar to judge it)")
            return px
        lo_ref, hi_ref = min(refs), max(refs)
        close = bar.get("close")
        scale = max(lo_ref, 0.5 * float(close)) if close is not None else lo_ref
        tol = max(_FILL_PRINT_REL_TOL * scale, _FILL_PRINT_ABS_TOL)
        dist = lo_ref - px if px < lo_ref else (px - hi_ref if px > hi_ref else 0.0)
        if dist <= tol:
            return px
        evidence = (f"{label} vs session-consistent range [{lo_ref:.2f}, {hi_ref:.2f}] "
                    f"(tolerance {tol:.2f}; session low/high {bar.get('low')}/{bar.get('high')}, "
                    f"close {close})")
        replacement = _fallback(evidence)
        if replacement is None:
            why = ("no trusted decision-bar iv to reprice from" if prior_ref is None
                   else "no usable session [low, high] to bound the replacement")
            self._count_fill_print("refused", order, fill_day, f"{evidence} -> {why}; order refused")
            return None
        return replacement

    @staticmethod
    def _adverse_clamp(price: float, is_buy: bool, bar: dict) -> Optional[float]:
        """``price`` made conservative against the contract's own session: a BUY never fills
        below the session's low, a SELL never above its high (so a model price outside the range
        takes the adverse end, and one inside it is untouched). None when the bar carries no
        usable ``[low, high]`` (missing, non-finite, or low > high)."""
        low, high = bar.get("low"), bar.get("high")
        try:
            low, high = float(low), float(high)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(low) and math.isfinite(high)) or low > high:
            return None
        return max(price, low) if is_buy else min(price, high)

    def _expire_refused_market_entry(self, order) -> bool:
        """A MARKET-type OPENING entry whose fill was refused expires like a DAY order, once.

        The DAY sweep (``_expire_stale_option_limits``) ages limit orders only and a market
        order is never aged: left alone, a refused one would retry every bar on a decision made
        sessions ago. The broker would have filled it or rejected it that day; so this
        terminalises it (and, for a multi-leg parent, its legs), counted
        ``option_market_entries_expired``. Limit orders are untouched (the sweep owns them);
        so are closing orders. Returns True when something was expired."""
        entry = order
        if getattr(order, "parent_order_id", None) is not None:
            entry = self.get_order(order.parent_order_id) or order
        if entry.order_type != OrderType.MARKET:
            return False
        if entry.contract_symbol is not None:
            if "close" in str(getattr(entry, "position_intent", None) or "").lower():
                return False
            members = [entry]
        else:
            members = [entry] + [o for o in self.get_orders() if o.parent_order_id == entry.id
                                 and o.status not in OrderStatus.get_terminal_statuses()
                                 and o.status != OrderStatus.FILLED]
            if self._multi_leg_is_closing(entry, members[1:]):
                return False
        for o in members:
            if o.status in OrderStatus.get_terminal_statuses() or o.status == OrderStatus.FILLED:
                continue
            o.status = OrderStatus.EXPIRED
            o.comment = f"{(o.comment or '')} | market entry refused by the fill screen".strip(" |")
            update_instance(o)
            self._option_order_day.pop(o.id, None)
        self._integrity()["option_market_entries_expired"] += 1
        self._fill_book_changed = True
        self.invalidate_order_cache()
        self._bump_option_memo()
        logger.warning("[backtest] market-type option entry EXPIRED after a refused fill: %s %s",
                       getattr(entry, "option_strategy", None),
                       getattr(entry, "contract_symbol", None))
        return True

    def _arb_fill_reject_reason(
        self, order, fill_px: float, fill_day, same_bar: bool, bar: dict
    ) -> Optional[str]:
        """Why a candidate option fill premium is untradable junk, else None (fill allowed).

        The sparse options cache can carry junk indicative prints (e.g. a call at $0.01
        while spot is $159.85 against a $105 strike — $54.85 of intrinsic); filling there
        and later settling against the REAL underlying fabricates P&L. The account prices
        the underlying itself (``self._price``), so a fill whose premium violates a
        no-arbitrage bound by more than ``_ARB_FILL_TOLERANCE`` per share is rejected:

          * ENTRY (opening intent, or intent unset): premium < intrinsic - tol, where
            intrinsic = max(0, spot-strike) for a call / max(0, strike-spot) for a put.
            Nobody sells an option below its immediate-exercise value; a lower print is
            stale/indicative junk. (Applies to sell_to_open too — a junk-cheap CREDIT is
            the same bad data and settles at the real intrinsic later.) The UPPER bound
            below binds an ENTRY as well (premium > spot for a call, > strike for a put:
            a guaranteed loss for a buy, a free gift for a sell).
          * EXIT (closing intent): premium > spot + tol for a CALL (a call can never cost
            more than the stock) or premium > strike + tol for a PUT (a put can never be
            worth more than the strike) — impossible premiums. A below-intrinsic CLOSE is
            NOT rejected (a wide bid in a fast market is plausible), and expiry settlement
            still guarantees the eventual exit via intrinsic, so a position cannot get
            stuck forever.

        The contract's strike/type come from the order, falling back to the premium bar's
        own columns (minimal legs may not carry them). The spot reference is the
        underlying's bar on the FILL day at the same price point as the fill model (open
        for ``next_bar_open`` — the premium IS that bar's open — close for
        ``same_bar_close``). Fails OPEN (debug log, no rejection) when the contract terms
        are missing or the underlying has no bar on the fill day — a hermetic run may
        legitimately lack one.
        """
        strike = getattr(order, "strike", None)
        if strike is None:
            strike = bar.get("strike")  # the cache bar carries the contract terms too
        opt_type = getattr(order, "option_type", None) or bar.get("option_type")
        if strike is None or opt_type is None:
            logger.debug(
                "[backtest] arb check skipped for %s: no strike/option_type on the order "
                "or its premium bar.",
                getattr(order, "contract_symbol", None),
            )
            return None
        is_call = opt_type == OptionRight.CALL
        strike = float(strike)
        intent = (getattr(order, "position_intent", None) or "").lower()
        is_close = "close" in intent
        # The put upper bound needs no spot — check it before touching the price source.
        # (``_no_arb_premium_bounds`` with spot=None is exactly the spot-free bound; the
        # bounds themselves live THERE, shared with the mark/settlement clamps.)
        _, upper_spotless = self._no_arb_premium_bounds(strike, is_call, None)
        # The upper bound binds an OPENING fill exactly as it binds a closing one (an entry
        # premium above the strike for a put, or above the stock for a call below, is as
        # impossible as an exit at it): a buy filled there is a guaranteed loss, a sell a
        # free gift -- either way a junk print, not a market.
        if upper_spotless is not None and fill_px > upper_spotless + _ARB_FILL_TOLERANCE:
            return (
                f"put premium {fill_px:.4f} exceeds strike {strike:.2f} + tolerance "
                f"{_ARB_FILL_TOLERANCE} (a put can never be worth more than its strike)"
            )

        underlying = getattr(order, "underlying_symbol", None) or order.symbol
        spot_bar = self._price.bar_at(underlying, fill_day)
        spot = None
        if spot_bar is not None:
            spot = float(spot_bar["close"] if same_bar else spot_bar["open"])
            # The premium is AS TRADED; the bar is split-adjusted (plan Part E2).
            spot = self.option_basis_price(underlying, spot, fill_day)
        if spot is None:
            logger.debug(
                "[backtest] arb check skipped for %s: no %s bar on %s (fail-open).",
                order.contract_symbol, underlying, fill_day,
            )
            return None
        intrinsic, upper = self._no_arb_premium_bounds(strike, is_call, spot)
        if is_close:
            # call close: a premium above the stock price itself is impossible. (The put
            # upper bound was already checked spot-free above.)
            if is_call and fill_px > upper + _ARB_FILL_TOLERANCE:
                return (
                    f"call premium {fill_px:.4f} exceeds spot {spot:.2f} + tolerance "
                    f"{_ARB_FILL_TOLERANCE} (a call can never cost more than the stock)"
                )
            return None
        if is_call and fill_px > upper + _ARB_FILL_TOLERANCE:
            return (
                f"call premium {fill_px:.4f} exceeds spot {spot:.2f} + tolerance "
                f"{_ARB_FILL_TOLERANCE} (a call can never cost more than the stock)"
            )
        if fill_px < intrinsic - _ARB_FILL_TOLERANCE:
            return (
                f"premium {fill_px:.4f} is below intrinsic {intrinsic:.4f} - tolerance "
                f"{_ARB_FILL_TOLERANCE} (spot {spot:.2f}, strike {strike:.2f})"
            )
        return None

    def _child_legs(self, parent) -> List[TradingOrder]:
        """The not-yet-filled child leg orders of a multi-leg option parent.

        Children are linked via ``parent_order_id`` (NOT ``depends_on_order`` — that FK is
        for OCO/TP/SL legs). Only non-terminal, non-FILLED legs are returned so a re-run on a
        later bar does not re-fill an already-filled leg.
        """
        if parent.id is None:
            return []
        terminal = OrderStatus.get_terminal_statuses()
        return [
            o
            for o in self.get_orders()
            if o.parent_order_id == parent.id
            and o.status not in terminal
            and o.status != OrderStatus.FILLED
        ]

    def _option_fill_cash(self) -> float:
        """Cash a DEBIT option fill may spend: the ledger cash LESS the collateral reserved by
        open credit structures (and the excess reserved by an unbalanced debit one) -- the
        reserve pool the entry gates already read. Debits paid plus collateral reserved can
        never exceed the cash the account holds; the fill-time cap read the raw ledger cash and
        so could spend a cash-secured put's collateral. The pool is a lower bound when one of
        its rows is unreadable (``reserved_option_buying_power``), which can only over-state
        the cash."""
        return self._cash - self.reserved_option_buying_power()

    def _cap_single_leg_option_entry(self, order, fill_px: float) -> bool:
        """Cash-secured cap for a lone LONG (debit) single-leg option ENTRY.

        Caps ``order.quantity`` to ``floor(cash / (fill_px * multiplier + commission))`` so a
        debit buy can never drive cash below zero. Returns False (and CANCELs the order) when not
        even one contract is affordable, so the caller skips the fill.

        Only a BUY that OPENS (``position_intent`` starts with "buy_to_open", or is unset) is
        capped — a SELL-to-open (credit) leg receives cash, and a BUY/SELL-to-CLOSE is a
        legitimate close that must not be blocked. Returns True (no cap) for those.
        """
        if order.side != OrderDirection.BUY:
            return True
        intent = (getattr(order, "position_intent", None) or "").lower()
        if intent and "open" not in intent:
            return True  # a close (buy_to_close) — never block a close
        qty = float(order.quantity) if order.quantity is not None else 0.0
        if qty <= 0:
            return True
        multiplier = float(order.multiplier or 100)
        commission = float(self._cfg["commission_per_trade"])
        per_contract = fill_px * multiplier + commission
        if per_contract <= 0:
            return True
        cost = qty * fill_px * multiplier + commission
        cash = self._option_fill_cash()
        if cost <= cash + 1e-6:
            return True  # affordable at full size -> no cap
        affordable = int(cash // per_contract) if cash > 0 else 0
        if self.shared_by_experts:
            self._note_fill_cut(order, qty, max(affordable, 0), "contracts")
        if affordable < 1:
            logger.error(
                "BACKTEST option cash-secured: LONG %s %g @ %.4f (cost $%.2f) exceeds cash "
                "$%.2f -> entry NOT opened.",
                order.contract_symbol, qty, fill_px, cost, cash,
            )
            order.status = OrderStatus.CANCELED
            order.quantity = 0
            update_instance(order)
            self._bump_option_memo()  # in-place quantity mutation: refresh the F6 memos
            self._cancel_oco_sibling(order)
            return False
        logger.error(
            "BACKTEST option cash-secured: LONG %s sized %g @ %.4f exceeds cash $%.2f -> "
            "capping to %d contract(s).",
            order.contract_symbol, qty, fill_px, cash, affordable,
        )
        order.quantity = float(affordable)
        self._bump_option_memo()  # in-place quantity mutation: refresh the F6 memos
        # Keep the shared Transaction row in sync (it was created at the pre-cap contract
        # count and otherwise over-reports the position size forever).
        self._sync_transaction_quantity(order.transaction_id, float(affordable))
        return True

    def _sync_transaction_quantity(self, transaction_id: Optional[int], quantity: float) -> None:
        """Write a fill-time quantity cap back to the shared Transaction row.

        ``_cap_single_leg_option_entry`` / the debit-combo rescale mutate order quantities at
        FILL time, after the Transaction was created at the ANALYSIS-time size; without this
        the transactions table over-reports the position (structures for a combo parent,
        contracts for a single leg). No-op when the order carries no transaction.
        """
        if transaction_id is None:
            return
        txn = get_instance(Transaction, transaction_id)
        if txn is None:
            return
        txn.quantity = float(quantity)
        update_instance(txn)

    def _fill_multi_leg_parent(self, parent, as_of: datetime) -> None:
        """ALL-OR-NONE fill of a multi-leg option parent (spread/straddle/...).

        On this bar, price every child leg off its OWN premium bar (each leg carries a
        ``contract_symbol`` so ``_option_fill_price`` works). If EVERY leg resolves to a
        price, fill all legs through the SAME per-leg path as single-leg fills
        (``_apply_option_fill`` -> per-contract lot + cash, scaled x multiplier), then mark
        the PARENT FILLED with ``open_price`` = net per-share debit PER STRUCTURE =
        Σ(sign x premium x leg ratio) (positive = debit, negative = credit) — the ratio
        (leg qty / structure qty) matters for ratio'd shapes (1-2-1 butterfly, 1-2 put
        ratio); all-ratio-1 shapes (verticals/condors) are unchanged. The parent moves NO
        cash (it already moved per leg). If ANY leg lacks a price, NOTHING fills this bar
        (retry next).

        NET LIMIT (OPT-S7). The combo's limit price lives on the PARENT — the children are
        built with no ``limit_price`` of their own, so ``_option_fill_price``'s two limit
        branches cannot fire for them and every leg prices market-style. Nothing then
        compared the achieved net against ``parent.limit_price``, so the simulator filled
        combos THROUGH their net limit, which live Alpaca cannot do. The invented fills are
        by construction the ones WORSE than the limit, so mean credit was understated while
        the trade COUNT was inflated — it changed which trades exist. Enforced here in the
        one sign convention the whole option stack uses (+debit / -credit): the achieved net
        must be no worse than the limit, i.e. ``net <= limit`` on BOTH sides — a 3.00 debit
        fails a 2.00 debit limit, and a 1.50 credit (net -1.50) fails a 2.00 credit limit
        (-2.00). A rejected combo does not fill this bar and retries the next, the same
        no-fill idiom the arb and liquidity guards use.
        """
        legs = self._child_legs(parent)
        if not legs:
            return
        priced = []
        for leg in legs:
            px = self._option_fill_price(leg, as_of)
            if px is None:
                return  # all-or-none: one leg can't price -> fill none this bar
            priced.append((leg, px))

        # An ABSENT structure count and a count of ZERO both stop the fill, but they are
        # not the same event and must not read the same in the log. Zero structures is a
        # measured "there is nothing to fill". A missing quantity is a data defect: the
        # order will be re-examined every bar and can never fill, silently, forever.
        if parent.quantity is None:
            logger.error(
                "[backtest] multi-leg %s NOT filled: the parent order carries no structure "
                "count, so its per-structure net cannot be computed. This is a DEFECT in the "
                "order, not a market condition -- it will retry every bar and never fill.",
                getattr(parent, "option_strategy", None))
            return
        structures = abs(float(parent.quantity))
        if structures <= 0:
            return

        # --- NET LIMIT (OPT-S7) ------------------------------------------------------
        # Per-share net PER STRUCTURE, in the parent's own +debit / -credit convention.
        net_per_share = 0.0
        for leg, px in priced:
            ratio = abs(float(leg.quantity or 0.0)) / structures
            net_per_share += (px if leg.side == OrderDirection.BUY else -px) * ratio
        # --- NO-ARBITRAGE BOUNDS OF THE STRUCTURE'S NET --------------------------------
        # Whatever each leg's own print says, the structure cannot trade outside the value
        # range of its legs: a debit vertical's debit lies in (0, width), a credit's in
        # (0, width) the other way. A net outside it (LRCX: a debit of -4.43, i.e. paid to
        # open) is two inconsistent prints, never a market, and is not filled.
        bound_reason = self._structure_net_bound_reason(parent, priced, structures, net_per_share)
        if bound_reason is not None:
            if self._multi_leg_is_closing(parent, [leg for leg, _ in priced]):
                # A CLOSE IS NEVER BLOCKED by the bound check: its legs are repriced through
                # the mark chain (BS at the decision-bar iv, then intrinsic), counted, and the
                # structure closes at the first stage whose net is inside the bounds.
                priced = self._reprice_closing_legs(parent, priced, structures, as_of, bound_reason)
                net_per_share = 0.0
                for leg, px in priced:
                    ratio = abs(float(leg.quantity)) / structures
                    net_per_share += (px if leg.side == OrderDirection.BUY else -px) * ratio
            else:
                self._count_structure_refusal(parent, as_of, bound_reason)
                self._expire_refused_market_entry(parent)
                return
        limit = getattr(parent, "limit_price", None)
        if limit is not None and net_per_share > float(limit) + _NET_LIMIT_TOLERANCE:
            logger.warning(
                "[backtest] multi-leg %s NOT filled: achieved net %+.4f/share per structure "
                "is worse than the order's net limit %+.4f (+debit/-credit). The order stays "
                "pending and retries the next bar.",
                getattr(parent, "option_strategy", None), net_per_share, float(limit),
            )
            return

        # CASH-SECURED guard for DEBIT combos (defense-in-depth, the debit analog of the
        # margin-call liquidation for credit shorts). Options are sized from ANALYSIS-time quotes
        # but fill at the sparse cache's next-bar premiums, which can diverge sharply upward, so a
        # debit combo could otherwise buy far more debit than the account holds and drive cash
        # persistently negative. Compute the ACTUAL per-structure net debit from the FILL premiums
        # and cap the number of STRUCTURES that fill to what current cash can afford. All legs
        # scale together by the capped count (respecting each leg's ratio) so the combo stays
        # balanced/defined-risk. A CREDIT combo (net premium <= 0 -> cash inflow) is left alone
        # (its risk is bounded by the margin path, not cash spend).
        #
        # A CLOSE IS EXEMPT (OPT-B3), exactly as the single-leg sibling
        # ``_cap_single_leg_option_entry`` has always exempted one. This guard exists to stop
        # an ENTRY buying more debit than the account holds; closing a credit structure is
        # also a net debit, and refusing it leaves the short leg — and its assignment risk —
        # open because the account ran out of money, which no broker does. The rescale branch
        # was worse than the outright refusal: it wrote the number of structures CLOSED over
        # ``Transaction.quantity`` (the divisor for ``spread_pnl_percent``), and a 2-of-3 cap
        # then let the next close attempt read the ENTRY parent's filled_qty=3 and over-close,
        # flipping the position by 2.
        commission = float(self._cfg["commission_per_trade"])
        if self._multi_leg_is_closing(parent, [leg for leg, _ in priced]):
            self._apply_multi_leg_fill(parent, priced, as_of)
            return
        debit_per_structure = 0.0
        for leg, px in priced:
            ratio = abs(float(leg.quantity or 0.0)) / structures if structures else 0.0
            mult = float(leg.multiplier or 100)
            signed = px if leg.side == OrderDirection.BUY else -px
            debit_per_structure += signed * ratio * mult
        # + per-leg commission for one structure's worth of legs (flat charge per leg fill).
        per_structure_cost = debit_per_structure + commission * len(priced)
        capped = structures
        fill_cash = self._option_fill_cash()
        if per_structure_cost > 0:
            affordable = int(fill_cash // per_structure_cost) if fill_cash > 0 else 0
            if affordable < structures:
                if self.shared_by_experts:
                    self._note_fill_cut(parent, structures, max(affordable, 0), "structures")
                if affordable < 1:
                    # Not even one structure affordable -> the combo does NOT open this bar. Cancel
                    # the parent + legs so it isn't retried forever (mirrors the equity guard).
                    logger.error(
                        "BACKTEST option cash-secured: DEBIT combo %s per-structure cost $%.2f "
                        "exceeds cash $%.2f -> entry NOT opened.",
                        getattr(parent, "option_strategy", None), per_structure_cost, fill_cash,
                    )
                    for leg, _ in priced:
                        leg.status = OrderStatus.CANCELED
                        leg.quantity = 0
                        update_instance(leg)
                    parent.status = OrderStatus.CANCELED
                    parent.quantity = 0
                    update_instance(parent)
                    self._bump_option_memo()  # in-place quantity mutation: refresh F6 memos
                    return
                logger.error(
                    "BACKTEST option cash-secured: DEBIT combo %s sized %g structures @ $%.2f "
                    "each exceeds cash $%.2f -> capping to %d.",
                    getattr(parent, "option_strategy", None), structures, per_structure_cost,
                    fill_cash, affordable,
                )
                capped = float(affordable)

        # Rescale each leg's quantity to the capped structure count (ratio preserved).
        if capped != structures:
            for leg, _ in priced:
                ratio = abs(float(leg.quantity or 0.0)) / structures
                leg.quantity = ratio * capped
            parent.quantity = capped
            self._bump_option_memo()  # in-place quantity mutation: refresh F6 memos
            # Keep the shared Transaction row (created at the pre-cap STRUCTURE count) in sync.
            self._sync_transaction_quantity(parent.transaction_id, float(capped))

        self._apply_multi_leg_fill(parent, priced, as_of)

    def _reprice_closing_legs(self, parent, priced, structures: float, as_of, reason: str):
        """The closing structure's legs repriced because its print net broke the bounds.

        Stage 1: every leg from BS at the decision-bar iv (clamped adverse to its session);
        stage 2: every leg from INTRINSIC at the underlying's open (whose net is the payoff at
        the spot, inside the bounds by construction). The first stage whose net is inside the
        bounds wins; failing both, the last stage still closes (a close is never stuck).
        Counted once per parent per day in ``option_close_structure_fallbacks``."""
        legs = [leg for leg, _ in priced]
        chosen = priced
        for mode in ("bs", "intrinsic"):
            attempt = []
            for leg in legs:
                px = self._option_fill_price(leg, as_of, _force_fallback=mode)
                if px is None:
                    attempt = None
                    break
                attempt.append((leg, px))
            if attempt is None:
                continue
            chosen = attempt
            net = 0.0
            for leg, px in attempt:
                ratio = abs(float(leg.quantity)) / structures
                net += (px if leg.side == OrderDirection.BUY else -px) * ratio
            if self._structure_net_bound_reason(parent, attempt, structures, net) is None:
                break
        day = as_of.date() if hasattr(as_of, "date") else as_of
        seen = self.__dict__.setdefault("_close_structure_fallback_seen", set())
        if (getattr(parent, "id", None), day) not in seen:
            seen.add((getattr(parent, "id", None), day))
            self._integrity()["option_close_structure_fallbacks"] += 1
            logger.warning("[backtest] closing %s repriced through the mark chain instead of "
                           "refused: %s", getattr(parent, "option_strategy", None), reason)
        return chosen

    #: Dollars of slack when testing a structure's net against its value bounds. An OPENING
    #: net must lie STRICTLY inside them; a net within this of an edge is on it.
    _STRUCTURE_BOUND_EPS = 1e-6

    def _structure_net_bound_reason(self, parent, priced, structures: float,
                                    net_per_share: float) -> Optional[str]:
        """Why a multi-leg fill's NET per structure breaks the structure's no-arbitrage value
        range, else None.

        ``net_per_share`` is the engine's one sign convention (+debit / -credit) per structure
        per share; the range is ``option_payoff.position_value_bounds`` of the traded legs (the
        SAME function the mark clamp, the expiry clamp and the entry ``max_loss`` stamp read),
        for ONE structure. An OPENING net must be strictly inside ``(lo, hi)``: at or below
        ``lo`` it is paid at least the worst the position can ever owe, at or above ``hi`` it
        pays at least the best it can ever collect. A CLOSE is checked inclusively: a deep
        in-the-money vertical legitimately closes at its full width with the spread modelled at
        zero. The range is on the LEGS' own sides, so closing a bought vertical is checked as
        the sold vertical it is. An unbounded side is no bound.

        Legs that cannot be expressed (no strike / right / size) or that ``validate_legs``
        refuses leave the net UNVERIFIED -- counted, never guessed."""
        expiries = {getattr(leg, "expiry", None) for leg, _px in priced}
        if len(expiries) > 1:
            # A calendar / diagonal / PMCC roll: the legs' expiry values are not one payoff
            # (the far leg still carries time value), so there is no single value range to
            # bound the net by. Counted, not judged.
            self._count_fill_print("unverified", parent, self._as_of_date(),
                                   f"{getattr(parent, 'option_strategy', None)}: legs span "
                                   f"{len(expiries)} expiries")
            return None
        legs = []
        for leg, _px in priced:
            if (leg.strike is None or leg.option_type not in (OptionRight.CALL, OptionRight.PUT)
                    or not leg.quantity
                    or leg.side not in (OrderDirection.BUY, OrderDirection.SELL)):
                self._count_fill_print("unverified", parent, self._as_of_date(),
                                       f"{getattr(parent, 'option_strategy', None)}: a leg has "
                                       f"no strike/right/size; the net cannot be bounded")
                return None
            legs.append(PayoffLeg(
                kind=("call" if leg.option_type == OptionRight.CALL else "put"), side=leg.side,
                premium=0.0, strike=float(leg.strike),
                ratio=abs(float(leg.quantity)) / structures,
                multiplier=float(leg.multiplier or 100)))
        try:
            lo, hi = position_value_bounds(legs)
        except ValueError as e:
            self._count_fill_print("unverified", parent, self._as_of_date(),
                                   f"{getattr(parent, 'option_strategy', None)}: {e}")
            return None
        net = net_per_share * float(priced[0][0].multiplier or 100)
        eps = self._STRUCTURE_BOUND_EPS
        closing = self._multi_leg_is_closing(parent, [leg for leg, _ in priced])
        below = net < lo - eps if closing else net <= lo + eps
        above = net > hi + eps if closing else net >= hi - eps
        if not (below or above):
            return None
        rel = ("at or below the worst it can ever be worth" if below
               else "at or above the best it can ever be worth")
        return (f"net {net:+.2f} per structure ({net_per_share:+.4f}/share) is {rel}: the "
                f"structure's value range is [{lo:.2f}, {hi:.2f}] "
                f"({'closing' if closing else 'opening'}; legs "
                + ", ".join(f"{leg.side.value if hasattr(leg.side, 'value') else leg.side} "
                            f"{leg.strike:g}{'C' if leg.option_type == OptionRight.CALL else 'P'}"
                            f"@{px:.2f}" for leg, px in priced) + ")")

    def _count_structure_refusal(self, parent, as_of, reason: str) -> None:
        """One multi-leg fill refused for its net (once per parent order per day)."""
        day = as_of.date() if hasattr(as_of, "date") else as_of
        seen = self.__dict__.setdefault("_structure_refusal_seen", set())
        key = (getattr(parent, "id", None), day)
        if key in seen:
            return
        seen.add(key)
        c = self._integrity()
        c["option_structure_fills_refused"] += 1
        text = f"{day} {getattr(parent, 'option_strategy', None)}: {reason}"
        if len(c["option_structure_fill_examples"]) < 3:
            c["option_structure_fill_examples"].append(text)
        logger.warning("[backtest] multi-leg fill REFUSED, the net breaks the structure's "
                       "no-arbitrage bounds: %s. The order stays pending and retries the next "
                       "bar.", text)

    @staticmethod
    def _multi_leg_is_closing(parent, legs) -> bool:
        """True when this multi-leg parent CLOSES a structure rather than opening one.

        The parent's own ``position_intent`` is deliberately None for a multi-leg
        (``OptionsAccountInterface.submit_option_order``: four legs have four intents), so
        the answer lives on the CHILDREN — ``build_closing_legs`` stamps every reversed leg
        ``buy_to_close``/``sell_to_close``.

        Reads as a close only on positive evidence, and never guesses: a single leg naming
        an OPEN intent makes the whole order an open (the cash guard then applies, which is
        the safe direction), and when NO leg names an intent at all the parent's
        ``option_strategy == "close"`` is the remaining evidence. Unknown falls through to
        "not a close" — an unknown must not buy an exemption.
        """
        intents = [str(getattr(leg, "position_intent", None) or "").lower() for leg in legs]
        named = [i for i in intents if i]
        if named:
            if any("open" in i for i in named):
                return False
            return all("close" in i for i in named)
        return str(getattr(parent, "option_strategy", None) or "").lower() == "close"

    def _apply_multi_leg_fill(self, parent, priced, as_of: datetime) -> None:
        """Fill every leg of a multi-leg parent and mark the parent FILLED at the net.

        ``priced`` is the ``[(leg, premium)]`` list the caller resolved. Leg ratio = leg
        contracts / structures, read AFTER any cash-cap rescale (legs and ``parent.quantity``
        are rescaled together, so the ratio is preserved).
        """
        net = 0.0
        struct_qty = abs(float(parent.quantity or 0.0))
        for leg, px in priced:
            self._apply_option_fill(leg, px, as_of)  # reuse single-leg per-leg lot+cash math
            signed = px if leg.side == OrderDirection.BUY else -px
            ratio = abs(float(leg.quantity or 0.0)) / struct_qty if struct_qty else 0.0
            net += signed * ratio

        parent.filled_qty = parent.quantity
        parent.open_price = net  # net per-share PER STRUCTURE: +debit / -credit. No cash moved on the parent.
        parent.status = OrderStatus.FILLED
        update_instance(parent)
        if parent.id is not None:
            self._fill_dates[parent.id] = as_of

    def _apply_bracket_exits(self, as_of, only_txn_ids: Optional[set] = None) -> bool:
        """Lean TP/SL bracket exits — the replacement for WAITING_TRIGGER/OCO leg orders.

        ``only_txn_ids`` restricts the pass to those transactions (the FILL-BAR pass,
        ``_apply_fill_bar_brackets``); None = every OPEN transaction (the per-bar pass).

        For each OPEN transaction of THIS account carrying a ``take_profit`` and/or ``stop_loss``,
        if the current bar crosses the level, synthesize the closing order at that level (STOP wins
        on a straddle — the conservative worst case) for the full held quantity and fill it through
        the SAME fill path (``_evaluate_fill``/``_apply_fill``), so exit price + slippage are
        byte-identical to the old leg-based bracket. The closing order carries ``depends_on_order`` +
        an ``OCO-`` comment marker so the inherited ``refresh_transactions`` recognises the TP/SL
        close (and ``get_round_trip_trades._exit_reason`` labels take_profit/stop_loss from the
        stop/limit price). No pre-staged leg rows are ever created — that is the ORM-churn saving.

        Runs AFTER the working-order loop, so a plain ruleset-close SELL that already filled this bar
        balances the position and the ``net == 0`` guard skips the bracket (no double close).
        """
        # Read the OPEN transactions' (id, tp, sl) into plain tuples immediately (safe for both the
        # store objects and the flag-off session-loaded rows — plain columns, no lazy load).
        opened = [
            (t.id, t.take_profit, t.stop_loss, t.side, t.expert_id,
             getattr(t, "asset_class", AssetClass.EQUITY) == AssetClass.EQUITY)
            for t in transactions_where(status=TransactionStatus.OPENED)
            if only_txn_ids is None or t.id in only_txn_ids
        ]

        filled_any = False
        for txn_id, tp, sl, declared_side, expert_id, is_equity in opened:
            if not tp and not sl:
                continue
            entry, net = self._bracket_entry_and_net(txn_id)
            if entry is None or abs(net) < 1e-9:
                continue
            is_long = net > 0
            if is_equity and declared_side is not None and is_long != (declared_side == OrderDirection.BUY):
                # Net sign contradicts the declared side (equity only: an option txn's net mixes legs):
                # refused on a shared book, logged otherwise
                # (the single-expert path below continues exactly as before).
                self._bracket_side_mismatch(txn_id, expert_id, entry.symbol, declared_side, net)
            held = abs(net)
            close_side = OrderDirection.SELL if is_long else OrderDirection.BUY
            # SL first (conservative on a straddle), then TP.
            for leg, price, otype in (
                ("SL", sl, OrderType.SELL_STOP if is_long else OrderType.BUY_STOP),
                ("TP", tp, OrderType.SELL_LIMIT if is_long else OrderType.BUY_LIMIT),
            ):
                if not price:
                    continue
                # Cheap, non-ORM crossing test first (see _FillProbe) -- a real TradingOrder is
                # only constructed below on the rare bar where a leg actually fills.
                stop_price = price if leg == "SL" else None
                limit_price = price if leg == "TP" else None
                probe = _FillProbe(
                    symbol=entry.symbol, side=close_side, order_type=otype,
                    stop_price=stop_price, limit_price=limit_price,
                )
                fill_px = self._evaluate_fill(probe, as_of)
                if fill_px is None:
                    continue  # not crossed this bar
                # PLEDGED-COVER lock, asked BEFORE the row is written (OPT-L1 exit half).
                # _apply_fill would clamp this too, but this loop is the path that actually
                # leaked in O_CC and it builds + PERSISTS a brand-new order on every bar the
                # level is crossed: leaving the refusal to fill time would litter the book
                # with one CANCELED row and one cache invalidation per bar for as long as the
                # pledge stands (40 consecutive bars, measured). `held` here is NET FILLED
                # from the order rows; the lock reads the ledger, which is the more accurate
                # view of what is actually sellable right now.
                sell_qty = held
                if close_side == OrderDirection.SELL:
                    sell_qty = self._pledged_share_lock(
                        entry.symbol, held,
                        context=f"bracket {leg} exit on transaction {txn_id}")
                    if sell_qty <= 0:
                        # Nothing may be sold. The TP/SL still lives on the TRANSACTION, so
                        # the exit is deferred rather than lost: it re-arms and goes through
                        # the moment the short call is bought back or expires.
                        continue
                ts = int(as_of.timestamp()) if hasattr(as_of, "timestamp") else 0
                order = TradingOrder(
                    account_id=self.id, symbol=entry.symbol, quantity=sell_qty, side=close_side,
                    order_type=otype, stop_price=stop_price, limit_price=limit_price,
                    transaction_id=txn_id,
                    depends_on_order=entry.id,
                    status=OrderStatus.ACCEPTED,
                    open_type=OrderOpenType.AUTOMATIC,
                    broker_order_id=self._next_broker_id(),
                    expert_recommendation_id=entry.expert_recommendation_id,
                    comment=f"{ts}-OCO-{leg}-[PARENT:{entry.id}/BROKER:{entry.broker_order_id}]",
                    created_at=as_of,
                )
                oid = add_instance(order)
                # add_instance leaves `order` detached/expired (expire_on_commit); re-fetch a loaded
                # instance so _apply_fill can read its attributes without a lazy-load.
                persisted = get_instance(TradingOrder, oid) or order
                self._apply_fill(persisted, fill_px, as_of)
                self.invalidate_order_cache()  # a close order was persisted -> reload next bar
                filled_any = True
                if only_txn_ids is not None and persisted.status == OrderStatus.FILLED:
                    c = self.fill_bar_exit_counters
                    c["exits_on_fill_bar"] += 1
                    c["stop_loss" if leg == "SL" else "take_profit"] += 1
                break  # SL-first: at most one bracket close per txn per bar
        return filled_any

    def _bracket_entry_and_net(self, txn_id) -> Tuple[Optional[TradingOrder], float]:
        """(entry order, NET filled quantity) of one transaction: what its bracket closes against.

        Use the account's cache-safe order accessor (as refresh_orders does) — never the detached Session
        rows. The ENTRY is the order with depends_on_order IS NULL (oldest); NET filled position = filled
        buys - sells. Zero net => already flat (e.g. a plain ruleset-close SELL filled this bar in the working
        loop): the caller skips it to avoid a double close. ONE definition for the bracket pass
        (``_apply_bracket_exits``) and the shared book's resting-leg view (``resting_bracket_legs``)."""
        _min_dt = datetime.min.replace(tzinfo=timezone.utc)
        entry = None
        net = 0.0
        for o in self._orders_filtered(transaction_id=txn_id):
            if o.account_id != self.id:
                continue
            if o.depends_on_order is None:
                if entry is None or ((o.created_at or _min_dt), (o.id or 0)) < (
                        (entry.created_at or _min_dt), (entry.id or 0)):
                    entry = o
            if o.status == OrderStatus.FILLED and o.filled_qty:
                net += o.filled_qty if o.side == OrderDirection.BUY else -o.filled_qty
        return entry, net

    def resting_bracket_legs(self, symbol: str) -> List[RestingBracketLeg]:
        """The protective legs live would hold at the broker for ``symbol`` right now (SHARED BOOK view).

        One leg per level of every OPENED transaction on ``symbol`` that the bracket pass would arm: the same
        (entry, net) and the same close side and order type as ``_apply_bracket_exits`` (net sign; SL = stop,
        TP = limit). A CLOSING transaction has none: live's ``close_transaction`` cancels the legs before it
        sends the close, and the bracket pass reads OPENED rows only. A flat transaction (net 0) has none."""
        legs: List[RestingBracketLeg] = []
        for t in transactions_where(status=TransactionStatus.OPENED, symbol=symbol):
            tp, sl = t.take_profit, t.stop_loss
            if not tp and not sl:
                continue
            entry, net = self._bracket_entry_and_net(t.id)
            if entry is None or abs(net) < 1e-9 or entry.symbol != symbol:
                continue
            is_long = net > 0
            close_side = OrderDirection.SELL if is_long else OrderDirection.BUY
            for leg, price, otype in (
                ("SL", sl, OrderType.SELL_STOP if is_long else OrderType.BUY_STOP),
                ("TP", tp, OrderType.SELL_LIMIT if is_long else OrderType.BUY_LIMIT),
            ):
                if not price:
                    continue
                legs.append(RestingBracketLeg(
                    id=f"bracket-{leg}:txn{t.id}", symbol=symbol, side=close_side, order_type=otype,
                    status=OrderStatus.ACCEPTED, transaction_id=t.id, depends_on_order=entry.id,
                    stop_price=price if leg == "SL" else None, limit_price=price if leg == "TP" else None))
        return legs

    def _find_opposing_working_order(self, symbol, side, exclude_order_id=None):
        """Live's finder (``AccountInterface._find_opposing_working_order``, unchanged), and on a SHARED book also
        the resting TP/SL legs of every OPENED transaction (``resting_bracket_legs``), which live holds as broker
        order rows and the lean simulator does not.

        A leg is a blocker under EXACTLY live's predicates: opposite side, a working status
        (``WORKING_ORDER_STATUSES``), an order type in ``_WASHTRADE_BLOCKING_ORDER_TYPES`` (MARKET/BUY_STOP/
        SELL_STOP: an SL leg blocks, a TP limit leg never does), and not ``exclude_order_id`` (a dependent leg's
        own parent; a leg is never anyone's parent). Like live, a leg is NOT excused for belonging to the same
        transaction as the order being submitted: the broker nets one position per account, so a top-up is
        blocked by its own stop and escapes only as a complex order (the 2026-11-16 SOLS/VRT top-ups, 4a28bd16).
        A real working order wins over a leg (any blocker suffices for every caller). A single-expert run never
        reaches this (the gate is off there) and would get live's answer unchanged."""
        blocker = super()._find_opposing_working_order(symbol, side, exclude_order_id=exclude_order_id)
        if blocker is not None or not self.shared_by_experts:
            return blocker
        from ba2_common.core.interfaces.ReadOnlyAccountInterface import WORKING_ORDER_STATUSES
        for leg in self.resting_bracket_legs(symbol):
            if (leg.side != side and leg.status in WORKING_ORDER_STATUSES
                    and leg.order_type in self._WASHTRADE_BLOCKING_ORDER_TYPES
                    and (exclude_order_id is None or leg.id != exclude_order_id)):
                return leg
        return None

    def _bracket_side_mismatch(self, txn_id, expert_id, symbol, declared_side, net) -> None:
        """A bracket's net fill sign contradicts its transaction's declared side. On a SHARED book
        raise (a corrupt shared ledger must not continue); on a single-expert run log ERROR once per
        transaction and return, so the caller keeps its historical (net-sign) behaviour."""
        side = getattr(declared_side, "value", declared_side)
        msg = (f"bracket on transaction {txn_id} (expert {expert_id}, {symbol}): declared side {side} "
               f"but net filled qty is {net:g}; the bracket would close the other way")
        if self.shared_by_experts:
            raise BracketSideMismatch(msg)
        logged = self.__dict__.setdefault("_bracket_side_mismatch_logged", set())
        if txn_id not in logged:
            logged.add(txn_id)
            logger.error(f"[backtest] {msg} (single-expert run: continuing with the net-sign close)")

    # ---------------------------------------------------------------------------------------------
    # The ENTRY'S OWN FILL BAR (review 2026-11-09)
    #
    # A MARKET entry decided on clock D fills at the OPEN of next_bar(D). Its transaction is still
    # WAITING when the per-bar bracket pass above runs (that pass reads OPENED transactions only),
    # the WAITING -> OPENED roll comes after refresh_orders, and the NEXT pass tests the bar after
    # that. So the remainder of the fill bar (open -> high/low/close) was never tested against the
    # entry's stop / target, while live the protective legs rest at the broker from the fill and
    # trigger on that same bar. On the daily clock that is the whole first session; on the 5-minute
    # clock one 5-minute bar. The backtest was optimistic exactly where a fresh entry is stopped out
    # on day one.
    #
    # The fix runs the SAME bracket function (same _evaluate_fill gap/slippage rules, same SL-first
    # rule on a bar that spans both levels) once more, after the roll, for the transactions whose
    # entry filled on that pass, against the bar the entry filled on (``next_bar(fill as_of)``,
    # recorded at the fill so a roll at a later clock can never test a later bar). Nothing past the
    # fill bar is read. ``same_bar_close`` fills AT the bar's close, so it has no remainder to test.
    # ---------------------------------------------------------------------------------------------
    @property
    def fill_bar_exit_counters(self) -> Dict[str, int]:
        """How many trades the fill-bar pass closed (``results["fill_bar_exits"]``)."""
        return self.__dict__.setdefault(
            "_fill_bar_exit_counters", {"exits_on_fill_bar": 0, "stop_loss": 0, "take_profit": 0})

    def _note_entry_fill_bar(self, order, as_of) -> None:
        """Remember that ``order`` OPENED its transaction on the bar after ``as_of`` (equity entry,
        next-bar-open fill), so ``refresh_transactions`` tests that bar's remainder after the roll.
        A scale-in on an already OPENED transaction is not noted: the per-bar pass tested it."""
        if self._cfg["fill_model"] == "same_bar_close":
            return
        txn = get_instance(Transaction, order.transaction_id)
        if txn is None or txn.status != TransactionStatus.WAITING:
            return
        if not txn.take_profit and not txn.stop_loss:
            return
        self.__dict__.setdefault("_entry_fill_bar_pending", {})[order.transaction_id] = as_of

    def _apply_fill_bar_brackets(self) -> bool:
        """Test each transaction noted by ``_note_entry_fill_bar`` against the remainder of its
        entry's fill bar, through ``_apply_bracket_exits`` (one code path). Returns whether any
        closed. Run after the WAITING -> OPENED roll; consumes the pending set."""
        pending = self.__dict__.pop("_entry_fill_bar_pending", None)
        if not pending:
            return False
        by_clock: Dict[Any, set] = {}
        for txn_id, fill_as_of in pending.items():
            by_clock.setdefault(fill_as_of, set()).add(txn_id)
        closed_any = False
        for fill_as_of in sorted(by_clock):
            if self._apply_bracket_exits(fill_as_of, only_txn_ids=by_clock[fill_as_of]):
                closed_any = True
        return closed_any

    def refresh_transactions(self) -> bool:
        """Roll order state into transactions, then fix ``open_date``/``close_date`` to sim time.

        The inherited lifecycle stamps BOTH ``open_date`` (on WAITING->OPENED) and
        ``close_date`` (on close) with ``datetime.now(timezone.utc)`` (WALL clock). In a
        backtest the simulated clock is years off wall time, so a wall-clock timestamp
        corrupts any as-of date math:

          * a wall-clock ``open_date`` collapses ``days_opened`` to ~0 forever, so a
            ``days_opened > N`` exit rule (and the optimization plan's time-exit) NEVER fires;
          * a wall-clock ``close_date`` corrupts the days-since-last-close cooldown.

        After the inherited roll we re-stamp:
          * ``open_date`` of every transaction OPENED (or already closed) on THIS bar to its
            entry order's simulated fill bar (``_fill_dates[entry.id]``);
          * ``close_date`` of every transaction CLOSED on THIS bar to the current sim clock
            (the closing leg fills on the current bar; ``refresh_orders`` ran just before).

        Between the roll and the re-stamp, a transaction OPENED by this roll is tested against the
        remainder of its entry's fill bar (``_apply_fill_bar_brackets``); when that closes one, the
        roll runs once more so the transaction is CLOSED on this same bar, as live would be.
        """
        ok = super().refresh_transactions()
        if self._apply_fill_bar_brackets():
            ok = super().refresh_transactions() and ok
        sim_now = self._price.now()

        # ---- open_date: re-stamp to the entry's SIM fill bar (overwrite wall-clock). ----
        open_stamped = self._stamped_open_ids
        for txn in self._open_date_unstamped_transactions():
            if txn.id in open_stamped:
                continue
            entry = self._entry_order_for_transaction(txn)
            fill_date = self._fill_dates.get(entry.id) if (entry is not None and entry.id is not None) else None
            if fill_date is None:
                # Entry not filled yet (or no fill date recorded) — leave the inherited value
                # and retry next bar once the fill lands.
                continue
            open_stamped.add(txn.id)
            txn.open_date = fill_date
            update_instance(txn)

        # ---- close_date: re-stamp CLOSED transactions to the current sim bar. ----
        stamped = self._stamped_closed_ids
        for txn in self._closed_transactions():
            if txn.id in stamped:
                continue  # already re-stamped on an earlier bar.
            stamped.add(txn.id)
            # A transaction closes when its closing order fills on THE CURRENT bar (refresh_orders
            # ran just before this), so the simulated close_date is the current clock — no per-txn
            # order lookup needed.
            txn.close_date = sim_now
            update_instance(txn)
        return ok

    def _open_date_unstamped_transactions(self) -> List[Transaction]:
        """OPENED or CLOSED transactions whose open_date has not yet been sim-stamped.

        Includes CLOSED as well as OPENED so a transaction that opens AND closes between two
        of our passes still gets its open_date corrected (the close pass no longer touches it).
        Filters already-stamped ids in SQL so the scan stays cheap on long runs.
        """
        from ba2_common.core.types import TransactionStatus

        return transactions_where(
            statuses=[TransactionStatus.OPENED, TransactionStatus.CLOSED],
            exclude_ids=(self._stamped_open_ids or None))

    def _closed_transactions(self) -> List[Transaction]:
        """CLOSED transactions not yet re-stamped (single-account backtest DB).

        Filters out already-stamped ids in SQL so the scan returns only the few freshly-closed
        rows each bar instead of every accumulated closed transaction.
        """
        from ba2_common.core.types import TransactionStatus

        return transactions_where(
            status=TransactionStatus.CLOSED,
            exclude_ids=(self._stamped_closed_ids or None))

    def get_dividends(
        self,
        symbol: Optional[str] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> List[Dict]:
        """v1: no dividend simulation. Returns []."""
        return []

    def get_filled_trades(
        self,
        symbol: Optional[str] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> List[Dict]:
        """Filled-trade history derived from executed ``TradingOrder`` rows."""
        executed = OrderStatus.get_executed_statuses()
        trades: List[Dict] = []
        for o in self.get_orders():
            if o.status not in executed:
                continue
            qty = o.filled_qty if o.filled_qty else o.quantity
            if not qty:
                continue
            if symbol is not None and o.symbol != symbol:
                continue
            trades.append(self._order_to_trade(o, qty))
        return trades

    def get_round_trip_trades(self, *, option_records: bool = True) -> List[Dict[str, Any]]:
        """Pair opening fills with their closing fills into round-trip trades with realised P&L.

        ``get_filled_trades`` returns one row per FILLED order (opens AND closers separately),
        which has no round-trip P&L — so trade-quality metrics (win_rate, profit_factor,
        expectancy, best/worst trade) are all zero. This method instead groups FILLED orders by
        their ``transaction_id`` and produces ONE row per transaction.

        Entries vs exits are classified by SIDE, not by ``depends_on_order``: the OPENING order
        is the EARLIEST-filled order in the transaction (you cannot close before you open) and
        its side is the ``opening_side``. Then:

          * ENTRIES = same-side fills (the open + any rebalance ADDs);
          * EXITS   = opposite-side fills — this covers BOTH plain market sells (FactorRanker
            rebalance/stop closers, ``depends_on_order IS NULL``) AND dependent TP/SL/OCO legs.
            Classifying by ``depends_on_order`` instead would mis-read a plain closing sell as
            an entry and drop the transaction into the ``open_at_end`` branch with garbage.
          * entry/exit price = quantity-weighted average ``open_price`` over each side; ``size``
            is the realised (exit) quantity; pnl = (exit_px - entry_px) * size * dir - commissions.
          * a transaction with NO exit fill is still OPEN at run end -> marked-to-market at the
            symbol's last available price (``exit_reason='open_at_end'``) so its unrealised P&L
            is counted (otherwise a run that ends mid-trade would understate performance).

        ``_exit_reason`` (called on the LATEST exit fill) returns ``"exit"`` for a plain market
        sell (no limit/stop), and ``take_profit``/``stop_loss`` for an OCO/TP/SL leg by the
        nearest price level. This is an APPROXIMATION for scaled add/reduce (one weighted-avg
        round-trip row per transaction) and EXACT for the dominant buy-once / sell-once case.
        That guess is for EQUITY rows only: an OPTION row's ``exit_reason`` is the ``trigger``
        recorded on its latest exit fill's ``exit_record`` (``OptionCloseReason``, plan Part
        C3), and ``"unrecorded"`` -- logged at ERROR -- when a close reached the book without
        one. Option rows also carry the option trade record (``_attach_option_records``) --
        unless ``option_records`` is False (a GA fitness trial, see
        ``results.require_option_trade_records``), in which case they keep exactly the
        pre-record keys. The records never feed a number in the row, so P&L, dates and
        ``exit_reason`` are identical either way.

        Rows carry the field names ``results._trade_row`` maps (entry_time/exit_time/direction/
        entry_price/exit_price/size/pnl/pnl_pct/bars_held/exit_reason).
        """
        executed = OrderStatus.get_executed_statuses()
        commission = float(self._cfg["commission_per_trade"])

        def _fill_key(o):
            """Sort key for fill ordering.

            Order by simulated fill date; when a fill date is missing, fall back to ``o.id``
            (a monotonic insertion counter). The first tuple element separates rows that HAVE a
            fill date (0) from those that do not (1) so the two cases never compare a datetime
            against an id, while keeping ``id`` as the stable tiebreaker within each group.
            """
            fd = self._fill_dates.get(o.id) if o.id is not None else None
            oid = o.id or 0
            return (0, fd, oid) if fd is not None else (1, oid, oid)

        # Group FILLED orders (with a usable price) into round-trips. For a MULTI-LEG option
        # spread (strangle/straddle/spread) each leg is its own per-contract round-trip: the legs
        # share ONE transaction but trade DIFFERENT contracts, so grouping the whole transaction
        # together (and using the PARENT's net-credit ``symbol``/``open_price``) produced one
        # garbage row per spread — the reported entry~0 / pnl=-market*100*qty defect. The group key
        # is therefore ``(transaction_id, contract_symbol)`` for an option leg carrying a contract,
        # and ``(transaction_id, None)`` for single-leg options + equities. The multi-leg PARENT
        # (asset_class OPTION, NO contract_symbol, net-only) lands alone under ``(txn, None)`` and
        # is dropped below (it moves no cash; its legs carry the real P&L).
        by_group: Dict[tuple, List[Any]] = {}
        all_orders = self.get_orders()
        for o in all_orders:
            if o.transaction_id is None:
                continue
            if o.status not in executed or not (o.filled_qty or o.quantity):
                continue
            if not o.open_price and o.open_price != 0.0:
                continue
            is_option_leg = (
                getattr(o, "asset_class", None) == AssetClass.OPTION
                and bool(getattr(o, "contract_symbol", None))
            )
            key = (o.transaction_id, o.contract_symbol) if is_option_leg else (o.transaction_id, None)
            by_group.setdefault(key, []).append(o)

        trades: List[Dict[str, Any]] = []
        #: id(trade row) -> (entry-record carrier, exit-record carrier) for OPTION rows only;
        #: resolved into row keys after the final sort (see ``_attach_option_records``).
        option_carriers: Dict[int, tuple] = {}
        # The parent lookup the record carriers need -- built only when an option order is in
        # the book, so an equity run pays nothing for it.
        by_id = ({o.id: o for o in all_orders if o.id is not None}
                 if any(getattr(o, "asset_class", None) == AssetClass.OPTION for o in all_orders)
                 else {})
        unrecorded_exits: List[str] = []
        for (txn_id, _grp_contract), orders in by_group.items():
            if not orders:
                continue
            # Drop a lone multi-leg PARENT group (option, no contract, net-only): its legs carry
            # the real per-contract P&L, so a parent-only group is not a real round-trip.
            if all(
                getattr(o, "asset_class", None) == AssetClass.OPTION
                and not getattr(o, "contract_symbol", None)
                for o in orders
            ):
                continue
            # A worthless-close leg has open_price 0 on BOTH sides after netting; keep it (it is a
            # real, fully-realised round-trip) — the ``!= 0.0`` guard above already let it through.
            # The opening order is the earliest-filled one; its side opens the position.
            orders_by_fill = sorted(orders, key=_fill_key)
            opening = orders_by_fill[0]
            opening_side = opening.side
            entries = [o for o in orders if o.side == opening_side]
            exits = [o for o in orders if o.side != opening_side]
            if not entries:
                continue

            def _wavg(group):
                """(quantity-weighted avg open_price, total qty) over a group of fills."""
                tot_qty = sum(abs(float(o.filled_qty or o.quantity or 0.0)) for o in group)
                if tot_qty <= 0:
                    return None, 0.0
                wsum = sum(
                    float(o.open_price) * abs(float(o.filled_qty or o.quantity or 0.0))
                    for o in group
                )
                return wsum / tot_qty, tot_qty

            entry_px, entry_qty = _wavg(entries)
            if entry_px is None or entry_qty <= 0:
                continue
            is_long = opening_side == OrderDirection.BUY
            direction = 1.0 if is_long else -1.0
            entry_dt = min(
                (self._fill_dates.get(o.id) for o in entries if self._fill_dates.get(o.id) is not None),
                default=None,
            )

            if exits:
                exit_px, exit_qty = _wavg(exits)
                size = exit_qty
                exits_by_fill = sorted(exits, key=_fill_key)
                last_exit_fill = exits_by_fill[-1]
                exit_dt = max(
                    (self._fill_dates.get(o.id) for o in exits if self._fill_dates.get(o.id) is not None),
                    default=None,
                )
                if _is_option_row(opening):
                    # OPTION ROWS READ THE RECORDED TRIGGER (plan Part C3), never the price-
                    # proximity guess below -- which labelled a single-leg stop-loss close
                    # "take_profit" (it had only a limit price) and a DTE exit likewise.
                    exit_carrier = _record_carrier(last_exit_fill, "exit_record", by_id)
                    exit_reason = _recorded_trigger(exit_carrier)
                    if exit_reason is None:
                        exit_reason = "unrecorded"
                        unrecorded_exits.append(str(opening.contract_symbol))
                else:
                    exit_reason = self._exit_reason(last_exit_fill, exit_px)
            else:
                # Still open at run end: mark-to-market at the last available price.
                size = entry_qty
                if (
                    getattr(opening, "asset_class", None) == AssetClass.OPTION
                    and getattr(opening, "contract_symbol", None)
                    and self._options is not None
                ):
                    # OPTION leg: ``opening.symbol`` is the UNDERLYING, so ``close_at``
                    # would record the share price as the exit (the run-782 NVDA defect:
                    # 200.09 spot instead of the 0.10 premium close). Mark at the
                    # contract's premium close via the same ``_options.get_bar`` path the
                    # equity curve's option MTM uses. No premium bar -> the
                    # intrinsic-floored entry premium (the block immediately below), and
                    # NEVER the underlying close. (Pre-F2 this line read "entry premium
                    # (breakeven)" flat; review 2026-08-30 F2 replaced that with the floor
                    # and the wording is corrected here to match what runs.)
                    # Guarded like the equity-curve mark: a bar in another share basis than
                    # the held lot's is a different contract reusing the OCC string (Task 1a).
                    bar = self._option_bar(opening.contract_symbol)
                    exit_px = bar["close"] if bar and bar.get("close") is not None else None
                    if exit_px is None:
                        # No premium bar at run end: the same intrinsic-floored fallback
                        # the equity curve's mark uses (review 2026-08-30 F2 twin) —
                        # max(intrinsic, entry premium), so a deep-ITM short still open
                        # at run end books its liability instead of a break-even row.
                        # Entry premium remains the mark when strike / right / spot are
                        # unresolvable (the fix is for the no-OPTION-bar case, not the
                        # no-equity-bar case).
                        intr = upper = None
                        if opening.strike is not None and opening.option_type is not None:
                            und = getattr(opening, "underlying_symbol", None) or opening.symbol
                            spot = self._lot_spot(opening.contract_symbol, und)
                            if spot is not None:
                                intr, upper = self._no_arb_premium_bounds(
                                    opening.strike,
                                    opening.option_type == OptionRight.CALL,
                                    spot,
                                )
                        if intr is not None:
                            # Floor at intrinsic AND cap at the upper bound (fast-follow
                            # to F2: a collapsed underlying must not leave the entry
                            # debit standing as an above-no-arb break-even mark). With
                            # spot resolved the upper bound always resolves too.
                            exit_px = min(max(float(entry_px), intr), upper)
                        else:
                            logger.warning(
                                "[backtest] round-trip recorder: no premium bar for open option "
                                "%s at run end (%s) and no resolvable intrinsic — marking "
                                "open_at_end at the entry premium.",
                                opening.contract_symbol,
                                self._as_of_date(),
                            )
                            exit_px = entry_px
                else:
                    # VALUATION (not a fill): forward-fill the last KNOWN close, exactly like the
                    # equity curve's MTM. ``close_at`` needs an EXACT bar on the run-end clock, but
                    # the clock is the UNION of every symbol's timestamps — a held symbol whose data
                    # ends EARLY (delisted/stale cache) has no bar there, so close_at returned None
                    # and the fallback stamped exit=entry, silently zeroing real unrealised P&L that
                    # the equity curve had already counted (the 2026-08-05 ED full-window $4.3k gap).
                    exit_px = self._price.close_asof(opening.symbol)
                    if exit_px is None:
                        exit_px = entry_px  # never priced after entry -> flat (near-zero trade)
                exit_dt = self._price.now()
                exit_reason = "open_at_end"
                exit_carrier = None

            # ONE commission PER FILL -- exactly what the cash ledger charged (``_apply_fill`` /
            # ``_apply_option_fill``: ``self._cash -= commission`` once per fill). The old flat
            # ``commission * 2`` (or * 1 on the open_at_end branch) assumed every round-trip was
            # a single buy + a single sell, so any transaction with MORE fills -- a rebalance ADD,
            # a scaled/partial exit, a multi-fill open still held at run end -- was undercharged
            # in the trade rows while the equity curve had already paid the real amount. A
            # one-sided error: it can only ever flatter the reported P&L, never penalise it.
            # ...but ONLY the fills that actually paid one. Settlement / assignment / forced
            # liquidation records (``_record_option_expiry_close``, ``_open_assigned_stock_
            # transaction``, ``_record_stock_liquidation_close``) are book-keeping rows written
            # AFTER cash moved without a commission; they carry ``SYNTHETIC_FILL_KEY`` in
            # ``order.data``. Charging them overcharged the rows against the cash ledger.
            # (The post-assignment ``assignment_liquidation`` pays a commission in cash and
            # is written WITHOUT the flag, so its row is charged here like any fill.)
            comm = commission * sum(
                1 for o in (*entries, *exits)
                if not (isinstance(o.data, dict) and o.data.get(SYNTHETIC_FILL_KEY)))

            # Options quote premium PER SHARE but a contract controls ``multiplier`` (100)
            # shares, so realised option P&L scales by the contract multiplier. The NULL fallback
            # must be 100 -- the same fallback the cash ledger (``_apply_option_fill``), the MTM
            # equity curve and every other option site uses. It was ``or 1`` here alone, so a
            # NULL-multiplier option round-trip booked P&L 100x too small against an equity curve
            # that had already moved by the full 100x amount. Equity entries are not options ->
            # ``else 1`` is CORRECT and must stay (shares have no contract multiplier).
            mult = (
                (opening.multiplier or 100)
                if getattr(opening, "asset_class", None) == AssetClass.OPTION
                else 1
            )
            gross = (exit_px - entry_px) * size * direction * mult
            pnl = gross - comm
            # P&L % = realised dollar P&L (commission included) as a fraction of ACCOUNT EQUITY at
            # the time the position opened — the trade's true impact on the account, NOT the bare
            # price move (exit/entry). The price-ratio form ignored commission (so a +0.8% price
            # move with a net loss showed green) and size, and made a microcap's 90x price return
            # dominate Best-Trade though it barely moved the account. Equity-at-entry keeps the sign
            # consistent with ``pnl`` and makes Best/Worst/Expectancy account-relative.
            equity_at_entry = self._equity_at(entry_dt)
            pnl_pct = (pnl / equity_at_entry * 100.0) if equity_at_entry else 0.0
            bars_held = self._bars_between(entry_dt, exit_dt)
            row = {
                    "symbol": opening.symbol,
                    "entry_time": entry_dt,
                    "exit_time": exit_dt,
                    "direction": "buy" if is_long else "sell",
                    "entry_price": entry_px,
                    "exit_price": exit_px,
                    "size": size,
                    # PUBLISH the contract multiplier the P&L above used (100 for an option,
                    # 1 for equity). Without it every downstream consumer that rebuilds "the
                    # capital deployed in this trade" from entry_price x size is 100x too small
                    # for an option -- which is exactly what the results profit cap and the
                    # monte-carlo spread-stress notional were doing. No consumer should have to
                    # re-derive it from asset_class.
                    #
                    # ONE key, carrying the EXACT multiplier ``pnl`` above was computed with.
                    # This literal used to list "multiplier" twice (``float(mult)`` here and
                    # ``mult`` at the end); a dict literal keeps the FIRST key's POSITION and
                    # the LAST value, so the row always held ``mult`` in this slot -- which is
                    # what it holds now, byte for byte.
                    "multiplier": mult,
                    "pnl": pnl,
                    "pnl_pct": pnl_pct,
                    "bars_held": bars_held,
                    "exit_reason": exit_reason,
                    # Only set for option legs; lets a post-hoc consumer (intraday_drawdown)
                    # look up delta/underlying bars without re-deriving them from the order set.
                    "contract_symbol": getattr(opening, "contract_symbol", None),
                    "underlying_symbol": getattr(opening, "underlying_symbol", None),
                    # WHAT THE CONTRACT IS, published rather than left to be parsed back out
                    # of the OCC string. The opening order carries all three as real columns
                    # (models.py: option_type / strike / expiry), so a reader -- the trade
                    # list, an export, an analysis notebook -- never has to slice
                    # "AAPL240119C00150000" and get the strike's implied 3 decimal places
                    # wrong. ``None`` on every equity row, which is what tells the two apart.
                    "option_type": (opening.option_type.value
                                    if getattr(opening, "option_type", None) is not None
                                    else None),
                    "strike": getattr(opening, "strike", None),
                    "expiry": (opening.expiry.isoformat()
                               if getattr(opening, "expiry", None) is not None else None),
                    # The STRUCTURE this row belongs to. Rows are per-LEG (see the group key
                    # above), but a multi-leg spread is ONE economic bet: results.py's profit
                    # cap re-joins the legs on this id so a condor is capped on its NET P&L
                    # against its NET cost, not leg-by-leg (which capped the winning leg while
                    # leaving the losing one, scoring a max-profit condor NEGATIVE).
                    "transaction_id": txn_id,
            }
            # The share basis the ENTRY traded in (the opening fill's day) -- only on option rows
            # of a run with a split basis, so equity rows and basis-less runs keep their exact
            # shape. results.py's intraday refinement prices the trade's 5m path in it.
            basis_k = self._option_fill_basis.get(getattr(opening, "id", None))
            if basis_k is not None:
                row["option_basis_factor"] = basis_k
            # A lot re-keyed at a split (Task 1b): its rows were rewritten into the ADJUSTED
            # contract's units (qty x k, premium / k), so entries and exits above are all in one
            # unit and ``pnl`` is exact. The row is STATED in the ORIGINAL contract's units --
            # the contract the entry traded, its strike, its entry basis (option_basis_factor,
            # the intraday refinement's factor) and the contract ``delta_at_entry`` reads
            # before the split -- with the adjusted exit kept in ``split_rekey``. Scaling price
            # by k and size by 1/k leaves (exit - entry) x size unchanged.
            rekey = ((getattr(opening, "data", None) or {}).get("split_rekey")
                     if _is_option_row(opening) else None)
            if rekey:
                k = float(rekey["ratio"])
                row["split_rekey"] = {
                    "date": rekey["date"], "ratio": rekey["ratio"],
                    "from_contract": rekey["from_contract"],
                    "to_contract": opening.contract_symbol,
                    "from_strike": rekey["from_strike"], "to_strike": opening.strike,
                    "entry_price": entry_px, "exit_price": exit_px, "size": size,
                }
                if row["symbol"] == opening.contract_symbol:
                    row["symbol"] = rekey["from_contract"]
                row["contract_symbol"] = rekey["from_contract"]
                row["strike"] = rekey["from_strike"]
                row["entry_price"] = entry_px * k
                row["exit_price"] = exit_px * k
                row["size"] = size / k
            # The protective levels as they stood AFTER the entry fill (what the bracket test
            # enforced) next to the pre-fill ones: equity rows of a transaction that carried
            # levels at its fill, nothing else (option rows and level-less rows keep their shape).
            rb = self.__dict__.get("_fill_rebase_records", {}).get(txn_id)
            if rb is not None and not _is_option_row(opening):
                row["stop_loss_at_fill"] = rb["stop_loss"]
                row["take_profit_at_fill"] = rb["take_profit"]
                row["stop_loss_pre_fill"] = rb["stop_loss_pre_fill"]
                row["take_profit_pre_fill"] = rb["take_profit_pre_fill"]
                row["fill_reference_price"] = rb["reference_price"]
            trades.append(row)
            if option_records and _is_option_row(opening):
                option_carriers[id(row)] = (
                    _record_carrier(opening, "entry_record", by_id), exit_carrier)
        # Deterministic order: by entry time then symbol.
        trades.sort(key=lambda t: (str(t["entry_time"]), t["symbol"]))
        if option_carriers and option_records:
            _attach_option_records(trades, option_carriers)
        if unrecorded_exits:
            # Never silent: an option close that reached the book without an exit_record is
            # a close path that bypassed the shared record, and its row says so.
            logger.error(
                "[backtest] round-trip recorder: %d option leg exit(s) carry no exit_record "
                "(exit_reason='unrecorded'): %s", len(unrecorded_exits),
                ", ".join(sorted(set(unrecorded_exits))[:20]))
        return trades

    def _exit_reason(self, exit_order, fill_px: float) -> str:
        """Classify an OCO/TP/SL exit fill as take_profit / stop_loss by nearest price level.

        EQUITY ROWS ONLY. Option rows read their recorded ``exit_record`` trigger instead: a
        close_option ticket is a limit order with no stop, so this guess labelled every option
        close -- stop-loss and DTE exits included -- ``take_profit``."""
        if exit_order.comment in ("suspension_liquidation", "delisting_liquidation", "delisting_worthless",
                                  "delisting_cash_merger"):
            return exit_order.comment                   # the exchange-suspension close names itself
        tp = exit_order.limit_price
        sl = exit_order.stop_price
        if tp is not None and sl is not None:
            return "take_profit" if abs(fill_px - tp) <= abs(fill_px - sl) else "stop_loss"
        if tp is not None:
            return "take_profit"
        if sl is not None:
            return "stop_loss"
        return "exit"

    def _equity_at(self, as_of: Optional[datetime]) -> float:
        """Account equity (net liquidating value) at/just-before ``as_of`` — the capital base a
        trade opened then was sized against. Bisects the ascending snapshot dates (O(log n)).
        Falls back to the first snapshot (initial capital) for a pre-curve entry, or the live
        equity if no snapshots exist yet."""
        snaps = self._equity_snapshots
        if not snaps:
            return self.equity()
        if as_of is None:
            return snaps[0]["net_liquidating_value"]
        idx = bisect.bisect_right(self._snapshot_dates, as_of) - 1
        if idx < 0:
            idx = 0
        return snaps[idx]["net_liquidating_value"]

    def _bars_between(self, start: Optional[datetime], end: Optional[datetime]) -> int:
        """Number of equity-curve bars between two simulated timestamps (>=0)."""
        if start is None or end is None:
            return 0
        # _snapshot_dates is ascending (appended in clock order), so the count of snapshots in
        # [start, end] is a bisect window (O(log n)) — not a full scan per trade.
        dates = self._snapshot_dates
        n = bisect.bisect_right(dates, end) - bisect.bisect_left(dates, start)
        return max(n - 1, 0)

    def get_balance_history(
        self,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> List[Dict]:
        """The equity curve: the per-bar snapshots appended by ``snapshot_equity``."""
        snaps = list(self._equity_snapshots)
        if start_date is not None:
            snaps = [s for s in snaps if s["date"] >= start_date]
        if end_date is not None:
            snaps = [s for s in snaps if s["date"] <= end_date]
        return snaps

    # ======================================================================
    # Fractional-share eligibility: from DISK, never a broker
    # ======================================================================
    def _fetch_fractionable(self, symbols: List[str]) -> Dict[str, Optional[bool]]:
        """OVERRIDE: answer from the prewarmed file, never a network call.

        The inherited default asks ``get_symbol_margin_info`` -- a broker round-trip a
        backtest cannot make and must not try to. ``fractionable_store`` holds the broker's
        answer as ``ba2-test prewarm`` last fetched it; a symbol it does not list comes back
        absent, which ``get_fractionable`` records as unknown and the share grid sizes in
        WHOLE shares. So a backtest with no warm file sizes exactly as it did before
        fractional support -- only an expert that opted in AND a warm file together
        produce a fractional trade.

        The inherited ``get_fractionable`` still wraps this, so its per-instance cache
        applies as well; the underlying read is memoised per process on the file's mtime,
        so thousands of trials parse it once.
        """
        from ba2_common.core.fractionable_store import load_fractionable_map
        stored = load_fractionable_map()
        return {symbol: stored[symbol] for symbol in symbols if symbol in stored}

    # ======================================================================
    # The critical gotcha: defeat the inherited wall-clock price cache
    # ======================================================================
    def get_instrument_current_price(self, symbol_or_symbols, price_type: str = "bid"):
        """OVERRIDE: bypass the inherited _GLOBAL_PRICE_CACHE (wall-clock TTL).

        The virtual backtest clock moves far faster than wall time, so the inherited
        TTL cache would treat a price fetched on virtual day N as "fresh" on day N+5,
        leaking stale/look-ahead prices across bars. We delegate straight to the impl
        (the engine ALSO pops the per-account cache each bar as belt-and-braces).
        """
        return self._get_instrument_current_price_impl(symbol_or_symbols, price_type=price_type)

    # ======================================================================
    # Option basis: split-ADJUSTED book -> AS-TRADED option path (plan Part E)
    #
    # Every option store holds strikes and premiums as traded; this account's closes and
    # share counts are FMP split-adjusted (the equity book is untouched by any of this).
    # The option path converts through the methods below and nowhere else.
    # ======================================================================
    #: Class default so a double built with ``__new__`` (no ``__init__``) is the identity too.
    _split_basis = None
    _suspension_events: Dict[str, Any] = {}
    #: Same, for ``records_option_trades``: a ``__new__`` double records fully, like a fixture.
    _option_trade_records = True

    #: Where this account's option greeks come from (OptionsAccountInterface; recorded on every
    #: leg of an option entry_record): Black-Scholes inverted from the as-of bar's close
    #: (``option_greeks`` in the stores' build / the parquet reader's ``greeks_tuple``).
    OPTION_GREEKS_SOURCE = "bs_from_close"

    def _as_traded_factor(self, symbol: str, day=None) -> float:
        """``as_traded_factor(symbol, day)`` of the run's split basis (day = the bar's date
        by default). 1.0 with no basis (equity-only / fixture accounts)."""
        if self._split_basis is None:
            return 1.0
        return float(self._split_basis.factor(symbol, self._as_of_date() if day is None else day))

    def option_basis_price(self, symbol: str, adjusted_price, day=None):
        """An adjusted price of ``day`` (default: this bar) in the as-traded basis. None stays
        None; a factor of 1 returns the very same value."""
        if adjusted_price is None:
            return None
        k = self._as_traded_factor(symbol, day)
        return adjusted_price if k == 1.0 else float(adjusted_price) * k

    def records_option_trades(self) -> bool:
        """OVERRIDE (OptionsAccountInterface): the run's stated ``option_trade_records``."""
        return self._option_trade_records

    def get_option_underlying_price(self, symbol: str, price_type: Optional[str] = None):
        """OVERRIDE (OptionsAccountInterface, plan Part E2): the bar's close x the as-traded
        factor -- the spot the option builders select strikes against."""
        if price_type is None:
            px = self.get_instrument_current_price(symbol)
        else:
            px = self.get_instrument_current_price(symbol, price_type)
        return self.option_basis_price(symbol, px)

    def equity_shares_per_option_share(self, underlying: str) -> float:
        """OVERRIDE (plan Part E3): adjusted book shares per as-traded share on this bar."""
        return self._as_traded_factor(underlying)

    def _option_spot_asof(self, underlying: str) -> Optional[float]:
        """The underlying's close on this bar -- or its last known close -- in the AS-TRADED
        basis: the option path's valuation spot (intrinsic marks, no-arb bounds, naked
        margin, the run-end intrinsic floor). A forward-filled close is converted with the
        factor of ITS OWN date. Without a split basis it is the old read, unchanged."""
        spot = self._price.close_at(underlying)
        if self._split_basis is None:
            return spot if spot is not None else self._price.close_asof(underlying)
        if spot is not None:
            return self.option_basis_price(underlying, spot)
        dated = self._price.close_asof_dated(underlying)
        if dated is None:
            return None
        return self.option_basis_price(underlying, dated[0], dated[1])

    # ----------------------------------------------------------------------
    # A HELD lot's basis (plan 2026-09-24 Task 1a)
    #
    # Everything above converts with the factor of the bar being read -- right for what is
    # being SELECTED or OPENED today, wrong for a lot opened before a split and still held
    # after it: its strike is in the basis it traded in, so its spot is
    # ``adjusted close x lot.basis_factor``. And a bar under its OCC string on a day in
    # another basis is not its bar at all (the string is reused by another contract after
    # the split, Task 0: AAPL201016P00250000 0.49 on 08-28, 120.40 on 08-31).
    # ----------------------------------------------------------------------
    def _lot_has_basis(self, lot: Optional[_OptionLot]) -> bool:
        """``lot`` is HELD and carries a recorded basis, on a run with a split basis."""
        return (self._split_basis is not None and lot is not None and lot.qty != 0
                and lot.basis_factor is not None)

    def _held_lot_with_basis(self, contract_symbol: str) -> Optional[_OptionLot]:
        """The HELD lot for ``contract_symbol`` when it carries a recorded basis on a run
        with a split basis -- else None (the caller then keeps the bar's own factor)."""
        lot = self._option_positions.get(contract_symbol)
        return lot if self._lot_has_basis(lot) else None

    def _lot_basis_differs(self, lot: _OptionLot, day) -> bool:
        """PURE: ``day`` is in another share basis than the one ``lot`` traded in."""
        if self._split_basis is None or lot.basis_factor is None or not lot.underlying:
            return False
        return self._as_traded_factor(lot.underlying, day) != lot.basis_factor

    def _report_split_crossing(self, lot: _OptionLot, day) -> None:
        """Log -- ONCE per lot, at WARNING -- that ``lot`` is held across a split.

        Only a ``day`` AFTER the lot's basis day is a crossing. A day BEFORE it (a lot whose
        premium was read on the NEXT bar while the fill is booked at the clock's) is not
        this lot's bar either, but nothing about the lot has crossed anything: DEBUG only."""
        if lot.basis_date is not None and day < lot.basis_date:
            logger.debug(
                "[backtest] option lot %s: %s precedes its basis day %s (basis x%g); that "
                "day's bar is not this lot's.", lot.contract_symbol, day, lot.basis_date,
                lot.basis_factor)
            return
        key = (lot.contract_symbol, lot.basis_date)
        if key in self._split_crossed_lots:
            return
        self._split_crossed_lots.add(key)
        k = self._as_traded_factor(lot.underlying, day)
        basis_of = getattr(self._split_basis, "basis_of", None)
        sb = basis_of(lot.underlying) if callable(basis_of) else None
        splits = [f"{sp.date.isoformat()} ratio {float(sp.ratio):g}"
                  for sp in (sb.splits if sb is not None else ())
                  if (lot.basis_date is None or lot.basis_date < sp.date) and sp.date <= day]
        logger.warning(
            "[backtest] option lot %s (%+g contract(s) on %s) is held ACROSS A SPLIT: "
            "opened %s in share basis x%g, today %s is basis x%g (split(s): %s). It is "
            "valued in its OWN basis (adjusted close x %g) from now on, and any bar under "
            "its OCC string in the new basis belongs to ANOTHER contract reusing the "
            "string -- it is not used to mark, quote, fill or settle this lot, which "
            "therefore cannot be exited by an order and rides to expiry settlement.",
            lot.contract_symbol, lot.qty, lot.underlying, lot.basis_date,
            lot.basis_factor, day, k, ", ".join(splits) or "not in the calendar",
            lot.basis_factor)

    def _crossed_held_lot(self, contract_symbol: str, day=None) -> bool:
        """True when a HELD lot on ``contract_symbol`` is in another share basis than
        ``day``'s (default: this bar): that day's store rows under the OCC string belong to a
        different contract reusing it after a split. Reports the crossing (once per lot)."""
        if self._split_basis is None:
            return False
        lot = self._option_positions.get(contract_symbol)
        if lot is None or lot.qty == 0:
            return False
        day = self._as_of_date() if day is None else day
        if not self._lot_basis_differs(lot, day):
            return False
        self._report_split_crossing(lot, day)
        return True

    def _option_bar(self, contract_symbol: str, day=None) -> Optional[Dict[str, Any]]:
        """The option store's bar for ``contract_symbol`` on ``day`` (default: this bar) --
        None when a HELD lot on that contract is in another share basis than ``day``'s (the
        bar then belongs to a different contract reusing the OCC string after a split). A
        contract not held, and every day in the lot's own basis, reads the store unchanged."""
        day = self._as_of_date() if day is None else day
        if self._crossed_held_lot(contract_symbol, day):
            return None
        return self._options.get_bar(contract_symbol, day)

    def _lot_spot(self, contract_symbol: str, underlying: str) -> Optional[float]:
        """The valuation spot of a HELD lot in the basis it traded in: this bar's close (or
        the last known one) x ``lot.basis_factor``. The adjusted series is on ONE basis, so a
        forward-filled close needs no factor of its own date here. A contract with no held
        lot, or a lot with no recorded basis, is ``_option_spot_asof`` unchanged -- and so is
        a lot that never crossed a split (its factor is the bar's)."""
        lot = self._held_lot_with_basis(contract_symbol)
        if lot is None:
            return self._option_spot_asof(underlying)
        adj = self._price.close_at(underlying)
        if adj is None:
            adj = self._price.close_asof(underlying)
        if adj is None:
            return None
        # (No crossing report here: this runs several times per lot per bar -- bounds, BS,
        # margin -- and the per-bar mark's ``_option_bar`` read of every held lot reports it.)
        k = lot.basis_factor
        return adj if k == 1.0 else float(adj) * k

    def _lot_equity_factor(self, lot: _OptionLot, k_bar: float) -> float:
        """Adjusted book shares per share the HELD ``lot`` delivers: its own basis factor, or
        ``k_bar`` (the bar's) for a lot with no recorded basis / on a run without one."""
        return lot.basis_factor if self._lot_has_basis(lot) else k_bar

    def lot_basis_price(self, contract_symbol: str, underlying: str, adjusted_price,
                        price_day) -> Optional[float]:
        """An adjusted price of ``price_day`` in the basis of the HELD lot on
        ``contract_symbol`` -- the expiry-settlement spot (``daily_engine._apply_option_expiry``).
        No held lot with a basis: the factor of ``price_day`` itself, as ``option_basis_price``
        always converted it."""
        if adjusted_price is None:
            return None
        lot = self._held_lot_with_basis(contract_symbol)
        if lot is None:
            return self.option_basis_price(underlying, adjusted_price, price_day)
        if self._lot_basis_differs(lot, price_day):
            self._report_split_crossing(lot, price_day)
        k = lot.basis_factor
        return adjusted_price if k == 1.0 else float(adjusted_price) * k

    def pledged_shares_in_equity_units(self, underlying: str, pledged) -> int:
        """OVERRIDE (OptionsAccountInterface): the AS-TRADED ``pledged`` shares in this book's
        adjusted unit, with every held SHORT CALL counted in the basis it was WRITTEN in.

        The base conversion is the bar's factor (``option_shares_in_equity_units``). A call
        written before a split and still held after it delivers its PRE-split share count
        (100 pre-split = 400 adjusted after a 4:1 split), so each such lot adds
        ``contracts x multiplier x (k_lot - k_bar)``. With no such lot (every run without a
        split crossing) this is exactly the base conversion. Rounded UP like the base."""
        base = self.option_shares_in_equity_units(underlying, pledged)
        if self._split_basis is None or not pledged:
            return base
        wanted = (underlying or "").strip().upper()
        today = self._as_of_date()
        k_bar = None
        excess = 0.0
        for lot in self._option_positions.values():
            if lot.qty >= 0 or lot.basis_factor is None:
                continue
            if (lot.underlying or "").strip().upper() != wanted:
                continue
            o = self._lot_order(lot.contract_symbol)
            if o is None or o.option_type != OptionRight.CALL:
                continue
            if o.expiry is not None and o.expiry < today:
                continue      # an expired call pledges nothing (_ledger_shares_pledged_...)
            if k_bar is None:
                k_bar = self._as_traded_factor(underlying)
            if lot.basis_factor == k_bar:
                continue
            excess += abs(float(lot.qty)) * float(lot.multiplier) * (lot.basis_factor - k_bar)
        if excess == 0.0:
            return base
        return int(math.ceil(round(float(pledged) * k_bar + excess, 6)))

    # ----------------------------------------------------------------------
    # Re-key onto the ADJUSTED contract at an integer forward split (plan 2026-09-24 Task 1b)
    #
    # What OCC and the broker do on the ex-date of a k:1 split: every listed contract becomes
    # strike / k, contracts x k, deliverable still 100 shares, carried under the NEW OCC string
    # (Task 0: AAPL200918P00400000 has no bar after 08-28; the adjusted contract trades as
    # AAPL200918P00100000 from 08-31). Task 1a kept such a lot in its own basis, which values it
    # correctly but strands it: no bars, no quotes, no exit by an order. Here the lot AND the
    # order linkage move to the adjusted contract, so marks, quotes, exits and settlement all
    # use the adjusted contract's real bars -- live parity.
    #
    # THE LINKAGE IS THE ORDER ROWS. Every reader of "which contract does this transaction
    # hold" -- the shared close path (CloseOptionAction._resolve_option_order / _close_multi_leg,
    # held_covered_calls), the option conditions (quote vs open_price, strike vs spot, expiry),
    # get_option_positions, _option_transaction_for_contract, _lot_order, the group bounds --
    # reads the executed option TradingOrder rows. A lookup-side mapping would have to be
    # threaded through all of them, most in shared (live) code; rewriting the rows in place
    # (contract/strike/qty x k/prices / k, the originals kept in ``data['split_rekey']``)
    # re-points every one at once and leaves live untouched. Premium x quantity is invariant, so
    # every cash/P&L sum over the rewritten rows is unchanged; the round-trip recorder states the
    # row back in the ORIGINAL contract's units (``get_round_trip_trades``).
    # ----------------------------------------------------------------------
    @staticmethod
    def _adjusted_occ(contract_symbol: str, ratio: int) -> Optional[tuple]:
        """``(adjusted OCC string, adjusted strike)`` of ``contract_symbol`` after a
        ``ratio``:1 split, or None when the string is not an OCC symbol.

        The adjusted strike is strike / ratio ROUNDED HALF-UP TO THE CENT, which is what the
        ThetaData store carries (measured 2026-09-25: ANET 4:1 362.5 -> P00090630 strike 90.63,
        352.5 -> 88.13; TSLA 3:1 815 -> 271.67; no 3-decimal strike field in the store). Decimal
        arithmetic, because float rounding of x.xx5 goes either way."""
        from decimal import Decimal, ROUND_HALF_UP
        if len(contract_symbol) < 16 or contract_symbol[-9] not in "CP":
            return None
        field = contract_symbol[-8:]
        if not field.isdigit():
            return None
        adjusted = (Decimal(field) / 1000 / ratio).quantize(Decimal("0.01"),
                                                            rounding=ROUND_HALF_UP)
        return f"{contract_symbol[:-8]}{int(adjusted * 1000):08d}", float(adjusted)

    def _log_rekey_once(self, key, level: int, fmt: str, *args, refusal: bool = True) -> None:
        """A re-key refusal/deferral is re-evaluated on every bar; explain it ONCE per key --
        and count it once (``option_split_rekey_refusals``) unless it is not a refusal."""
        if key in self._split_rekey_logged:
            logger.debug(fmt, *args)
            return
        self._split_rekey_logged.add(key)
        if refusal:
            self._integrity()["option_split_rekey_refusals"] += 1
        logger.log(level, fmt, *args)

    def apply_split_rekeys(self) -> int:
        """Re-key every held option lot whose underlying split since it opened (Task 1b).

        Called by the engine at the HEAD of every bar, right after the clock moves and before
        any expert reads the book, so the ex-date's marks, quotes and exit rules already see the
        adjusted contract. Returns the number of lots re-keyed on this bar.

        A lot is re-keyed when ``r = lot.basis_factor / factor(today)`` is an integer >= 2 and
        the option store LISTS the adjusted contract today (a row, traded or not). The store is
        asked about TODAY only: a lot whose adjusted contract is not listed yet waits in its own
        basis (Task 1a) and is re-checked on every later bar -- no look-ahead, and ThetaData
        lists a contract every session once it exists (ANET P00092500: 13 rows 12-04..12-20).
        Non-integer (3:2) and reverse splits are never re-keyed and stay on Task 1a. A
        multi-leg structure is re-keyed whole in one bar or not at all."""
        if self._split_basis is None or self._options is None or not self._option_positions:
            return 0
        today = self._as_of_date()
        crossed = [lot for lot in self._option_positions.values()
                   if lot.qty != 0 and lot.basis_date is not None and lot.basis_date < today
                   and self._lot_basis_differs(lot, today)]
        if not crossed:
            return 0
        return self._rekey_crossed_lots(crossed, today)

    def _rekey_plan(self, lot: _OptionLot, today) -> Optional[Dict[str, Any]]:
        """The re-key of ONE crossed lot, or None (logged) when it cannot be re-keyed today."""
        k_today = self._as_traded_factor(lot.underlying, today)
        cs = lot.contract_symbol
        r = lot.basis_factor / k_today
        ri = int(round(r))
        if r < 1.0 or abs(r - ri) > 1e-9 or ri < 2:
            # OCC adjusts these into a NON-STANDARD deliverable (e.g. 150 shares per contract
            # after a 3:2) under a new root the store does not carry: nothing to re-key onto.
            self._log_rekey_once(
                (cs, lot.basis_date, "ratio", k_today), logging.WARNING,
                "[backtest] option lot %s (%+g contract(s)) NOT RE-KEYED: %s split a %s split "
                "(ratio %g, share basis x%g on %s -> x%g today). Only integer forward splits are "
                "re-keyed; OCC turns this one into a non-standard deliverable the store does not "
                "carry. The lot stays in its OWN basis (Task 1a): valued at adjusted close x %g, "
                "no bars, rides to expiry settlement.",
                cs, lot.qty, lot.underlying, "reverse" if r < 1.0 else "non-integer", r,
                lot.basis_factor, lot.basis_date, k_today, lot.basis_factor)
            return None
        adj = self._adjusted_occ(cs, ri)
        if adj is None:
            self._log_rekey_once(
                (cs, lot.basis_date, "occ"), logging.ERROR,
                "[backtest] option lot %s NOT RE-KEYED: not an OCC symbol, so its adjusted "
                "contract cannot be named. It stays in its own basis (Task 1a).", cs)
            return None
        new_symbol, new_strike = adj
        old_strike = int(cs[-8:]) / 1000.0
        o = self._lot_order(cs)
        if o is not None and o.strike is not None and abs(float(o.strike) - old_strike) > 1e-6:
            self._log_rekey_once(
                (cs, lot.basis_date, "strike"), logging.ERROR,
                "[backtest] option lot %s NOT RE-KEYED: its order row says strike %s but the "
                "OCC string says %s -- the book is inconsistent and the adjusted contract cannot "
                "be derived safely. It stays in its own basis (Task 1a).",
                cs, o.strike, old_strike)
            return None
        # The store is read RAW here, not through ``_option_bar``: the question is whether the
        # adjusted contract is LISTED today, and today is post-split, so today's row under the
        # new string IS the adjusted contract (a held lot on the same string would be guarded).
        if self._options.get_bar(new_symbol, today) is None:
            self._log_rekey_once(
                (cs, lot.basis_date, "missing"), logging.WARNING,
                "[backtest] option lot %s (%+g contract(s)) NOT RE-KEYED on %s: its adjusted "
                "contract %s (%d:1 split of %s) is not listed in the option store that day. The "
                "lot stays in its OWN basis (Task 1a) and is re-keyed on the first later bar "
                "that lists %s; if none does, it rides to expiry settlement.",
                cs, lot.qty, today, new_symbol, ri, lot.underlying, new_symbol)
            return None
        return {"lot": lot, "ratio": ri, "new": new_symbol, "new_strike": new_strike,
                "old_strike": old_strike, "k_today": k_today}

    def _row_basis_differs(self, o, today) -> bool:
        """An order row was traded -- or, unfilled, staged -- in another share basis than
        ``today``'s: its recorded fill basis, else the factor of its sim fill date, else of its
        staging day. A row whose basis cannot be told counts as differing (reported, not
        assumed harmless)."""
        underlying = getattr(o, "underlying_symbol", None)
        if not underlying:
            return True
        k_today = self._as_traded_factor(underlying, today)
        k = self._option_fill_basis.get(o.id)
        if k is None:
            day = self._fill_dates.get(o.id)
            if day is not None:
                day = day.date() if hasattr(day, "date") else day
            else:
                day = self._option_order_day.get(o.id)
            if day is None:
                return True
            k = self._as_traded_factor(underlying, day)
        return k != k_today

    def _rekey_crossed_lots(self, crossed: List[_OptionLot], today) -> int:
        """Plan, group, conflict-check and apply the re-key of ``crossed`` (see
        ``apply_split_rekeys``). Nothing is mutated until every check has passed."""
        plans: Dict[str, Dict[str, Any]] = {}
        for lot in crossed:
            if (lot.contract_symbol, lot.basis_date) in self._split_rekey_never:
                continue        # refused for good (see _split_rekey_never): not re-planned
            plan = self._rekey_plan(lot, today)
            if plan is not None:
                plans[lot.contract_symbol] = plan
        if not plans:
            # Nothing re-keyable today (a 3:2 split, an adjusted contract not listed yet): skip
            # the order scan below, which a lot riding on Task 1a would otherwise pay every bar.
            return 0
        crossed_syms = {lot.contract_symbol for lot in crossed}

        # ---- the order linkage: executed option rows of OPENED transactions ----------------
        opened = {t.id: t for t in transactions_where(status=TransactionStatus.OPENED)}
        executed = OrderStatus.get_executed_statuses()
        rows_of: Dict[str, List[TradingOrder]] = {}       # crossed contract -> its rows
        txns_of: Dict[str, set] = {}                      # crossed contract -> txn ids
        txn_contracts: Dict[int, set] = {}                # txn id -> option contracts traded
        parents_of: Dict[int, List[TradingOrder]] = {}    # txn id -> multi-leg parent rows
        target_of = {p["new"]: cs for cs, p in plans.items()}
        foreign: Dict[str, List[int]] = {}                # target string -> other-basis rows
        for o in self.get_orders():
            if o.contract_symbol in target_of and self._row_basis_differs(o, today):
                foreign.setdefault(o.contract_symbol, []).append(o.id)
            if (getattr(o, "asset_class", None) != AssetClass.OPTION
                    or o.transaction_id not in opened or o.status not in executed):
                continue
            cs = o.contract_symbol
            if not cs:
                parents_of.setdefault(o.transaction_id, []).append(o)
                continue
            txn_contracts.setdefault(o.transaction_id, set()).add(cs)
            if cs in crossed_syms:
                rows_of.setdefault(cs, []).append(o)
                txns_of.setdefault(cs, set()).add(o.transaction_id)
        # A row that ALREADY carries an adjusted string but was traded (or staged) in another
        # share basis is a different contract that used the string before the split -- e.g. a
        # closed pre-split trade of the old P100 when P400 is re-keyed onto P100. Order-derived
        # lookups take the FIRST row per string (_lot_order, _option_group_bounds' owner), so
        # such a row can own the re-keyed lot's grouping/strategy label. Its TERMS are the same
        # (the string encodes them), so the re-key still proceeds -- but loudly.
        for new, ids in foreign.items():
            self._log_rekey_once(
                (new, "foreign-rows", tuple(ids)), logging.WARNING,
                "[backtest] split re-key onto %s (from %s): order row(s) %s already carry %s but "
                "were traded in ANOTHER share basis (a different contract that used the string "
                "before the split). Order-derived lookups take the first row per OCC string, so "
                "they may attribute the re-keyed lot's group/strategy to those rows.",
                new, target_of[new], ids, new, refusal=False)
        # The rows to move must add up to the lot: a lot whose book does not reconcile cannot
        # have its linkage moved consistently (an exit would close the wrong quantity).
        for cs in list(plans):
            lot = plans[cs]["lot"]
            # An EXECUTED row with no quantity is a defect, not a zero: refuse loudly.
            booked = sum(must_measure(o.filled_qty if o.filled_qty is not None else o.quantity,
                                      f"executed quantity of option order {o.id}")
                         * (1.0 if o.side == OrderDirection.BUY else -1.0)
                         for o in rows_of.get(cs, ()))
            if abs(booked - lot.qty) > 1e-9:
                self._log_rekey_once(
                    (cs, lot.basis_date, "ledger"), logging.ERROR,
                    "[backtest] option lot %s NOT RE-KEYED: the lot holds %+g contract(s) but the "
                    "executed order rows of its OPENED transactions add up to %+g, so its order "
                    "linkage cannot be moved consistently. It stays in its own basis (Task 1a).",
                    cs, lot.qty, booked)
                self._split_rekey_never.add((cs, lot.basis_date))
                del plans[cs]

        # ---- groups: contracts sharing a transaction move together -------------------------
        parent: Dict[str, str] = {}

        def _find(x):
            while parent.setdefault(x, x) != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for cs in crossed_syms:
            _find(cs)
            for tid in txns_of.get(cs, ()):
                for other in txn_contracts.get(tid, ()):
                    held = self._option_positions.get(other)
                    if held is not None and held.qty != 0:
                        parent[_find(other)] = _find(cs)
        groups: Dict[str, set] = {}
        for cs in list(parent):
            groups.setdefault(_find(cs), set()).add(cs)

        moving: set = set()
        group_of: Dict[str, frozenset] = {}
        for members in groups.values():
            members = frozenset(members)
            crossed_members = sorted(m for m in members if m in crossed_syms)
            if not crossed_members:
                continue
            for m in members:
                group_of[m] = members
            missing = [m for m in crossed_members if m not in plans]
            ratios = {plans[m]["ratio"] for m in crossed_members if m in plans}
            if missing or len(ratios) > 1:
                ready = [m for m in crossed_members if m in plans]
                if ready:
                    # A half-re-keyed structure is wrong (legs in two bases, quantities in two
                    # units): the whole structure stays on Task 1a this bar.
                    self._log_rekey_once(
                        (members, "whole", tuple(missing), len(ratios)),
                        logging.ERROR if len(ratios) > 1 else logging.WARNING,
                        "[backtest] option structure %s NOT RE-KEYED: a structure is re-keyed "
                        "whole or not at all, and %s cannot be re-keyed%s (see above). %s stay "
                        "in their own basis (Task 1a) with the rest of the structure.",
                        sorted(members), missing or sorted(members),
                        " (legs disagree on the split ratio)" if len(ratios) > 1 else "",
                        ready)
                continue
            moving.update(crossed_members)

        # ---- target conflicts: the adjusted string may already be held ---------------------
        def _drop(cs, reason, level, fmt, *args):
            members = group_of.get(cs, frozenset({cs}))
            moving.difference_update(members)
            # Keyed on the STABLE identity (never on the day): a conflict that stands for many
            # bars is explained once.
            self._log_rekey_once((members, "target", reason, cs, plans[cs]["new"]),
                                 level, fmt, *args)

        changed = True
        while changed:
            changed = False
            targets: Dict[str, List[str]] = {}
            for cs in moving:
                targets.setdefault(plans[cs]["new"], []).append(cs)
            for new, srcs in targets.items():
                if len(srcs) > 1:
                    for cs in srcs:
                        _drop(cs, "collision", logging.ERROR,
                              "[backtest] option lot %s NOT RE-KEYED: %s would map several lots "
                              "(%s) onto one adjusted contract. They stay in their own basis.",
                              cs, new, sorted(srcs))
                    changed = True
                    break
                cs = srcs[0]
                occ = self._option_positions.get(new)
                if occ is None or occ.qty == 0 or new in moving:
                    continue            # free, or its occupant moves away in this same bar
                lot = plans[cs]["lot"]
                if new in crossed_syms or (occ.basis_factor is not None
                                           and occ.basis_factor != plans[cs]["k_today"]):
                    _drop(cs, "other-basis", logging.WARNING,
                          "[backtest] option lot %s NOT RE-KEYED (first seen %s): %s is already held by "
                          "a lot in ANOTHER share basis that is not re-keyed this bar; one lot "
                          "cannot hold two bases. Retried on every later bar.", cs, today, new)
                elif (occ.qty > 0) != (lot.qty > 0):
                    # Netting a long against a short of the same contract is a CLOSE: it
                    # realises P&L on two different transactions, which the re-key (a pure
                    # identity) must never do. Refused; the broker would net them, so say so.
                    _drop(cs, "opposite", logging.ERROR,
                          "[backtest] option lot %s (%+g) NOT RE-KEYED: the adjusted contract %s "
                          "is already held on the opposite side (%+g contract(s)). Merging would "
                          "net -- i.e. close -- positions of two transactions and realise P&L, "
                          "which a re-key must not do. It stays in its own basis (Task 1a).",
                          cs, lot.qty, new, occ.qty)
                else:
                    continue
                changed = True
                break
        if not moving:
            return 0
        self._apply_rekeys([plans[cs] for cs in sorted(moving)], rows_of, txns_of, parents_of,
                           opened, today)
        return len(moving)

    def _apply_rekeys(self, plans, rows_of, txns_of, parents_of, opened, today) -> None:
        """Mutate the book for the checked ``plans``: order rows, parents, transactions, lots.

        An IDENTITY transformation: no cash moves, no commission, no fill. Every row keeps
        premium x quantity (price / k, qty x k), the lot keeps avg_price x qty, and the strike x
        share count differs only by OCC's rounding of the adjusted strike to the cent."""
        by_old = {p["lot"].contract_symbol: p for p in plans}
        # Transaction-level decisions BEFORE any row changes (the entry lookup reads the rows).
        txn_ratio: Dict[int, int] = {}
        for cs, p in by_old.items():
            for tid in txns_of.get(cs, ()):
                txn_ratio[tid] = p["ratio"]
        scale_txn: Dict[int, bool] = {}
        for tid in txn_ratio:
            entry = self._entry_order_for_transaction(opened[tid])
            scale_txn[tid] = (entry is not None
                              and getattr(entry, "asset_class", None) == AssetClass.OPTION
                              and (not entry.contract_symbol or entry.contract_symbol in by_old))
        rewritten_parents: set = set()
        for cs, p in by_old.items():
            for o in rows_of.get(cs, ()):
                self._rekey_order_row(o, p["ratio"], today, new_contract=p["new"],
                                      new_strike=p["new_strike"], old_contract=cs)
                if o.parent_order_id is not None:
                    rewritten_parents.add(o.parent_order_id)
        for tid, r in txn_ratio.items():
            # A multi-leg parent carries the STRUCTURE count and the net per structure: scaled
            # only when its own legs moved (a roll parent written after the split is already in
            # the new units).
            for par in parents_of.get(tid, ()):
                if par.id in rewritten_parents:
                    self._rekey_order_row(par, r, today)
            t = opened[tid]
            before = {"from_quantity": t.quantity, "from_open_price": t.open_price,
                      "scaled": scale_txn[tid]}
            if scale_txn[tid]:
                if t.quantity is not None:
                    t.quantity = float(t.quantity) * r
                if t.open_price is not None:
                    t.open_price = float(t.open_price) / r
            moved = [{"date": today.isoformat(), "ratio": r, "from_contract": cs,
                      "to_contract": p["new"], **before}
                     for cs, p in sorted(by_old.items()) if tid in txns_of.get(cs, ())]
            meta = dict(t.meta_data or {})
            meta["split_rekeys"] = list(meta.get("split_rekeys") or []) + moved
            t.meta_data = meta
            update_instance(t)

        # The ledger: retire every old lot first (a target string may be an old lot's key that
        # moves away in this same bar), then install or merge the adjusted lots.
        new_lots = []
        for p in plans:
            old, r = p["lot"], p["ratio"]
            new_lots.append((p, old.qty, old.avg_price, _OptionLot(
                contract_symbol=p["new"], qty=old.qty * r, avg_price=old.avg_price / r,
                multiplier=old.multiplier,
                # IV is scale-free: BS(S/k, K/k, iv) = BS(S, K, iv) / k, so the contract's last
                # observed iv is exactly the adjusted contract's -- carried, not reset, so the BS
                # mark fallback still works on a day the adjusted contract has no bar.
                last_iv=old.last_iv, last_iv_date=old.last_iv_date,
                underlying=old.underlying, basis_factor=p["k_today"], basis_date=today)))
        for p, _q, _a, _new in new_lots:
            self._zero_option_lot(p["lot"])
        for p, old_qty, old_avg, new in new_lots:
            occ = self._option_positions.get(new.contract_symbol)
            if occ is not None and occ.qty != 0:
                # Same side, same (today's) basis -- checked in _rekey_crossed_lots.
                total = occ.qty + new.qty
                occ.avg_price = ((occ.avg_price * abs(occ.qty) + new.avg_price * abs(new.qty))
                                 / abs(total))
                occ.qty = total
                if occ.last_iv_date is None or (new.last_iv_date is not None
                                                and new.last_iv_date > occ.last_iv_date):
                    occ.last_iv, occ.last_iv_date = new.last_iv, new.last_iv_date
                merged = f" (merged into the {occ.qty - new.qty:+g} already held)"
            else:
                self._option_positions[new.contract_symbol] = new
                merged = ""
            self._integrity()["option_split_rekeys"] += 1
            logger.info(
                "[backtest] option lot RE-KEYED at the %s %d:1 split (%s): %s %+g @ %.4f -> %s "
                "%+g @ %.4f, strike %g -> %g%s.", new.underlying, p["ratio"], today,
                p["lot"].contract_symbol, old_qty, old_avg, new.contract_symbol, new.qty,
                new.avg_price, p["old_strike"], p["new_strike"], merged)
        # Order rows changed contract/quantity in place and lots were added: both the order
        # cache's derived views and the option memos (group bounds, _lot_order index) are stale.
        self.invalidate_order_cache()
        self._bump_option_memo()

    @staticmethod
    def _rekey_order_row(o, r: int, today, *, new_contract: Optional[str] = None,
                         new_strike: Optional[float] = None,
                         old_contract: Optional[str] = None) -> None:
        """Rewrite one executed option row into the adjusted contract's units, keeping the
        ORIGINAL terms in ``data['split_rekey']`` (cumulative across two splits: the first
        ``from_*`` terms and the product of the ratios)."""
        prev = (o.data or {}).get("split_rekey") or {}
        note = {
            "date": today.isoformat(),
            "ratio": int(r * int(prev.get("ratio", 1))),
            "from_contract": prev.get("from_contract", old_contract),
            "to_contract": new_contract,
            "from_strike": prev.get("from_strike", o.strike if new_contract else None),
            "to_strike": new_strike,
            "from_quantity": prev.get("from_quantity", o.quantity),
            "from_filled_qty": prev.get("from_filled_qty", o.filled_qty),
            "from_open_price": prev.get("from_open_price", o.open_price),
            "from_limit_price": prev.get("from_limit_price", o.limit_price),
            "from_stop_price": prev.get("from_stop_price", getattr(o, "stop_price", None)),
        }
        if new_contract is not None:
            if o.symbol == o.contract_symbol:
                o.symbol = new_contract
            o.contract_symbol = new_contract
            o.strike = new_strike
        if o.quantity is not None:
            o.quantity = float(o.quantity) * r
        if o.filled_qty is not None:
            o.filled_qty = float(o.filled_qty) * r
        for field in ("open_price", "limit_price", "stop_price"):
            v = getattr(o, field, None)
            if v is not None:
                setattr(o, field, float(v) / r)
        o.data = {**(o.data or {}), "split_rekey": note}
        update_instance(o)

    # ======================================================================
    # OptionsAccountInterface — READ methods (Task 4)
    #
    # All option reads delegate to the injected as-of-clamped provider, snapping the
    # provider's ``as_of`` to the simulated bar's DATE (the engine sets the clock per bar
    # via ``self._price.set_clock``). When no provider is injected (equity-only path) the
    # reads degrade to empty/None so equity behaviour is unaffected. The two abstract
    # ORDER methods (``_submit_option_order_impl`` / ``close_option_position``) are stubs
    # here — they are implemented in Task 5 — but the class still instantiates (no abstract
    # method left). ``submit_option_order`` is concrete in the base mixin and is NOT
    # overridden; ``get_iv_rank`` IS (see below — the base reads a live-only SQL table).
    # ======================================================================
    def intraday_volume_so_far(self, symbol: str):
        """``(applicable, volume)``: the volume traded in the decision's own session so far (the sum
        of the intraday bars that have ENDED at the clock), for conditions that compare "today"
        with a baseline of finished sessions. ``(False, None)`` on a daily clock, where the clock
        bar IS the finished day. A live account has no such method (it reads the forming bar)."""
        if not getattr(self._price, "is_intraday", False):
            return False, None
        return True, self._price.volume_so_far(symbol, self._price.now())

    def _as_of_date(self):
        """The simulated bar's calendar date (the provider's as-of clamp boundary)."""
        return self._price.now().date()

    @property
    def has_options_provider(self) -> bool:
        """True when this run was built with an option reader (an options run), False on the
        equity-only path. ``supports_options`` is the CLASS capability and is always True."""
        return self._options is not None

    def _integrity(self) -> Dict[str, Any]:
        """The run's option-integrity counters (created on first use for account doubles built
        without ``__init__``)."""
        c = getattr(self, "_option_integrity", None)
        if c is None:
            c = self._option_integrity = _new_integrity_counters()
        return c

    def option_integrity_stats(self) -> Dict[str, Any]:
        """The option-integrity counters of this run, JSON-safe (results.py publishes each key):

          * ``option_ledger_mismatches``: {count, examples (first 3)} -- DISTINCT lot/view
            disagreements found by ``check_option_ledger`` (Task 13);
          * ``option_orders_volume_sized`` / ``option_orders_volume_refused``: opening orders
            cut / not placed by the fill-volume cap (Task 11);
          * ``option_split_rekeys`` / ``option_split_rekey_refusals``: lots re-keyed at a split,
            and distinct NOT-RE-KEYED explanations (refused or deferred; Task 1b).

        Recorded, not scored."""
        c = self._integrity()
        return {**c,
                "option_clamp_fallback_examples": list(c["option_clamp_fallback_examples"]),
                "option_mark_print_examples": list(c["option_mark_print_examples"]),
                "option_fill_print_examples": list(c["option_fill_print_examples"]),
                "option_structure_fill_examples": list(c["option_structure_fill_examples"]),
                "option_ledger_mismatches": {
            "count": c["option_ledger_mismatches"]["count"],
            "examples": [dict(e) for e in c["option_ledger_mismatches"]["examples"]]}}

    def option_basis_guard_stats(self) -> Optional[Dict[str, Any]]:
        """The run's E4 split-basis guard counters (``option_basis_guard.BasisGuard.stats``),
        or None when this run's reader carries no guard (sqlite store / fixture readers).
        Like ``option_chain_staleness``, meaningful only on an options run."""
        if self._options is None:
            raise RuntimeError("option_basis_guard_stats() on an account with no options provider")
        fn = getattr(self._options, "basis_guard_stats", None)
        return fn() if callable(fn) else None

    def option_min_one_contract_floored_entries(self) -> int:
        """How many option ENTRY orders this run submitted at a size that came from the
        1-contract floor (``min_one_contract``, plan 2026-09-24 Task 8) -- i.e. entries that
        exist only because the floor turned a 0-contract budget into 1.

        Read off the ORDER ROWS, where the shared entry path stamps
        ``data['min_one_contract_floor']`` (only on a floored entry), so this counts exactly
        what the action decided -- no second, backtest-only bookkeeping that could drift from
        it. SUBMITTED entries, not fills: a floored ticket that never fills was still a
        decision the genome relied on. Options runs only, like ``option_chain_staleness``."""
        if self._options is None:
            raise RuntimeError(
                "option_min_one_contract_floored_entries() on an account with no options provider")
        return sum(1 for o in orders_where(account_id=self.id)
                   if isinstance(o.data, dict) and o.data.get("min_one_contract_floor") is True)

    def option_chain_staleness(self) -> Dict[str, Any]:
        """This run's stale-price chain-row counts from its option reader
        (``option_read_common.ChainStaleness``). Only meaningful on an options run: calling it
        on the equity path is a caller bug and raises rather than inventing zeros."""
        if self._options is None:
            raise RuntimeError("option_chain_staleness() on an account with no options provider")
        return self._options.chain_staleness()

    #: ``(bar date, its data session)`` of the last ``_option_data_session`` call. A class
    #: default so an account built without ``__init__`` (test doubles) still starts empty.
    _option_data_session_memo = None

    def _option_data_session(self) -> date:
        """The session whose bar an option read on this bar may take its VOLUME from.

        THE LIVE RULE, NOT A BACKTEST CONVENTION (BT/live option parity B2): bar D decides with
        data through D's close and fills on the next bar, i.e. it is the live decision made
        during ``backtest_decision_label(D)``, whose data session is D. Computed through the
        shared ``market_calendar`` functions rather than returned as ``D`` so the two paths
        cannot drift, and MEMOISED per bar: get_chain is called many times a bar in a GA trial.

        A bar on a date that is not a regular NYSE session is REFUSED (ValueError). Measured
        2026-09-22: none of the 856 underlyings in the ThetaData option tree has an FMP daily
        bar on a non-session date from 2020 on, so the clock (the union of those bars) does not
        produce one; a run that does has a broken price store, and an option chain for a day
        the exchange was shut is not something to answer quietly.
        """
        as_of = self._as_of_date()
        memo = self._option_data_session_memo
        if memo is not None and memo[0] == as_of:
            return memo[1]
        session = decision_data_session(self.decision_label())
        self._option_data_session_memo = (as_of, session)
        return session

    #: ``(bar date, its decision label)`` of the last ``decision_label`` call (class default for
    #: accounts built without ``__init__``).
    _decision_label_memo = None

    def decision_label(self) -> date:
        """The live session bar D's decision is: ``backtest_decision_label(D)`` = N(D).

        Overrides the live default of ``OptionsAccountInterface.decision_label``: bar D decides
        with data through D's close and its orders fill on the next bar, so it is the live
        decision made during N(D) -- the date an option entry's DTE window is anchored on in
        both paths. Memoised per bar (every option action on a bar asks).

        A bar that is not a regular NYSE session is REFUSED (ValueError), see
        ``_option_data_session``.
        """
        as_of = self._as_of_date()
        memo = self._decision_label_memo
        if memo is not None and memo[0] == as_of:
            return memo[1]
        try:
            label = backtest_decision_label(as_of)
        except ValueError as e:
            # type(e): keep NotARegularSession NAMED (the GA's fatal-trial list matches it).
            raise type(e)(
                f"option decision on simulated date {as_of}, which is not a regular session "
                f"and so has no decision label and no data session: {e}. The backtest clock "
                f"should only ever step on regular NYSE sessions") from e
        self._decision_label_memo = (as_of, label)
        return label

    def get_option_chain(self, underlying, expiry_min, expiry_max, option_type=None,
                         strike_min=None, strike_max=None):
        if self._options is None:
            return []
        return self._options.get_chain(
            underlying, self._as_of_date(), expiry_min=expiry_min, expiry_max=expiry_max,
            data_session=self._option_data_session(),
            option_type=option_type, strike_min=strike_min, strike_max=strike_max)

    def get_option_quote(self, contract_symbol):
        if self._options is None:
            return None
        # A HELD lot on a day in another share basis has no quote: the store's row under its
        # OCC string is another contract reusing the string after a split (Task 1a), and an
        # exit rule must not read -- or price a close off -- that contract's premium.
        if self._crossed_held_lot(contract_symbol):
            return None
        return self._options.get_quote(
            contract_symbol, self._as_of_date(), data_session=self._option_data_session())

    def get_atm_implied_volatility(self, underlying):
        return None if self._options is None else self._options.get_atm_iv(
            underlying, self._as_of_date())

    #: Spacing of the trailing ATM-IV grid, in SESSIONS. 1 == every trading day, which
    #: MATCHES the live recorder's daily cron so the two compute the same statistic over
    #: the same sample density. Raise it to trade parity for speed on a very wide
    #: universe: cost is bounded by the number of DISTINCT (symbol, date) pairs a run
    #: touches — ~lookback + run length per symbol — because get_atm_iv is memoized
    #: per (db_path, underlying, as_of) for the life of the worker process, not
    #: recomputed per bar.
    #:
    #: Sessions, not calendar days: the old calendar-day step SKIPPED weekends rather
    #: than stepping over them, so any value above 1 produced a grid that drifted through
    #: the week and dropped a varying number of samples. Counting sessions makes "every
    #: Nth sample" mean the same thing wherever the window starts.
    IV_RANK_SAMPLE_STEP_DAYS = 1

    def _iv_rank_sample_dates(self, as_of, lookback_days: int):
        """Trading-session grid over the trailing window, EXCLUDING ``as_of`` itself.

        NON-SESSIONS ARE SKIPPED BECAUSE THE PROVIDER CLAMPS. ``get_atm_iv`` returns the
        latest snapshot on or before a date, so any closed day silently returns the
        previous session's number again and that session gets counted twice. The original
        grid handled weekends (``weekday() < 5``) and missed market HOLIDAYS, which are
        the same bug at 1/12th the volume: nine weekdays a year on which the exchange is
        shut, each double-weighting the session before it — and clustered around
        year-end and quarter turns, where IV is least typical. The NYSE calendar answers
        both cases from one source, and half-days are real sessions with real closes so
        they correctly stay in.

        ``as_of`` is excluded because ``_iv_rank_from_series`` counts strictly ``<`` and
        the memoized provider returns a bit-identical value for the same date — including
        it would guarantee one sample that can never be below ``current`` and bias every
        rank down by 100/N (20 points at the production min_samples of 5). Live has the
        same shape: the stored series is yesterday-and-earlier, ``current`` is a fresh
        read.

        DEGRADES, NEVER DIES. ``pandas_market_calendars`` is a pinned dependency, but a
        remote GA worker that somehow lacks it must produce a slightly coarser grid — the
        old weekday fallback — rather than failing every trial in the job.
        """
        from datetime import timedelta
        from ba2_common.core import market_calendar

        first = as_of - timedelta(days=lookback_days)
        last = as_of - timedelta(days=1)
        try:
            days = [o.astimezone(market_calendar.NY_TZ).date()
                    for o, _c in market_calendar.nyse_regular_sessions(first, last)]
        except Exception as e:
            logger.warning(
                f"NYSE calendar unavailable ({e}); falling back to a weekday IV-rank grid. "
                f"Market holidays will be sampled, double-counting the session before "
                f"each one.")
            days, day = [], first
            while day <= last:
                if day.weekday() < 5:
                    days.append(day)
                day += timedelta(days=1)

        step = max(1, int(self.IV_RANK_SAMPLE_STEP_DAYS))
        return days[::step]

    def get_iv_rank(self, underlying, lookback_days: Optional[int] = None,
                    min_samples: int = 20, current=None):
        """OVERRIDE: percentile of today's ATM IV against a provider-derived series.

        The base mixin reads ``option_iv_snapshot`` — a live table keyed by an
        ``account_id`` FK into ``accountdefinition``, which nothing in a backtest ever
        writes. Inheriting it meant the rank was always None and every iv_rank rule was
        silently, permanently False.

        We deliberately do NOT start writing that table. A persisted, accumulating
        series would make GA trial N depend on trials 1..N-1 (per-trial reproducibility
        is the point of this platform), it has no as-of notion so it could leak
        look-ahead, and it would be a write plus a read to recover a number the memoized
        provider already holds. Building the series from ``self._options`` keeps every
        sample inside the as-of clamp by construction. The precedent is
        ``PremiumSeller._update_iv_history``, which seeds its own in-memory series the
        same way.

        The PERCENTILE MATH is the shared ``_iv_rank_from_series``, so live and backtest
        cannot drift on what "IV rank 60" means — including its plausibility bound, which
        is this path's ONLY boundary since nothing here writes a row a recorder could
        have vetted. Returns None (never 0.0) when the provider yields fewer than
        ``min_samples`` usable points — which is the case on every options cache built
        before the greeks columns existed, and is exactly what keeps ``IVRankCondition``
        failing closed there.

        WHAT IS NOT SHARED, and must not be claimed as such: the ATM CONTRACT. Live picks
        the strike nearest spot across the whole 20-45 DTE chain; this provider has no
        point-in-time spot, so it proxies with the CALL whose |delta| is nearest 0.50 (see
        ``HistoricalOptionsProvider.get_atm_iv``). The two series are the same KIND of
        number sampled on the same grid, but they are not the same statistic, and an
        ``iv_rank`` threshold tuned here does not transfer to live at full precision.

        ``lookback_days`` defaults to the shared ``IV_RANK_LOOKBACK_DAYS`` (calendar
        days), so live and backtest cannot disagree on the window width either.
        """
        if self._options is None:
            return None
        if lookback_days is None:
            lookback_days = self.IV_RANK_LOOKBACK_DAYS
        as_of = self._as_of_date()
        if current is None:
            current = self._options.get_atm_iv(underlying, as_of)
        series = [self._options.get_atm_iv(underlying, d)
                  for d in self._iv_rank_sample_dates(as_of, lookback_days)]
        return self._iv_rank_from_series(series, current, min_samples)

    def has_open_option_positions(self) -> bool:
        """True while the option ledger holds any lot with non-zero contracts (long or short).

        The engine's advance step asks this so a held option counts as ACTIVITY: the equity
        ``get_positions()`` never lists option lots, so without it an option-only book looked
        flat and the loop jumped from entry day to entry day -- exits unevaluated, the curve
        unsampled and expiry settled on the next visited bar at THAT bar's spot (findings
        2026-09-24 section 5.1, bug 3).

        Reads the in-memory ledger rather than ``get_option_positions()``: this is asked once
        per bar, and that view is a transaction query. Lots settled or netted to zero stay in
        the dict (``_zero_option_lot`` keeps the object), so ``qty != 0`` is what "open" means.
        """
        return any(lot.qty != 0 for lot in self._option_positions.values())

    def get_option_positions(self):
        """Held option positions, derived from OPENED transactions whose entry is an OPTION.

        single-leg : the transaction's entry order IS the contract -> one position from the
                     transaction's net open qty.
        multi-leg  : the entry is the parent (no contract_symbol); each FILLED child leg is a
                     SEPARATE per-contract position (both legs of a spread share one txn, and
                     their buy/sell qty would net to zero, so they cannot be read off the txn
                     net — they are read directly off the child legs).
        """
        # Equity-only backtest: no options provider was injected, so no option order could ever
        # have filled (``_option_fill_price`` requires it) and there can be no option positions.
        # Short-circuit BEFORE opening a Session — ``_apply_option_expiry`` calls this every bar,
        # and the empty OPENED-transaction query was ~21% of a 5-minute run (profiled).
        if self._options is None:
            return []

        out: List[OptionPosition] = []
        txns = transactions_where(status=TransactionStatus.OPENED)
        for t in txns:
            entry = self._entry_order_for_transaction(t)
            if entry is None or getattr(entry, "asset_class", None) != AssetClass.OPTION:
                continue
            # Multi-leg parent (no contract_symbol): one position per filled child leg.
            if not getattr(entry, "contract_symbol", None):
                out.extend(self._multi_leg_positions(entry))
                continue
            qty = t.get_current_open_qty()
            if qty == 0:
                continue
            out.append(
                OptionPosition(
                    contract_symbol=entry.contract_symbol,
                    underlying=entry.underlying_symbol,
                    option_type=entry.option_type,
                    strike=entry.strike,
                    expiry=entry.expiry,
                    side=(OrderDirection.BUY if qty > 0 else OrderDirection.SELL),
                    quantity=abs(qty),
                    avg_entry_price=t.open_price or 0.0,
                    multiplier=entry.multiplier or 100,
                )
            )
        return out

    def _multi_leg_positions(self, parent) -> List[OptionPosition]:
        """One OptionPosition per STILL-OPEN per-contract leg of a multi-leg option parent.

        Each opening child leg (linked by ``parent_order_id``) is a per-contract lot (buy leg ->
        long, sell leg -> short) at its own fill premium. CLOSING fills — the synthetic orders
        recorded by ``_record_option_expiry_close`` at expiry/liquidation, which share the
        transaction + contract but carry NO ``parent_order_id`` — are NETTED against the opening
        leg on the SAME contract, so a leg that has been settled/liquidated is NO LONGER reported
        as held. Without this netting a resolved leg was re-processed by ``_apply_option_expiry``
        every bar (re-assigning shares repeatedly -> the -256%/-8974% blow-up).
        """
        executed = OrderStatus.get_executed_statuses()
        # Net signed contract qty per OCC across ALL executed option orders on this transaction
        # (opening child legs + synthetic closing orders), plus a template of the opening leg for
        # the per-contract metadata (strike/expiry/type/premium).
        net: Dict[str, float] = {}
        opening: Dict[str, Any] = {}
        for o in self.get_orders():
            if o.transaction_id != parent.transaction_id:
                continue
            if getattr(o, "asset_class", None) != AssetClass.OPTION:
                continue
            if not o.contract_symbol:  # skip the parent (net-only, no contract)
                continue
            if o.status not in executed or not (o.filled_qty or o.quantity):
                continue
            qty = float(o.filled_qty or o.quantity)
            signed = qty if o.side == OrderDirection.BUY else -qty
            net[o.contract_symbol] = net.get(o.contract_symbol, 0.0) + signed
            # The OPENING leg is a child of the parent; keep it as the metadata template.
            if o.parent_order_id == parent.id:
                opening[o.contract_symbol] = o

        out: List[OptionPosition] = []
        for cs, signed_qty in net.items():
            if abs(signed_qty) < 1e-9:
                continue  # fully closed leg -> not held
            leg = opening.get(cs)
            if leg is None:
                continue
            out.append(
                OptionPosition(
                    contract_symbol=cs,
                    underlying=leg.underlying_symbol,
                    option_type=leg.option_type,
                    strike=leg.strike,
                    expiry=leg.expiry,
                    side=(OrderDirection.BUY if signed_qty > 0 else OrderDirection.SELL),
                    quantity=abs(signed_qty),
                    avg_entry_price=leg.open_price or 0.0,
                    multiplier=leg.multiplier or 100,
                )
            )
        return out

    def option_order_quantity_limit(self, legs, quantity: int, option_strategy) -> int:
        """OVERRIDE (OptionsAccountInterface size seam, plan 2026-09-24 Task 11): with the run's
        ``option_size_within_fill_volume`` on, cap an OPENING order at what the fill engine
        will let fill.

        The fill engine refuses a fill whose contracts exceed ``_option_fill_capacity`` of the
        fill bar's volume (``_volume_cap_reject_reason``); an order sized above it just expires
        (about half of the expired O_LP entries in the 2026-09-24 diagnosis). Here the same
        capacity is read on the DECISION bar -- the bar the order is decided on, and under
        ``same_bar_close`` the very bar it fills on. Under ``next_bar_open`` the fill engine
        normally reads the NEXT session's volume (its documented look-ahead); with this flag on
        it reads the decision bar too (``_option_fill_price``), so the size decided here is
        exactly the size the fill engine admits.

        The shared entry choke point (``_OptionEntryAction._submit_option_order``) asks this
        FIRST, so the reserve, the RM admission/charge and the entry record are the capped
        order's; ``submit_option_order`` asks again as a backstop (idempotent).

        MULTI-LEG: the parent quantity is a STRUCTURE count and each leg fills
        ``structures x ratio_qty`` contracts, so the cap is the most constrained leg's
        ``floor(capacity / ratio_qty)``.

        Scope: only orders whose every leg OPENS (``*_to_open``). A close, a roll or a
        partial flatten keeps its size -- capping an exit would leave a remainder the exit rule
        has to fire again for, which is a different behaviour change than this one.

        0 -> the order is not placed (the base returns None) and the reason is logged at
        WARNING: never a silent 0."""
        # ``getattr``: account doubles built without __init__ (parity harnesses) carry no config;
        # for them, as for every run that does not state the flag, it is OFF.
        cfg = getattr(self, "_cfg", None) or {}
        if not cfg.get("option_size_within_fill_volume", False) or getattr(self, "_options", None) is None:
            return quantity
        if not legs or any(not (getattr(l, "position_intent", "") or "").endswith("_to_open")
                           for l in legs):
            return quantity
        allowed = None
        tightest = None
        for leg in legs:
            bar = self._option_bar(leg.contract_symbol)
            volume = bar.get("volume") if bar else None
            per_unit = float(getattr(leg, "ratio_qty", 1) or 1)
            n = _max_units_within(_option_fill_capacity(volume), per_unit)
            if allowed is None or n < allowed:
                allowed, tightest = n, (leg.contract_symbol, volume, per_unit)
        if allowed >= quantity:
            return quantity
        contract, volume, per_unit = tightest
        if allowed <= 0:
            self._integrity()["option_orders_volume_refused"] += 1
            logger.warning(
                "[backtest] option order NOT PLACED (%s x%d, option_size_within_fill_volume): "
                "%s's decision-bar volume %s lets %.0f%% participation fill no %s, so not even "
                "one would fill.", option_strategy, quantity, contract, volume,
                _OPTION_FILL_MAX_VOLUME_PARTICIPATION * 100,
                "contract" if per_unit == 1 else f"structure ({per_unit:g} contracts each)")
            return 0
        self._integrity()["option_orders_volume_sized"] += 1
        logger.info(
            "[backtest] option order sized %d -> %d (%s, option_size_within_fill_volume): %s's "
            "decision-bar volume %s allows %d at %.0f%% participation.", quantity, allowed,
            option_strategy, contract, volume, allowed, _OPTION_FILL_MAX_VOLUME_PARTICIPATION * 100)
        return allowed

    def _submit_option_order_impl(self, trading_order, legs, leg_orders=None):
        """Stage the option order(s) so the per-bar fill engine fills them next bar.

        No broker round-trip: we simply move the order(s) from the base's freshly-persisted
        PENDING state into the SAME working/fillable status the equity ``_submit_order_impl``
        uses (``OrderStatus.ACCEPTED`` — see ``get_active_statuses()``), so the per-bar fill
        engine (Task 6/8) picks them up next bar.

        single-leg: the parent IS the contract (it carries ``contract_symbol``) and fills.
        multi-leg : the child leg orders carry the contracts that fill; the parent has no
                    ``contract_symbol`` and only tracks the net — it stays working (non-terminal)
                    but is not itself directly fillable.

        The SIMULATED submission bar is recorded per row in ``_option_order_day``; that is what
        ``_expire_stale_option_limits`` ages a DAY order against. ``TradingOrder.created_at``
        cannot be used for it — the ORM stamps it with the WALL clock, which in a backtest is
        years away from the simulated one.
        """
        fillable = OrderStatus.ACCEPTED  # matches the equity working status (_submit_order_impl)
        placed_on = self._as_of_date()
        rows = list(leg_orders or []) + [trading_order]
        for row in rows:
            row.status = fillable
            update_instance(row)
            if row.id is not None:
                self._option_order_day[row.id] = placed_on
        return trading_order

    def close_option_position(self, position, order_type="limit", limit_price=None,
                              transaction_id=None):
        """Submit a closing order for a held option position (opposite intent).

        Builds a single-leg ``OptionLeg`` on the same contract with the opposite side
        (BUY long -> SELL_TO_CLOSE; SELL short -> BUY_TO_CLOSE) and routes it through the
        inherited ``submit_option_order`` so it is staged fillable like any other option order.

        The close RIDES the OPEN position's transaction -- the caller's ``transaction_id`` when
        it still holds the position, else the shared open-holder lookup (see below) -- so the
        sell-to-close leg REDUCES the
        original position to flat (net open qty -> 0) instead of spawning a separate OPENED
        transaction holding the opposite-side leg. This also lets round-trip P&L pair the
        open and close (they share one ``transaction_id``).
        """
        from ba2_common.core.option_types import OptionLeg

        close_side = (
            OrderDirection.SELL if position.side == OrderDirection.BUY else OrderDirection.BUY
        )
        intent = (
            "sell_to_close" if position.side == OrderDirection.BUY else "buy_to_close"
        )
        leg = OptionLeg(
            contract_symbol=position.contract_symbol,
            side=close_side,
            position_intent=intent,
            option_type=position.option_type,
            strike=position.strike,
            expiry=position.expiry,
            underlying=position.underlying,
        )
        # WHICH TRANSACTION THE CLOSE RIDES (Task 13, revised by review 2026-09-25 I2).
        # An explicit id -- what the shared CloseOptionAction now passes: the transaction of the
        # order it resolved -- wins, as on every live account, PROVIDED that transaction still
        # holds the contract on this side; one that holds nothing would book a close that opens
        # the opposite position on it, so that is an ERROR and the id is dropped. Without an id
        # the SHARED lookup answers (open_option_transaction_id_for_contract: the lowest-id
        # transaction still holding a net position) -- exact live parity. The earlier
        # backtest-only requester heuristic (matching the position's quantity/price to a
        # holder) is retired: with the id passed it had nothing left to decide, and where it
        # guessed it could guess wrong (two holders of equal size and price).
        if transaction_id is not None:
            long_ = position.side == OrderDirection.BUY
            held = {t.id: q for t, q in self._open_option_holdings(position.contract_symbol)}
            q = held.get(transaction_id, 0.0)
            if q == 0 or (q > 0) != long_:
                logger.error(
                    "[backtest] close of %s %s requested for transaction %s, which holds no %s "
                    "position in it (net %+g); falling back to the shared open-holder lookup.",
                    "long" if long_ else "short", position.contract_symbol, transaction_id,
                    "long" if long_ else "short", q)
                transaction_id = None
        if transaction_id is None:
            transaction_id = self.open_option_transaction_id_for_contract(position.contract_symbol)
        return self.submit_option_order(
            legs=[leg],
            quantity=int(position.quantity),
            order_type=order_type,
            limit_price=limit_price,
            option_strategy="close",
            transaction_id=transaction_id,
        )

    def _open_option_holdings(self, contract_symbol: str) -> List[tuple]:
        """[(transaction, signed contracts held)] for every OPENED transaction holding
        ``contract_symbol``, netted over its executed option rows on that contract, in the
        order ``transactions_where`` returns them (the order the old single lookup used)."""
        executed = OrderStatus.get_executed_statuses()
        net: Dict[int, float] = {}
        for o in self.get_orders():
            if (o.contract_symbol != contract_symbol or o.transaction_id is None
                    or getattr(o, "asset_class", None) != AssetClass.OPTION
                    or o.status not in executed):
                continue
            # An EXECUTED row with no quantity is a defect, not a zero: refuse loudly.
            q = must_measure(o.filled_qty if o.filled_qty is not None else o.quantity,
                             f"executed quantity of option order {o.id}")
            net[o.transaction_id] = net.get(o.transaction_id, 0.0) + (
                q if o.side == OrderDirection.BUY else -q)
        if not net:
            return []
        return [(t, net[t.id]) for t in transactions_where(status=TransactionStatus.OPENED)
                if abs(net.get(t.id, 0.0)) > 1e-9]

    def check_option_ledger(self, positions=None, *, context: str = "") -> List[Dict[str, Any]]:
        """Compare the option LOT ledger with the transaction view (Task 13).

        Every non-zero lot in ``_option_positions`` against ``get_option_positions()`` summed
        per contract (signed). They must agree: the lot is what the equity mark, margin,
        covered-call cover and liquidation read; the view is what expiry settles and what the
        exits resolve. A mismatch is an orphan (a lot no transaction holds, or a transaction
        holding what the ledger does not), so it is logged at ERROR -- once per (contract,
        lot qty, view qty) -- and returned. It is NOT repaired here: a silent repair would
        hide which route produced it.

        ``positions``: the view already read by the caller (the expiry pass reads it anyway),
        else it is read here."""
        if self._options is None:
            return []
        if positions is None:
            positions = self.get_option_positions()
        view: Dict[str, float] = {}
        for p in positions:
            q = float(p.quantity) * (1.0 if p.side == OrderDirection.BUY else -1.0)
            view[p.contract_symbol] = view.get(p.contract_symbol, 0.0) + q
        lots = {cs: float(l.qty) for cs, l in self._option_positions.items() if l.qty != 0}
        out = []
        for cs in sorted(set(lots) | set(view)):
            lq, vq = lots.get(cs, 0.0), view.get(cs, 0.0)
            if abs(lq - vq) <= 1e-9:
                continue
            out.append({"contract": cs, "lot_qty": lq, "view_qty": vq})
            key = ("ledger-check", cs, round(lq, 9), round(vq, 9))
            if key in self._split_rekey_logged:
                continue
            self._split_rekey_logged.add(key)
            lm = self._integrity()["option_ledger_mismatches"]
            lm["count"] += 1
            if len(lm["examples"]) < 3:
                lm["examples"].append({"contract": cs, "lot_qty": lq, "view_qty": vq,
                                       "date": self._as_of_date().isoformat(),
                                       "context": context or "check"})
            logger.error(
                "[backtest] OPTION LEDGER MISMATCH (%s, %s): %s -- the lot ledger holds %+g "
                "contract(s) but the OPENED transactions show %+g. The lot is marked, margined "
                "and used as cover from the ledger, while expiry and exits act on the "
                "transactions: one of them is an orphan. Not auto-repaired.",
                context or "check", self._as_of_date(), cs, lq, vq)
        return out

    def settle_option_expiry(
        self,
        position: OptionPosition,
        *,
        close_premium: float,
        share_side: Optional[OrderDirection] = None,
        shares: int = 0,
        share_price: Optional[float] = None,
        trigger: OptionCloseReason,
        hold_assigned: Optional[bool] = None,
        assigned_entry_tag: Optional[int] = None,
        outcome: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Settle a held single-leg option position at expiry (Task 7).

        ``trigger`` is WHY the leg resolved (``expired_otm`` / ``assigned`` / ``exercised``,
        decided by the caller's policy): it is recorded on the synthetic closing order's
        ``exit_record`` and, when this settlement flattens the transaction, is its
        ``close_reason`` -- the same values the live OCC-activity reconciler writes.

        Closes the option leg's OPENED transaction at ``close_premium`` (0 for worthless AND
        for a physical assignment -- the intrinsic is carried by the share leg at the strike;
        only a long sell-to-close and a forced liquidation pass a non-zero premium) and zeroes its lot in the option ledger, then — for an
        exercise/assignment — converts to shares in the EQUITY ledger settled at ``share_price``
        (the STRIKE). The option premium paid/collected at entry is already in cash, so the
        conversion only moves cash for the share leg (qty x strike); the resulting equity
        position marks-to-market at the underlying close on every subsequent bar.

        This is a deterministic AT-EXPIRY settlement (no next-bar fill, no slippage/commission):
        the option simply resolves on its expiry bar. Returns True if the position was settled.
        This is the settlement MECHANISM; whether a leg is assigned physically or is sold to
        close is decided by the no-orphaned-stock policy in ``settle_single_leg_expiry``.

        MULTI-LEG (strangle/straddle/spread) note: the two/four legs of a spread SHARE one
        ``Transaction`` whose ENTRY is the multi-leg PARENT (which carries NO ``contract_symbol``).
        Each leg is settled INDEPENDENTLY here (its own lot -> its own share conversion + its own
        closing fill for round-trip P&L); the shared transaction is closed ONLY once every leg has
        resolved (``_all_legs_resolved``), so settling the first leg does not orphan the second.

        ``hold_assigned`` / ``assigned_entry_tag``: the assignment's disposition, when the caller
        already decided it; otherwise decided here through ``_assignment_disposition`` -- ONLY
        when the delivery OPENS a lot (a covered call called away closes the held lot and
        opens nothing, so there is no stock to hold or liquidate and nothing to decide), and
        BEFORE any write, so a refused (untagged) assignment leaves the book untouched.
        ``outcome`` (optional OUT dict): ``{"opening": shares the delivery opened, "hold": the
        decision or None when nothing opened}`` -- what ``settle_single_leg_expiry`` logs.
        """
        from ba2_common.core.utils import close_transaction_with_logging

        txn = self._option_transaction_for_contract(position.contract_symbol)
        if txn is None:
            return False
        share_leg = share_side is not None and bool(shares) and share_price is not None
        book_qty = book_px = None
        if share_leg:
            # The booked delivery, computed BEFORE any write (read-only: the lot is zeroed in
            # step 2, the position moves in step 3). THE OPTION -> STOCK BOUNDARY (plan Part
            # E3): ``shares`` and the strike are AS TRADED (100 x contracts at the contract's
            # strike); this book is split-ADJUSTED, so book ``shares x k`` at ``strike / k``.
            # ``k`` is the LOT's basis (Task 1a): a P400 written before a 4:1 split delivers 100
            # pre-split shares at 400 = 400 adjusted shares at 100, whatever today's factor is.
            early_lot = self._option_positions.get(position.contract_symbol)
            lot_k = early_lot.basis_factor if self._lot_has_basis(early_lot) else None
            k = lot_k if lot_k is not None else self._as_traded_factor(position.underlying)
            signed = float(shares) if share_side == OrderDirection.BUY else -float(shares)
            book_qty, book_px = signed, float(share_price)
            if k != 1.0:
                book_qty, book_px = signed * k, float(share_price) / k
            opening = self._assignment_split(position.underlying, book_qty)[1]
            # Stage-2 E2: who keeps the stock is a question only when the delivery OPENS a lot.
            if opening > 0 and hold_assigned is None:
                hold_assigned, assigned_entry_tag = self._assignment_disposition(txn)
            if outcome is not None:
                outcome["opening"] = opening
                outcome["hold"] = hold_assigned if opening > 0 else None

        # 1. Record a synthetic CLOSING fill on THIS leg at the resolved premium (intrinsic, or 0
        #    for worthless) so round-trip P&L can pair open<->close. This moves NO cash: the option
        #    premium was already settled at entry and the exercise/assignment cash is the share leg
        #    (step 3). Without this closing order the option round-trip is missing (single-leg) or
        #    mis-paired (the reported entry~0 / pnl=-market*100*qty defect in Backtest id=299).
        self._record_option_expiry_close(txn, position, float(close_premium), trigger=trigger)

        # 2. Remove THIS leg's option lot from the option ledger (its cash was settled at entry; the
        #    conversion below moves the share-leg cash). Worthless simply zeroes it out.
        lot = self._option_positions.get(position.contract_symbol)
        # (The share basis the contract was traded in was read above, BEFORE the lot is
        # zeroed: an assignment delivers shares of THAT basis -- Task 1a.)
        if lot is not None:
            self._zero_option_lot(lot)

        # 3. Exercise/assignment -> create the resulting SHARE position settled at the STRIKE (NOT
        #    the market — the option holder transacts stock at the strike). The share cost basis is
        #    therefore the strike; the position then marks-to-market at the underlying close so an
        #    ITM assignment loss is real and PERSISTS. ``_book_assignment_share_leg`` also writes
        #    the delivery to the ORDER/TRANSACTION tables (OPT-B2/F7) — the ledger alone is not the
        #    book.
        if share_leg:
            self._cash -= signed * float(share_price)  # buy debits, sell credits — at strike.
            # The cash above moved at the AS-TRADED numbers, exactly; the lot is booked at the
            # split-adjusted ``book_qty`` / ``book_px`` computed before any write, and marks
            # against the adjusted closes like every other share in the book (k == 1 books the
            # originals untouched).
            self._book_assignment_share_leg(
                position.underlying, book_qty, book_px, expert_id=txn.expert_id,
                hold=hold_assigned, entry_tag=assigned_entry_tag)

        # 4. Close the SHARED transaction only once every option leg on it has resolved. For a
        #    single-leg option this is immediate; for a multi-leg spread the transaction stays
        #    OPENED until the last leg settles so each leg can still find it in step 1.
        if self._all_legs_resolved(txn):
            close_reason = settlement_close_reason(
                [trigger] + self._settled_leg_triggers(txn))
            # An ASSIGNED transaction has no close price, exactly like live (``_close_txn`` on
            # OPASN passes none): its value moved to the share leg at the strike, and
            # ``calculate_transaction_pnl`` answers None (unknown) rather than a premium-only P&L.
            txn.close_price = (None if close_reason == OptionCloseReason.ASSIGNED.value
                               else float(close_premium))
            if not txn.close_date:
                txn.close_date = self._price.now()
            close_transaction_with_logging(
                txn,
                account_id=self.id,
                # A structure whose legs settled one by one (a strangle) closes under the
                # most consequential of its settlements -- the live reconciler's rule
                # (``settlement_close_reason``); a single leg closes under its own.
                close_reason=close_reason,
                additional_data={"contract_symbol": position.contract_symbol},
            )
            update_instance(txn)
        return True

    def _assignment_disposition(self, txn: Transaction) -> "tuple[bool, Optional[int]]":
        """``(hold, entry_tag)`` for the assignment of ``txn``'s short leg (stage-2 E2).

        ``entry_tag`` is the member tag on the option position's ENTRY order -- the row the
        OPEN_POSITIONS pass hands ``EntryTagCondition`` (``_entry_order_for_transaction``, the
        parent of a multi-leg structure) -- or None. ``hold`` is the SHARED decision
        (``assignment_hold.holds_assigned_stock``): the run-level ``hold_assigned_stock`` when
        the run names no member tags (every run before stage 2, byte-identical), else whether
        the tag is one of ``hold_assigned_stock_tags``; an untagged position in a member-scoped
        run raises ``UntaggedAssignmentRefused``, which ends the run (``daily_engine``).
        """
        entry = self._entry_order_for_transaction(txn)
        tag = order_entry_tag(entry) if entry is not None else None
        hold = holds_assigned_stock(
            resolve_assigned_stock_hold_policy(self._cfg), tag,
            where=f"[backtest] assignment of option transaction {txn.id} ({txn.symbol})")
        return hold, tag

    def _assignment_split(self, symbol: str, signed: float) -> "tuple[float, float]":
        """``(closing, opening)`` of a SIGNED share delivery against what is held now: the part
        that offsets an existing lot closes it, the rest opens a new lot. Read-only."""
        pos = self._positions.get(symbol)
        held = float(pos.qty) if pos is not None else 0.0
        closing = 0.0
        if held and (held > 0) != (signed > 0):
            closing = min(abs(signed), abs(held))
        return closing, abs(signed) - closing

    def _book_assignment_share_leg(
        self, symbol: str, signed: float, price: float, *, expert_id: Optional[int] = None,
        hold: Optional[bool] = None, entry_tag: Optional[int] = None,
    ) -> None:
        """Apply an assignment's SHARE delivery to the ledger AND to the order/transaction book.

        ``_update_position`` alone (what this used to be) mutates only the in-memory
        ``self._positions`` dict, so an assignment was invisible to everything that reads
        transactions. That is OPT-B2 and F7:

          * CALLED AWAY. The 100 long shares netted to zero while their equity Transaction
            stayed OPENED with a FILLED BUY and no SELL, so ``_held_equity_shares`` reported
            100 phantom shares forever — the covered-call overlay wrote another, NAKED, call
            every cycle, and a later equity exit sold shares that did not exist, opening a
            real short from ``qty=0``. ``process_pending_assignment_liquidations`` could not
            catch it: it short-circuits on ``held <= 0`` and the netted position IS zero.
          * PUT TO US / ASSIGNED SHORT. The new stock lot had no order and no transaction, so
            the next-bar liquidation order resolved to ``transaction_id=None`` and
            ``get_round_trip_trades`` dropped it — the realised stock P&L reached the equity
            CURVE and never the trade ROWS every fitness metric is built from.

        The delivery is therefore split at the ledger boundary:

          * the part that OFFSETS an existing lot is booked as a closing fill AT THE STRIKE on
            that lot's transaction (``_record_stock_liquidation_close`` resolves and links it;
            ``refresh_transactions`` then closes the transaction on the filled dependent leg);
          * the part that OPENS a new lot gets its own equity Transaction + FILLED entry order
            at the strike, tagged ``origin=csp_assignment`` exactly as the live door does
            (``AlpacaAccount._apply_option_activity``), and only THAT part is scheduled for
            the next-bar orphan liquidation — scheduling the full assignment would sell down
            an unrelated lot the strategy still owns.

        ``hold`` (the assignment's disposition, ``_assignment_disposition``: the run setting
        ``hold_assigned_stock``, DEFAULT OFF, or the member-scoped ``hold_assigned_stock_tags``)
        suppresses ONLY that last scheduling step. Everything else about an assignment — the cash at the strike, the
        ledger move, the closing fill on an offset lot, the new lot's transaction + entry
        order and its ``origin=csp_assignment`` tag — is identical either way, so a run with
        the switch off is bit-for-bit what it was before the switch existed. It is opt-in
        because the wheel is the only strategy whose rules manage the delivered shares; see
        the setting's description in ``get_settings_definitions`` for what holding costs.

        Cash has already moved in the caller; this moves no cash of its own.

        ``hold`` None (a caller with no settling transaction at hand) decides through the same
        shared function from ``entry_tag`` alone -- the run-level flag, or a refusal in a
        member-scoped run when no tag is given -- and ONLY when the delivery opens a lot
        (stage-2 E2 review C1: a delivery that only closes a held lot has nothing to decide).
        """
        pos = self._positions.get(symbol)
        held = float(pos.qty) if pos is not None else 0.0
        # The offsetting part (opposite sign to what is held) closes; the rest opens.
        closing, opening = self._assignment_split(symbol, signed)
        if opening > 0 and hold is None:
            hold = holds_assigned_stock(
                resolve_assigned_stock_hold_policy(self._cfg), entry_tag,
                where=f"[backtest] assignment share leg on {symbol}")

        self._update_position(symbol, signed, price)

        if closing > 0:
            self._record_stock_liquidation_close(
                symbol, closing, was_long=(held > 0), px=price, comment="option_assignment")
        if opening > 0:
            self._open_assigned_stock_transaction(
                symbol, opening, is_long=(signed > 0), price=price, expert_id=expert_id,
                entry_tag=entry_tag)
            # Only the newly-orphaned lot is unmanaged; schedule THAT for the next bar —
            # unless this assignment's stock is HELD, in which case the lot is the strategy's
            # to manage (the wheel writes calls against it) and nothing is scheduled.
            if not hold:
                self._pending_assignment_sells[symbol] = (
                    self._pending_assignment_sells.get(symbol, 0.0)
                    + (opening if signed > 0 else -opening)
                )

    def _open_assigned_stock_transaction(
        self, symbol: str, qty: float, *, is_long: bool, price: float,
        expert_id: Optional[int] = None, entry_tag: Optional[int] = None,
    ) -> None:
        """Persist the equity Transaction + FILLED entry order for an assignment-created lot.

        Mirrors the live ``csp_assignment`` shape (``AlpacaAccount._apply_option_activity``):
        an OPENED equity transaction at the STRIKE carrying ``meta_data.origin =
        csp_assignment``, with one synthetic FILLED order underneath. The ``expert_id`` is
        carried over from the settling OPTION transaction so the shares are visible to the
        expert that wrote the contract — the wheel's covered call is sized off exactly these
        shares — and so ``has_assigned_shares`` can see them.

        Written as an ENTRY (no ``depends_on_order``): the next-bar liquidation's closing leg
        is what resolves against it, and ``refresh_transactions`` closes the transaction then.

        The entry order INHERITS the assigned option position's member tag
        (``assignment_hold.assigned_stock_entry_data``, shared with the live reconciler), so a
        tag-scoped rule still sees whose shares these are -- the wheel's covered-call overlay
        writes only on its own member's stock. An untagged position writes no ``data``.
        """
        from ba2_common.core.types import TXN_ORIGIN_CSP_ASSIGNMENT

        as_of = self._price.now()
        side = OrderDirection.BUY if is_long else OrderDirection.SELL
        txn = Transaction(
            symbol=symbol,
            quantity=abs(float(qty)),
            side=side,
            open_price=float(price),
            open_date=as_of,
            status=TransactionStatus.OPENED,
            asset_class=AssetClass.EQUITY,
            expert_id=expert_id,
            meta_data={"origin": TXN_ORIGIN_CSP_ASSIGNMENT},
        )
        txn_id = add_instance(txn)
        if txn_id is None:
            return
        # open_date is already the SIM clock — keep refresh_transactions' re-stamp pass off it.
        self._stamped_open_ids.add(txn_id)
        order = TradingOrder(
            account_id=self.id,
            symbol=symbol,
            quantity=abs(float(qty)),
            filled_qty=abs(float(qty)),
            side=side,
            order_type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            open_price=float(price),
            transaction_id=txn_id,
            open_type=OrderOpenType.AUTOMATIC,
            broker_order_id=self._next_broker_id(),
            comment="option_assignment",
            created_at=as_of,
            # The synthetic-fill flag, plus the assigned position's member tag when it has one
            # (stage-2 E2: the delivered stock inherits the tag).
            data={SYNTHETIC_FILL_KEY: True, **(assigned_stock_entry_data(entry_tag) or {})},
        )
        new_id = add_instance(order)
        if new_id is not None:
            self._fill_dates[new_id] = as_of
        self.invalidate_order_cache()

    def settle_single_leg_expiry(self, position: OptionPosition, spot: float) -> bool:
        """Expiry settlement POLICY for a SINGLE-LEG (non-defined-risk-combo) option position.

        Backtest expiry policy (no orphaned stock): a backtest strategy manages OPTIONS
        (its exit rules are all ``close_option``), so any SHARE position an expiry leaves
        behind would ride unmanaged to the end of the run — exercised ITM long calls riding
        to 67-85% of final equity was the OS1 blow-up. Concretely:

          * OTM -> worthless (transaction closed at premium 0) — unchanged.
          * LONG ITM (call or put): NEVER exercised. Settled for cash at INTRINSIC from the
            underlying settlement price ``spot`` (``_expiry_intrinsic``, the formula the
            combo path uses) -- never the expiry bar's premium close, which can carry time
            value that does not exist at expiry. NO share position is created; cash is
            credited intrinsic x multiplier x contracts exactly once, and only when the
            settlement found the leg's transaction.
          * SHORT ITM (call or put): ALWAYS physical assignment at the strike, covered or
            naked — the share leg is the real-world outcome and keeps the assignment loss
            in the book. But the assigned stock is unmanaged here, so EVERY assignment
            schedules a broker-style liquidation of the resulting stock at the NEXT bar's
            open via ``process_pending_assignment_liquidations`` (not only the
            cash-negative case, which previously sold just enough to restore cash >= 0 and
            left the REST of the assigned shares orphaned). A run that sets
            ``hold_assigned_stock`` (the WHEEL) opts out of that last step only — the
            assignment itself is identical, the shares are simply kept.

        Assignment cash always moves at the STRIKE; the long's cash settlement at intrinsic
        is the only premium leg. Deterministic at-expiry settlement — no slippage/commission,
        matching ``settle_option_expiry``. Defined-risk combos must NOT be routed here (they
        unit-settle via ``settle_defined_risk_combo_expiry``).
        """
        strike = float(position.strike)
        is_call = position.option_type == OptionRight.CALL
        intrinsic = _expiry_intrinsic(strike, is_call, spot)
        if intrinsic <= 0.0:   # OTM (or exactly at the money)
            return self.settle_option_expiry(position, close_premium=0.0,
                                             trigger=OptionCloseReason.EXPIRED_OTM)

        contracts = float(position.quantity)
        multiplier = float(position.multiplier or 100)
        shares = int(position.quantity) * int(multiplier)

        if position.side == OrderDirection.SELL:
            # SHORT ITM -> ALWAYS physically assigned (called away / put to us) at the strike.
            share_side = OrderDirection.SELL if is_call else OrderDirection.BUY
            # WHO KEEPS THE STOCK is decided inside, per assignment, only when the delivery
            # opens a lot, and before anything is written (stage-2 E2; ``outcome`` says what
            # was decided, for the log line below).
            outcome: Dict[str, Any] = {}
            # The option leg closes at 0 on a PHYSICAL assignment: the premium is kept in full
            # and the intrinsic value is not paid in cash -- it is carried by the share leg,
            # which moves cash AT THE STRIKE and whose lot starts there. Closing the option
            # row at ``intrinsic`` as well counted the assignment loss twice in the trade
            # rows (cash/equity were right). This is LIVE's convention
            # (``AlpacaAccount._record_option_settlement_order``: settlement ``open_price=0.0``,
            # the equity lot opened at the strike), so sum(row P&L) == the change in equity.
            ok = self.settle_option_expiry(
                position, close_premium=0.0,
                share_side=share_side, shares=shares, share_price=strike,
                trigger=OptionCloseReason.ASSIGNED, outcome=outcome,
            )
            if ok:
                # The stock the assignment ORPHANS (long from a short put, short from a naked
                # call) is unmanaged in a backtest and is scheduled for next-bar liquidation by
                # ``_book_assignment_share_leg`` — which schedules only the part that actually
                # opened a new lot. A COVERED call delivers shares the account already held:
                # that part is booked as a closing fill on the lot's own transaction and there
                # is nothing left to liquidate (scheduling it would sell down an unrelated lot).
                # A HELD assignment (``hold_assigned_stock``, or its member listed in
                # ``hold_assigned_stock_tags``) skips the scheduling entirely — say which
                # happened, or the log reads as a liquidation that never comes.
                logger.warning(
                    "[backtest] short-%s assignment of %d x %s at strike %.2f — %s "
                    "(cash now $%.2f).",
                    "call" if is_call else "put", shares, position.underlying, strike,
                    ("delivered against shares already held (a covered call called away): "
                     "nothing new to hold or liquidate"
                     if not outcome.get("opening") else
                     "HOLDING the assigned stock (the run holds this assignment's stock; the "
                     "strategy's own rules must manage and exit it)"
                     if outcome.get("hold") else
                     "scheduling assignment_liquidation of the assigned stock at the next "
                     "bar's open"),
                    self._cash,
                )
            return ok

        # LONG ITM -> SETTLED FOR CASH AT INTRINSIC, never exercised: the strategy's exits
        # only manage options, so exercised stock would ride unmanaged to the end of the
        # run. NO share position is created.
        #
        # INTRINSIC, not the expiry bar's premium close (review 2026-11-09). On the expiry
        # date the contract has no time value left; the day's last print of a thin contract
        # can still carry some, and booking it (it used to be ``max(close, intrinsic)``)
        # paid long single legs a premium nobody receives at expiry -- while a defined-risk
        # combo settled at pure intrinsic and a short leg was assigned at the strike. The
        # intrinsic comes from the SAME underlying settlement price and the SAME formula
        # (``_expiry_intrinsic``) the combo path uses. ``spot`` is in the lot's own share
        # basis (Task 1a), so a split never mixes contracts here. A bar-priced close remains
        # only for a NON-expiry forced liquidation (``_liquidate_option_lot``).
        premium = float(intrinsic)
        # The EVENT is the live OPEXC (an ITM long resolved at expiry); only the settlement
        # differs (intrinsic cash, no shares) -- see OptionCloseReason.EXERCISED.
        ok = self.settle_option_expiry(position, close_premium=premium,
                                       trigger=OptionCloseReason.EXERCISED)
        if not ok:
            # No transaction to settle against: nothing was booked, so no cash moves either
            # (crediting first used to pay the premium for a leg that stayed held).
            return False
        self._cash += premium * multiplier * contracts
        logger.warning(
            "[backtest] long %s %s ITM at expiry — settled for cash at intrinsic %.4f "
            "(backtests never exercise).",
            "call" if is_call else "put", position.contract_symbol, premium,
        )
        return True

    def process_pending_assignment_liquidations(self) -> bool:
        """Broker-style liquidation of stock orphaned by a short-option assignment.

        A short option is ALWAYS physically assigned at expiry; the resulting stock
        position (LONG from an assigned short put, SHORT from an assigned naked short
        call) is unmanaged by option strategies, so the account closes ALL of it at the
        NEXT bar's OPEN — never more than was assigned, never more than is still held in
        that direction (a pre-existing position the strategy opened itself is untouched,
        and an assignment that merely offset an opposite position leaves nothing to do).
        Each liquidation is priced and charged like an ordinary equity MARKET fill of its
        side -- the open through ``_slip`` (slippage + half the spread, adverse) plus
        ``commission_per_trade`` -- and persists a FILLED closing order (comment
        ``assignment_liquidation``, at the slipped price, NOT flagged ``SYNTHETIC_FILL_KEY``
        because it paid a commission) so the equity move is a visible trade. A symbol with
        no bar this tick stays pending for the next bar. One dict check when nothing is
        pending; equity-only runs never schedule anything — and neither do runs that set
        ``hold_assigned_stock`` (the wheel), for which this method is a permanent no-op
        because ``_book_assignment_share_leg`` never fills the pending dict.

        THE PLEDGED-COVER LOCK APPLIES TO THE SELL-LONG BRANCH (OPT-L1 exit half). This
        method runs AFTER the manage pass, and ``daily_engine`` already documents the
        hazard in prose: the overlay writes a covered call against the assigned shares in
        step 3 and this would sell them on the same bar, leaving a naked short call. Until
        now the ONLY mitigation was the opt-in per-strategy ``hold_assigned_stock``, so
        every arm that is not O_WHEEL was exposed — reproduced on the DEFAULT config.
        The sale is therefore clamped to the unpledged excess and any remainder STAYS
        QUEUED (mirroring the existing "no bar this tick -> retry next bar" idiom rather
        than the unconditional pop), so the shares liquidate the moment the call is bought
        back or expires instead of being silently forgotten. The ``assigned < 0`` branch
        BUYS BACK short stock, which can only ever ADD cover, and is never touched.

        Returns True when any shares were liquidated.
        """
        if not self._pending_assignment_sells:
            return False
        traded_any = False
        for symbol in list(self._pending_assignment_sells.keys()):
            assigned = self._pending_assignment_sells[symbol]
            pos = self._positions.get(symbol)
            qty = float(pos.qty) if pos is not None else 0.0
            # +assigned -> SELL long stock; -assigned -> BUY BACK short stock. Bound by
            # what is actually held in that direction right now.
            held = qty if assigned > 0 else -qty
            if assigned == 0 or held <= 0:
                self._pending_assignment_sells.pop(symbol)  # nothing left to clean up
                continue
            bar = self._price.bar_at(symbol)
            if bar is None or bar.get("open") is None:
                continue  # no bar this tick -> retry next bar
            px = float(bar["open"])
            if px <= 0:
                continue
            to_close = float(min(abs(assigned), held))
            # PLEDGED-COVER lock on the SELL-LONG branch only (see the docstring). The
            # buy-back branch adds cover and is exempt. `locked_out` is what the lock — not
            # the `held` bound — held back, so a run where the lock never bites keeps the
            # historical unconditional pop and stays byte-identical.
            locked_out = 0.0
            if assigned > 0:
                sellable = self._pledged_share_lock(
                    symbol, to_close, context="assignment_liquidation (next-bar orphan sale)")
                locked_out = to_close - sellable
                if sellable <= 0:
                    continue  # stays queued: retry once the short call releases its cover
                to_close = float(sellable)
            signed = -to_close if assigned > 0 else to_close  # sell long / buy back short
            # The liquidation is an ordinary equity MARKET fill of its side and pays what one
            # pays (review 2026-11-09): ``_slip`` (slippage + half the spread, adverse -- a
            # sale fills below the open, a buy-back above it) and ``commission_per_trade``,
            # exactly as ``_apply_fill`` charges. It used to trade at the raw open for free.
            # With all three costs at zero this is the old arithmetic, value for value.
            fill_px = self._slip(px, side_is_buy=(assigned < 0))
            commission = float(self._cfg["commission_per_trade"])
            self._cash -= signed * fill_px
            self._cash -= commission
            self._update_position(symbol, signed, fill_px)
            self._record_stock_liquidation_close(
                symbol, to_close, was_long=(assigned > 0), px=fill_px,
                comment="assignment_liquidation", commission_paid=True,
            )
            logger.warning(
                "[backtest] assignment_liquidation: %s %g x %s @ %.4f (next-bar open %.4f "
                "after slippage/spread; commission $%.2f) — assigned stock is unmanaged in a "
                "backtest; cash now $%.2f.",
                "sold" if assigned > 0 else "bought back", to_close, symbol, fill_px, px,
                commission, self._cash,
            )
            if locked_out > 0:
                # Only the PLEDGED remainder stays queued. Popping it here (what the
                # unconditional pop did) would silently forget orphaned stock the lock
                # merely DEFERRED, leaving it unmanaged to run end — the OS1 blow-up this
                # method exists to prevent.
                self._pending_assignment_sells[symbol] = locked_out
            else:
                self._pending_assignment_sells.pop(symbol)
            traded_any = True
        return traded_any

    def defined_risk_combo_strategy(self, position: OptionPosition) -> Optional[str]:
        """Return the DEFINED-RISK ``option_strategy`` of the combo a leg belongs to, else None.

        A position qualifies when its transaction's PARENT order is a multi-leg option whose
        ``option_strategy`` is one of the defined-risk structures (debit or credit). Single-leg
        options, equities, and UNDEFINED-risk structures (short strangle/straddle, jade_lizard,
        put_ratio_spread) return None so they keep the per-leg share-assignment path.
        """
        txn = self._option_transaction_for_contract(position.contract_symbol)
        if txn is None:
            return None
        entry = self._entry_order_for_transaction(txn)
        if entry is None or getattr(entry, "contract_symbol", None):
            return None  # single-leg (entry carries a contract) -> not a multi-leg combo
        strat = getattr(entry, "option_strategy", None)
        if strat in self.DEFINED_RISK_LONG_STRATEGIES or strat in self.DEFINED_RISK_SHORT_STRATEGIES:
            return strat
        return None

    def settle_defined_risk_combo_expiry(self, positions: List[OptionPosition], spot: float) -> bool:
        """UNIT settlement of a DEFINED-RISK multi-leg combo at expiry.

        Settling a spread/butterfly/condor leg-by-leg into SHARES at each strike does NOT preserve
        the combo's bounded payoff — the deep-ITM legs' gross cash flows (e.g. buy 100 sh @325 =
        -$32.5k) dwarf the account before the offsetting legs net back, blowing equity past the
        defined-risk bound. Instead we settle the WHOLE combo ONCE:

          net_payoff = Σ legs ( sign * intrinsic_per_share * multiplier * contracts )
          where sign = +1 for a LONG leg, -1 for a SHORT leg, and
          intrinsic = max(0, spot-strike) for a call / max(0, strike-spot) for a put.

        This net is mathematically bounded to the structure's defined risk. We apply it directly to
        CASH (the entry premium is already in cash), record a synthetic closing fill per leg (so
        round-trip P&L pairs), zero all leg lots, and create NO per-leg stock positions. A safety
        clamp bounds the realized net to the theoretical [min,max] so data noise can't exceed
        defined risk. ``positions`` are the combo's still-held legs; ``spot`` is the underlying
        close at expiry. Returns True when settled.
        """
        from ba2_common.core.utils import close_transaction_with_logging

        if not positions:
            return False
        txn = self._option_transaction_for_contract(positions[0].contract_symbol)
        if txn is None:
            return False

        # Net intrinsic payoff across the legs (bounded to defined risk by construction).
        net_payoff = 0.0
        strikes: List[float] = []
        for pos in positions:
            intrinsic = _expiry_intrinsic(pos.strike, pos.option_type == OptionRight.CALL, spot)
            sign = 1.0 if pos.side == OrderDirection.BUY else -1.0
            mult = float(pos.multiplier or 100)
            net_payoff += sign * intrinsic * mult * float(pos.quantity)
            strikes.append(float(pos.strike))

        # Safety clamp: a defined-risk combo's expiry payoff magnitude can never exceed the
        # structure's defined risk. Bound both directions so rounding / bad cache data cannot
        # leak past it.
        # The bounds are the held legs' TRUE value range (``position_value_bounds``), so the
        # clamp cannot clip a real liability: the symmetric ``+-width`` below cuts a call
        # butterfly whose upper wing is more than twice its lower, whose expiry payoff
        # exceeds the lower gap in magnitude. Falls back to the symmetric bound only when the
        # legs cannot be expressed.
        try:
            lo, hi = position_value_bounds([
                PayoffLeg(kind=("call" if p.option_type == OptionRight.CALL else "put"),
                          side=p.side, premium=0.0, strike=float(p.strike),
                          ratio=abs(float(p.quantity)), multiplier=float(p.multiplier or 100))
                for p in positions])
        except (ValueError, TypeError) as e:
            # A defined-risk combo whose held legs cannot be expressed is REFUSED, not clamped
            # by a cruder rule: this clamp moves cash, and a wrong bound destroys it. (The mark
            # clamp falls back loudly instead, because a refusal there would abort every bar.)
            raise ComboSettlementRefused(
                f"cannot settle a defined-risk combo at expiry: its held legs have no payoff "
                f"bounds ({type(e).__name__}: {e})") from e
        net_payoff = max(lo, min(net_payoff, hi))

        # Apply the net payoff to cash and book each leg's synthetic close (moves no extra cash).
        self._cash += net_payoff
        # Per leg, the event the OCC would report for it (OTM -> expired, ITM short ->
        # assigned, ITM long -> exercised); the transaction's close_reason is the most
        # consequential of them (``settlement_close_reason``: assigned > exercised >
        # expired_otm) -- the SAME rule the live reconciler applies, independent of leg order.
        leg_triggers = []
        for pos in positions:
            intrinsic = _expiry_intrinsic(pos.strike, pos.option_type == OptionRight.CALL, spot)
            trigger = _expiry_trigger(pos.side, intrinsic > 0.0)
            leg_triggers.append(trigger)
            self._record_option_expiry_close(txn, pos, float(intrinsic), trigger=trigger)
            lot = self._option_positions.get(pos.contract_symbol)
            if lot is not None:
                self._zero_option_lot(lot)

        if self._all_legs_resolved(txn):
            # Carry the NET payoff per contract-share on the transaction row (a hardcoded 0.0
            # threw the realised settlement value away; round-trips had to be consulted).
            denom = float(positions[0].multiplier or 100) * self._combo_structure_count(txn, positions)
            txn.close_price = (net_payoff / denom) if denom > 0 else 0.0
            if not txn.close_date:
                txn.close_date = self._price.now()
            close_transaction_with_logging(
                txn, account_id=self.id,
                close_reason=settlement_close_reason(
                    leg_triggers + self._settled_leg_triggers(txn)),
                additional_data={"strategy": self.defined_risk_combo_strategy(positions[0])},
            )
            update_instance(txn)
        logger.info(
            "[backtest] defined-risk combo unit-settled at expiry: net payoff $%.2f (bounded).",
            net_payoff,
        )
        return True

    def _combo_expiry_bound(self, txn: Transaction, positions: List[OptionPosition],
                            strikes: List[float]) -> Optional[float]:
        """Max |net payoff| a defined-risk combo can realise at expiry.

        ``strategy-aware width x multiplier x structures`` (the same width rule the MTM clamp
        uses — ``_defined_risk_width_per_structure``). ``structures`` comes from the combo's
        PARENT order quantity (the same source ``_option_group_bounds`` uses): ``max(leg qty)``
        counted a 1-2-1 butterfly's 2x body as the structure count, doubling the bound.
        Falls back to ``min(leg quantities)`` when the parent is unresolvable. The multiplier
        is the legs' (not a hardcoded 100). Returns None when the structure cannot be bounded.
        """
        entry = self._entry_order_for_transaction(txn)
        strategy = getattr(entry, "option_strategy", None) if entry is not None else None
        width_per = self._defined_risk_width_per_structure(strategy, strikes)
        if width_per is None:
            return None
        structures = self._combo_structure_count(txn, positions, entry=entry)
        if structures <= 0:
            return None
        multiplier = float(positions[0].multiplier or 100)
        return width_per * multiplier * structures

    def _combo_structure_count(self, txn: Transaction, positions: List[OptionPosition],
                               entry: Optional[TradingOrder] = None) -> float:
        """Structure count of a multi-leg combo: the PARENT order's quantity.

        Falls back to ``min(leg quantities)`` when the parent is unresolvable (never
        ``max`` — that counts a 1-2-1 butterfly's 2x body as the structure count). ``entry``
        skips the transaction lookup when the caller already resolved it.
        """
        if entry is None:
            entry = self._entry_order_for_transaction(txn)
        structures = abs(float(entry.quantity)) if (entry is not None and entry.quantity) else 0.0
        if structures <= 0:
            structures = min(float(p.quantity) for p in positions)
        return structures

    def _record_option_expiry_close(
        self, txn: Transaction, position: OptionPosition, close_premium: float, *,
        trigger: OptionCloseReason,
    ) -> None:
        """Persist a synthetic FILLED closing order for an expiring option leg.

        The closing side is the opposite of how the leg was opened (a SHORT leg is bought back,
        a LONG leg is sold), the fill quantity is the leg's contract count, and ``open_price`` is
        the per-share settlement premium (0 for worthless AND for an assigned short, whose intrinsic
        is carried by the share leg; non-zero only for a long sell-to-close / forced liquidation).
        This is a BOOK-KEEPING order only: it records the round-trip close so
        ``get_round_trip_trades`` pairs the option's open and close with the correct realised
        premium P&L. It moves NO cash and no commission (marked ``SYNTHETIC_FILL_KEY``).

        It carries the leg's ``exit_record`` (``option_trade_record.exit_record``) with
        ``trigger`` -- the SAME record every option close writes, so the trade row reads WHY
        the leg closed instead of guessing it. A settlement prices from no quote, so the leg
        is named in ``legs_without_quote``.
        """
        record = option_exit_record(trigger, legs_without_quote=[position.contract_symbol])
        close_side = (
            OrderDirection.BUY if position.side == OrderDirection.SELL else OrderDirection.SELL
        )
        as_of = self._price.now()
        # Link the closing order to the transaction's ENTRY (depends_on_order) so it is classified
        # as a DEPENDENT leg — never as an entry. ``_entry_order_for_transaction`` returns the
        # earliest order with ``depends_on_order IS NULL``; without this link the closing order
        # (whose SIM created_at predates the real entry's WALL-clock created_at) would be mistaken
        # for the entry and break the sibling leg's transaction lookup on a multi-leg spread.
        entry = self._entry_order_for_transaction(txn)
        order = TradingOrder(
            account_id=self.id,
            symbol=position.contract_symbol,
            underlying_symbol=position.underlying,
            quantity=abs(float(position.quantity)),
            filled_qty=abs(float(position.quantity)),
            side=close_side,
            order_type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            open_price=float(close_premium),
            asset_class=AssetClass.OPTION,
            multiplier=position.multiplier or 100,
            contract_symbol=position.contract_symbol,
            option_type=position.option_type,
            strike=position.strike,
            expiry=position.expiry,
            transaction_id=txn.id,
            depends_on_order=(entry.id if entry is not None else None),
            open_type=OrderOpenType.AUTOMATIC,
            broker_order_id=self._next_broker_id(),
            comment="option_expiry_close",
            created_at=as_of,
            data={"exit_record": record, SYNTHETIC_FILL_KEY: True},
        )
        new_id = add_instance(order)
        if new_id is not None:
            self._fill_dates[new_id] = as_of
        self.invalidate_order_cache()

    def _settled_leg_triggers(self, txn: Transaction) -> List[str]:
        """The settlement triggers already recorded on ``txn``'s synthetic expiry closes (an
        earlier leg that settled on its own), for ``settlement_close_reason``."""
        out: List[str] = []
        for o in self.get_orders():
            if o.transaction_id != txn.id or o.comment != "option_expiry_close":
                continue
            rec = (o.data or {}).get("exit_record")
            trig = rec.get("trigger") if isinstance(rec, dict) else None
            if trig in ("assigned", "exercised", "expired_otm"):
                out.append(trig)
        return out

    def _all_legs_resolved(self, txn: Transaction) -> bool:
        """True when every FILLED option leg on ``txn`` now has a matching closing fill.

        A leg is "resolved" once its opening fill is offset by a closing fill on the SAME
        contract (recorded by ``_record_option_expiry_close``). For a single-leg option this is
        true as soon as the one leg settles; for a multi-leg spread it becomes true only after the
        last leg has settled — which is when the shared transaction may be closed.
        """
        executed = OrderStatus.get_executed_statuses()
        net: Dict[str, float] = {}
        for o in self.get_orders():
            if o.transaction_id != txn.id:
                continue
            if getattr(o, "asset_class", None) != AssetClass.OPTION:
                continue
            if not o.contract_symbol:  # skip the multi-leg PARENT (net-only, no contract)
                continue
            if o.status not in executed or not (o.filled_qty or o.quantity):
                continue
            qty = float(o.filled_qty or o.quantity)
            signed = qty if o.side == OrderDirection.BUY else -qty
            net[o.contract_symbol] = net.get(o.contract_symbol, 0.0) + signed
        return all(abs(v) < 1e-9 for v in net.values())

    def _option_transaction_for_contract(self, contract_symbol: str) -> Optional[Transaction]:
        """The OPENED option transaction that TRADES ``contract_symbol``.

        Matches the single-leg case (the transaction's ENTRY order IS the contract) AND the
        multi-leg case (the entry is the PARENT with no ``contract_symbol``, and the contract is
        carried by one of its FILLED child legs). Without the child-leg match a spread leg's
        expiry settlement could not find its transaction, so the legs never settled (the strangle
        assignment defect: option lots persisted, no share conversion, equity mis-marked).
        """
        txns = transactions_where(status=TransactionStatus.OPENED)
        for t in txns:
            entry = self._entry_order_for_transaction(t)
            if entry is None or getattr(entry, "asset_class", None) != AssetClass.OPTION:
                continue
            # single-leg: the entry itself carries the contract.
            if entry.contract_symbol == contract_symbol:
                return t
            # multi-leg: the entry is the parent (no contract) -> match a child leg's contract.
            if not entry.contract_symbol:
                for leg in self.get_orders():
                    if (
                        leg.parent_order_id == entry.id
                        and leg.contract_symbol == contract_symbol
                    ):
                        return t
        return None

    # ======================================================================
    # Trading abstracts — baseline; expanded into the full engine in Task 3
    # ======================================================================
    def _next_broker_id(self) -> str:
        self._broker_seq += 1
        return f"BT-{self.id}-{self._broker_seq}"

    def _submit_order_impl(
        self,
        trading_order: TradingOrder,
        tp_price: Optional[float] = None,
        sl_price: Optional[float] = None,
        is_closing_order: bool = False,
        use_complex_order: bool = False,
    ) -> Any:
        """Called by the INHERITED ``submit_order`` after validation/persistence.

        ``use_complex_order`` is the live wash-trade escape (see docs/WASHTRADE-LOCK.md). It can
        be set only on a SHARED book (``_is_washtrade_lock_candidate`` is off otherwise): the
        inherited ``submit_order`` then skips its TP/SL adjust block because the BROKER builds the
        legs, so the simulated broker records them on the transaction here.

        Assign a synthetic broker id and mark the order working; the per-bar fill engine
        (``refresh_orders``) decides when/whether it fills. We do NOT reimplement
        ``submit_order`` (it is inherited and exercises the real validation path).

        Idempotency guard (mirrors AlpacaAccount): an order that already carries a
        broker_order_id was already "sent" — never re-stamp it.

        A WAITING_TRIGGER dependent leg keeps its WAITING_TRIGGER status (it must wait for
        its parent to reach the trigger status before becoming live); everything else
        becomes ACCEPTED (working / active per get_active_statuses()).
        """
        if trading_order.broker_order_id:
            return trading_order
        trading_order.broker_order_id = self._next_broker_id()
        if trading_order.status != OrderStatus.WAITING_TRIGGER:
            trading_order.status = OrderStatus.ACCEPTED
        if use_complex_order and trading_order.transaction_id and (tp_price or sl_price):
            # A COMPLEX submission (the wash-trade exemption): AccountInterface.submit_order skips its adjust block
            # because the BROKER builds the legs -- here the simulated broker records them on the transaction,
            # exactly what that block would have done. Reachable only on a shared book (the gate is off otherwise).
            txn = get_instance(Transaction, trading_order.transaction_id)
            if txn is not None:
                self.adjust_tp_sl(txn, tp_price, sl_price, source="complex_submit")
        update_instance(trading_order)
        return trading_order

    def reduce_transaction(self, transaction_id: int, quantity: float) -> dict:
        """PARTIAL close in the simulator: one closing MARKET order for ``quantity``, linked to
        the transaction and submitted as a closing order.

        Overrides the live default (``TransactionHelper.adjust_quantity_with_tpsl``) for the
        reason ``AccountInterface.reduce_transaction`` gives: live must cancel and re-arm the
        broker's resting TP/SL legs around a partial close, the simulator has none. Its lean
        brackets (``_apply_bracket_exits``) read the NET FILLED quantity every bar, so the
        remainder stays protected at the transaction's TP/SL with no leg to resize, and the
        pledged-cover lock in ``_apply_fill`` still guards the sale. The transaction stays
        OPENED (FILLED is not terminal, and the position is not balanced)."""
        transaction = get_instance(Transaction, transaction_id)
        refusal = self._reduce_transaction_refusal(transaction, quantity)
        if refusal:
            logger.error("reduce_transaction(%s, %s): %s", transaction_id, quantity, refusal)
            return {"success": False, "message": refusal, "close_order_ids": []}
        close_side = (OrderDirection.SELL if transaction.side == OrderDirection.BUY
                      else OrderDirection.BUY)
        order = TradingOrder(
            account_id=self.id, symbol=transaction.symbol, quantity=float(quantity),
            side=close_side, order_type=OrderType.MARKET, transaction_id=transaction.id,
            comment=f"Partial close of transaction {transaction.id}")
        submitted = self.submit_order(order, is_closing_order=True)
        if not submitted:
            return {"success": False, "message": "partial close submission returned nothing",
                    "close_order_ids": []}
        return {"success": True,
                "message": f"Partial close of {quantity:g} {transaction.symbol} submitted",
                "close_order_ids": [getattr(submitted, "id", None)]}

    def cancel_order(self, order_id: str) -> Any:
        """Cancel a working order (reserved cash/position is notional-only in this sim)."""
        o = self.get_order(order_id)
        if o is None:
            return None
        o.status = OrderStatus.CANCELED
        update_instance(o)
        self.invalidate_order_cache()  # o may be a fresh DB instance, not the cached one
        return o

    def modify_order(self, order_id: str) -> Any:
        """In-place pre-fill edit of a working order.

        The live ``modify_order`` signature is ``modify_order(self, order_id)`` (no
        trading_order param) — the caller mutates the order row, then calls this to
        "push" the change to the broker. In the sim there is no broker round-trip, so we
        simply re-persist the (non-terminal) order. A terminal order cannot be modified.
        """
        o = self.get_order(order_id)
        if o is None or o.status in OrderStatus.get_terminal_statuses():
            return None
        update_instance(o)
        self.invalidate_order_cache()  # o may be a fresh DB instance, not the cached one
        return o

    def adjust_tp(self, transaction: Transaction, new_tp_price: float, source: str = "") -> bool:
        """Record a take-profit level on the transaction (LEAN SIMULATOR — no leg order).

        The fill engine's ``_apply_bracket_exits`` checks ``transaction.take_profit`` directly
        against each bar and synthesizes the closing order when it is crossed — there is NO
        pre-staged WAITING_TRIGGER/OCO leg order (that live-broker mechanism is not modelled in the
        backtest; it only cost ORM churn with no economic effect). TP for a LONG closes with a
        SELL_LIMIT at ``new_tp_price``; for a SHORT a BUY_LIMIT. Idempotent — safe to re-issue every
        manage bar (a trailing/updated level just overwrites the stored value). Returns False if the
        entry order can't be found or the price is invalid.
        """
        if not new_tp_price or new_tp_price <= 0:
            return False
        if self._entry_order_for_transaction(transaction) is None:
            return False
        transaction.take_profit = new_tp_price
        update_instance(transaction)
        return True

    def adjust_sl(self, transaction: Transaction, new_sl_price: float, source: str = "") -> bool:
        """Record a stop-loss level on the transaction (LEAN SIMULATOR — no leg order).

        Mirror of ``adjust_tp``: ``_apply_bracket_exits`` closes with a SELL_STOP (long) / BUY_STOP
        (short) at ``new_sl_price`` when a bar crosses it. No WAITING_TRIGGER leg; idempotent.
        """
        if not new_sl_price or new_sl_price <= 0:
            return False
        if self._entry_order_for_transaction(transaction) is None:
            return False
        transaction.stop_loss = new_sl_price
        update_instance(transaction)
        return True

    def adjust_tp_sl(
        self,
        transaction: Transaction,
        new_tp_price: Optional[float] = None,
        new_sl_price: Optional[float] = None,
        source: str = "",
    ) -> bool:
        """Record a paired TP+SL on the transaction (LEAN SIMULATOR — no OCO leg order).

        Both levels live independently as ``transaction.take_profit``/``stop_loss``;
        ``_apply_bracket_exits`` fills whichever the bar crosses first (STOP wins on a straddle,
        the conservative worst case) and closes the trade. No single ``OrderType.OCO`` leg is
        materialised.
        """
        ok = True
        if new_tp_price is not None:
            ok &= self.adjust_tp(transaction, new_tp_price, source=source)
        if new_sl_price is not None:
            ok &= self.adjust_sl(transaction, new_sl_price, source=source)
        return ok

    # ======================================================================
    # Fill helpers (baseline MARKET path; Task 3 adds LIMIT/STOP/OCO branches)
    # ======================================================================
    def _bar_for_fill(self, order, as_of: datetime) -> Optional[Dict[str, float]]:
        """The bar an order fills against, per the configured fill model."""
        if self._cfg["fill_model"] == "same_bar_close":
            return self._price.bar_at(order.symbol, as_of)
        return self._price.next_bar(order.symbol, as_of)  # default: next_bar_open

    def _slip(self, px: float, side_is_buy: bool) -> float:
        """Apply slippage + half the bid-ask spread in the worsening direction (buys up, sells
        down). MARKET and STOP fills trade INTO the spread immediately once triggered (a stop
        becomes a market order), so the cost lands entirely on the fill PRICE here -- unlike a
        LIMIT fill, whose spread cost instead widens the TRIGGER threshold (see
        ``_limit_trigger_price``). spread_bps defaults to 0.0 (optional setting) so an existing
        config that never set it is an exact no-op, identical to before this was added."""
        bps = float(self._cfg["slippage_bps"]) / 10_000.0
        bps += float(self._cfg.get("spread_bps", 0.0)) / 10_000.0 / 2.0
        return px * (1.0 + bps) if side_is_buy else px * (1.0 - bps)

    def _limit_trigger_price(self, limit_price: float, is_sell: bool) -> float:
        """The RAW market price a LIMIT order's underlying mid/last must reach for a fill at
        ``limit_price`` to be realistic given a round-trip bid-ask spread: a SELL_LIMIT only
        crosses the BID, so the market needs to trade half-spread ABOVE the limit; a BUY_LIMIT
        only crosses the ASK, so half-spread BELOW. The fill price stays ``limit_price`` (the
        net target actually realized once the wider threshold is crossed) -- this only makes
        the order HARDER to trigger, so a marginal TP can miss the window entirely and the
        trade resolves via its SL/timeout instead, unlike a flat pnl haircut which can't change
        which exit a trade takes. spread_bps=0.0 (default) returns ``limit_price`` unchanged."""
        frac = float(self._cfg.get("spread_bps", 0.0)) / 10_000.0 / 2.0
        return limit_price * (1.0 + frac) if is_sell else limit_price * (1.0 - frac)

    def _gap_stop_fill(self, stop: float, bar: Dict[str, float], is_sell: bool) -> float:
        """Stop fill price, accounting for a bar that GAPPED THROUGH the stop (2026-07-26).

        A stop becomes a MARKET order the moment it is touched, so if the bar OPENED already
        beyond the stop the fill happens at that open, not at the stop. Before this, the engine
        only tested ``bar.low <= stop`` and filled at ``stop`` — which silently assumed you
        always got your stop price no matter how far the market gapped past it, understating
        losses precisely where real stops fail worst (overnight/earnings gaps).

        Returns the WORSE of stop/open for the closing side: a SELL stop (closing a long) fills
        at the lower of the two, a BUY stop (closing a short) at the higher. A bar with no open
        falls back to the stop (previous behaviour).
        """
        # CONFIGURABLE, because it encodes a real disagreement about execution.
        #
        # A plain stop becomes a MARKET order when touched, so a gap through it fills at the
        # open -- that is what stops DO, and it is why SELL_STOP_LIMIT exists (it floors the
        # price, at the risk of not filling at all). Modelling it is the accurate default.
        #
        # ``assume_stop_fills_at_price`` = True instead assumes the stop price is always
        # obtained. That is only true for a stop-LIMIT, and it makes gap risk invisible --
        # which matters most on low-priced/volatile names where overnight gaps are routine.
        # Kept as an explicit, named setting rather than a silent behaviour so the assumption
        # shows up in the run config instead of being buried in the engine.
        if self._cfg.get("assume_stop_fills_at_price"):
            return stop
        o = bar.get("open")
        if o is None:
            return stop
        o = float(o)
        return min(stop, o) if is_sell else max(stop, o)

    def _gap_limit_fill(self, limit: float, bar: Dict[str, float], is_sell: bool) -> float:
        """Limit fill price, accounting for a favourable gap (2026-07-26).

        A limit order fills at its price OR BETTER, so a bar that OPENED beyond the limit fills
        at that open. The mirror of _gap_stop_fill and deliberately shipped WITH it: modelling
        only the adverse gap would bias results pessimistic, just as modelling neither biased
        stops optimistic. Returns the BETTER of limit/open for the closing side.
        """
        o = bar.get("open")
        if o is None:
            return limit
        o = float(o)
        return max(limit, o) if is_sell else min(limit, o)

    def _trigger_thresholds(self, order) -> tuple:
        """The (trig_hi, trig_lo) PLAIN-float price thresholds for a working equity order.

        These mirror EXACTLY the price comparisons in ``_evaluate_fill`` so a cheap per-bar
        pre-check (``bar.high >= trig_hi or bar.low <= trig_lo``) lets through precisely the
        bars that could trigger a fill — the full (ORM-heavy) ``_evaluate_fill`` then makes the
        real decision. The thresholds are CACHED as plain (non-mapped) attributes on the order
        (``_trig_hi`` / ``_trig_lo``) on first evaluation so subsequent bars read plain floats,
        not instrumented SQLModel columns. A leg is never mutated in place (adjust_tp/sl REPLACES
        it with a fresh order), so the cache is always consistent with the order's prices.

          * MARKET     -> always triggers (hi=-inf so ``bar.high >= -inf`` is always True).
          * BUY_LIMIT  -> fills iff bar.low  <= limit  -> trig_lo = limit.
          * SELL_LIMIT -> fills iff bar.high >= limit  -> trig_hi = limit.
          * BUY_STOP   -> triggers iff bar.high >= stop -> trig_hi = stop.
          * SELL_STOP  -> triggers iff bar.low  <= stop -> trig_lo = stop.
          * OCO        -> both a stop side and a limit side -> trig_hi AND trig_lo set (the
                         side mapping differs by direction but each side is exactly one of
                         {bar.high >= X} / {bar.low <= X}; see ``_evaluate_oco_fill``).
        """
        hi = getattr(order, "_trig_hi", None)
        if hi is not None or getattr(order, "_trig_lo", None) is not None:
            return order._trig_hi, order._trig_lo

        INF = float("inf")
        trig_hi = INF   # the price bar.high must REACH (>=) to possibly trigger; INF = never via high
        trig_lo = -INF  # the price bar.low  must REACH (<=) to possibly trigger; -INF = never via low
        ot = order.order_type
        if ot == OrderType.MARKET:
            trig_hi = -INF  # always triggers (bar.high >= -inf is always True)
        elif ot == OrderType.BUY_LIMIT:
            trig_lo = self._limit_trigger_price(float(order.limit_price), is_sell=False)
        elif ot == OrderType.SELL_LIMIT:
            trig_hi = self._limit_trigger_price(float(order.limit_price), is_sell=True)
        elif ot == OrderType.BUY_STOP:
            trig_hi = float(order.stop_price)
        elif ot == OrderType.SELL_STOP:
            trig_lo = float(order.stop_price)
        elif ot == OrderType.OCO:
            # Both legs present: one side is a {bar.high >= X} test, the other {bar.low <= X}.
            # SELL OCO (closing long):  TP SELL_LIMIT (high>=limit), SL SELL_STOP (low<=stop).
            # BUY  OCO (closing short): SL BUY_STOP   (high>=stop),  TP BUY_LIMIT  (low<=limit).
            # The TP (limit) side's threshold is spread-widened; the SL (stop) side is not (its
            # spread cost lands on the fill PRICE via _slip once triggered, not the threshold).
            is_sell = order.side == OrderDirection.SELL
            tp = order.limit_price
            sl = order.stop_price
            if is_sell:
                if tp is not None:
                    trig_hi = self._limit_trigger_price(float(tp), is_sell=True)
                if sl is not None:
                    trig_lo = float(sl)
            else:
                if sl is not None:
                    trig_hi = float(sl)
                if tp is not None:
                    trig_lo = self._limit_trigger_price(float(tp), is_sell=False)
        # else: unknown type -> never triggers via the gate (INF/-INF). _evaluate_fill returns
        # None for it anyway, so the gate (which would skip it) stays results-identical.
        order._trig_hi = trig_hi
        order._trig_lo = trig_lo
        return trig_hi, trig_lo

    def _evaluate_fill(self, order, as_of: datetime) -> Optional[float]:
        """Return the fill price for ``order`` against the chosen bar, or None if untriggered.

        Per-type rules (the bar's [low, high] range is the day's traded range):
          * MARKET            -> fills at the bar's open (or close for same_bar_close),
                                 worsened by slippage.
          * BUY_LIMIT         -> fills at the limit iff bar.low  <= limit (price traded down to it).
          * SELL_LIMIT        -> fills at the limit iff bar.high >= limit (price traded up to it).
          * BUY_STOP          -> triggers iff bar.high >= stop; fills at stop +slippage, or at
                                 the bar OPEN when the bar gapped above the stop.
          * SELL_STOP         -> triggers iff bar.low  <= stop; fills at stop -slippage, or at
                                 the bar OPEN when the bar gapped below the stop.
          * OCO (TP+SL leg)   -> evaluate TP (limit) and SL (stop) sides; fill the side the
                                 bar crosses (SL preferred when the bar straddles both, the
                                 conservative assumption that the stop hit first).
        """
        bar = self._bar_for_fill(order, as_of)
        if bar is None:
            return None
        ot = order.order_type

        if ot == OrderType.MARKET:
            ref = bar["close"] if self._cfg["fill_model"] == "same_bar_close" else bar["open"]
            return self._slip(ref, order.side == OrderDirection.BUY)

        if ot == OrderType.BUY_LIMIT:
            trig = self._limit_trigger_price(float(order.limit_price), is_sell=False)
            return (self._gap_limit_fill(float(order.limit_price), bar, is_sell=False)
                    if bar["low"] <= trig else None)
        if ot == OrderType.SELL_LIMIT:
            trig = self._limit_trigger_price(float(order.limit_price), is_sell=True)
            return (self._gap_limit_fill(float(order.limit_price), bar, is_sell=True)
                    if bar["high"] >= trig else None)

        if ot == OrderType.BUY_STOP:
            return (self._slip(self._gap_stop_fill(float(order.stop_price), bar, is_sell=False), True)
                    if bar["high"] >= order.stop_price else None)
        if ot == OrderType.SELL_STOP:
            return (self._slip(self._gap_stop_fill(float(order.stop_price), bar, is_sell=True), False)
                    if bar["low"] <= order.stop_price else None)

        if ot == OrderType.OCO:
            return self._evaluate_oco_fill(order, bar)

        return None

    def _evaluate_oco_fill(self, order, bar: Dict[str, float]) -> Optional[float]:
        """Fill price for an OCO leg (limit_price=TP, stop_price=SL) against ``bar``.

        The OCO closes the position, so its ``side`` is opposite the entry:
          * SELL OCO (closing a LONG):  TP = SELL_LIMIT @ limit (bar.high >= TP),
                                        SL = SELL_STOP  @ stop  (bar.low  <= SL).
          * BUY  OCO (closing a SHORT): TP = BUY_LIMIT  @ limit (bar.low  <= TP),
                                        SL = BUY_STOP   @ stop  (bar.high >= SL).
        When a single bar's range crosses BOTH legs we fill the STOP (loss) side — the
        conservative, no-look-ahead assumption (intrabar order is unknown).
        """
        tp = order.limit_price
        sl = order.stop_price
        is_sell = order.side == OrderDirection.SELL  # closing a long

        if is_sell:
            sl_hit = sl is not None and bar["low"] <= sl
            tp_trig = self._limit_trigger_price(float(tp), is_sell=True) if tp is not None else None
            tp_hit = tp_trig is not None and bar["high"] >= tp_trig
            if sl_hit:
                # stop -slippage, or the OPEN when the bar gapped below it (see _gap_stop_fill)
                return self._slip(self._gap_stop_fill(float(sl), bar, is_sell=True), False)
            if tp_hit:
                # limit, or the OPEN when the bar gapped above it (trigger was widened)
                return self._gap_limit_fill(float(tp), bar, is_sell=True)
            return None
        else:
            sl_hit = sl is not None and bar["high"] >= sl
            tp_trig = self._limit_trigger_price(float(tp), is_sell=False) if tp is not None else None
            tp_hit = tp_trig is not None and bar["low"] <= tp_trig
            if sl_hit:
                return self._slip(self._gap_stop_fill(float(sl), bar, is_sell=False), True)
            if tp_hit:
                return self._gap_limit_fill(float(tp), bar, is_sell=False)
            return None

    def _apply_fill(self, order, fill_px: float, as_of: datetime) -> None:
        """Apply a fill to cash + ledger and mark the order FILLED."""
        qty = float(order.quantity) if order.quantity is not None else 0.0
        signed = qty if order.side == OrderDirection.BUY else -qty
        commission = float(self._cfg["commission_per_trade"])
        # CASH-SECURED safeguard (O(1)): a BUY that OPENS/ADDS to a long must never drive cash
        # negative — the backtest must not silently run on leverage. The classic RM already
        # self-limits (get_available_balance goes negative once capital is deployed, so it sizes
        # 0), so in a correct run this NEVER fires; it's a regression guard. If it ever trips we
        # log it LOUDLY and clamp the fill to the affordable share count (cancel if not even 1),
        # so a future sizing regression fails visibly + stays cash-secured instead of leveraging.
        if signed > 0 and fill_px > 0:
            cur = self._positions.get(order.symbol)
            if (cur.qty if cur else 0.0) >= 0 and signed * fill_px + commission > self._cash + 1e-6:
                affordable = int((self._cash - commission) / fill_px)
                if self.shared_by_experts:
                    self._note_fill_cut(order, qty, max(0, affordable), "shares")
                logger.error(
                    "BACKTEST cash-secured safeguard TRIPPED on %s: BUY %g @ %.4f "
                    "(cost $%.2f + $%.2f commission = $%.2f) exceeds cash $%.2f -> clamping to "
                    "%d share(s). The RM over-sized; the engine bounds deployment to available "
                    "cash. NOTE the commission: the test is cost+commission, so a line where the "
                    "bare cost looks affordable is not a false trip.",
                    order.symbol, qty, fill_px, signed * fill_px, commission,
                    signed * fill_px + commission, self._cash, max(0, affordable),
                )
                if affordable < 1:
                    order.status = OrderStatus.CANCELED
                    order.quantity = 0
                    update_instance(order)
                    self._cancel_oco_sibling(order)
                    return
                qty = float(affordable)
                signed = qty
                order.quantity = qty
        # PLEDGED-COVER safeguard (OPT-L1 exit half) — the SELL-side MIRROR of the
        # cash-secured block above, and the single choke point for every strategy-driven
        # share sale (the working-order loop in refresh_orders and _apply_bracket_exits both
        # land here). A broker LOCKS the shares that collateralise a written call; the
        # simulator did not, so O_CC's trailing stop sold the collateral and left four
        # measurably NAKED short calls standing for up to 40 bars. _pledged_share_lock owns
        # the reasoning, the tri-state pledge and the (deduped) LOUD log; it returns `qty`
        # untouched for equity-only runs, for a sell from flat/short, and whenever the pledge
        # is a MEASURED zero — so every path that was correct before is byte-identical.
        #
        # Unlike the cash-secured branch this does NOT cancel the OCO sibling: the position
        # is still OPEN and still needs its other protective leg. The exit is refused, not
        # the position abandoned — a re-armed TP/SL simply retries on the next bar and gets
        # through the moment the call is bought back or expires.
        if signed < 0 and qty > 0:
            sellable = self._pledged_share_lock(
                order.symbol, qty,
                context=f"order {order.broker_order_id} / {order.comment or 'no comment'}")
            if sellable <= 0:
                order.status = OrderStatus.CANCELED
                order.quantity = 0
                update_instance(order)
                return
            if sellable < qty:
                qty = float(sellable)
                signed = -qty
                order.quantity = qty  # persist, or refresh_transactions' net-filled
                #                       arithmetic disagrees with the ledger
        # Buying spends cash (signed>0 -> cash decreases); selling adds cash.
        self._cash -= signed * fill_px
        self._cash -= commission
        self._update_position(order.symbol, signed, fill_px)
        order.filled_qty = qty
        order.open_price = fill_px
        order.status = OrderStatus.FILLED
        update_instance(order)
        # Record the SIMULATED fill bar (not wall-clock) so the trade history is deterministic.
        if order.id is not None:
            self._fill_dates[order.id] = as_of
        # An ENTRY's protective levels were built before the fill; live re-bases them to the real
        # fill the moment the entry is FILLED (TradeManager). Same function here (see below).
        if order.depends_on_order is None and order.transaction_id is not None:
            self._note_entry_fill_bar(order, as_of)
            self._rebase_levels_at_entry_fill(order, fill_px)

    #: MEASUREMENT HOOK ONLY (tools/measure_variant.py ``+norebase``; tests). Never set it in a
    #: production path: the re-base is part of the simulation, like live's.
    _MEASURE_NO_FILL_REBASE = False

    def fill_rebase_record(self) -> Dict[str, Any]:
        """The ``results["fill_rebase"]`` block: whether the re-base was on, and what it did."""
        return {"enabled": not self._MEASURE_NO_FILL_REBASE,
                **{k: int(v) for k, v in (self.__dict__.get("fill_rebase_counters")
                                          or FILL_REBASE_COUNTER_KEYS).items()}}

    def _rebase_levels_at_entry_fill(self, order, fill_px: float) -> None:
        """Re-base the entry transaction's stop/target to the entry's REAL fill (equity only).

        LIVE does this in ``TradeManager._check_all_waiting_trigger_orders`` when the parent entry
        reaches FILLED; this calls the SAME pure function (``rebase_levels_at_fill``), with the
        same inputs:

          * reference = ``resolve_tpsl_reference_price`` of the entry (its limit price, else the
            recommendation's ``price_at_date``, which in the backtest IS the decision price the
            levels were built from -- on the intraday clock the close of the latest ended bar, on
            the daily clock the decision day's close). The live-quote link of that chain is not
            used: a missing reference skips the stop re-base LOUDLY (warning + counter), exactly
            like live skips an order with no ``tpsl_reference_price``.
          * fill = the entry's fill price (slippage included), the next bar's open.
          * minimum take-profit % = ``resolve_min_take_profit_pct`` of the entry's recommendation.

        Once per transaction, on the FIRST entry fill, and only for the levels that exist at that
        moment (a level set after the fill was already built from the fill). The bracket test
        (``_apply_bracket_exits``) reads the transaction, so the re-based levels are the ones tested
        on every later bar. The pre-fill levels stay on ``transaction.meta_data["fill_rebase"]``.
        """
        if self._MEASURE_NO_FILL_REBASE:
            return
        from ba2_common.core.tpsl_fill_rebase import (
            FillRebaseRefused, read_anchor, rebase_levels_at_fill, resolve_tpsl_reference_price,
            stamp_anchor)
        done = self.__dict__.setdefault("_fill_rebased_txn_ids", set())
        txn_id = order.transaction_id
        if txn_id in done:
            return
        txn = get_instance(Transaction, txn_id)
        if txn is None or txn.side != order.side or txn.status != TransactionStatus.WAITING:
            return  # a closer, a scale-in on an open position, or a transaction already live
        done.add(txn_id)
        tp, sl = txn.take_profit, txn.stop_loss
        if not tp and not sl:
            return
        counters = self.__dict__.setdefault("fill_rebase_counters", dict(FILL_REBASE_COUNTER_KEYS))
        counters["entries_with_levels"] += 1
        counters["entries_with_stop"] += int(bool(sl))

        def _rec_price():
            rec_id = order.expert_recommendation_id
            if not rec_id:
                return None
            from ba2_common.core.models import ExpertRecommendation
            rec = get_instance(ExpertRecommendation, rec_id)
            return rec.price_at_date if rec is not None else None

        # The price the stop was COMPUTED FROM, stamped when it was set (TradeActions / the safeguard
        # tail); the entry-order chain below is only the fallback for a stop that carries no stamp.
        stamped = read_anchor(txn.meta_data, "stop")
        ref = resolve_tpsl_reference_price(None, order.limit_price, _rec_price, lambda: None,
                                           stamped_stop_anchor=stamped)
        if sl and stamped is None:
            counters["fallback_reference"] += 1
        rebase_stop = bool(ref) and ref > 0
        if sl and not rebase_stop:
            counters["no_reference"] += 1
            logger.warning(
                "[backtest] stop of %s %s NOT re-based to the fill: no stamped anchor and the entry has "
                "no reference price (no limit price, no recommendation price_at_date); the stop keeps "
                "its pre-fill level", order.symbol, txn_id)
        from ba2_common.core.TradeActions import resolve_min_take_profit_pct
        try:
            adj = rebase_levels_at_fill(
                is_long=order.side == OrderDirection.BUY, fill_price=fill_px, reference_price=ref,
                take_profit=tp, stop_loss=sl, rebase_stop=rebase_stop, apply_tp_floor=bool(tp),
                min_take_profit_pct=(resolve_min_take_profit_pct(order.expert_recommendation_id)
                                     if tp else None))
        except FillRebaseRefused as e:
            raise RuntimeError(
                f"[backtest] cannot re-base the protective levels of {order.symbol} "
                f"(transaction {txn_id}) to its fill: {e}") from e
        record = {
            "reference_price": ref, "fill_price": fill_px,
            "stop_loss_pre_fill": sl, "take_profit_pre_fill": tp,
            "stop_loss": adj.stop_loss, "take_profit": adj.take_profit,
            "stop_rebased": adj.stop_rebased, "tp_floored": adj.tp_floored,
        }
        self.__dict__.setdefault("_fill_rebase_records", {})[txn_id] = record
        if not adj.changed:
            return      # nothing moved: no level rewritten, nothing persisted
        counters["rebased"] += 1
        counters["stop_rebased"] += int(adj.stop_rebased)
        counters["tp_floored"] += int(adj.tp_floored)
        meta = dict(txn.meta_data) if txn.meta_data else {}
        meta["fill_rebase"] = record
        if adj.stop_rebased:
            # the stop is now measured from the fill: a second pass must see no gap to re-base
            meta = stamp_anchor(meta, stop=fill_px)
        txn.meta_data = meta
        txn.stop_loss = adj.stop_loss
        txn.take_profit = adj.take_profit
        update_instance(txn)

    def _apply_option_fill(self, order, fill_px: float, as_of: datetime) -> None:
        """Apply a single-leg option fill to cash + option ledger and mark the order FILLED.

        Mirrors ``_apply_fill`` (the equity path) but scales the cash impact by the contract
        MULTIPLIER (100): buying ``q`` contracts at premium ``p`` debits ``q*p*multiplier``;
        commission is the same flat per-leg charge. ``open_price`` stays the premium PER
        SHARE (so round-trip P&L math reads premiums directly). The signed lot is recorded
        in the SEPARATE option ledger so the per-bar marking values it at premium-close x
        qty x multiplier — the equity ledger (``self._positions``) is untouched.
        """
        qty = float(order.quantity) if order.quantity is not None else 0.0
        signed = qty if order.side == OrderDirection.BUY else -qty
        multiplier = float(order.multiplier or 100)
        commission = float(self._cfg["commission_per_trade"])
        # Buying spends cash (signed>0 -> cash decreases); selling adds cash. Scaled x100.
        self._cash -= signed * fill_px * multiplier
        self._cash -= commission
        underlying = getattr(order, "underlying_symbol", None)
        # The day the premium was read on is the day the lot's share basis is taken from
        # (Task 1a). Without a split basis every factor is 1, so the clock's date is enough
        # and no extra calendar read is made.
        if self._split_basis is not None and underlying:
            fill_day = self._option_fill_day(order, as_of)
        else:
            fill_day = None
        if fill_day is None:
            fill_day = as_of.date() if hasattr(as_of, "date") else as_of
        self._update_option_position(order.contract_symbol, signed, fill_px, multiplier,
                                     underlying=underlying, fill_day=fill_day)
        if self._split_basis is not None and underlying and order.id is not None:
            self._option_fill_basis[order.id] = self._as_traded_factor(underlying, fill_day)
        replaced_days = self.__dict__.get("_replaced_print_days")
        if (replaced_days and order.id in replaced_days
                and replaced_days[order.id] == self._option_fill_day(order, as_of)):
            self._integrity()["option_fills_at_replaced_print"] += 1
        order.filled_qty = qty
        order.open_price = fill_px
        order.status = OrderStatus.FILLED
        update_instance(order)
        if order.id is not None:
            self._fill_dates[order.id] = as_of

    def _update_option_position(
        self, contract_symbol: str, signed_qty: float, fill_px: float, multiplier: float,
        *, underlying: Optional[str] = None, fill_day: Optional[date] = None,
    ) -> None:
        """Apply a signed option fill to the option ledger (weighted-avg premium on adds).

        Mirrors ``_update_position``'s averaging logic but on contracts: same-sign exposure
        updates the weighted-average premium; reducing/closing leaves the avg unchanged;
        flipping through zero re-bases the avg at the new fill premium.

        A fill that OPENS the lot (from flat, or the remainder of a flip) records the share
        basis it traded in: ``basis_factor = as_traded_factor(underlying, fill_day)`` (Task 1a,
        see ``_OptionLot``). A fill on a lot already open must be in that same basis -- the
        fill engine refuses a bar in another basis (``_option_bar``), so a mismatch here is a
        mixed-basis lot no single strike/spot pair can value, and it is REFUSED loudly rather
        than averaged into a number that means nothing.
        """
        lot = self._option_positions.get(contract_symbol)
        if lot is None:
            lot = _OptionLot(contract_symbol=contract_symbol, multiplier=multiplier)
            self._option_positions[contract_symbol] = lot
            # A NEW held contract changes _option_group_bounds' contract->group mapping, but a
            # fill mutates in place (no invalidate_order_cache) — bump the memo generation so
            # the F6 memos refresh. Adds to an EXISTING lot change nothing the memos read.
            self._bump_option_memo()
        lot.multiplier = multiplier
        # Every option fill moves qty/avg_price, i.e. the mark — not only the NEW-lot case the
        # generation bump above covers (that one is about the contract->group MAPPING).
        self._touch_book()
        old_qty = lot.qty
        new_qty = old_qty + signed_qty
        if underlying:
            k_fill = self._as_traded_factor(underlying, fill_day)
            opens = old_qty == 0 or (new_qty != 0 and (new_qty > 0) != (old_qty > 0))
            if opens:
                lot.underlying = underlying
                lot.basis_factor = k_fill
                lot.basis_date = fill_day
            elif lot.basis_factor is not None and k_fill != lot.basis_factor:
                raise OptionLotBasisMismatch(
                    f"[backtest] option fill on {contract_symbol} ({signed_qty:+g} contracts on "
                    f"{fill_day}) is in share basis x{k_fill:g}, but the lot it would change "
                    f"({old_qty:+g} contracts) was opened on {lot.basis_date} in basis "
                    f"x{lot.basis_factor:g}: a split lies between them. A lot cannot hold two "
                    f"bases; the fill engine should have refused this bar (_crossed_held_lot).")
        # Task 3: seed/refresh last_iv at FILL time too, not only from a later equity-mark
        # bar lookup — a position that opens and then immediately hits a missing-bar day
        # (before any snapshot has run at the entry bar) must not lose the entry bar's iv
        # to a same-day ordering accident.
        if self._options is not None:
            self._update_lot_last_iv(lot, self._option_bar(contract_symbol))
        if old_qty == 0 or (old_qty > 0) == (signed_qty > 0):
            total_cost = lot.avg_price * abs(old_qty) + fill_px * abs(signed_qty)
            denom = abs(new_qty)
            lot.avg_price = (total_cost / denom) if denom > 0 else 0.0
        elif abs(signed_qty) > abs(old_qty):
            lot.avg_price = fill_px  # flipped through zero -> remainder opens at fill premium
        lot.qty = new_qty
        if lot.qty == 0:
            lot.avg_price = 0.0

    # ======================================================================
    # TP/SL/OCO leg helpers
    # ======================================================================
    def _entry_order_for_transaction(self, transaction: Transaction) -> Optional[TradingOrder]:
        """The market-entry order of a transaction: its first-written ROOT order.

        (Transaction has no entry_order_id column; the entry order is the oldest one with
        neither ``depends_on_order`` nor ``parent_order_id`` -- so legs depend on the original
        entry when there are scaled entries, and a combo's leg children never stand in for
        its parent.) ONE definition, shared with live (``TradeManager.resolve_entry_order``):
        ``ba2_common.core.entry_order.entry_order_for_transaction`` -- the row the OPEN_POSITIONS
        pass hands ``EntryTagCondition`` and the one an assignment reads the member tag from.
        """
        return entry_order_for_transaction(transaction.id)

    # NOTE: the WAITING_TRIGGER/OCO leg factory (_replace_leg) + its helper (_existing_legs) were
    # REMOVED — the lean simulator stores TP/SL on the transaction and closes directly via
    # _apply_bracket_exits (no pre-staged dependent-leg orders). The live broker accounts still use
    # the real leg mechanism; that lives in AlpacaAccount, not here.

    def _cancel_oco_sibling(self, filled_order) -> None:
        """When an OCO/TP/SL leg fills, cancel the sibling protective leg(s).

        A single ``OrderType.OCO`` leg has both TP+SL internally (no sibling). For the
        separate-TP + separate-SL case, the two legs share the same transaction and
        ``depends_on_order``; filling one cancels the other so the position closes once.
        """
        if filled_order.transaction_id is None or filled_order.depends_on_order is None:
            return
        terminal = OrderStatus.get_terminal_statuses()
        for o in self._orders_filtered(transaction_id=filled_order.transaction_id):
            if (
                o.id != filled_order.id
                and o.depends_on_order is not None
                and o.status not in terminal
                and o.status != OrderStatus.FILLED
            ):
                o.status = OrderStatus.CANCELED
                update_instance(o)

    def _order_to_trade(self, order, qty: float) -> Dict[str, Any]:
        """Map a filled ``TradingOrder`` row to the documented filled-trade dict shape.

        ``date`` is the SIMULATED fill bar (from ``_fill_dates``), NOT ``order.created_at``
        (which the DB stamps with wall-clock ``datetime.now()`` and would make the trade
        history non-deterministic run-to-run). Falls back to ``created_at`` only if a fill
        date was not recorded (e.g. an order that fills outside the engine loop in a unit
        test) so the field is never None for a filled order.
        """
        fill_date = self._fill_dates.get(order.id) if order.id is not None else None
        return {
            "symbol": order.symbol,
            "qty": abs(float(qty)),
            "side": order.side.value if order.side else None,
            "date": fill_date if fill_date is not None else order.created_at,
            "price": order.open_price,
        }
