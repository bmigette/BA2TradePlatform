"""DeterministicScorer - data fetchers.

All fetches go through the ProviderBundle (backtest: parquet/SQLite as_of
cache, hermetic; live: provider TTL caches). Point-in-time is enforced by the
platform providers themselves (fundamentals interfaces take as_of_date /
end_date semantics), plus explicit OHLCV slicing to <= as_of here.

Fetcher layout follows the FactorRanker pattern: module-level functions, no
expert instance required, so the testplatform --prewarm hook can call them and
GA workers share one fetch per symbol.

ERROR POLICY: every broad handler calls ``absorb_if_benign`` first. Only OSError
(a genuine network/disk outage) is absorbed into a degraded result; everything
else -- above all ``FMPHermeticViolation`` and the cache-miss errors -- must
propagate. Swallowing those turns "this backtest silently reached the network /
ran on missing data" into a plausible-looking score, which is the exact failure
mode the hermetic guard exists to make loud. ``ReplayMiss`` is re-raised BEFORE
``absorb_if_benign`` for the same reason and independently of ``BA2_ERROR_MODE``:
an offline replay whose tape lacks a response must stop and say so, never degrade
to an empty section that then compares as a plausible bundle.
"""
from __future__ import annotations

import inspect
import itertools
import threading
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import numpy as np
import pandas as pd

from ba2_common.core.backtest_context import knowable_daily_end
from ba2_common.core.failure_modes import absorb_if_benign
from ba2_common.core.interfaces.MarketDataProviderInterface import ohlcv_identity
from ba2_common.core.replay import (
    ReplayMiss,
    ReplayStatus,
    current_capture,
    record_observation,
    replay_now,
)
from ba2_common.logger import logger
from ba2_providers.fmp_common import TTLCache

# Process-wide caches keyed by symbol (NOT by as_of): the fetched payloads are
# time-invariant within the TTL window; as_of slicing happens below and in the
# pure calculators. Shared across instances + GA workers (FMPRating pattern).
_TTL_SECONDS = 900
_OHLCV_CACHE = TTLCache(_TTL_SECONDS)
# OHLCV needs range-aware caching (a payload is only reusable if it COVERS the
# requested window), which TTLCache's key/value shape cannot express -- so the
# frames live here as {key: _CachedFrame} instead. See ``_covers`` for what
# "covers" means; the frame outlives a backtest run (GA workers are long-lived),
# so coverage is checked at BOTH ends and against the frame's history source.
#
# ONE ENTRY = FRAME + VIEW + LIVE DAY, published by ONE dict assignment (the view is built
# BEFORE it). The serve master runs re-runs in threads: with the frame, its view and its live day
# in three dicts written one after another, a concurrent reader could pair a new frame with the
# old view. Every reader in this module takes the entry once and reads all three off it.
_OHLCV_COVERAGE: dict = {}
# MIRRORS of the entry's ``live_day`` / ``view`` (same keys), kept for readers outside this module
# and for tests; written right after the entry, never read here.
# LIVE ONLY (as_of None) live day: the New York session date on which the cached frame was fetched.
# A live frame is "history up to the last final session"; ``need_from`` only moves FORWARD with the
# wall clock, so the coverage test alone would serve the first frame of the process for its whole life.
# A new NY session date refetches (backtest reads are keyed by coverage only, as before).
_OHLCV_LIVE_DAY: dict = {}
# One OhlcvView per cached frame (same keys as _OHLCV_COVERAGE): the parsed
# dates + column arrays + the fingerprint the technical series memo keys on.
_OHLCV_VIEWS: dict = {}
_OHLCV_EPOCH = itertools.count()
# (index_symbol, as_of, lookback) -> (frame fingerprint, close Series). Every
# symbol in a batch asks for the SAME index slice on the same bar; without this
# the SPY window was rebuilt once per (symbol, bar).
_INDEX_CLOSES_MEMO: "OrderedDict[tuple, tuple]" = OrderedDict()
_INDEX_CLOSES_MAX = 8
# Live analyses run on worker threads and share this memo: the first pass of a session finds
# yesterday's entry stale on several threads at once. Every MUTATION goes under this lock and
# tolerates a key another thread already moved or dropped (it is a cache, not a ledger).
_INDEX_CLOSES_LOCK = threading.Lock()
_STATEMENTS_CACHE = TTLCache(_TTL_SECONDS)
_GRADES_CACHE = TTLCache(_TTL_SECONDS)
_MACRO_CACHE = TTLCache(3600)

# History needed for a 252d momentum + 200d SMA + indicator buffers.
OHLCV_LOOKBACK_DAYS = 600

INDEX_SYMBOL = "SPY"

# The FRED series ``fetch_macro_series`` reads, in the order it reads them. Declared
# here rather than inline in the fetcher so the replay-dependency adapter
# (``ba2_experts.replay_dependencies``) names EXACTLY what the fetcher reads: a second
# hand-kept copy of this tuple is how a warm plan silently stops covering a series the
# expert still asks for. Every id must exist in ``fred_series.SERIES_SPEC``.
MACRO_SERIES_IDS = ("VIXCLS", "UNRATE", "BAA10Y", "T10Y3M")


