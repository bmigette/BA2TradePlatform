"""LIVE-only disk cache of daily OPENS for the Senate expert's trade-date price lookups.

WHY (2026-12-01): every lookup downloaded the symbol's FULL history since 1990 (~2.5 MB) to read one open, and the
only memo held 256 symbols for 10 minutes while one basket run prices ~940: FMP billed 57 GB of
``historical-price-full`` in a month. Here a symbol costs one ~0.1 MB window ONCE, then a few KB per check.

RULES
* A stored symbol is served without a request when it was CHECKED on the current New York date and less than
  ``CHECK_TTL_S`` ago (FMP may re-base a split during the day).
* The check re-asks the last days, at least ``OVERLAP_BARS`` final stored bars, and compares them with the stored
  opens. All equal: the new rows are appended. Any difference or omission (a split re-bases FMP's whole history):
  the window is downloaded again. Bars dated on or after the previous check day were not final then and are
  replaced, never compared. With no final bar to compare there is nothing verified: downloaded again.
* A failed request stores nothing and returns no price. Never an unchecked one: a split would turn it into a wrong
  price move. The failure is raised again for ``FAIL_TTL_S`` without a request, so an outage costs one retry
  ladder per symbol, not one per trade.
* A date older than the stored window widens it, so no setting can ask for a price the window hides.
* An empty 200 is remembered in memory for ``EMPTY_TTL_S`` only: FMP answers it spuriously under load.

The file name starts with "." so the worker cache push skips it (it is live data; a backtest never reads it).
"""
from __future__ import annotations

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

from ba2_common.core.market_calendar import NY_TZ
from ba2_common.core.replay.context import capture_aware_submit
from ba2_common.logger import logger

STORE_FILE = ".senate_live_opens.sqlite"
WINDOW_DAYS = 430        # the widest deployed lookback is 365 days
OVERLAP_DAYS = 10
OVERLAP_BARS = 3
CHECK_TTL_S = 3600.0
FAIL_TTL_S = 120.0
MATCH_TOLERANCE = 1e-3
EMPTY_TTL_S = 600.0
FORMING_TTL_S = 600.0    # re-ask for TODAY's open at most this often
CHUNK = 5                # symbols per multi-symbol request
WORKERS = 4
MEM_MAX = 512            # symbols kept decoded (~30 MB); the rest cost a ~1 ms file read

Opens = Dict[str, float]
#: ``fetch(symbols, from_day) -> {SYMBOL: {date: open}}``. A symbol with no answer is absent. Raises on failure.
Fetch = Callable[[List[str], date], Dict[str, Opens]]


