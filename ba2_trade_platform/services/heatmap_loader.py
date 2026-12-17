"""The Overview heatmap's background loader: the reference closes and market caps a page load did not find, fetched in
the background with retries, while the page draws from what is known and updates as results arrive.

ONE PROCESS-WIDE QUEUE. A close job is keyed by (history source, symbol) -- ``source`` is the account's history-source
key (``services.position_heatmap._history_source``), so two accounts on the same source share it -- and a market-cap
job by symbol. A key already queued, in flight or waiting for its retry is not queued twice: every browser tab and
account asking for it shares the one result. Results go into the persistent stores at once
(``services.reference_close_store`` for closes; the shared ``fmp_common`` live cache, a day, for market caps).

ONE FMP REQUEST FOR THE COMMON CASE. FMP ``/quote`` (100 symbols per request,
``core.fmp_live_price.fetch_fmp_quote_rows``) answers ``marketCap`` AND ``previousClose`` with a ``timestamp`` (and the
company ``name``, kept beside the market cap for the tooltip: never a request of its own). For
an account whose history source is FMP (a source key ``fmp:...``) the quote's ``previousClose`` is taken as the close of
session D only when the quote's ``timestamp`` AND the moment it was read both lie inside the regular hours of ONE
session S, before S's close, and D is the session before S (``previous_close_session``): a read in the next day's
pre-market, after hours, on a weekend or holiday, or a stale last trade of an illiquid symbol is rejected. That is
exactly the newest reference close ("Today"), the one a new day lacks. A later history read that returns a different
close (beyond ``QUOTE_TOLERANCE``) for a day filed from a quote replaces it, with one WARNING. What the quote does not give (an older reference session, a
rejected or missing quote, any other source) is read per symbol from the account's own history provider
(``price_history.daily_closes``): a read PINNED to the newest day still missing (the provider serves it from its daily
cache files), then, only when that lacks a close, a LATEST read (which tops the provider's cache up).

POLITE TO THE SHARED KEY. Every vendor call holds one shared download slot through
``price_history.background_slot``: it WAITS for one (never refused, no deadline), and this loader plus the split checker
hold at most ``price_history.BACKGROUND_SLOTS`` of them together, so interactive readers always find the rest. One
slot is held per provider call (one symbol, or one quote request), never across a whole batch. ``WORKERS`` threads,
started on demand, exit when the queue is empty (deciding to exit and giving up their place is one locked step, so a
request arriving meanwhile always gets a worker).

A HUNG CALL. Each provider call runs in its own helper thread, which holds the slot until the call RETURNS; the worker
waits at most ``CALL_DEADLINE_S`` for it, then counts a failed attempt (one WARNING naming the symbol) and moves on.
The hung call keeps its background turn, so background work never exceeds ``BACKGROUND_SLOTS``; while two calls hang,
all background reads wait for a turn (shown as loading), and resume when one returns.

WRITES. Results go into the store's memory as they arrive (the tab sees them at once); the file is written once per
round -- when a worker finds nothing ready, after a quote round, and at least every ``FLUSH_EVERY_S`` while busy.

RETRIES. A call that RAISES (network, 429 after ``fmp_http_get``'s own backoff, timeout) is retried after
``RETRY_DELAYS_S`` (30 s, 2 min, 10 min); only then is the key FAILED, with its redacted reason (one WARNING). A source
that ANSWERS without the close (no data for the symbol, the session missing) is a definite answer: named at once (one
WARNING). A failed key is not queued again for ``FAILURE_COOLDOWN_S`` (repeated renders do not hammer the key).

The tab watches ``generation()`` (bumped by every result) and ``pending_*`` (a key leaves "pending" only after its
result is stored)."""
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Dict, Iterable, List, Optional, Set, Tuple

from ba2_common.config import get_app_setting
from ba2_common.core.market_calendar import NY_TZ, nyse_regular_sessions, prior_regular_session

