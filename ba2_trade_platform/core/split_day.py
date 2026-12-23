"""A stock split of an open expert position: detect, confirm, rescale once, place the exits again.

Plan, timeline and the list of rescaled fields: ``docs/plans/2026-12-22-live-split-handling.md``. ``run(account)`` is called by every
account refresh, after the orders are read and BEFORE the transactions are recomputed (a stop that fired at the old price would
otherwise close the position with the rest of its shares unaccounted for), and by a small job around the open. Without a listed
split of a held symbol it costs one query and a dictionary look-up.

CONFIRMED means: the calendar lists it AND the broker's share count or average price moved by that ratio. Nothing is rescaled before.
What the fills look like afterwards: ``ba2_common.core.stock_splits``. Allocator positions have no transaction and their own code
(``allocator_split_basis``); here their shares are only "shares the app's transactions do not know".
"""
from __future__ import annotations

import math
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from functools import lru_cache
from typing import Dict, List, Optional, Sequence, Tuple

from sqlmodel import select

from ba2_common.core.db import _db_write_lock
from ba2_common.core.protective_legs import EXIT_LEVELS_SET_AT_KEY, exit_cancelled_by_owner, exit_levels_set_at
from ba2_common.core.stock_splits import (NO_MARKET_EXIT_BEFORE_KEY, SPLIT_FACTOR_KEY, SPLIT_ROW_KEY, fill_price, is_split_row,
                                          is_owner_action, rescale_meta, split_factor)
from ba2_common.core.TransactionHelper import TransactionHelper

from ..logger import logger
from . import allocator_split_basis as split_basis
from .db import get_db, get_instance, log_activity, update_instance
from .models import AccountDefinition, ExpertRecommendation, TradingOrder, Transaction
from .position_split_models import (APPLIED, DONE, HELD, NOT_TAKEN, PULLED, RESCALED, RESTORED, UNDECIDED, WATCHING, PositionSplit)
from .types import (ActivityLogSeverity, ActivityLogType, AssetClass, OrderDirection, OrderOpenType, OrderStatus, OrderType,
                    TransactionStatus)

#: Splits this many days back are still caught up with (app off, broker late); as far ahead the broker's figures are noted.
LOOK_BACK_DAYS = 10
WATCH_AHEAD_DAYS = 7
#: Unconfirmed this long before the open: the old exits are cancelled. From the second one on, a price that shows no split puts
#: them back.
PULL_BEFORE_OPEN = timedelta(minutes=30)
RESTORE_BEFORE_OPEN = timedelta(minutes=10)
#: A smaller ratio cannot be told from an ordinary price move: the old exits stay unless the broker confirms.
_TELLABLE = math.log(split_basis.MIN_TELLABLE_RATIO)
_EPS = 1e-6
#: An exit the broker refuses is tried again at the next passes this often, then every ``_ALARM_EVERY``.
FAST_ATTEMPTS = 3
#: An exit staged behind a cancel for longer than this counts as missing.
_STAGED_TOO_LONG = timedelta(minutes=5)
RECOMMENDATION_DAYS = 30
_LOCK_SECONDS = 2.0
_REC_TARGETS = ("target_low", "target_high", "target_consensus", "target_median")

#: What the broker's own figures say.
APPLICABLE, BOOKED, NOT_BOOKED, UNREADABLE = "applicable", "booked", "not booked", "unreadable"
#: What the market price says.
SPLIT, NONE, UNKNOWN = "split", "none", "unknown"
#: ``Clock.phase``, in order.
BEFORE, EVE, MORNING, OPENING, RESTORING, SESSION, LATER, LIMIT = (
    "before", "eve", "morning", "opening", "restoring", "session", "later", "limit")
#: Actions.
APPLY, HOLD, HOLD_OUT, WAIT, PULL, STAY_OUT, RESTORE, DROP = (
    "apply", "hold", "hold out", "wait", "pull", "stay out", "restore", "drop")

_ENDED = OrderStatus.get_terminal_statuses()
_EXECUTED = OrderStatus.get_executed_statuses()
_UNSENT = OrderStatus.get_unsent_statuses()
#: A position without its exit during the session is said again after this long.
_ALARM_EVERY = timedelta(minutes=15)
#: (account id, symbol, kind) -> when it was said
_SAID: Dict[Tuple, datetime] = {}
#: (account id, symbol, split day) -> the first price seen from 04:00 New York of its first session on
_FIRST_LOOK: Dict[Tuple[int, str, str], float] = {}
#: the same key -> when an exit was last sent
_TRIED: Dict[Tuple[int, str, str], datetime] = {}
#: the engine whose database is known to have the table
_TABLE_IN: Dict[str, object] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------------------------------------------------------
# reading
# ------------------------------------------------------------------------------------------------------------------

@dataclass
class Lot:
    """One transaction and its orders, detached."""
    txn: Transaction
    orders: List[TradingOrder]

    @property
    def sign(self) -> int:
        return 1 if self.txn.side == OrderDirection.BUY else -1


@lru_cache(maxsize=256)
def first_session(day: date) -> date:
    """The split day: the first session on or after the listed date (a listing may name a weekend or a holiday). What was placed or
    stated before it is on the old shares."""
    from ba2_common.core.market_calendar import is_regular_session, next_regular_session
    return day if is_regular_session(day) else next_regular_session(day)


@dataclass
class Clock:
    day: date               # the listed day
    now: datetime
    eve: datetime           # close of the last session before it
    dawn: datetime          # 04:00 New York of its first session: from then on a price can show it
    opens: datetime
    session: date

    @classmethod
    def of(cls, day: date, now: datetime) -> "Clock":
        from ba2_common.core.market_calendar import nyse_regular_sessions
        session = first_session(day)
        eve = nyse_regular_sessions(session - timedelta(days=12), session - timedelta(days=1))[-1][1]
        dawn = datetime(session.year, session.month, session.day, 4, tzinfo=split_basis._NEW_YORK).astimezone(timezone.utc)
        return cls(day, now, eve, dawn, nyse_regular_sessions(session, session)[0][0], session)

    @property
    def phase(self) -> str:
        if self.now < self.eve:
            return BEFORE
        if split_basis.old_enough(self.day, self.now):
            return LIMIT
        for until, phase in ((_midnight(self.session), EVE), (self.opens - PULL_BEFORE_OPEN, MORNING),
                             (self.opens - RESTORE_BEFORE_OPEN, OPENING), (self.opens, RESTORING)):
            if self.now < until:
                return phase
        return SESSION if split_basis.trading_day(self.now) == self.session else LATER


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=split_basis._NEW_YORK).astimezone(timezone.utc)


def _day_of(moment: Optional[datetime]) -> Optional[date]:
    return None if moment is None else split_basis.trading_day(_utc(moment))


def _placed_before(order: TradingOrder, day: date) -> bool:
    return order.created_at is None or _day_of(order.created_at) < first_session(day)


def _session_hours(now: datetime) -> Optional[Tuple[datetime, datetime]]:
    """Open and close of today's session, None on a day without one."""
    from ba2_common.core.market_calendar import nyse_regular_sessions
    today = split_basis.trading_day(now)
    return next(iter(nyse_regular_sessions(today, today)), None)


def _symbols(account_id: int) -> List[str]:
    with get_db() as session:
        rows = session.exec(select(Transaction.symbol).join(TradingOrder).where(
            TradingOrder.account_id == account_id, Transaction.asset_class != AssetClass.OPTION,
            Transaction.status.in_([TransactionStatus.OPENED, TransactionStatus.CLOSING, TransactionStatus.WAITING])).distinct()).all()
    return sorted(s for s in rows if s)


