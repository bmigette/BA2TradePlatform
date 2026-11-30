"""The Overview heatmap's split calendars, kept on disk: the page load reads them and never waits for FMP.

WHY. A held symbol's split dates decide whether its tile can be measured (a split inside the period puts the history and
the broker's price on different bases). FMP's per-symbol split calendar (``ba2_providers.symbol_info.fetch_splits``)
is one request per symbol; after a restart, in market hours, those requests are rate-limited (HTTP 429, retried for
up to a minute each), so asking FMP on the page load left dozens of symbols "not checked". Splits are rare and
announced in advance: a calendar read yesterday is as good as one read now.

WHAT. One JSON file per instance, ``<CACHE_FOLDER>/heatmap/split_calendar.json`` (the folder is read at CALL time:
``main.py`` sets ``config.CACHE_FOLDER`` from ``--cache-folder`` after this module is imported)::

    {"version": 1,
     "symbols": {"AAPL": {"splits": ["2020-08-31"],               # every dated split FMP lists, ascending
                          "checked_at": "2026-11-30T15:00:00+00:00",  # the last SUCCESSFUL read (UTC)
                          "failed_at": "...", "failure": "..."}}}  # the last failed read, redacted (optional)

  * ``split_inputs(symbols)`` -- the page load's read: a symbol with a stored calendar (ANY age) uses it; a symbol
    never read successfully is absent ("no split" is assumed), or MISSING with its last failure when its checks have
    only ever failed (the heatmap then names it and refuses "My P/L" beyond one session, as before).
  * ``queue_due(symbols)`` -- queues, for a process-wide background check, every symbol whose last successful read is
    older than ``REFRESH_AFTER_S`` (or absent), unless it is already queued / in flight or its last read FAILED less
    than ``FAILURE_COOLDOWN_S`` ago (a rate-limited key is not hammered by repeated renders). The checks run in daemon
    threads, at most ``WORKERS`` (half of ``price_history.MAX_CONCURRENT``), each FMP request holding one of the
    history path's shared download slots; no deadline (``fmp_http_get``'s own retry/backoff runs). A calendar already in FMP's in-memory memo
    (the FMP history provider's refresh fills it) is read without a slot and costs no request.
  * ``generation()`` -- bumped whenever a result changes what the heatmap draws for a symbol (its split dates, or
    whether its calendar is missing); ``pending(symbols)`` -- the symbols queued or in flight. The tab watches both.

THE FILE. Written atomically (temp file + ``os.replace``) under a process lock, read-merge-write: per symbol the newer
successful read and the newer failure win, so two instances sharing the folder keep each other's symbols. A corrupt
or unreadable file is logged ONCE (per version of the file) and read as empty; the next write replaces it."""
import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Deque, Dict, Iterable, List, Optional, Set, Tuple

from ba2_common.config import get_app_setting

from ..logger import logger
from . import price_history

#: A symbol's calendar is re-read once its last successful read is this old.
REFRESH_AFTER_S = 24 * 3600.0
#: After a failed read the symbol is not asked again for this long.
FAILURE_COOLDOWN_S = 15 * 60.0
#: How long a background check waits for a shared download slot before asking again (no overall deadline).
SLOT_WAIT_S = 30.0
#: At most this many background checks at once: half the shared download slots (``price_history.MAX_CONCURRENT``).
#: A check rate-limited by FMP holds its slot through ``fmp_http_get``'s backoff (up to about a minute), and a history
#: read that finds every slot in use is refused at once ("busy"): the interactive reads keep the other half.
WORKERS = 2
FILE_VERSION = 1
_SUBDIR = "heatmap"
_FILE = "split_calendar.json"
#: ``os.replace`` onto a file another process has open fails on Windows: retried this many times.
_REPLACE_ATTEMPTS = 5
_REPLACE_RETRY_S = 0.05


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def store_path() -> str:
    from .. import config                       # at call time: main.py overrides CACHE_FOLDER after import
    return os.path.join(config.CACHE_FOLDER, _SUBDIR, _FILE)


@dataclass(frozen=True)
class _Entry:
    splits: Optional[Tuple[date, ...]]          # None = never read successfully
    checked_at: Optional[datetime]
    failed_at: Optional[datetime] = None
    failure: Optional[str] = None


@dataclass(frozen=True)
class SplitInputs:
    """What the heatmap draws with. ``splits``: the stored calendar of every symbol that has one (any age);
    ``missing``: ``{symbol: why}`` for a symbol never read successfully whose last check failed; ``checked_at``: the
    last successful read per symbol in ``splits``; ``never_checked``: symbols with no stored calendar."""
    splits: Dict[str, List[date]]
    missing: Dict[str, str]
    checked_at: Dict[str, datetime]
    never_checked: Tuple[str, ...]