from ..logger import logger
from . import price_history
from . import reference_close_store

#: A call that raised is tried again after each of these delays; after the last retry the key has failed.
RETRY_DELAYS_S: Tuple[float, ...] = (30.0, 120.0, 600.0)
#: A failed key (all retries spent, or a definite "no close") is not queued again for this long.
FAILURE_COOLDOWN_S = 15 * 60.0
#: Market caps change slowly; one day is fresh enough (one FMP call per 100 uncached symbols per day).
MARKET_CAP_TTL_S = 24 * 3600.0
#: Loader threads: as many as the background may hold slots (the split checker competes for the same turns).
WORKERS = price_history.BACKGROUND_SLOTS
#: A provider call that has not returned after this long is a failed attempt (it keeps its slot until it returns).
CALL_DEADLINE_S = 90.0
#: A history close more than this far (relative) from the close filed from a quote replaces it, with a WARNING.
QUOTE_TOLERANCE = 0.005
#: While a worker stays busy, what arrived is written to the store file at least this often.
FLUSH_EVERY_S = 5.0
NO_MARKET_CAP = "FMP returned no market cap"
_CAP_KEY = "overview_heatmap:market_cap:{}"
#: The company / fund name the same ``/quote`` row carries (``name``): kept as long as the market cap, shown in the tooltip.
_NAME_KEY = "overview_heatmap:name:{}"
_FMP_SOURCE = "fmp:"

Key = Tuple[str, str]                           # (history source key, symbol)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class _CloseJob:
    account_id: int                             # whose history provider reads it (any account on the source will do)
    wanted: Set[date]
    via_quote: bool                             # an FMP source whose quote has not been tried yet
    attempts: int = 0
    due: float = 0.0                            # monotonic: not before
    busy: bool = False


@dataclass
class _CapJob:
    attempts: int = 0
    due: float = 0.0
    busy: bool = False


_LOCK = threading.Lock()
_WAKE = threading.Condition(_LOCK)
_CLOSE_JOBS: Dict[Key, _CloseJob] = {}
_CAP_JOBS: Dict[str, _CapJob] = {}
_CLOSE_FAILED: Dict[Key, Tuple[datetime, str]] = {}
_CAP_FAILED: Dict[str, Tuple[datetime, str]] = {}
_GEN = {"value": 0}
_ALIVE = {"workers": 0}
#: (source, symbol, day) whose quote / history disagreement was already warned about
_MISMATCH_WARNED: Set[Tuple[str, str, str]] = set()


class CallTimedOut(RuntimeError):
    """A provider call did not return within ``CALL_DEADLINE_S``."""


def reset_state() -> None:
    """Forget the queue, the failures and the generation (what a restart does). Tests only -- a call in flight keeps
    running."""
    with _LOCK:
        _CLOSE_JOBS.clear()
        _CAP_JOBS.clear()
        _CLOSE_FAILED.clear()
        _CAP_FAILED.clear()
        _GEN["value"] = 0
        _MISMATCH_WARNED.clear()
        _WAKE.notify_all()


def generation() -> int:
    with _LOCK:
        return _GEN["value"]


def pending_closes(keys: Iterable[Key]) -> Set[Key]:
    """The ``keys`` queued, in flight or waiting for a retry."""
    with _LOCK:
        return {k for k in keys if k in _CLOSE_JOBS}


def pending_market_caps(symbols: Iterable[str]) -> Set[str]:
    with _LOCK:
        return {s for s in symbols if s in _CAP_JOBS}


def close_failures(keys: Iterable[Key]) -> Dict[Key, str]:
    """``{key: why}`` for the ``keys`` whose last attempt failed (a key can also be pending again after the cooldown)."""
    with _LOCK:
        return {k: _CLOSE_FAILED[k][1] for k in keys if k in _CLOSE_FAILED}