def lots_of(account_id: int, symbol: str) -> List[Lot]:
    """The account's equity transactions in ``symbol`` that are open or waiting for their entry."""
    with get_db() as session:
        txns = session.exec(select(Transaction).join(TradingOrder).where(
            TradingOrder.account_id == account_id, Transaction.symbol == symbol, Transaction.status.in_(
                [TransactionStatus.OPENED, TransactionStatus.CLOSING, TransactionStatus.WAITING])).distinct()).all()
        return [load_lot(session, t) for t in txns if t.asset_class != AssetClass.OPTION and t.multiplier in (None, 1)]


def load_lot(session, txn: Transaction) -> Lot:
    orders = session.exec(select(TradingOrder).where(TradingOrder.transaction_id == txn.id).order_by(TradingOrder.id)).all()
    for row in (txn, *orders):
        session.expunge(row)
    return Lot(txn, [o for o in orders if o.asset_class != AssetClass.OPTION])


def _table() -> None:
    """The app builds the table at startup; a process that runs the live passes on a database of its own (the backtest's parity and
    replay harnesses) gets it here, once per database."""
    from ba2_common.core.db import get_engine
    engine = get_engine()
    if _TABLE_IN.get("engine") is not engine:
        PositionSplit.__table__.create(engine, checkfirst=True)
        _TABLE_IN["engine"] = engine


def rows_of(account_id: int, symbol: Optional[str] = None) -> List[PositionSplit]:
    _table()
    with get_db() as session:
        query = select(PositionSplit).where(PositionSplit.account_id == account_id)
        rows = session.exec(query if symbol is None else query.where(PositionSplit.symbol == symbol)).all()
        for row in rows:
            session.expunge(row)
    return rows


def _listed(symbols: Sequence[str], today: date) -> Dict[str, Dict[date, Optional[float]]]:
    """The market-wide calendar, plus the dates only the per-symbol calendars know (their ratio is read once a day)."""
    from ..services import split_announcements, split_calendar_store
    first, last = today - timedelta(days=LOOK_BACK_DAYS), today + timedelta(days=WATCH_AHEAD_DAYS)
    out = {s: {d: r for d, r in days.items() if first <= d <= last} for s, days in split_announcements.events(symbols).items()}
    for symbol, days in split_calendar_store.split_inputs(symbols).splits.items():
        for day in days:
            if first <= day <= last and day not in out.get(symbol, {}):
                ratio = None
                if day <= today:
                    known = split_basis.read_calendar(symbol, day - timedelta(days=1), today, suspicious=False) or []
                    ratio = next((r for d, r in known if d == day), None)
                out.setdefault(symbol, {})[day] = ratio
    return {s: days for s, days in out.items() if days}


def filled(order: TradingOrder) -> float:
    """What ``Transaction.get_current_open_qty`` counts of ``order``."""
    if order.filled_qty and order.filled_qty > 0 and (order.status in _EXECUTED or order.status in _ENDED):
        return float(order.filled_qty)
    return 0.0


def net(lot: Lot) -> float:
    """Shares held, positive in the position's own direction."""
    return lot.sign * sum(filled(o) if o.side == OrderDirection.BUY else -filled(o) for o in lot.orders)


def split_row(lot: Lot, day: date) -> Optional[TradingOrder]:
    return next((o for o in lot.orders if is_split_row(o) and o.data[SPLIT_ROW_KEY]["day"] == day.isoformat()), None)


def straddles(lot: Lot, day: date) -> bool:
    opened = _day_of(lot.txn.open_date or lot.txn.created_at)
    return opened is not None and opened < first_session(day)


def _alive(order: TradingOrder) -> bool:
    """Working at the broker (a cancel on its way included)."""
    return bool(order.broker_order_id) and order.status not in _ENDED and order.status != OrderStatus.FILLED


# ------------------------------------------------------------------------------------------------------------------
# messages
# ------------------------------------------------------------------------------------------------------------------

def _say(account_id: int, symbol: str, kind: str, message: str, *, now: datetime, bad: bool = True, data: Optional[dict] = None,
         expert_id: Optional[int] = None, every: Optional[timedelta] = None) -> None:
    """ERROR (or INFO) and an activity entry; a repeated ``bad`` one once per New York day, or once in ``every``."""
    if bad:
        last = _SAID.get((account_id, symbol, kind))
        if last is not None and (split_basis.trading_day(last) == split_basis.trading_day(now) if every is None
                                 else now - last < every):
            logger.debug(f"[Account {account_id}] {message}")
            return
        _SAID[(account_id, symbol, kind)] = now
        logger.error(f"[Account {account_id}] {message}")
    else:
        logger.info(f"[Account {account_id}] {message}")
    try:
        log_activity(ActivityLogSeverity.FAILURE if bad else ActivityLogSeverity.SUCCESS, ActivityLogType.TP_SL_ADJUSTED, message,
                     data={"symbol": symbol, "reason": f"split-{kind}", **(data or {})}, source_account_id=account_id,
                     source_expert_id=expert_id)
    except Exception as e:  # noqa: BLE001 -- the log line above already said it
        logger.error(f"Could not record the split activity of {symbol}: {e}")


def ratio_text(ratio: float) -> str:
    return f"{ratio:g}-for-1" if ratio >= 1 else f"1-for-{1 / ratio:g}"


# ------------------------------------------------------------------------------------------------------------------
# confirmation (pure)
# ------------------------------------------------------------------------------------------------------------------

@dataclass
class LotPlan:
    before: float                     # shares at the split
    after_trades: float               # traded since, on the new shares
    before_ids: List[int]             # the fills from before it
    fraction: float = 0.0             # paid out in cash

    def held(self, ratio: float) -> float:
        return self.before * ratio + self.after_trades - self.fraction


@dataclass
class Verdict:
    state: str                        # "CONFIRMED" | "NOT_YET" | "REFUSED"
    why: str
    lots: Dict[int, LotPlan] = field(default_factory=dict)
    unknown: float = 0.0              # shares the app's transactions do not hold


def _log(a, b) -> Optional[float]:
    return math.log(a / b) if a and b and a > 0 and b > 0 else None


def _matches(held: float, expected: float) -> bool:
    """Equal, or short of it by the fraction a broker pays out in cash."""
    return math.floor(expected + _EPS) - _EPS <= held <= expected + _EPS


def _rest_of(quantity: float) -> float:
    """The fractional part, 0 for a whole number of shares."""
    rest = (quantity + _EPS) % 1.0 - _EPS
    return rest if rest > _EPS else 0.0


def clean_ratio(shares: Optional[float], cost: Optional[float], held: float, avg: Optional[float]) -> Optional[float]:
    """The ratio of a split read from the broker's own figures before and after it: the average price moved by a clean one (8, 3/2,
    1/10) of at least 1.2 and the share count followed, so the cost of the position did not change. None: anything else."""
    by_cost = _log(cost, avg)
    if by_cost is None or not shares or held * shares <= 0 or abs(by_cost) < _TELLABLE - _EPS:
        return None
    size = math.exp(abs(by_cost))
    near = Fraction(size).limit_denominator(4)
    if abs(math.log(size / near)) >= 0.002:
        return None
    ratio = float(near) if by_cost > 0 else float(1 / near)
    return ratio if _matches(abs(held), abs(shares) * ratio) else None


def _cost(lots: Sequence[Lot]) -> Optional[float]:
    """The average entry price of ``lots`` by the app's own rows."""
    priced = [(lot.txn.open_price, max(net(lot), _EPS)) for lot in lots if lot.txn.open_price]
    return sum(price * shares for price, shares in priced) / sum(shares for _, shares in priced) if priced else None