def reset_caches() -> None:
    """Drop every process-wide cache (tests, and the live /api/reload path).

    TTLCache exposes get_or_call/invalidate, not a bulk clear, so the store is
    reset under its own lock.
    """
    _OHLCV_COVERAGE.clear()
    _OHLCV_LIVE_DAY.clear()
    _OHLCV_VIEWS.clear()
    _INDEX_CLOSES_MEMO.clear()
    # The technical series memo is keyed on an OhlcvView fingerprint, so dropping
    # the frames without dropping it would leave orphans behind (never stale
    # hits -- the epoch in the fingerprint is unique per stored frame -- but
    # ~18MB of arrays nobody can reach again).
    from . import technical
    technical.reset_series_memo()
    for cache in (_OHLCV_CACHE, _STATEMENTS_CACHE, _GRADES_CACHE, _MACRO_CACHE):
        with cache._lock:               # type: ignore[attr-defined]
            cache._store.clear()        # type: ignore[attr-defined]


def _normalized_dates(df: pd.DataFrame) -> tuple:
    """(int64 ns values, tz_aware) for the frame's Date column.

    The comparison ``_slice_to_as_of`` makes, hoisted out of the per-decision
    path: ``pd.to_datetime`` over the whole column ran on EVERY bar of EVERY
    symbol against an immutable cached frame.
    """
    dates = pd.to_datetime(df["Date"])
    tz_aware = dates.dt.tz is not None
    if tz_aware:
        dates = dates.dt.tz_convert("UTC").dt.tz_localize(None)
    return dates.to_numpy(dtype="datetime64[ns]").astype("int64"), tz_aware


def _cutoff_ns(as_of: datetime, tz_aware: bool) -> int:
    """``as_of`` in the same units/awareness as ``_normalized_dates``.

    Mixing awarenesses raises TypeError, and a bare try/except around it would
    silently return the unsliced frame -- i.e. lookahead. So the coercion is
    explicit and identical to the one the boolean-mask version did.
    """
    cutoff = pd.Timestamp(as_of)
    if not tz_aware:
        return int((cutoff.tz_localize(None) if cutoff.tz is not None else cutoff).value)
    cutoff = cutoff.tz_localize("UTC") if cutoff.tz is None else cutoff.tz_convert("UTC")
    return int(cutoff.value)


class OhlcvView:
    """The full cached OHLCV frame for one symbol, plus everything derived from
    it that used to be recomputed once per decision.

    FINGERPRINT / STALENESS. ``fingerprint`` carries a process-unique epoch
    stamped when the payload was stored, the row count, and the last bar's date.
    A frame that changed -- a live re-run after a new bar, a re-fetch over a
    wider window -- produces a NEW view with a NEW epoch, so nothing keyed on the
    old fingerprint can be served for it. ``reset_caches()`` drops views and the
    series memo together.
    """

    __slots__ = ("symbol", "frame", "nrows", "fingerprint", "date_ns", "tz_aware",
                 "ascending", "raw_dates", "closes", "close_s", "high_s", "low_s")

    def __init__(self, symbol: str, df: pd.DataFrame) -> None:
        self.symbol = symbol
        self.frame = df
        self.nrows = len(df)
        self.date_ns, self.tz_aware = _normalized_dates(df)
        # searchsorted is only a legal substitute for the boolean mask when the
        # dates ascend; a non-monotonic frame keeps the mask (and the fast
        # indicator path refuses it, because a slice is then not a prefix).
        self.ascending = bool(np.all(np.diff(self.date_ns) > 0)) if self.nrows > 1 else True
        self.raw_dates = df["Date"].to_numpy()
        self.closes = df["Close"].to_numpy(dtype=float, copy=False)
        # Clean RangeIndex Series for the indicator builders: the provider's own
        # index may be anything, and ``pd.concat(..., axis=1)`` inside the ADX/ATR
        # true-range aligns on it.
        self.close_s = pd.Series(self.closes)
        self.high_s = pd.Series(df["High"].to_numpy(dtype=float, copy=False))
        self.low_s = pd.Series(df["Low"].to_numpy(dtype=float, copy=False))
        self.fingerprint = (next(_OHLCV_EPOCH), self.nrows,
                            int(self.date_ns[-1]) if self.nrows else None)

    def rows_through(self, as_of: Optional[datetime]) -> int:
        """How many rows are dated <= as_of (the causal prefix length)."""
        if as_of is None:
            return self.nrows
        return int(np.searchsorted(self.date_ns, _cutoff_ns(as_of, self.tz_aware),
                                   side="right"))

    def position_of_prefix(self, df: pd.DataFrame) -> Optional[int]:
        """The bar index `df` ends on, IF `df` is a leading prefix of this frame.

        Returns None whenever that cannot be established -- a synthetic frame in
        a test, a replayed bundle whose cached frame is gone, a non-monotonic
        payload. The caller then recomputes from the slice, which is the same
        arithmetic on the same rows.
        """
        if df is None or not self.ascending or self.nrows == 0:
            return None
        n = len(df)
        if n == 0 or n > self.nrows:
            return None
        if "Close" not in df.columns or "Date" not in df.columns:
            return None
        pos = n - 1
        closes = df["Close"].to_numpy(dtype=float, copy=False)
        dates = df["Date"].to_numpy()
        if not (closes[0] == self.closes[0] and closes[pos] == self.closes[pos]):
            return None
        if not (dates[0] == self.raw_dates[0] and dates[pos] == self.raw_dates[pos]):
            return None
        return pos


