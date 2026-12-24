"""Shared helpers for Financial Modeling Prep (FMP) data providers.

FMP returns rate-limit / API errors as **HTTP 200 with a JSON dict body** such
as ``{"Error Message": "Limit Reach."}`` instead of a proper error status code.
Providers that assume a list then crash when they slice/index the dict
(``unhashable type: 'slice'`` or ``KeyError: 0``).

``fmp_list_call`` wraps an FMP call and guarantees a list result:

* list           -> returned as-is
* ``[]``         -> ``[]`` (legitimate "no data"; fmpsdk returns it for an empty body)
* ``None``       -> a FAILED call: fmpsdk swallows timeouts, connection errors, HTML 5xx bodies
  and JSON errors and returns ``None``. Retried ONCE after a short pause, then ``FMPNoAnswer``
* error dict     -> retried with backoff, then ``FMPError`` (raw payload logged)
* unexpected dict -> ``FMPError`` immediately (raw payload logged, no retry)

``fmp_json_call`` is the same guarantee for the direct HTTP reads (``fmp_http_get(...).json()``).
"""

import contextvars
import os as _os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, List, Optional

import requests

from ba2_common.core.failure_modes import VendorUnavailable
from ba2_common.logger import logger

import re as _re

_APIKEY_RE = _re.compile(r"""(?i)((?:api_?key|apikey)(?:=|['"]?\s*:\s*['"]?))[^&\s'",)}]+""")


def redact(text: Any) -> str:
    """``text`` with every ``apikey=...`` / ``'apikey': '...'`` value replaced by ``***`` (request URLs, params dicts and requests'
    exception messages all carry the key).  Use it on ANY log line or error message that can embed a URL or params."""
    return _APIKEY_RE.sub(r"\1***", str(text))


# --- backtest cache freeze -------------------------------------------------
# When frozen, every TTLCache treats already-stored entries as NON-expiring for the
# duration. A long backtest (wall-clock longer than the 15-min FMP TTL) would otherwise
# let an entry expire mid-run and re-fetch the SAME per-symbol full-history payload many
# times. Each FMP cache is keyed by symbol and stores the full history; the no-lookahead
# as_of filtering runs after the fetch, so reusing one fetch across all as_of dates is
# correct. The LIVE path never enters frozen mode, so it keeps normal TTL expiry.
# THREAD-LOCAL freeze/hermetic state. These were module GLOBALS, which is unsafe when several
# backtests run as THREADS in one process (e.g. the re-run worker pool / the main task queue):
# one run's ``frozen_ttl_cache()``/``hermetic_fmp_history()`` exit would reset the flag to False
# WHILE a concurrent run was still going, dropping it out of frozen/hermetic mode mid-run — so its
# ``fmp_history_disk_cached`` calls silently became LIVE passthroughs (thousands of network fetches,
# minutes of grind, non-hermetic). Per-thread state isolates concurrent runs. The GA's PROCESS pool
# was unaffected (separate globals per process); this generalises the guarantee to threaded runs.
_tls = threading.local()


def _is_ttl_frozen() -> bool:
    return getattr(_tls, "ttl_frozen", False)


def _is_hermetic_fmp_history() -> bool:
    return getattr(_tls, "hermetic_fmp_history", False)


def set_ttl_frozen(frozen: bool) -> None:
    """Set the (thread-local) TTLCache freeze flag. Prefer the ``frozen_ttl_cache()`` context
    manager; this setter exists for explicit teardown in tests."""
    _tls.ttl_frozen = bool(frozen)


@contextmanager
def frozen_ttl_cache():
    """Within this context every ``TTLCache`` entry is non-expiring (one fetch per key for
    the whole backtest). Per-thread + restores the prior flag on exit (re-entrant + concurrency
    safe — a sibling thread's run never clobbers this thread's freeze state)."""
    prev = _is_ttl_frozen()
    _tls.ttl_frozen = True
    try:
        yield
    finally:
        _tls.ttl_frozen = prev


# --- hermetic FMP-history (backtest) ---------------------------------------
# A backtest must run from PRE-WARMED caches only — ZERO network fetches. OHLCV already enforces
# this (BacktestCacheMiss). When hermetic is on, ``fmp_history_disk_cached`` serves an existing
# per-symbol file (ignoring age — historical data doesn't go stale) and RAISES on a miss instead
# of silently network-fetching mid-run. Prewarm / fetch-cache run WITHOUT hermetic so they can
# populate the cache. Separate from the freeze flag because prewarm also freezes (to write disk).
class FMPHistoryCacheMiss(RuntimeError):
    """A per-symbol FMP history was absent from the cache during a hermetic backtest.

    Means a required dataset wasn't pre-warmed. The run aborts loudly (no live fetch) so the
    gap is fixed via ``ba2-test prewarm`` rather than silently network-fetching / skipping.
    """


@contextmanager
def hermetic_fmp_history():
    """Within this context ``fmp_history_disk_cached`` never network-fetches: a cache miss raises
    ``FMPHistoryCacheMiss``. The backtest run enters this; prewarm/fetch-cache do NOT. Per-thread
    (concurrency safe — a sibling backtest thread never drops this thread out of hermetic mode)."""
    prev = _is_hermetic_fmp_history()
    _tls.hermetic_fmp_history = True
    try:
        yield
    finally:
        _tls.hermetic_fmp_history = prev


# --- persist-empty sentinel (prewarm) --------------------------------------
# Normally a falsy FMP payload (None/[]/{}) is NOT cached (it could be a transient hiccup, and we
# want a retry next run). But that makes a symbol FMP genuinely has NO data for (a baby bond /
# preferred / note with no earnings, e.g. BNH) indistinguishable from one that was never warmed:
# both leave NO file, so the next hermetic read reports "not pre-warmed". When this flag is on
# (PREWARM only — fmp_list_call RAISES on real FMP errors, so a falsy result here is a genuine
# "no data"), a genuine empty IS persisted as an EMPTY-LIST SENTINEL ``[]``. Then a sentinel file
# means "checked, FMP has nothing" (no signal, NO error) while an ABSENT file still means "never
# warmed" -> fatal in a hermetic backtest. This keeps fail-loud for real prewarm gaps.
_PERSIST_EMPTY_SENTINEL = False


# --- hermetic miss policy --------------------------------------------------
# A missing per-symbol history used to raise, which FAILED THE WHOLE TRIAL. Measured on the
# goal2020 grid: ONE symbol (OP, never prewarmed) killed 77 trials across three jobs, and because
# a failed trial is scored at the always-worst sentinel, the GA was taught to avoid every screener
# region containing that symbol -- a selection bias produced by a missing file.
#
# So the policy is two-tier, and the tiers answer different questions:
#
#   1 symbol missing  -> a data gap for ONE instrument. Skip it (empty history = no signal, the
#                        same thing an empty-sentinel file means) and let the trial stand. Logged
#                        ONCE per symbol so it is visible without flooding.
#   N symbols missing -> the PREWARM ITSELF is broken. Every trial is now scoring a crippled
#                        universe, so finishing 8 generations produces a confidently wrong answer.
#                        Raise: _trial_worker marks FMPHistoryCacheMiss fatal, and the handler
#                        aborts the job immediately.
#
# Counted in DISTINCT SYMBOLS, not miss events: one symbol missed 77 times is one gap, whereas ten
# different symbols is a systematically incomplete cache. Per-process (each trial worker is its own
# process), which is the right scope -- the question is whether THIS run's cache is sound.
_HERMETIC_MISS_LIMIT = int(_os.environ.get("BA2_PREWARM_MISS_LIMIT") or 10)
_hermetic_misses: set = set()


def hermetic_miss_symbols() -> set:
    """Distinct ``namespace/symbol`` histories skipped this process (diagnostics/tests)."""
    return set(_hermetic_misses)


def reset_hermetic_misses() -> None:
    """Clear the miss registry AND the memoized empties it produced, between runs.

    Both halves matter. ``_record_hermetic_miss`` returns ``[]``, which the in-process history memo
    then caches — so on a second run the memo would serve that empty WITHOUT going through the
    recorder, the symbol would never be re-registered, and the abort counter would under-count a
    cache that is still just as broken. Dropping the memo entries keeps the registry an honest
    picture of THIS run.
    """
    for key in _hermetic_misses:
        ns, _, sym = key.partition("/")
        _HISTORY_MEM_CACHE.invalidate(f"{ns}__{sym.upper()}")
    _hermetic_misses.clear()


def _record_hermetic_miss(namespace: str, symbol: str):
    """Register a hermetic cache miss, then skip the symbol -- or abort once too many are missing."""
    import logging as _logging

    key = f"{namespace}/{symbol}"
    first_time = key not in _hermetic_misses
    _hermetic_misses.add(key)

    if len(_hermetic_misses) >= _HERMETIC_MISS_LIMIT:
        missing = ", ".join(sorted(_hermetic_misses)[:20])
        raise FMPHistoryCacheMiss(
            f"{len(_hermetic_misses)} distinct fmp_history datasets are not pre-warmed "
            f"(limit {_HERMETIC_MISS_LIMIT}) — the cache is incomplete, so every trial is scoring "
            f"a crippled universe. Aborting instead of finishing the search. Missing: {missing}. "
            f"Run `ba2-test prewarm` for this universe, then re-run."
        )

    if first_time:
        # WARNING so it survives the optimizer's logging.disable(INFO); once per symbol per
        # process, so a persistent gap is visible without one line per bar.
        _logging.getLogger(__name__).warning(
            "fmp_history '%s' not pre-warmed — DISABLING this symbol for the run (%d/%d before "
            "abort). Run `ba2-test prewarm` to close the gap.",
            key, len(_hermetic_misses), _HERMETIC_MISS_LIMIT)
    return []


