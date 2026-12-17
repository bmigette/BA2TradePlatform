import dataclasses
import math
import threading
import time
import weakref
from abc import abstractmethod
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional, Protocol, Tuple, runtime_checkable
from sqlmodel import Session, select
from ba2_common.logger import logger
from ba2_common.core.models import ExpertSetting, MarketAnalysis, Transaction, ExpertInstance
from ba2_common.core.types import (CAPITAL_HOLDING_TRANSACTION_STATUSES, TransactionStatus,
                                   OrderDirection, Recommendation)
from ba2_common.core.backtest_context import BacktestContext, ProviderBundle
from ba2_common.core.db import get_instance, get_db
from ba2_common.core.account_types import AccountSnapshot
from ba2_common.core.failure_modes import absorb_if_benign
from ba2_common.core.interfaces.ExtendableSettingsInterface import ExtendableSettingsInterface
from ba2_common.core.interfaces.AccountInterface import AccountInterface
from ba2_common.core.replay.context import MissingSkipReason


#: The mapping terms that are DOLLARS, so the log line can render them as money
#: ($1,234.50) and leave the factors, percentages and ids alone. A ratio printed with a
#: currency sign (or an amount printed as 4000.0) is how a reader mistakes one for the
#: other in the one line that exists to stop exactly that confusion.
CAPITAL_MAPPING_DOLLAR_KEYS = frozenset({
    "balance", "tradable_balance", "broker_buying_power", "gross_exposure",
    "pending_entries", "headroom", "virtual_balance", "used_balance",
    "available_balance", "equivalent_unlevered_balance",
})

#: Builtin settings that were REMOVED from the definitions but may still sit in stored rows
#: (expertsetting, exports, research snapshots). Nothing reads them; the settings loader keeps
#: them as undeclared keys, export/import carries them inertly, and a strict "unknown setting"
#: check (the research runner's) must treat them as known-and-ignored rather than refuse a job.
#:
#: ``allow_hedging``: replaced by the NETTING rule (equity short selling, 2026-09-25). A US
#: equity account nets per symbol, so an order opposite to an open position only reduces or
#: closes it. Every stored value was false, which is exactly that rule.
RETIRED_EXPERT_SETTINGS = frozenset({"allow_hedging"})


class _Unset:
    """The "caller passed nothing" sentinel for the capital-mapping ``balances`` argument.

    ``None`` cannot serve: it is the REAL answer a balance pass gives when it could not
    read the account ("cannot size"), and both risk managers hand their pass's result
    straight through. With ``None`` as the default, a caller reporting a FAILED pass was
    indistinguishable from a caller that never took one, so the mapping quietly ran a
    SECOND pass -- an extra broker round trip in the live margin path, describing a
    different instant than the order was sized from, and hiding the very refusal the
    caller was reporting.
    """

    def __repr__(self) -> str:          # pragma: no cover - diagnostics only
        return "<unset>"


_UNSET = _Unset()


@contextmanager
def _null_capture_scope():
    """The "capture is off" scope: no context, no recording, no cost."""
    yield None


_CAPTURE_BATCH_PROVIDER = None


def set_capture_batch_provider(provider) -> None:
    """Install (or clear with ``None``) the host's current-batch-id callable."""
    global _CAPTURE_BATCH_PROVIDER
    _CAPTURE_BATCH_PROVIDER = provider


def _current_capture_batch():
    """The live host's current analysis batch id, when the host installed one.

    Host-injected through :func:`set_capture_batch_provider` so this package keeps
    knowing nothing about the live worker queue. The batch id is recorded on the
    analysis RECORD only -- never written to a trading row.
    """
    provider = _CAPTURE_BATCH_PROVIDER
    if provider is None:
        return None
    try:
        return provider()
    except Exception as e:
        logger.error(f"replay capture: batch id unavailable: {e}", exc_info=True)
        return None


def _add_mapping_error(mapping: Dict[str, Any], message: str) -> None:
    """Record a refusal on the mapping WITHOUT dropping one already there.

    Two things can refuse in one pass (an account that publishes no description AND an
    expert whose balance is unavailable); a plain assignment would keep only the second
    and the operator would chase the wrong one.
    """
    existing = mapping["error"] if "error" in mapping else None
    mapping["error"] = f"{existing}; {message}" if existing else message


def format_capital_mapping(mapping: Dict[str, Any]) -> str:
    """The mapping as a compact ``k=v`` line, dollars at 2 dp.

    Not ``repr(dict)``: that prints ``4000.0`` and ``1839.4000000000003`` side by side and
    reads as debug spew in the one line an operator is meant to check an order against.
    The DICT itself stays unrounded -- rounding is a presentation choice, and the tests
    assert on the numbers, not on their rendering.
    """
    parts = []
    for key, value in mapping.items():
        if (key in CAPITAL_MAPPING_DOLLAR_KEYS and isinstance(value, (int, float))
                and not isinstance(value, bool)):
            parts.append(f"{key}=${value:,.2f}")
        else:
            parts.append(f"{key}={value}")
    return ", ".join(parts)


class ExpertBalance(NamedTuple):
    """One expert's virtual-equity bookkeeping at one instant, from ONE pass.

    A named tuple and not a bare 3-tuple for the same reason as ``StockCapital``: at a
    call site, ``[1]`` is how "used" and "available" quietly trade places.
    """
    virtual: float      # tradable balance x virtual_equity_pct
    used: float         # what this expert's own open transactions have committed
    available: float    # virtual - used, then clamped to broker BP and account headroom
    #: ``(transaction_id, used charge)`` for each open OPTION transaction counted in ``used``
    #: (stage-2 E1b): what the equity RM's budget (``option_collateral_budget``) needs to charge
    #: a reserving position its collateral instead. Empty when no option position is open.
    option_used: Tuple[Tuple[int, float], ...] = ()


def enabled_instruments_config(settings: Dict[str, Any]) -> Dict[str, Dict]:
    """Instrument symbol -> config from an expert's decoded settings (``enabled_instruments``
    holds a dict or its JSON text). Pure; ``_get_enabled_instruments_config`` delegates here."""
    enabled_instruments_setting = (settings or {}).get('enabled_instruments')
    if enabled_instruments_setting:
        if isinstance(enabled_instruments_setting, dict):
            return enabled_instruments_setting
        elif isinstance(enabled_instruments_setting, str):
            try:
                import json
                return json.loads(enabled_instruments_setting)
            except (json.JSONDecodeError, ValueError):
                logger.warning(f"Failed to parse enabled_instruments setting as JSON: {enabled_instruments_setting}")
                return {}
    return {}


#: Appended to every refusal caused by an unreadable option row, so the operator knows the repair.
CAPITAL_REPAIR_HINT = (
    "Repair: an open cash-secured / credit structure must carry data['option_reserve'] on its order, "
    "a working debit entry needs a limit price (or entry_debit_per_contract), and an open option "
    "transaction needs its open_price and strategy; fix or close the named row.")


class CapitalUnmeasurable(ValueError):
    """The capital an expert's open or working positions commit could not be read.

    ``names`` lists every transaction / order that could not be valued (id, strategy, symbol,
    why), so the refusal that follows can say WHICH row to repair. Unknown is never zero."""

    def __init__(self, names):
        self.names = tuple(names)
        super().__init__("; ".join(self.names))


