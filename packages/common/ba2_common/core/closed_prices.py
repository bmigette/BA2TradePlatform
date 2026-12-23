"""What a CLOSED transaction really made, from its fills: the one rule every closing door uses.

THE STORED ROW. ``Transaction`` has one ``open_price``, one ``close_price`` and one ``quantity``,
and every reader computes ``(close - open) x quantity x multiplier`` (negated for SELL). For that
to be the money made, a closed row must hold:

  * equity and single-contract options: the quantity-weighted average price of the entry fills,
    that of the exit fills, and the WHOLE quantity traded. The open row's ``quantity`` is what is
    LEFT (or, after ``_recalculate_transaction_quantity``, what was ordered), so a close seen while
    part-filled used to keep only the last remainder;
  * multi-leg options: the NET premium per structure IN THE TRANSACTION'S OWN DIRECTION. For BUY,
    ``open_price`` is the debit paid and ``close_price`` the credit received; for SELL,
    ``open_price`` is the credit received and ``close_price`` the debit paid. Both are positive in
    the ordinary case. The broker's own signs (+ debit / - credit) stay on the ORDER rows, and on
    the transaction while it is OPEN, where decision code reads them.

Nothing is invented: a fill without a price, fills that do not balance, or a contract that was
assigned / exercised (its value moved to a share transaction) yields ``None`` and the reason.
"""
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional, Tuple

from ba2_common.core.stock_splits import fills_today, is_split_row
from ba2_common.core.types import AssetClass, OrderDirection, OrderOpenType, OrderStatus
from ba2_common.logger import logger

_EPS = 0.0001                # the flat test of ``refresh_transactions``

NO_FILLS = "no filled entry and exit"
NOT_FLAT = "the fills do not balance"
UNPRICED = "a fill has no recorded price"
DELIVERED = "a contract was assigned or exercised"
MIXED = "option and share fills on one transaction"


@dataclass(frozen=True)
class ClosedFills:
    open_price: float
    close_price: float
    quantity: float
    side: OrderDirection
    multiplier: float

    @property
    def pnl(self) -> float:
        sign = 1.0 if self.side == OrderDirection.BUY else -1.0
        return sign * (self.close_price - self.open_price) * self.quantity * self.multiplier


def filled_quantity(order: Any) -> float:
    """Shares / contracts this order traded, by the refresh's own rule (a cancelled partial counts)."""
    if order.filled_qty is not None and order.filled_qty > 0:
        return float(order.filled_qty)
    return float(order.quantity) if order.status in OrderStatus.get_executed_statuses() else 0.0


def _average(fills: List[Tuple[float, float]]) -> float:
    """Quantity-weighted average of ``(quantity, price)``; one single price comes back unrounded."""
    if len({price for _, price in fills}) == 1:
        return fills[0][1]
    return sum(q * p for q, p in fills) / sum(q for q, _ in fills)


def _is_reconciliation(order: Any) -> bool:
    """A hand-made quantity correction: shares moved at a price nobody measured, by design."""
    data = order.data if isinstance(order.data, dict) else {}
    return order.open_type == OrderOpenType.EXTERNAL and "quantity_reconciliation" in data


def _delivered(order: Any) -> bool:
    data = order.data if isinstance(order.data, dict) else {}
    return (data.get("exit_record") or {}).get("trigger") in ("assigned", "exercised")


def _two_sided(transaction: Any, rows: List[Any], zero_is_a_price: bool, multiplier: float,
               extra_exit: Optional[Tuple[float, float]]):
    entry: List[Tuple[float, float]] = []
    exit_: List[Tuple[float, float]] = []
    entered = exited = 0.0
    for order, side, qty, price in fills_today(rows, filled_quantity):     # a split in between: all on today's shares
        is_entry = side == transaction.side
        if is_entry:
            entered += qty
        else:
            exited += qty
        if price is None or (price == 0 and not zero_is_a_price):
            if _is_reconciliation(order) or is_split_row(order):
                continue
            return None, UNPRICED
        (entry if is_entry else exit_).append((qty, float(price)))
    if extra_exit is not None:
        exited += extra_exit[0]
        exit_.append((float(extra_exit[0]), float(extra_exit[1])))
    if not entry or not exit_:
        return None, NO_FILLS
    if abs(entered - exited) >= _EPS:
        return None, NOT_FLAT
    quantity = min(sum(q for q, _ in entry), sum(q for q, _ in exit_))
    return ClosedFills(_average(entry), _average(exit_), quantity, transaction.side, multiplier), None