def frame_view(symbol: str, lookback_days: Optional[int] = None) -> Optional[OhlcvView]:
    """The cached OhlcvView for `symbol`, or None if nothing is cached.

    A pure lookup -- never fetches. ``technical_score`` uses it to index memoised
    indicator series instead of rebuilding them from the slice; a miss simply
    costs the old per-slice path.
    """
    key = _ohlcv_key(symbol, OHLCV_LOOKBACK_DAYS if lookback_days is None else lookback_days)
    entry = _OHLCV_COVERAGE.get(key)
    return entry.view if entry is not None else None


def _ohlcv_key(symbol: str, lookback_days: int) -> str:
    return f"ohlcv|{symbol}|{lookback_days}"


class _CachedFrame(NamedTuple):
    """One cached daily frame and what it is a frame OF.

    ``covered_from``   the start of the window it was fetched for (the lookback anchor);
    ``served_through`` the latest stamp the provider that served it DECLARED it serves
                       (``served_through()``), or None when the provider declares no clamp;
    ``source``         the history source it came from (``history_source()``, else the provider
                       class name);
    ``df``             the frame itself;
    ``view``           its OhlcvView (None when the frame cannot carry one), built from ``df``;
    ``live_day``       LIVE only: the New York session date it was fetched on (None in a backtest).
    """
    covered_from: Any
    served_through: Optional[pd.Timestamp]
    source: str
    df: pd.DataFrame
    view: Optional["OhlcvView"] = None
    live_day: Any = None


def _utc_naive(value: Any) -> pd.Timestamp:
    """``value`` as a naive UTC Timestamp: naive values are read as UTC, as the backtest provider
    reads its own bounds (``price_source._to_utc``)."""
    ts = pd.Timestamp(value)
    return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo is not None else ts


def _series_origin(ohlcv: Any) -> Tuple[str, Optional[pd.Timestamp]]:
    """``(history source, served-through end)`` of the series ``ohlcv`` hands out.

    A BACKTEST provider (``MemoizedOHLCVProvider``) serves each run's series clamped to that run's
    window and declares both: the window end (``served_through``) and the history source
    (``history_source``: fmp and alpaca histories are different caches). A provider that declares no
    clamp -- every live provider -- serves through whatever end it is asked for, so its frame has no
    end of its own (None) and its source is its class.
    """
    source_of = getattr(ohlcv, "history_source", None)
    source = str(source_of()) if source_of is not None else type(ohlcv).__name__
    served_of = getattr(ohlcv, "served_through", None)
    return source, (_utc_naive(served_of()) if served_of is not None else None)


def _covers(entry: Optional[_CachedFrame], *, source: str, need_from: Any,
            need_end: Optional[datetime], served_now: Optional[pd.Timestamp]) -> bool:
    """True when the cached frame holds EVERY bar the current provider would hand this decision.

    THE START: the frame's window starts no later than this decision's lookback.

    THE END (a backtest decision; ``need_end`` is its knowable daily end). The frame was served by
    a provider clamped at ``entry.served_through``; the decision needs every bar stamped up to
    ``need_end``, but never more than the CURRENT provider itself serves (``served_now``) -- so the
    requirement is ``min(need_end, served_now) <= entry.served_through``. The comparison is against
    the END THE PROVIDER DECLARED, not the frame's last bar: a symbol whose history genuinely stops
    early (delisted, or no later bars in the cache) has a short frame from the very provider that
    is asked again, and must not be refetched on every decision. Within a run the provider is the
    same object, so one fetch per symbol per run stays the norm; a later run whose window reaches
    past the frame's end refetches the moment one of its decisions needs a bar the frame cannot
    hold. A frame from an unclamped provider (``served_through`` None) has no end to fall short of.

    THE SOURCE: a frame read from one history source is never served for another.
    """
    if entry is None or entry.source != source:
        return False
    if entry.covered_from is not None and need_from < entry.covered_from:
        return False
    if need_end is None or entry.served_through is None:
        return True
    needed = _utc_naive(need_end)
    if served_now is not None and served_now < needed:
        needed = served_now
    return needed <= entry.served_through