def _readable_positive(raw) -> Optional[float]:
    """``raw`` as a finite number > 0, else None (never a default)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def capital_transactions(expert_id: int) -> List[Any]:
    """The transactions that hold an expert's capital, as the shared used-balance reads them.

    WAITING, OPENED and CLOSING, for every asset class (``CAPITAL_HOLDING_TRANSACTION_STATUSES``): a
    resting close -- on a stock, a cash-secured put or a spread -- has not released the shares, the
    collateral or the premium it holds until it FILLS, so the capital stays committed until the
    transaction is actually CLOSED. (A CLOSING STOCK row used to be dropped here, so its capital
    could be spent a second time while the position was still held; fixed 2026-10-07.)"""
    from ba2_common.core.trade_store import transactions_where
    return list(transactions_where(
        expert_id=expert_id, statuses=list(CAPITAL_HOLDING_TRANSACTION_STATUSES)))


def _order_float(raw) -> float:
    try:
        return float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _working_entry_value(transaction: Any, orders: List[Any], *, include_filled: bool,
                         strategy: Optional[str], unmeasurable: List[str]) -> float:
    """Cash the DEBIT entry orders of ``transaction`` have paid or still have to pay.

    ``include_filled=False`` (the transaction is OPENED/CLOSING: its position cost already carries
    what filled): only the UNFILLED REMAINDER of orders still working -- a 20-contract limit buy that
    filled 8 has 12 working, and those 12 are committed. ``include_filled=True`` (the transaction is
    still WAITING, so no position cost exists yet): filled part at its fill price (the limit when no
    fill price is recorded) plus the remainder. A market-type order is valued by the per-contract
    debit its builder stamped on the row. Reserving (credit) structures contribute nothing here: their
    collateral is the recorded ``option_reserve``, stamped for the ORDERED quantity, so a partial fill
    never shrinks it. Everything unreadable is named in ``unmeasurable``; nothing is defaulted."""
    from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
    from ba2_common.core.types import OrderStatus

    if strategy in OptionsAccountInterface.RESERVING_STRATEGIES:
        return 0.0
    working = OrderStatus.get_active_statuses()
    total = 0.0
    for o in orders:
        if (getattr(o, "parent_order_id", None) or getattr(o, "side", None) != OrderDirection.BUY):
            continue
        intent = str(getattr(o, "position_intent", None) or "").lower()
        if "close" in intent or str(getattr(o, "option_strategy", None) or "") == "close":
            continue
        filled = max(_order_float(getattr(o, "filled_qty", None)), 0.0)
        is_working = getattr(o, "status", None) in working
        if not is_working and not (include_filled and filled > 0):
            continue
        olabel = f"order {o.id} ({strategy or 'single leg'} on {o.symbol})"
        quantity = _readable_positive(getattr(o, "quantity", None))
        if quantity is None:
            unmeasurable.append(f"{olabel} is a debit entry with an unreadable quantity "
                                f"({getattr(o, 'quantity', None)!r})")
            continue
        remaining = max(quantity - filled, 0.0) if is_working else 0.0
        counted_filled = filled if include_filled else 0.0
        if remaining <= 0 and counted_filled <= 0:
            continue
        limit = _readable_positive(getattr(o, "limit_price", None))
        multiplier = _readable_positive(getattr(o, "multiplier", None))
        data = getattr(o, "data", None)
        stamped = _readable_positive(
            data.get(OptionsAccountInterface.ENTRY_DEBIT_PER_CONTRACT_KEY)
            if isinstance(data, dict) else None)
        if limit is not None and multiplier is None:
            unmeasurable.append(f"{olabel} is a debit entry with an unreadable multiplier "
                                f"({getattr(o, 'multiplier', None)!r})")
            continue
        unit = limit * multiplier if limit is not None else stamped
        if unit is None:
            unmeasurable.append(
                f"{olabel} is a debit entry with no readable limit price "
                f"({getattr(o, 'limit_price', None)!r}) and no recorded "
                f"{OptionsAccountInterface.ENTRY_DEBIT_PER_CONTRACT_KEY}, so its cost is UNKNOWN")
            continue
        total += unit * remaining
        if counted_filled > 0:
            fill = _readable_positive(getattr(o, "open_price", None))
            fill_unit = (fill * multiplier) if (fill is not None and multiplier is not None) else unit
            total += fill_unit * counted_filled
    return total


def option_transaction_commitment(account: Any, transaction: Any, *, loss_adjusted: bool,
                                  unmeasurable: List[str]) -> float:
    """Capital one OPTION transaction commits -- THE option arm of ``used_balance_for_transactions``.

    * a DEBIT (side BUY, positive price, not a reserving structure): the premium paid, ``open_price
      x quantity x multiplier`` (with ``loss_adjusted`` the stock path's cost-plus-loss, marked off
      the option's own quote), PLUS the unfilled remainder of any entry order still working (a
      PARTIALLY_FILLED 20-lot that filled 8 holds the 12 still resting);
    * a CREDIT / reserving structure (cash-secured put, credit spreads, condors, ...): its
      COLLATERAL, the ``option_reserve`` its builder recorded on its orders (for the ORDERED size, so
      a partial fill does not shrink it) -- the premium it collected is not capital spent;
    * a structure that can lose more than its debit (an unbalanced fly) records the EXCESS as a
      reserve: debit and reserve both;
    * a covered call and the other zero-reserve short legs commit nothing beyond a recorded reserve;
    * a short option with NO strategy recorded (a legacy row) and no recorded reserve is
      UNMEASURABLE and named: counting its premium would treat collateral as if it were spent;
    * a WORKING (WAITING) entry has no position yet: the filled part at its fill price plus the
      unfilled remainder at its limit (a market-type order: the per-contract debit its builder
      stamped), a reserving structure its reserve;
    * a CLOSING transaction (a resting close) still holds everything it held: it is counted as open.

    Every field that cannot be read is NAMED in ``unmeasurable`` (order / transaction id, strategy,
    symbol, why) and contributes nothing -- the caller refuses on a non-empty list.
    """
    from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
    from ba2_common.core.trade_store import orders_where
    from ba2_common.core.types import OrderStatus

    strategy = getattr(transaction, "option_strategy", None)
    label = (f"transaction {transaction.id} ({strategy or 'option'} on {transaction.symbol})")
    reserving = strategy in OptionsAccountInterface.RESERVING_STRATEGIES
    orders = orders_where(transaction_id=transaction.id)

    reserve = 0.0
    has_reserve = False
    for o in orders:
        data = getattr(o, "data", None)
        raw = data.get("option_reserve") if isinstance(data, dict) else None
        value = _readable_positive(raw)
        if value is not None:
            reserve += value
            has_reserve = True
    order_ids = ", ".join(str(o.id) for o in orders) or "none"
    # Only a GENUINELY OPEN row can be the cause: an OPENED / CLOSING position, or a WAITING one
    # with an order still working. A WAITING row whose orders are all terminal is a dead attempt
    # that the next roll closes -- it commits nothing and is not an unknown.
    working_now = any(getattr(o, "status", None) in OrderStatus.get_active_statuses()
                      for o in orders)
    genuinely_open = (transaction.status in (TransactionStatus.OPENED, TransactionStatus.CLOSING)
                      or (transaction.status == TransactionStatus.WAITING and working_now))
    if reserving and not has_reserve and genuinely_open:
        unmeasurable.append(f"{label} (orders {order_ids}) must reserve capital but no order "
                            f"carries a readable option_reserve")

    if transaction.status == TransactionStatus.WAITING:
        return reserve + _working_entry_value(
            transaction, orders, include_filled=True, strategy=strategy, unmeasurable=unmeasurable)

    # OPENED / CLOSING: the position, plus what its entry orders still have working
    remainder = _working_entry_value(
        transaction, orders, include_filled=False, strategy=strategy, unmeasurable=unmeasurable)
    if reserving:
        return reserve + remainder
    if transaction.open_price is None:
        unmeasurable.append(f"{label} is open with no open_price, so its cost is UNKNOWN")
        return reserve + remainder
    debit = transaction.side == OrderDirection.BUY and transaction.open_price > 0
    if not debit:
        if strategy in OptionsAccountInterface.ZERO_RESERVE_STRATEGIES or has_reserve:
            return reserve + remainder      # a covered call and the like: the shares are collateral
        unmeasurable.append(f"{label} is a short option with no strategy and no recorded reserve, so "
                            f"the collateral it holds is UNKNOWN (orders {order_ids})")
        return remainder
    multiplier = float(transaction.multiplier) if transaction.multiplier else 100.0
    price = abs(transaction.open_price)
    cost = price * transaction.quantity * multiplier
    if loss_adjusted:
        quote = MarketExpertInterface._used_balance_option_price(account, transaction)
        current = price if quote is None else quote
        pl = (current - price) * transaction.quantity * multiplier
        if pl < 0:
            cost += abs(pl)
    return cost + reserve + remainder


def used_balance_for_transactions(account: Any, transactions: List[Any], *,
                                  loss_adjusted: bool = True,
                                  option_used_out: Optional[Dict[int, float]] = None) -> float:
    """The capital ``transactions`` have committed, priced the way the stock path prices it.

    THE ONE used-balance function: ``MarketExpertInterface._calculate_used_balance`` -- the classic
    RM's ``available = virtual - used`` AND the option entry path (the expert's remaining
    spendable balance, see ``MarketExpertInterface.get_available_equity_balance_detail``) -- call it,
    so what an open position "uses" is defined once, for stocks and options together.

    Per STOCK transaction: cost = ``open_price x quantity``; ``loss_adjusted`` (the stock path's
    convention, the default) charges a LOSING one its cost PLUS the loss -- the maximum potential
    loss, for a virtual-equity bookkeeping whose base does not move with marks. A caller whose base
    IS equity (marks included) passes ``False``: the loss is already out of the base, and charging
    it again would count it twice. OPTION transactions go through ``option_transaction_commitment``
    (debit premium, credit collateral, pending entries).

    ``option_used_out``, when given, is filled with ``{transaction id: its used charge}`` for every
    OPTION transaction counted (stage-2 E1b, ``ExpertBalance.option_used``). Recording only: the
    total is computed exactly as without it.

    Bulk price fetch for the stock rows. Raises ``CapitalUnmeasurable`` (naming every row) when an
    option row cannot be valued; any other failure raises as it was raised.
    """
    used_balance = 0.0
    if not transactions:
        return used_balance
    stock_rows = [t for t in transactions if not _is_option_transaction(t)]
    symbol_prices = None
    if loss_adjusted and stock_rows:
        all_symbols = list(set(t.symbol for t in stock_rows))
        logger.debug(f"Fetching prices for {len(all_symbols)} symbols in bulk for used balance calculation")
        symbol_prices = account.get_instrument_current_price(all_symbols)
    unmeasurable: List[str] = []

    for transaction in transactions:
        if _is_option_transaction(transaction):
            commitment = option_transaction_commitment(
                account, transaction, loss_adjusted=loss_adjusted, unmeasurable=unmeasurable)
            used_balance += commitment
            if option_used_out is not None:
                option_used_out[transaction.id] = commitment
            continue
        if transaction.open_price is None or transaction.quantity is None:
            logger.warning(f"Transaction {transaction.id} missing open_price or quantity, skipping")
            continue
        multiplier = 1.0
        if not loss_adjusted:
            used_balance += transaction.open_price * transaction.quantity
            continue
        current_price = symbol_prices.get(transaction.symbol) if symbol_prices else None
        if current_price is None:
            logger.warning(f"Could not get current price for {transaction.symbol}, using open_price")
            current_price = transaction.open_price

        # Calculate profit/loss based on side field
        # BUY = LONG, SELL = SHORT
        if transaction.side == OrderDirection.BUY:  # Long position
            profit_loss = (current_price - transaction.open_price) * transaction.quantity * multiplier
        else:  # Short position
            profit_loss = (transaction.open_price - current_price) * transaction.quantity * multiplier

        # Calculate used balance for this transaction
        if profit_loss >= 0:
            # Transaction is profitable, use open_price
            transaction_used = transaction.open_price * transaction.quantity * multiplier
        else:
            # Transaction is losing money, use open_price + loss
            loss_amount = abs(profit_loss)
            transaction_used = (transaction.open_price * transaction.quantity * multiplier) + loss_amount

        used_balance += transaction_used

        logger.debug(f"Transaction {transaction.id} ({transaction.symbol}): "
                     f"Open=${transaction.open_price}, Current=${current_price}, "
                     f"P/L=${profit_loss:.2f}, Used=${transaction_used:.2f}")

    if unmeasurable:
        raise CapitalUnmeasurable(unmeasurable)
    return used_balance


def _is_option_transaction(transaction: Any) -> bool:
    """Option row: the asset class says so (or, for a row written before the column, a contract
    multiplier other than 1)."""
    asset = getattr(transaction, "asset_class", None)
    if asset is not None and str(getattr(asset, "value", asset)).lower() == "option":
        return True
    return bool(transaction.multiplier and transaction.multiplier != 1)


def account_available_equity_detail(account: Any, *, exclude_transaction_id: Optional[int] = None):
    """``(available, unmeasurable names)`` for an entry that belongs to NO expert: the account's own
    option capital (``option_capital_equity``) less everything every expert on it commits, clamped to
    the broker's remaining spendable balance exactly as an expert's is. The expert-less form of
    ``MarketExpertInterface.get_available_equity_balance_detail`` (one 100 % slice of the account)."""
    from ba2_common.core.db import get_all_instances
    from ba2_common.core.models import ExpertInstance
    from ba2_common.core.trade_store import transactions_where
    try:
        virtual = account.option_capital_equity()
        rows = []
        for expert in get_all_instances(ExpertInstance):
            if getattr(expert, "account_id", None) != account.id:
                continue
            rows.extend(capital_transactions(expert.id))
        if exclude_transaction_id is not None:
            rows = [t for t in rows if t.id != exclude_transaction_id]
        used = used_balance_for_transactions(account, rows, loss_adjusted=False)
    except CapitalUnmeasurable as e:
        return None, e.names
    except ValueError as e:
        return None, (f"account {account.id} capital unreadable: {e}",)
    available = virtual - used
    try:
        actual = MarketExpertInterface._get_actual_available_balance(account)
    except _PROGRAMMING_ERRORS:
        raise                                   # a defect is never a "reason"; it must be seen and fixed
    except Exception as e:
        # A non-OSError error escaping the buying-power read (an SDK error class from a third-party
        # adapter; the live adapters swallow theirs). This path serves ONE expert-less option entry, and
        # ``(None, names)`` is the contract every caller already treats as "unknown: REFUSE this entry"
        # (``_capital_headroom`` -> ``_fit_debit_to_capital`` / ``_reserve_refusal``). Refusing that one
        # entry loudly is right: an uncaught exception would instead abort the caller's whole pass, and
        # sizing without the broker's real figure would be guessing.
        reason = f"account {account.id} buying power unreadable ({type(e).__name__}: {e})"
        logger.error(f"Option entry (no expert) REFUSED: {reason}", exc_info=True)
        return None, (reason,)
    if actual is not None:
        try:
            actual -= overalloc_reserved_by_others(account, exclude_expert_id=None, equity_base=True)
        except CapitalUnmeasurable as e:
            return None, e.names
        except ValueError as e:
            return None, (f"account {account.id} over-allocation reserve unreadable: {e}",)
    if actual is not None and actual < available:
        available = actual
    return available, ()


#: Expert setting: the share of the ACCOUNT (%) kept for this expert when the experts on the
#: account are over-allocated (their virtual_equity_pct sum past 100 %). 0 = no reserve.
OVERALLOC_MIN_RES_PCT = "overalloc_min_res_pct"


def overalloc_reserved_by_others(account: Any, *, exclude_expert_id: Optional[int],
                                 equity_base: bool) -> float:
    """The capital the OTHER enabled experts on ``account`` hold in reserve, which an entry by
    ``exclude_expert_id`` (``None``: an expert-less entry, every expert counts) may not spend.

    Per expert E with ``overalloc_min_res_pct`` r > 0:
    ``max(0, min(r, E.virtual_equity_pct) / 100 x account figure - E.used)`` -- the part of its
    reserve E has not deployed yet. The account figure and the used convention are the caller's
    path's (``equity_base``: option capital equity, no loss adjustment; else the tradable balance,
    loss-adjusted), so the reserve is measured the way E's own available balance is.

    Applied to the ACCOUNT'S real spendable balance, never to an expert's virtual bookkeeping: it only
    binds when the account cannot fund every expert's slice, i.e. when it is over-allocated. With no
    reserving expert (every backtest: one expert per account) it is 0.0 and reads no account figure.

    Raises ``ValueError`` on a reserve outside [0, 100] or an unreadable account figure, and
    ``CapitalUnmeasurable`` when a reserving expert's commitment cannot be valued: unknown never reads
    as room.
    """
    from ba2_common.core.db import get_all_instances
    from ba2_common.core.instance_resolver import get_instance_resolver
    reserving = []
    for row in get_all_instances(ExpertInstance):
        if row.account_id != account.id or not row.enabled or row.id == exclude_expert_id:
            continue
        pct = get_instance_resolver().get_expert_instance(row.id).settings[OVERALLOC_MIN_RES_PCT]
        pct = 0.0 if pct is None else float(pct)
        if not 0.0 <= pct <= 100.0:
            raise ValueError(f"expert {row.id} {OVERALLOC_MIN_RES_PCT}={pct} is outside [0, 100]")
        if pct > 0.0:
            reserving.append((row, pct))
    if not reserving:
        return 0.0
    figure = account.option_capital_equity() if equity_base else account.get_tradable_balance()
    reserved = 0.0
    for row, pct in reserving:
        cap = figure * min(pct, row.virtual_equity_pct) / 100.0
        used = used_balance_for_transactions(account, capital_transactions(row.id),
                                             loss_adjusted=not equity_base)
        if cap > used:
            reserved += cap - used
        logger.debug(f"Account {account.id}: expert {row.id} reserves {pct}% (${cap:,.2f}), "
                     f"uses ${used:,.2f}, still held back ${max(0.0, cap - used):,.2f}")
    return reserved


#: The programming errors that no handler turns into a "reason" (they are bugs, not broker conditions).
_PROGRAMMING_ERRORS = (AttributeError, TypeError, NameError, ImportError, ZeroDivisionError,
                       AssertionError, SyntaxError)

_BP_FIGURE = "figure"
_BP_UNREADABLE = "unreadable"
_BP_NOT_PUBLISHED = "not_published"


def _bp_label(account: Any, expert_id: Optional[int]) -> str:
    """``Account 3 (expert 7)`` / ``Account 3`` for a log line about the buying-power read."""
    base = f"Account {getattr(account, 'id', '?')}"
    return f"{base} (expert {expert_id})" if expert_id is not None else base


def _snapshot_is_empty(snap: Any) -> bool:
    """True when an ``AccountSnapshot`` (or snapshot-shaped object) carries NO figure at all: the
    value every adapter returns when its broker read failed (``AccountSnapshot()``). A snapshot with
    any number set -- equity, cash, ... -- was a real answer, whatever it lacks."""
    if snap is None:
        return True
    if dataclasses.is_dataclass(snap):
        values = [getattr(snap, f.name) for f in dataclasses.fields(snap)]
    elif hasattr(snap, "__dict__"):
        values = list(vars(snap).values())
    else:
        values = [getattr(snap, "buying_power", None)]
    return all(v is None or isinstance(v, bool) or (isinstance(v, dict) and not v) for v in values)


#: Per-thread ``_gather_*`` namespaces of every expert instance (see MarketExpertInterface.__setattr__).
_GATHER_TLS = threading.local()


class MarketExpertInterface(ExtendableSettingsInterface):
    SETTING_MODEL = ExpertSetting
    SETTING_LOOKUP_FIELD = "instance_id"

    # Settings a deploy writes with their class default when the payload omits them (deploy_parity.explicit_default_settings):
    # a deploy never deletes, so a restricted option deploy's screener list must be CLEARED by a later unrestricted one.
    # ``downtrend_overlay_enabled``: only atr-regime-searched genomes carry it, so a redeploy of any other genome onto
    # an instance once deployed overlay-ON would keep the overlay (and its downtrend_*_scale values, read only while
    # it is on) scaling live size/stop/TP in a down-trend no backtest of the new genome ran with.
    # A subclass that declares its own tuple must repeat these.
    DEPLOY_EXPLICIT_DEFAULT_SETTINGS = ("screener_symbol_universe", "downtrend_overlay_enabled")

    # Set to False in subclasses that manage their own risk (e.g. LiveExpertInterface).
    # When False, the platform's risk manager settings are hidden in the UI.
    uses_risk_manager: bool = True

    # BYPASS marker: when True the expert produces portfolio weight targets and
    # rebalances via its OWN portfolio manager, so the backtest/live engine must
    # route its analyze_as_of targets DIRECTLY to that manager and SKIP the shared
    # TradeActionEvaluator/TradeConditions + TradeRiskManagement + position_sizing
    # pipeline (and the optimizer must exclude rm:*/cond:/exit:/tp/sl from the
    # search space). Read via getattr(expert, "bypasses_classic_rm", False).
    # Base default is False; only weight-target experts (e.g. FactorRanker) set it.
    bypasses_classic_rm: bool = False

    # ---- per-call gather inputs are PER THREAD ------------------------------------------------------------
    # ``run_analysis`` / ``analyze_as_of`` hand the symbol and per-call settings to ``_gather`` through
    # ``self._gather_*`` attributes. Live, ONE cached expert instance serves concurrent analyses (WorkerQueue
    # threads), so plain instance attributes let analysis B overwrite analysis A's symbol between A's assignment
    # and A's ``_gather``: A then stores B's recommendation under A's symbol (found 2026-11-07 by the replay
    # test: prod 2026-11-06 CORT got RSI's BUY at RSI's price). Every ``_gather_*`` attribute therefore lives in
    # a per-thread namespace: each analysis reads exactly what its own thread set, as a backtest (one thread)
    # always did. Set and read them on the SAME thread (every caller does: no gather fans these reads out).
    # Only DATA attributes are routed: a name the class defines (``_gather_holdings``, ``_gather_all`` ...) is a
    # method, and assigning it on an instance (a test double) stays an ordinary instance attribute.
    @classmethod
    def _is_gather_state(cls, name: str) -> bool:
        return name.startswith("_gather_") and not hasattr(cls, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if self._is_gather_state(name):
            self._gather_thread_namespace()[name] = value
            return
        super().__setattr__(name, value)

    def __getattr__(self, name: str) -> Any:
        # Only reached when normal lookup fails, i.e. never for methods (``_gather``, ``_gather_all`` ...).
        if type(self)._is_gather_state(name):
            ns = self._gather_thread_namespace()
            if name in ns:
                return ns[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __delattr__(self, name: str) -> None:
        if self._is_gather_state(name):
            ns = self._gather_thread_namespace()
            if name not in ns:
                raise AttributeError(name)
            del ns[name]
            return
        super().__delattr__(name)

    def _gather_thread_namespace(self) -> Dict[str, Any]:
        """This thread's ``_gather_*`` values for THIS instance (weakly keyed: a dropped expert frees them)."""
        per_thread = getattr(_GATHER_TLS, "by_expert", None)
        if per_thread is None:
            per_thread = _GATHER_TLS.by_expert = weakref.WeakKeyDictionary()
        ns = per_thread.get(self)
        if ns is None:
            ns = per_thread[self] = {}
        return ns

    """
    Abstract base class for trading account interfaces.
    Defines the required methods for account implementations.
    """
    def __init__(self, id: int):
        """
        Initialize the account with a unique identifier.

        Args:
            id (int): The unique identifier for the Expert Instance.
        """
        self.id = id
        # Initialize settings cache to None (will be loaded on first access)
        self._settings_cache = None
        
        # Ensure builtin settings are initialized
        self._ensure_builtin_settings()
    
    @property
    def shortname(self) -> str:
        """
        Return a short identifier combining class name and instance ID.
        Used as order comment to identify which expert created the order.
        
        Returns:
            str: Short name in format "classname-instanceid" (e.g., "tradingagents-1")
        """
        class_name = self.__class__.__name__.lower()
        return f"{class_name}-{self.id}"
    
    @staticmethod
    def _valid_risk_manager_modes():
        """The admitted ``risk_manager_mode`` values, from their ONE definition.

        Imported lazily (inside the settings builder, which runs long after import) so this
        interface module keeps no load-time edge to the risk-manager module.
        """
        from ba2_common.core.OptionRiskManagement import VALID_RISK_MANAGER_MODES
        return VALID_RISK_MANAGER_MODES

    @staticmethod
    def _market_condition_profile_choices():
        """``["", *registered profile names]`` for the ``market_condition_profile`` select.

        Imported LAZILY (this runs when the builtin settings are first built, long after import)
        so the interface module keeps no load-time edge to the market-condition calculators --
        the same rule ``_valid_risk_manager_modes`` follows. The list is read once per class and
        cached with the rest of ``_builtin_settings``; a profile registered afterwards (the test
        registry hook) is not offered until the cache is rebuilt, which is why the PARSER, not
        this list, is what refuses an unknown name.
        """
        from ba2_common.core.market_conditions import PROFILES
        from ba2_common.core.market_condition_rules import PROFILE_SETTING_OFF

        return [PROFILE_SETTING_OFF, *sorted(PROFILES)]

    @staticmethod
    def _market_condition_profile_off():
        from ba2_common.core.market_condition_rules import PROFILE_SETTING_OFF

        return PROFILE_SETTING_OFF

    @classmethod
    def _ensure_builtin_settings(cls):
        """Ensure builtin settings are initialized for the class."""
        if not cls._builtin_settings:
            cls._builtin_settings = {
                # Trading Permissions (generic settings for all market experts)
                "enable_buy": {
                    "type": "bool", "required": False, "default": True,
                    "description": ("Allow long positions: a buy opens a long, and a sell "
                                    "closing or reducing this expert's long needs this setting")
                },
                "enable_sell": {
                    "type": "bool", "required": False, "default": False,
                    "description": ("Allow short positions: a sell from flat opens a short, and "
                                    "a buy covering this expert's short needs this setting")
                },
                # No hedging permission: see RETIRED_EXPERT_SETTINGS (netting rule).
                "allow_automated_trade_opening": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Allow automatic opening of new trading positions"
                },
                "evaluate_entry_rules_on_hold": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Evaluate entry rules on HOLD recommendations. Rules and "
                                   "risk management decide what to do. Default off preserves "
                                   "existing behavior."
                },
                "allow_automated_trade_modification": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Allow automatic modification and closing of existing positions"
                },
                # WHO KEEPS THE STOCK A SHORT-OPTION ASSIGNMENT DELIVERS (ba2_common.core.
                # assignment_hold; the backtest's BacktestAccount makes the identical decision
                # through the same functions). Per instance, because assignments arrive per
                # account but belong to the strategy that wrote the option. The declared defaults
                # are NOT applied when nothing is stored: an instance with neither key stored is
                # treated as UNDECIDED -- the stock is held and an ERROR names the instance --
                # because the backtest that scored it may have held or liquidated.
                "hold_assigned_stock": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Keep (True) or liquidate (False) the stock a short-option "
                                   "assignment delivers",
                    "tooltip": "True only for strategies whose own rules manage the delivered "
                               "shares (the wheel). False: the shares are sold with a market "
                               "order at the next open, exactly as the backtest did. Not set at "
                               "all: the stock is HELD and an error is logged. Do not combine "
                               "with hold_assigned_stock_tags."
                },
                "hold_assigned_stock_tags": {
                    "type": "json", "required": False, "default": None,
                    "description": "Member entry tags (list of ints) whose assignments keep "
                                   "their stock; every other member's is liquidated",
                    "tooltip": "Member-scoped form of hold_assigned_stock for a style instance "
                               "that composes several members (only the wheel holds). The tag "
                               "is the entry tag of the assigned option position. An untagged "
                               "assigned position is held with an error. Leave empty for the "
                               "run-wide hold_assigned_stock."
                },
                # MARKET-CONDITION GATES (plan Task 12, operator decision 2026-09-16). The
                # profile travels WITH THE EXPERT, like its ruleset does, instead of being a
                # process-wide environment variable live and a launcher flag in backtests -- so
                # live and a backtest read the entry gates' data supply from the same place and
                # cannot disagree. Empty (the default, and every existing instance) serves NO
                # market-condition data and changes nothing: a ruleset with no market leaf never
                # asks, and one WITH a leaf is refused at save/import by
                # market_condition_rules.assert_market_fields_served rather than deployed unable
                # to enter. (At EVALUATION time nothing raises: a leaf with no profile behind it
                # reads ``no_context`` and returns False -- unknown never passes. The refusals
                # are at save and import, which is where a human can still act on them.)
                # ``valid_values`` renders as a select in both UIs; a COMMA LIST (two profiles
                # at once) is accepted by the parser but has to be typed or imported rather than
                # picked, which is deliberate -- picking one is the ordinary case.
                "market_condition_profile": {
                    "type": "str", "required": False, "default": cls._market_condition_profile_off(),
                    "valid_values": cls._market_condition_profile_choices(),
                    "description": "Market-condition profile(s) this expert's entry rules may "
                                   "gate on (comma-separated registered names). Empty = this "
                                   "expert is not gated: a market leaf is refused when you save "
                                   "or import it, and one already in the rules never passes",
                },
                # Execution Schedule Settings
                "execution_schedule_enter_market": {
                    "type": "json", "required": False, "default": {
                        "days": {"monday": True, "tuesday": True, "wednesday": True, "thursday": True, "friday": True, "saturday": False, "sunday": False},
                        "times": ["09:30"]
                    },
                    "description": "Schedule configuration for entering new market positions"
                },
                "execution_schedule_open_positions": {
                    "type": "json", "required": False, "default": {
                        "days": {"monday": True, "tuesday": True, "wednesday": True, "thursday": True, "friday": True, "saturday": False, "sunday": False},
                        "times": [ "15:30"]
                    },
                    "description": "Schedule configuration for managing existing open positions"
                },
                "enabled_instruments": {
                    "type": "json", "required": False, "default": {},
                    "description": "Configuration of enabled instruments for this expert instance"
                },
                "instrument_selection_method": {
                    "type": "str", "required": False, "default": "static",
                    "description": "Method for selecting instruments: static (manual), dynamic (AI prompt), expert (expert-driven), screener (filter-based)",
                    "choices": ["static", "dynamic", "expert", "screener"]
                },
                # Balance Management Settings
                "min_available_balance_pct": {
                    "type": "float", "required": False, "default": 10.0,
                    "description": "Minimum available balance percentage required to enter new market positions (%)",
                    "tooltip": "Minimum percentage of virtual balance that must remain available before the expert stops opening new positions. Lower values (5-10%) allow more aggressive trading, higher values (15-25%) provide more conservative risk management."
                },
                "overalloc_min_res_pct": {
                    "type": "float", "required": False, "default": 0.0,
                    "description": "Account share reserved for this expert when the account is over-allocated (%)",
                    "tooltip": "When the experts on this account are given more than 100% of it in total (virtual equity % summed), the other experts may not spend the part of this reserve this expert has not deployed yet. E.g. 15 keeps 15% of the account for this expert (capped at its own virtual equity %). It never limits this expert itself. 0 (default) = no reserve."
                },
                # Risk Management Settings
                "max_virtual_equity_per_instrument_percent": {
                    "type": "float", "required": False, "default": 10.0,
                    "description": "Maximum virtual equity allocation per instrument (%)",
                    "tooltip": "Maximum percentage of virtual trading balance that can be allocated to a single instrument. This is a NOTIONAL CEILING (a max, not a target) — the risk manager sizes by conviction up to this cap, never beyond it. Recommended: 5-15%. Lower values (5-10%) provide better diversification, higher values (10-15%) allow larger positions in high-confidence trades."
                },
                "allow_fractional_shares": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Allow fractional share quantities",
                    "tooltip": "When on, the classic risk manager and FactorRanker size positions in fractional shares for symbols the BROKER marks fractionable (e.g. 2.3456 shares instead of 2). A symbol the broker does not fractionalise -- or has not said either way -- is still sized in whole shares. Off by default so existing experts keep their current whole-share sizing. IGNORED (with a warning in the log) whenever the expert arms protective orders, because brokers do not accept a fractional OCO/TP/SL order (Alpaca: no fractional OCO/bracket; a fractional stop is DAY-only and expires) -- the stop could never match the position. In practice: the classic risk manager always attaches a stop-loss, so it always sizes whole shares; FactorRanker honours this only when risk_per_trade_pct is 0 (its resting stop off)."
                },
                "diversification_factor": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Fraction of available equity used per instrument when others still have headroom (0-1)",
                    "tooltip": "Defaults to 1.0 (off): diversification is governed by the per-instrument cap (max_virtual_equity_per_instrument_percent). Lower it (e.g. 0.7) only if you want to reserve cash for lower-priority instruments when the balance can't fund every instrument to its cap — otherwise this just under-deploys capital."
                },
                # Position sizing mode (applies to both classic and smart risk managers)
                "sizing_mode": {
                    "type": "str", "required": False, "default": "notional",
                    "valid_values": ["notional", "risk_atr"],
                    "description": "How position size is computed",
                    "tooltip": "notional (default) = size by conviction up to the per-instrument %% cap. "
                               "risk_atr = institutional risk-based sizing: never lose more than "
                               "risk_per_trade_pct of equity if the stop triggers; the share count is "
                               "(equity*risk%%) / distance-to-stop, where the stop distance comes from the "
                               "explicit SL price or atr_multiplier*ATR. Volatile names get smaller lots; "
                               "the per-instrument cap and balance still apply as ceilings."
                },
                "risk_per_trade_pct": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Max %% of equity to risk per trade (risk_atr mode)",
                    "tooltip": "Only used when sizing_mode=risk_atr. The maximum fraction of equity lost if the "
                               "stop-loss triggers. Institutional rule of thumb: 1%% (conservative) to 2%% (moderate)."
                },
                "atr_risk_budget_pct": {
                    "type": "float", "required": False, "default": None,
                    "description": "%% of equity risked per trade for risk_atr SIZING (falls back to risk_per_trade_pct)",
                    "tooltip": "Only used when sizing_mode=risk_atr. DECOUPLED from risk_per_trade_pct, which also "
                               "sets the STOP DISTANCE (min of atr_multiplier*ATR and risk_per_trade_pct%%, floored "
                               "at min_stop_loss_pct%%) in BOTH sizing modes. Because one setting drove both, a "
                               "range wide enough to search stop distance (0.5-10%%) pushed the risk-based size "
                               "above max_virtual_equity_per_instrument_percent, so the cap bound and risk_atr "
                               "produced positions IDENTICAL to notional -- measured 2026-08-16 on real ATR, the "
                               "cap bound in ~71%% of the gene grid, and 28 of 56 goal2020 result pairs were "
                               "byte-identical between the two sizing modes. Leave unset to keep the old coupled "
                               "behaviour (falls back to risk_per_trade_pct)."
                },
                "atr_multiplier": {
                    "type": "float", "required": False, "default": 2.0,
                    "description": "ATR multiple for the implied stop distance (risk_atr mode)",
                    "tooltip": "Only used when sizing_mode=risk_atr and no explicit SL price is available. The stop "
                               "is placed atr_multiplier*ATR from entry; 1.5–2.0 is typical (absorbs normal noise)."
                },
                "atr_period": {
                    "type": "int", "required": False, "default": 14,
                    "description": "ATR lookback period in bars (risk_atr mode)",
                    "tooltip": "Only used when sizing_mode=risk_atr. Standard ATR period is 14."
                },
                "min_stop_loss_pct": {
                    "type": "float", "required": False, "default": 7.0,
                    "description": "Minimum stop distance as %% of price (risk_atr mode)",
                    "tooltip": "Only used when sizing_mode=risk_atr. Floors the stop distance used for "
                               "sizing at this %% of price, so a too-tight SL or low ATR cannot oversize "
                               "the position. Also used to synthesize an SL when only an explicit quantity "
                               "is supplied. Default 7%%."
                },
                "use_atr_stop": {
                    "type": "bool", "required": False, "default": True,
                    "description": "Use ATR for the implied stop distance (risk_atr mode)",
                    "tooltip": "Only used when sizing_mode=risk_atr. When on (default), the stop distance "
                               "is the TIGHTER of atr_multiplier*ATR and risk_per_trade_pct%%, floored at "
                               "min_stop_loss_pct%%. When off, ATR is ignored entirely and the stop is sized "
                               "purely from risk_per_trade_pct%% (still floored at min_stop_loss_pct%%) — "
                               "useful when ATR-implied stops are too tight and causing frequent whipsaw."
                },
                "min_take_profit_pct": {
                    "type": "float", "required": False, "default": 2.0,
                    "description": "Minimum take-profit distance as %% of the REAL entry fill price",
                    "tooltip": "Floors any adjust_take_profit action's resulting price so it's never "
                               "closer than this %% to the actual filled entry price (order.open_price, "
                               "not a stale signal-time price) — regardless of which reference_value "
                               "(order_open_price / current_price / expert_target_price) computed it. "
                               "Prevents a too-tight TP (e.g. an expert_target_price anchor that "
                               "resolves to a fraction of a percent above entry) from being wiped out by "
                               "normal spread/slippage. Default 2%%. NOTE: currently applies its "
                               "universal 2%% default to every expert automatically; per-expert values "
                               "other than the default require that expert's recommendation-creation "
                               "code to read this setting explicitly (not yet wired for every expert)."
                },
                # Regime overlay (ba2_common.core.regime_overlay). All three scales apply ONLY
                # while the benchmark is stressed (market_regime.is_stressed) and are 1.0 --
                # an exact no-op -- otherwise, so every pre-existing expert and genome is
                # unaffected. 1.0 sits inside each range, so enabled=1 with all scales at 1.0
                # must behave identically to enabled=0.
                "regime_overlay_enabled": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Scale risk/stop/take-profit while the market is stressed",
                    "tooltip": "Master switch for the regime overlay. When off (default) the three "
                               "regime_*_scale settings are ignored entirely. When on, they take "
                               "effect only on bars the benchmark is classified STRESSED (SMA200 "
                               "trend + realized-volatility percentile rank)."
                },
                "regime_risk_scale": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Position-SIZE multiplier while the market is stressed",
                    "tooltip": "Multiplies the per-instrument equity cap (and, in risk_atr mode, "
                               "risk_per_trade_pct) on stressed bars. <1 de-risks into stress, >1 "
                               "leans in. 1.0 = no change. Requires regime_overlay_enabled."
                },
                "regime_stop_scale": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Stop-loss DISTANCE multiplier while the market is stressed",
                    "tooltip": "Multiplies the stop distance -- both a ruleset adjust_stop_loss "
                               "percent offset and the RM safeguard stop -- on stressed bars. >1 "
                               "gives volatile markets more room. 1.0 = no change. Requires "
                               "regime_overlay_enabled."
                },
                "regime_tp_scale": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Take-profit DISTANCE multiplier while the market is stressed",
                    "tooltip": "Multiplies an adjust_take_profit percent offset on stressed bars, "
                               "so a '+10% from entry' target becomes +15% at 1.5. This is the only "
                               "volatility awareness the take-profit has; the stop is already "
                               "ATR-scaled. 1.0 = no change. Requires regime_overlay_enabled."
                },
                # Down-trend trigger of the regime overlay (ba2_common.core.regime_overlay): the SAME
                # three consumers as the regime_* scales, active while SPY is BELOW its 200-day
                # average (benchmark_regime trend bear_rally/down). Independent of regime_overlay_enabled
                # and multiplied with the stressed scale when both hold. Default OFF = exact no-op.
                "downtrend_overlay_enabled": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Scale risk/stop/take-profit while SPY is below its 200-day average",
                    "tooltip": "Master switch for the down-trend trigger. When off (default) the three "
                               "downtrend_*_scale settings are ignored entirely. When on they take "
                               "effect on bars the benchmark trend is bear_rally or down, and "
                               "multiply with the regime_*_scale values when the market is also stressed."
                },
                "downtrend_risk_scale": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Position-SIZE multiplier while SPY is below its 200-day average",
                    "tooltip": "Same consumer as regime_risk_scale. 1.0 = no change. "
                               "Requires downtrend_overlay_enabled."
                },
                "downtrend_stop_scale": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Stop-loss DISTANCE multiplier while SPY is below its 200-day average",
                    "tooltip": "Same consumer as regime_stop_scale. <1 tightens. 1.0 = no change. "
                               "Requires downtrend_overlay_enabled."
                },
                "downtrend_tp_scale": {
                    "type": "float", "required": False, "default": 1.0,
                    "description": "Take-profit DISTANCE multiplier while SPY is below its 200-day average",
                    "tooltip": "Same consumer as regime_tp_scale. 1.0 = no change. "
                               "Requires downtrend_overlay_enabled."
                },
                # Ruleset stop policy (TradeActions.ruleset_stop_policy). Off = the ratchet every
                # expert has always had: a ruleset stop only tightens. Deliberately NOT a forced
                # backtest setting (deploy_parity) nor an inert toggle: a genome may set it, and
                # it travels with the other expert settings on export/deploy.
                "allow_ruleset_sl_loosen": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Let ruleset rules move a stop-loss further away (up to the "
                                   "trade's max-loss stop). Off: stops only tighten.",
                    "tooltip": "Off (default): a ruleset adjust_stop_loss may only tighten an "
                               "existing stop. On: it may also loosen it, down to (up to, for "
                               "shorts) the max-loss stop recorded at entry (the stop the "
                               "position was sized on) and never past it. Trades with no "
                               "recorded max-loss stop are never loosened, and the SL "
                               "minimum-distance floor never turns a tightening rule into a "
                               "loosen. Manual edits and the Smart Risk Manager are unaffected."
                },
                # AI Model Settings
                "risk_manager_model": {
                    "type": "str", "required": True, "default": "NagaAC/gpt-5.1-2025-11-13",
                    "description": "Model for risk management analysis",
                    "valid_values": [
                        "OpenAI/gpt-5", "OpenAI/gpt-5-mini", "OpenAI/gpt-5-nano",
                        "NagaAI/gpt-5-2025-08-07",
                        "NagaAI/gpt-5-mini-2025-08-07",
                        "NagaAI/gpt-5-mini-2025-08-07:free",
                        "NagaAI/gpt-5-nano-2025-08-07",
                        "NagaAI/gpt-5-chat-latest",
                        "NagaAI/gpt-5-codex",
                        # NagaAI GPT-5.6
                        "NagaAI/gpt-5.6-sol",
                        "NagaAI/gpt-5.6-terra",
                        "NagaAI/gpt-5.6-luna",

                        # NagaAC GPT-5.1 (with reasoning effort support)
                        "NagaAC/gpt-5.1-2025-11-13",
                        "NagaAC/gpt-5.1-2025-11-13{reasoning=effort:low}",
                        "NagaAC/gpt-5.1-2025-11-13{reasoning=effort:medium}",
                        "NagaAC/gpt-5.1-2025-11-13{reasoning=effort:high}",
                        # NagaAI GPT-4o Search (optimized for web search)
                        "NagaAI/gpt-4o-search-preview-2025-03-11",
                        # NagaAI Grok-4 (excellent for real-time search with X integration)
                        "NagaAI/grok-4-0709",
                        "NagaAI/grok-4-fast-non-reasoning",
                        "NagaAI/grok-4-fast-reasoning",
                        "NagaAI/grok-4.5",
                        # NagaAI Gemini 3 (DISABLED - thought_signature incompatible with LangGraph)
                        # "NagaAI/gemini-3-pro-preview",
                        # "NagaAI/gemini-3-pro-preview{reasoning_effort:low}",
                        # "NagaAI/gemini-3-pro-preview{reasoning_effort:high}",
                        # NagaAI Qwen (latest reasoning models)
                        "NagaAI/qwen3-max",
                        "NagaAI/qwen3-next-80b-a3b-instruct",
                        "NagaAI/qwen3-next-80b-a3b-thinking",
                        # DeepSeek (latest)
                        "NagaAI/deepseek-v4-flash",
                        "NagaAI/deepseek-v4-pro",
                        # Kimi (latest)
                        "NagaAI/kimi-k3",
                        "NagaAI/kimi-k2.7-code",
                    ],
                    "allow_custom": True,
                    "help": "For more information, see [OpenAI Docs](https://platform.openai.com/docs/models), [Naga AI Web Search](https://docs.naga.ac/features/web-search), and [Gemini Thinking](https://ai.google.dev/gemini-api/docs/thinking)",
                    "tooltip": "The model used for risk management analysis with web search capabilities. Format: Provider/ModelName or Provider/ModelName{param:value}. Optimized for risk analysis: GPT-5 (best reasoning), GPT-4o-search (web-optimized), Grok-4 (real-time data), Gemini 3 Pro (advanced thinking). Supports reasoning_effort parameter for NagaAC GPT-5/5.1 and Gemini 3 models (low/medium/high). You can also enter custom model names."
                },
                "dynamic_instrument_selection_model": {
                    "type": "str", "required": True, "default": "NagaAC/gpt-5.1-2025-11-13",
                    "description": "Model for dynamic AI instrument selection",
                    "valid_values": [
                        "NagaAI/gpt-5-2025-08-07",
                        "NagaAI/gpt-5-mini-2025-08-07",
                        "NagaAI/gpt-5-mini-2025-08-07:free",
                        "NagaAI/gpt-5-nano-2025-08-07",
                        "NagaAI/gpt-5-chat-latest",
                        "NagaAI/gpt-5-codex",
                        # NagaAI GPT-5.6
                        "NagaAI/gpt-5.6-sol",
                        "NagaAI/gpt-5.6-terra",
                        "NagaAI/gpt-5.6-luna",
                        # NagaAC GPT-5.1 (with reasoning effort support)
                        "NagaAC/gpt-5.1-2025-11-13",
                        "NagaAC/gpt-5.1-2025-11-13{reasoning=effort:low}",
                        "NagaAC/gpt-5.1-2025-11-13{reasoning=effort:medium}",
                        "NagaAC/gpt-5.1-2025-11-13{reasoning=effort:high}",
                        # NagaAI GPT-4o Search (optimized for web search)
                        "NagaAI/gpt-4o-search-preview-2025-03-11",
                        # NagaAI Grok-4 (excellent for real-time search with X integration)
                        "NagaAI/grok-4-0709",
                        "NagaAI/grok-4-fast-non-reasoning",
                        "NagaAI/grok-4-fast-reasoning",
                        "NagaAI/grok-4.5",
                        # NagaAI Gemini 3 (DISABLED - thought_signature incompatible with LangGraph)
                        # "NagaAI/gemini-3-pro-preview",
                        # "NagaAI/gemini-3-pro-preview{reasoning_effort:low}",
                        # "NagaAI/gemini-3-pro-preview{reasoning_effort:high}",
                        # NagaAI Qwen (latest reasoning models)
                        "NagaAI/qwen3-max",
                        "NagaAI/qwen3-next-80b-a3b-instruct",
                        "NagaAI/qwen3-next-80b-a3b-thinking",
                        # DeepSeek (latest)
                        "NagaAI/deepseek-v4-flash",
                        "NagaAI/deepseek-v4-pro",
                        # Kimi (latest)
                        "NagaAI/kimi-k3",
                        "NagaAI/kimi-k2.7-code",
                    ],
                    "allow_custom": True,
                    "help": "For more information, see [OpenAI Docs](https://platform.openai.com/docs/models), [Naga AI Web Search](https://docs.naga.ac/features/web-search), and [Gemini Thinking](https://ai.google.dev/gemini-api/docs/thinking)",
                    "tooltip": "The model used for dynamic AI-powered instrument selection with web search capabilities. Format: Provider/ModelName or Provider/ModelName{param:value}. Optimized for market research: GPT-5 (best general search), GPT-4o-search (web-optimized), Grok-4 (real-time with X/Twitter integration), Gemini 3 Pro (advanced thinking). Supports reasoning_effort parameter for NagaAC GPT-5/5.1 and Gemini 3 models (low/medium/high). You can also enter custom model names."
                },
                "risk_manager_mode": {
                    # The admitted set is imported, never spelled again: a second copy is how
                    # "classic_options" came to be un-selectable while every document said it
                    # existed. See OptionRiskManagement.VALID_RISK_MANAGER_MODES.
                    "type": "str", "required": True, "default": "classic",
                    "description": "Risk Manager Mode",
                    "valid_values": list(cls._valid_risk_manager_modes()),
                    "help": "Classic: Rule-based risk management using automation rulesets. Smart: AI-powered agentic risk management using the configured risk_manager_model. Classic + Options: as Classic, plus the option sleeve rails and drawdown breaker gate every option entry.",
                    "tooltip": "Classic (Rules): Traditional rule-based risk management using automation rulesets you configure. Smart (Agentic): AI-powered intelligent risk management that uses the risk_manager_model to make dynamic decisions based on market conditions and portfolio state. Classic + Options (classic_options): the Classic rules PLUS the option risk manager -- max_deployment_pct, max_notional_leverage, undefined_risk_max_pct, max_concurrent_structures, one-per-underlying, assignment capacity and the drawdown circuit breaker are enforced on every option entry."
                },
                # THE OPTION SLEEVE RAILS (design 2026-08-27 SS8.2 / SS11). Declared on the base
                # class so ANY expert can be switched to classic_options and configured in the
                # UI -- before this they existed only on PremiumSeller, so the rails were
                # unreachable for every other expert. They are INERT in classic and smart mode:
                # nothing reads them unless risk_manager_mode == "classic_options".
                #
                # DELIBERATELY NO ``default`` (design SS4; review finding M1, 2026-09-01).
                # They shipped with defaults of 40/20/3/10, and OptionRiskManagement's
                # "never a substituted default for a risk rail" refusal was therefore
                # UNREACHABLE: get_setting_with_interface_default always found a number, so
                # ``missing`` was always empty and the branch could only be reached by a test
                # double that raised where no real expert does. A rail is a risk limit the
                # operator has to state; an absent one means UNDECLARED and refuses the
                # entry naming the setting (rail_settings -> admit_option_entry). Adding a
                # default back here silently re-arms every sleeve at somebody's guess and
                # fails test_an_expert_that_declares_no_rails_refuses_the_entry.
                "max_deployment_pct": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: max deployment %",
                    "tooltip": "Ceiling on the TOTAL max loss of all open option structures, as a percent of the sleeve's equity. This is the aggregate committed-max-loss cap. REQUIRED when risk_manager_mode is 'classic_options' (there is no default -- an unset rail refuses the entry); ignored otherwise."
                },
                "undefined_risk_max_pct": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: max undefined-risk %",
                    "tooltip": "Sub-cap on the share of the sleeve committed to structures with undefined (unbounded) risk, as a percent of equity. Read only when a candidate measures (or declares) as undefined risk, under risk_manager_mode 'classic_options'. No default -- unset means the sleeve takes no undefined risk it cannot price."
                },
                "max_notional_leverage": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: max notional leverage",
                    "tooltip": "Ceiling on SHORT-side notional (short strike x 100 x contracts) as a multiple of the sleeve's equity. A long option carries none -- it cannot be assigned against you. REQUIRED when risk_manager_mode is 'classic_options' (there is no default -- an unset rail refuses the entry); ignored otherwise."
                },
                "max_concurrent_structures": {
                    "type": "int", "required": False,
                    "description": "Option sleeve: max concurrent structures",
                    "tooltip": "How many open option structures the sleeve may hold at once. REQUIRED when risk_manager_mode is 'classic_options' (there is no default -- an unset rail refuses the entry); ignored otherwise."
                },
                # ---- the option sleeve's LIFECYCLE thresholds ----------------------------
                # ORPHANED UNTIL 2026-09-01: these ten left the tree with PremiumSeller's
                # settings block and were declared by NO expert. They were still read by
                # exact key from stored settings (ExtendableSettingsInterface checks
                # self.settings BEFORE the interface definitions), so an operator who set one
                # got the documented behaviour -- but nothing declared them, nothing rendered
                # them, and `get_setting_with_interface_default` RAISED for anyone who had
                # not. Declared here, on the base class, for the same reason the four sleeve
                # rails are: any expert can be switched to classic_options.
                #
                # DELIBERATELY NO ``default``, exactly like the rails above (review finding
                # M1). A risk threshold nobody stated is not a threshold. The consequences of
                # an absent one are stated, per key, and differ:
                #   * circuit_breaker_pct is a RAIL -- it is in
                #     OptionRiskManagement.REQUIRED_RAIL_SETTINGS, because the entry gate
                #     consults the latch it produces in BOTH runtimes, so an undeclared
                #     breaker refuses every option entry by name.
                #   * the five REQUIRED lifecycle thresholds are read by the LIVE exit pass
                #     (option_lifecycle_service.REQUIRED_SETTINGS): a sleeve missing any of
                #     them is refused management, loudly and by name, rather than managed
                #     against a substituted number.
                #   * the four CONDITIONAL ones are read only by the rule that needs them
                #     (option_lifecycle.decide), which reports the missing key by name.
                "circuit_breaker_pct": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: drawdown circuit breaker %",
                    "tooltip": "Peak-to-trough drawdown of the sleeve's equity (cash plus positions marked to market) that stands the sleeve down: every option entry is refused until equity recovers to within half of it. REQUIRED when risk_manager_mode is 'classic_options' (there is no default -- an unset breaker refuses the entry); ignored otherwise."
                },
                "profit_capture_pct": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: profit capture %",
                    "tooltip": "Close a short-premium structure once this percent of the entry credit has been captured. Read by the LIVE lifecycle pass; a backtest expresses the same exit as its strategy's close_option rules. No default -- a sleeve that does not declare it is not managed."
                },
                "roll_dte": {
                    "type": "int", "required": False,
                    "description": "Option sleeve: roll at DTE",
                    "tooltip": "Days to expiry at which a short structure is rolled/closed rather than carried into gamma risk. Read by the LIVE lifecycle pass. No default -- a sleeve that does not declare it is not managed."
                },
                "tested_delta_enabled": {
                    "type": "bool", "required": False,
                    "description": "Option sleeve: defend a tested short",
                    "tooltip": "Whether to close a short leg whose delta has run past 'tested_delta'. Read by the LIVE lifecycle pass. No default -- a sleeve that does not declare it is not managed."
                },
                "dr_stop_enabled": {
                    "type": "bool", "required": False,
                    "description": "Option sleeve: defined-risk stop",
                    "tooltip": "Whether a DEFINED-risk structure is stopped out at 'dr_stop_credit_mult' times the entry credit. Read by the LIVE lifecycle pass. No default -- a sleeve that does not declare it is not managed."
                },
                "ur_stop_enabled": {
                    "type": "bool", "required": False,
                    "description": "Option sleeve: undefined-risk stop",
                    "tooltip": "Whether an UNDEFINED-risk structure is stopped out at 'ur_stop_credit_mult' times the entry credit. Read by the LIVE lifecycle pass. No default -- a sleeve that does not declare it is not managed."
                },
                "strangle_capture_pct": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: strangle profit capture %",
                    "tooltip": "Profit capture for a two-sided short structure, which is normally tighter than the single-sided 'profit_capture_pct'. Read only for such a structure; absent means the rule reports it by name rather than substituting one."
                },
                "tested_delta": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: tested delta threshold",
                    "tooltip": "The short-leg delta past which the leg counts as tested. Read only when 'tested_delta_enabled' is on; absent means the rule reports it by name rather than substituting one."
                },
                "dr_stop_credit_mult": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: defined-risk stop multiple",
                    "tooltip": "Multiple of the entry credit at which a DEFINED-risk structure is stopped out. Read only when 'dr_stop_enabled' is on; absent means the rule reports it by name rather than substituting one."
                },
                "ur_stop_credit_mult": {
                    "type": "float", "required": False,
                    "description": "Option sleeve: undefined-risk stop multiple",
                    "tooltip": "Multiple of the entry credit at which an UNDEFINED-risk structure is stopped out. Read only when 'ur_stop_enabled' is on; absent means the rule reports it by name rather than substituting one."
                },
                "smart_risk_manager_user_instructions": {
                    "type": "str", "required": False, "default": (
                        "Maximize short term profit with medium risk taking.\n\n"
                        "Risk sizing guidance (advisory — use judgement, not strict enforcement):\n"
                        "- A 'Technical Levels per Symbol' table is pre-loaded in your scratchpad with ATR / ATR%, "
                        "Bollinger bands (BB_Lower / BB_Upper as dynamic S/R), VWMA, 10-EMA, 50-SMA, 200-SMA, RSI, "
                        "MACD, a Trend flag, and a suggested SL_Floor%. Use these as guidance when choosing SL/TP — "
                        "they are inputs to your decision, not hard limits.\n"
                        "- Recommended anchors: for BUY, place SL near BB_Lower / nearest swing low and TP near "
                        "BB_Upper / next resistance. Mirror for SELL.\n"
                        "- SL_Floor% is a suggested minimum SL distance based on volatility. Try to honor it as a "
                        "default, but you may deviate if the analysis context (e.g. clearly defined nearby support) "
                        "justifies a different level — just be explicit about why.\n"
                        "- For counter-trend / mean-reversion entries (Trend shows '<10EMA <50SMA' or analysis flags "
                        "'chart damaged / in repair phase'), prefer widening SL to ~8% and/or halving position size — "
                        "or skip the trade if R:R doesn't justify it.\n"
                        "- Aim for R:R ≈ 2 or better. If you can't reach that with sensible levels, prefer skipping "
                        "or reducing size rather than tightening SL into intraday noise.\n"
                        "- Prefer controlling risk via position size (fractional shares OK) rather than by shrinking "
                        "the SL distance.\n"
                        "- In the recommendation `reason` field, briefly cite the levels you used (e.g. SL=$X near "
                        "BB_Lower, TP=$W at BB_Upper, R:R≈R) so the choice can be reviewed."
                    ),
                    "description": "Smart Risk Manager User Instructions",
                    "help": "Instructions for the AI-powered smart risk manager. This guides the risk manager's decision-making strategy when in Smart mode.",
                    "tooltip": "Provide high-level instructions to guide the smart risk manager's behavior. The default includes risk-sizing guidance referencing the pre-loaded Technical Levels table. Only used when risk_manager_mode is set to 'smart'."
                },
                "smart_risk_manager_max_iterations": {
                    "type": "int", "required": False, "default": 20,
                    "description": "Smart Risk Manager Maximum Iterations",
                    "help": "Maximum number of iterations the smart risk manager will run before stopping. Prevents infinite loops and controls execution time.",
                    "tooltip": "Controls how many analysis cycles the smart risk manager can perform before being forced to stop. Higher values allow more thorough analysis but take longer to execute. Recommended: 10-25 iterations. Only used when risk_manager_mode is set to 'smart'."
                },
                "smart_risk_manager_analysis_window_hours": {
                    "type": "int", "required": False, "default": 24,
                    "description": "Smart Risk Manager analysis discovery window (hours)",
                    "help": "How far back the smart risk manager looks for analyses when deciding which symbols are tradable. Lower it for a more frequent/intraday trader; raise it to consider a wider set. The agent can still pull older analyses for context via tool calls.",
                    "tooltip": "Default discovery/tradable window in hours (default 24). Only symbols with a completed analysis within this window are eligible to OPEN new positions. For screener experts a 24h execution floor still applies. Only used when risk_manager_mode is set to 'smart'."
                },
                "smart_risk_manager_parallel_tool_calls": {
                    "type": "bool", "required": False, "default": True,
                    "description": "Smart Risk Manager Parallel Tool Calls",
                    "help": "Enable parallel tool calls for smart risk manager. May cause issues with some LLM providers (e.g., GPT-4.5/5.1 reasoning modes).",
                    "tooltip": "Allows the smart risk manager to call multiple tools simultaneously for faster execution. Disable if experiencing corrupted tool names or call_id errors with certain LLM models (especially GPT-4.5/5.1 with reasoning). Only used when risk_manager_mode is set to 'smart'."
                },
                "smart_risk_manager_model_kwargs": {
                    "type": "str", "required": False, "default": "",
                    "description": "Smart Risk Manager Model Parameters (JSON)",
                    "help": "Custom model parameters in JSON format. Example: {\"thinking\": {\"type\": \"enabled\"}} for DeepSeek thinking mode, or {\"reasoning\": {\"effort\": \"high\"}} for OpenAI O-series.",
                    "tooltip": "Advanced JSON configuration for model-specific parameters. For DeepSeek, use {\"thinking\": {\"type\": \"enabled\"}}. For OpenAI O-series, use {\"reasoning\": {\"effort\": \"low|medium|high\"}}. Leave empty to use model defaults from registry. Only used when risk_manager_mode is set to 'smart'."
                },
                # --- Screener instrument selection settings ---
                # These settings are only active when instrument_selection_method is "screener".
                # Setting a value to 0 (or None) disables that filter (whether min or max).
                "screener_provider": {
                    "type": "str", "required": False, "default": "fmp",
                    "description": "Screener data provider",
                    "valid_values": ["fmp"],
                    "tooltip": "The screener provider to use for stock discovery."
                },
                "screener_market_cap_min": {
                    "type": "int", "required": False, "default": 1000000000,
                    "description": "Min market cap (0 = disabled)",
                    "tooltip": "Minimum market capitalization. Set to 0 to disable this filter."
                },
                "screener_market_cap_max": {
                    "type": "int", "required": False, "default": 0,
                    "description": "Max market cap (0 = disabled)",
                    "tooltip": "Maximum market capitalization. Set to 0 to disable this filter."
                },
                "screener_volume_min": {
                    "type": "int", "required": False, "default": 500000,
                    "description": "Min avg volume (0 = disabled)",
                    "tooltip": "Minimum AVERAGE daily volume: the mean volume of the last 20 finished trading sessions "
                               "(daily bars, including the most recent finished session). Applied by the platform, not "
                               "by the data vendor, so it does not depend on the time of day. Set to 0 to disable."
                },
                "screener_volume_max": {
                    "type": "int", "required": False, "default": 0,
                    "description": "Max avg volume (0 = disabled)",
                    "tooltip": "Maximum AVERAGE daily volume: the mean volume of the last 20 finished trading sessions "
                               "(daily bars, including the most recent finished session). Set to 0 to disable."
                },
                # Added 2026-08-07. ``dollar_volume_min`` entered the metric_store's
                # METRIC_STORE_KEYS on 2026-08-05 (47c4b26, the dollar-volume floor that keeps
                # illiquid no-prewarm symbols out of the grid) but no matching EXPERT setting was
                # added, so FactorRanker._metric_store_settings -- which derives its key set FROM
                # METRIC_STORE_KEYS -- asked for a setting that did not exist and raised. Default 0
                # (disabled) keeps every existing expert byte-identical; only a caller that sets it
                # gets the filter.
                "screener_dollar_volume_min": {
                    "type": "float", "required": False, "default": 0,
                    "description": "Min avg dollar volume (0 = disabled)",
                    "tooltip": "Minimum average daily DOLLAR volume (price * volume). Filters out "
                               "illiquid names that a share-count volume floor still admits. Set to 0 to disable."
                },
                "screener_float_min": {
                    "type": "int", "required": False, "default": 10000000,
                    "description": "Min share float (0 = disabled)",
                    "tooltip": "Minimum share float (shares available for trading), from the data vendor's daily float "
                               "table (latest SEC filing). A symbol with no float data passes. Costs one cached vendor "
                               "call per 6 hours. Set to 0 to disable this filter."
                },
                "screener_float_max": {
                    "type": "int", "required": False, "default": 0,
                    "description": "Max share float (0 = disabled)",
                    "tooltip": "Maximum share float, from the data vendor's daily float table (latest SEC filing). "
                               "A symbol with no float data passes. Set to 0 to disable this filter."
                },
                "screener_price_min": {
                    "type": "float", "required": False, "default": 20.0,
                    "description": "Min price (0 = disabled)",
                    "tooltip": "Minimum stock price. Set to 0 to disable this filter."
                },
                "screener_price_max": {
                    "type": "float", "required": False, "default": 0,
                    "description": "Max price (0 = disabled)",
                    "tooltip": "Maximum stock price. Set to 0 to disable this filter."
                },
                "screener_relative_volume_min": {
                    "type": "float", "required": False, "default": 1.05,
                    "description": "Min relative volume (0 = disabled)",
                    "tooltip": "Minimum relative volume = the last FINISHED session's volume / the mean volume of the last 20 finished sessions "
                               "(including that session). 1.05 means 5% above average. Set to 0 to disable this filter only; the "
                               "volume/price/market-cap refresh of the screening stage always runs."
                },
                "screener_price_drop_pct": {
                    "type": "float", "required": False, "default": 15.0,
                    "description": "Min price drop % (0 = disabled)",
                    "tooltip": "Minimum price drop percentage over the lookback period. Set to 0 to disable. Enabling triggers extra API calls to fetch OHLCV data."
                },
                "screener_price_drop_days": {
                    "type": "int", "required": False, "default": 1,
                    "description": "Price drop lookback days",
                    "tooltip": "Number of trading days to look back for the price drop calculation."
                },
                "screener_max_stocks": {
                    "type": "int", "required": False, "default": 10,
                    "description": "Max stocks to select",
                    "tooltip": "Maximum number of stocks to return from the screener after ranking."
                },
                "screener_sort_metric": {
                    "type": "str", "required": False, "default": "market_cap",
                    "description": "Ranking metric for stock selection",
                    "valid_values": ["market_cap", "volume", "float_shares", "relative_volume", "composite", "price_drop_pct",
                                     "volatility_1m"],
                    "tooltip": "How to rank and select stocks when more match than the limit. 'composite' uses market_cap * volume * float_shares. 'price_drop_pct' ranks by largest recent price drop first (requires price drop filter or fetches history for all candidates). 'volatility_1m' ranks by the annualised standard deviation of the last 21 daily returns, highest first (a name with less history ranks last)."
                },
                # --- Wheel / cash-secured-put screen (2026-12, ba2_providers.screener.wheel_filters). All OFF by
                # default: an instance without them screens exactly as before.
                "screener_avg_volume_min": {
                    "type": "float", "required": False, "default": 0,
                    "description": "Min average volume over N days (0 = disabled)",
                    "tooltip": "Minimum mean daily volume over the last 'Average volume days' FINISHED trading sessions "
                               "(daily bars). A symbol with fewer finished sessions is dropped. Independent of 'Min avg "
                               "volume' (20 sessions). Set to 0 to disable."
                },
                "screener_avg_volume_days": {
                    "type": "int", "required": False, "default": 30,
                    "description": "Average volume days (N)",
                    "tooltip": "Number of finished trading sessions the 'Min average volume over N days' filter "
                               "averages (1-250). Only read when that filter is on."
                },
                "screener_trend_filter": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Keep only uptrends (close > SMA50 > SMA200, 6-month return > 0)",
                    "tooltip": "When enabled, keeps only stocks whose last finished close is above its 50- and 200-day "
                               "simple moving averages, whose SMA50 is above its SMA200, and whose 126-session return is "
                               "positive. Needs 200 finished sessions of history (fewer = dropped)."
                },
                "screener_quality_filter": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Keep only quality companies (FCF, growth, margin, leverage, ROE)",
                    "tooltip": "When enabled, keeps only stocks whose latest FILED annual statements show free cash flow "
                               "> 0, revenue growth > 5% vs the prior year, net margin > 5%, total debt / equity < 1 "
                               "(negative equity fails) and ROE > 10%. A stock without usable statements is dropped. "
                               "Reads three statements per candidate from the data vendor."
                },
                "screener_weinstein_stage2_only": {
                    "type": "bool", "required": False, "default": False,
                    "description": "Keep only Weinstein Stage 2 stocks (advancing trend)",
                    "tooltip": "When enabled, the screener keeps only stocks in Weinstein Stage 2 — "
                               "price above a RISING 30-week SMA (the classic 'only buy in Stage 2' rule). "
                               "Filters out basing (Stage 1), topping (Stage 3) and declining (Stage 4) names. "
                               "Adds an OHLCV history fetch (~250 days) for the candidates."
                },
                # Restricts the screen to a fixed list BEFORE every filter/rank/cut. Empty = no restriction.
                "screener_symbol_universe": {
                    "type": "str", "required": False, "default": "",
                    "description": "Restrict the screener to these symbols (comma-separated, empty = none)",
                    "tooltip": "Only these symbols can be screened: the vendor's candidates are intersected with this list "
                               "BEFORE the filters, the ranking and the max-stocks cut, so the picks are the best "
                               "max-stocks OF THIS LIST. Used by option experts, whose chain data exists for a fixed set "
                               "of names. Leave empty for the whole market."
                },

            }

    def _load_expert_instance(self, id: int) -> None:
        """Load and validate expert instance from database."""
        self.instance = get_instance(ExpertInstance, id)
        if not self.instance:
            raise ValueError(f"ExpertInstance with ID {id} not found")

    def _get_current_price(self, symbol: str | List[str]):
        """Get an account price, or a symbol-to-price map for a batch of symbols."""
        try:
            from ba2_common.core.instance_resolver import get_instance_resolver

            expert_instance = get_instance(ExpertInstance, self.id)
            if not expert_instance:
                return None

            account = get_instance_resolver().get_account_instance(expert_instance.account_id)
            if not account:
                return None

            return account.get_instrument_current_price(symbol)

        except Exception as e:
            # WARNING per symbol (a broker outage would otherwise print one ERROR + traceback per symbol);
            # the pass-level ERROR is ``pass_price_health.summarise_pass``.
            from ba2_common.core import pass_price_health
            pass_price_health.note_error(getattr(self, "id", None), str(symbol), e)
            logger.warning(f"Error getting current price for {symbol}: {e}")
            logger.debug(f"Error getting current price for {symbol}", exc_info=True)
            return None

    def _decision_price(self, providers: "ProviderBundle", symbol: str,
                        as_of: Optional[datetime]) -> Optional[float]:
        """THE current price an expert decides on (the owner's rule: never a daily bar).

        ONE seam for live and backtest: ``as_of`` None (live) -> the account quote
        (``_get_current_price``); ``as_of`` set (backtest) -> ``providers.price_at_date``, which
        the backtest host answers from the engine's decision-price function (the close of the
        latest ENDED intraday bar on an intraday clock, the as_of close on a daily clock).
        Daily frames are HISTORY (indicators, ATR magnitude, returns), not the anchor price:
        an expert reading ``df["Close"].iloc[-1]`` as 'now' reads a bar that is, in the
        backtest, the previous session's close and, live, a cached (possibly partial) bar."""
        # ONE PATH, live and backtest: the ACCOUNT interface. Live -> the broker quote; backtest ->
        # ``BacktestAccount.get_instrument_current_price`` = the decision price of the run's price
        # source (a DecisionPrice on an intraday clock). The expert cannot tell them apart, and a bar
        # read anywhere else cannot become "the price now" (see CLAUDE.md "Prices in decision code").
        if as_of is None:
            return self._get_current_price(symbol)
        from ba2_common.core.knowability import intraday_decision_clock
        if not intraday_decision_clock():
            # A backtest on a DAILY clock (and the replay tool): EXACTLY the pre-existing read, the
            # bundle's last daily close <= as_of (forward-filled, as before). The account path below
            # exists for the intraday clock, where the decision price is the latest ENDED bar; it is
            # not entered here, so a daily run is bit-identical to what it was.
            daily_price = providers.price_at_date(symbol, as_of)
            return daily_price
        account = self._decision_account(providers)
        if account is not None:
            # A symbol with no knowable price at this tick is NOT decidable: None, the same value a
            # live account quote that could not be read gives (``_get_current_price`` -> None), so every
            # caller's "no price -> skip this symbol" rule applies identically live and in a backtest.
            # (The account counts it: ``undecidable_price_reads``.) Raising here would abort a whole
            # BASKET analysis for one thin member.
            from ba2_common.core.knowability import NoDecisionPrice
            try:
                return account.get_instrument_current_price(symbol)
            except NoDecisionPrice:
                return None
        # No account behind this bundle: ONLY the historical-replay tool (a recorded decision
        # re-run against the cache, no live account exists). Everything that trades has an account.
        return providers.price_at_date(symbol, as_of)

    def _decision_account(self, providers: "ProviderBundle"):
        """The account behind a backtest bundle, resolved ONCE per bundle (the bundle outlives a run;
        a per-symbol DB lookup would be a hot-path cost) -- None when it has none."""
        cached = getattr(self, "_decision_account_cache", None)
        if cached is not None and cached[0] is providers:
            return cached[1]
        account = None
        try:
            from ba2_common.core.instance_resolver import get_instance_resolver

            instance = get_instance(ExpertInstance, self.id)
            if instance is not None:
                account = get_instance_resolver().get_account_instance(instance.account_id)
        except Exception as e:  # noqa: BLE001 -- not resolvable -> the replay fallback, said once
            from ba2_common.core.knowability import intraday_decision_clock
            if intraday_decision_clock():
                # An intraday BACKTEST must never price from the replay fallback (a plain float the
                # anchor guard would refuse -- and a silent reduced run if the engine swallowed it):
                # no account behind the decision price is a wiring defect. End the run loudly.
                raise RuntimeError(
                    f"decision account for expert {self.id} is not resolvable on an intraday clock "
                    f"({type(e).__name__}: {e}); refusing to fall back to a bundle price") from e
            logger.warning(f"decision account for expert {self.id} not resolvable ({type(e).__name__}: {e})")
        if account is None:
            from ba2_common.core.knowability import intraday_decision_clock
            if intraday_decision_clock():
                raise RuntimeError(
                    f"expert {self.id} has no account behind its decision price on an intraday clock; "
                    f"refusing to fall back to a bundle price")
        self._decision_account_cache = (providers, account)
        return account

    # ---- Backtest contract (Phase 1) ---------------------------------
    def _gather(self, providers: "ProviderBundle", as_of: Optional[datetime]) -> Dict[str, Any]:
        """Pull every datum this expert needs via providers (never raw HTTP/DB).

        as_of=None => latest (live). Returns the data_bundle, which ALWAYS carries
        current_price (the as_of close). Subclasses MUST override.
        """
        raise NotImplementedError(
            f"{type(self).__name__} has not implemented _gather (Phase 1)"
        )

    def _process(self, data_bundle: Dict[str, Any], settings: Dict[str, Any],
                 as_of: Optional[datetime] = None) -> "Recommendation":
        """PURE decision logic. settings is a fully-resolved plain dict (no self.* config
        reads). as_of is used only where the logic needs 'now' for date math. Subclasses
        MUST override.
        """
        raise NotImplementedError(
            f"{type(self).__name__} has not implemented _process (Phase 1)"
        )

    def analyze_as_of(self, as_of: datetime, context: "BacktestContext") -> "Recommendation":
        """The single BacktestInterface method. Runs the SAME _gather+_process as live."""
        bundle = self._gather(context.providers, as_of)
        return self._process(bundle, context.settings, as_of)

    # ---- Live capture (spec step 2) ----------------------------------
    #
    # "At the actual live call site, resolve settings, gather inputs, snapshot the
    # normalized bundle, run the existing calculation and link its actual output.
    # Capture skip/error paths as well as successful BUY/SELL/HOLD results."
    #
    # Both helpers are no-ops when no replay store is installed (the default), so
    # a live run with capture OFF executes byte-identically to the two bare calls
    # they replace: same gather, same process, same provider call counts.

    def _analysis_capture(self, market_analysis: Optional["MarketAnalysis"],
                          settings: Optional[Dict[str, Any]], use_case: str):
        """RETURNS a context manager recording ONE live analysis (no-op when off).

        Wrap the whole live body (gather, process AND the skip/error branches that
        follow) so every outcome is recorded, not only the ones that reach a
        recommendation. The manager yields the CaptureContext, or ``None`` when
        capture is off -- a caller that binds it with ``as`` must therefore test
        it before use.
        """
        from ba2_common.core.replay import capture_scope, get_replay_store

        store = get_replay_store()
        if store is None:
            return _null_capture_scope()
        try:
            meta = self._build_analysis_meta(store, market_analysis, settings, use_case)
        except Exception as e:
            # Never let a recording problem stop an analysis from running.
            logger.error(f"replay capture: could not describe the analysis: {e}", exc_info=True)
            return _null_capture_scope()
        if meta is None:
            return _null_capture_scope()
        return capture_scope(store, meta)

    def _build_analysis_meta(self, store, market_analysis, settings, use_case):
        """The identity of one analysis attempt, or ``None`` when it cannot be built."""
        import uuid
        from datetime import timezone as _tz

        session_id = store.current_session_id()
        if session_id is None:
            logger.error(
                "replay capture is enabled but no session is open; this analysis is "
                "not recorded and coverage is incomplete"
            )
            return None
        analysis_id = getattr(market_analysis, "id", None)
        analysis_id = str(analysis_id) if analysis_id is not None else f"anon-{uuid.uuid4().hex}"
        symbol = getattr(market_analysis, "symbol", None)
        created_at = getattr(market_analysis, "created_at", None)
        if created_at is not None and created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=_tz.utc)
        meta = {
            "analysis_id": analysis_id,
            # One row per ATTEMPT: a re-run of the same MarketAnalysis is a second
            # attempt, not an overwrite of the first.
            "attempt_id": uuid.uuid4().hex,
            "session_id": session_id,
            "expert_class": type(self).__name__,
            "expert_instance_id": getattr(self, "id", None),
            "symbol": str(symbol) if symbol is not None else "",
            "use_case": str(use_case),
            "scheduled_at": created_at,
            "started_at": datetime.now(_tz.utc),
        }
        branch_flags: Dict[str, Any] = {}
        recorded, redacted = self._recorded_settings(settings, branch_flags)
        if recorded is not None:
            meta["settings"] = recorded
        if redacted:
            branch_flags["redacted_setting_keys"] = redacted
        batch_id = _current_capture_batch()
        if batch_id is not None:
            branch_flags["batch_id"] = batch_id
        if branch_flags:
            meta["branch_flags"] = branch_flags
        return meta

    def resolve_all_settings(self) -> Dict[str, Any]:
        """EVERY setting of this instance, resolved exactly as the live code resolves one.

        The union of the merged definitions (own + builtin risk-manager/platform settings)
        and every stored key, each through ``get_setting_with_interface_default`` -- the same
        call ``_resolve_settings`` makes for the expert's own keys, so the two can never
        disagree. A stored key with no definition has no default to fall back to and is
        returned as stored.
        """
        definitions = type(self).get_merged_settings_definitions()
        stored = self.settings
        resolved: Dict[str, Any] = {}
        for key in sorted(set(definitions) | set(stored)):
            if key in definitions:
                resolved[key] = self.get_setting_with_interface_default(key, log_warning=False)
            else:
                resolved[key] = stored[key]
        return resolved

    def _recorded_settings(self, passed, branch_flags):
        """``(settings_to_record, redacted_names)`` for one analysis (schema 2 content).

        A failure to resolve the full set must not stop the analysis: it is logged as an
        error and flagged on the record, and the record keeps what the live body passed.
        """
        from ba2_common.core.replay.settings_record import full_recorded_settings

        try:
            return full_recorded_settings(
                self.resolve_all_settings(), get_instance(ExpertInstance, self.id), passed)
        except Exception as e:
            logger.error(f"replay capture: could not resolve the full settings of expert "
                         f"{getattr(self, 'id', None)}; the record keeps only the settings "
                         f"the analysis was handed: {e}", exc_info=True)
            branch_flags["settings_resolution_failed"] = f"{type(e).__name__}: {e}"
            if passed is None:
                return None, []
            from ba2_common.core.replay.settings_record import redact_settings
            return redact_settings(passed)

    @staticmethod
    def _use_case_of(market_analysis: Optional["MarketAnalysis"]) -> str:
        """The analysis's use case as the plain string the record stores."""
        subtype = getattr(market_analysis, "subtype", None)
        if subtype is None:
            return ""
        return getattr(subtype, "value", str(subtype))

    def _gather_and_process(self, providers: "ProviderBundle", settings: Dict[str, Any], *,
                            market_analysis: Optional["MarketAnalysis"] = None,
                            use_case: str = "", validate=None) -> tuple:
        """The live pair, recorded: ``_gather(as_of=None)`` then ``_process(as_of=None)``.

        With no capture scope active this is EXACTLY the two calls it replaces --
        same order, same arguments, same return values, nothing else executed.
        With one active it additionally snapshots the normalized bundle before
        ``_process`` runs and links the actual outcome afterwards. ``as_of`` stays
        ``None`` on both calls: capture must never switch a live analysis onto the
        historical branch (spec section 4).

        ``validate`` is the live guard some experts run BETWEEN the two calls (a
        missing quote is a hard error before the calculation runs, not after it):
        it is called with the bundle and may raise, and its exception is recorded
        and re-raised exactly like one from ``_process``. Keeping it here rather
        than at the call site is what lets every expert share one recorded pair.

        Returns ``(bundle, recommendation)``. An exception from ``_process`` (or
        from ``validate``) is recorded as the outcome and re-raised UNCHANGED.
        """
        from ba2_common.core.replay import ReplayStatus, current_capture

        context = current_capture()
        if context is not None:
            # Tag every clock read taken inside _gather as a GATHER read. An expert
            # that reads a clock in BOTH halves (FMPRating times its price-target
            # window here and its rating-recency window in _process) would otherwise
            # record one flat list that no replay can split back apart.
            context.set_phase(ReplayStatus.PHASE_GATHER)
        bundle = self._gather(providers, as_of=None)
        if context is not None:
            context.set_branch_flag("as_of_is_none", True)
            context.set_branch_flag("use_case", str(use_case))
            analysis_id = getattr(market_analysis, "id", None)
            if analysis_id is not None:
                context.set_branch_flag("market_analysis_id", analysis_id)
            # freeze() lives inside set_bundle: the snapshot is taken here, BEFORE
            # _process can mutate anything the gather returned.
            context.set_bundle(bundle)
        try:
            if context is not None:
                context.set_phase(ReplayStatus.PHASE_PROCESS)
            if validate is not None:
                validate(bundle)
            recommendation = self._process(bundle, settings, as_of=None)
        except BaseException as exc:
            if context is not None:
                context.set_outcome(error=exc)
            raise
        if context is not None:
            self._record_outcome(context, recommendation)
        return bundle, recommendation

    @staticmethod
    def _record_outcome(context, recommendation) -> None:
        """Link what the analysis actually produced: a skip, or a recommendation.

        ONE place decides this for every expert, because the two live call sites
        that used to decide it themselves could (and did) disagree about whether a
        skip also leaves a recommendation on the row. ``_process`` returns the
        skip verdict inside the Recommendation, so this is the only place that
        needs to know.

        A skip with no reason is a defect in the expert's Recommendation, not a
        recording failure: it is recorded as the analysis's ERROR, naming the
        contract it broke, rather than as a reasonless skip nobody can act on or
        an invented reason.

        A skip carries the whole ``Recommendation`` into the record, not only its
        reason: ``outcome`` already says the platform skipped, and the object is
        what lets a replay compare the current_price, details and confidence a
        skip still carries.
        """
        # getattr, not attribute access: the basket experts return a LIST of
        # recommendations from their own orchestrators. None of them routes
        # through here today, and if one ever does, recording must not be the
        # thing that raises an AttributeError into a live analysis.
        if not getattr(recommendation, "skip", False):
            context.set_outcome(recommendation=recommendation)
            return
        try:
            context.set_skip(getattr(recommendation, "skip_reason", None), recommendation)
        except MissingSkipReason as exc:
            context.set_outcome(error=exc)


    def _resolve_settings(self, keys) -> Dict[str, Any]:
        """Resolve the given setting keys to a plain dict via the live default-resolver.

        Used by live run_analysis to build the settings dict _process consumes, so
        _process never touches self for config (matches optimizer-override flow).
        """
        return {k: self.get_setting_with_interface_default(k) for k in keys}

    def _live_providers(self) -> "ProviderBundle":
        """Build a LiveProviderBundle from the host-injected provider resolver.

        ba2_common never imports ba2_providers; the host wires the resolver
        (ba2_common.core.TradeConditions.set_provider_resolver(get_provider)) at
        startup. For the Phase-1 golden harness the test injects get_provider via
        the same seam. Used by every expert's live run_analysis to feed _gather.
        """
        from ba2_common.core.backtest_context import LiveProviderBundle, live_history_spec
        from ba2_common.core.TradeConditions import _get_provider
        # The OHLCV history is the expert's ACCOUNT's choice (fmp | alpaca); a backtest host resolver returns the run's own
        # provider whatever is named here.
        ohlcv_name, ohlcv_kwargs = live_history_spec(self.id)
        return LiveProviderBundle(lambda category, name, **kw: _get_provider(category, name, **kw),
                                  ohlcv_name=ohlcv_name, ohlcv_kwargs=ohlcv_kwargs)

    @classmethod
    @abstractmethod
    def description(cls) -> str:
        """
        Abstract property for a human-readable description of the expert.
        Returns:
            str: Description of the expert instance.
        """
        pass

    @classmethod
    def get_expert_properties(cls) -> Dict[str, Any]:
        """
        Get expert-specific properties and capabilities.
        
        Returns:
            Dict[str, Any]: Dictionary containing expert properties and capabilities
        """
        return {
            "can_recommend_instruments": False,  # Default: expert cannot recommend its own instruments
        }
    
    @abstractmethod
    def render_market_analysis(self, market_analysis: MarketAnalysis) -> str:
        """
        Render a human-readable summary of the market analysis results.

        Args:
            market_analysis (MarketAnalysis): The market analysis instance to render.
        """
        pass 
    
    def set_enabled_instruments(self, instrument_configs: Dict[str, Dict]):
        """
        Set the enabled instruments and their configuration.
        
        Args:
            instrument_configs: Dict mapping instrument symbol to config dict
                                containing 'enabled' and 'weight' keys
        """
        logger.debug(f'Setting enabled instruments: {list(instrument_configs.keys())}')

        # Filter to only enabled instruments
        enabled_configs = {
            symbol: config for symbol, config in instrument_configs.items()
            if config.get('enabled', False)
        }

        # Save to expert settings
        self.save_setting('enabled_instruments', enabled_configs)

    def get_enabled_instruments(self) -> List[str]:
        """
        Get a list of all enabled instruments for this expert instance.
        
        This method handles three instrument selection methods:
        - 'static': Returns instruments from enabled_instruments setting
        - 'dynamic': Returns ['DYNAMIC'] to indicate AI-powered selection
        - 'expert': Returns ['EXPERT'] to indicate expert-driven selection
        
        Returns:
            List[str]: List of enabled instrument symbols/identifiers, or special symbols ['EXPERT'] or ['DYNAMIC']
        """
        #logger.debug('Getting enabled instruments from settings')
        
        try:
            # Check instrument selection method
            instrument_selection_method = self.settings.get('instrument_selection_method', 'static')
            
            # Get expert properties to check capabilities
            expert_properties = self.__class__.get_expert_properties()
            can_recommend_instruments = expert_properties.get('can_recommend_instruments', False)
            
            # Handle special instrument selection methods
            if instrument_selection_method == 'expert' and can_recommend_instruments:
                # Expert-driven selection - return EXPERT symbol
                return ["EXPERT"]
            elif instrument_selection_method == 'screener':
                # Screener-based selection - return SCREENER symbol
                return ["SCREENER"]
            elif instrument_selection_method == 'dynamic':
                # Dynamic AI selection - return DYNAMIC symbol
                return ["DYNAMIC"]
            
            # Static method (default) - get from enabled_instruments setting
            enabled_instruments_setting = self.settings.get('enabled_instruments')
            
            if enabled_instruments_setting:
                # If it's already a dict, return the keys
                if isinstance(enabled_instruments_setting, dict):
                    enabled_instruments = list(enabled_instruments_setting.keys())
                # If it's a string, try to parse it as JSON
                elif isinstance(enabled_instruments_setting, str):
                    try:
                        import json
                        parsed_config = json.loads(enabled_instruments_setting)
                        enabled_instruments = list(parsed_config.keys()) if isinstance(parsed_config, dict) else []
                    except (json.JSONDecodeError, ValueError):
                        logger.warning(f"Failed to parse enabled_instruments setting as JSON: {enabled_instruments_setting}")
                        enabled_instruments = []
                # If it's a list, return it directly
                elif isinstance(enabled_instruments_setting, list):
                    enabled_instruments = enabled_instruments_setting
                else:
                    logger.warning(f"Unexpected type for enabled_instruments setting: {type(enabled_instruments_setting)}")
                    enabled_instruments = []
            else:
                # Return empty list if no enabled instruments configured
                enabled_instruments = []
            
            #logger.debug(f'Found {len(enabled_instruments)} enabled instruments: {enabled_instruments}')
            return enabled_instruments
            
        except Exception as e:
            logger.error(f'Error getting enabled instruments: {e}', exc_info=True)
            return []
    
    def _get_enabled_instruments_config(self) -> Dict[str, Dict]:
        """
        Get the configuration of enabled instruments from settings.
        
        Returns:
            Dict[str, Dict]: Mapping of instrument symbol to configuration
        """
        return enabled_instruments_config(self.settings)

    def get_virtual_balance(self) -> Optional[float]:
        """
        Get the virtual balance for this expert based on the account's tradable balance
        and virtual_equity_pct.

        For example, if the account's tradable balance is $10,000 and virtual_equity_pct
        is 10, the virtual balance would be $1,000 (10% of the tradable balance).

        The base is the account's EQUITY in both runtimes (live ``get_balance()`` is equity; the
        backtest account publishes its deployed equity as its sizing balance), so
        ``available = virtual - used`` charges an open position once everywhere.
        
        Returns:
            Optional[float]: The virtual balance amount, None if error occurred
        """
        return self._virtual_share(lambda account: account.get_tradable_balance(),
                                   "tradable balance", "balance")

    def get_virtual_equity(self) -> Optional[float]:
        """This expert's virtual_equity_pct slice of the account's EQUITY (cash plus marked
        positions, ``get_tradable_equity``), for sizing a TARGET BOOK.

        ``get_virtual_balance`` is the same figure: both runtimes start from the account's EQUITY
        (live ``get_balance()`` is equity; the backtest account's sizing balance,
        ``BacktestAccount._plain_balance``, is its deployed equity -- finding 6, fixed 2026-10-07,
        when it was CASH there and the classic RM charged open positions twice). This one reads the
        snapshot's equity directly, so it also stays right for an account whose ``get_balance`` is not
        equity; live it equals ``get_virtual_balance`` exactly.

        Returns:
            Optional[float]: the virtual equity, None exactly where get_virtual_balance
            returns None (an unknown/non-finite account figure).
        """
        return self._virtual_share(lambda account: account.get_tradable_equity(),
                                   "tradable equity", "equity")

    def _virtual_share(self, read_account_figure, figure_label: str,
                       result_label: str, failure: Optional[List[str]] = None) -> Optional[float]:
        """``read_account_figure(account) x virtual_equity_pct / 100`` for this expert's account.

        The shared body of get_virtual_balance / get_virtual_equity -- they differ ONLY in
        which account figure they slice."""
        # Named before the try so the except branch can always name the account the
        # failure belongs to. Stays None only while the expert instance itself is
        # still unread -- the one window in which there is no account id to report.
        account_id = None
        try:
            # Lazy import to avoid circular dependency
            from ba2_common.core.instance_resolver import get_instance_resolver

            # Get the expert instance to access virtual_equity_pct
            expert_instance = get_instance(ExpertInstance, self.id)
            if not expert_instance:
                logger.error(f"Expert instance {self.id} not found")
                return None

            account_id = expert_instance.account_id
            # Get the account instance for this expert
            account = get_instance_resolver().get_account_instance(expert_instance.account_id)
            if not account:
                logger.error(f"Account {expert_instance.account_id} not found for expert {self.id}")
                return None
            
            # The TRADABLE balance, not the balance: with margin on this is
            # balance x min(margin_factor, broker multiplier), so every expert-side
            # figure downstream (available balance, risk sizing, per-instrument cap)
            # scales with the account's leverage setting. Raises when the broker
            # published nothing usable; the except below turns that into None,
            # which every caller already treats as "cannot size". With margin off
            # (every backtest) it is get_balance() unchanged.
            account_balance = read_account_figure(account)

            # Calculate virtual balance based on virtual_equity_pct.
            #
            # NO ``or 100.0``. The column is ``float = Field(default=100.0)`` -- NOT NULL,
            # so the coercion could never fire on a missing value; its ONLY reachable
            # trigger was a user-entered 0, which it turned into "give this expert the
            # ENTIRE account". The Settings page writes this straight from a free-text
            # input with no lower bound. 0% means 0%.
            virtual_equity_pct = expert_instance.virtual_equity_pct
            virtual_balance = account_balance * (virtual_equity_pct / 100.0)
            
            logger.debug(f"Expert {self.id}: Account {figure_label}=${account_balance}, "
                        f"Virtual equity %={virtual_equity_pct}, "
                        f"Virtual {result_label}=${virtual_balance}")
            
            return virtual_balance
            
        except Exception as e:  # noqa: BLE001 — narrowed by absorb_if_benign
            # WHY ONLY ValueError: that is the NAMED "unknown balance / bad margin factor"
            # signal ``get_tradable_balance`` raises (``_plain_balance`` / ``_margin_factor``
            # / the multiplier and buying-power readers). Anything else -- a resolver that
            # was never wired (``InstanceResolverNotConfigured``), a deleted expert row
            # (``InstanceNotFound``), a tz/type defect -- is a bug, and absorbing it here
            # would size every entry this expert makes off a silent None instead of
            # surfacing it.
            absorb_if_benign(e, ValueError)
            if failure is not None:
                failure.append(f"expert {self.id}: the account's {figure_label} is unreadable ({e})")
            logger.error(
                f"Error calculating virtual {result_label} for expert {self.id} "
                f"(account {account_id}): {e}", exc_info=True)
            return None
    
    def get_available_equity_balance_detail(self, exclude_transaction_id: Optional[int] = None):
        """``(available, unmeasurable names)``: what this expert may still COMMIT to an OPTION entry.

        THE STOCK PATH'S NUMBER, read for options: ``available = virtual - used`` clamped to the
        broker's remaining buying power and the account's exposure headroom
        (``_available_balance_breakdown`` -- the clamps are untouched and options pass through them
        too), with two differences that make it the same in a backtest and live:

          * ``virtual`` is this expert's ``virtual_equity_pct`` slice of the account's EQUITY
            (``option_capital_equity``, no margin factor); the classic stock path now starts from the
            same equity base in both runtimes (finding 6); so the option book is bounded by 100 % of the expert's
            equity share whatever a stock margin multiplier or the broker's buying power says. The
            option SIZING budget (``TradeActions._virtual_equity``) is the same slice;
          * ``used`` (``used_balance_for_transactions``, loss adjustment off because the base already
            carries the marks) counts the premium of open debit options (and the unfilled remainder
            of a partly filled entry), the collateral of credit and cash-secured structures (also
            while a close is resting), the entries still working, and the stock the expert holds.

        BEHAVIOUR OF AN EQUITY BASE MINUS COST (documented, deliberate):
          * an UNREALISED LOSS counts twice relative to cash: it is already out of the equity and the
            position's cost still counts in full, so headroom is lower than the cash left
            (conservative; the expert cannot re-deploy capital it has marked down);
          * an UNREALISED GAIN raises the headroom: the equity carries it and the cost does not;
          * NEGATIVE headroom means over-committed: every gate treats it as a refusal (never a
            negative or absurd quantity).

        KNOWN LIMIT: positions that belong to NO expert (manual or foreign trades) are invisible to
        ``used`` -- it is the sum of THIS expert's transactions, exactly as the stock path's is -- so
        they raise nothing here unless the broker's remaining buying power (the outer clamp) sees them.

        ``(None, names)`` when anything could not be read: each named row (order / transaction id,
        strategy, symbol, why) or the failed figure's cause is what to repair; unknown never reads as
        room. The reasons travel in the RETURN VALUE (never on this cached instance).
        """
        failure: List[str] = []
        breakdown = self._available_balance_breakdown(
            exclude_transaction_id, equity_base=True, failure=failure)
        if breakdown is None:
            return None, tuple(failure) or (f"expert {self.id} available balance unreadable "
                                            f"(see the log)",)
        return breakdown.available, ()

    def get_available_balance(self, exclude_transaction_id: Optional[int] = None) -> Optional[float]:
        """
        Get the available balance for this expert by calculating virtual balance minus used balance.

        The used balance calculation logic:
        - For profitable transactions: use open_price * quantity
        - For losing transactions: use (open_price + loss_amount) * quantity
        - This ensures we account for the maximum potential loss

        Args:
            exclude_transaction_id: Optional transaction ID to exclude from the used-balance
                calculation, e.g. the WAITING transaction created for the order currently
                being validated, which would otherwise be double-counted.

        Returns:
            Optional[float]: The available balance amount, None if error occurred
        """
        breakdown = self._available_balance_breakdown(exclude_transaction_id)
        return None if breakdown is None else breakdown.available

    def _available_balance_breakdown(self, exclude_transaction_id: Optional[int] = None,
                                     equity_base: bool = False,
                                     failure: Optional[List[str]] = None) -> Optional["ExpertBalance"]:
        """``get_available_balance``'s body, keeping the two intermediates it computes.

        Split out for ``describe_capital_mapping``, which must report virtual, used AND
        available: asking for them one by one re-ran this whole pass (a transactions
        query plus a bulk price fetch) three times per sizing decision, and measurably
        slowed every backtest to log a line about an account that is not even levered.
        One pass, three figures, and by construction the reported virtual/used are the
        ones the reported available was actually derived from.

        ``None`` (never a partial record) on any failure, exactly as before: the caller
        that only wants the available balance must not be able to tell the difference.
        """
        try:
            # Get virtual balance first. ``equity_base`` (the OPTION entry path): this expert's
            # slice of the account's EQUITY with no margin factor -- the same figure in a
            # backtest and live (``get_virtual_balance`` is equity in both since finding 6).
            virtual_balance = (self._virtual_share(lambda account: account.option_capital_equity(),
                                                   "option capital equity", "equity",
                                                   failure=failure)
                               if equity_base else self.get_virtual_balance())
            if virtual_balance is None:
                if failure is not None and not failure:
                    failure.append(f"expert {self.id}: its virtual balance could not be read")
                return None

            # Get expert instance and account instance to fetch current prices
            # Lazy import to avoid circular dependency
            from ba2_common.core.instance_resolver import get_instance_resolver

            expert_instance = get_instance(ExpertInstance, self.id)
            if not expert_instance:
                logger.error(f"Expert instance {self.id} not found")
                return None

            account = get_instance_resolver().get_account_instance(expert_instance.account_id)
            if not account:
                logger.error(f"Account {expert_instance.account_id} not found for expert {self.id}")
                return None

            # Calculate used balance from open transactions
            option_used: Dict[int, float] = {}
            used_balance = self._calculate_used_balance(
                account, exclude_transaction_id=exclude_transaction_id,
                loss_adjusted=not equity_base, failure=failure, option_used_out=option_used)
            if used_balance is None:
                return None
            
            available_balance = virtual_balance - used_balance

            # Clamp to the account's ACTUAL available balance (2026-07-21 fix). The calculation
            # above is purely this expert's OWN virtual-equity bookkeeping — it has no visibility
            # into (a) other experts on the SAME account oversubscribing their own virtual slices
            # (virtual_equity_pct across experts is allowed to sum past 100%), or (b) a manual
            # trade placed outside any expert's tracking. Both silently consume REAL account cash
            # this expert's own math never learns about, so its virtual number can overstate what
            # the account can actually spend. Cap it at the broker's real available balance so an
            # expert is never told it can afford more than the account actually has.
            actual_available = self._get_actual_available_balance(account, expert_id=self.id)
            reserved = 0.0
            if actual_available is not None:
                # The undeployed reserve of the OTHER experts (overalloc_min_res_pct) is not this
                # expert's to spend: on an over-allocated account the reserving expert keeps it.
                try:
                    reserved = overalloc_reserved_by_others(account, exclude_expert_id=self.id,
                                                            equity_base=equity_base)
                except CapitalUnmeasurable as e:
                    if failure is not None:
                        failure.extend(e.names)
                    logger.error(f"Expert {self.id}: another expert's reserve is unmeasurable: {e}")
                    return None
                if reserved > 0.0:
                    logger.debug(f"Expert {self.id}: account available=${actual_available} less "
                                 f"${reserved:,.2f} reserved by other experts")
                    actual_available -= reserved
            if actual_available is not None and actual_available < available_balance:
                logger.debug(f"Expert {self.id}: virtual available=${available_balance} exceeds "
                            f"actual account available=${actual_available} (oversubscription or "
                            f"a manual trade) — clamping to the actual figure")
                available_balance = actual_available

            # Clamp to the ACCOUNT's remaining stock-exposure headroom (2026-09-09 review,
            # findings 2 and 3). The clamp above caps this expert at what the account can
            # still SPEND; this one caps it at what the account may still HOLD.
            #
            # They are different numbers, and the review found both directions of the gap:
            #   * a fully deployed levered account still publishes broker buying power (the
            #     broker's ceiling is higher than the platform's factor), so an empty expert
            #     was told it could open a position that took the account past
            #     balance x margin_factor; and
            #   * a PROFITABLE position is charged to the expert at entry COST while the
            #     broker marks it to market, so the expert's own arithmetic overstated its
            #     room by exactly the unrealised gain ($3,240 reported, $1,440 real).
            # Neither is visible from inside one expert's virtual bookkeeping, which is why
            # the ceiling is asked of the ACCOUNT.
            #
            # ``None`` means margin is off -- the account answers without reading its
            # snapshot, so nothing here is reachable in a backtest. A ValueError (unknown
            # exposure) deliberately falls through to the handler below, which returns None:
            # "cannot size", the loud refusal, not a fabricated number.
            #
            # getattr, not a bare call: every REAL account is a ReadOnlyAccountInterface and
            # has this method, but the resolver is a seam and a host that wires a narrower
            # object must be told the ceiling is not being enforced rather than have this
            # expert silently size without it.
            #
            # LATCHED to once per account object, the _non_marginable_warned pattern: this is
            # a STANDING property of how the seam was wired, not an event, and this method
            # runs per sizing decision -- unlatched it would emit the same line thousands of
            # times a run and bury everything else. getattr with a default rather than an
            # __init__ attribute, for the same reason as there (bare-constructed subclasses).
            headroom_reader = getattr(account, "get_stock_exposure_headroom", None)
            if headroom_reader is None:
                message = (
                    f"Expert {self.id}: account {expert_instance.account_id} "
                    f"({type(account).__name__}) publishes no stock-exposure ceiling; the "
                    f"account-wide margin ceiling is NOT enforced for this expert")
                if getattr(account, "_no_exposure_ceiling_warned", False):
                    logger.debug(message)
                else:
                    try:
                        account._no_exposure_ceiling_warned = True
                    except AttributeError:
                        pass    # __slots__ or a frozen double: warn every time rather than crash
                    logger.warning(message)
            else:
                headroom = headroom_reader()
                if headroom is not None and reserved > 0.0 and not equity_base:
                    # The other experts' undeployed reserve binds the ceiling too, not only the
                    # broker's buying power: on a margin account buying power exceeds the
                    # ceiling, so without this an expert could fill the ceiling up to the last
                    # dollar of another expert's reserve. Both figures are tradable-balance dollars.
                    headroom -= reserved
                if headroom is not None and headroom < available_balance:
                    # DEBUG, not INFO (2026-09-10 review, finding 4): this fires on EVERY
                    # balance read -- 353 times in one production session -- and the clamp
                    # is the normal, healthy operation of the ceiling, not an event. The
                    # account itself reports the abnormal case (past the ceiling) once per
                    # state change, in ReadOnlyAccountInterface._report_over_exposure.
                    logger.debug(
                        f"Expert {self.id}: available ${available_balance:,.2f} exceeds the "
                        f"account's remaining stock exposure headroom ${headroom:,.2f} — "
                        f"clamping. The account is at its ceiling (balance x margin_factor), "
                        f"whatever this expert's own virtual books say.")
                    available_balance = headroom

            logger.debug(f"Expert {self.id}: Virtual balance=${virtual_balance}, "
                        f"Used balance=${used_balance}, Available balance=${available_balance}")

            return ExpertBalance(virtual=virtual_balance, used=used_balance,
                                 available=available_balance,
                                 option_used=tuple(option_used.items()))

        except Exception as e:
            if failure is not None:
                failure.append(f"expert {self.id} available balance unreadable "
                               f"({type(e).__name__}: {e})")
            logger.error(f"Error calculating available balance for expert {self.id}: {e}", exc_info=True)
            return None

    def describe_capital_mapping(self, balances: Any = _UNSET
                                 ) -> Optional[Dict[str, Any]]:
        """This sizing decision's raw-equity -> deployable-capital mapping, as a dict.

        The account's ``describe_capital()`` (balance, factor, ceiling, exposure) plus
        this expert's slice of it::

            expert_id, virtual_equity_pct, virtual_balance, used_balance,
            available_balance, equivalent_unlevered_balance

        ``equivalent_unlevered_balance`` IS the account's tradable balance, restated
        under the name the 2026-09-09 review's parity table uses: a live account with
        equity E, margin on and effective factor f behaves exactly like an UNLEVERED
        account funded with E x f, and that equivalence is the whole leverage design.
        Logging it on every live sizing decision is what makes a levered live run
        checkable against the unlevered backtest it is supposed to reproduce.

        NEVER RAISES. A ``ValueError`` from the account (unpublished or non-finite
        broker figure, invalid stored factor -- the loud refusals every reader in the
        margin path makes) becomes an ``"error"`` key alongside whatever was already
        computed, so the caller can log the refusal at ERROR instead of losing the whole
        line. Returns ``None`` only when there is nothing to describe: the expert row or
        its account is gone, which the reads below already log as an error.

        PASS THE ``balances`` THE ORDER WAS SIZED FROM. Both risk managers take one
        ``_available_balance_breakdown()`` (the body of the real
        ``get_available_balance``) and hand that record here, so the mapping explains the
        SAME pass the quantity came from -- not a second one taken microseconds later
        against a moved book. OMITTING it is allowed for other callers and then the
        breakdown is taken here; no RM path may run the pass twice. Passing ``None`` is
        NOT omitting it: ``None`` is what a FAILED pass returns, and a caller reporting
        one gets the "expert balance unavailable" error rather than a silent retry. The
        two cases are told apart by the ``_UNSET`` sentinel, not by ``is None``.

        COST, exactly, on top of the breakdown's own reads (which are unchanged by this
        method): margin OFF, NOTHING -- ``describe_capital()`` reads no snapshot and no
        order store. Margin ON, ONE more ``get_account_snapshot()`` and ONE more working-
        order scan, because ``describe_capital`` measures gross/pending exposure and the
        breakdown's headroom clamp measured its own; the two readings are separate broker
        instants by construction. Sharing them would mean threading the account's
        ``StockExposure`` out through ``get_available_balance``, past the getattr seam
        guard that lets a narrower account be wired at all -- the per-submit round-trip
        count is a tracked follow-up (docs/plans/2026-09-08-margin-trading-design.md),
        and it is not paid for by making this function lie about which instant it read.
        """
        mapping: Dict[str, Any] = {"expert_id": self.id}
        try:
            from ba2_common.core.instance_resolver import get_instance_resolver

            expert_instance = get_instance(ExpertInstance, self.id)
            if not expert_instance:
                logger.error(f"Expert instance {self.id} not found")
                return None
            account = get_instance_resolver().get_account_instance(expert_instance.account_id)
            if not account:
                logger.error(f"Account {expert_instance.account_id} not found for expert {self.id}")
                return None

            # Before the account's own view: if a seam ever wired an account whose id
            # disagrees with the expert's, the reader needs to see WHICH account the
            # figures below were actually read from, so the account's answer wins.
            mapping["account_id"] = expert_instance.account_id
            mapping["virtual_equity_pct"] = expert_instance.virtual_equity_pct
            # getattr, not a bare call, for the same reason as the exposure clamp above:
            # the resolver is a seam, and a host that wires a narrower object must be
            # told the mapping is unavailable rather than crash the sizing pass it is
            # only describing.
            describer = getattr(account, "describe_capital", None)
            if describer is None:
                _add_mapping_error(mapping, (
                    f"account {expert_instance.account_id} ({type(account).__name__}) "
                    f"publishes no capital description"))
            else:
                capital = describer()
                mapping.update(capital)
                mapping["equivalent_unlevered_balance"] = capital["tradable_balance"]

            if balances is _UNSET:
                balances = self._available_balance_breakdown()
            if balances is None:
                # Not three quiet Nones on an otherwise ordinary-looking INFO line: the
                # expert could not say what it may deploy, and the level policy has to
                # see that (log_capital_mapping keys off "error").
                _add_mapping_error(mapping, "expert balance unavailable")
            mapping["virtual_balance"] = None if balances is None else balances.virtual
            mapping["used_balance"] = None if balances is None else balances.used
            mapping["available_balance"] = None if balances is None else balances.available
        except (ValueError, KeyError) as e:
            # The NAMED refusals this diagnostic is allowed to absorb:
            #   * ValueError -- "unknown broker figure / bad margin factor";
            #   * KeyError   -- the instance resolver's "no account registered for this
            #     id" (BacktestInstanceResolver raises it; the live registry can too
            #     after an account is unregistered mid-run).
            # Anything else is a defect and must not be absorbed by a log line's helper
            # -- it propagates to the sizing caller, which is where it belongs.
            #
            # ``{type}: {e}`` and not bare ``str(e)``: KeyError stringifies to the repr
            # of its key, so an unmapped account read as ``error='142'`` -- a number with
            # no sentence around it, in the one line meant to explain a refusal.
            _add_mapping_error(mapping, f"{type(e).__name__}: {e}")
        return mapping

    @staticmethod
    def _get_actual_available_balance(account: AccountInterface,
                                      expert_id: Optional[int] = None) -> Optional[float]:
        """The account's REAL spendable balance, straight from the broker -- not this expert's
        virtual-equity slice. Reads ``get_account_snapshot().buying_power`` first (the adapter's
        REMAINING stock buying power), then ``get_account_info()``'s buying-power-style fields (the
        true "can I actually place this order" figure); different account implementations name it
        differently (Alpaca/backtest: ``buying_power``; IBKR: ``buying_power``; TastyTrade:
        ``equity_buying_power`` or ``cash_balance``), so several known names are tried in order.

        THREE outcomes, told apart on purpose (``_read_actual_buying_power``):

        * a figure -> returned;
        * the broker COULD NOT BE READ -> retried (``_ACTUAL_BP_ATTEMPTS`` tries, the
          ``_ACTUAL_BP_BACKOFFS_S`` pauses, 0.75 s in all because the caller holds the per-account
          submit lock), then ONE ERROR and ``None`` ("no clamp"; the broker's own order check is the
          remaining guard). "Could not be read" means the call raised a network/OS error OR the
          adapter returned its failure value: every live adapter SWALLOWS a failed read and returns
          an EMPTY answer (an all-None ``AccountSnapshot``; ``None`` or ``{}`` for the info), so an
          exception-only retry never fired on a real adapter;
        * the broker ANSWERED and this account publishes no buying power -> NOT retried (asking
          again cannot change an answer), one ERROR saying exactly that, ``None``. No live adapter
          does this (Alpaca, TastyTrade and IBKR all publish one); it is reachable for a third-party
          ``AccountInterface`` only.

        There is NO equity (``get_balance()``) substitute -- equity is not buying power. A backtest
        account's read always carries a figure, so it takes the first attempt and never sleeps.

        EXCEPTION POLICY (enforce mode, the project rule that a broad handler names what it absorbs):
        an ``OSError``-family error (ConnectionError, TimeoutError, ``requests`` errors ...) or an EMPTY
        answer is "could not be read" -> retried -> clamp skipped with the ERROR. Anything else PROPAGATES:
        a programming error, and also an SDK error class escaping a third-party adapter (alpaca-py
        ``APIError``, ``TastytradeError``, httpx errors, ``IBKRError``, ib_async ``RequestError`` are all
        plain ``Exception`` subclasses, NOT OSError). The three live adapters swallow their own SDK errors
        and return empty answers, so none of those reaches this code from them. Where a propagated error
        lands: ``get_available_balance`` -> the broad handler of ``_available_balance_breakdown`` ->
        "cannot size" (None, with its ERROR); ``account_available_equity_detail`` -> ``(None, (reason,))``,
        one refused entry with one ERROR (see there).

        FAILURE MEMORY: a failed read (after its retries) is remembered per ACCOUNT ID for
        ``_ACTUAL_BP_FAILURE_MEMORY_S`` seconds, so the sizing calls that follow in the same outage (one
        per candidate per expert) neither re-read the broker nor sleep: each takes the same outcome at
        once. Every such decision still logs its OWN ERROR (no silent failure), saying it used the
        remembered failure. A successful read clears the memory; a backtest read never fails, so it never
        writes it."""
        label = _bp_label(account, expert_id)
        mandatory = getattr(account, "buying_power_is_mandatory", False) is True
        attempts = MarketExpertInterface._ACTUAL_BP_ATTEMPTS
        account_key = getattr(account, "id", None)
        remembered = MarketExpertInterface._remembered_bp_failure(account_key)
        if remembered is not None:
            age, made_before, detail = remembered
            if mandatory:
                raise ValueError(
                    f"{label} publishes no usable buying power and declares it mandatory "
                    f"(buying_power_is_mandatory) -- the broker could not be read {age:.1f}s ago "
                    f"({made_before} attempts; not re-read within the "
                    f"{MarketExpertInterface._ACTUAL_BP_FAILURE_MEMORY_S:g}s failure window): refusing "
                    f"to size from cash or net liquidation instead")
            logger.error(
                f"{label}: buying power COULD NOT BE READ from the broker (remembered failure from "
                f"{age:.1f}s ago after {made_before} attempts, {detail}; not re-read within the "
                f"{MarketExpertInterface._ACTUAL_BP_FAILURE_MEMORY_S:g}s failure window). The "
                f"available-balance clamp is SKIPPED for this sizing call; the broker's own order check "
                f"is the remaining guard.")
            return None
        outcome = (_BP_UNREADABLE, None, None)
        made = 0
        for attempt in range(1, attempts + 1):
            made = attempt
            outcome = MarketExpertInterface._read_actual_buying_power(account, snapshot_only=mandatory)
            status, figure, error = outcome
            if status != _BP_UNREADABLE:
                break
            if attempt < attempts:
                pause = MarketExpertInterface._ACTUAL_BP_BACKOFFS_S[attempt - 1]
                why = f"{type(error).__name__}: {error}" if error is not None else "empty answer"
                logger.warning(
                    f"{label}: buying power could not be read (attempt {attempt}/{attempts}: {why}); "
                    f"retrying in {pause:.2f}s")
                MarketExpertInterface._ACTUAL_BP_SLEEP(pause)
        status, figure, error = outcome
        if status == _BP_FIGURE:
            MarketExpertInterface._clear_bp_failure(account_key)
            return figure
        if status == _BP_UNREADABLE:
            MarketExpertInterface._remember_bp_failure(
                account_key, made,
                f"last error {type(error).__name__}: {error}" if error is not None
                else "every attempt returned the adapter's empty failure answer")
        if mandatory:
            # An adapter that DECLARES its buying power mandatory (IBKR): no cash / net-liquidation
            # fallback. A missing figure raises, and the caller's own handler turns that into the loud
            # "cannot size" refusal (``None``) -- never a quietly larger number.
            if status == _BP_UNREADABLE:
                what = "the broker could not be read"
            elif error is not None:
                what = f"the broker answered with an unusable figure ({error})"
            else:
                what = "the broker answered without one"
            raise ValueError(
                f"{label} publishes no usable buying power and declares it mandatory "
                f"(buying_power_is_mandatory) -- {what} after {made} attempt(s): refusing to size "
                f"from cash or net liquidation instead")
        if status == _BP_UNREADABLE:
            detail = (f"last error {type(error).__name__}: {error}" if error is not None
                      else "every attempt returned the adapter's empty failure answer")
            logger.error(
                f"{label}: buying power COULD NOT BE READ from the broker after {made} attempts "
                f"({detail}). The available-balance clamp is SKIPPED for this sizing call; the broker's "
                f"own order check is the remaining guard.")
        else:
            logger.error(
                f"{label}: the broker ANSWERED but this account publishes no buying power "
                f"(neither the snapshot nor get_account_info() carries one; asked {made} time(s), not "
                f"retried: the answer cannot change). The available-balance clamp is SKIPPED for this "
                f"sizing call; the broker's own order check is the remaining guard.")
        return None

    #: Total tries (first read included) and the pauses BETWEEN them for the buying-power read. The
    #: caller (``AccountInterface.submit_order`` -> ``_validate_expert_available_balance``) holds the
    #: per-account submit lock, so the total added delay is kept at 0.75 s (<= 1 s).
    _ACTUAL_BP_ATTEMPTS = 3
    _ACTUAL_BP_BACKOFFS_S = (0.25, 0.5)
    _ACTUAL_BP_SLEEP = staticmethod(time.sleep)

    #: How long a failed buying-power read (after its retries) is remembered per account id, so a
    #: burst of sizing calls in one outage costs ONE read cycle, not one per candidate. Five seconds:
    #: longer than a whole sizing pass over a basket, short enough that a recovered broker is read again
    #: within the next scheduling tick.
    _ACTUAL_BP_FAILURE_MEMORY_S = 5.0
    _ACTUAL_BP_CLOCK = staticmethod(time.monotonic)
    _BP_FAILED_READS: Dict[Any, Tuple[float, int, str]] = {}   # account id -> (clock, attempts, detail)
    _BP_FAILED_READS_LOCK = threading.Lock()

    @staticmethod
    def _remembered_bp_failure(account_key: Any) -> Optional[Tuple[float, int, str]]:
        """``(age_s, attempts, detail)`` of an unexpired remembered failure for the account, else None."""
        if account_key is None:
            return None
        with MarketExpertInterface._BP_FAILED_READS_LOCK:
            entry = MarketExpertInterface._BP_FAILED_READS.get(account_key)
            if entry is None:
                return None
            age = MarketExpertInterface._ACTUAL_BP_CLOCK() - entry[0]
            if age >= MarketExpertInterface._ACTUAL_BP_FAILURE_MEMORY_S:
                del MarketExpertInterface._BP_FAILED_READS[account_key]
                return None
            return age, entry[1], entry[2]

    @staticmethod
    def _remember_bp_failure(account_key: Any, attempts: int, detail: str) -> None:
        if account_key is None:
            return
        with MarketExpertInterface._BP_FAILED_READS_LOCK:
            MarketExpertInterface._BP_FAILED_READS[account_key] = (
                MarketExpertInterface._ACTUAL_BP_CLOCK(), attempts, detail)

    @staticmethod
    def _clear_bp_failure(account_key: Any) -> None:
        if account_key is None:
            return
        with MarketExpertInterface._BP_FAILED_READS_LOCK:
            MarketExpertInterface._BP_FAILED_READS.pop(account_key, None)

    @staticmethod
    def _read_actual_buying_power(account: AccountInterface, snapshot_only: bool = False):
        """One attempt at the buying-power figure: ``(status, figure, error)``.

        ``status`` is ``_BP_FIGURE`` (``figure`` set), ``_BP_UNREADABLE`` (a source raised a
        network/OS error or returned the adapter's empty failure answer, and no source gave a figure;
        ``error`` is the last exception, or None for a pure empty answer) or ``_BP_NOT_PUBLISHED``
        (every source ANSWERED and none carries a buying power). ``snapshot_only``: the snapshot is the
        only source (an adapter that declares buying power mandatory).
        """
        label = _bp_label(account, None)
        error: Optional[BaseException] = None
        unusable: Optional[BaseException] = None   # snapshot-only mode: a figure was published but is unusable
        answered = failed = 0
        snapshot_failure_value = False

        snap_fn = getattr(account, "get_account_snapshot", None)
        if callable(snap_fn):
            snap = None
            try:
                snap = snap_fn()
            except Exception as e:
                absorb_if_benign(e)     # OSError family only; anything else is a defect and propagates
                error = e
                failed += 1
            else:
                if _snapshot_is_empty(snap):
                    failed += 1         # the adapter's "I could not read the broker" value
                    # only the real failure VALUE (an all-None AccountSnapshot) licenses skipping the
                    # info probe below; a snapshot-shaped stub is just "no figure here"
                    snapshot_failure_value = isinstance(snap, AccountSnapshot)
                else:
                    answered += 1
                    snap_bp = getattr(snap, "buying_power", None)
                    if snap_bp is not None:
                        try:
                            snap_num = float(snap_bp)
                        except (TypeError, ValueError):
                            snap_num = None
                        if snap_num is not None and math.isfinite(snap_num):
                            return _BP_FIGURE, snap_num, None
                        if snapshot_only:
                            # no fallback exists in this mode: say what is true
                            unusable = ValueError(f"unusable snapshot buying_power {snap_bp!r}")
                        else:
                            logger.warning(
                                f"{label}: unusable snapshot buying_power ({snap_bp!r}); "
                                f"falling back to get_account_info() for the clamp")
        if snapshot_only:
            if answered and not failed:
                return _BP_NOT_PUBLISHED, None, unusable
            return _BP_UNREADABLE, None, error
        if (snapshot_failure_value and failed and not answered and error is None
                and getattr(account, "snapshot_is_derived_from_account_info", False) is True):
            # The snapshot came back EMPTY (no raise) and this adapter builds it from the very read
            # get_account_info() would make again: a second probe repeats the failed call (and its
            # adapter ERROR) for nothing. Only a snapshot that ANSWERED without a figure falls through.
            return _BP_UNREADABLE, None, None

        info = None
        info_fn = getattr(account, "get_account_info", None)
        if not callable(info_fn):
            # An account (a duck-typed double, a third-party adapter) with no info source at all: this
            # source does not exist, which is neither an answer nor a failure -- the snapshot (answered
            # or failed above) decides alone. Same as dev, where the missing method was swallowed.
            pass
        else:
            try:
                info = info_fn()
            except Exception as e:
                absorb_if_benign(e)
                error = e
                failed += 1
            else:
                if info is None or (hasattr(info, "__len__") and len(info) == 0):
                    failed += 1             # None (Alpaca) / {} (TastyTrade, IBKR): a failed read
                else:
                    answered += 1

        def _field(obj: Any, name: str) -> Optional[float]:
            val = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
            if val is None:
                return None
            try:
                num = float(val)
            except (TypeError, ValueError):
                return None
            # 2026-09-09 review, finding 5 follow-up: a non-finite figure fails the clamp
            # OPEN -- ``actual < available`` is False for NaN, so the expert keeps its larger
            # virtual number and the broker's real cap silently stops applying. Unusable, the
            # same as a non-numeric value: say so and fall through to the next candidate name.
            if not math.isfinite(num):
                logger.warning(
                    f"{label}: non-finite {name} ({val!r}) in "
                    f"get_account_info(); ignoring it for the available-balance clamp")
                return None
            return num

        if info is not None:
            for name in ("buying_power", "cash", "cash_balance", "equity_buying_power"):
                val = _field(info, name)
                if val is not None:
                    return _BP_FIGURE, val, None

        # No figure. NOT get_balance(): equity is not spendable power and substituting it hid a
        # missing figure behind a plausible number. A source that failed makes the whole read
        # "could not be read" (retry); only an all-answered, figure-less read is "not published".
        if failed or not answered:
            return _BP_UNREADABLE, None, error
        return _BP_NOT_PUBLISHED, None, None

    def has_sufficient_equity_for_trading(self) -> tuple[bool, str]:
        """
        Check if expert has sufficient available equity to create new positions.
        
        Uses the minimum_equity_threshold_percent setting from account settings.
        Default threshold is 5% if not configured.
        
        Returns:
            tuple[bool, str]: (has_sufficient_equity, reason_if_not)
                - has_sufficient_equity: True if available balance >= threshold, False otherwise
                - reason_if_not: String explaining why equity is insufficient (empty if sufficient)
        """
        try:
            # Get available balance
            available_balance = self.get_available_balance()
            if available_balance is None:
                return False, "Could not calculate available balance"
            
            # Get virtual balance
            virtual_balance = self.get_virtual_balance()
            if virtual_balance is None:
                return False, "Could not calculate virtual balance"
            
            # Get threshold from account settings (default to 5%)
            from ba2_common.core.instance_resolver import get_instance_resolver
            from ba2_common.core.db import get_instance
            from ba2_common.core.models import ExpertInstance
            
            expert_instance = get_instance(ExpertInstance, self.id)
            if not expert_instance:
                return False, f"Expert instance {self.id} not found"
            
            account = get_instance_resolver().get_account_instance(expert_instance.account_id)
            if not account:
                return False, f"Account {expert_instance.account_id} not found"
            
            # Get threshold from account settings (default: 5%)
            threshold_percent = account.settings.get("minimum_equity_threshold_percent")
            if threshold_percent is None:
                threshold_percent = 5.0
            min_balance_threshold = virtual_balance * (threshold_percent / 100.0)
            
            # Check if available balance meets threshold
            if available_balance < min_balance_threshold:
                available_pct = (available_balance / virtual_balance) * 100.0 if virtual_balance > 0 else 0.0
                reason = (f"Available balance ${available_balance:.2f} ({available_pct:.1f}%) "
                         f"below {threshold_percent}% threshold ${min_balance_threshold:.2f}. "
                         f"Close existing positions or increase virtual equity percentage.")
                return False, reason
            
            # Sufficient equity available
            return True, ""
            
        except Exception as e:
            logger.error(f"Error checking equity sufficiency for expert {self.id}: {e}", exc_info=True)
            return False, f"Error checking equity: {str(e)}"
    
    def _calculate_used_balance(self, account: AccountInterface,
                                 exclude_transaction_id: Optional[int] = None,
                                 loss_adjusted: bool = True,
                                 failure: Optional[List[str]] = None,
                                 option_used_out: Optional[Dict[int, float]] = None
                                 ) -> Optional[float]:
        """
        Calculate the used balance from all open transactions for this expert. Uses bulk price fetching.

        Args:
            account: The account instance to get current prices
            exclude_transaction_id: Optional transaction ID to exclude from the calculation,
                e.g. the WAITING transaction created for the order currently being validated.
            option_used_out: Optional dict filled with ``{transaction id: its used charge}`` for
                every OPTION transaction counted (stage-2 E1b). Recording only: the returned
                total is computed exactly as without it.

        Returns:
            Optional[float]: The total used balance, None if error occurred
        """
        try:
            # Get all open transactions for this expert (dual-path: the in-memory store in a
            # backtest, SQLite in live — same rows either way).
            transactions = capital_transactions(self.id)
            if exclude_transaction_id is not None:
                transactions = [t for t in transactions if t.id != exclude_transaction_id]
            return used_balance_for_transactions(account, transactions,
                                                 loss_adjusted=loss_adjusted,
                                                 option_used_out=option_used_out)
        except CapitalUnmeasurable as e:
            # Named IN THE CALL RESULT (``failure``, the caller's own list), never on this cached
            # expert instance: the refusal that follows says which row to repair.
            if failure is not None:
                failure.extend(e.names)
            logger.error(f"Expert {self.id}: capital commitment unreadable: {e}")
            return None
        except Exception as e:
            if failure is not None:
                failure.append(f"expert {self.id} used balance unreadable "
                               f"({type(e).__name__}: {e})")
            logger.error(f"Error calculating used balance for expert {self.id}: {e}", exc_info=True)
            return None

    @staticmethod
    def _used_balance_option_price(account, transaction) -> Optional[float]:
        """Current premium for an option transaction's used-balance mark: long positions at
        bid, short at ask, last as fallback -- same convention as
        TradeConditions._get_option_pnl_via_transaction. Resolves the contract symbol from the
        transaction's entry order (transaction.symbol is the UNDERLYING ticker for options, not
        quotable as a contract). A multi-leg parent (no single contract_symbol, e.g. a spread)
        has no single quote to mark against -- returns None, and the caller falls back to
        open_price (no P&L adjustment for that transaction's used-balance contribution; a
        documented simplification, not a silent wrong number)."""
        if not hasattr(account, "get_option_quote"):
            return None
        try:
            from ba2_common.core.trade_store import orders_where
            entries = orders_where(transaction_id=transaction.id, depends_on_order=None)
        except Exception as e:
            logger.debug(f"_used_balance_option_price: entry order lookup failed for "
                         f"transaction {transaction.id}: {e}")
            return None
        contract_symbol = next((o.contract_symbol for o in entries if o.contract_symbol), None)
        if not contract_symbol:
            return None
        try:
            quote = account.get_option_quote(contract_symbol)
        except Exception as e:
            logger.debug(f"_used_balance_option_price: quote lookup failed for "
                         f"{contract_symbol}: {e}")
            return None
        if quote is None:
            return None
        if transaction.side == OrderDirection.BUY:
            return quote.bid if quote.bid is not None else quote.last
        return quote.ask if quote.ask is not None else quote.last

    def has_sufficient_balance_for_entry(self) -> bool:
        """
        Check if the expert has sufficient available balance to enter new market positions.
        
        Uses the min_available_balance_pct setting to determine if available balance
        meets the minimum threshold for new position entry.
        
        Returns:
            bool: True if sufficient balance available, False otherwise
        """
        try:
            # Get the minimum balance threshold from settings with built-in default
            min_balance_pct = self.settings.get('min_available_balance_pct')
            if min_balance_pct is None:
                # Get default from built-in settings if not set
                default_value = self.__class__._builtin_settings.get('min_available_balance_pct', {}).get('default', 10.0)
                min_balance_pct = default_value
                logger.debug(f"Expert {self.id} using default min_available_balance_pct: {min_balance_pct}%")
            
            # Get virtual and available balances using direct methods
            virtual_balance = self.get_virtual_balance()
            available_balance = self.get_available_balance()
            
            if virtual_balance is None or available_balance is None:
                logger.warning(f"Could not get balance information for expert {self.id}")
                return False
            
            # Calculate available balance percentage
            if virtual_balance <= 0:
                logger.warning(f"Expert {self.id} has zero or negative virtual balance")
                return False
            
            available_balance_pct = (available_balance / virtual_balance) * 100.0
            
            # Check if available balance meets minimum threshold
            has_sufficient = available_balance_pct >= min_balance_pct
            
            logger.debug(f"Expert {self.id} balance check: Available={available_balance:.2f} "
                        f"({available_balance_pct:.1f}%), Virtual={virtual_balance:.2f}, "
                        f"Threshold={min_balance_pct:.1f}%, Sufficient={has_sufficient}")
            
            return has_sufficient
            
        except Exception as e:
            logger.error(f"Error checking balance for expert {self.id}: {e}", exc_info=True)
            return False

    def should_skip_analysis_for_symbol(self, symbol: str) -> tuple[bool, str]:
        """
        Check if analysis should be skipped for a symbol based on price and balance constraints.
        
        This function performs three checks:
        1. If symbol price is higher than available balance, skip analysis
        2. If available balance is below minimum_equity_threshold_percent of virtual balance, skip
           (configurable per account, default 5%)
        3. If available balance is below min_available_balance_pct of virtual balance, skip
           (configurable per expert, default 10%)
        
        Note: For expert-recommended instruments (dynamic symbols like "EXPERT"), 
        price checks are bypassed since these don't have real market prices.
        
        Args:
            symbol (str): The instrument symbol to check
            
        Returns:
            tuple[bool, str]: (should_skip, reason)
                - should_skip: True if analysis should be skipped, False if it should proceed
                - reason: String explaining why analysis should be skipped (empty if should not skip)
        """
        try:
            # Get account instance
            from ba2_common.core.instance_resolver import get_instance_resolver
            from ba2_common.core.db import get_instance
            from ba2_common.core.models import ExpertInstance
            
            expert_instance = get_instance(ExpertInstance, self.id)
            if not expert_instance:
                logger.error(f"Expert instance {self.id} not found")
                return True, "Expert instance not found"
            
            account = get_instance_resolver().get_account_instance(expert_instance.account_id)
            if not account:
                logger.error(f"Account {expert_instance.account_id} not found for expert {self.id}")
                return True, "Account not found"
            
            # Get current symbol price
            current_price = account.get_instrument_current_price(symbol)
            
            # For expert-recommended instruments (dynamic symbols), bypass price check
            # These don't have real market prices, so we use 0
            if current_price is None:
                # Check if this is an expert-recommended instrument (typically uppercase like "EXPERT", "MULTI", etc.)
                # or starts with non-standard prefixes
                if symbol.isupper() and len(symbol) > 4:
                    logger.info(f"Using price=0 for expert-recommended instrument: {symbol}")
                    current_price = 0  # Use 0 for expert instruments, bypass price validation
                else:
                    logger.warning(f"Could not get current price for {symbol}, skipping analysis")
                    return True, f"Could not get current price for {symbol}"
            
            # Get available balance for this expert
            available_balance = self.get_available_balance()
            if available_balance is None:
                logger.warning(f"Could not get available balance for expert {self.id}")
                return True, "Could not get available balance"
            
            # Skip balance checks for expert-recommended instruments (price = 0)
            if current_price == 0:
                logger.debug(f"Skipping balance validation for expert-recommended instrument: {symbol}")
                return False, ""
            
            # Check 1: If symbol price is higher than available balance, skip
            if current_price > available_balance:
                logger.info(f"Skipping analysis for {symbol}: price ${current_price:.2f} > available balance ${available_balance:.2f}")
                return True, f"Symbol price ${current_price:.2f} exceeds available balance ${available_balance:.2f}"
            
            # Check 2: If available balance is below threshold percentage of virtual balance, skip
            has_sufficient, reason = self.has_sufficient_equity_for_trading()
            if not has_sufficient:
                logger.info(f"Skipping analysis for {symbol}: {reason}")
                return True, reason

            # Check 3: If available balance is below expert min_available_balance_pct, skip
            if not self.has_sufficient_balance_for_entry():
                virtual_balance = self.get_virtual_balance()
                min_pct = self.settings.get('min_available_balance_pct')
                if min_pct is None:
                    min_pct = self.__class__._builtin_settings.get('min_available_balance_pct', {}).get('default', 10.0)
                reason = (f"Available balance ${available_balance:.2f} below "
                         f"expert min {min_pct}% of virtual balance ${virtual_balance:.2f}")
                logger.info(f"Skipping analysis for {symbol}: {reason}")
                return True, reason
            
            # All checks passed - analysis should proceed
            logger.debug(f"Analysis checks passed for {symbol}: price=${current_price:.2f}, "
                        f"available=${available_balance:.2f}")
            return False, ""
            
        except Exception as e:
            logger.error(f"Error checking if analysis should be skipped for {symbol}: {e}", exc_info=True)
            return True, f"Error during analysis check: {str(e)}"

    def get_recommended_instruments(self) -> Optional[List[str]]:
        """
        Get expert-recommended instruments for analysis.
        This method is only called if the expert's can_recommend_instruments property is True
        and instrument_selection_method is set to "expert".
        
        Returns:
            Optional[List[str]]: List of recommended instrument symbols, or None if not supported
        """
        return None

    @abstractmethod
    def run_analysis(self, symbol: str, market_analysis: MarketAnalysis) -> None:
        """
        Run analysis for a specific symbol and market analysis instance.
        This method should update the market_analysis object with results.
        
        Args:
            symbol (str): The instrument symbol to analyze.
            market_analysis (MarketAnalysis): The market analysis instance to update with results.
        """
        pass

    @classmethod
    def get_expert_actions(cls) -> List[Dict[str, Any]]:
        """
        Get list of expert-specific actions that can be performed.
        
        Actions will be displayed in a separate tab in the expert settings UI.
        Each action should have:
        - name: Unique identifier for the action
        - label: Display name shown to user
        - description: What the action does
        - icon: Optional icon name (NiceGUI icon)
        - callback: Method name to call (must exist on expert instance)
        
        Returns:
            List[Dict[str, Any]]: List of action dictionaries. Empty list if no actions.
        
        Example:
            return [
                {
                    "name": "clear_memory",
                    "label": "Clear Memory",
                    "description": "Delete stored memory collections for this expert",
                    "icon": "delete",
                    "callback": "clear_memory_action"
                }
            ]
        """
        return []