# --------------------------------------------------------------------------------------------------------------
# process state
# --------------------------------------------------------------------------------------------------------------

_STATE_LOCK = threading.Lock()                  # the in-memory mirror, the queue, the generation
_FILE_LOCK = threading.Lock()                   # one read-merge-write at a time
_IDLE = threading.Condition(_STATE_LOCK)
_MIRROR: Dict[str, _Entry] = {}
_QUEUE: Deque[str] = deque()
_PENDING: Set[str] = set()                      # queued or in flight
_WORKERS = {"alive": 0}
_GENERATION = {"value": 0}
#: (path, mtime_ns, size) of the file version last merged into the mirror
_SEEN = {"signature": None}
#: file versions already reported as unreadable / malformed (each is warned about once)
_WARNED: Set[Tuple] = set()


def reset_state() -> None:
    """Forget everything held in memory (what a restart does); the file stays. Tests only -- a check in flight keeps
    running."""
    with _STATE_LOCK:
        _MIRROR.clear()
        _QUEUE.clear()
        _PENDING.clear()
        _GENERATION["value"] = 0
        _SEEN["signature"] = None
        _WARNED.clear()


def generation() -> int:
    with _STATE_LOCK:
        return _GENERATION["value"]


def pending(symbols: Iterable[str]) -> Set[str]:
    """The ``symbols`` queued for, or in, a background check."""
    with _STATE_LOCK:
        return {s for s in symbols if s in _PENDING}


def wait_until_idle(timeout_s: float) -> bool:
    """Wait until no check is queued or in flight; False when ``timeout_s`` passed first."""
    ends = time.monotonic() + timeout_s
    with _IDLE:
        while _PENDING or _WORKERS["alive"]:
            left = ends - time.monotonic()
            if left <= 0:
                return False
            _IDLE.wait(left)
        return True


def _view(entry: Optional[_Entry]) -> Tuple:
    """What the heatmap draws for a symbol: its split dates (none known = none) and whether it is "not checked"."""
    if entry is None:
        return (), False
    return tuple(entry.splits or ()), entry.splits is None and entry.failure is not None


def _later(a: Optional[datetime], b: Optional[datetime]) -> bool:
    """``a`` is set and newer than ``b`` (or ``b`` is unset)."""
    return a is not None and (b is None or a > b)


def _merge(old: Optional[_Entry], new: Optional[_Entry]) -> Optional[_Entry]:
    """The newer successful read and the newer failure, each from whichever entry has it."""
    if old is None or new is None:
        return new or old
    ok = new if _later(new.checked_at, old.checked_at) or (new.checked_at == old.checked_at) else old
    bad = new if _later(new.failed_at, old.failed_at) or (new.failed_at == old.failed_at) else old
    return _Entry(splits=ok.splits, checked_at=ok.checked_at, failed_at=bad.failed_at, failure=bad.failure)


def _adopt(entries: Dict[str, _Entry]) -> None:
    """Merge ``entries`` into the mirror (state lock held); bump the generation if a symbol's picture changed."""
    changed = False
    for symbol, entry in entries.items():
        before = _MIRROR.get(symbol)
        merged = _merge(before, entry)
        _MIRROR[symbol] = merged
        changed = changed or _view(before) != _view(merged)
    if changed:
        _GENERATION["value"] += 1


# --------------------------------------------------------------------------------------------------------------
# the file
# --------------------------------------------------------------------------------------------------------------

def _aware(text) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _parse_entry(raw) -> _Entry:
    splits = raw.get("splits")
    checked = raw.get("checked_at")
    failed = raw.get("failed_at")
    failure = raw.get("failure")
    if splits is not None and not isinstance(splits, list):
        raise ValueError("splits is not a list")
    if (splits is None) != (checked is None):
        raise ValueError("splits and checked_at must come together")
    if failure is not None and not isinstance(failure, str):
        raise ValueError("failure is not text")
    return _Entry(splits=None if splits is None else tuple(sorted(date.fromisoformat(d) for d in splits)),
                  checked_at=None if checked is None else _aware(checked),
                  failed_at=None if failed is None else _aware(failed), failure=failure)


def _warn_once(signature, text: str) -> None:
    if signature in _WARNED:
        return
    _WARNED.add(signature)
    logger.warning(text)