@contextmanager
def persist_empty_sentinel():
    """Within this context a genuinely-empty FMP history is cached as ``[]`` (prewarm sentinel).
    Used by ``ba2-test prewarm`` so no-data symbols don't perpetually look 'not pre-warmed'.

    PROCESS-WIDE on purpose, and it has to stay that way: ``run_prewarm`` enters this on the
    SUBMITTING thread and relies on the flag reaching its ``ThreadPoolExecutor`` workers (the
    freeze flag next to it is thread-local, which is exactly why that one needs an
    ``initializer``). Anything that must NOT reach sibling threads uses
    :func:`thread_persist_empty_sentinel` instead.
    """
    global _PERSIST_EMPTY_SENTINEL
    prev = _PERSIST_EMPTY_SENTINEL
    _PERSIST_EMPTY_SENTINEL = True
    try:
        yield
    finally:
        _PERSIST_EMPTY_SENTINEL = prev


@contextmanager
def thread_persist_empty_sentinel(enabled: bool = True):
    """Sentinel semantics for THIS THREAD ONLY, overriding the process-wide flag.

    The warm worker runs inside the LIVE trading process, where the process-global
    :func:`persist_empty_sentinel` would be a shared mutation: a concurrent backtest thread
    (frozen, so it does reach the persist branch) would start writing ``[]`` sentinels it never
    asked for, and "checked, FMP has nothing" is a claim only a deliberate warm may make. Spec
    section 9: "process-global empty-sentinel flags must not leak into concurrent live work."

    The override is consulted BEFORE the global (see ``_persist_empty_sentinel_enabled``), so a
    warm thread can also turn the sentinel OFF inside a process that turned it on.
    """
    prev = getattr(_tls, "persist_empty_sentinel", None)
    _tls.persist_empty_sentinel = bool(enabled)
    try:
        yield
    finally:
        _tls.persist_empty_sentinel = prev


def _persist_empty_sentinel_enabled() -> bool:
    """Whether a genuine empty is persisted as the ``[]`` sentinel right now.

    This thread's explicit override wins; otherwise the process-wide prewarm flag.
    """
    override = getattr(_tls, "persist_empty_sentinel", None)
    if override is not None:
        return override
    return _PERSIST_EMPTY_SENTINEL


# --- live-only short-TTL cache for SETTINGS-INDEPENDENT bulk fetches --------
# The mirror image of fmp_history_disk_cached below: that one is BACKTEST-only (gated ON the
# freeze flag) and long-lived on disk; this one is LIVE-only (gated OFF it) and short-lived in
# memory. Together they cover both paths without either interfering with the other.
#
# Why (2026-08-06): a `screener` instrument-selection expert runs StockScreener on EVERY analysis
# cycle, and each run pulls the whole market before evaluating a single threshold —
# available-traded/list, the PAGINATED delisted-companies list, then quote + historical-price-full
# for the entire universe in chunks. With 16 such live instances (8 FMPRating, 4
# FMPEarningsDrift, 4 FMPInsiderClusterBuy) that is the same multi-thousand-call sweep repeated
# per instance per cycle. It exhausted the FMP daily quota on 2026-08-05 22:57 and still returns
# 429s on available-traded / delisted-companies.
#
# It is SAFE to share those payloads across instances because NONE of the screener settings reach
# FMP: the queries carry only {apikey}, {apikey,page} or {apikey,from,to}. market_cap_min,
# relative_volume_min, weinstein_stage2_only, price_drop_* and max_stocks are all applied AFTER
# the fetch, in local filtering. So every instance is asking for identical data and filtering it
# differently — exactly the shape a shared cache is for.
_FMP_LIVE_BULK_TTL_S = 6 * 3600.0     # market-structure lists: change at most daily
_FMP_LIVE_QUOTE_TTL_S = 900.0         # quotes: 15 min, matching the existing FMP TTL convention
# ONE CACHE PER DISTINCT TTL, keyed by ttl_seconds. TTLCache fixes its expiry window at
# CONSTRUCTION (``self._clock() + self._ttl``), so a single shared instance would hand every
# caller whichever TTL happened to construct it first. In a screen the 6h lifecycle map is
# fetched BEFORE the quotes, so one shared cache would have pinned live quotes for six hours.
_LIVE_BULK_CACHES: dict = {}          # built lazily so the TTLCache class below is defined first
_LIVE_BULK_CACHES_LOCK = threading.Lock()


def fmp_live_cached(key: str, fetch_fn: Callable[[], Any],
                    ttl_seconds: float = _FMP_LIVE_BULK_TTL_S) -> Any:
    """Memoize a settings-INDEPENDENT live fetch for *ttl_seconds*, shared across callers.

    Passthrough in a frozen (backtest) run: backtests must keep taking the hermetic disk path,
    and a frozen TTLCache never expires, which would pin a live-shaped payload for the whole run.

    ``key`` must capture everything that varies the RESPONSE (endpoint + symbols + date window)
    and nothing that varies only the caller's later filtering.
    """
    if _is_ttl_frozen():
        return fetch_fn()
    return _live_bulk_cache(ttl_seconds).get_or_call(key, fetch_fn)


#: Returned by ``fmp_live_cache_get`` when a key is absent. A sentinel rather than
#: ``None`` because ``None`` is a legitimate cached value for a symbol the provider
#: has nothing for, and treating that as a miss re-fetches it on every screen.
FMP_LIVE_CACHE_MISS = object()


def _live_bulk_cache(ttl_seconds: float):
    """The shared TTLCache for one TTL, created on first use. Internal."""
    with _LIVE_BULK_CACHES_LOCK:
        cache = _LIVE_BULK_CACHES.get(ttl_seconds)
        if cache is None:
            cache = _LIVE_BULK_CACHES[ttl_seconds] = TTLCache(ttl_seconds)
    return cache


def fmp_live_cache_enabled() -> bool:
    """Whether the live memo is in play at all -- i.e. this is NOT a frozen backtest.

    Exposed so a caller can decide whether a caching-shaped strategy is worth adopting.
    The screener widens its fetch window to share one payload across passes, which pays
    for itself only if the payload can be reused; in a frozen run the memo is inert, so
    the wider window would be extra bytes bought for nothing.
    """
    return not _is_ttl_frozen()


def fmp_live_cache_get(key: str, ttl_seconds: float = _FMP_LIVE_BULK_TTL_S):
    """Read a live-cache entry WITHOUT fetching. ``FMP_LIVE_CACHE_MISS`` when absent.

    ``fmp_live_cached`` fetches on a miss, which is right for one payload and wrong
    for a BATCHED endpoint: to keep batching you must first know which members are
    missing, and asking through get_or_call would fetch them one at a time. This is
    the read half of that; ``fmp_live_cache_put`` is the write half.

    A frozen (backtest) run always reports a miss, so the hermetic disk path is
    reached exactly as before and nothing a backtest does is served from a live memo.
    """
    if _is_ttl_frozen():
        return FMP_LIVE_CACHE_MISS
    cache = _live_bulk_cache(ttl_seconds)
    with cache._lock:                                    # noqa: SLF001 - same module
        item = cache._store.get(key)                     # noqa: SLF001
        if item is not None and cache._clock() < item[1]:  # noqa: SLF001
            return item[0]
    return FMP_LIVE_CACHE_MISS


def fmp_live_cache_put(key: str, value, ttl_seconds: float = _FMP_LIVE_BULK_TTL_S) -> None:
    """Store one entry a batched fetch produced. No-op in a frozen (backtest) run."""
    if _is_ttl_frozen():
        return
    cache = _live_bulk_cache(ttl_seconds)
    with cache._lock:                                    # noqa: SLF001 - same module
        cache._store[key] = (value, cache._clock() + cache._ttl)   # noqa: SLF001


# --- backtest-only disk cache for per-symbol FMP history payloads -----------
# A spawned GA optimization worker pool starts each worker with EMPTY module-level TTLCaches,
# so every fresh worker re-fetches the same per-symbol full-history payloads from FMP — the
# dominant cost of an optimization grid (~26s/symbol; minutes per fresh worker). These
# histories are time-invariant PAST data, so we persist them to disk (keyed by symbol): every
# worker/trial then reads from disk instead of the network. Gated on the freeze flag so it is
# BACKTEST-ONLY — the live analysis path (never frozen) always pulls fresh from the FMP API.
_FMP_HISTORY_DISK_MAX_AGE_DAYS = 7.0


def _fmp_history_cache_dir() -> str:
    import os as _os
    import ba2_common.config as _cfg  # read at call time so tests that rebind CACHE_FOLDER win
    return _os.path.join(_cfg.CACHE_FOLDER, "fmp_history")