def _slice_to_as_of(df: pd.DataFrame, as_of: Optional[datetime],
                    view: Optional[OhlcvView] = None) -> Optional[pd.DataFrame]:
    """Causal slice: keep rows dated <= as_of, matching the frame's tz-awareness.

    With a `view` for this exact frame the cut is a searchsorted on the dates
    parsed ONCE when the payload was cached; without one it falls back to parsing
    the column and masking, which is what this always did.
    """
    if df is None or df.empty or "Date" not in df.columns:
        return df
    if as_of is None:
        return df
    if view is not None and view.frame is df and view.ascending:
        # .copy() so the returned slice is independent of the cached payload,
        # exactly as the boolean mask below always was.
        return df.iloc[:view.rows_through(as_of)].copy()
    dates = pd.to_datetime(df["Date"])
    cutoff = pd.Timestamp(as_of)
    if dates.dt.tz is None:
        cutoff = cutoff.tz_localize(None) if cutoff.tz is not None else cutoff
    else:
        cutoff = cutoff.tz_localize("UTC") if cutoff.tz is None else cutoff.tz_convert("UTC")
        dates = dates.dt.tz_convert("UTC")
    return df[dates <= cutoff]


def _live_session_day(now) -> object:
    """The New York calendar date of ``now`` (naive values are read as UTC): the refresh key of a
    LIVE frame."""
    ts = pd.Timestamp(now)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
    return ts.tz_convert("America/New_York").date()


def _replaying() -> bool:
    """An offline REPLAY is active: every clock read consumes a recorded one, so none may be added."""
    context = current_capture()
    return context is not None and context.is_replay


def _capturing() -> bool:
    """A LIVE capture is active (not a replay, where nothing may be recorded and no clock read consumed)."""
    context = current_capture()
    return context is not None and not context.is_replay


def _record_memoised_ohlcv(providers, symbol: str, need_from, now, frame) -> None:
    """Record, against the analysis being captured, the OHLCV read that a process memo answered.

    The frame of a symbol (and the index's) is fetched once per process and session day and then served
    from memory to every later analysis of the pass. Such an analysis reached no provider, so the tap on
    ``get_ohlcv_data`` recorded nothing for it -- yet its bundle holds that frame, and a replay of its gather
    asks the tape for it (the replay has no memo). The read is therefore recorded HERE, under the identity
    the tap would have written for the request ``fetch_ohlcv`` makes, with the frame the memo holds (the
    very frame the provider returned). Same pattern as ``fetch_macro_series`` for the FRED memo. Capture
    only: a no-op when nothing is being captured, and the memo keeps serving exactly as before.

    The identity is built from the provider method's own signature (defaults applied), never restated.
    """
    if not _capturing():
        return
    provider = providers.ohlcv()
    bound = inspect.signature(provider.get_ohlcv_data).bind(
        symbol=symbol, start_date=need_from, end_date=now, interval="1d")
    bound.apply_defaults()
    record_observation(
        provider="market_data", method="get_ohlcv_data",
        identity=ohlcv_identity({"self": provider, **bound.arguments}),
        payload=frame, provenance=ReplayStatus.PROVENANCE_MEMO_CACHE)


def fetch_ohlcv(providers, symbol: str, as_of: Optional[datetime],
                lookback_days: int = OHLCV_LOOKBACK_DAYS,
                _now: Optional[datetime] = None) -> Optional[pd.DataFrame]:
    """Daily OHLCV ascending by date, sliced to <= as_of (causal).

    ``_now`` (internal, ``fetch_index_closes`` only): the clock read the caller ALREADY made for this
    request, so a live call reads the clock once, as it always did. None reads it here.

    ONE provider fetch per symbol per run (plan §4): the payload is cached on the
    symbol alone and each bar gets its own local slice. Keying the cache by as_of
    -- or bypassing it whenever as_of is set, as this used to -- re-pulled the
    full 600-day window for every symbol on every bar of every GA trial.
    """
    return _fetch_ohlcv_entry(providers, symbol, as_of, lookback_days, _now)[0]