def plan_lots(lots: Sequence[Lot], day: date, known_before: Optional[Sequence[int]], late_by_price=None
              ) -> Tuple[Dict[int, LotPlan], bool]:
    """Which fills are from before the split. The second value: some were placed before it and filled nobody noted when."""
    plans, doubtful = {}, False
    for lot in lots:
        first = next((o for o in lot.orders if filled(o) and o.side == lot.txn.side), None)
        plan = LotPlan(0.0, 0.0, [])
        for o in lot.orders:
            if not filled(o):
                continue
            signed = filled(o) if o.side == lot.txn.side else -filled(o)
            if not _placed_before(o, day):
                late = True
            elif is_split_row(o) or o is first or (known_before is not None and o.id in known_before):
                late = False
            else:
                doubtful = True
                late = late_by_price is not None and late_by_price(o)
            if late:
                plan.after_trades += signed
            else:
                plan.before += signed
                plan.before_ids.append(o.id)
        plans[lot.txn.id] = plan
    return plans, doubtful


def judge(lots: Sequence[Lot], *, day: date, ratio: float, held: float, avg: Optional[float], price: Optional[float],
          shares_before: Optional[float], avg_before: Optional[float], fills_before: Optional[Sequence[int]],
          shown: Optional[bool] = None) -> Verdict:
    """Did the broker book this split, and what does it make of each lot? ``held`` / ``shares_before`` are signed. ``shown``: the
    market price jumped by the ratio (``price_says``). The average price moved by the ratio, or the share count did AND the
    market price agrees: shares bought by hand can double a count too."""
    lots = [lot for lot in lots if lot.txn.status != TransactionStatus.WAITING]
    straddling = [lot for lot in lots if straddles(lot, day)]
    old = [lot for lot in straddling if split_row(lot, day) is None]
    step = math.log(ratio)
    mixed = len({lot.sign for lot in lots}) > 1
    moved = _log(_cost(old) if avg_before is None and not mixed else avg_before, avg)
    price_ok = moved is not None and abs(step) > 0.01 and abs(moved - step) < min(0.05, abs(step) / 3)
    if mixed:
        return Verdict("REFUSED" if price_ok else "NOT_YET", "the app holds it both long and short")
    sign = old[0].sign
    held = held * sign
    rest = sum(net(lot) for lot in lots if lot not in old)

    def by_price(order) -> bool:
        paid = _log(fill_price(order), price)
        return paid is not None and abs(paid) < abs(paid - step)
    variants = [plan_lots(old, day, fills_before)[0]]
    unclear = plan_lots(old, day, fills_before)[1]
    if unclear and price:
        priced = plan_lots(old, day, fills_before, by_price)[0]
        if priced != variants[0]:
            variants.append(priced)
    noted = shares_before if len(old) == len(straddling) else None      # some are done already: compare the app's own

    fits = []                         # (plans, what the app's lots make, the count shows it, the broker holds enough)
    for plans in variants:
        traded = rest + sum(p.after_trades for p in plans.values())
        ours = traded + sum(p.before for p in plans.values()) * ratio
        base = sum(p.before for p in plans.values()) if noted is None else noted * sign
        count_ok = _matches(held, base * ratio + traded) and abs(held - base - traded) > _EPS
        fits.append((plans, ours, count_ok, held > ours or _matches(held, ours)))
    confirmed = [f for f in fits if (price_ok or (f[2] and shown)) and f[3]]
    if not confirmed:
        if price_ok or (shown and any(f[2] for f in fits)):
            return Verdict("REFUSED", f"the broker holds {held:g} shares, fewer than the app's positions make after the split "
                                      f"({fits[0][1]:g})")
        return Verdict("NOT_YET", f"the broker shows {held:g} shares at {avg if avg is None else format(avg, 'g')}")
    plans, ours, count_ok, _enough = min(confirmed, key=lambda f: (not f[2], max(0.0, held - f[1])))
    unknown = held - ours
    if unknown > 0.01 and len(variants) > 1 and not (count_ok and noted is not None):
        return Verdict("REFUSED", f"the broker holds {held:g} shares, the app's positions make {ours:g}, and it is not clear which of "
                                  f"their sales came after the split")
    short = -unknown
    if short > _EPS:                  # cash for a fraction: from the positions with a fractional rest, the largest first
        for plan in sorted(plans.values(), key=lambda p: -_rest_of(p.held(ratio))):
            plan.fraction = min(short, _rest_of(plan.held(ratio)))
            short -= plan.fraction
        if short > _EPS:
            return Verdict("REFUSED", f"{short:g} shares are missing at the broker")
    for plan in plans.values():
        if plan.before > _EPS and plan.held(ratio) < -_EPS:
            return Verdict("REFUSED", "a position would end up oversold")
        if plan.before > _EPS and not plan.after_trades and plan.held(ratio) <= _EPS:
            return Verdict("REFUSED", "the broker paid a whole position out in cash")
    return Verdict("CONFIRMED", "the broker's " + ("share count" if count_ok else "average price") + " moved by the ratio",
                   plans, max(0.0, unknown))


# ------------------------------------------------------------------------------------------------------------------
# the rescale: one commit
# ------------------------------------------------------------------------------------------------------------------

def _level(price: Optional[float], ratio: float) -> Optional[float]:
    return None if price is None else round(price / ratio, 4)


def _rescale_recommendations(session, symbol: str, day: date, ratio: float, linked: Sequence[int], now: datetime) -> None:
    """Rules compare today's price with the price and targets of a recommendation. Once per recommendation and split."""
    midnight, key = _midnight(first_session(day)), day.isoformat()
    for rec in session.exec(select(ExpertRecommendation).where(ExpertRecommendation.symbol == symbol)).all():
        made = _utc(rec.created_at) if rec.created_at else None
        if made is None or made >= midnight or (made < now - timedelta(days=RECOMMENDATION_DAYS) and rec.id not in linked):
            continue
        data = dict(rec.data) if isinstance(rec.data, dict) else {}
        noted = dict(data.get("before_split") or {})
        if key in noted:
            continue
        noted[key] = {"ratio": ratio, "price_at_date": rec.price_at_date, "target_price": rec.target_price}
        targets = data.get("FMPRating")
        if isinstance(targets, dict):
            old = {k: targets[k] for k in _REC_TARGETS if isinstance(targets.get(k), (int, float)) and targets[k]}
            noted[key].update(old)
            data["FMPRating"] = {**targets, **{k: v / ratio for k, v in old.items()}}
        rec.data = {**data, "before_split": noted}
        rec.price_at_date = rec.price_at_date / ratio
        rec.target_price = _level(rec.target_price, ratio)
        session.add(rec)


def _rescale_unsent(order: TradingOrder, txn: Transaction, ratio: float) -> None:
    if order.side == txn.side:
        order.status = OrderStatus.CANCELED
        order.comment = f"{order.comment or ''} | not sent: sized before the stock split"[:500]
        return
    order.quantity = round(order.quantity * ratio, 6)
    order.limit_price, order.stop_price = _level(order.limit_price, ratio), _level(order.stop_price, ratio)
    if isinstance(order.data, dict):
        order.data = {k: (v / ratio if k in ("tpsl_reference_price", "parent_filled_price") and v else v)
                      for k, v in order.data.items()}


def _price_text(price: Optional[float]) -> str:
    return "an unknown price" if price is None else f"{price:,.2f}"