def _read_file(path: str) -> Tuple[Dict[str, _Entry], Optional[Tuple]]:
    """``(entries, signature)``; a missing file is empty, an unreadable one is empty and warned about once."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}, None
    except OSError as e:
        _warn_once((path, "stat", str(e)), f"Heatmap splits: cannot read {path} ({type(e).__name__}: {e}); "
                                           f"treated as empty")
        return {}, None
    signature = (path, st.st_mtime_ns, st.st_size)
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        symbols = doc["symbols"]
        if not isinstance(symbols, dict):
            raise ValueError("'symbols' is not an object")
    except Exception as e:  # noqa: BLE001 -- deliberate: a corrupt store must not break the page; it is rewritten
        _warn_once(signature, f"Heatmap splits: {path} is unreadable ({type(e).__name__}: {e}); treated as empty, "
                              f"it is rewritten by the next check")
        return {}, signature
    entries: Dict[str, _Entry] = {}
    bad: List[str] = []
    for symbol, raw in symbols.items():
        try:
            entries[str(symbol)] = _parse_entry(raw)
        except Exception as e:  # noqa: BLE001 -- one malformed entry is dropped (and named), the rest stand
            bad.append(f"{symbol} ({type(e).__name__}: {e})")
    if bad:
        _warn_once((signature, "entries"), f"Heatmap splits: {path}: {len(bad)} malformed entries dropped (checked "
                                           f"again in the background): {', '.join(bad[:10])}")
    return entries, signature


def _entry_json(entry: _Entry) -> Dict:
    out: Dict = {}
    if entry.splits is not None:
        out["splits"] = [d.isoformat() for d in entry.splits]
        out["checked_at"] = entry.checked_at.isoformat()
    if entry.failed_at is not None:
        out["failed_at"] = entry.failed_at.isoformat()
        out["failure"] = entry.failure
    return out


def _reload_if_changed() -> None:
    """Merge the file into the mirror when it changed since it was last merged (another instance's checks)."""
    path = store_path()
    try:
        st = os.stat(path)
        signature = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        signature = None
    with _STATE_LOCK:
        if signature is not None and signature == _SEEN["signature"]:
            return
    with _FILE_LOCK:
        entries, signature = _read_file(path)
        with _STATE_LOCK:
            _adopt(entries)
            _SEEN["signature"] = signature


def _persist() -> None:
    """Read-merge-write: the file's entries merged with the mirror, written atomically. A failed write is logged; the
    mirror keeps the result and the next write carries it."""
    path = store_path()
    with _FILE_LOCK:
        entries, _signature = _read_file(path)
        with _STATE_LOCK:
            _adopt(entries)
            doc = {"version": FILE_VERSION, "symbols": {s: _entry_json(e) for s, e in sorted(_MIRROR.items())}}
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        replaced = False
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=1)
            for attempt in range(_REPLACE_ATTEMPTS):
                try:
                    os.replace(tmp, path)
                    replaced = True
                    break
                except PermissionError:
                    if attempt == _REPLACE_ATTEMPTS - 1:
                        raise
                    time.sleep(_REPLACE_RETRY_S)
            st = os.stat(path)
            with _STATE_LOCK:
                _SEEN["signature"] = (path, st.st_mtime_ns, st.st_size)
        except OSError as e:
            logger.warning(f"Heatmap splits: could not write {path} ({type(e).__name__}: {e}); the result is kept in "
                           f"memory and written with the next check")
        finally:                                # whatever failed (also a non-OSError from json.dump): no temp file left
            if not replaced:
                try:
                    os.remove(tmp)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logger.warning(f"Heatmap splits: could not remove the temp file {tmp} ({type(e).__name__}: {e})")


# --------------------------------------------------------------------------------------------------------------
# the page load's read
# --------------------------------------------------------------------------------------------------------------

def split_inputs(symbols: Iterable[str], *, reload: bool = True) -> SplitInputs:
    """The stored calendars of ``symbols``. ``reload`` first merges the file when it changed (the page load, in a
    worker thread); ``reload=False`` reads memory only (the tab's redraw, on the event loop). Never asks FMP."""
    if reload:
        _reload_if_changed()
    splits: Dict[str, List[date]] = {}
    missing: Dict[str, str] = {}
    checked_at: Dict[str, datetime] = {}
    never: List[str] = []
    with _STATE_LOCK:
        for s in dict.fromkeys(symbols):
            entry = _MIRROR.get(s)
            if entry is not None and entry.splits is not None:
                splits[s] = list(entry.splits)
                checked_at[s] = entry.checked_at
                continue
            never.append(s)
            if entry is not None and entry.failure is not None:
                missing[s] = entry.failure
    return SplitInputs(splits=splits, missing=missing, checked_at=checked_at, never_checked=tuple(never))