def fmp_history_disk_cached(namespace: str, symbol: str, fetch_fn: Callable[[], Any],
                            max_age_days: float = _FMP_HISTORY_DISK_MAX_AGE_DAYS,
                            *, retain: bool = True) -> Any:
    """Disk-persist a per-symbol FMP *history* payload so spawned backtest workers read it from
    disk instead of re-fetching from FMP.

    BACKTEST-ONLY: when the TTL freeze flag is NOT set (the live path) this is a straight
    passthrough to ``fetch_fn`` — live analysis always hits the live API. Keyed by
    ``(namespace, symbol)`` as JSON under ``CACHE_FOLDER/fmp_history``; reused if younger than
    ``max_age_days`` (past-data histories rarely change; a week balances reuse vs picking up
    newly-published rows). Best-effort: any disk error falls back to a live ``fetch_fn`` so a
    cache problem can never break a run. The atomic tmp+replace write means concurrent workers
    never read a half-written file.

    ``retain=False`` takes the payload WITHOUT pinning it in the in-process memo below. For a
    caller that reads a history once and immediately projects it down to something small, the
    memo is pure cost: measured 2026-09-05 with tracemalloc on one FMPSenateTraderWeight trial,
    ``json/decoder.py`` held 2,465 MB in 44.6M live objects and was still climbing linearly past
    the (flat, 2,145 MB) bar cache -- decoded ``historical_price_full`` payloads for the ~1,800
    tickers the Senate feed discloses, every one of them already reduced to a
    ``{date: open}`` map by its caller. An entry ALREADY memoized is still served from the memo:
    the flag declines to ADD, it never bypasses a hit, so mixing retaining and non-retaining
    callers of the same key cannot produce two different objects.
    """
    if not _is_ttl_frozen():
        return fetch_fn()  # live path: never cache to disk; always pull fresh from the API
    # BACKTEST in-process layer: hold the loaded payload in memory for the (frozen) run so each
    # (namespace, symbol) is read+parsed from disk ONCE per worker, not once per analysis bar.
    # Without this, per-bar experts (insider/earnings/senate/finnhub) re-`json.load`ed the whole
    # per-symbol history every bar — the dominant backtest bottleneck (FMPRating sidestepped it
    # with its own TTLCache; this generalises that to every disk-cached history). Returns the SAME
    # object across calls, so callers' per-row date memoization (e.g. ``_pd``/``_td_memo``) sticks.
    key = f"{namespace}__{symbol.upper()}"
    if not retain:
        hit = _HISTORY_MEM_CACHE.peek(key)
        if hit is not _MISSING:
            return hit
        return _fmp_history_disk_read_or_fetch(namespace, symbol, fetch_fn, max_age_days)
    return _HISTORY_MEM_CACHE.get_or_call(
        key,
        lambda: _fmp_history_disk_read_or_fetch(namespace, symbol, fetch_fn, max_age_days),
    )


#: The Senate expert's daily price store (``historical_price_full__SYM.json``): a list of daily rows
#: ``{"date": "YYYY-MM-DD", "open", "high", "low", "close", "volume"}`` straight from the vendor.
_PRICE_NAMESPACE = "historical_price_full"


def _drop_unfinished_price_rows(symbol: str, payload: Any) -> Any:
    """The same finality rule as the OHLCV parquet writer (``ba2_common.core.ohlcv_final_bars``): a
    row whose session is not final is returned to the caller but NEVER persisted -- the vendor's
    forming bar would otherwise be frozen in this JSON for the 7-day refetch age (and for ever in a
    hermetic backtest). A payload that is not a list of dated rows is persisted unchanged."""
    if not isinstance(payload, list):
        return payload
    import datetime as _dt
    from ba2_common.core import ohlcv_final_bars as _fb
    now = _fb.now_utc()
    horizon = now.date() - _dt.timedelta(days=2)       # older than this is final under every rule
    keep, dropped = [], []
    for row in payload:
        raw = row.get("date") if isinstance(row, dict) else None
        try:
            day = _dt.date.fromisoformat(str(raw)[:10]) if raw else None
        except ValueError:
            day = None
        if day is not None and day > horizon and not _fb.session_is_final(symbol, day, now):
            dropped.append(str(raw)[:10])
        else:
            keep.append(row)
    if dropped:
        logger.info(f"fmp_history {_PRICE_NAMESPACE}__{symbol}: not persisting unfinished daily row(s) {dropped}")
        return keep
    return payload


def _fmp_history_disk_read_or_fetch(namespace: str, symbol: str, fetch_fn: Callable[[], Any],
                                    max_age_days: float) -> Any:
    """Disk read (if fresh) else fetch + persist — the original ``fmp_history_disk_cached`` body,
    now invoked once per (namespace, symbol) per process via the in-process cache above."""
    import json as _json
    import os as _os
    import time as _time

    d = _fmp_history_cache_dir()
    path = _os.path.join(d, f"{namespace}__{symbol.upper()}.json")

    # 1. Disk read (best-effort). A corrupt/unreadable/stale file falls through to a fresh fetch
    #    rather than being served — EXCEPT in hermetic mode, where age is ignored (historical data
    #    doesn't go stale) and a miss raises instead of fetching.
    try:
        if _os.path.exists(path) and (_is_hermetic_fmp_history()
                                      or (_time.time() - _os.path.getmtime(path)) / 86400.0 <= max_age_days):
            with open(path, "r") as fh:
                return _json.load(fh)
    except Exception as e:  # corrupt / partial / unreadable -> re-fetch (or raise, hermetic)
        # NAMED, at WARNING. A silently unreadable cache file re-downloads its payload on
        # every single read, forever, and the only symptom is a provider bill.
        logger.warning(
            f"fmp_history cache file {path} could not be read ({type(e).__name__}: {e}); "
            f"re-fetching it")

    # HERMETIC backtest: NEVER network-fetch — a miss means the data wasn't pre-warmed.
    # ONE missing symbol DISABLES THAT SYMBOL; MANY abort the run. See _record_hermetic_miss.
    if _is_hermetic_fmp_history():
        return _record_hermetic_miss(namespace, symbol)

    # 2. Fetch. Any error PROPAGATES to the caller and is NEVER cached, so the failure is
    #    retried on the next run instead of poisoning the cache with a bad value.
    data = fetch_fn()

    # 3. Persist (best-effort). Normally ONLY a non-empty result is cached — a falsy payload
    #    (None/[]/{}) is left uncached so it's retried next run (and, in hermetic mode, surfaces as
    #    a clear "not pre-warmed" miss). EXCEPTION: under ``persist_empty_sentinel()`` (PREWARM), a
    #    genuine empty is persisted as an EMPTY-LIST SENTINEL ``[]`` — fmp_list_call RAISES on real
    #    FMP errors, so a falsy result here is a true "FMP has no data for this symbol". A sentinel
    #    file then means "checked, no data" (no signal) while an ABSENT file still means "never
    #    warmed" (fatal in a hermetic backtest), so no-data instruments stop looking like prewarm
    #    gaps. The atomic tmp+replace means a concurrent reader never sees a half-written file.
    to_persist = data if data else ([] if _persist_empty_sentinel_enabled() else None)
    if to_persist is not None and namespace == _PRICE_NAMESPACE:
        to_persist = _drop_unfinished_price_rows(symbol, to_persist)
    if to_persist is not None:
        tmp = None
        try:
            _os.makedirs(d, exist_ok=True)
            tmp = f"{path}.{_os.getpid()}.tmp"
            with open(tmp, "w") as fh:
                _json.dump(to_persist, fh)
            _os.replace(tmp, path)  # atomic
        except Exception as e:
            logger.warning(
                f"fmp_history cache file {path} could not be written "
                f"({type(e).__name__}: {e}); this payload will be re-fetched next run")
            if tmp:
                try:
                    _os.remove(tmp)  # never leave a half-written tmp behind
                except OSError as cleanup_error:
                    logger.warning(f"could not remove the temp file {tmp}: {cleanup_error}")
    return data


#: Sentinel for "no entry", distinct from a cached ``None``. See ``TTLCache.peek``.
_MISSING = object()


class TTLCache:
    """Tiny thread-safe time-to-live cache to dedupe identical fetches across callers.

    ``get_or_call(key, fn)`` returns the cached value if present and unexpired,
    otherwise calls ``fn()`` (outside the lock), caches the result — including
    ``None`` — and returns it. Intended to collapse the many redundant FMP calls
    that multiple experts make for the same symbol within a short window.

    When the module-level freeze flag is set (``frozen_ttl_cache()``, the backtest path),
    a present entry is returned regardless of its expiry — so a multi-hour backtest fetches
    each key once instead of re-fetching every 15 minutes.
    """

    def __init__(self, ttl_seconds: float, clock: Callable[[], float] = time.time):
        self._ttl = ttl_seconds
        self._clock = clock
        self._store: dict = {}
        self._lock = threading.Lock()

    def peek(self, key) -> Any:
        """The cached value, or ``_MISSING`` -- NEVER calls ``fn``, never stores.

        For ``retain=False``: a value someone else already memoized is free to reuse, but this
        caller must not be the one that puts it there. ``_MISSING`` rather than ``None`` because
        ``None`` is a legitimate cached value here (``get_or_call`` caches it deliberately).
        """
        with self._lock:
            item = self._store.get(key)
            if item is not None and (_is_ttl_frozen() or self._clock() < item[1]):
                return item[0]
        return _MISSING

    def invalidate(self, key) -> None:
        """Drop one entry. Used to un-memoize a hermetic cache-miss empty (see
        reset_hermetic_misses) so a later run re-evaluates it instead of inheriting the empty."""
        with self._lock:
            self._store.pop(key, None)

    def get_or_call(self, key, fn: Callable[[], Any]) -> Any:
        with self._lock:
            item = self._store.get(key)
            if item is not None and (_is_ttl_frozen() or self._clock() < item[1]):
                return item[0]
        value = fn()  # network call outside the lock
        with self._lock:
            self._store[key] = (value, self._clock() + self._ttl)
        return value


# In-process layer for fmp_history_disk_cached (defined above; resolved at call time). TTL is
# irrelevant — it's only consulted on the frozen (backtest) path, where entries never expire — so
# any value works; reuse the disk freshness window. Thread-safe (used by the parallel prewarm).
_HISTORY_MEM_CACHE = TTLCache(_FMP_HISTORY_DISK_MAX_AGE_DAYS * 86400.0)