def log_capital_mapping(expert: "MarketExpertInterface", log,
                        balances: Any = _UNSET
                        ) -> Optional[Dict[str, Any]]:
    """Log ``expert.describe_capital_mapping()`` at the level the mapping deserves.

    ONE function, two callers (the classic risk manager and the Smart RM toolkit), so
    the two live sizing paths can never explain their capital differently -- the same
    rule the sizing-budget resolver follows. ``log`` is the CALLER's logger, so the line
    lands under the module an operator is already reading, and so a test can pin the
    level by patching that module's logger.

    ``balances``: the ``_available_balance_breakdown()`` the caller SIZED FROM. Both risk
    managers take exactly one and pass it here, so the explanation and the quantity come
    from one pass over one book. Passing ``None`` (a pass that FAILED) is a real answer
    and is forwarded as one -- the mapping then carries "expert balance unavailable" and
    this function logs at ERROR; only OMITTING the argument lets the mapping take its own
    pass. Same ``_UNSET`` sentinel as ``describe_capital_mapping``.

    Levels: ERROR when the mapping carries an ``"error"`` (a broker figure was
    unknown -- the sizing decision that follows is being made on refused inputs, which
    must never be quiet) OR when it carries no ``effective_factor`` at all; INFO when
    leverage is actually in play (``effective_factor != 1.0``), because then the order
    quantities do NOT correspond to the account's own equity and an operator needs the
    mapping to read them; DEBUG otherwise -- margin off is every backtest, where this
    line would otherwise be emitted once per sizing pass for the whole run and say
    nothing new.

    Returns the mapping (or None when there was nothing to describe) so a caller may
    also record it. It does not raise for the mapping's own known refusals -- an
    unpublished or non-finite broker figure arrives as that ``"error"`` entry -- but a
    DEFECT (an object that is not an expert at all) propagates on purpose: a diagnostic
    that swallowed it would leave the sizing path below running on a lie. Callers keep it
    OUT of any handler that turns an exception into a quantity of zero.
    """
    mapping = expert.describe_capital_mapping(balances)
    if mapping is None:
        return None
    line = f"Capital mapping: {format_capital_mapping(mapping)}"
    # The shape is NOT guaranteed: the account is reached through a getattr-guarded seam,
    # so a host may wire something that publishes no description, and then there is no
    # factor to judge the line by. A missing factor is therefore the ERROR branch and
    # never a KeyError -- a diagnostic that crashes on its own payload explains nothing.
    if "error" in mapping or "effective_factor" not in mapping:
        log.error(line)
    elif mapping["effective_factor"] != 1.0:
        log.info(line)
    else:
        log.debug(line)
    return mapping


@runtime_checkable
class BacktestInterface(Protocol):
    """Structural protocol for anything that can be backtested via analyze_as_of.

    Every refactored MarketExpertInterface subclass satisfies this protocol because
    MarketExpertInterface defines analyze_as_of. The backtest engine type-hints on
    this protocol so it never imports a concrete expert.
    """
    def analyze_as_of(self, as_of: datetime, context: BacktestContext) -> Recommendation: ...

