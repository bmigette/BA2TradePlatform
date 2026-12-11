"""Wash-trade markers carried on a ``TradingOrder``.

WHY A MARKER AT ALL. ``AccountInterface.submit_order`` reacts to a wash-trade blocker in
one of two ways (see ``docs/WASHTRADE-LOCK.md``): it either holds the order back as
``WASHTRADE_LOCKED``, which is visible in the order's own status, or it submits the order
as a COMPLEX order on the broker's documented exemption — and that second branch leaves
NO trace. When the broker then cancels the order anyway (measured 2026-09-22, see the
dated section of that document), all the database keeps is a CANCELED order with zero
fill, indistinguishable from any other cancellation. The rejection is then undiagnosable
and, worse, unclassifiable by the give-up path that has to clean up after it.

So the submit branch stamps what it did, and the give-up path stamps what the broker
answered. Both live in ``TradingOrder.data`` (a JSON column) under their own keys, so
nothing else that reads ``data`` is disturbed.

The marker helpers are pure: they mutate the passed object and never touch the database.
The caller persists (``update_instance``), which keeps this module usable from the backtest,
from tests, and from either side of the package boundary.

The module also holds the wash-trade RETRY (``retry_locked_order``, bottom of the file): the
one body the live ``TradeManager`` and the backtest engine both run for a locked order. It
does persist (through ``ba2_common.core.db``, which routes to the backtest's in-memory store).
"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

# ``TradingOrder.data`` keys. Stable strings: they are written to the live database and
# an operator greps the logs for them.
WASHTRADE_COMPLEX_SUBMIT_KEY = "washtrade_complex_submit"
WASHTRADE_REJECTED_KEY = "washtrade_rejected"


def _with_data(order, key: str, value: Dict[str, Any]) -> None:
    """Set ``order.data[key] = value`` by REBINDING ``data`` to a new dict.

    A JSON column mutated in place is not seen as dirty by SQLAlchemy unless the column
    is declared mutable, so an in-place ``order.data[key] = ...`` would be silently
    dropped on flush. Rebinding is what makes the write actually persist.
    """
    existing = getattr(order, "data", None)
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged[key] = value
    order.data = merged


def stamp_complex_submit(order, blocker) -> None:
    """Record that ``order`` went to the broker as a COMPLEX order because ``blocker``
    was working against it — i.e. it took the wash-trade exemption instead of locking.

    Idempotent in effect: a re-submission simply overwrites the stamp with the newer
    attempt, which is the one whose outcome matters.
    """
    _with_data(order, WASHTRADE_COMPLEX_SUBMIT_KEY, {
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "blocker_order_id": getattr(blocker, "id", None),
        "blocker_order_type": _enum_value(getattr(blocker, "order_type", None)),
        "blocker_status": _enum_value(getattr(blocker, "status", None)),
    })


def went_out_as_contended_complex(order) -> bool:
    """Did ``order`` take the complex-order exemption against a wash-trade blocker?"""
    data = getattr(order, "data", None)
    return isinstance(data, dict) and WASHTRADE_COMPLEX_SUBMIT_KEY in data


def complex_submit_record(order) -> Optional[Dict[str, Any]]:
    """The stamp written by :func:`stamp_complex_submit`, or None."""
    data = getattr(order, "data", None)
    if not isinstance(data, dict):
        return None
    record = data.get(WASHTRADE_COMPLEX_SUBMIT_KEY)
    return record if isinstance(record, dict) else None


def stamp_rejection(order, final_status) -> Dict[str, Any]:
    """Record that the broker killed a contended COMPLEX order without filling it —
    the wash-trade rejection the exemption was supposed to prevent.

    Returns the record it wrote, so the caller can name the blocker in its own log line.
    """
    submitted = complex_submit_record(order) or {}
    record = {
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "final_status": _enum_value(final_status),
        "blocker_order_id": submitted.get("blocker_order_id"),
        "blocker_order_type": submitted.get("blocker_order_type"),
        "submitted_at": submitted.get("submitted_at"),
    }
    _with_data(order, WASHTRADE_REJECTED_KEY, record)
    return record


def was_rejected_as_washtrade(order) -> bool:
    """Has :func:`stamp_rejection` already run on this order?"""
    data = getattr(order, "data", None)
    return isinstance(data, dict) and WASHTRADE_REJECTED_KEY in data


def _enum_value(value):
    """``OrderStatus.CANCELED`` -> ``"canceled"``; anything else unchanged (JSON-safe)."""
    return getattr(value, "value", value)


# ---------------------------------------------------------------------------
# The wash-trade RETRY: one locked order, one rule, two callers.
#
# Moved from ``TradeManager._check_all_washtrade_locked_orders`` (live) so the backtest's
# per-bar retry runs the SAME body (see docs/WASHTRADE-LOCK.md). Live behaviour is unchanged:
# the log texts, the thresholds and the order of the checks are the ones TradeManager had,
# word for word; the repo-root wash-trade tests are the guard.
# ---------------------------------------------------------------------------

#: Wash-trade lock lifetime. A lock is a WAIT, and a wait that outlives its signal is a
#: deadlock: an entry blocked by a protective stop on an open position can never clear on its
#: own, because that stop stays working at the broker for the life of the position. Measured
#: 2026-08-05: 13 entries stuck this way, the oldest for 9 days. Past the max age the order is
#: cancelled rather than retried forever -- a market entry signal a day stale is not one that
#: should still fill.
WASHTRADE_LOCK_MAX_AGE_HOURS = 24.0
#: Below the max age but past this, a still-blocked order logs at WARNING instead of DEBUG. The
#: 2026-08-05 deadlock went unnoticed for 9 days precisely because it only logged at DEBUG.
WASHTRADE_LOCK_WARN_AGE_HOURS = 1.0

#: ``retry_locked_order`` outcomes.
RETRY_STILL_LOCKED = "still_locked"
RETRY_RESUBMITTED = "resubmitted"
RETRY_EXPIRED = "expired"


def washtrade_expiry_reason(blocker, age_hours: float) -> str:
    """The reason a lock past ``WASHTRADE_LOCK_MAX_AGE_HOURS`` is given up with (live text, verbatim)."""
    return (
        f"locked {age_hours:.1f}h (limit {WASHTRADE_LOCK_MAX_AGE_HOURS}h) behind "
        f"opposite-side order {blocker.id} ({blocker.order_type.value}, still working); "
        f"the entry signal is stale and this blocker may never clear"
    )


def is_closing_order(order, log=None) -> bool:
    """Does this order REDUCE a position? One answer, every re-submit path.

    ``is_closing_order`` is what tells ``AccountInterface`` to skip the budget checks
    that only make sense for spending capital -- the expert's available balance and
    the account's stock-exposure ceiling. Getting it wrong on a REDUCTION is not a
    missed optimisation: a fully invested expert (or, with margin on, an account past
    ``balance x margin_factor``, whose headroom is negative) refuses every quantity,
    so the order that would have de-risked the book is the one that cannot be placed.

    Two derivations used to live inline and disagreed:
      * the wash-trade retry read only the transaction, so a transaction-LESS close
        (``portfolio_allocation_service._sell_untracked_symbol``) came back False;
      * the dependent-order path read only ``MARKET`` + ``'closing' in comment``,
        which does not match ``TransactionHelper``'s "Partial close order (triggered
        by TP/SL cancel)" -- a trim that shrinks a position was validated as an open.

    This is the union; both ``'close'`` and ``'closing'`` must be checked:

      1. the order has a transaction whose side is OPPOSITE to its own -> closing.
         ``Transaction.side`` is the direction the POSITION points, the same field
         ``_validate_account_exposure`` and ``_pending_stock_entry_notional`` read;
         a same-side order adds exposure regardless of its comment;
      2. else a MARKET order whose comment says ``close`` or ``closing`` (the platform's own close
         paths write it) -> closing;
      3. else not closing. An order that opens is the default, because mislabelling
         an OPEN as a close would skip the risk checks entirely.

    A transaction-less closing MARKET order still passes the account exposure gate
    without this: the gate reads the broker's position book for such orders. This
    flag is what keeps the EXPERT's available-balance check off it as well.

    Moved verbatim from ``TradeManager._is_closing_order`` (which now delegates here). ``log``
    is the caller's logger (TradeManager passes its own, so live log lines land where they
    always did); None = ``ba2_common``'s.
    """
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    from ba2_common.core.types import OrderType
    if log is None:
        from ba2_common.logger import logger as log

    comment = (order.comment or '').lower()
    if order.transaction_id:
        txn = get_instance(Transaction, order.transaction_id)
        if txn and txn.side != order.side:
            log.debug(
                f"Order {order.id} ({order.symbol} {order.side}) is CLOSING: "
                f"transaction {txn.id} side {txn.side} is the opposite side.")
            return True
        if txn:
            return False  # A comment cannot override a known exposure increase.
    if order.order_type == OrderType.MARKET and ('close' in comment or 'closing' in comment):
        log.debug(
            f"Order {order.id} ({order.symbol} {order.side}) is CLOSING: MARKET order "
            f"whose comment says close ({order.comment!r}).")
        return True
    log.debug(
        f"Order {order.id} ({order.symbol} {order.side}) is NOT closing: no "
        f"opposite-side transaction and no close comment on a MARKET order.")
    return False


def retry_locked_order(account, order, *, age_hours, expire, log) -> str:
    """ONE wash-trade-locked order: re-submit it when the symbol is clear, expire it past the
    max age while still blocked, else leave it locked. Returns a ``RETRY_*`` outcome.

    THE shared body of the live ``TradeManager._check_all_washtrade_locked_orders`` loop and the
    backtest's per-bar retry: one rule, two callers.

    ``age_hours`` is the lock's age -- wall-clock live, the simulated clock in a backtest; None =
    unknown, which is never expired (a missing timestamp must not cancel a fresh order nor
    disable the expiry silently by reading as 0). It may also be a zero-argument callable, which
    is evaluated only when the order is still blocked (live passes one, so the age is read at
    exactly the moment it always was). ``expire(order, blocker, age_hours)`` is the caller's
    give-up (live: ``TradeManager._expire_washtrade_locked_order``). ``log`` is the caller's
    logger. Exceptions propagate: the caller owns the per-order error handling.
    """
    from ba2_common.core.db import update_instance
    from ba2_common.core.trade_cycle import entry_submit_stop
    from ba2_common.core.types import OrderStatus, OrderType

    order_id = order.id
    # Same parent exclusion as submit_order: a dependent leg's own parent is a
    # genuine bracket pair, not a wash-trade blocker — without this a protective leg
    # could sit locked behind the very entry it protects.
    blocker = account._find_opposing_working_order(
        order.symbol, order.side,
        exclude_order_id=getattr(order, 'depends_on_order', None),
    )
    if blocker is not None:
        if callable(age_hours):
            age_hours = age_hours()
        if age_hours is not None and age_hours >= WASHTRADE_LOCK_MAX_AGE_HOURS:
            expire(order, blocker, age_hours)
            return RETRY_EXPIRED
        msg = (
            f"Order {order_id} ({order.symbol} {order.side.value}) still locked "
            f"after {age_hours:.1f}h: opposite-side order {blocker.id} "
            f"({blocker.order_type.value}) working at broker"
            if age_hours is not None else
            f"Order {order_id} ({order.symbol} {order.side.value}) still locked: "
            f"opposite-side order {blocker.id} working at broker"
        )
        if age_hours is not None and age_hours >= WASHTRADE_LOCK_WARN_AGE_HOURS:
            log.warning(msg)
        else:
            log.debug(msg)
        return RETRY_STILL_LOCKED

    is_closing = is_closing_order(order, log=log)

    log.info(
        f"Symbol {order.symbol} clear — re-submitting WASHTRADE_LOCKED order {order_id} "
        f"(is_closing_order={is_closing})"
    )
    order.status = OrderStatus.PENDING
    update_instance(order)
    # Re-thread the safeguard SL: the ORIGINAL submit early-returned at the washtrade
    # lock BEFORE the TP/SL bracket block ran, so no protective leg exists yet. For a
    # MARKET entry, order.stop_price carries the risk manager's safeguard SL (see
    # _risk_atr_quantity) — pass it as sl_price so the WAITING_TRIGGER protective leg
    # is created now, exactly like the first submit would have. Restricted to MARKET
    # non-closing primaries: on stop/stop-limit types stop_price is the entry TRIGGER,
    # not a protective stop, and closing orders need no bracket.
    sl_price = None
    if (order.order_type == OrderType.MARKET and not is_closing
            and not order.depends_on_order):
        sl_price = entry_submit_stop(order, order.stop_price or None)
    account.submit_order(order, sl_price=sl_price, is_closing_order=is_closing)
    return RETRY_RESUBMITTED
