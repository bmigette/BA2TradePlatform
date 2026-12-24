"""Stock splits of the whole market, 10 days back and 14 ahead, from ONE FMP request a day (``stock_split_calendar``).

WHY. The app's per-symbol calendars (``split_calendar_store``) keep dates without ratios and cost one request per held symbol. The
handling of a split of an open position (``core.split_day``) has to know date AND ratio before the first session after it.

``events(symbols)`` reads memory, or the file when it changed; it never asks FMP. ``refresh_if_due()`` starts one background read
when the stored one is from an earlier New York day; a failed read is tried again after ``RETRY_S``. The file is
``<CACHE_FOLDER>/heatmap/split_announcements.json`` (one folder per instance, or shared: the newest read wins).
"""
import json
import math
import os
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, Optional

from ba2_common.config import get_app_setting

from ..logger import logger
from ._json_file import write_atomically

LOOK_BACK_DAYS = 10
LOOK_AHEAD_DAYS = 14
RETRY_S = 15 * 60.0

_LOCK = threading.Lock()
_STATE = {"read_at": None, "splits": {}, "signature": None, "failed_at": None, "running": False}


def reset_state() -> None:
    """What a restart does. Tests only."""
    with _LOCK:
        _STATE.update(read_at=None, splits={}, signature=None, failed_at=None, running=False)


def store_path() -> str:
    from .. import config                       # at call time: main.py overrides CACHE_FOLDER after import
    return os.path.join(config.CACHE_FOLDER, "heatmap", "split_announcements.json")


def _load() -> None:
    path = store_path()
    try:
        stat = os.stat(path)
        signature = (path, stat.st_mtime_ns, stat.st_size)
        if signature == _STATE["signature"]:
            return
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        read_at = datetime.fromisoformat(doc["read_at"])
        splits = {s: {date.fromisoformat(d): float(r) for d, r in days.items()} for s, days in doc["splits"].items()}
    except FileNotFoundError:
        return
    except Exception as e:  # noqa: BLE001 -- an unreadable file is read again from FMP, and rewritten
        logger.warning(f"Split announcements: {path} is unreadable ({type(e).__name__}: {e}); asked again")
        return
    with _LOCK:
        _STATE["signature"] = signature
        if _STATE["read_at"] is None or read_at > _STATE["read_at"]:
            _STATE.update(read_at=read_at, splits=splits)


def events(symbols: Iterable[str]) -> Dict[str, Dict[date, float]]:
    """``{symbol: {day: new shares per old share}}`` for those of ``symbols`` with a split in the stored window."""
    from ..core.fmp_live_price import to_fmp_symbol
    _load()
    with _LOCK:
        splits = _STATE["splits"]
        found = {s: splits.get(to_fmp_symbol(s).upper()) for s in symbols} if splits else {}
    return {s: dict(days) for s, days in found.items() if days}


def _parse(rows) -> Dict[str, Dict[date, float]]:
    if not isinstance(rows, list):
        raise ValueError(f"unexpected answer: {str(rows)[:120]}")
    out: Dict[str, Dict[date, float]] = {}
    for row in rows:
        try:
            ratio = float(row["numerator"]) / float(row["denominator"])
            day, symbol = date.fromisoformat(str(row["date"])[:10]), str(row["symbol"]).upper()
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
        if ratio > 0 and math.isfinite(ratio):
            out.setdefault(symbol, {})[day] = ratio
    return out


def refresh(now: datetime) -> bool:
    """One request, stored. False (logged) when it failed."""
    from ba2_providers.fmp_common import fmp_http_get
    from ..core.allocator_split_basis import trading_day
    from . import price_history
    today = trading_day(now)
    try:
        with price_history.background_slot():
            rows = fmp_http_get("https://financialmodelingprep.com/api/v3/stock_split_calendar",
                                {"from": (today - timedelta(days=LOOK_BACK_DAYS)).isoformat(),
                                 "to": (today + timedelta(days=LOOK_AHEAD_DAYS)).isoformat(),
                                 "apikey": get_app_setting("FMP_API_KEY")},
                                endpoint="stock_split_calendar", timeout=60).json()
        splits = _parse(rows)
    except Exception as e:  # noqa: BLE001 -- the per-symbol calendars still answer; asked again after RETRY_S
        with _LOCK:
            _STATE["failed_at"] = now
        logger.error(f"Split announcements could not be read: {price_history.redact_message(f'{type(e).__name__}: {e}')}")
        return False
    with _LOCK:
        _STATE.update(read_at=now, splits=splits, failed_at=None)
    logger.info(f"Split announcements read: {sum(map(len, splits.values()))} split(s) of {len(splits)} symbol(s)")
    try:
        write_atomically(store_path(), {"read_at": now.isoformat(), "splits": {
            s: {d.isoformat(): r for d, r in sorted(days.items())} for s, days in sorted(splits.items())}},
            retry_s=0.05, what="Split announcements")
    except OSError as e:
        logger.warning(f"Split announcements could not be stored: {e}")
    return True


def _due(now: datetime) -> bool:
    from ..core.allocator_split_basis import trading_day
    failed, read = _STATE["failed_at"], _STATE["read_at"]
    if _STATE["running"] or (failed is not None and (now - failed).total_seconds() < RETRY_S):
        return False
    return read is None or trading_day(read) < trading_day(now)


def refresh_if_due(now: Optional[datetime] = None) -> None:
    """At most one background request per New York day. Returns at once."""
    now = now or datetime.now(timezone.utc)
    _load()
    with _LOCK:
        if not _due(now) or not get_app_setting("FMP_API_KEY"):
            return
        _STATE["running"] = True

    def work():
        try:
            refresh(now)
        finally:
            with _LOCK:
                _STATE["running"] = False
    threading.Thread(target=work, name="split-announcements", daemon=True).start()