class Entry(NamedTuple):
    from_day: date
    checked_at: datetime   # UTC instant of the last verified answer
    opens: Opens

    @property
    def checked_on(self) -> date:
        return self.checked_at.astimezone(NY_TZ).date()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class LiveOpenStore:
    def __init__(self, path: str, *, now: Callable[[], datetime] = utc_now):
        self._path, self._now = path, now
        self._lock = threading.RLock()
        self._mem: Dict[str, Entry] = {}
        self._empty: Dict[str, datetime] = {}
        self._failed: Dict[str, Tuple[datetime, Exception]] = {}
        self._disk_failed = False

    # --- public -------------------------------------------------------------------------------
    def open_on(self, symbol: str, day: date, fetch: Fetch) -> Optional[float]:
        """The open of ``symbol`` on ``day``; None when it did not trade or FMP has nothing."""
        with self._lock:
            entry = self._entry(symbol)
            if entry is None or day < entry.from_day:
                if self._recently_empty(symbol):
                    return None
                entry = self._download(symbol, self._window_start(day, entry), fetch)
            elif not self._fresh(entry) or self._forming_wanted(entry, day):
                entry = self._check(symbol, entry, fetch)
            return None if entry is None else entry.opens.get(day.isoformat())

    def prime(self, oldest_by_symbol: Mapping[str, date], fetch: Fetch) -> None:
        """Bring many symbols up to date with multi-symbol requests. Best effort: whatever is not settled here is
        asked for on its own (and reported) by :meth:`open_on`."""
        with self._lock:
            stale: Dict[str, Entry] = {}
            cold: List[str] = []
            by_start: Dict[Tuple[date, bool], List[str]] = {}     # symbols of one request share their window
            for sym, oldest in oldest_by_symbol.items():
                entry = self._entry(sym)
                if entry is None or oldest < entry.from_day:
                    if not self._recently_empty(sym) and not self._recently_failed(sym):
                        cold.append(sym)
                        by_start.setdefault((self._window_start(oldest, entry), True), []).append(sym)
                elif not self._fresh(entry) and not self._recently_failed(sym):
                    stale[sym] = entry
                    by_start.setdefault((self._overlap_start(entry), False), []).append(sym)
            if not by_start:
                return
            jobs = [job for (start, _), syms in by_start.items() for job in _chunks(syms, start)]
            logger.info(f"Senate price cache: {len(cold)} symbol(s) to download, {len(stale)} to check, "
                        f"{len(jobs)} request(s)")
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                futures = [(syms, start, capture_aware_submit(pool, _try_fetch, fetch, syms, start))
                           for syms, start in jobs]
                for syms, start, future in futures:
                    answer = future.result()
                    if answer is None:
                        continue
                    for sym in syms:
                        rows = answer.get(sym)
                        if sym not in stale:
                            if rows:
                                self._store(sym, start, rows)
                        else:
                            self._apply_check(sym, stale[sym], rows or {})

    # --- internals ----------------------------------------------------------------------------
    def _window_start(self, day: date, entry: Optional[Entry]) -> date:
        start = self._now().astimezone(NY_TZ).date() - timedelta(days=WINDOW_DAYS)
        if day < start:
            start = day - timedelta(days=OVERLAP_DAYS)
        return start if entry is None else min(start, entry.from_day)

    def _overlap_start(self, entry: Entry) -> date:
        final = sorted(d for d in entry.opens if d < entry.checked_on.isoformat())[-OVERLAP_BARS:]
        start = entry.checked_on - timedelta(days=OVERLAP_DAYS)
        if final:                          # a delisted symbol's last bars are older than the usual overlap
            start = min(start, date.fromisoformat(final[0]))
        return max(entry.from_day, start)

    def _age(self, at: datetime) -> float:
        return (self._now() - at).total_seconds()

    def _fresh(self, entry: Entry) -> bool:
        return (entry.checked_on == self._now().astimezone(NY_TZ).date()
                and 0 <= self._age(entry.checked_at) < CHECK_TTL_S)

    def _forming_wanted(self, entry: Entry, day: date) -> bool:
        return (day >= self._now().astimezone(NY_TZ).date() and day.isoformat() not in entry.opens
                and self._age(entry.checked_at) >= FORMING_TTL_S)

    def _recently_empty(self, symbol: str) -> bool:
        at = self._empty.get(symbol)
        return at is not None and self._age(at) < EMPTY_TTL_S

    def _recently_failed(self, symbol: str) -> bool:
        hit = self._failed.get(symbol)
        return hit is not None and self._age(hit[0]) < FAIL_TTL_S

    def _ask(self, symbol: str, start: date, fetch: Fetch) -> Opens:
        if self._recently_failed(symbol):
            raise self._failed[symbol][1]
        try:
            return fetch([symbol], start).get(symbol) or {}
        except Exception as e:
            self._failed[symbol] = (self._now(), e)
            raise

    def _download(self, symbol: str, start: date, fetch: Fetch) -> Optional[Entry]:
        rows = self._ask(symbol, start, fetch)
        if not rows:
            self._empty[symbol] = self._now()
            return None
        return self._store(symbol, start, rows)

    def _check(self, symbol: str, entry: Entry, fetch: Fetch) -> Optional[Entry]:
        if self._recently_empty(symbol):
            return None
        rows = self._ask(symbol, self._overlap_start(entry), fetch)
        fresh = self._apply_check(symbol, entry, rows)
        return fresh if fresh is not None else self._download(symbol, entry.from_day, fetch)

    def _apply_check(self, symbol: str, entry: Entry, rows: Opens) -> Optional[Entry]:
        """The refreshed entry, or None when the stored opens do not reproduce: the window must be re-downloaded."""
        start, final_before = self._overlap_start(entry).isoformat(), entry.checked_on.isoformat()
        expected = {d: o for d, o in entry.opens.items() if start <= d < final_before}
        if not expected or any(not _same(o, rows.get(d)) for d, o in expected.items()):
            logger.info(f"Senate price cache: {symbol} no longer matches FMP's history (split or gap); "
                        f"downloading its window again")
            return None
        return self._store(symbol, entry.from_day,
                           {**{d: o for d, o in entry.opens.items() if d < final_before}, **rows})

    def _store(self, symbol: str, start: date, rows: Opens) -> Entry:
        entry = Entry(start, self._now(), dict(rows))
        self._remember(symbol, entry)
        self._empty.pop(symbol, None)
        self._failed.pop(symbol, None)
        self._write(symbol, entry)
        return entry

    def _remember(self, symbol: str, entry: Entry) -> None:
        if not self._disk_failed:        # without a file the memory is the only copy: keep it all
            while len(self._mem) >= MEM_MAX:
                self._mem.pop(next(iter(self._mem)))
        self._mem[symbol] = entry

    # --- disk (a disk fault costs downloads, never a price) -----------------------------------
    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        con = sqlite3.connect(self._path, timeout=30)
        con.execute("create table if not exists checked (symbol text primary key, from_day text, checked_at text)")
        con.execute("create table if not exists opens (symbol text, day text, open real, primary key (symbol, day)) "
                    "without rowid")
        return con

    def _entry(self, symbol: str) -> Optional[Entry]:
        entry = self._mem.get(symbol)
        if entry is not None:
            return entry
        try:
            with closing(self._connect()) as con, con:
                con.execute("begin")       # both reads from one snapshot: another process may write this file
                row = con.execute("select from_day, checked_at from checked where symbol = ?", (symbol,)).fetchone()
                if row is None:
                    return None
                opens = dict(con.execute("select day, open from opens where symbol = ?", (symbol,)))
        except (sqlite3.Error, OSError) as e:
            self._report(e)
            return None
        entry = Entry(date.fromisoformat(row[0]), datetime.fromisoformat(row[1]), opens)
        self._remember(symbol, entry)
        return entry

    def _write(self, symbol: str, entry: Entry) -> None:
        try:
            with closing(self._connect()) as con, con:
                con.execute("delete from opens where symbol = ?", (symbol,))
                con.executemany("insert into opens values (?, ?, ?)",
                                [(symbol, d, o) for d, o in entry.opens.items()])
                con.execute("insert or replace into checked values (?, ?, ?)",
                            (symbol, entry.from_day.isoformat(), entry.checked_at.isoformat()))
            self._disk_failed = False
        except (sqlite3.Error, OSError) as e:
            self._report(e)

    def _report(self, e: Exception) -> None:
        level = logger.debug if self._disk_failed else logger.error
        self._disk_failed = True
        level(f"Senate price cache file {self._path} is unusable, continuing in memory only: {e}")


