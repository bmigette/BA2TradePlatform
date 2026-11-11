"""The market-open wait: which entries a broker holds until the open, and when a wait is stale.

Some brokers refuse an OPENING market order outside the regular session (TastyTrade:
``tif_no_after_hours_opening_market_orders``), while expert analyses decide trades at any hour.
Alpaca queues such an order and fills it at the next open, and the backtest fills a market order
at the next bar's open, so holding the order in our DB and sending it at the open is the same
trade. A broker opts in with ``AccountInterface.waits_for_market_open_before_opening_market_orders``;
``AccountInterface.submit_order`` then parks a candidate as ``OrderStatus.WAITING_MARKET_OPEN`` and
``TradeManager._check_all_market_open_waits`` releases it.

Design: docs/plans/2026-11-11-tastytrade-expert-trading-design.md.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ba2_common.core.types import AssetClass, OrderType, TransactionStatus


def is_market_open_wait_candidate(order: Any, transaction: Optional[Any], *,
                                  is_closing_order: bool) -> bool:
    """Whether ``order`` is an expert's OPENING market entry, the only kind of order parked.

    All must hold: a MARKET order; not flagged closing; not a dependent leg; not an option; its
    transaction exists, belongs to an expert (``expert_id``), is still WAITING (nothing filled, so
    this is the entry and not an add-to-position) and points the same way as the order (an order
    against its transaction REDUCES the position).

    Everything else keeps the broker's own behaviour: manual and allocator orders carry no expert
    transaction, and an add to an OPENED position must not be parked because
    ``TransactionHelper`` re-arms the live TP/SL around an add it believes was sent.
    """
    if is_closing_order:
        return False
    if getattr(order, "order_type", None) != OrderType.MARKET:
        return False
    if getattr(order, "depends_on_order", None) is not None:
        return False
    if getattr(order, "asset_class", None) == AssetClass.OPTION:
        return False
    if transaction is None:
        return False
    if getattr(transaction, "expert_id", None) is None:
        return False
    if getattr(transaction, "status", None) != TransactionStatus.WAITING:
        return False
    return getattr(transaction, "side", None) == getattr(order, "side", None)


def _as_aware_utc(moment: datetime) -> datetime:
    """SQLite hands back naive datetimes that ARE UTC."""
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def wait_session_close(created_at: Optional[datetime]) -> datetime:
    """The close (tz-aware UTC) of the regular NYSE session a wait created at ``created_at`` is for.

    That is the FIRST regular session that closes after the order was created: a decision after
    the close or before the open is for the next session's open, which is where Alpaca's queued
    order and the backtest's next-bar fill would execute it.

    Raises:
        ValueError: ``created_at`` is None (an undated wait has no session; never guessed), or no
            session closes within the calendar's lookahead.
        MarketCalendarUnavailable: the offline calendar is unusable.
    """
    from ba2_common.core.market_calendar import LOOKAHEAD_DAYS, NY_TZ, nyse_regular_sessions

    if created_at is None:
        raise ValueError("a market-open wait without created_at has no session to wait for")
    created = _as_aware_utc(created_at)
    first_day = created.astimezone(NY_TZ).date()
    for _open_utc, close_utc in nyse_regular_sessions(first_day,
                                                      first_day + timedelta(days=LOOKAHEAD_DAYS)):
        if close_utc > created:
            return close_utc
    raise ValueError(f"no regular NYSE session closes within {LOOKAHEAD_DAYS} days of {created}")


def is_market_open_wait_stale(created_at: Optional[datetime], now: datetime) -> bool:
    """True once the session the wait was meant for has closed without the order being sent.

    Such an order is given up, not sent late: Alpaca would have filled it at that session's open
    and the backtest on its next bar, so sending it a session (or several) later is a different
    trade at a different price.

    Raises:
        ValueError: ``now`` is naive, or see :func:`wait_session_close`.
    """
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError("now must be timezone-aware")
    return now >= wait_session_close(created_at)