def _fetch_ohlcv_entry(providers, symbol: str, as_of: Optional[datetime], lookback_days: int,
                       _now: Optional[datetime]) -> Tuple[Optional[pd.DataFrame], Optional[_CachedFrame]]:
    """``fetch_ohlcv``'s body: the slice AND the cache entry it was cut from (None when nothing is
    cached), so a caller that memoises against the frame (``fetch_index_closes``) keys on THIS
    frame's fingerprint, never on whatever another thread published since."""
    # The cached payload must COVER every bar that will ask for it. Bars advance
    # forward, so anchoring the window on the FIRST as_of seen (minus the
    # lookback) and ending at "now" covers the whole run in one fetch. Anchoring
    # it on `now` instead silently returns an empty causal slice for every
    # historical bar -- the backtest then trades nothing and looks merely idle.
    # replay_now(None), not _utcnow(): BOTH ends of this window reach the OHLCV
    # provider's REQUEST IDENTITY, and an identity key holding a raw wall-clock
    # value can never be matched again -- the recorded request would be
    # unreproducible by construction (see ba2_common.core.replay.observe). Passing
    # None (never as_of) keeps the semantics exactly as they were: the window ends
    # at "now" even in a backtest, because bars advance forward into it.
    now = replay_now(None) if _now is None else _now
    need_from = ((as_of or now) - timedelta(days=lookback_days)).replace(tzinfo=None)
    key = _ohlcv_key(symbol, lookback_days)
    entry = _OHLCV_COVERAGE.get(key)
    df = entry.df if entry is not None else None
    live_day = _live_session_day(now) if as_of is None else None
    stale_live = as_of is None and df is not None and entry.live_day != live_day
    # Slice to what is KNOWABLE at the decision, not to the decision's own stamp: on an intraday
    # backtest clock the decision session's daily bar is not finished at 09:30 (live holds only
    # the prior session's). The cutoff comes from the clock owner via the OHLCV provider; it is
    # ``as_of`` itself live and on a daily clock. It is also the END the cached frame must reach.
    cutoff = knowable_daily_end(providers, as_of)
    ohlcv = providers.ohlcv()
    source, served_now = _series_origin(ohlcv)
    if stale_live or not _covers(entry, source=source, need_from=need_from,
                                 need_end=cutoff, served_now=served_now):
        if df is not None and not stale_live:
            logger.debug("DeterministicScorer: cached %s frame does not cover the decision at %s "
                         "(source %s, served through %s); refetching", symbol, as_of, source,
                         served_now)
        try:
            # This reader caches the whole series for the run and slices it per decision through
            # ``knowable_daily_end`` below, so on a backtest provider it asks for the UNSLICED series
            # explicitly (every other daily read is clamped to the knowable history by default).
            # Live providers have no such method and are read as before.
            fetch = getattr(ohlcv, "get_ohlcv_data_unsliced", None) or ohlcv.get_ohlcv_data
            df = fetch(symbol=symbol, start_date=need_from, end_date=now, interval="1d")
        except ReplayMiss:
            raise
        except ReplayMiss:
            raise
        except Exception as e:          # noqa: BLE001 - hermetic/defect errors re-raise
            absorb_if_benign(e)
            logger.warning("DeterministicScorer OHLCV fetch failed for %s: %s", symbol, e)
            return None, entry
        if df is None or getattr(df, "empty", True) or "Close" not in df.columns:
            return None, entry
        # ``served_now`` is what the provider DECLARED (its run window end), never this frame's last
        # bar: see ``_covers`` for why a short history must not read as "not covered".
        # A NEW payload means a NEW view and a new epoch in its fingerprint, so
        # nothing memoised against the previous frame can be served for it. Built FIRST, then
        # frame + view + live day are published in ONE assignment (see _OHLCV_COVERAGE).
        entry = _CachedFrame(need_from, served_now, source, df, _build_view(symbol, df),
                             live_day if as_of is None else None)
        _OHLCV_COVERAGE[key] = entry
        _OHLCV_VIEWS[key] = entry.view
        if as_of is None:
            _OHLCV_LIVE_DAY[key] = live_day
        else:
            _OHLCV_LIVE_DAY.pop(key, None)
    elif as_of is None:
        # Served from the process memo: no provider was reached, so say what the request WAS (capture only).
        _record_memoised_ohlcv(providers, symbol, need_from, now, df)
    if df is None or getattr(df, "empty", True) or "Close" not in df.columns:
        return None, entry
    out = _slice_to_as_of(df, cutoff, entry.view)
    if out is None or out.empty:
        return None, entry
    return out.reset_index(drop=True), entry


def _build_view(symbol: str, df: pd.DataFrame) -> Optional[OhlcvView]:
    """An OhlcvView for a freshly cached payload, or None if it cannot carry one.

    A frame without Date/High/Low (or with unparseable dates) simply gets no
    view: slicing falls back to the mask and the indicators to the per-slice
    path. Both produce the same numbers -- the view is a speed structure, never
    a source of truth -- so this absorbs ValueError/TypeError/KeyError from the
    parse and nothing else.
    """
    if df is None or getattr(df, "empty", True):
        return None
    if not {"Date", "Close", "High", "Low"}.issubset(df.columns):
        return None
    try:
        return OhlcvView(symbol, df)
    except (ValueError, TypeError, KeyError) as e:
        logger.warning("DeterministicScorer: no OHLCV view for %s (%s); the "
                       "per-slice indicator path will be used.", symbol, e)
        return None


def fetch_statements(providers, symbol: str, as_of: Optional[datetime],
                     lookback_periods: int = 6) -> Dict[str, Any]:
    """Annual income/balance/cashflow statements, latest-first, point-in-time.

    Passes the as_of down so the provider's filing-date (fillingDate) pre-pass
    drops statements not yet FILED at that date (no lookahead). Live (as_of
    None) skips the pre-pass and uses the latest available. Returns
    {'balance': [...], 'income': [...], 'cashflow': [...]} (provider dict
    format, snake_case fields).
    """
    # replay_now(as_of), not a raw wall clock: ``ref`` becomes the ``end_date`` of
    # three tapped statement requests, and an identity key holding an un-replayed
    # ``datetime.now()`` can never be matched again -- the recorded response would
    # be unreproducible by construction (see ba2_common.core.replay.observe).
    # as_of given => returned unchanged, so the historical path is untouched.
    ref = replay_now(as_of)
    det = providers.fundamentals_details()
    out: Dict[str, Any] = {}
    for key, fn in (("balance", det.get_balance_sheet),
                    ("income", det.get_income_statement),
                    ("cashflow", det.get_cashflow_statement)):
        kwargs = dict(symbol=symbol, frequency="annual", end_date=ref,
                      lookback_periods=lookback_periods, format_type="dict")
        if as_of is not None:
            kwargs["as_of"] = as_of  # activates the filing-date filter
        try:
            stmts = fn(**kwargs)
        except ReplayMiss:
            raise
        except Exception as e:          # noqa: BLE001 - hermetic/defect errors re-raise
            absorb_if_benign(e)
            logger.warning("DeterministicScorer %s fetch failed for %s: %s", key, symbol, e)
            out[key] = []
            continue
        out[key] = stmts.get("statements", []) if isinstance(stmts, dict) else []
    _warn_once_if_no_statements(symbol, out, as_of)
    return out