def _structure(transaction: Any, rows: List[Any], parents: List[Any], multiplier: float):
    """A multi-leg structure: cash per structure at entry, and everything after it as the close
    (closing combo, single-leg closes, expiries at 0, rolls)."""
    from ba2_common.core.utils import every_option_contract_is_flat, option_contract_net

    parent_ids = {p.id for p in parents}
    legs = {p.id: [o for o in rows if o.parent_order_id == p.id] for p in parents}
    roots = [o for o in rows if o.parent_order_id not in parent_ids]

    def cash(root) -> Optional[float]:
        """Cash received (+) / paid (-) per contract-share, x contracts."""
        def signed(order):
            return (1.0 if order.side == OrderDirection.SELL else -1.0) * filled_quantity(order) * order.open_price
        if root.id not in parent_ids:
            return None if root.open_price is None else signed(root)
        kids = legs[root.id]
        if kids and all(k.open_price is not None for k in kids):
            return sum(signed(k) for k in kids)
        if root.open_price is None:
            return None
        # The parent's net: Alpaca signs it (+ debit / - credit); an unsigned credit is a SELL.
        net = float(root.open_price)
        return filled_quantity(root) * (abs(net) if root.side == OrderDirection.SELL else -net)

    entries = [o for o in roots if o.side == transaction.side]
    if not entries:
        return None, NO_FILLS
    entry = min(entries, key=lambda o: (o.id is None, o.id or 0))
    if not any(o is not entry for o in roots):
        return None, NO_FILLS
    contracts = option_contract_net(rows)
    if contracts:
        flat = every_option_contract_is_flat(contracts)
    else:                                    # no leg rows at all: the parents' own counts
        flat = abs(sum(filled_quantity(o) * (1 if o.side == transaction.side else -1) for o in roots)) < _EPS
    if not flat:
        return None, NOT_FLAT
    amounts = [cash(o) for o in roots]
    if any(a is None for a in amounts):
        return None, UNPRICED
    structures = filled_quantity(entry)
    opened = cash(entry) / structures
    rest = sum(amounts) / structures - opened
    sign = -1.0 if transaction.side == OrderDirection.BUY else 1.0
    return ClosedFills(round(sign * opened, 6), round(-sign * rest, 6), structures,
                       transaction.side, multiplier), None


def closed_fills(transaction: Any, orders: Iterable[Any],
                 extra_exit: Optional[Tuple[float, float]] = None):
    """``(ClosedFills, None)`` or ``(None, reason)`` for a transaction that is (being) closed.

    ``extra_exit``: ``(quantity, price)`` of an exit that has no order row (shares sold directly at
    the broker). Pure: reads the rows, writes nothing."""
    rows = [o for o in orders if filled_quantity(o) > 0]
    options = [o for o in rows if o.asset_class == AssetClass.OPTION]
    if not rows:
        return None, NO_FILLS
    if not options:
        return _two_sided(transaction, rows, False, 1.0, extra_exit)
    if len(options) != len(rows):
        return None, MIXED
    if any(_delivered(o) for o in rows):
        return None, DELIVERED
    multiplier = transaction.multiplier or next((o.multiplier for o in rows if o.multiplier), None)
    if not multiplier:
        return None, "the contract multiplier is not recorded"
    parents = [o for o in rows if not o.contract_symbol and o.parent_order_id is None]
    if parents:
        return _structure(transaction, rows, parents, float(multiplier))
    if len({o.contract_symbol for o in rows}) > 1:
        return None, "several contracts without a multi-leg order"
    return _two_sided(transaction, rows, True, float(multiplier), None)


def book_closed_fills(transaction: Any, orders: Iterable[Any],
                      extra_exit: Optional[Tuple[float, float]] = None) -> bool:
    """Write the fills' prices and quantity onto a transaction that is being closed (not persisted).

    True when written. When they cannot be measured, an equity or single-contract row keeps what the
    caller stored; a MULTI-LEG row gets ``close_price = None`` (result unknown), because the only
    thing the caller could have stored is one leg's price."""
    orders = list(orders)
    fills, reason = closed_fills(transaction, orders, extra_exit)
    if fills is not None:
        transaction.open_price = fills.open_price
        transaction.close_price = fills.close_price
        transaction.quantity = fills.quantity
        return True
    multi_leg = any(o.asset_class == AssetClass.OPTION and not o.contract_symbol
                    and o.parent_order_id is None for o in orders)
    if multi_leg:
        transaction.close_price = None
    log = logger.info if reason in (DELIVERED, NO_FILLS) else logger.warning
    log(f"Transaction {transaction.id} ({transaction.symbol}): its result cannot be measured from "
        f"its fills ({reason}); " + ("close price left unknown" if multi_leg
                                     else f"close price stays {transaction.close_price}"))
    return False