def _stated_since(txn: Transaction, side: str, level: Optional[float], day: date, ratio: Optional[float], price: Optional[float]) -> bool:
    """The owner saved this level on the split day or later, before the split was applied, and it is a price of the new shares."""
    stated = exit_levels_set_at(txn).get(side)
    if not level or not stated or _day_of(datetime.fromisoformat(stated)) < first_session(day):
        return False
    return price is None or ratio is None or abs(math.log(level / price)) <= abs(math.log(level / ratio / price))


def rescale_lot(txn_id: int, *, day: date, ratio: float, plan: LotPlan, price: Optional[float], opens: datetime,
                now: datetime) -> Optional[str]:
    """Everything stored about one position onto the new shares, in ONE commit. The caller holds its lock. ``price``: today's, for
    the fraction paid out in cash. Returns what was done, or None when there was nothing to do (already done, or its fills
    changed since ``plan``)."""
    with _db_write_lock, get_db() as session:
        # The look at "already done" and the write are ONE transaction for other processes too (tools/split_position.py): sqlite3
        # starts one at the first write only, so a second process could apply the split between the two.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        txn = session.get(Transaction, txn_id)
        rows = session.exec(select(TradingOrder).where(TradingOrder.transaction_id == txn_id).order_by(TradingOrder.id)).all()
        lot = Lot(txn, [o for o in rows if o.asset_class != AssetClass.OPTION])
        if split_row(lot, day) is not None or plan.before <= _EPS:
            return None
        if abs(net(lot) - plan.before - plan.after_trades) > _EPS:
            logger.warning(f"{txn.symbol} transaction {txn_id}: a trade came in while its split was worked out; next pass")
            return None
        change, after = plan.before * (ratio - 1.0) - plan.fraction, plan.held(ratio)
        was = f"{plan.before:g} share{'s' if plan.before != 1 else ''} at {_price_text(txn.open_price)}"
        new_stop = txn.stop_loss if _stated_since(txn, "sl", txn.stop_loss, day, ratio, price) else _level(txn.stop_loss, ratio)
        new_target = txn.take_profit if _stated_since(txn, "tp", txn.take_profit, day, ratio, price) else _level(txn.take_profit, ratio)
        levels = "".join(f", {name} {value:,.2f} " + (f"is now {new:,.2f}" if new != value else "(set since the split) stays")
                         for name, value, new in (("stop", txn.stop_loss, new_stop), ("take-profit", txn.take_profit, new_target))
                         if value)

        for o in lot.orders:
            if o.id in plan.before_ids:
                o.data = {**(o.data if isinstance(o.data, dict) else {}), SPLIT_FACTOR_KEY: split_factor(o) * ratio}
                session.add(o)
            elif o.status in _UNSENT and not o.broker_order_id:
                _rescale_unsent(o, txn, ratio)
                session.add(o)
        exit_side = OrderDirection.SELL if lot.sign > 0 else OrderDirection.BUY
        paid = plan.fraction > _EPS
        cash = f", {plan.fraction:g} paid out in cash" if paid else ""
        session.add(TradingOrder(
            account_id=lot.orders[0].account_id, symbol=txn.symbol, quantity=round(abs(change), 9), filled_qty=round(abs(change), 9),
            side=txn.side if change > 0 else exit_side, order_type=OrderType.MARKET, status=OrderStatus.FILLED, open_price=None,
            transaction_id=txn_id, open_type=OrderOpenType.EXTERNAL, asset_class=AssetClass.EQUITY, created_at=now,
            comment=f"{ratio_text(ratio)} stock split of {day}: {plan.before:g} -> {plan.before * ratio:g} shares{cash} "
                    f"- no broker order",
            data={SPLIT_ROW_KEY: {"day": day.isoformat(), "ratio": ratio, "quantity_before": plan.before, "quantity_after": after,
                                  "exit_side": exit_side.name, "fraction": plan.fraction if paid else 0.0,
                                  "fraction_price": price if paid else None, "open_price_before": txn.open_price,
                                  "stop_before": txn.stop_loss, "take_profit_before": txn.take_profit}}))
        # the refresh's own rule (``refresh_transactions``: the oldest filled entry), so it finds nothing to change
        entries = [o for o in lot.orders if (o.status in _EXECUTED or (o.filled_qty and o.filled_qty > 0)) and o.open_price and not o.depends_on_order]
        txn.open_price = (fill_price(min(entries, key=lambda o: _utc(o.created_at))) if entries
                          else txn.open_price / ratio if txn.open_price else None)
        txn.quantity = round(after, 9) if after > _EPS else txn.quantity * ratio
        txn.stop_loss, txn.take_profit = new_stop, new_target
        if txn.close_price and not plan.after_trades:
            txn.close_price = txn.close_price / ratio
        meta = rescale_meta(txn.meta_data, ratio) or {}
        # Dated on the split day or later: the levels are on that day's shares, so the split hold does not apply to them.
        dated = max(now, _midnight(first_session(day))).isoformat()
        meta[EXIT_LEVELS_SET_AT_KEY] = {**(meta.get(EXIT_LEVELS_SET_AT_KEY) or {}), "sl": dated, "tp": dated}
        meta[NO_MARKET_EXIT_BEFORE_KEY] = opens.isoformat()
        txn.meta_data = meta
        session.add(txn)
        _rescale_recommendations(session, txn.symbol, day, ratio,
                                 [o.expert_recommendation_id for o in lot.orders if o.expert_recommendation_id], now)
        said = (f"{ratio_text(ratio)} split of {txn.symbol}: {was} {'is' if plan.before == 1 else 'are'} now "
                f"{plan.before * ratio - plan.fraction:g} at {_price_text(txn.open_price)}{levels}{cash}")
        if plan.after_trades:
            said += f"; {abs(plan.after_trades):g} {'sold' if plan.after_trades < 0 else 'added'} after the split, {after:g} held"
        session.commit()
    return said


# ------------------------------------------------------------------------------------------------------------------
# orders at the broker
# ------------------------------------------------------------------------------------------------------------------

def _stale(lot: Lot, day: date, ratio: Optional[float], price: Optional[float]) -> List[TradingOrder]:
    """What the lot still has working at the broker on the shares from before the split. A leg goes with its container.

    Placed before the split day, or an exit at a stored level that is itself from before it (put back when the price showed no
    split, moved by a rule since): the app dates a level when it rescales it or its owner saves it."""
    txn, applied = lot.txn, split_row(lot, day) is not None

    def old(o: TradingOrder) -> bool:
        if _placed_before(o, day):
            return True
        if o.side == txn.side or not TransactionHelper.is_resting_protection(o):
            return False
        for at, side, level in ((o.stop_price, "sl", txn.stop_loss), (o.limit_price, "tp", txn.take_profit)):
            if at is None:
                continue
            current = level is not None and abs(at - level) < 0.01
            if (applied and not current) or (not applied and current and not _stated_since(txn, side, level, day, ratio, price)):
                return True
        return False
    alive = [o for o in lot.orders if _alive(o) and o.status != OrderStatus.PENDING_CANCEL and old(o)]
    ids = {o.id for o in alive}
    return [o for o in alive if o.parent_order_id not in ids]


def _cancel(account, orders: Sequence[TradingOrder]) -> List[int]:
    """Returns the ids the broker did not accept the cancel of."""
    refused = []
    for order in orders:
        try:
            ok = account.cancel_order(order.id)
        except Exception as e:  # noqa: BLE001 -- reported with the refused ones
            logger.error(f"Order {order.id} ({order.symbol}) could not be cancelled for the split: {e}", exc_info=True)
            ok = False
        if not ok:
            refused.append(order.id)
    return refused