def fmp_history_disk_read(namespace: str, symbol: str) -> Any:
    """The persisted ``(namespace, symbol)`` payload, or None when absent/unreadable. Never fetches,
    never registers a hermetic miss (a prewarm-time read of what is already on disk)."""
    import json as _json
    import os as _os
    path = _os.path.join(_fmp_history_cache_dir(), f"{namespace}__{symbol.upper()}.json")
    try:
        with open(path, "r") as fh:
            return _json.load(fh)
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"fmp_history cache file {path} could not be read ({type(e).__name__}: {e})")
        return None


def fmp_history_disk_write(namespace: str, symbol: str, payload: Any) -> None:
    """Atomically (re)write ``(namespace, symbol)`` and drop its in-process memo. For payloads the
    PREWARM derives itself (e.g. the congress trader roster) rather than fetches. Raises on a write
    error: a derived artifact that silently failed to land is a hermetic miss later."""
    import json as _json
    import os as _os
    d = _fmp_history_cache_dir()
    _os.makedirs(d, exist_ok=True)
    path = _os.path.join(d, f"{namespace}__{symbol.upper()}.json")
    tmp = f"{path}.{_os.getpid()}.tmp"
    try:
        with open(tmp, "w") as fh:
            _json.dump(payload, fh)
        _os.replace(tmp, path)
    finally:
        if _os.path.exists(tmp):
            _os.remove(tmp)
    _HISTORY_MEM_CACHE.invalidate(f"{namespace}__{symbol.upper()}")


# FMP error responses use one of these keys in a 200-status JSON dict.
_FMP_ERROR_KEYS = ("Error Message", "error", "message")


class FMPError(VendorUnavailable):
    """Raised when an FMP call returns an error/unexpected payload (after retries)."""


class FMPNoAnswer(FMPError):
    """FMP did not answer: timeout, connection error, 5xx, or a body that is not JSON.

    It says nothing about the quota (a rate limit stays a plain ``FMPError``), so a loop over symbols
    may drop ONE symbol on it; many of them are an outage. Never "no data"."""


class FMPOutage(FMPNoAnswer):
    """The verdict of ``NoAnswerTally``: not about one symbol. A loop lets it through."""


#: A loop over symbols calls it an outage after this many ``FMPNoAnswer`` in a row, and never on a
#: share computed from fewer.
NO_ANSWER_OUTAGE_RUN = 3


class NoAnswerTally:
    """One bad name, or an outage? For a loop over symbols that drops the ones FMP did not answer for.

    ``no_answer(symbol, exc)`` counts a drop and RAISES ``FMPNoAnswer`` when it is no longer about one
    name: ``NO_ANSWER_OUTAGE_RUN`` in a row (a dead FMP must not be asked for 600 symbols first), more
    than ``max_fraction`` of the list (at least ``NO_ANSWER_OUTAGE_RUN`` names), or the whole list.

    ``held``: symbols that must not be dropped at all, because the caller SELLS what it does not rank."""

    def __init__(self, what: str, total: int, max_fraction: float, held=()):
        self.what, self.total, self.max_fraction = what, total, max_fraction
        self.held = frozenset(s.upper() for s in held)
        self.dropped: List[str] = []
        self.run = 0

    def answered(self) -> None:
        self.run = 0

    def no_answer(self, symbol: str, exc: Exception) -> None:
        self.dropped.append(symbol)
        self.run += 1
        n = len(self.dropped)
        if symbol.upper() in self.held:
            raise FMPOutage(f"{self.what}: no answer for {symbol}, which is held; dropped, it would be sold "
                            f"for a missing answer ({exc})") from exc
        if (self.run >= NO_ANSWER_OUTAGE_RUN or n >= self.total
                or (n >= NO_ANSWER_OUTAGE_RUN and n > self.max_fraction * self.total)):
            raise FMPOutage(
                f"{self.what}: FMP outage, no answer for {n} of {self.total} symbols ({self.run} in a "
                f"row; limit {self.max_fraction:.0%}): {', '.join(self.dropped[:8])} (last: {exc})") from exc


class FMPHermeticViolation(RuntimeError):
    """A backtest tried to reach the FMP network. The hermetic contract forbids it.

    Deliberately NOT an ``FMPError`` subclass: several providers wrap FMP calls in
    ``except FMPError`` and degrade to an empty result, which would turn a contract breach back
    into the silent behaviour this exists to stop.

    WHY THIS GUARD IS AT ``fmp_http_get`` AND NOT PER-CALLER (2026-08-06)
    --------------------------------------------------------------------
    ``daily_backtest_handler`` documents the contract as "a backtest must run from PRE-WARMED
    caches only (0 network fetches)". But ``hermetic_fmp_history()`` was only ever consulted
    inside ``_fmp_history_disk_read_or_fetch`` -- i.e. it protected the ONE path that already had
    a disk cache. NINE provider modules call ``fmp_http_get`` directly and none was covered, so
    the "guarantee" held only for callers that had already opted in.

    What that cost: FactorRanker with ``universe_source=screener`` and no ``screener_store`` falls
    back to the live ``StockScreener``, which fetches per-symbol history for the whole universe.
    Every trial worker of opt 255 sat blocked in ``_gate_wait`` for EIGHT HOURS with zero trials
    completed, and the same job on 2026-08-05 exhausted the FMP daily quota at 22:57. Neither was
    attributable from the cache (these calls never write ``fmp_history``) nor from the logs.

    Enforcing at the single choke point makes the contract structural: a backtest cannot reach the
    network by any route, and a breach fails LOUDLY and IMMEDIATELY, naming the endpoint, instead
    of grinding for hours behind a rate limiter.
    """


def _assert_not_hermetic(fn_name: str, endpoint: str, symbol: str = "") -> None:
    """Refuse an outbound FMP call while a hermetic (backtest) run is active.

    The single choke point both ``fmp_http_get`` and ``fmp_list_call`` pass through, so the
    "0 network fetches" contract holds for EVERY provider rather than only the ones that route
    through ``fmp_history_disk_cached``. See ``FMPHermeticViolation`` for what the gap cost.

    ``BA2_HERMETIC_ALLOW_NETWORK=1`` re-opens the network for a deliberate diagnostic run (e.g.
    comparing the live screener against the store). It is an escape hatch, not a setting: a grid
    must never be run with it on, or the stall it prevents comes straight back.
    """
    if not _is_hermetic_fmp_history():
        return
    import os as _os
    if _os.environ.get("BA2_HERMETIC_ALLOW_NETWORK") == "1":
        return
    raise FMPHermeticViolation(
        f"HERMETIC CONTRACT BREACH: {fn_name} tried to reach FMP endpoint "
        f"'{endpoint or '?'}'{f' for {symbol}' if symbol else ''} during a backtest. A backtest "
        f"must read from pre-warmed caches only. Either pre-warm this data, or point the caller "
        f"at its cached equivalent (e.g. set FactorRanker's `screener_store` so the universe "
        f"resolves from the metric_store instead of the live StockScreener). "
        f"Set BA2_HERMETIC_ALLOW_NETWORK=1 ONLY for a deliberate diagnostic run."
    )


def _fmp_error_message(payload: dict) -> Any:
    """Return the FMP error string from a dict payload, or None if not an error."""
    for key in _FMP_ERROR_KEYS:
        if key in payload and payload[key]:
            return payload[key]
    return None


def _parse_retry_after(value) -> Optional[float]:
    """Parse a Retry-After header value expressed in seconds; ignore HTTP-date form."""
    if not value:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---- Global FMP rate-limit gate ---------------------------------------------------------------
# Per-request backoff alone STORMS under concurrency: every in-flight thread gets the same 429 and
# retries in lockstep, re-triggering the limit. The gate makes the backoff GLOBAL — a single 429
# arms a shared cooldown that ALL FMP requests (across threads) wait out before firing again, with
# small per-thread jitter so they don't resume as a thundering herd.
import threading as _threading

_GATE_LOCK = _threading.Lock()
_GATE_UNTIL = 0.0  # monotonic timestamp; no FMP request fires before this

# Injectable clock (tests monkeypatch this together with their fake ``sleep`` so the gate's
# remaining-time reads advance with the virtual sleeps; a wall-clock gate would busy-loop
# against a fake sleep that doesn't consume real time). Production: time.monotonic.
_now = time.monotonic


#: TWO shared pauses. ``_GATE_UNTIL`` is armed by a RATE LIMIT: normal operation (every day at the open),
#: waited out by every caller. ``_ERROR_GATE_UNTIL`` is armed by a transport error or a 5xx: waited out by
#: the ordinary callers, hardly at all by the fail-fast ones.
_ERROR_GATE_UNTIL = 0.0
#: Longest wait on a pause before the call tries anyway (others may re-arm it for ever). A 429 on such a
#: try is FREE -- it uses up none of the call's attempts -- ``_GATE_FREE_TRIES`` times (an hour of waiting),
#: so the bound never makes a call fail that would have succeeded by waiting on.
_GATE_MAX_WAIT_S = 300.0
_GATE_FREE_TRIES = 12
#: A ``Retry-After`` is honoured up to this: a quota that resets tomorrow is a failure now.
_RETRY_AFTER_MAX_S = 300.0
#: The one retry after "no answer" waits this long.
_NO_ANSWER_PAUSE_S = 5.0


def _gate_wait(sleep: Callable[[float], None], max_wait: float = _GATE_MAX_WAIT_S,
               max_error_wait: Optional[float] = None) -> float:
    """Wait out the shared pauses, at most ``max_wait`` seconds (``max_error_wait`` of them on the
    transport-error one); returns the seconds waited."""
    import random as _random
    waited = 0.0
    while True:
        with _GATE_LOCK:
            now = _now()
            remaining, errors = _GATE_UNTIL - now, _ERROR_GATE_UNTIL - now
        if max_error_wait is not None:
            errors = min(errors, max_error_wait - waited)
        remaining = max(remaining, errors)
        if remaining <= 0 or waited >= max_wait:
            return waited
        # cap each wait slice (so a later, shorter gate is re-read) + jitter to stagger resume
        step = min(remaining, 2.0, max_wait - waited) + _random.uniform(0.0, 0.4)
        sleep(step)
        waited += step


