"""A close that never completes keeps its symbol occupied: say so, once per symbol and New York day.

The entry checks treat a CLOSING transaction as a held position (``CAPITAL_HOLDING_TRANSACTION_STATUSES``) and skip the
symbol at INFO, which is right for a close that is filling and invisible for one that is not. Called where an entry is
skipped; it never decides anything and never raises.

ONE QUERY FOR A WHOLE PASS. An entry pass skips dozens of held symbols; the CLOSING transactions of the app are read
together and kept ``REFRESH_SECONDS``, so nothing stuck costs one small query, not one per symbol.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, FrozenSet, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlmodel import select

from ..logger import logger
from .db import get_db
from .models import TradingOrder, Transaction
from .types import OrderType, TransactionStatus

_NEW_YORK = ZoneInfo("America/New_York")
_LOCK = threading.Lock()
_WARNED: Dict[Tuple[int, str], str] = {}
REFRESH_SECONDS = 60.0
#: ``(monotonic time read, {(expert id, symbol)} with a CLOSING transaction)``
_CLOSING: Tuple[float, FrozenSet[Tuple[int, str]]] = (float("-inf"), frozenset())


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _close_asked_at(orders) -> Optional[datetime]:
    """When the FIRST close was asked for (a retry must not make it young again); the newest order without one."""
    created = [_utc(o.created_at) for o in orders if o.created_at is not None]
    closes = [_utc(o.created_at) for o in orders if o.created_at is not None and o.order_type == OrderType.MARKET
              and "closing" in (o.comment or "").lower()]
    return min(closes) if closes else max(created, default=None)


def _a_session_ago(since: datetime, now: datetime) -> bool:
    """A whole regular session has opened and closed since ``since``."""
    from ba2_common.core.market_calendar import MarketCalendarUnavailable, nyse_regular_sessions
    try:
        sessions = nyse_regular_sessions(since.astimezone(_NEW_YORK).date(), now.astimezone(_NEW_YORK).date())
    except MarketCalendarUnavailable:
        return now - since >= timedelta(days=4)          # longer than any weekend with a holiday
    return any(opened >= since and closed <= now for opened, closed in sessions)


def _any_closing(key: Tuple[int, str]) -> bool:
    global _CLOSING
    with _LOCK:
        read_at, pairs = _CLOSING
        if time.monotonic() - read_at >= REFRESH_SECONDS:
            with get_db() as session:
                pairs = frozenset((e, s) for e, s in session.exec(
                    select(Transaction.expert_id, Transaction.symbol)
                    .where(Transaction.status == TransactionStatus.CLOSING)).all())
            _CLOSING = (time.monotonic(), pairs)
    return key in pairs


def warn_if_close_is_stuck(expert_id: int, symbol: str, *, now: Optional[datetime] = None) -> None:
    now = now or datetime.now(timezone.utc)
    key, day = (int(expert_id), symbol), now.astimezone(_NEW_YORK).date().isoformat()
    if _WARNED.get(key) == day:
        return
    try:
        if not _any_closing(key):
            return
        stuck = []
        with get_db() as session:
            for txn in session.exec(select(Transaction).where(
                    Transaction.expert_id == expert_id, Transaction.symbol == symbol,
                    Transaction.status == TransactionStatus.CLOSING)).all():
                asked = _close_asked_at(session.exec(
                    select(TradingOrder).where(TradingOrder.transaction_id == txn.id)).all())
                if asked is None:
                    stuck.append(f"{txn.id} (no order)")
                elif _a_session_ago(asked, now):
                    stuck.append(f"{txn.id} (closing for {(now - asked).total_seconds() / 86400:.1f} days, since "
                                 f"{asked:%Y-%m-%d %H:%M} UTC)")
        if not stuck:
            return
        with _LOCK:
            if _WARNED.get(key) == day:
                return
            _WARNED[key] = day
        logger.warning(f"{symbol} is blocked for new entries of expert {expert_id} by a close that never completed: "
                       f"transaction {', '.join(stuck)}. Check its orders, then use Reset & Retry on Live Trades")
    except Exception as e:  # noqa: BLE001 -- a message about a skip must not break the skip
        logger.error(f"Could not check for a stuck close of {symbol} (expert {expert_id}): {e}", exc_info=True)
