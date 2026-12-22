"""LIVE reuse of FMP's per-symbol earnings history (``historical_earning_calendar``).

WHY. A live Senate basket analysis (prod 2026-12-21, analysis 10260) runs the price-target model on
~600 symbols, one at a time, and each symbol fetched the SAME per-symbol earnings history TWICE --
once for ``get_past_earnings`` and once for ``get_quarterly_eps_consensus`` -- at ~0.6 s a call, on
every run, although a company's reported quarters only change when it reports.

RULE. One history per symbol is kept in process, stamped with the New York day it was fetched:

* it is reused while it is at most ``MAX_AGE_DAYS`` old AND FMP's market-wide earnings calendar
  (ONE bulk call, refreshed hourly) shows no row for the symbol dated from the fetch day to today --
  i.e. the company has not reported (nor is it due to report today) since we fetched it;
* a caller that needs today's analyst consensus (``fresh_today``) only reuses a history fetched
  TODAY, so estimates are never older than the day;
* an EMPTY history is never remembered (it may be a vendor glitch);
* if the calendar cannot be read, or comes back empty, nothing is reused (every read goes to FMP, as before) and that is
  logged as a WARNING -- never a silent guess.

Backtests never come here: the FMP provider routes a TTL-frozen (backtest) read to the disk cache
exactly as before, so GA results cannot change.
"""
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from ba2_common.logger import logger

NY = ZoneInfo("America/New_York")

#: A history older than this is refetched whatever the calendar says (picks up FMP corrections).
MAX_AGE_DAYS = 7
#: How long one bulk calendar read is trusted (seconds).
CALENDAR_TTL_SECONDS = 3600
#: After a failed calendar read, how long before it is asked again (the read carries ~105 s of retries of its own).
CALENDAR_RETRY_SECONDS = 600


def _ny_today() -> date:
    return datetime.now(NY).date()


class LiveEarningsHistoryCache:
    """Per-symbol earnings-history reuse gated by FMP's bulk earnings calendar (see module doc)."""

    def __init__(self, today_fn: Callable[[], date] = _ny_today,
                 clock: Callable[[], float] = time.monotonic):
        self._today = today_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[Any, date]] = {}
        #: (window from, window to, {SYMBOL: {row days}}, read at) of the last calendar read
        self._calendar: Optional[Tuple[date, date, Dict[str, Set[date]], float]] = None
        self._calendar_failed_at: Optional[float] = None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._calendar = None
            self._calendar_failed_at = None

    def get(self, symbol: str, fetch_fn: Callable[[], Any],
            calendar_fn: Callable[[date, date], list], *, fresh_today: bool) -> Any:
        """The symbol's history: reused when the rule allows, else ``fetch_fn()`` (and remembered)."""
        sym = symbol.upper()
        today = self._today()
        with self._lock:
            entry = self._entries.get(sym)
        if entry is not None:
            payload, fetched = entry
            age = (today - fetched).days
            if 0 <= age <= MAX_AGE_DAYS and not (fresh_today and age > 0):
                rows = self._calendar_rows(today, calendar_fn)
                if rows is not None and not any(fetched <= d <= today for d in rows.get(sym, ())):
                    return payload
        payload = fetch_fn()
        with self._lock:
            if payload:
                self._entries[sym] = (payload, today)
            else:                       # an empty answer may be a vendor glitch: never remembered as "no earnings"
                self._entries.pop(sym, None)
        return payload

    def _calendar_rows(self, today: date,
                       calendar_fn: Callable[[date, date], list]) -> Optional[Dict[str, Set[date]]]:
        """{SYMBOL: days with a calendar row} over [today - MAX_AGE_DAYS, today]; None if unreadable."""
        start = today - timedelta(days=MAX_AGE_DAYS)
        with self._lock:
            cal, failed_at = self._calendar, self._calendar_failed_at
        if cal is not None and cal[0] == start and cal[1] == today and self._clock() - cal[3] < CALENDAR_TTL_SECONDS:
            return cal[2]
        if failed_at is not None and self._clock() - failed_at < CALENDAR_RETRY_SECONDS:
            return None                     # it just failed: do not stall every symbol on the same retries
        try:
            raw = calendar_fn(start, today)
            if not raw:                 # a whole market over MAX_AGE_DAYS is never empty: a failed read, not "nobody reported"
                raise ValueError("empty answer")
        except Exception as e:  # noqa: BLE001 -- unreadable calendar: reuse NOTHING (every read goes to FMP), loudly
            logger.warning(f"FMP earnings calendar {start}..{today} unreadable ({type(e).__name__}: {e}); "
                           f"earnings histories are refetched per symbol; asked again in {CALENDAR_RETRY_SECONDS // 60} min")
            with self._lock:
                self._calendar_failed_at = self._clock()
            return None
        rows: Dict[str, Set[date]] = {}
        for row in raw:
            sym = str(row.get("symbol") or "").upper()
            day = str(row.get("date") or "")[:10]
            if not sym or len(day) != 10:
                continue
            try:
                rows.setdefault(sym, set()).add(date.fromisoformat(day))
            except ValueError:
                continue
        with self._lock:
            self._calendar = (start, today, rows, self._clock())
            self._calendar_failed_at = None
        return rows


#: The process-wide instance the FMP provider uses.
LIVE_EARNINGS_HISTORY = LiveEarningsHistoryCache()