def _cancel_waiting_entries(account, lots: Sequence[Lot], day: date, now: datetime) -> None:
    """A buy decided before the split has the wrong size and limit after it. The expert decides again."""
    for lot in lots:
        orders = [o for o in lot.orders if o.side == lot.txn.side and _placed_before(o, day) and o.status not in _ENDED
                  and o.status != OrderStatus.PENDING_CANCEL]
        if lot.txn.status != TransactionStatus.WAITING or not orders or any(filled(o) or o.filled_qty for o in lot.orders):
            continue
        for order in orders:
            if order.broker_order_id:
                _cancel(account, [order])
            else:
                order.status = OrderStatus.CANCELED
                order.comment = f"{order.comment or ''} | not sent: sized before the stock split of {day}"[:500]
                update_instance(order)
        _say(account.id, lot.txn.symbol, f"entry-{lot.txn.id}", f"{lot.txn.symbol} transaction {lot.txn.id}: its waiting entry is "
             f"cancelled, it was sized before the stock split of {day}", now=now, bad=False,
             data={"transaction_id": lot.txn.id}, expert_id=lot.txn.expert_id)


def _exit_state(lot: Lot, txn: Transaction) -> str:
    """The exit at the stored levels: "working" at the broker, "staged" in the app, or "none" (also: one at other prices)."""
    exits = [o for o in lot.orders if o.side != txn.side and TransactionHelper.is_resting_protection(o)
             and o.status not in _ENDED and o.status not in (OrderStatus.FILLED, OrderStatus.PENDING_CANCEL)]

    def fits(price, level) -> bool:
        return price is None or (level is not None and abs(price - level) < 0.01)
    if not exits or not all(fits(o.stop_price, txn.stop_loss) and fits(o.limit_price, txn.take_profit) for o in exits):
        return "none"
    return "working" if any(o.broker_order_id for o in exits) else "staged"


def _is_bare(lot: Lot, now: datetime) -> bool:
    """No exit at the stored levels, or one that has been waiting in the app for minutes."""
    state = _exit_state(lot, lot.txn)
    if state != "staged":
        return state == "none"
    return all(now - _utc(o.created_at) > _STAGED_TOO_LONG for o in lot.orders if o.status in _UNSENT and o.side != lot.txn.side)


def _fires(lot: Lot, price: float) -> bool:
    """Would an exit resting at a stored level be filled at ``price``?"""
    stop, target = lot.txn.stop_loss, lot.txn.take_profit
    if lot.sign < 0:
        return bool(stop and price >= stop) or bool(target and price <= target)
    return bool(stop and price <= stop) or bool(target and price >= target)


def _needs_exit(account, txn: Transaction) -> bool:
    """An open position with a stored level, unless its owner cancelled its exit in the app or its shares cover a call."""
    from ..modules.accounts.alpaca_cover_protection import is_protection_suspended
    return (txn.status == TransactionStatus.OPENED and bool(txn.stop_loss or txn.take_profit) and exit_cancelled_by_owner(txn) is None
            and getattr(account, "supports_protective_legs", True) and not is_protection_suspended(txn))


# ------------------------------------------------------------------------------------------------------------------
# state x evidence -> action (the table of the plan)
# ------------------------------------------------------------------------------------------------------------------

def decide(state: str, broker: str, phase: str, price: str, small: bool) -> str:
    """The table "State x evidence -> action" of the plan, first match wins. A price alone never moves RESTORED, and never takes an
    exit away after the split's first session; what the broker booked never goes back; and a split the price shows does not end with
    the old exits back in the market, however late the broker is. ``price``: what it says, else SPLIT when that is the last it said."""
    if broker == APPLICABLE:
        return APPLY
    if broker == BOOKED or state in (HELD, RESCALED):
        return HOLD if small or phase == EVE else HOLD_OUT
    if phase == LIMIT and broker == NOT_BOOKED and (small or state == RESTORED or price != SPLIT):
        return DROP
    if small:
        return WAIT
    if state == RESTORED:
        return RESTORE
    if price == NONE and phase in (RESTORING, SESSION, LATER, LIMIT):
        return RESTORE
    if state == PULLED:
        return STAY_OUT
    if phase in (OPENING, RESTORING) or (phase == SESSION and price == SPLIT):
        return PULL
    return WAIT


# ------------------------------------------------------------------------------------------------------------------
# one split of one symbol
# ------------------------------------------------------------------------------------------------------------------

