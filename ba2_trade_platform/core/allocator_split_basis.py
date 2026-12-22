"""Did a stock split change the share basis of an allocator protection's stored prices?

The operator's stop and take-profits are absolute prices. After a 1-for-10 reverse split a stop entered at 8 on a
stock then at 10 must read 80: re-placed at 8 it sits 92% below the market while the page says "Protected".

``decide`` is the rule (pure); ``read_calendar`` / ``refresh_calendar`` read FMP's split calendar, through the store
the Overview heatmap keeps on disk (``services.split_calendar_store``). ``allocator_protection_service`` owns what
happens next: rescale once, or refuse to place and say so.

WHAT COUNTS AS CONFIRMED. The calendar lists a split after the day the prices were entered AND the shares the broker
holds moved by that ratio. The calendar alone is not enough (FMP lists spin-offs and postponed reverse splits as
splits, and on the split day the broker applies it hours after midnight); the shares alone are not either (selling
half looks like a 1-for-2). Anything in between is UNCONFIRMED: nothing is re-placed until it settles or the operator
saves the TP/SL again.

A LISTED SPLIT THAT NEVER HAPPENS (postponed, or a spin-off listed as a split) must not stay UNCONFIRMED for ever: the
resting stop ends with its good-till-cancelled date and could not be renewed. ``never_applied`` ends it after
``NOT_APPLIED_SESSIONS`` sessions, on the broker's own figures only: same share count, and neither its price nor its
last session's close anywhere near a jump of that ratio from the price seen before the split could show. Without that
earlier price, or with a ratio too small to tell from an ordinary move, it stays UNCONFIRMED.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from ..logger import logger

OK = "OK"
SPLIT = "SPLIT"
UNCONFIRMED = "UNCONFIRMED"

#: Splits are announced days ahead: a stored calendar this recent that lists none in the window says "no split".
CALENDAR_TRUST_DAYS = 3
#: A held quantity that moved by at least this ratio (or its inverse) could be a split.
SUSPICIOUS_RATIO = 1.5
#: After a failed read the calendar is not asked again for this long (the refresh runs every 5 minutes).
READ_RETRY_SECONDS = 900.0

_NEW_YORK = ZoneInfo("America/New_York")
_FAILED_AT: Dict[str, float] = {}
#: ``symbol -> (New York day, moment it was read, [(date, ratio)])``: FMP is asked at most once per symbol and day.
_ANSWERS: Dict[str, Tuple[date, datetime, List[Tuple[date, Optional[float]]]]] = {}


@dataclass(frozen=True)
class Verdict:
    state: str
    factor: float = 1.0           # new shares per old share (4-for-1 -> 4.0, 1-for-10 -> 0.1)
    detail: str = ""
    #: UNCONFIRMED only: the date of the listed split when the broker's share count has simply not moved
    unmoved_day: Optional[date] = None


def trading_day(when: datetime) -> date:
    """The New York date of ``when`` (naive = UTC): what a split's effective date is compared with."""
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(_NEW_YORK).date()


def quantity_suspicious(before: Optional[float], held: float) -> bool:
    """A large change, up or down. A position that reads as GONE is not one: that is an exit (or a wrong read), which
    the reconcile already reports."""
    if not before or before <= 0 or held <= 0:
        return False
    ratio = float(held) / float(before)
    return ratio >= SUSPICIOUS_RATIO or ratio <= 1.0 / SUSPICIOUS_RATIO