def _gate_arm(delay: float) -> None:
    """Pause every FMP request of this process: we are RATE LIMITED."""
    global _GATE_UNTIL
    with _GATE_LOCK:
        _GATE_UNTIL = max(_GATE_UNTIL, _now() + max(0.0, delay))


def _error_gate_arm(delay: float) -> None:
    """Pause the ordinary callers: FMP did not answer somebody."""
    global _ERROR_GATE_UNTIL
    with _GATE_LOCK:
        _ERROR_GATE_UNTIL = max(_ERROR_GATE_UNTIL, _now() + max(0.0, delay))


def _rate_limit_pause_remaining() -> float:
    with _GATE_LOCK:
        return max(0.0, _GATE_UNTIL - _now())


def gate_remaining_seconds() -> float:
    """How long the SHARED FMP cooldown still has to run (0.0 when it is not armed).

    Read-only; arming stays internal. Exposed for the warm budget, which must pause
    background work while a 429/5xx backoff is in force so the remaining allowance goes to
    live requests first (spec section 6, "Live requests retain priority").
    """
    with _GATE_LOCK:
        return max(0.0, max(_GATE_UNTIL, _ERROR_GATE_UNTIL) - _now())


# ---- Fail fast on a DEAD FMP: live prices, exits, page cards --------------------------------------
# DEAD = no answer: timeout, connection error, 5xx, a body that is not JSON. Waiting minutes for that is
# right for an analysis and wrong for a loop that watches stops. Inside ``fmp_fail_fast(policy)`` a call
# retries once, and an endpoint that cost ``total_failed_s`` is refused at once for ``cool_off_s``, so
# fifty symbols do not each pay for it. The refusal needs evidence about the ENDPOINT, not about one symbol:
# two different symbols, or two timeouts.
#
# SLOW IS NOT DEAD. At a busy open an answer may take ten seconds. On an endpoint that was not refused the
# first try has the caller's own read timeout and the retry ``RETRY_READ_S``; the short ``per_call_s`` is for
# an endpoint that was refused before and is asked again (probation), and for a page.
#
# A RATE LIMIT IS NOT DEATH (decided 2026-12-22). FMP throttles the platform every day at the open; on
# 2026-12-21 for 26 minutes, and every call succeeded within its retries. A 429 / "Limit Reach" therefore
# keeps its full backoff inside every policy, charges nothing, and proves the endpoint alive. Only
# ``patient=False`` (a page somebody is looking at) gives up early.
@dataclass(frozen=True)
class FailFastPolicy:
    name: str
    #: unanswered seconds one call may cost on an endpoint that was refused before (a page: always)
    per_call_s: float
    #: unanswered seconds after which the endpoint is refused ...
    total_failed_s: float
    #: longest wait on a pause armed by somebody else's transport error
    gate_wait_s: float
    #: ... for this long
    cool_off_s: float
    retry_pause_s: float = 1.0
    #: whether a rate limit keeps its full backoff
    patient: bool = True
    #: a pass over many symbols: a dead endpoint is one ERROR per pass, not one per symbol
    is_pass: bool = False


#: Read timeout of the one retry on an endpoint that was not refused before.
RETRY_READ_S = 15.0
#: fmpsdk answers ``None`` for a timeout (5 s to connect, 30 s to read) and for a refused connection alike: a
#: ``None`` that took this long is a timeout.
_FMPSDK_TIMEOUT_S = 5.0

#: A live quote: the caller asks again within seconds anyway.
FAIL_FAST_PRICE = FailFastPolicy("price", per_call_s=5, total_failed_s=5, gate_wait_s=2, cool_off_s=10)
#: The extended-hours quote endpoints: an optional better source tried BEFORE the plain quote.
FAIL_FAST_AFTERMARKET = FailFastPolicy("aftermarket", per_call_s=3, total_failed_s=3, gate_wait_s=1,
                                       cool_off_s=10, retry_pause_s=0.5)
#: Anything else read while exits are being decided (earnings date, daily history).
FAIL_FAST_EXIT = FailFastPolicy("exit", per_call_s=10, total_failed_s=10, gate_wait_s=3, cool_off_s=30, is_pass=True)
#: One card of a page somebody is looking at.
FAIL_FAST_PAGE = FailFastPolicy("page", per_call_s=10, total_failed_s=10, gate_wait_s=3, cool_off_s=10,
                                patient=False, is_pass=True)

_fail_fast: "contextvars.ContextVar[Optional[FailFastPolicy]]" = contextvars.ContextVar(
    "fmp_fail_fast", default=None)
#: The unanswered seconds of an enclosing ``fmp_json_call``: its inner ``fmp_http_get`` calls share them.
_outer_dead: "contextvars.ContextVar[Optional[_Unanswered]]" = contextvars.ContextVar("fmp_outer_dead", default=None)
#: The endpoints already reported dead in the current pass (``None``: not inside a pass).
_pass_reported: "contextvars.ContextVar[Optional[set]]" = contextvars.ContextVar("fmp_pass_reported", default=None)


class _Unanswered:
    """What one call has spent on tries that got no answer; shared by a nested read."""
    __slots__ = ("seconds", "last_run")

    def __init__(self):
        self.seconds = 0.0
        #: how long the last request itself took, without the waits around it
        self.last_run: Optional[float] = None


class _DeadEntry:
    """What one endpoint has cost under one policy since it last answered."""
    __slots__ = ("seconds", "until", "symbols", "timeouts")

    def __init__(self):
        self.seconds, self.until, self.symbols, self.timeouts = 0.0, 0.0, set(), 0

    def is_dead(self, policy: FailFastPolicy) -> bool:
        return self.seconds >= policy.total_failed_s and (len(self.symbols) >= 2 or self.timeouts >= 2)

    def expired(self, policy: FailFastPolicy, now: float) -> bool:
        """Nothing failed for a while: failures of another hour say nothing about this one."""
        return now - self.until > max(4 * policy.cool_off_s, 300.0)


#: ``{(policy name, endpoint): _DeadEntry}``, process-wide.
_FAIL_FAST_LEDGER: dict = {}
_FAIL_FAST_LOCK = _threading.Lock()


def current_fail_fast() -> Optional[FailFastPolicy]:
    return _fail_fast.get()


@contextmanager
def fmp_fail_fast(policy: FailFastPolicy):
    """Every FMP call of this thread inside the block follows ``policy``; the innermost one wins."""
    token = _fail_fast.set(policy)
    reported = _pass_reported.set(set()) if policy.is_pass and _pass_reported.get() is None else None
    try:
        yield policy
    finally:
        if reported is not None:
            _pass_reported.reset(reported)
        _fail_fast.reset(token)


def begin_fail_fast_pass() -> None:
    """A long-lived ``fmp_fail_fast`` block (the penny monitor runs one all day) starts its next pass:
    an endpoint that is still dead is reported again."""
    reported = _pass_reported.get()
    if reported is not None:
        reported.clear()


def carry_fail_fast(fn: Callable) -> Callable:
    """``fn`` for a ``ThreadPoolExecutor``: runs under the CALLER's fail-fast policy (a pool copies no
    context, so without this a stop evaluated on intraday bars waited out the ordinary patience)."""
    policy, reported = _fail_fast.get(), _pass_reported.get()
    if policy is None:
        return fn

    def run(*args, **kwargs):
        token = _pass_reported.set(reported)
        try:
            with fmp_fail_fast(policy):
                return fn(*args, **kwargs)
        finally:
            _pass_reported.reset(token)
    return run


def _no_answer(endpoint: str, message: str, *, refused: bool = False) -> "FMPNoAnswer":
    """The ``FMPNoAnswer`` to raise, logged: one ERROR per pass and endpoint. Outside a pass every
    failed call is an ERROR and a refusal (it was reported when the endpoint died) is not."""
    reported = _pass_reported.get()
    if reported is None:
        loud = not refused
    else:
        loud = endpoint not in reported
        reported.add(endpoint)
    (logger.error if loud else logger.debug)(message)
    return FMPNoAnswer(message)


class _CallTimeout(Exception):
    """The wall-clock limit of a fail-fast call ran out."""