class Case:
    """``book()``: the broker's positions, or None when unreadable. ``locked``: the caller holds that transaction's lock."""

    def __init__(self, account, symbol: str, day: date, ratio: Optional[float], now: datetime, book, *, locked: Optional[int] = None):
        self.account, self.symbol, self.day, self.ratio = account, symbol, day, ratio
        self.now, self._book, self.locked = now, book, locked
        self.clock = Clock.of(day, now)
        self.lots = lots_of(account.id, symbol)
        self.row: Optional[PositionSplit] = None
        self._price: Optional[Tuple[Optional[float]]] = None

    # -- helpers
    def held(self) -> List[Lot]:
        return [lot for lot in self.lots if lot.txn.status != TransactionStatus.WAITING and straddles(lot, self.day)]

    def save(self, **changes) -> None:
        for key, value in {**changes, "updated_at": self.now}.items():
            setattr(self.row, key, value)
        update_instance(self.row)

    def enter(self, state: str, note: str) -> bool:
        """Store ``state``; True when it is a new one."""
        new = self.row.state != state
        if new or self.row.note != note[:500]:
            self.save(state=state, note=note[:500], attempts=0 if new else self.row.attempts)
        return new

    def say(self, kind: str, message: str, **kw) -> None:
        _say(self.account.id, self.symbol, f"{kind}-{self.day}", message, now=self.now, **kw)

    def listed(self) -> str:
        return f"{ratio_text(self.ratio)} split" if self.ratio else "split without a ratio"

    def each(self, what: str, work, *, with_expert: bool = False) -> List[int]:
        """``work(lot)`` for every position, each under its lock and on its own: one that is busy or fails does not cost the others.
        The ids of those that are not done (``work`` returned False, or could not run)."""
        from ..services._locks import transaction_write_lock
        from ..services.errors import Conflict
        left = []
        for lot in self.held():
            txn_id = lot.txn.id
            try:
                with nullcontext() if self.locked is not None else transaction_write_lock(
                        txn_id, lot.txn.expert_id, with_expert=with_expert, timeout=_LOCK_SECONDS):
                    if work(lot) is False:
                        left.append(txn_id)
            except Conflict as e:
                logger.warning(f"{self.symbol} transaction {txn_id}: {what} at the next pass, it is being changed ({e})")
                left.append(txn_id)
            except Exception as e:  # noqa: BLE001 -- said, and tried again at the next pass
                logger.debug(f"{what} failed", exc_info=True)
                self.say(f"failed-{txn_id}", f"{self.symbol} transaction {txn_id}: after the split of {self.day}, {what} failed "
                                             f"({type(e).__name__}: {e})", every=_ALARM_EVERY)
                left.append(txn_id)
        return left

    def position(self) -> Optional[Tuple[float, Optional[float]]]:
        """The broker's signed share count and average price; None when its book cannot be read."""
        book = self._book()
        if book is None:
            return None
        for p in book:
            get = p.get if isinstance(p, dict) else lambda name, p=p: getattr(p, name, None)
            if get("symbol") == self.symbol and get("qty"):
                quantity, side = float(get("qty")), str(getattr(get("side"), "value", get("side")) or "").lower()
                quantity = -abs(quantity) if side in ("short", "sell") else quantity
                return quantity, (float(get("avg_entry_price")) if get("avg_entry_price") else None)
        return 0.0, None

    def price(self) -> Optional[float]:
        if self._price is None:
            try:
                value = self.account.get_instrument_current_price(self.symbol)
                value = float(value) if value is not None else None
            except Exception as e:  # noqa: BLE001 -- "no price" is one of the answers
                logger.warning(f"Split of {self.symbol}: no price ({type(e).__name__}: {e})")
                value = None
            self._price = (value if value and math.isfinite(value) and value > 0 else None,)
        return self._price[0]

    # -- the stored state
    def load(self, rows: Sequence[PositionSplit]) -> None:
        self.row = next((r for r in rows if r.symbol == self.symbol and r.split_day == self.day.isoformat()), None)
        if self.row is None:
            row = PositionSplit(account_id=self.account.id, symbol=self.symbol, split_day=self.day.isoformat(), ratio=self.ratio)
            with _db_write_lock, get_db() as session:
                session.add(row)
                session.commit()
                session.refresh(row)
                session.expunge(row)
            self.row = row
        elif self.ratio is not None and self.row.ratio != self.ratio and self.row.state not in (RESCALED, *DONE):
            self.save(ratio=self.ratio)
        self.ratio = self.row.ratio

    def note_figures(self) -> None:
        """The broker's figures before the split."""
        position = self.position()
        if position is None or not position[0]:
            return
        fills = sorted(o.id for lot in self.held() for o in lot.orders if filled(o))
        row, price = self.row, self.price()
        moved = _log(price, row.price_before)
        if (row.shares_before, row.avg_before, row.fills_before) != (*position, fills) or (
                price and (moved is None or abs(moved) > 0.01)):
            self.save(shares_before=position[0], avg_before=position[1], fills_before=fills, price_before=price or row.price_before)

    def note_night_price(self) -> None:
        """The last price that cannot show the split. One that already does (a vendor that adjusts in the night) is not it."""
        price, before = self.price(), self.row.price_before
        moved, step = _log(price, before), abs(math.log(self.ratio)) if self.ratio else _TELLABLE
        if price and price != before and (moved is None or abs(moved) < step / 3):
            self.save(price_before=price)

    # -- evidence
    def broker(self) -> Tuple[str, str, Optional[Verdict]]:
        """What the broker's own figures say, against those noted before the split (else the app's own). An unknown ratio is taken
        from them when they moved as after a split by a clean one."""
        position = self.position()
        if position is None:
            return UNREADABLE, "the broker's positions cannot be read", None
        (held, avg), row, lots = position, self.row, self.held()
        shares, cost = row.shares_before, row.avg_before
        if shares is None and len({lot.sign for lot in lots}) == 1:
            shares = sum(lot.sign * net(lot) for lot in lots)
            cost = _cost(lots)
        # Without what the app traded since that look (the old stop may have sold one of the new shares).
        noted = held if row.fills_before is None else held - sum(
            filled(o) if o.side == OrderDirection.BUY else -filled(o) for lot in lots for o in lot.orders
            if o.id not in row.fills_before and not is_split_row(o))
        clean = clean_ratio(shares, cost, noted, avg)
        by_count, by_cost = _log(abs(noted), abs(shares)) if shares and noted * shares > 0 else None, _log(cost, avg)
        together = clean is not None or (by_count is not None and by_cost is not None and abs(by_count) >= _TELLABLE
                                         and abs(by_count - by_cost) < 0.05)
        figures = f"the broker shows {held:g} shares at {_price_text(avg)}"
        if self.ratio is None or (together and _small(self.ratio)):      # a small listing says nothing about a large move
            self.ratio = clean
            if self.row.ratio != clean:
                self.save(ratio=clean)
            if clean is None:
                return (BOOKED, f"{figures}, moved as after a split but by no clean ratio", None) if together else (NOT_BOOKED, figures, None)
        verdict = judge(self.lots, day=self.day, ratio=self.ratio, held=held, avg=avg, price=self.price(), shares_before=row.shares_before,
                        avg_before=row.avg_before, fills_before=row.fills_before, shown=self.price_says() == SPLIT)
        if verdict.state == "REFUSED":
            return BOOKED, verdict.why, None
        if verdict.state == "NOT_YET":
            return (BOOKED, f"{figures}, moved as after a split but not by the listed {ratio_text(self.ratio)}", None) if together \
                else (NOT_BOOKED, figures, None)
        if self.has_options():
            return BOOKED, "the account holds options on it, which the exchange adjusts; the shares pledged to them cannot be worked " \
                           "out here", None
        return APPLICABLE, verdict.why, verdict

    def price_says(self) -> str:
        """SPLIT: it jumped by the ratio; without one, by 1.2 or more and through a resting level. NONE: it did not, and it is LIVE:
        changed since the first look after 04:00 New York and not the evening's, since a vendor or a cache may go on showing
        yesterday's price into the session. Without a ratio or an evening price: live, and no resting level can fire at it."""
        price, before = self.price(), self.row.price_before
        if not price or _small(self.ratio):
            return UNKNOWN
        key = (self.account.id, self.symbol, self.day.isoformat())
        if self.now >= self.clock.dawn:
            _FIRST_LOOK.setdefault(key, price)
        live = key in _FIRST_LOOK and price not in (_FIRST_LOOK[key], before)
        moved = _log(before, price)
        if moved is not None and self.ratio is not None:
            jump = moved / math.log(self.ratio)
            return SPLIT if jump >= 2 / 3 else NONE if jump <= 1 / 3 and live else UNKNOWN
        fires = any(_fires(lot, price) for lot in self.held())
        far = moved is not None and abs(moved) >= _TELLABLE
        if far and fires:
            return SPLIT
        return NONE if live and (not fires or moved is not None) else UNKNOWN

    def price_evidence(self) -> str:
        """What the price says now, or that it showed the split the last time it said anything (stored: it outlives a restart and a
        missing quote)."""
        says = self.price_says()
        if says != UNKNOWN and self.row.split_shown != (says == SPLIT):
            self.save(split_shown=says == SPLIT)
        return SPLIT if self.row.split_shown and not _small(self.ratio) else says

    def has_options(self) -> bool:
        with get_db() as session:
            return session.exec(select(Transaction.id).join(TradingOrder).where(
                TradingOrder.account_id == self.account.id, Transaction.symbol == self.symbol,
                Transaction.asset_class == AssetClass.OPTION,
                Transaction.status.in_([TransactionStatus.OPENED, TransactionStatus.CLOSING]))).first() is not None

    # -- one pass
    def step(self) -> None:
        phase = self.clock.phase
        if all(split_row(lot, self.day) for lot in self.held()):
            return self.applied()
        if phase == BEFORE:
            return self.note_figures()
        if self.ratio is not None and (not math.isfinite(self.ratio) or self.ratio <= 0):
            self.ratio = None
        if self.ratio is not None and abs(self.ratio - 1.0) < 1e-9:
            return self.save(state=NOT_TAKEN, note="ratio 1")
        if self.now < self.clock.dawn:
            self.note_night_price()
        broker, why, verdict = self.broker()
        if broker == UNREADABLE:
            self.say("book", f"{self.symbol}: {why}, so the split listed for {self.day} is undecided")
        price, small = self.price_evidence(), _small(self.ratio)
        action = decide(self.row.state, broker, phase, price, small)
        if action == APPLY:
            self.rescale(verdict)
            self.enter(RESCALED, why)
            self.applied()
        elif action in (HOLD, HOLD_OUT):
            self.hold(why if broker == BOOKED else self.row.note or why, cancel=action == HOLD_OUT)
        elif action == PULL:
            self.enter(PULLED, why)                   # before the first cancel: a crash in between must not lose it
            refused = self.cancel_old()
            self.say("pulled", f"{self.symbol}: a {self.listed()} is listed for {self.day} and not confirmed ({why}). The orders at its "
                               f"old prices are cancelled so that they cannot fire; they go back when the price shows there was no "
                               f"split" + (f". The broker did NOT accept the cancel of order(s) {refused}" if refused else ""))
        elif action == STAY_OUT:
            self.cancel_old()
        elif action == RESTORE:
            if self.enter(RESTORED, "the price shows no split"):
                self.say("restored", f"{self.symbol}: the split listed for {self.day} does not show in the price ({self.price()}); the "
                                     f"exits stay at, or go back to, their old prices", bad=False)
            self.ensure_exits()
        elif action == DROP:
            if not small:
                self.enter(RESTORED, "not booked by the broker; its exits go back")
            if small or self.ensure_exits():
                self.enter(NOT_TAKEN, f"not booked by the broker after {split_basis.NOT_APPLIED_SESSIONS} sessions ({why})")
                self.say("not-taken", f"{self.symbol}: the {self.listed()} listed for {self.day} did not take place: {why}"
                         + (f". Its price did fall or rise as after one ({self.price()}): check the position" if price == SPLIT else ""),
                         bad=price == SPLIT)

    def applied(self) -> None:
        """The positions are on the new shares: final when each has its exit at the broker."""
        ready = self.ensure_exits()
        self.enter(APPLIED if ready else RESCALED, self.row.note or "applied")

    def hold(self, why: str, *, cancel: bool) -> None:
        self.enter(HELD, why)
        self.say("held", f"{self.symbol}: the {self.listed()} of {self.day} is booked by the broker and NOT applied: {why}. Nothing is "
                         f"sold or placed on its old prices. See tools/split_position.py")
        if cancel:
            self.cancel_old()
        self.ensure_exits()                           # of positions that are on the new shares already

    def stale(self, lot: Lot) -> List[TradingOrder]:
        return _stale(lot, self.day, self.ratio, self.price())

    def cancel_old(self) -> List[int]:
        """Cancel what still works at the old prices; the order ids that stay (refused, or their position is busy: next pass)."""
        left: List[int] = []

        def work(lot: Lot) -> None:
            if split_row(lot, self.day) is None:
                left.extend(_cancel(self.account, self.stale(lot)))
        busy = self.each("the cancel of its old orders", work)
        left.extend(o.id for lot in self.held() if lot.txn.id in busy for o in self.stale(lot))
        if left:
            self.say("cancel-refused", f"{self.symbol}: order(s) {left} at prices from before the split of {self.day} are still at the "
                                       f"broker, their cancel did not go through; asked again at every pass", every=_ALARM_EVERY)
        return left

    def rescale(self, verdict: Verdict, only: Optional[int] = None) -> None:
        def work(lot: Lot) -> None:
            plan = verdict.lots.get(lot.txn.id)
            if plan is None or (only is not None and lot.txn.id != only):
                return
            said = rescale_lot(lot.txn.id, day=self.day, ratio=self.ratio, plan=plan, opens=self.clock.opens, now=self.now,
                               price=self.price())
            if said is not None:
                self.say(f"rescaled-{lot.txn.id}", f"{said} (transaction {lot.txn.id}; {verdict.why})", bad=False,
                         data={"transaction_id": lot.txn.id, "ratio": self.ratio, "split_day": self.day.isoformat()},
                         expert_id=lot.txn.expert_id)
        self.each("the change to the new shares", work, with_expert=True)
        if verdict.unknown > 0.01:
            logger.info(f"{self.symbol}: {verdict.unknown:g} shares at the broker belong to no transaction of the app; left alone")
        self.lots = lots_of(self.account.id, self.symbol)

    def may_place(self) -> bool:
        """Refused before? Then from 09:00 to the close only: three passes in a row, after that every 15 minutes."""
        if not self.row.attempts:
            return True
        hours = _session_hours(self.now)
        if hours is None or not hours[0] - PULL_BEFORE_OPEN <= self.now < hours[1]:
            return False
        last = _TRIED.get((self.account.id, self.symbol, self.day.isoformat()))
        return self.row.attempts < FAST_ATTEMPTS or last is None or self.now - last >= _ALARM_EVERY

    def ensure_exits(self) -> bool:
        """The exit of each position at its stored levels; True when each one that needs it has it at the broker. A position still on
        the old shares is only given one while the split counts as not taken place; otherwise its old orders go."""
        place, tried, booked = self.may_place(), [], self.row.state in (RESCALED, HELD)
        shows_split = self.price_evidence() == SPLIT

        def work(lot: Lot) -> bool:
            txn, applied, old = get_instance(Transaction, lot.txn.id), split_row(lot, self.day) is not None, self.stale(lot)
            if booked and not applied:
                if self.row.state == RESCALED and self.clock.phase != EVE and not _small(self.ratio):
                    _cancel(self.account, old)
                return False
            if applied:
                others = [o for o in lot.orders if _alive(o) and _placed_before(o, self.day) and not TransactionHelper.is_resting_protection(o)]
                if others or (old and not _needs_exit(self.account, txn)):
                    # An add, a trim or a close sized before the split: its cancel has to land before an exit is sized. A position
                    # being closed is closed again by the stuck-close sweep.
                    _cancel(self.account, old)
                    return False
            if not _needs_exit(self.account, txn):
                return True
            state = _exit_state(lot, txn)
            if state == "none" and place and (applied or not shows_split):      # never an old price while the market shows the split
                tried.append(txn.id)
                if not applied and self.now < self.clock.opens:
                    txn.meta_data = {**(txn.meta_data or {}), NO_MARKET_EXIT_BEFORE_KEY: self.clock.opens.isoformat()}
                    update_instance(txn)
                self.account.adjust_tp_sl(txn, None, None, source="stock_split")
            elif state == "none" and applied:
                _cancel(self.account, old)
            return state == "working"
        left = self.each("placing its exit", work)
        if tried:
            _TRIED[(self.account.id, self.symbol, self.day.isoformat())] = self.now
            self.save(attempts=self.row.attempts + 1)
        return not left

    def alarm(self) -> None:
        """The one check that a position without its exit is never silent, whatever state its split is in."""
        hours = _session_hours(self.now)
        if self.row is None or self.clock.phase == BEFORE or hours is None or not hours[0] <= self.now < hours[1]:
            return
        self.lots = lots_of(self.account.id, self.symbol)
        bare = [lot.txn.id for lot in self.held() if _needs_exit(self.account, lot.txn) and _is_bare(lot, self.now)]
        if bare:
            self.say("bare", f"{self.symbol}: transaction(s) {bare} have NO exit order at the broker (the {self.listed()} of {self.day} is "
                             f"{self.row.state}: {self.row.note}; price {self.price()})", every=_ALARM_EVERY)