# One warning per process: a per-symbol-per-bar warning would emit tens of
# thousands of lines in a GA trial and be ignored, which is how a silently dead
# section survives a whole grid.
_NO_STATEMENTS_WARNED = False


def _warn_once_if_no_statements(symbol: str, out: Dict[str, Any],
                                as_of: Optional[datetime]) -> None:
    """Make an empty FUNDAMENTAL section audible.

    With no statements the section scores None and renormalizes away, so
    w_fundamental / fw_* / z_veto / altman_variant / fscore_disqualify /
    scale_accel / fundamentals_max_age_days all become GA genes that cannot move
    anything -- a grid then reports a clean OOS number for a search space that
    was half dead. The usual cause is a SHALLOW statement cache: the disk cache
    is keyed without depth, so whichever expert warmed it first fixed the depth
    for everyone (FactorRanker asks for 1 period).
    """
    global _NO_STATEMENTS_WARNED
    if _NO_STATEMENTS_WARNED or any(out.get(k) for k in ("income", "balance", "cashflow")):
        return
    _NO_STATEMENTS_WARNED = True
    logger.warning(
        "DeterministicScorer: NO point-in-time statements for %s at as_of=%s -- the "
        "FUNDAMENTAL section will be empty and every fundamental setting is an inert "
        "GA gene. Re-warm the statement caches (they are keyed without depth, so a "
        "1-period warm pins them) before trusting a grid result.",
        symbol, as_of.date() if as_of else "live")


def reset_statement_warning() -> None:
    """Re-arm the once-per-process warning (tests, and long-lived workers)."""
    global _NO_STATEMENTS_WARNED
    _NO_STATEMENTS_WARNED = False


def fetch_past_earnings(providers, symbol: str, as_of: Optional[datetime],
                        lookback_periods: int = 16) -> list:
    """Reported-vs-estimated quarterly earnings rows, point-in-time.

    An earnings ANNOUNCEMENT is public on its report date, so `end_date=as_of`
    is the correct no-lookahead window here -- unlike a financial statement,
    which additionally needs its FILING date checked. 16 quarters gives the SUE
    standardization (4 years) enough dispersion history.
    """
    # replay_now(as_of): ``ref`` is the tapped request's ``end_date`` (see
    # fetch_statements above).
    ref = replay_now(as_of)
    det = providers.fundamentals_details()
    try:
        out = det.get_past_earnings(symbol=symbol, frequency="quarterly", end_date=ref,
                                    lookback_periods=lookback_periods, format_type="dict")
    except ReplayMiss:
        raise
    except Exception as e:              # noqa: BLE001 - hermetic/defect errors re-raise
        absorb_if_benign(e)
        logger.warning("DeterministicScorer past-earnings fetch failed for %s: %s", symbol, e)
        return []
    return out.get("earnings", []) if isinstance(out, dict) else []


def fetch_grades_history(api_key: str, symbol: str) -> list:
    """Dated FMP analyst-grade history, re-using FMPRating's cached fetcher
    (TTLCache + backtest disk cache; no-lookahead filtering is done by the
    analyst calculator at as_of)."""
    from ba2_experts.FMPRating import fetch_grades_historical_cached
    try:
        return fetch_grades_historical_cached(api_key, symbol) or []
    except ReplayMiss:
        raise
    except Exception as e:              # noqa: BLE001 - hermetic/defect errors re-raise
        absorb_if_benign(e)
        logger.warning("DeterministicScorer grades fetch failed for %s: %s", symbol, e)
        return []


def fetch_price_targets(api_key: str, symbol: str) -> list:
    """Dated individual analyst price targets, re-using FMPRating's cached
    fetcher (TTLCache + backtest disk cache). Each row carries publishedDate, so
    the no-lookahead filtering happens in the pure calculator at as_of."""
    from ba2_experts.FMPRating import fetch_price_target_history_cached
    try:
        return fetch_price_target_history_cached(api_key, symbol) or []
    except ReplayMiss:
        raise
    except Exception as e:              # noqa: BLE001 - hermetic/defect errors re-raise
        absorb_if_benign(e)
        logger.warning("DeterministicScorer price-target fetch failed for %s: %s", symbol, e)
        return []