def decide(*, basis_day: date, today: date, calendar: Optional[Sequence[Tuple[date, Optional[float]]]],
           shares_before: Optional[float], shares_held: float, suspicious: bool, order_moved: bool,
           ignored_through: Optional[date] = None, price_ratio: Optional[float] = None) -> Verdict:
    """``calendar`` is ``[(effective date, ratio)]``, None when it could not be read. ``shares_before``: the whole
    shares the protection covered; ``order_moved``: the broker changed the price of a resting order by itself;
    ``ignored_through``: splits listed up to that date were found not applied, and count for nothing any more -- not
    in the ratio of a later split, and not for a share count alone that happens to move by theirs (a partial sale).
    One applied late after all needs the share count AND ``price_ratio``, the price now over the price noted before
    it, to show its ratio."""
    if calendar is None:
        if suspicious or order_moved:
            return Verdict(UNCONFIRMED, detail="the position or its resting order changed as after a stock split and "
                                               "the split calendar could not be read")
        return Verdict(OK)
    listed = [(d, r) for d, r in calendar if basis_day < d <= today]
    window = [(d, r) for d, r in listed if ignored_through is None or d > ignored_through]
    if not window and shares_before:
        for d, r in listed:                          # ignored ones: applied late after all?
            if r and _applied(shares_before, shares_held, r) and not _unmoved(shares_before, shares_held):
                late = f"the stock split listed for {d} (ratio {r:g}), found not applied before, now shows in the shares"
                if not price_ratio or price_ratio <= 0:
                    return Verdict(UNCONFIRMED, detail=f"{late} but the price could not be compared")
                if abs(math.log(price_ratio) + math.log(r)) < abs(math.log(r)) / 3.0:
                    return Verdict(SPLIT, factor=r, detail=f"{late} and in the price")
    if not window:
        if order_moved:
            return Verdict(UNCONFIRMED, detail="the broker changed the price of a resting protective order, as after a "
                                               "stock split, but the split calendar lists none")
        return Verdict(OK)
    named = ", ".join(f"{d} (ratio {'unknown' if not r else format(r, 'g')})" for d, r in window)
    if any(r is None or not math.isfinite(r) or r <= 0 for _, r in window):
        return Verdict(UNCONFIRMED, detail=f"a stock split is listed for {named} without a usable ratio")
    factor = math.prod(r for _, r in window)
    if abs(factor - 1.0) < 1e-9:
        return Verdict(OK)
    last_day = max(d for d, _ in window)
    if not shares_before or shares_before <= 0:
        return Verdict(UNCONFIRMED, detail=f"a stock split is listed for {named} and there is no earlier share count "
                                           f"to check it against")
    before, held = float(shares_before), float(shares_held)
    unchanged = _unmoved(before, held)
    if _applied(before, held, factor) and (not unchanged or today > last_day):
        return Verdict(SPLIT, factor=factor, detail=f"stock split {named}: {before:g} shares became {held:g}")
    return Verdict(UNCONFIRMED, factor=factor, unmoved_day=last_day if unchanged and not order_moved else None,
                   detail=f"a stock split is listed for {named} but the broker shows {held:g} shares where "
                          f"{before:g} were protected (about {before * factor:g} expected)")


def _applied(before: float, held: float, factor: float) -> bool:
    """``before`` is whole shares: up to one more fractional share was held. Cash in lieu can floor the result."""
    return math.floor(before * factor + 1e-6) - 1e-6 <= held < (before + 1.0) * factor + 1e-6


def _unmoved(before: float, held: float) -> bool:
    return before - 1e-6 <= held < before + 1.0


#: Finished sessions, the split's own included, after which an unmoved share count can mean "it did not happen".
NOT_APPLIED_SESSIONS = 3
#: A listed ratio nearer to 1 than this (or its inverse) cannot be told from an ordinary price move.
MIN_TELLABLE_RATIO = 1.2


def price_predates(now: datetime, split_day: date) -> bool:
    """Can a price read ``now`` still not show a split effective on ``split_day``? Until 04:00 New York (the first
    pre-market trade) of its first session."""
    from ba2_common.core.market_calendar import is_regular_session, next_regular_session
    session = split_day if is_regular_session(split_day) else next_regular_session(split_day)
    return now.astimezone(_NEW_YORK) < datetime(session.year, session.month, session.day, 4, tzinfo=_NEW_YORK)


def old_enough(split_day: date, now: datetime) -> bool:
    """``NOT_APPLIED_SESSIONS`` sessions have finished since ``split_day``, its own included."""
    from ba2_common.core.market_calendar import nyse_regular_sessions
    if (trading_day(now) - split_day).days < NOT_APPLIED_SESSIONS - 1:
        return False
    return sum(close <= now for _open, close in nyse_regular_sessions(split_day, trading_day(now))) \
        >= NOT_APPLIED_SESSIONS