# ------------------------------------------------------------------------------------------------------------------
# entry points
# ------------------------------------------------------------------------------------------------------------------

def _small(ratio: Optional[float]) -> bool:
    """Too near to 1 to tell from an ordinary price move: the broker's figures alone decide, and nothing waits for them."""
    return ratio is not None and ratio > 0 and abs(math.log(ratio)) < _TELLABLE


def _wanted(account_id: int, symbols: Sequence[str], now: datetime):
    """``[(symbol, day, ratio)]`` to look at, and the stored rows."""
    if not symbols:
        return [], []
    rows = [r for r in rows_of(account_id) if r.symbol in symbols]
    wanted = {(s, d): r for s, days in _listed(symbols, split_basis.trading_day(now)).items() for d, r in days.items()}
    for row in rows:
        if row.state not in DONE:
            wanted.setdefault((row.symbol, date.fromisoformat(row.split_day)), row.ratio)
    return sorted(((s, d, r) for (s, d), r in wanted.items()), key=lambda w: w[:2]), rows


def run(account, *, now: Optional[datetime] = None) -> None:
    """One pass over ``account``. Each symbol on its own; a failure is reported and never raised."""
    now = now or _now()
    wanted, rows = _wanted(account.id, _symbols(account.id), now)
    seen = {}

    def book():
        if "book" not in seen:
            try:
                seen["book"] = account.get_positions()
            except Exception as e:  # noqa: BLE001 -- "unreadable" is an answer
                logger.warning(f"Split check: the positions of account {account.id} could not be read: {e}")
                seen["book"] = None
        return seen["book"]

    for symbol, day, ratio in wanted:
        try:
            case = Case(account, symbol, day, ratio, now, book)
            if now >= case.clock.opens - PULL_BEFORE_OPEN and not _small(ratio):
                _cancel_waiting_entries(account, case.lots, day, now)
            known = next((r for r in rows if r.symbol == symbol and r.split_day == day.isoformat()), None)
            if known is not None and known.state in DONE:
                continue
            if case.held():
                case.load(rows)
                try:
                    case.step()
                finally:
                    case.alarm()
            elif known is not None and now >= case.clock.eve:
                case.load(rows)
                case.save(state=APPLIED, note="no position from before it is left")
        except Exception as e:  # noqa: BLE001 -- one symbol must not cost the others; the split hold stays on
            logger.debug("split handling failed", exc_info=True)
            _say(account.id, symbol, f"error-{day}", f"{symbol}: the split of {day} could not be handled ({type(e).__name__}: {e})",
                 now=now)


