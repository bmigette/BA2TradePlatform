"""The Overview heatmap's reference closes, kept on disk: a page load draws from them and never waits for a vendor.

WHY. Every heatmap tile is measured against the daily close of a reference session (``ui.utils.position_heatmap.
reference_session``). After a restart, in market hours, reading those closes again from the history provider meant
one FMP request per symbol into HTTP 429s, and the page waited for them. A FINISHED session's close never changes, so
a close read once is kept with no TTL.

WHAT. One JSON file per instance, ``<CACHE_FOLDER>/heatmap/reference_closes.json`` (the folder is read at CALL time:
``main.py`` sets ``config.CACHE_FOLDER`` from ``--cache-folder`` after this module is imported)::

    {"version": 1,
     "sources": {"fmp:1a2b3c4d5e6f7a8b": {                 # the account's history source (services.position_heatmap.
                                                           # _history_source: registry name + a HASH of its settings)
         "AAPL": {"2026-11-28": {"close": 278.85,          # the session's close, as that source gave it
                                 "fetched_at": "2026-12-01T14:43:32+00:00",   # when it was read (UTC)
                                 "origin": "quote"}}}}}    # "quote" (FMP /quote previousClose) or "history"

  * ``put(source, {symbol: {day: close}}, fetched_at, origin)`` -- stores closes of sessions that had FINISHED when
    they were read (a forming bar is never stored), positive and finite only; per (source, symbol, day) the newer read
    wins. In memory at once; written at once, or -- ``persist=False``, the background loader -- by the next
    ``flush()`` (one read-merge-write per loader round).
  * ``read(source, symbols, splits, now)`` -- the stored closes, EXCEPT across a split: a close dated before a split
    that has taken effect (its first session opened by ``now``) and read before that split is not used (the history is
    split-adjusted as of its read) -- the caller then reads it again, and the newer read replaces it.

THE FILE. Written atomically (``_json_file.write_atomically``) under a process lock, read-merge-write, so two instances
sharing the folder keep each other's closes. A corrupt or unreadable file is logged ONCE (per version of the file) and
read as empty; the next write replaces it. A failed write is a WARNING: the closes stay in memory and go out with the
next write. Every write drops closes older than ``KEEP_DAYS`` (from the file AND memory; a symbol or source left with
none goes too), and the first write of the process removes temp files older than an hour from the folder (left by a
crash). Nothing secret is stored: the source key is a hash."""
import json
import math
import os
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ba2_common.core.market_calendar import nyse_regular_sessions, regular_session_close_utc

from ..logger import logger
from ._json_file import sweep_stale_temp_files, write_atomically

FILE_VERSION = 1
#: A close older than this (from the write's ``fetched_at``) is dropped: no heatmap period reaches back that far.
KEEP_DAYS = 400
_SUBDIR = "heatmap"
_FILE = "reference_closes.json"
_REPLACE_RETRY_S = 0.05
#: A temp file older than this in the store folder is a crash's leftover.
STALE_TEMP_S = 3600.0


def store_path() -> str:
    from .. import config                       # at call time: main.py overrides CACHE_FOLDER after import
    return os.path.join(config.CACHE_FOLDER, _SUBDIR, _FILE)


@dataclass(frozen=True)
class _Close:
    close: float
    fetched_at: datetime
    origin: str


#: source -> symbol -> ISO day -> close
_Mirror = Dict[str, Dict[str, Dict[str, _Close]]]

_STATE_LOCK = threading.Lock()
_FILE_LOCK = threading.Lock()
_MIRROR: _Mirror = {}
_SEEN = {"signature": None}
_WARNED: Set[Tuple] = set()
#: closes taken into memory and not written yet; whether this process has swept the folder's stale temp files
_DIRTY = {"value": False}
_SWEPT = {"done": False}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def reset_state() -> None:
    """Forget everything held in memory (what a restart does); the file stays. Tests only."""
    with _STATE_LOCK:
        _MIRROR.clear()
        _SEEN["signature"] = None
        _WARNED.clear()
        _DIRTY["value"] = False
        _SWEPT["done"] = False