def never_applied(*, factor: float, price_before: Optional[float], prices_now: Sequence[Optional[float]]) -> bool:
    """The broker's share count did not move; do its prices agree that the split did not happen? Any doubt: False."""
    if not price_before or price_before <= 0 or abs(math.log(factor)) < math.log(MIN_TELLABLE_RATIO):
        return False
    if any(p is None or p <= 0 for p in prices_now):
        return False
    # A split moves the price by 1/factor. Less than a third of that way (in log) from the earlier price is no jump.
    return all(abs(math.log(p / price_before)) < abs(math.log(factor)) / 3.0 for p in prices_now)


def read_calendar(symbol: str, basis_day: date, today: date, *, suspicious: bool
                  ) -> Optional[List[Tuple[date, Optional[float]]]]:
    """The splits of ``symbol`` with their ratios, or None when unreadable. On an ordinary day (nothing suspicious, no
    split listed since ``basis_day`` in the stored calendar) it answers ``[]`` from the store: no request.

    A CACHED ANSWER NEVER DELAYS A SPLIT. A listed split enters the window at midnight New York of its date, from the
    dates alone, whatever was read when. An answer is reused only on the New York day it was read: the first question
    that needs one on the split day asks FMP again, past the 24-hour memo the other readers share. And an answer that
    misses a date the stored calendar gained in a LATER read is read again.
    """
    from ..services import split_calendar_store
    try:
        stored = split_calendar_store.split_inputs([symbol])
    except Exception as e:  # noqa: BLE001 -- no stored calendar: the same as one never read
        logger.error(f"allocator TP/SL: the stored split calendar of {symbol} could not be read: {e}", exc_info=True)
        stored = split_calendar_store.SplitInputs({}, {}, {}, (symbol,))
    dates = stored.splits.get(symbol)
    listed = [d for d in (dates or []) if basis_day < d <= today]
    if not listed and not suspicious:
        return [] if dates is not None else None
    known = _ANSWERS.get(symbol)
    if known is not None and known[0] == today and (
            set(listed) <= {d for d, _ in known[2]} or stored.checked_at[symbol] < known[1]):
        return known[2]
    if listed:
        unread: Optional[List[Tuple[date, Optional[float]]]] = [(d, None) for d in listed]
    elif dates is not None and \
            datetime.now(timezone.utc) - stored.checked_at[symbol] <= timedelta(days=CALENDAR_TRUST_DAYS):
        unread = []                              # FMP is down, but it listed nothing a few days ago
    else:
        unread = None
    failed = _FAILED_AT.get(symbol)
    if failed is not None and time.monotonic() - failed < READ_RETRY_SECONDS:
        return unread
    try:
        events = _fetch(symbol)
    except Exception as e:  # noqa: BLE001 -- unreadable is an answer (UNCONFIRMED), never "no split"
        from ..services.price_history import redact_message
        _FAILED_AT[symbol] = time.monotonic()
        logger.error(f"allocator TP/SL: the split calendar of {symbol} could not be read: "
                     f"{redact_message(f'{type(e).__name__}: {e}')}")
        return unread
    _FAILED_AT.pop(symbol, None)
    _ANSWERS[symbol] = (today, datetime.now(timezone.utc), events)
    return events


def _fetch(symbol: str) -> List[Tuple[date, Optional[float]]]:
    """ONE request, never the shared memo (it may be yesterday's); the memo is refreshed with the answer."""
    from ba2_common.config import get_app_setting
    from ba2_providers import symbol_info
    from ba2_providers.fmp_common import fmp_live_cache_put
    from ..services.split_calendar_store import _memo_key
    from .fmp_live_price import to_fmp_symbol
    api_key = get_app_setting("FMP_API_KEY")
    if not api_key:
        raise RuntimeError("FMP_API_KEY is not configured")
    fmp_symbol = to_fmp_symbol(symbol).upper()
    payload = symbol_info._get_json(f"historical-price-full/stock_split/{fmp_symbol}", api_key, fmp_symbol, "stock_split")
    fmp_live_cache_put(_memo_key(fmp_symbol), payload, symbol_info.CACHE_TTL_SECONDS)
    return [(e.date, e.ratio) for e in symbol_info.parse_splits(payload)]


def refresh_calendar(symbols: Iterable[str]) -> None:
    """Keep the stored calendars of the protected symbols fresh: at most one background request a day per symbol."""
    from ba2_common.config import get_app_setting
    from ..services import split_calendar_store
    wanted = list(symbols)
    if wanted and get_app_setting("FMP_API_KEY"):
        split_calendar_store.queue_due(wanted)