def _index_frame_serves(providers, entry: Optional[_CachedFrame], as_of: Optional[datetime]) -> bool:
    """Whether the cached index frame behind an ``_INDEX_CLOSES_MEMO`` hit would ALSO be served to
    this decision by ``fetch_ohlcv``. The memo is keyed on the decision, not on the provider, so a
    hit from another run (other history source, or a window that ended earlier) must fall through
    to the fetch, which refetches.

    A backtest decision gets the full ``_covers`` test. A LIVE hit checks the source only: the start
    and the session day need the wall clock, and reading it here would add a clock read to every
    captured analysis the replay tapes do not hold.
    """
    source, served_now = _series_origin(providers.ohlcv())
    if as_of is None:
        return entry is not None and entry.source == source
    need_from = (as_of - timedelta(days=OHLCV_LOOKBACK_DAYS)).replace(tzinfo=None)
    return _covers(entry, source=source, need_from=need_from,
                   need_end=knowable_daily_end(providers, as_of), served_now=served_now)


def fetch_index_closes(providers, as_of: Optional[datetime],
                       index_symbol: str = INDEX_SYMBOL) -> Optional[pd.Series]:
    """Index (SPY) close series for the macro trend input.

    Memoised on (index_symbol, as_of): the answer does not depend on the symbol
    being scored, yet every symbol in a batch asks for it on the same bar -- the
    same SPY slice was rebuilt ~97x per date. The frame's fingerprint is part of
    the stored value (not the key, which would need the fetch to compute), so a
    re-fetched or reset frame misses instead of serving a stale index.
    """
    key = (index_symbol, str(as_of) if as_of is not None else "live", OHLCV_LOOKBACK_DAYS)
    view_key = _ohlcv_key(index_symbol, OHLCV_LOOKBACK_DAYS)
    hit = _INDEX_CLOSES_MEMO.get(key)
    live_now = None     # the ONE clock read a live call makes, handed on to fetch_ohlcv on a miss
    if hit is not None:
        fingerprint, closes = hit
        entry = _OHLCV_COVERAGE.get(view_key)      # read ONCE: frame, view and live day belong together
        current = entry.view if entry is not None else None
        fresh = (current is not None and current.fingerprint == fingerprint
                 and _index_frame_serves(providers, entry, as_of))
        if fresh and as_of is None and not _replaying():
            # LIVE FRESHNESS, the per-symbol frames' rule (``fetch_ohlcv``'s ``stale_live``). The key is
            # the constant "live" and the SPY frame is only refreshed inside ``fetch_ohlcv``, which only a
            # miss reaches -- so without this a long-running app scored the macro trend on the SPY
            # closes of its FIRST analysis until a restart. A frame fetched on an earlier New York
            # session day misses; ``fetch_ohlcv`` then refetches it (once per day) and the memo refills.
            # The clock read: off capture it records nothing; under capture it is the read this hit
            # always made (recorded below), and on a miss it is handed to ``fetch_ohlcv`` instead of a
            # second read. A REPLAY reads no clock here (its memo starts empty per analysis), so a
            # replayed analysis consumes exactly the clock reads it did before.
            live_now = replay_now(None)
            fresh = entry.live_day == _live_session_day(live_now)
        if fresh:
            with _INDEX_CLOSES_LOCK:
                if key in _INDEX_CLOSES_MEMO:
                    _INDEX_CLOSES_MEMO.move_to_end(key)
            if as_of is None and _capturing():
                # The memo spares the slice, not the READ: this analysis still read the index frame (and the
                # clock for its window), so record both exactly where ``fetch_ohlcv`` would have.
                now = live_now if live_now is not None else replay_now(None)
                need_from = (now - timedelta(days=OHLCV_LOOKBACK_DAYS)).replace(tzinfo=None)
                _record_memoised_ohlcv(providers, index_symbol, need_from, now,
                                       entry.df)   # the frame the hit's view was built from
            return closes
        with _INDEX_CLOSES_LOCK:
            _INDEX_CLOSES_MEMO.pop(key, None)
    df, entry = _fetch_ohlcv_entry(providers, index_symbol, as_of, OHLCV_LOOKBACK_DAYS, live_now)
    if df is None or "Close" not in df.columns:
        return None
    closes = df["Close"]
    view = entry.view if entry is not None else None
    if view is not None:
        with _INDEX_CLOSES_LOCK:
            _INDEX_CLOSES_MEMO[key] = (view.fingerprint, closes)
            _INDEX_CLOSES_MEMO.move_to_end(key)
            while len(_INDEX_CLOSES_MEMO) > _INDEX_CLOSES_MAX:
                _INDEX_CLOSES_MEMO.popitem(last=False)
    return closes


def _observation_series(rows: Any) -> Optional[pd.Series]:
    """FRED-style [{date, value}, ...] -> ascending float Series.

    The regime calculators need HISTORY (z-scores, trailing averages, Sahm's
    12-month minimum), not a single latest reading: handing them a scalar -- or
    a 1-element Series -- makes every one of them return None, which is how
    three of the seven macro inputs came to be permanently dead.
    """
    if rows is None:
        return None
    if isinstance(rows, dict):
        rows = rows.get("observations", rows.get("values", []))
    if not isinstance(rows, (list, tuple)) or not rows:
        return None
    pairs: List[tuple] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        val = r.get("value", r.get("v"))
        if val in (None, ".", ""):
            continue
        try:
            pairs.append((str(r.get("date") or r.get("d") or ""), float(val)))
        except (TypeError, ValueError):
            continue
    if not pairs:
        return None
    pairs.sort(key=lambda p: p[0])      # ascending by observation date
    return pd.Series([v for _, v in pairs])