def _run_within(fn: Callable[[], Any], seconds: float) -> Any:
    """``fn()`` with a hard wall-clock limit. fmpsdk's timeouts are module constants and a ``requests``
    timeout is per socket read, so neither bounds a call; the thread is abandoned, not killed, and ends
    with its own read timeout."""
    box: dict = {}
    ctx = contextvars.copy_context()
    hermetic = _is_hermetic_fmp_history()       # thread-local: carried over, never silently dropped

    def target():
        _tls.hermetic_fmp_history = hermetic
        try:
            box["value"] = ctx.run(fn)
        except BaseException as e:  # noqa: BLE001 -- re-raised in the caller
            box["error"] = e
    t = _threading.Thread(target=target, name="fmp-fail-fast", daemon=True)
    t.start()
    t.join(max(0.05, seconds))
    if t.is_alive():
        raise _CallTimeout(f"no answer within {seconds:.1f}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


class _CallClock:
    """The waiting rules of ONE FMP call (see "Fail fast" above): patient on a rate limit, short on no answer."""

    def __init__(self, endpoint: str, symbol: str, sleep: Callable[[float], None]):
        self.policy = _fail_fast.get()
        self.endpoint, self.symbol, self.sleep = endpoint or "?", symbol or "?", sleep
        self.start = _now()
        #: inside an ``fmp_json_call``: it shares the unanswered seconds, and judges the 200 body itself
        self.nested = _outer_dead.get() is not None
        self.dead = _outer_dead.get() if self.nested else _Unanswered()
        #: unanswered tries, and how many of them were timeouts, since FMP last answered this call
        self.tries = self.timeouts = 0
        self.free_tries, self.free_try = 0, False
        self.short = self.policy is not None and not self.policy.patient
        if self.policy is None:
            return
        with _FAIL_FAST_LOCK:
            entry = _FAIL_FAST_LEDGER.get(self._key())
            if entry is not None and entry.expired(self.policy, self.start):
                del _FAIL_FAST_LEDGER[self._key()]
                entry = None
            if entry is None or not entry.is_dead(self.policy):
                return
            left = entry.until - self.start
            if left <= 0:
                # On probation: this call asks, on the short budget; one more failure refuses the endpoint
                # again, an answer clears it.
                self.short = True
                return
        raise _no_answer(self.endpoint, f"FMP {self.endpoint} is not answering; not asked again for {left:.0f}s "
                                        f"(cool-off, {self.policy.name})", refused=True)

    def _key(self) -> tuple:
        return self.policy.name, self.endpoint

    @property
    def patient(self) -> bool:
        return self.policy is None or self.policy.patient

    def limit_retries(self, n: int) -> int:
        """How often a rate-limited call tries again."""
        return n if self.patient else min(n, 1)

    def gate(self) -> None:
        """Wait on the shared pauses. A rate-limit one is waited out (bounded: then the try is free)."""
        p = self.policy
        if p is None:
            _gate_wait(self.sleep, _GATE_MAX_WAIT_S)
        else:
            _gate_wait(self.sleep, _GATE_MAX_WAIT_S if p.patient else p.gate_wait_s, max_error_wait=p.gate_wait_s)
        self.free_try = (self.patient and self.free_tries < _GATE_FREE_TRIES
                         and _rate_limit_pause_remaining() > 0)
        self.free_tries += self.free_try

    def backoff(self, delay: float) -> None:
        """This call's own wait after a rate limit or an error body."""
        self.sleep(delay if self.patient else min(delay, self.policy.retry_pause_s))

    def left(self) -> float:
        """Seconds the next try may take (``inf``: the caller's own read timeout is the only limit)."""
        if self.policy is None:
            return float("inf")
        if self.short:
            return self.policy.per_call_s - self.dead.seconds
        return RETRY_READ_S if self.tries or self.dead.seconds > 0 else float("inf")

    def read_timeout(self, own: float) -> float:
        """The read timeout of the next HTTP try; ``own`` is the caller's. The one retry on an endpoint that was
        not refused gets ``RETRY_READ_S`` even where the caller's is shorter: it has to catch a slow answer."""
        left = self.left()
        if left == float("inf"):
            return own
        return max(0.1, min(own, left)) if self.short else left

    def run(self, fn: Callable[[], Any]) -> Any:
        limit, start = self.left(), _now()
        try:
            return fn() if limit == float("inf") else _run_within(fn, limit)
        finally:
            self.dead.last_run = _now() - start

    def unanswered(self, *, timeout: bool = False) -> None:
        """The last request got no answer: the seconds IT took count, not the pauses waited out around it."""
        self.dead.seconds += self.dead.last_run or 0.0
        self.tries += 1
        self.timeouts += timeout

    def dead_retry(self, n: int, delay: float) -> bool:
        """After an unanswered try: wait and try again (True), or give up."""
        if self.policy is not None:
            n, delay = min(n, 1), min(delay, self.policy.retry_pause_s)
        if self.tries > n or self.timeouts >= 2 or (self.short and self.left() <= max(1.0, delay)):
            return False
        if delay > 0:
            self.sleep(delay)
        return True

    def answered(self) -> None:
        """Any answer, a rate limit included, proves the endpoint alive: for the others and for this call."""
        self.tries = self.timeouts = 0
        self.dead.seconds = 0.0
        if self.policy is not None:
            with _FAIL_FAST_LOCK:
                _FAIL_FAST_LEDGER.pop(self._key(), None)

    def gave_up(self) -> None:
        if self.policy is None:
            return
        with _FAIL_FAST_LOCK:
            entry = _FAIL_FAST_LEDGER.setdefault(self._key(), _DeadEntry())
            entry.seconds += self.dead.seconds
            entry.until = _now() + self.policy.cool_off_s
            entry.symbols.add(self.symbol)
            entry.timeouts += self.timeouts


# ---- Request / byte accounting by purpose ------------------------------------------------------
# Spec section 6: "Track requests/bytes by endpoint and purpose: normal live, capture overhead
# (must be zero network), and warmup." Nothing measured this before, so "capture adds zero
# requests" and "warm stayed inside its allowance" were both unfalsifiable claims.
#
# The purpose is a ContextVar, not a thread-local, because the callers that need to tag their
# work fan out through ``ThreadPoolExecutor`` (prewarm) and ``capture_aware_submit`` (gather),
# both of which copy a ``contextvars.Context`` into the worker. A thread-local would have
# reported every pooled warm fetch as "live".
#: The purposes a request can be made for. ``capture`` must never appear with a non-zero count:
#: recording reads what live already fetched and issues no request of its own.
PURPOSE_LIVE = "live"
PURPOSE_CAPTURE = "capture"
PURPOSE_WARM = "warm"
PURPOSES = (PURPOSE_LIVE, PURPOSE_CAPTURE, PURPOSE_WARM)

_fmp_purpose: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "fmp_purpose", default=PURPOSE_LIVE)

#: ``{utc_day: {(purpose, endpoint): {"requests": int, "bytes": int}}}``. Kept per UTC day so a
#: daily allowance is measured against a day and an old day cannot silently consume today's.
_PURPOSE_STATS: dict = {}
_PURPOSE_LOCK = _threading.Lock()


def current_fmp_purpose() -> str:
    """What the requests made from this context are being made FOR."""
    return _fmp_purpose.get()


@contextmanager
def fmp_purpose(purpose: str):
    """Tag every FMP request made inside this context (and in contexts copied from it)."""
    if purpose not in PURPOSES:
        raise ValueError(f"unknown FMP request purpose {purpose!r}; expected one of {PURPOSES}")
    token = _fmp_purpose.set(purpose)
    try:
        yield
    finally:
        _fmp_purpose.reset(token)


def _utc_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


#: Where an attempt whose endpoint name failed :func:`validate_endpoint_key` is counted.
#: One fixed key, never the offending text: the whole reason the name is refused is that
#: a URL carries the symbol and, on some FMP paths, the API key.
MALFORMED_ENDPOINT_KEY = "malformed"


def validate_endpoint_key(endpoint: str) -> str:
    """The stripped endpoint NAME, or ``ValueError`` saying why it is not one.

    ``endpoint`` must be short. The counters are keyed by it, and a full URL -- which
    carries the symbol and, on some FMP paths, the API KEY -- would both explode the key
    space and put a credential in a log line. A caller that cannot name its endpoint has
    a bug, not a counting problem.

    THE RULE LIVES HERE, ON ITS OWN, so it can be stated strictly without a meter being
    able to fail a market-data fetch: :func:`record_fmp_request` runs on the live path,
    before the request and outside any try, and coerces a rejected name instead of
    raising it (see there). Anything that wants the rule enforced -- a test, a caller
    that builds a key ahead of time -- calls this.
    """
    name = (endpoint or "").strip()
    if not name:
        raise ValueError(
            "record_fmp_request needs a short endpoint name to key the counters by; pass the "
            "endpoint, never the URL (it carries the symbol and, on some paths, the api key)")
    if "?" in name or "://" in name or len(name) > _MAX_ENDPOINT_KEY:
        raise ValueError(
            f"endpoint {name[:40]!r}... does not look like an endpoint NAME; pass the short "
            f"path segment (e.g. 'price-target'), never a URL")
    return name


#: Fingerprints of the malformed endpoint values already warned about, so a mis-named
#: endpoint used on every fetch warns ONCE per process, not once per request.
_MALFORMED_WARNED: set = set()


def _warn_malformed_endpoint_once(endpoint: object) -> None:
    """One WARNING per distinct offending value, describing its SHAPE, never its text.

    The value is refused precisely because it may be a URL carrying the API key, so
    the log line must not quote it -- not even a prefix (the key sits at a different
    offset on every base URL). Length and the two tell-tale markers are enough to find
    the call site; the fingerprint lets two log lines be matched without the text.
    """
    import hashlib

    text = endpoint if isinstance(endpoint, str) else repr(endpoint)
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    with _PURPOSE_LOCK:
        if digest in _MALFORMED_WARNED:
            return
        _MALFORMED_WARNED.add(digest)
    logger.warning(
        f"FMP request counter: an endpoint value is not an endpoint NAME (length {len(text)}, "
        f"query={'?' in text}, scheme={'://' in text}, fingerprint {digest}); pass the short "
        f"path segment, e.g. 'price-target', never a URL. The attempt is counted under "
        f"{MALFORMED_ENDPOINT_KEY!r}; further requests with this value are not logged.")


def _counter_key(endpoint: str) -> str:
    """``endpoint`` as a counter key, falling back to ``malformed``. Never raises."""
    try:
        return validate_endpoint_key(endpoint)
    except ValueError:
        return MALFORMED_ENDPOINT_KEY