def _same(a: float, b: Optional[float]) -> bool:
    return b is not None and abs(a - b) <= MATCH_TOLERANCE * max(abs(a), abs(b))


def _chunks(symbols: List[str], start: date) -> List[Tuple[List[str], date]]:
    return [(symbols[i:i + CHUNK], start) for i in range(0, len(symbols), CHUNK)]


def _try_fetch(fetch: Fetch, symbols: List[str], start: date) -> Optional[Dict[str, Opens]]:
    from ba2_providers.fmp_common import FMPError, redact
    import requests
    try:
        return fetch(symbols, start)
    except (FMPError, requests.exceptions.RequestException, ValueError) as e:
        logger.warning(f"Senate price cache: request for {','.join(symbols)} failed, each symbol is retried alone: "
                       f"{redact(e)}")
        return None


_STORES: Dict[str, LiveOpenStore] = {}
_STORES_LOCK = threading.Lock()


def get_store() -> LiveOpenStore:
    """The process's store for the CURRENT cache folder (read at call time: the live app re-points it)."""
    import ba2_common.config as config
    path = os.path.join(config.CACHE_FOLDER, STORE_FILE)
    with _STORES_LOCK:
        if path not in _STORES:
            _STORES[path] = LiveOpenStore(path)
        return _STORES[path]


def clear_stores() -> None:
    with _STORES_LOCK:
        _STORES.clear()