def fetch_macro_series(providers, as_of: Optional[datetime]) -> Dict[str, Any]:
    """Point-in-time macro inputs, read from the FRED disk cache.

    Deliberately does NOT go through the ProviderBundle. This mirrors the analyst path
    above (``fetch_grades_history`` calls a module-level cached fetcher directly): the
    macro store is a flat per-series file, not a provider, and routing it through the
    bundle would mean inventing a bundle method whose only implementation reads those
    same files.

    HISTORY. Until 2026-08-11 this read ``providers.macro()`` behind a
    ``hasattr`` guard. No bundle has ever defined ``macro()``, so the guard was always
    False and every input here returned None -- in live AND backtest. The regime
    composite renormalized onto its one surviving input and "macro" silently became
    ``+1 if SPY > SMA200 else -1``. The guard is gone: a missing series now raises out
    of ``get_series_as_of`` rather than degrading to a plausible-looking zero.

    NO LOOKAHEAD, BT == LIVE. ``get_series_as_of`` shows a decision only the rows FRED
    had first published strictly before its decision label -- live, the New York date
    of the decision; a daily backtest bar D, the next session N(D) (bar D decides on
    D's close and fills at N(D)'s open, so it IS that live decision). One function, one
    rule, both paths. So a bar on 2024-01-31 cannot see January's unemployment rate
    (first published 2024-02-02), and a bar on d does not see BAA10Y's print for d
    (first published on d+1). A payload that cannot establish availability is refused
    (``MacroAvailabilityUnknown``), not degraded.

    There is no PMI input: ISM's NAPM no longer exists on FRED and every free
    stand-in is scaled differently from the 50-boundary ``pmi_score`` expects. See
    ``ba2_providers.macro.fred_series.SERIES_SPEC``.
    """
    from ba2_providers.macro import fred_series

    out: Dict[str, Any] = {"vix": None, "unrate_series": None,
                           "spread_10y3m_series": None, "oas_series": None}

    # str(): as_of may be a datetime (engine) or an ISO string (tools/tests), and
    # get_series_as_of accepts both -- the memo key must not care which.
    #
    # ONE KEY FOR THE WHOLE PROCESS on the live path. These four series are
    # economy-wide: identical for every symbol in a batch and for every analysis in
    # a tick, which is the entire reason the memo exists (~95ms of series rebuilding
    # per analysis without it). CAPTURE MUST NOT CHANGE THAT. A key of
    # "analysis:<id>" turned the memo off for exactly the runs it was measuring --
    # an instrument that changes what it measures is not an instrument -- and the
    # thing it was reaching for (every analysis's bundle carrying its macro reads)
    # is what ``_series`` records below, without touching the cache.
    #
    # The live key carries the DECISION LABEL: what a live read may see changes when the
    # label does (a row becomes visible the day after its first release), so a memo from
    # yesterday's label must not serve today's decision. Within a label it is still ONE key.
    _key_suffix = (str(as_of) if as_of is not None
                   else f"live:{fred_series.decision_label(None).isoformat()}")

    def _series(series_id: str):
        """The series, and the observation that says this analysis read it.

        The tap on ``get_series_as_of`` records the analysis that actually LOADED;
        an analysis served out of the memo never enters that function, so its
        bundle would hold macro values with no observation behind them --
        unreplayable, and silently so. The memo hit is therefore recorded here,
        through the same identity the tap writes (``series_identity``, imported
        rather than restated) and the same provenance: this store never reaches the
        network, so every value here came off disk whichever path served it.
        """
        loaded = []

        def _load():
            loaded.append(series_id)
            return fred_series.get_series_as_of(series_id, as_of)

        series = _MACRO_CACHE.get_or_call(f"{series_id}__{_key_suffix}", _load)
        if not loaded:
            record_observation(
                provider="macro", method="get_series_as_of",
                identity=fred_series.series_identity(
                    {"series_id": series_id, "as_of": as_of}),
                payload=series, provenance=ReplayStatus.PROVENANCE_DISK_CACHE)
        return series

    # Keyed by MACRO_SERIES_IDS so the tuple the dependency adapter declares is the
    # tuple this function reads.
    vix_id, unrate_id, oas_id, spread_id = MACRO_SERIES_IDS
    try:
        vix = _series(vix_id)
        out["vix"] = float(vix.iloc[-1]) if len(vix) else None
        out["unrate_series"] = _series(unrate_id)
        # Credit: Moody's Baa less 10y, NOT the ICE HY OAS the key name still reflects
        # -- FRED serves ICE indices on a rolling ~3y licence. credit_score z-scores
        # its input, so the substitution is unit-safe.
        out["oas_series"] = _series(oas_id)
        out["spread_10y3m_series"] = _series(spread_id)
    except ReplayMiss:
        raise
    except Exception as e:              # noqa: BLE001 - hermetic/defect errors re-raise
        absorb_if_benign(e)
        logger.warning("DeterministicScorer macro series failed: %s", e)
    return out