def record_fmp_request(endpoint: str, nbytes: Optional[int] = None) -> None:
    """Count one FMP/FRED request ATTEMPT against (today, purpose, endpoint).

    WHAT IS COUNTED. Every attempt, including the ones that came back 429 or 5xx and were
    retried: a rate-limited attempt consumed a request slot at the provider, and a counter
    that hid it would under-report exactly the traffic that caused the throttling. BYTES are
    added only when a body actually arrived -- an attempt that failed transferred nothing to
    charge the allowance for.

    ``nbytes`` is ``None`` when the response cannot report a size (a stubbed getter in a test,
    a streamed body, an fmpsdk call whose payload is already decoded): the attempt is still
    counted and the byte total is left alone rather than padded with a guess. A budget that
    silently invents bytes is not a measurement.

    ``endpoint`` is REQUIRED and must satisfy :func:`validate_endpoint_key`. A name that does
    not is a WARNING and is counted under :data:`MALFORMED_ENDPOINT_KEY`, never raised: this
    runs on the live fetch path, before the request and outside any try (``fmp_http_get``,
    ``fmp_list_call``), so raising here turned a mis-named endpoint -- a logging defect -- into
    a failed market-data fetch. The attempt is real and stays counted; only the key it is
    charged to is lost, and the offending text never becomes a key (that is the point of the
    rule). Callers that want the rule enforced call the validator directly.
    """
    name = _counter_key(endpoint)
    if name == MALFORMED_ENDPOINT_KEY:
        _warn_malformed_endpoint_once(endpoint)
    day = _utc_day()
    key = (current_fmp_purpose(), name)
    with _PURPOSE_LOCK:
        # One day at a time: yesterday's counters are dropped as soon as a request lands on a
        # new day, which is the "reset per UTC day" the allowance is defined against.
        if day not in _PURPOSE_STATS:
            _PURPOSE_STATS.clear()
            _PURPOSE_STATS[day] = {}
        entry = _PURPOSE_STATS[day].setdefault(key, {"requests": 0, "bytes": 0})
        entry["requests"] += 1
        if nbytes:
            entry["bytes"] += int(nbytes)


#: Longest endpoint name the counters accept as a key (see ``record_fmp_request``).
_MAX_ENDPOINT_KEY = 64


def get_purpose_stats() -> dict:
    """Today's request/byte counters as ``{purpose: {"requests", "bytes", "endpoints": {...}}}``.

    A purpose with no requests today is absent rather than reported as zero-of-nothing; a caller
    that wants the full shape reads ``PURPOSES``.
    """
    day = _utc_day()
    out: dict = {}
    with _PURPOSE_LOCK:
        for (purpose, endpoint), entry in _PURPOSE_STATS.get(day, {}).items():
            bucket = out.setdefault(purpose, {"requests": 0, "bytes": 0, "endpoints": {}})
            bucket["requests"] += entry["requests"]
            bucket["bytes"] += entry["bytes"]
            bucket["endpoints"][endpoint] = dict(entry)
    return out


def reset_purpose_stats() -> None:
    """Drop every counter (tests, and an explicit operator reset)."""
    with _PURPOSE_LOCK:
        _PURPOSE_STATS.clear()


def record_fmp_bytes(endpoint: str, nbytes: Optional[int]) -> None:
    """Add transferred bytes to an attempt already counted by :func:`record_fmp_request`.

    Keyed through the SAME coercion as the request it belongs to, silently: the request
    already warned, and a URL that cannot be a request key must not become a byte key
    either (it carries the api key on some paths).
    """
    if not nbytes:
        return
    name = _counter_key(endpoint)
    day = _utc_day()
    key = (current_fmp_purpose(), name)
    with _PURPOSE_LOCK:
        entry = _PURPOSE_STATS.setdefault(day, {}).setdefault(key, {"requests": 0, "bytes": 0})
        entry["bytes"] += int(nbytes)


def _decoded_payload_bytes(payload) -> Optional[int]:
    """The size of an ALREADY-DECODED payload, as a stand-in for its wire bytes.

    ``fmpsdk`` hands back parsed JSON, so the response object -- and with it the true
    compressed transfer size -- is gone by the time this sees it. The serialized length is
    the honest available measure: same order of magnitude, systematically LARGER than the
    gzipped wire bytes, which is the safe direction for a budget (it can only end up
    pausing early, never overspending silently). Labelled here, and in the setting's
    documentation, as an approximation rather than reported as measured wire bytes.
    """
    try:
        import json as _json

        return len(_json.dumps(payload, default=str))
    except Exception as e:  # noqa: BLE001 - a size estimate must never break a data fetch
        logger.warning(f"FMP byte accounting: payload size unavailable ({type(e).__name__}: {e})")
        return None


def _response_bytes(resp) -> Optional[int]:
    """The size of a response body, or ``None`` when it cannot be read without consuming it."""
    try:
        content = getattr(resp, "content", None)
        if content is not None:
            return len(content)
    except Exception as e:  # noqa: BLE001 - a size read must never break a data fetch
        logger.warning(
            f"FMP byte accounting: could not size a {type(resp).__name__} response "
            f"({type(e).__name__}: {e}); the request is counted, its bytes are not")
        return None
    return None


def fmp_http_get(
    url: str,
    params: Optional[dict] = None,
    *,
    symbol: str = "",
    endpoint: str = "",
    timeout: int = 60,
    delays: tuple = (5, 15, 30),
    sleep: Callable[[float], None] = time.sleep,
    getter: Optional[Callable] = None,
    retry_statuses: tuple = (429, 500, 502, 503, 504),
):
    """GET an FMP endpoint with backoff retry on real HTTP rate-limit/server errors.

    Unlike ``fmp_list_call`` (which handles FMP's 200-status error-dict form), the
    direct v3/v4 endpoints return a genuine HTTP **429 Too Many Requests** (or 5xx).
    This retries those — and transient connection/timeout errors — with backoff,
    honouring a ``Retry-After`` header when present. Non-retryable HTTP errors
    (e.g. 401/404) raise immediately via ``raise_for_status``.

    A RATE LIMIT (429) is retried ``len(delays)`` times in every caller. A TIMEOUT is retried once: each
    costs the full ``timeout``, and a second one is a dead endpoint; inside ``fmp_fail_fast`` the
    unanswered tries of a call are bounded by the policy.

    Returns the successful ``requests.Response``. Raises after the retries are exhausted:
    ``FMPNoAnswer`` when FMP did not answer (timeout, connection, 5xx), ``FMPError`` on a rate limit.
    """
    getter = getter or requests.get
    _assert_not_hermetic("fmp_http_get", endpoint or url, symbol)
    clock = _CallClock(endpoint, symbol, sleep)
    what, who = f"FMP {endpoint or 'call'}", symbol or "?"
    limit_tries, last_reason = clock.limit_retries(len(delays)) + 1, None
    limited = 0

    while True:
        # Respect any GLOBAL cooldown armed by a concurrent 429 before firing (prevents the storm).
        clock.gate()

        # Counted BEFORE the outcome is known: this attempt reached the provider (or tried
        # to), which is what a rate-limit budget has to see. Bytes are added below, only on
        # a response that actually carried a body.
        record_fmp_request(endpoint or "unknown")
        read_timeout = clock.read_timeout(timeout)
        resp, status = None, None
        try:
            resp = clock.run(lambda: getter(url, params=params, timeout=read_timeout))
            status = getattr(resp, "status_code", None)
        except (requests.exceptions.RequestException, _CallTimeout) as e:
            last_reason = redact(e)                      # requests' messages embed the URL with the key
            clock.unanswered(timeout=isinstance(e, (requests.exceptions.Timeout, _CallTimeout)))
        else:
            if status == 429 and status in retry_statuses:
                clock.answered()
                free = clock.free_try
                limited += not free
                delay = delays[min(max(limited, 1), len(delays)) - 1] if delays else 0.0
                retry_after = _parse_retry_after(getattr(resp, "headers", {}).get("Retry-After"))
                if retry_after is not None:
                    delay = max(delay, min(retry_after, _RETRY_AFTER_MAX_S))
                # Arm the SHARED gate so EVERY concurrent FMP request backs off, not just this one. The
                # gate also serves this call's own backoff (a page's is short).
                _gate_arm(delay)
                logger.warning(f"{what} rate limited (HTTP 429) for {who} "
                               f"({'still paused, free try' if free else f'attempt {limited}/{limit_tries}'}); "
                               f"global backoff {delay:.0f}s")
                if limited >= limit_tries:
                    message = f"{what} still rate limited for {who} after {limited} attempts (HTTP 429)"
                    logger.error(message)
                    raise FMPError(message)
                continue
            if status not in retry_statuses:
                # Any other 4xx (401/404/...) is a non-retryable client error -> raise. requests' HTTPError
                # message embeds the FULL request URL, ``apikey=`` included, and every caller logs/propagates
                # it: re-raise it redacted AT THE SOURCE (same class and ``.response``, so status-code
                # handling still works).
                try:
                    resp.raise_for_status()
                except requests.exceptions.HTTPError as http_err:
                    raise requests.exceptions.HTTPError(redact(http_err), response=http_err.response) from None
                # The attempt was already counted above; add what the body actually cost.
                record_fmp_bytes(endpoint or "unknown", _response_bytes(resp))
                if not clock.nested:
                    clock.answered()
                return resp
            last_reason = f"HTTP {status}"
            clock.unanswered()

        # NO ANSWER: a transport error, a timeout or a 5xx.
        no_answers = clock.tries
        delay = delays[min(no_answers, len(delays)) - 1] if delays else 0.0
        _error_gate_arm(delay)                           # brief pause of the ordinary callers
        logger.warning(f"{what} request error for {who} (attempt {no_answers}/{len(delays) + 1}): {last_reason}")
        # The ordinary caller's own backoff is served by the pause it just armed.
        if not clock.dead_retry(len(delays), delay if clock.policy else 0.0):
            clock.gave_up()
            raise _no_answer(endpoint or "?", f"{what} failed for {who} after {no_answers} attempts "
                                              f"(last: {last_reason})")


