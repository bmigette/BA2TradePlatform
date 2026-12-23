"""Is an open position's stored stop / take-profit from before a stock split? Then nothing may be sold or placed on it.

WHY. ``split_day`` puts a position on the new shares once the broker confirms the split. Until then, and for whatever it cannot
settle, the stored levels may be from before it: after an 8-for-1 split a stop at 633 lies far above a market at 90, and every sweep
that compares the two would sell.

``hold_reason`` answers for the refresh sweeps of ``TradeManager``. It does not rescale anything. A hold ends when ``split_day``
settles the split, or when the owner checks the position and saves the TP/SL again, which dates the levels
(``ba2_common.core.protective_legs.date_stated_levels``).

WHAT COUNTS. The split calendar of ``allocator_split_basis`` lists one after the day the oldest of the two levels was set; or the
broker's share count AND average entry price moved by the same ratio against the open transactions (all lots of the symbol
together), which a trade cannot do. An ordinary breach costs no request: the stored calendar answers.

CALENDAR UNREADABLE, and the price is split-like far through a level: a real crash looks the same and must not wait for FMP. The
broker decides. Its average price unchanged = no split (a split always moves it). Both figures moved by one ratio = a split.
Neither readable, or the average moved alone: held for ``UNDECIDED_MARKET_TIME`` at most, then acted on with an ERROR.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from sqlmodel import select

from ..logger import logger
from . import allocator_split_basis as split_basis
from .db import get_db
from .models import TradingOrder, Transaction
from .types import AssetClass, OrderDirection, TransactionStatus

#: A listed ratio nearer to 1 than this (a stock dividend) never holds anything: ``split_day`` applies it when the broker books it.
SMALL_RATIO = math.log(split_basis.MIN_TELLABLE_RATIO)
#: Smallest move of the broker's two figures that is a split, and how well they must agree (log).
_MOVED = math.log(1.2)
_AGREE = 0.05
#: How long nothing is done, in regular-session time, while neither FMP nor the broker can say whether there was a split.
UNDECIDED_MARKET_TIME = timedelta(hours=1)
#: Not asked for this long (market time) = the price came back; the next time is a new question.
_UNDECIDED_FORGET = timedelta(minutes=30)
#: (account id, transaction id) -> (since when undecided, when last asked). Lost at a restart: the hour starts again.
_UNDECIDED_SINCE: Dict[Tuple[int, int], Tuple[datetime, datetime]] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _market_time(since: datetime, now: datetime) -> timedelta:
    """Regular-session time between the two moments (wall time when the exchange calendar cannot be read)."""
    from ba2_common.core import market_calendar
    try:
        sessions = market_calendar.nyse_regular_sessions(split_basis.trading_day(since), split_basis.trading_day(now))
    except market_calendar.MarketCalendarUnavailable:
        return now - since
    return sum((max(timedelta(0), min(now, close) - max(since, opened)) for opened, close in sessions), timedelta(0))


def keep_calendars_fresh(symbols: Iterable[str]) -> None:
    """At most one background request per symbol and day; never raises."""
    try:
        split_basis.refresh_calendar(sorted(set(symbols)))
    except Exception as e:  # noqa: BLE001 -- the answer is then read when it is needed
        logger.error(f"The split calendars of the open positions could not be queued: {e}", exc_info=True)


def open_lots(account_id: int, symbol: str) -> List[Transaction]:
    """The account's open (OPENED or CLOSING) equity transactions in ``symbol``, detached."""
    with get_db() as session:
        rows = session.exec(select(Transaction).join(TradingOrder).where(
            TradingOrder.account_id == account_id, Transaction.symbol == symbol,
            Transaction.status.in_([TransactionStatus.OPENED, TransactionStatus.CLOSING])).distinct()).all()
        rows = [t for t in rows if t.asset_class != AssetClass.OPTION and t.multiplier in (None, 1)]
        for t in rows:
            session.expunge(t)
    return rows


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _log_ratio(a, b) -> Optional[float]:
    return math.log(a / b) if a and b and a > 0 and b > 0 else None