def due_now(now: Optional[datetime] = None) -> bool:
    """Is a split of an open position listed for these days, or not settled?"""
    today = split_basis.trading_day(now or _now())
    _table()
    with get_db() as session:
        if session.exec(select(PositionSplit.id).where(PositionSplit.state.notin_(DONE),
                                                       PositionSplit.split_day <= today.isoformat())).first():
            return True
        symbols = session.exec(select(Transaction.symbol).where(Transaction.status.in_(
            [TransactionStatus.OPENED, TransactionStatus.CLOSING, TransactionStatus.WAITING])).distinct()).all()
    from ..services import split_announcements
    return any(today - timedelta(days=4) <= d <= today for days in split_announcements.events(symbols).values() for d in days)


def accounts_due(now: Optional[datetime] = None) -> List[int]:
    """The accounts the job around the open has to look at now. Before the open: all, when a split of an open position is listed or
    unsettled. From the open on, every minute of the split's first session: those with one that is not settled yet."""
    from ba2_common.core.market_calendar import is_regular_session
    now = now or _now()
    today = split_basis.trading_day(now)
    if not is_regular_session(today):
        return []
    if now < Clock.of(today, now).opens:
        if not due_now(now):
            return []
        with get_db() as session:
            return list(session.exec(select(AccountDefinition.id)).all())
    _table()
    with get_db() as session:
        rows = session.exec(select(PositionSplit).where(PositionSplit.state.in_([WATCHING, PULLED, RESCALED]),
                                                        PositionSplit.split_day <= today.isoformat())).all()
        return sorted({r.account_id for r in rows if not _small(r.ratio)
                       and Clock.of(date.fromisoformat(r.split_day), now).session == today})


def open_question(account_id: int, symbol: str, *, now: Optional[datetime] = None, opened: Optional[datetime] = None) -> Optional[str]:
    """Why nothing may be sold or decided on the stored prices of ``symbol`` right now, or None. ``opened``: when the position in
    question was opened; a split before that is none of its business."""
    today, since = split_basis.trading_day(now or _now()), _day_of(opened)
    for row in rows_of(account_id, symbol):
        day = date.fromisoformat(row.split_day)
        if row.state in UNDECIDED and day <= today and (since is None or since < day) and not _small(row.ratio):
            return (f"the {ratio_text(row.ratio) if row.ratio else 'stock'} split of {symbol} on {row.split_day} is not settled "
                    f"({row.note or 'the broker has not booked it'})")
    return None


def order_refusal(account_id: int, order: TradingOrder) -> Optional[str]:
    """Why ``order`` may not go to the broker while a split of its symbol is undecided, or None (the hook of
    ``AccountInterface.submit_order``). The owner's orders go, with a warning; so does the close of a position somebody decided to close,
    and the exit of a position that is on the new shares: opened since, rescaled already, or at a level its owner stated since."""
    if order.asset_class == AssetClass.OPTION:
        return None
    question = open_question(account_id, order.symbol)
    if question is None:
        return None
    if order.open_type == OrderOpenType.MANUAL or is_owner_action():
        logger.warning(f"{order.side.value} {order.quantity:g} {order.symbol} goes out on the owner's word although {question}")
        return None
    if order.transaction_id is not None:
        with get_db() as session:
            lot = load_lot(session, session.get(Transaction, order.transaction_id))
        txn = lot.txn
        if order.side != txn.side:
            if txn.status == TransactionStatus.CLOSING:
                return None
            days = [r for r in rows_of(account_id, order.symbol) if r.state in UNDECIDED]
            old = [r for r in days if straddles(lot, date.fromisoformat(r.split_day))
                   and split_row(lot, date.fromisoformat(r.split_day)) is None]
            if not old:
                return None
            levels = [(side, level) for side, level in (("sl", order.stop_price), ("tp", order.limit_price)) if level]
            if levels and all(_stated_since(txn, side, level, date.fromisoformat(r.split_day), r.ratio, None)
                              for side, level in levels for r in old):
                return None
    return question


def answered(account_id: int, symbol: str) -> List[date]:
    """The listed days whose split is settled for the stored prices of ``symbol``: applied, or a live price showed there was none
    (RESTORED; the broker alone can reopen that, and then the state changes)."""
    return [date.fromisoformat(r.split_day) for r in rows_of(account_id, symbol) if r.state in (*DONE, RESCALED, RESTORED)]


def settle_before_close(account, transaction_id: int, *, now: Optional[datetime] = None) -> None:
    """The owner closes a position whose split is not applied yet: apply it to THIS transaction first when the broker confirms it,
    so that all of its shares are sold. The caller holds its lock. Never raises: the close goes on whatever happens here."""
    try:
        now = now or _now()
        txn = get_instance(Transaction, transaction_id)
        if txn.asset_class == AssetClass.OPTION:
            return
        wanted, rows = _wanted(account.id, [txn.symbol], now)
        for symbol, day, ratio in wanted:
            case = Case(account, symbol, day, ratio, now, account.get_positions, locked=transaction_id)
            lot = next((lot for lot in case.held() if lot.txn.id == transaction_id), None)
            if lot is None or split_row(lot, day) is not None or now < case.clock.eve:
                continue
            case.load(rows)
            if case.row.state in DONE:
                continue
            broker, why, verdict = case.broker()
            if broker == APPLICABLE:
                case.rescale(verdict, only=transaction_id)
            else:
                logger.warning(f"{symbol} transaction {transaction_id} is closed on its share count from before the split of {day}: {why}")
    except Exception as e:  # noqa: BLE001 -- see the docstring
        logger.error(f"Transaction {transaction_id}: the split check before its close failed, closing anyway: {e}", exc_info=True)