def _positive(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and value > 0 else None


def _adopt(entries: _Mirror) -> None:
    """Merge ``entries`` into the mirror (state lock held): per day, the newer read wins."""
    for source, symbols in entries.items():
        mine = _MIRROR.setdefault(source, {})
        for symbol, days in symbols.items():
            held = mine.setdefault(symbol, {})
            for day, close in days.items():
                if day not in held or close.fetched_at > held[day].fetched_at:
                    held[day] = close


# --------------------------------------------------------------------------------------------------------------
# the file
# --------------------------------------------------------------------------------------------------------------

def _aware(text) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _parse_close(raw) -> _Close:
    close = _positive(raw["close"])
    if close is None:
        raise ValueError("close is not a positive number")
    origin = raw["origin"]
    if not isinstance(origin, str):
        raise ValueError("origin is not text")
    return _Close(close=close, fetched_at=_aware(raw["fetched_at"]), origin=origin)


def _warn_once(signature, text: str) -> None:
    if signature in _WARNED:
        return
    _WARNED.add(signature)
    logger.warning(text)


def _read_file(path: str) -> Tuple[_Mirror, Optional[Tuple]]:
    """``(entries, signature)``; a missing file is empty, an unreadable one is empty and warned about once."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}, None
    except OSError as e:
        _warn_once((path, "stat", str(e)), f"Heatmap closes: cannot read {path} ({type(e).__name__}: {e}); "
                                           f"treated as empty")
        return {}, None
    signature = (path, st.st_mtime_ns, st.st_size)
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        sources = doc["sources"]
        if not isinstance(sources, dict):
            raise ValueError("'sources' is not an object")
    except Exception as e:  # noqa: BLE001 -- deliberate: a corrupt store must not break the page; it is rewritten
        _warn_once(signature, f"Heatmap closes: {path} is unreadable ({type(e).__name__}: {e}); treated as empty, "
                              f"it is rewritten by the next read")
        return {}, signature
    entries: _Mirror = {}
    bad: List[str] = []
    for source, symbols in sources.items():
        if not isinstance(symbols, dict):
            bad.append(f"{source} (not an object)")
            continue
        for symbol, days in symbols.items():
            try:
                parsed = {date.fromisoformat(day).isoformat(): _parse_close(raw) for day, raw in days.items()}
            except Exception as e:  # noqa: BLE001 -- one malformed symbol is dropped (and named), the rest stand
                bad.append(f"{symbol} ({type(e).__name__}: {e})")
                continue
            entries.setdefault(str(source), {})[str(symbol)] = parsed
    if bad:
        _warn_once((signature, "entries"), f"Heatmap closes: {path}: {len(bad)} malformed entries dropped (read "
                                           f"again in the background): {', '.join(bad[:10])}")
    return entries, signature


def _reload_if_changed() -> None:
    """Merge the file into the mirror when it changed since it was last merged (another instance's reads)."""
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


def _prune(keep_from: date) -> None:
    """(state lock held) Drop closes dated before ``keep_from``, then symbols and sources left with none."""
    cutoff = keep_from.isoformat()
    for source in list(_MIRROR):
        symbols = _MIRROR[source]
        for symbol in list(symbols):
            days = symbols[symbol]
            for day in [d for d in days if d < cutoff]:
                del days[day]
            if not days:
                del symbols[symbol]
        if not symbols:
            del _MIRROR[source]


def _doc() -> Dict:
    return {"version": FILE_VERSION, "sources": {
        source: {symbol: {day: {"close": c.close, "fetched_at": c.fetched_at.isoformat(), "origin": c.origin}
                          for day, c in sorted(days.items())}
                 for symbol, days in sorted(symbols.items())}
        for source, symbols in sorted(_MIRROR.items())}}


def _persist() -> None:
    """Read-merge-write, pruned to ``KEEP_DAYS``. A failed write is a WARNING; the mirror keeps the closes (still
    marked unwritten) and the next write carries them."""
    path = store_path()
    with _FILE_LOCK:
        if not _SWEPT["done"]:
            _SWEPT["done"] = True
            sweep_stale_temp_files(os.path.dirname(path), STALE_TEMP_S, what="Heatmap closes")
        entries, _signature = _read_file(path)
        with _STATE_LOCK:
            _adopt(entries)
            _prune((_utcnow() - timedelta(days=KEEP_DAYS)).date())
            doc = _doc()
            _DIRTY["value"] = False
        try:
            write_atomically(path, doc, retry_s=_REPLACE_RETRY_S, what="Heatmap closes")
            st = os.stat(path)
            with _STATE_LOCK:
                _SEEN["signature"] = (path, st.st_mtime_ns, st.st_size)
        except OSError as e:
            with _STATE_LOCK:
                _DIRTY["value"] = True
            logger.warning(f"Heatmap closes: could not write {path} ({type(e).__name__}: {e}); the closes are kept "
                           f"in memory and written with the next read")


def flush() -> None:
    """Write what ``put(..., persist=False)`` took into memory since the last write (nothing to write: no-op)."""
    with _STATE_LOCK:
        if not _DIRTY["value"]:
            return
    _persist()


# --------------------------------------------------------------------------------------------------------------
# the API
# --------------------------------------------------------------------------------------------------------------

def _finished(day: date, fetched_at: datetime) -> bool:
    try:
        return regular_session_close_utc(day) <= fetched_at
    except ValueError:                          # not a regular session: no close of its own
        return False


def put(source: str, closes: Mapping[str, Mapping[date, float]], *, fetched_at: datetime, origin: str,
        persist: bool = True) -> int:
    """Store ``{symbol: {session day: close}}`` read from ``source`` at ``fetched_at`` (tz-aware); returns how many
    closes were taken. A session that had not finished at ``fetched_at``, or a close that is not a finite positive
    number, is not stored. ``persist=False``: memory now, the file at the next ``flush()``."""
    taken: Dict[str, Dict[str, _Close]] = {}
    for symbol, days in closes.items():
        for day, value in days.items():
            close = _positive(value)
            if close is None or not _finished(day, fetched_at):
                continue
            taken.setdefault(symbol, {})[day.isoformat()] = _Close(close=close, fetched_at=fetched_at, origin=origin)
    if not taken:
        return 0
    with _STATE_LOCK:
        _adopt({source: taken})
        _DIRTY["value"] = True
    if persist:
        _persist()
    return sum(len(days) for days in taken.values())


def closes_from(source: str, symbol: str, origin: str) -> Dict[str, float]:
    """``{ISO day: close}`` of ``symbol`` stored for ``source`` whose latest read came from ``origin`` (memory)."""
    with _STATE_LOCK:
        days = dict(_MIRROR.get(source, {}).get(symbol, {}))
    return {day: c.close for day, c in days.items() if c.origin == origin}


def _effective_from(split_day: date) -> Optional[datetime]:
    """When ``split_day``'s split takes effect: the open of the first regular session on or after it."""
    sessions = nyse_regular_sessions(split_day, split_day + timedelta(days=10))
    return sessions[0][0] if sessions else None


def read(source: str, symbols: Iterable[str], splits: Mapping[str, Sequence[date]], now: datetime, *,
         reload: bool = True) -> Dict[str, Dict[str, float]]:
    """``{symbol: {ISO day: close}}`` stored for ``source`` (a symbol with none is absent). ``splits``: each symbol's
    split dates (the split calendar). ``reload`` first merges the file when it changed (a worker thread);
    ``reload=False`` reads memory only (the tab's redraw, on the event loop)."""
    if reload:
        _reload_if_changed()
    with _STATE_LOCK:
        held = {s: dict(_MIRROR.get(source, {}).get(s, {})) for s in dict.fromkeys(symbols)}
    out: Dict[str, Dict[str, float]] = {}
    for symbol, days in held.items():
        cutoffs = []
        for split_day in splits.get(symbol) or ():
            effective = _effective_from(split_day)
            if effective is not None and effective <= now:
                cutoffs.append((split_day.isoformat(), effective))
        usable = {day: c.close for day, c in days.items()
                  if not any(day < split_iso and c.fetched_at < effective for split_iso, effective in cutoffs)}
        if usable:
            out[symbol] = usable
    return out