# --------------------------------------------------------------------------------------------------------------
# the background check
# --------------------------------------------------------------------------------------------------------------

def _due(entry: Optional[_Entry], now: datetime) -> bool:
    if entry is None:
        return True
    if _later(entry.failed_at, entry.checked_at) and now - entry.failed_at < timedelta(seconds=FAILURE_COOLDOWN_S):
        return False
    return entry.checked_at is None or now - entry.checked_at >= timedelta(seconds=REFRESH_AFTER_S)


def queue_due(symbols: Iterable[str]) -> int:
    """Queue every one of ``symbols`` that is due for a background check (see the module doc); returns how many were
    newly queued. Never blocks on FMP."""
    _reload_if_changed()
    now = _utcnow()
    with _STATE_LOCK:
        new = [s for s in dict.fromkeys(symbols) if s not in _PENDING and _due(_MIRROR.get(s), now)]
        _QUEUE.extend(new)
        _PENDING.update(new)
        start = max(0, min(min(WORKERS, price_history.MAX_CONCURRENT) - _WORKERS["alive"], len(_QUEUE)))
        _WORKERS["alive"] += start
    for i in range(start):
        threading.Thread(target=_worker, daemon=True, name=f"heatmap-split-check-{i}").start()
    return len(new)


def _memo_key(fmp_symbol: str) -> str:
    from ba2_providers import symbol_info
    return f"{symbol_info._KEY_PREFIX}:stock_split:{fmp_symbol.upper()}"


def _read_calendar(api_key: str, fmp_symbol: str) -> Tuple[date, ...]:
    from ba2_providers import symbol_info
    return tuple(sorted(e.date for e in symbol_info.parse_splits(symbol_info.fetch_splits(api_key, fmp_symbol))))


def _check(symbol: str) -> None:
    """One symbol: read its calendar (memo hit: no slot, no request; otherwise on a shared download slot), store the
    result. Every failure is recorded and logged, never raised."""
    from ba2_providers.fmp_common import FMP_LIVE_CACHE_MISS, fmp_live_cache_get
    from ba2_providers import symbol_info
    from ..core.fmp_live_price import to_fmp_symbol

    fmp_symbol = to_fmp_symbol(symbol)
    try:
        api_key = get_app_setting("FMP_API_KEY")
        if fmp_live_cache_get(_memo_key(fmp_symbol), symbol_info.CACHE_TTL_SECONDS) is not FMP_LIVE_CACHE_MISS:
            days = _read_calendar(api_key or "", fmp_symbol)      # in the memo: no request, no slot
        elif not api_key:
            _record(symbol, None, "FMP_API_KEY is not configured")
            return
        else:
            while True:
                with price_history.download_slot(SLOT_WAIT_S) as slot:
                    if slot:
                        days = _read_calendar(api_key, fmp_symbol)
                        break
    except Exception as e:  # noqa: BLE001 -- deliberate: a failed read is that symbol's recorded failure
        _record(symbol, None, price_history.redact_message(f"the FMP split calendar failed ({type(e).__name__}: {e})"))
        return
    _record(symbol, days, None)


def _record(symbol: str, days: Optional[Tuple[date, ...]], failure: Optional[str]) -> None:
    now = _utcnow()
    if failure is not None:
        logger.warning(f"Heatmap splits: {symbol}: {failure}; checked again after "
                       f"{FAILURE_COOLDOWN_S / 60:.0f} minutes")
        entry = _Entry(splits=None, checked_at=None, failed_at=now, failure=failure)
    else:
        entry = _Entry(splits=days, checked_at=now)
    with _STATE_LOCK:
        _adopt({symbol: entry})
    _persist()


def _worker() -> None:
    try:
        while True:
            with _STATE_LOCK:
                if not _QUEUE:
                    return
                symbol = _QUEUE.popleft()
            try:
                _check(symbol)
            except Exception as e:  # noqa: BLE001 -- a bug here must not kill the worker and strand the queue
                why = price_history.redact_message(f"{type(e).__name__}: {e}")
                logger.error(f"Heatmap splits: the background check of {symbol} failed: {why}", exc_info=True)
            finally:
                with _STATE_LOCK:               # AFTER the result is in the mirror: "not pending" implies "stored"
                    _PENDING.discard(symbol)
                    _IDLE.notify_all()
    finally:
        # Whatever ends this worker (an empty queue, or an error even the handler above raised): its count is
        # released, so the next ``queue_due`` starts a worker for anything still queued.
        with _STATE_LOCK:
            _WORKERS["alive"] -= 1
            _IDLE.notify_all()