def market_cap_failures(symbols: Iterable[str]) -> Dict[str, str]:
    with _LOCK:
        return {s: _CAP_FAILED[s][1] for s in symbols if s in _CAP_FAILED}


def wait_until_idle(timeout_s: float) -> bool:
    """Wait until nothing is queued and no worker runs; False when ``timeout_s`` passed first."""
    ends = time.monotonic() + timeout_s
    with _WAKE:
        while _CLOSE_JOBS or _CAP_JOBS or _ALIVE["workers"]:
            left = ends - time.monotonic()
            if left <= 0:
                return False
            _WAKE.wait(left)
        return True


def _fmp(symbol: str) -> str:
    from ..core.fmp_live_price import to_fmp_symbol
    return to_fmp_symbol(symbol)


def cached_market_caps(symbols: Iterable[str]) -> Dict[str, float]:
    """``{symbol: market cap}`` already in the shared live cache (memory only, no request)."""
    from ba2_providers.fmp_common import FMP_LIVE_CACHE_MISS, fmp_live_cache_get
    out: Dict[str, float] = {}
    for s in dict.fromkeys(symbols):
        hit = fmp_live_cache_get(_CAP_KEY.format(_fmp(s)), MARKET_CAP_TTL_S)
        if hit is not FMP_LIVE_CACHE_MISS:
            out[s] = hit
    return out


def cached_names(symbols: Iterable[str]) -> Dict[str, str]:
    """``{symbol: company name}`` the quote rounds already stored (memory only, no request). A name rides on the
    market-cap request: no call is ever made for a name alone."""
    from ba2_providers.fmp_common import FMP_LIVE_CACHE_MISS, fmp_live_cache_get
    out: Dict[str, str] = {}
    for s in dict.fromkeys(symbols):
        hit = fmp_live_cache_get(_NAME_KEY.format(_fmp(s)), MARKET_CAP_TTL_S)
        if hit is not FMP_LIVE_CACHE_MISS:
            out[s] = hit
    return out


