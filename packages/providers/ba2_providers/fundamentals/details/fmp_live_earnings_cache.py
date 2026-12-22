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
from ba2_providers.fmp_common import current_fail_fast

NY = ZoneInfo("America/New_York")

#: A history older than this is refetched whatever the calendar says (picks up FMP corrections).
MAX_AGE_DAYS = 7
#: How long one bulk calendar read is trusted (seconds).
CALENDAR_TTL_SECONDS = 3600
#: After a failed calendar read, how long before it is asked again (the read carries ~105 s of retries of its own).
CALENDAR_RETRY_SECONDS = 600
#: ... and after a read that was only given a few seconds (an exit pass, ``fmp_fail_fast``).
CALENDAR_RETRY_FAIL_FAST_SECONDS = 60
#: Longest wait for the calendar ANOTHER caller is reading (its own retries fit in it).
CALENDAR_WAIT_SECONDS = 180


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
        #: until when a failed calendar is not asked again
        self._calendar_retry_at: Optional[float] = None
        #: held by the ONE caller that reads the calendar; the others wait for its result
        self._calendar_flight = threading.Lock()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._calendar = None
            self._calendar_retry_at = None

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
        """{SYMBOL: days with a calendar row} over [today - MAX_AGE_DAYS, today]; None if unreadable.

        SINGLE FLIGHT: concurrent callers wait for the one that is reading it (an exit pass only for
        its own few seconds) instead of each waiting out the same retries."""
        start = today - timedelta(days=MAX_AGE_DAYS)
        known, rows = self._known_calendar(start, today)
        if known:
            return rows
        policy = current_fail_fast()
        if not self._calendar_flight.acquire(timeout=policy.per_call_s if policy else CALENDAR_WAIT_SECONDS):
            logger.debug(f"FMP earnings calendar {start}..{today} is still being read by another caller; "
                         f"this earnings history is refetched")
            return None
        try:
            known, rows = self._known_calendar(start, today)     # answered while we waited
            return rows if known else self._read_calendar(start, today, calendar_fn, fail_fast=policy is not None)
        finally:
            self._calendar_flight.release()

    def _known_calendar(self, start: date, today: date) -> Tuple[bool, Optional[Dict[str, Set[date]]]]:
        """``(True, rows)`` from a recent read, ``(True, None)`` when it just failed, else ``(False, None)``."""
        with self._lock:
            cal, retry_at = self._calendar, self._calendar_retry_at
        if cal is not None and cal[0] == start and cal[1] == today and self._clock() - cal[3] < CALENDAR_TTL_SECONDS:
            return True, cal[2]
        # just failed: do not stall every symbol on the same retries
        return retry_at is not None and self._clock() < retry_at, None

    def _read_calendar(self, start: date, today: date, calendar_fn: Callable[[date, date], list], *,
                       fail_fast: bool) -> Optional[Dict[str, Set[date]]]:
        try:
            raw = calendar_fn(start, today)
            if not raw:                 # a whole market over MAX_AGE_DAYS is never empty: a failed read, not "nobody reported"
                raise ValueError("empty answer")
        except Exception as e:  # noqa: BLE001 -- unreadable calendar: reuse NOTHING (every read goes to FMP), loudly
            retry = CALENDAR_RETRY_FAIL_FAST_SECONDS if fail_fast else CALENDAR_RETRY_SECONDS
            logger.warning(f"FMP earnings calendar {start}..{today} unreadable ({type(e).__name__}: {e}); "
                           f"earnings histories are refetched per symbol; asked again in {retry // 60} min")
            with self._lock:
                self._calendar_retry_at = self._clock() + retry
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
            self._calendar_retry_at = None
        return rows


#: The process-wide instance the FMP provider uses.
LIVE_EARNINGS_HISTORY = LiveEarningsHistoryCache()
