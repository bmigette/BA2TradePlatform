"""Orders and stored prices of a position whose symbol split: the one reader of what the live split handling writes.

THE FILLS STAY FACTS. A split changes neither the price nor the quantity an order row records. The live app
(``ba2_trade_platform.core.split_day``, the only writer) adds two things in one commit:

* ``order.data["split_factor"]`` on every fill from before the split: new shares per old share (8.0 for 8-for-1, 0.1 for
  1-for-10), multiplied again by a later split. ``price / factor`` and ``quantity x factor`` are the fill on today's share basis;
* one row that no broker order stands behind (``EXTERNAL``, FILLED, no price) with ``order.data["stock_split"]``: the shares the
  split added, or removed. Every sum over the orders of a transaction so gives the shares held, without knowing about splits.
  ``fraction`` / ``fraction_price`` on it: the part of a share the broker paid out in cash (reverse split).

The backtest never writes either (its prices are split-adjusted over the whole history), so every function is an identity there.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Callable, Iterable, List, NamedTuple, Optional

from ba2_common.core.types import OrderDirection, OrderOpenType

SPLIT_FACTOR_KEY = "split_factor"
SPLIT_ROW_KEY = "stock_split"
#: ``Transaction.meta_data``: until this moment (ISO, the open of the split's first session) a stop the broker calls "through the
#: market" is NOT re-sent as a market order. The broker may still compare it with a price from before the split.
NO_MARKET_EXIT_BEFORE_KEY = "no_market_exit_before"


class SplitFill(NamedTuple):
    order: Any
    side: OrderDirection
    quantity: float
    price: Optional[float]


def split_factor(order: Any) -> float:
    data = order.data if isinstance(getattr(order, "data", None), dict) else None
    if not data or SPLIT_FACTOR_KEY not in data:
        return 1.0
    return float(data[SPLIT_FACTOR_KEY])


def price_today(order: Any, price: Optional[float]) -> Optional[float]:
    """A price recorded on ``order`` (fill, limit) on today's share basis. None and 0 come back as they are."""
    factor = split_factor(order)
    return price if factor == 1.0 or not price else price / factor


def fill_price(order: Any) -> Optional[float]:
    return price_today(order, order.open_price)


def is_split_row(order: Any) -> bool:
    data = getattr(order, "data", None)
    return isinstance(data, dict) and SPLIT_ROW_KEY in data


def fills_today(orders: Iterable[Any], filled_quantity) -> List[SplitFill]:
    """The real fills among ``orders`` on today's share basis. ``filled_quantity(order)``: the caller's own rule for what
    counts as filled (0 / None = nothing). The split's own row is not a fill; the fraction paid out in cash is one."""
    out = []
    for order in orders:
        if is_split_row(order):
            split = order.data[SPLIT_ROW_KEY]
            if split["fraction"]:
                factor = split_factor(order)
                out.append(SplitFill(order, OrderDirection[split["exit_side"]], split["fraction"] * factor,
                                     None if split["fraction_price"] is None else split["fraction_price"] / factor))
            continue
        quantity = filled_quantity(order)
        if quantity:
            out.append(SplitFill(order, order.side, float(quantity) * split_factor(order), fill_price(order)))
    return out


def rescale_meta(meta: Optional[dict], ratio: float) -> Optional[dict]:
    """``Transaction.meta_data`` with every price a rule reads back divided by ``ratio`` (a new dict)."""
    from ba2_common.core.position_sizing import MAX_LOSS_STOP_KEY
    from ba2_common.core.tpsl_fill_rebase import ANCHOR_KEY
    if not isinstance(meta, dict):
        return meta
    out = dict(meta)
    if out.get(ANCHOR_KEY):
        out[ANCHOR_KEY] = {level: price / ratio for level, price in out[ANCHOR_KEY].items()}
    if out.get(MAX_LOSS_STOP_KEY):
        out[MAX_LOSS_STOP_KEY] = out[MAX_LOSS_STOP_KEY] / ratio
    conditions = out.get("TradeConditionsData")
    if conditions and conditions.get("current_target_price"):
        out["TradeConditionsData"] = {**conditions, "current_target_price": round(conditions["current_target_price"] / ratio, 4)}
    return out


def market_exit_barred(transaction: Any, now: datetime) -> bool:
    meta = getattr(transaction, "meta_data", None)
    until = meta.get(NO_MARKET_EXIT_BEFORE_KEY) if isinstance(meta, dict) else None
    return until is not None and now < datetime.fromisoformat(until)


# ------------------------------------------------------------------------------------------------------------------
# a split nobody has settled yet (live only)
# ------------------------------------------------------------------------------------------------------------------

#: Set by the live app (``core.seam_wiring``), never by a backtest: with both None every function below is "no" at once.
_LIVE = {"question": None, "refusal": None}
_OWNER: ContextVar[bool] = ContextVar("ba2_owner_order", default=False)


def set_live_split_state(*, question: Optional[Callable], refusal: Optional[Callable]) -> None:
    """``question(account_id, symbol)``: why the share count and prices stored for a symbol cannot be trusted right now, or None.
    ``refusal(account_id, order)``: why an order may not go to the broker for that reason, or None."""
    _LIVE.update(question=question, refusal=refusal)


def split_questions(account_id: int, symbols: Iterable[str]) -> dict:
    """``{symbol: why}`` for those of ``symbols`` with an open question."""
    ask = _LIVE["question"]
    if ask is None:
        return {}
    answers = {symbol: ask(account_id, symbol) for symbol in symbols}
    return {symbol: why for symbol, why in answers.items() if why}


def order_refusal(account_id: int, order: Any) -> Optional[str]:
    refuse = _LIVE["refusal"]
    return None if refuse is None else refuse(account_id, order)


@contextmanager
def owner_action():
    """What is ordered inside was typed in by the owner: it is marked MANUAL and goes out even while a split is undecided."""
    token = _OWNER.set(True)
    try:
        yield
    finally:
        _OWNER.reset(token)


def is_owner_action() -> bool:
    return _OWNER.get()


def placed_by() -> OrderOpenType:
    return OrderOpenType.MANUAL if _OWNER.get() else OrderOpenType.AUTOMATIC