def _positive(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value > 0 else None


def _open_session(moment: datetime) -> Optional[Tuple[datetime, datetime]]:
    """The regular session ``(open, close)`` that ``moment`` lies in (open inclusive, close EXCLUSIVE), or None."""
    local_day = moment.astimezone(NY_TZ).date()
    sessions = nyse_regular_sessions(local_day, local_day)
    if not sessions:
        return None
    opens, closes = sessions[0]
    return (opens, closes) if opens <= moment < closes else None


def previous_close_session(row, read_at: datetime) -> Optional[Tuple[date, float]]:
    """``(session D, close)`` from one FMP ``/quote`` row read at ``read_at`` when its ``previousClose`` provably is
    D's close: the row's ``timestamp`` AND ``read_at`` both lie inside the regular hours of ONE session S (open
    inclusive, close exclusive), and D is the regular session before S. ``None`` otherwise -- no / bad timestamp, no
    positive ``previousClose``, a read in the next day's pre-market while the quote still carries the last print
    (FMP may already have rolled ``previousClose``), a stale last trade of an illiquid symbol, the closing print, after
    hours, a weekend or holiday: when in doubt, the history read decides."""
    if not isinstance(row, dict):
        return None
    close = _positive(row.get("previousClose"))
    stamp = row.get("timestamp")
    if close is None or isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    try:
        moment = datetime.fromtimestamp(stamp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    session = _open_session(moment)
    if session is None or _open_session(read_at) != session:
        return None
    return prior_regular_session(session[0].astimezone(NY_TZ).date()), close


# --------------------------------------------------------------------------------------------------------------
# the queue
# --------------------------------------------------------------------------------------------------------------

def _cooling(failure: Optional[Tuple[datetime, str]], now: datetime) -> bool:
    return failure is not None and (now - failure[0]).total_seconds() < FAILURE_COOLDOWN_S


def request(*, closes: Iterable[Tuple[int, str, str, Iterable[date]]] = (),
            market_caps: Iterable[str] = ()) -> Tuple[int, int]:
    """Queue ``closes`` -- ``(account id, history source key, symbol, session days still missing)`` -- and the
    ``market_caps`` not in the cache. Returns ``(close keys newly queued, market caps newly queued)``. A key already
    pending gets the new days added; a key that failed less than ``FAILURE_COOLDOWN_S`` ago is skipped. Never blocks
    on a vendor (safe on the event loop: memory and a thread start)."""
    cached = cached_market_caps(market_caps)
    now = _utcnow()
    new_closes = new_caps = 0
    with _LOCK:
        for account_id, source, symbol, days in closes:
            days = set(days)
            key = (source, symbol)
            if not days:
                continue
            if key in _CLOSE_JOBS:
                _CLOSE_JOBS[key].wanted |= days
                continue
            if _cooling(_CLOSE_FAILED.get(key), now):
                continue
            _CLOSE_JOBS[key] = _CloseJob(account_id=account_id, wanted=days, via_quote=source.startswith(_FMP_SOURCE))
            new_closes += 1
        for symbol in dict.fromkeys(market_caps):
            if symbol in cached or symbol in _CAP_JOBS or _cooling(_CAP_FAILED.get(symbol), now):
                continue
            _CAP_JOBS[symbol] = _CapJob()
            new_caps += 1
        start = max(0, WORKERS - _ALIVE["workers"]) if (_CLOSE_JOBS or _CAP_JOBS) else 0
        _ALIVE["workers"] += start
        _WAKE.notify_all()
    for i in range(start):
        threading.Thread(target=_worker, daemon=True, name=f"heatmap-loader-{i}").start()
    return new_closes, new_caps


def request_closes(closes: Iterable[Tuple[int, str, str, Iterable[date]]]) -> int:
    return request(closes=closes)[0]


def request_market_caps(symbols: Iterable[str]) -> int:
    return request(market_caps=symbols)[1]


def _next_task():
    """(lock held) ``("quote", cap symbols, close keys)`` | ``("history", key, account id, days)`` |
    ``("wait", seconds)`` | ``None`` (nothing left for this worker)."""
    mono = time.monotonic()
    caps = [s for s, j in _CAP_JOBS.items() if not j.busy and j.due <= mono]
    quoted = [k for k, j in _CLOSE_JOBS.items() if not j.busy and j.via_quote and j.due <= mono]
    if caps or quoted:
        from ..core.fmp_live_price import FMP_QUOTE_BATCH
        asked: Set[str] = set()
        take_caps: List[str] = []
        take_closes: List[Key] = []
        for kind, item, symbol in [("cap", s, s) for s in caps] + [("close", k, k[1]) for k in quoted]:
            fmp = _fmp(symbol)
            if fmp not in asked and len(asked) >= FMP_QUOTE_BATCH:
                continue
            asked.add(fmp)
            if kind == "cap":
                take_caps.append(item)
                _CAP_JOBS[item].busy = True
            else:
                take_closes.append(item)
                _CLOSE_JOBS[item].busy = True
        return "quote", take_caps, take_closes
    ready = [(j.due, k) for k, j in _CLOSE_JOBS.items() if not j.busy and not j.via_quote and j.due <= mono]
    if ready:
        _due, key = min(ready)
        job = _CLOSE_JOBS[key]
        job.busy = True
        return "history", key, job.account_id, frozenset(job.wanted)
    later = [j.due for j in list(_CLOSE_JOBS.values()) + list(_CAP_JOBS.values()) if not j.busy]
    if later:
        return "wait", max(0.01, min(later) - mono)
    return None


def _worker() -> None:
    counted = True                              # this worker's place in _ALIVE is still held
    last_flush = time.monotonic()
    try:
        while True:
            with _WAKE:
                task = _next_task()
            if task is None or task[0] == "wait":
                _flush()                                # nothing ready: what arrived goes to the file now
                last_flush = time.monotonic()
                with _WAKE:
                    task = _next_task()
                    if task is None:
                        # Deciding to exit and giving the place up is ONE locked step: a ``request`` that comes in
                        # right after it sees the free place and starts a worker (none is stranded as "loading").
                        _ALIVE["workers"] -= 1
                        counted = False
                        _WAKE.notify_all()
                        return
                    if task[0] == "wait":
                        _WAKE.wait(task[1])
                        continue
            elif time.monotonic() - last_flush >= FLUSH_EVERY_S:
                _flush()
                last_flush = time.monotonic()
            try:
                if task[0] == "quote":
                    _quote_round(task[1], task[2])
                else:
                    _history_read(task[1], task[2], task[3])
            except Exception as e:  # noqa: BLE001 -- a bug here must not strand the task as "loading" forever
                why = price_history.redact_message(f"the background read failed ({type(e).__name__}: {e})")
                logger.error(f"Heatmap loader: {why}", exc_info=True)
                _abandon(task, why)
    finally:
        # A crash (an error even the handler above raised): the place is released, so the next ``request`` starts a
        # worker for what is left. A normal exit already released it under the lock.
        if counted:
            with _WAKE:
                _ALIVE["workers"] -= 1
                _WAKE.notify_all()


def _flush() -> None:
    """Write the store; a bug in it is logged, never allowed to end the worker (the closes stay in memory)."""
    try:
        reference_close_store.flush()
    except Exception as e:  # noqa: BLE001 -- deliberate: the worker must keep draining the queue
        logger.error(f"Heatmap loader: the closes store could not be written "
                     f"({price_history.redact_message(f'{type(e).__name__}: {e}')})", exc_info=True)


def _abandon(task, why: str) -> None:
    """The last resort: the task's keys become failures (named on the page), never stuck as pending."""
    now = _utcnow()
    with _WAKE:
        if task[0] == "quote":
            caps, keys = task[1], task[2]
        else:
            caps, keys = [], [task[1]]
        for s in caps:
            if _CAP_JOBS.pop(s, None) is not None:
                _CAP_FAILED[s] = (now, why)
        for k in keys:
            if _CLOSE_JOBS.pop(k, None) is not None:
                _CLOSE_FAILED[k] = (now, why)
        _GEN["value"] += 1
        _WAKE.notify_all()


def _retry_or_fail(job, attempts_label: str, why: str, fail) -> Tuple[str, str]:
    """(lock held) Schedule ``job``'s next try, or call ``fail()`` when its retries are spent. Returns the log line."""
    job.attempts += 1
    job.busy = False
    if job.attempts > len(RETRY_DELAYS_S):
        fail()
        return "warning", (f"Heatmap loader: {attempts_label} failed {job.attempts} times, giving up for "
                           f"{FAILURE_COOLDOWN_S / 60:.0f} minutes: {why}")
    delay = RETRY_DELAYS_S[job.attempts - 1]
    job.due = time.monotonic() + delay
    return "info", f"Heatmap loader: {attempts_label} failed ({why}); retry {job.attempts} in {delay:.0f}s"


def _log(lines: List[Tuple[str, str]]) -> None:
    for level, text in lines:
        getattr(logger, level)(text)


# --------------------------------------------------------------------------------------------------------------
# the work
# --------------------------------------------------------------------------------------------------------------

def _bounded_call(label: str, fn, *args, **kwargs):
    """``fn(*args, **kwargs)`` on one background slot, in a helper thread that holds the slot until the call RETURNS.
    Waiting for a slot has no deadline (busy slots are waited for); the call itself has ``CALL_DEADLINE_S``, after
    which ``CallTimedOut`` is raised here (a failed attempt) while the helper keeps its slot until the call ends."""
    started, done = threading.Event(), threading.Event()
    box: Dict[str, object] = {}

    def run():
        try:
            with price_history.background_slot():
                started.set()
                box["value"] = fn(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001 -- handed to the waiting worker, which handles it
            box["error"] = e
        finally:
            started.set()
            done.set()

    threading.Thread(target=run, daemon=True, name="heatmap-loader-call").start()
    started.wait()
    if not done.wait(CALL_DEADLINE_S):
        logger.warning(f"Heatmap loader: {label} did not answer within {CALL_DEADLINE_S:.0f}s; counted as a failed "
                       f"attempt (the call keeps its download slot until it returns)")
        raise CallTimedOut(f"the call did not answer within {CALL_DEADLINE_S:.0f}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _quote_rows(api_key: str, fmp_symbols: List[str]) -> list:
    from ..core.fmp_live_price import fetch_fmp_quote_rows
    return fetch_fmp_quote_rows(api_key, fmp_symbols)


def _quote_round(caps: List[str], keys: List[Key]) -> None:
    """ONE ``/quote`` request: the market caps of ``caps`` and the provable previous close of the FMP-sourced
    ``keys``. A key whose close it does not give goes on to the history read at once."""
    from ba2_providers.fmp_common import fmp_live_cache_put
    lines: List[Tuple[str, str]] = []
    api_key = get_app_setting("FMP_API_KEY")
    rows = None
    failure = None
    if not api_key:
        failure = "FMP_API_KEY is not configured"
    else:
        fmp_symbols = list(dict.fromkeys(_fmp(s) for s in caps + [k[1] for k in keys]))
        try:
            rows = _bounded_call(f"the FMP quote call ({len(fmp_symbols)} symbols)", _quote_rows, api_key,
                                 fmp_symbols)
        except Exception as e:  # noqa: BLE001 -- deliberate: a failed call is retried, its symbols named after
            failure = price_history.redact_message(f"the FMP quote call failed ({type(e).__name__}: {e})")
    fetched_at = _utcnow()                      # the READ time: previous_close_session checks it
    got_caps: Dict[str, float] = {}
    got_close: Dict[str, Tuple[date, float]] = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        fmp = str(row.get("symbol") or "").upper()
        cap = _positive(row.get("marketCap"))
        if cap is not None:
            got_caps[fmp] = cap
            fmp_live_cache_put(_CAP_KEY.format(fmp), cap, MARKET_CAP_TTL_S)
        name = row.get("name")
        if fmp and isinstance(name, str) and name.strip():
            fmp_live_cache_put(_NAME_KEY.format(fmp), name.strip(), MARKET_CAP_TTL_S)
        proven = previous_close_session(row, fetched_at)
        if proven is not None:
            got_close[fmp] = proven
    with _LOCK:
        wanted = {k: set(_CLOSE_JOBS[k].wanted) for k in keys if k in _CLOSE_JOBS}
    by_source: Dict[str, Dict[str, Dict[date, float]]] = {}
    for (source, symbol), days in wanted.items():
        proven = got_close.get(_fmp(symbol))
        if proven is not None and proven[0] in days:
            by_source.setdefault(source, {})[symbol] = {proven[0]: proven[1]}
    for source, closes in by_source.items():
        reference_close_store.put(source, closes, fetched_at=fetched_at, origin="quote", persist=False)
    reference_close_store.flush()               # one write per quote round
    with _WAKE:
        for key in keys:
            job = _CLOSE_JOBS.get(key)
            if job is None:
                continue
            job.via_quote = False
            job.busy = False
            stored = by_source.get(key[0], {}).get(key[1])
            if stored:
                job.wanted -= set(stored)
                if not job.wanted:
                    del _CLOSE_JOBS[key]
                    _CLOSE_FAILED.pop(key, None)
        for symbol in caps:
            job = _CAP_JOBS.get(symbol)
            if job is None:
                continue
            if _fmp(symbol) in got_caps:
                del _CAP_JOBS[symbol]
                _CAP_FAILED.pop(symbol, None)
            elif failure is None:
                del _CAP_JOBS[symbol]
                _CAP_FAILED[symbol] = (fetched_at, NO_MARKET_CAP)
            elif not api_key:
                del _CAP_JOBS[symbol]
                _CAP_FAILED[symbol] = (fetched_at, failure)
                lines.append(("warning", f"Heatmap loader: market cap of {symbol}: {failure}"))
            else:
                lines.append(_retry_or_fail(job, f"the market cap of {symbol}", failure, lambda s=symbol: (
                    _CAP_JOBS.pop(s), _CAP_FAILED.__setitem__(s, (fetched_at, failure)))))
        _GEN["value"] += 1
        _WAKE.notify_all()
    _log(lines)


def _history_read(key: Key, account_id: int, days: frozenset) -> None:
    """One symbol from the account's history provider: pinned to the newest missing day, topped up by a LATEST read
    only when that lacks a close. Each call holds one background slot."""
    source, symbol = key
    start, newest = min(days), max(days)
    pinned = datetime(newest.year, newest.month, newest.day, 23, 59)     # naive, like price_history's "now"
    label = f"the daily history of {symbol}"
    try:
        provider = price_history.history_provider(account_id)
        got = _bounded_call(label, price_history.daily_closes, provider, symbol, start, now=pinned)
        if any(d.isoformat() not in got for d in days):
            got = {**got, **_bounded_call(label, price_history.daily_closes, provider, symbol, start)}
    except Exception as e:  # noqa: BLE001 -- deliberate: a failed read is retried, then named on the page
        why = price_history.redact_message(f"{type(e).__name__}: {e}")
        with _WAKE:
            job = _CLOSE_JOBS.get(key)
            line = None
            if job is not None:
                line = _retry_or_fail(job, f"the daily history of {symbol}", why, lambda: (
                    _CLOSE_JOBS.pop(key), _CLOSE_FAILED.__setitem__(key, (_utcnow(), why))))
            _GEN["value"] += 1
            _WAKE.notify_all()
        _log([line] if line else [])
        return
    fetched_at = _utcnow()
    found = {d: got[d.isoformat()] for d in days if d.isoformat() in got}
    lines: List[Tuple[str, str]] = []
    # Defence in depth: a day filed from a quote that this read answers differently takes the history's close.
    for iso, quoted in reference_close_store.closes_from(source, symbol, "quote").items():
        read = got.get(iso)
        if read is None or abs(read - quoted) <= QUOTE_TOLERANCE * quoted:
            continue
        found[date.fromisoformat(iso)] = read
        if (source, symbol, iso) not in _MISMATCH_WARNED:
            _MISMATCH_WARNED.add((source, symbol, iso))
            lines.append(("warning", f"Heatmap loader: {symbol}'s close of {iso} from the FMP quote ({quoted:g}) "
                                     f"differs from its history ({read:g}); the history's close is kept"))
    if found:
        reference_close_store.put(source, {symbol: found}, fetched_at=fetched_at, origin="history", persist=False)
    stored = reference_close_store.read(source, [symbol], {}, fetched_at, reload=False).get(symbol, {})
    missing = sorted(d for d in days if d.isoformat() not in stored)
    with _WAKE:
        job = _CLOSE_JOBS.get(key)
        if job is not None:
            if missing:
                why = ("the history source has no daily closes for it" if not got else
                       f"the history source has no close for {', '.join(d.isoformat() for d in missing)}")
                _CLOSE_FAILED[key] = (fetched_at, why)
                lines.append(("warning", f"Heatmap loader: {symbol} ({source.split(':')[0]}): {why}"))
            else:
                _CLOSE_FAILED.pop(key, None)
            later = job.wanted - set(days)           # asked for while this read ran: read next
            if later:
                job.wanted, job.attempts, job.due, job.busy = later, 0, 0.0, False
            else:
                del _CLOSE_JOBS[key]
        _GEN["value"] += 1
        _WAKE.notify_all()
    _log(lines)