def hold_reason(account, txn: Transaction, *, price: Optional[float],
                positions: Callable[[], Optional[list]]) -> Optional[str]:
    """Why the stored levels of ``txn`` may not be acted on, or None. ``positions``: the broker's book (None = unreadable)."""
    from ba2_common.core.protective_legs import exit_levels_set_at
    from . import split_day
    now = _now()
    symbol, today = txn.symbol, split_basis.trading_day(now)
    entered = _utc(txn.open_date or txn.created_at)
    set_at = exit_levels_set_at(txn)
    dates = [_utc(datetime.fromisoformat(set_at[side])) if side in set_at else entered
             for side, level in (("sl", txn.stop_loss), ("tp", txn.take_profit)) if level]
    basis = min(dates, default=entered)
    basis_day = split_basis.trading_day(basis)
    if basis_day < today:                                        # levels stated since then are on today's shares
        if split_day.on_old_shares(account.id, symbol, price, now=now):
            return None                                          # listed, but the live price shows there was none
        question = split_day.open_question(account.id, symbol, now=now)
        if question:
            return question

    lots = [t for t in open_lots(account.id, symbol) if t.side == txn.side]
    shares = {t.id: abs(t.get_current_open_qty()) for t in lots}
    ledger = sum(shares.values())
    priced = [t for t in lots if t.open_price and shares[t.id]]
    cost = (sum(t.open_price * shares[t.id] for t in priced) / sum(shares[t.id] for t in priced)) if priced else None
    try:
        book = positions()
    except Exception as e:  # noqa: BLE001 -- the calendar still answers
        logger.warning(f"Split check of {symbol}: the broker's positions could not be read: {e}")
        book = None
    held = avg = None
    for p in book or []:
        if p.symbol == symbol and p.qty:
            held, avg = abs(float(p.qty)), (float(p.avg_entry_price) if p.avg_entry_price else None)
    shares_moved, price_moved = _log_ratio(held, ledger), _log_ratio(cost, avg)

    long = txn.side == OrderDirection.BUY
    far = math.log(split_basis.SUSPICIOUS_RATIO)
    through_stop, through_target = _log_ratio(txn.stop_loss, price), _log_ratio(price, txn.take_profit)
    suspicious = any(x is not None and x >= far for x in (
        through_stop if long or through_stop is None else -through_stop,
        through_target if long or through_target is None else -through_target,
        None if shares_moved is None else abs(shares_moved), None if price_moved is None else abs(price_moved)))

    calendar = split_basis.read_calendar(symbol, basis_day, today, suspicious=suspicious)
    if calendar is None and not suspicious:                      # never looked up: once, before the first sale
        calendar = split_basis.read_calendar(symbol, basis_day, today, suspicious=True)
    settled = split_day.answered(account.id, symbol) if calendar else []
    listed = [(d, r) for d, r in calendar or [] if basis_day < d <= today and not (r and r > 0 and abs(math.log(r)) < SMALL_RATIO)
              and d not in settled]
    levels = f"stop {txn.stop_loss:g}" if txn.stop_loss else f"take-profit {txn.take_profit:g}"
    advice = (f"The stored {levels} (set {basis_day}) may be from before it, so nothing is sold or placed on it. Check the "
              f"position, then open its TP/SL dialog in the app, enter the prices that fit today's share price and save")
    if listed:
        last = max(d for d, _ in listed)
        factor = math.prod(r for _, r in listed) if all(r and r > 0 for _, r in listed) else None
        if (factor and held is not None and abs(held - ledger) < 1.0 and split_basis.old_enough(last, now)
                and split_basis.never_applied(factor=factor, price_before=cost, prices_now=[avg])):
            logger.info(f"{symbol}: the split listed for {last} (x{factor:g}) did not happen at the broker")
        else:
            named = ", ".join(f"{d} ({'ratio unknown' if not r else f'x{r:g}'})" for d, r in listed)
            return f"a stock split of {symbol} is listed for {named}. {advice}"
    if (basis <= entered and shares_moved is not None and price_moved is not None and abs(shares_moved) >= _MOVED
            and abs(shares_moved - price_moved) < _AGREE):
        return (f"the broker holds {held:g} {symbol} at {avg:g} where the open transactions say {ledger:g} at {cost:g}: a change "
                f"that did not come from a trade, as after a stock split. {advice}")
    undecided = (account.id, txn.id)
    if calendar is not None or not suspicious:
        _UNDECIDED_SINCE.pop(undecided, None)
        return None
    says_no_split = price_moved if price_moved is not None else shares_moved
    if says_no_split is not None and abs(says_no_split) < _MOVED:
        _UNDECIDED_SINCE.pop(undecided, None)
        logger.warning(f"{symbol} transaction {txn.id}: the split calendar could not be read, but the broker's figures did not "
                       f"move ({held:g} shares at {avg}): no split, its levels stand")
        return None
    since, asked = _UNDECIDED_SINCE.get(undecided, (now, now))
    if _market_time(asked, now) > _UNDECIDED_FORGET:
        since = now
    _UNDECIDED_SINCE[undecided] = (since, now)
    if _market_time(since, now) >= UNDECIDED_MARKET_TIME:
        logger.error(f"{symbol} transaction {txn.id}: for {UNDECIDED_MARKET_TIME} of market time neither the split calendar nor "
                     f"the broker could say whether there was a stock split; its stored {levels} is acted on (price {price})")
        return None
    return (f"{symbol} moved as after a stock split (price {price}, {levels}); the split calendar could not be read and the broker's "
            f"position does not settle it. Held for one hour of market time at most. {advice}")