#: How FMP words a rate limit in an HTTP-200 body.
_RATE_LIMIT_RE = _re.compile(r"limit\s*reach|rate\s*limit|too\s+many\s+requests", _re.IGNORECASE)


def _is_rate_limit(message: Any) -> bool:
    return message is not None and _RATE_LIMIT_RE.search(str(message)) is not None


#: The longest pause a rate-limited ``fmp_list_call`` imposes on EVERYONE: the longest one
#: ``fmp_http_get`` imposes for a 429. Its own next try still waits its full delay (up to 60 s).
_SHARED_PAUSE_MAX_S = 30.0


def _pause_everyone(message: Any, delays: tuple, attempt: int) -> None:
    """Arm the shared gate when ``message`` says FMP is rate limiting us (nothing otherwise: a
    timeout or a wrong plan is this call's problem, not a reason to stop live prices)."""
    if delays and _is_rate_limit(message):
        _gate_arm(min(delays[min(attempt, len(delays) - 1)], _SHARED_PAUSE_MAX_S))


def _named(err: Any) -> str:
    """How the log calls an FMP error body."""
    return f"rate limited ({redact(err)})" if _is_rate_limit(err) else f"error body: {redact(err)}"


def fmp_json_call(
    get: Callable[[], Any],
    *,
    expect,
    symbol: str = "",
    endpoint: str = "",
    delays: tuple = (5, 15, 30),
    sleep: Optional[Callable[[float], None]] = None,
) -> Any:
    """The decoded body of ``get()`` (a 0-arg wrapper around ``fmp_http_get``), or ``FMPError``.

    ``fmp_http_get`` only sees HTTP statuses, while FMP also reports failures as **HTTP 200 + an error
    dict**. A reader that maps such a body to "no rows" stores a failure as data. Here:

    * a body that is an instance of ``expect`` (``list``, ``dict`` or a tuple of both) -> returned;
      an empty dict where only a list is expected -> ``[]`` (no data, as fmpsdk reads it);
    * a rate-limit body -> retried with ``delays`` (the patience ``fmp_http_get`` gives a 429), then
      ``FMPError``;
    * a body that is not JSON (an HTML error page) -> retried once after a short pause, then
      ``FMPNoAnswer``;
    * any other error dict or shape -> ``FMPError`` at once (retrying "wrong plan" cannot help).

    What ``get`` itself raises (``fmp_http_get`` has its own retries) propagates unchanged.
    """
    what = f"FMP {endpoint or 'call'} for {symbol or '?'}"
    clock = _CallClock(endpoint, symbol, sleep or time.sleep)
    token = _outer_dead.set(clock.dead)
    limited = 0
    try:
        while True:
            clock.dead.last_run, asked = None, _now()
            resp = get()
            if clock.dead.last_run is None:             # not an fmp_http_get: it has no waits of its own
                clock.dead.last_run = _now() - asked
            try:
                payload = resp.json()
            except ValueError as e:
                reason = f"the body is not JSON ({type(e).__name__})"
                logger.warning(f"{what}: {reason}")
                clock.unanswered()
                if not clock.dead_retry(min(1, len(delays)), min(_NO_ANSWER_PAUSE_S, *delays or (0,))):
                    clock.gave_up()
                    raise _no_answer(endpoint or "?", f"{what} failed (last: {reason})") from e
                continue
            err = _fmp_error_message(payload) if isinstance(payload, dict) else None
            if err is None and isinstance(payload, str) and _is_rate_limit(payload):
                err = payload
            clock.answered()
            if err is None:
                if isinstance(payload, expect):
                    return payload
                if payload == {}:
                    return []
                raise FMPError(f"{what} returned an unexpected payload ({type(payload).__name__}): "
                               f"{redact(repr(payload)[:200])}")
            if not _is_rate_limit(err):
                raise FMPError(f"{what} failed: {_named(err)}")
            _pause_everyone(err, delays, limited)              # ``get`` waits on the gate
            logger.warning(f"{what}: {_named(err)} (attempt {limited + 1}/{clock.limit_retries(len(delays)) + 1})")
            if limited >= clock.limit_retries(len(delays)):
                raise FMPError(f"{what} failed: still {_named(err)} after {limited + 1} attempts")
            clock.backoff(delays[limited])
            limited += 1
    finally:
        _outer_dead.reset(token)


def fmp_list_call(
    fn: Callable[[], Any],
    *,
    symbol: str = "",
    endpoint: str = "",
    delays: tuple = (15, 30, 60),
    sleep: Optional[Callable[[float], None]] = None,
) -> List[Any]:
    """Call ``fn`` (a 0-arg wrapper around an FMP request) and normalize to a list.

    Shares the rate-limit gate of ``fmp_http_get`` (one process, one quota): every attempt waits
    out a pause someone else armed, and a rate-limit answer here arms it for the others. The gate
    only ADDS waiting: the backoff between this call's own attempts is ``delays``, as before.

    Args:
        fn: Zero-arg callable that performs the FMP call (e.g. an fmpsdk call).
        symbol: Ticker symbol, for logging context.
        endpoint: FMP endpoint name, for logging context.
        delays: Backoff delays (seconds) between retries on an FMP error dict (a rate limit): the
            call is retried ``len(delays)`` times (``()``: never). The ``None`` fmpsdk returns after
            swallowing a timeout / connection / decode error is retried ONCE, after at most
            ``_NO_ANSWER_PAUSE_S``: waiting longer does not revive an endpoint.
        sleep: Sleep function (injectable for tests).

    Returns:
        A list (possibly empty) of FMP records.

    Raises:
        FMPNoAnswer: FMP did not answer, twice.
        FMPError: On a persistent FMP error dict (after retries) or on an
            unexpected (non-list, non-error-dict) payload.
    """
    _assert_not_hermetic("fmp_list_call", endpoint, symbol)
    sleep = sleep or time.sleep
    clock = _CallClock(endpoint, symbol, sleep)
    what, who = f"FMP {endpoint or 'call'}", symbol or "?"
    max_retries = clock.limit_retries(len(delays))
    errors = 0

    while True:
        clock.gate()

        # COUNTED HERE TOO, not only in fmp_http_get. This wrapper carries the DOMINANT
        # warm traffic -- the three statement histories and the earnings calendar all come
        # through fmpsdk, which does its own HTTP -- so a budget that only saw fmp_http_get
        # governed the minority of the bytes it claimed to govern.
        record_fmp_request(endpoint or "fmp_list_call")

        timed_out = False
        try:
            result = clock.run(fn)
        except _CallTimeout:
            result, timed_out = None, True

        # Legitimate results.
        if isinstance(result, list):
            # SIZING IS WARM-BUDGET MACHINERY. ``_decoded_payload_bytes`` json.dumps the
            # whole payload, and on the live path nothing reads the result -- so every
            # live statement/earnings fetch paid a full serialization of its own response
            # for a counter no budget consults. The ATTEMPT stays counted in every
            # purpose; only the sizing is skipped where it has no consumer.
            if current_fmp_purpose() != PURPOSE_LIVE:
                record_fmp_bytes(endpoint or "fmp_list_call", _decoded_payload_bytes(result))
            clock.answered()
            return result
        if result is None:
            # fmpsdk returns [] itself for a genuinely empty body, so None is ALWAYS a call that
            # failed (it logged the timeout / connection / decode error and swallowed it).
            clock.unanswered(timeout=timed_out or clock.dead.last_run >= _FMPSDK_TIMEOUT_S)
            logger.warning(f"{what} got no answer for {who} ({clock.tries}/2)")
            if clock.dead_retry(min(1, len(delays)), min(_NO_ANSWER_PAUSE_S, *delays or (0,))):
                continue
            clock.gave_up()
            raise _no_answer(endpoint or "?", f"{what} did not answer for {who}")

        if isinstance(result, dict) or (isinstance(result, str) and _is_rate_limit(result)):
            # The bulk earnings calendar words a rate limit as a bare string.
            err = result if isinstance(result, str) else _fmp_error_message(result)
            if err is not None:
                # FMP error dict (e.g. rate limit) -> warn and retry with backoff.
                clock.answered()
                _pause_everyone(err, delays, errors)
                free = clock.free_try and _is_rate_limit(err)
                logger.warning(f"{what} {_named(err)} for {who} "
                               f"({'still paused, free try' if free else f'attempt {errors + 1}/{max_retries + 1}'})")
                if free:
                    continue                             # the gate serves the wait
                if errors >= max_retries:
                    message = f"{what} still {_named(err)} for {who} after {errors + 1} attempts"
                    logger.error(message)
                    raise FMPError(message)
                clock.backoff(delays[errors])
                errors += 1
                continue
            # Dict without a known error key -> unexpected shape, no retry.
            logger.error(
                f"FMP {endpoint or 'call'} unexpected payload for {symbol or '?'}. "
                f"Payload: {result!r}"
            )
            raise FMPError(
                f"FMP {endpoint or 'call'} returned unexpected payload for {symbol or '?'}"
            )

        # Any other type (str, int, ...) is unexpected -> no retry.
        logger.error(
            f"FMP {endpoint or 'call'} unexpected payload type "
            f"({type(result).__name__}) for {symbol or '?'}. Payload: {result!r}"
        )
        raise FMPError(
            f"FMP {endpoint or 'call'} returned unexpected payload type "
            f"{type(result).__name__} for {symbol or '?'}"
        )
