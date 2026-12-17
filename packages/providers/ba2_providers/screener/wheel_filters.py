"""The wheel / cash-secured-put screen: N-session average volume, trend, quality, and the 1-month volatility rank key.

ONE function per computation, called by BOTH screens, so live and the backtest cannot disagree:
  * live  ``ba2_providers.StockScreener.StockScreener.screen()`` (and its ``as_of`` path): the bars come from the vendor's
    daily history (``_fetch_history_bulk``), the statements from the vendor (``load_statement_rows``);
  * backtest ``ba2_providers.screener.live_sim.select_from_columns`` (the daily-panel gate, its per-trial prune and the
    job's static superset): the bars come from the panel's raw ``c`` / ``v`` arrays, the statements from the hermetic
    disk cache (``panel_quality_states``).

EVERY SETTING DEFAULTS TO OFF (``WHEEL_OFF_VALUES`` = ``deploy_parity.SCREENER_OPTIONAL_OFF_VALUES``): a settings dict
without these keys (every instance, stored backtest row and running job from before 2026-12) selects exactly what it
selected before.  The keys are optional BY CONTRACT -- unlike ``SCREENER_SELECTION_KEYS`` they are never required --
because "absent" and "off" are the same value on both sides (``StockScreener._DEFAULTS`` is pinned equal by a test).

FINISHED SESSIONS ONLY.  The window is the symbol's bars dated in ``[D - (WHEEL_LOOKBACK_DAYS + 5) days, D)`` for the
morning of session D: live drops the vendor's forming bar dated today, the panel reads positions ``< p``.  The calendar
cut is live's own (``_fetch_history_bulk``: ``anchor - (lookback + 5)``), the panel's ``_lo_index`` is the same rule.  A
bar with no close or no volume is not a bar (the panel builder drops those rows too).  The criteria read only the LAST
n closes / volumes of that window, so a panel whose first session lies inside the window is still exact for a symbol
with enough closes; one that cannot tell refuses (``live_sim``).

THE CRITERIA (thresholds are module constants, not settings):
  * average volume: mean volume of the last ``avg_volume_days`` finished sessions (fewer bars = dropped, counted);
  * trend: close > SMA50, close > SMA200, SMA50 > SMA200 and the 126-session return > 0, on the last finished close
    (fewer than 200 closes = dropped, counted);
  * volatility_1m: ANNUALISED sample standard deviation (ddof 1, x sqrt(252)) of the last 21 daily close-to-close
    returns (22 closes); a rank key only, sorted descending, a name without 22 closes ranks LAST (never dropped);
  * quality, point in time: the newest ANNUAL statements whose filing is visible at the decision instant
    (``FMPCompanyDetailsProvider.filter_statements_by_date``, the rule DeterministicScorer's statements go through):
    free cash flow > 0, revenue growth vs the prior fiscal year > 5 %, net margin > 5 %, total debt / equity < 1
    (equity <= 0 fails), ROE = net income / equity > 10 %.  A symbol without usable statements is dropped under
    ``dropped_quality_unavailable`` -- never silently, never "passes".

WHY ANNUAL AND NOT TTM / LATEST QUARTER (2026-12).  The owner's screen states TTM figures and the latest quarter's
debt/equity.  The local statement cache holds ANNUAL statements for 816 of the 820 large-cap option names back to
~2007 and NO quarterly statements at all; the vendor's quarterly history is fetched 20 periods deep
(``STATEMENT_HISTORY_DEPTH``), i.e. a TTM year-over-year growth would only exist from ~2023 on, after a new prewarm.
The latest FILED fiscal year is the point-in-time figure the backtest can reproduce for the whole grid window, so it
is the basis on both sides (``QUALITY_STATEMENT_FREQUENCY``).
"""
from __future__ import annotations

import bisect
import math
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ba2_common.core.deploy_parity import SCREENER_OPTIONAL_OFF_VALUES
from ba2_common.logger import logger

# ---------------------------------------------------------------------------------------------------- constants
#: Calendar days of finished daily bars every bar criterion reads (>= 200 sessions + holidays). Equal to
#: ``StockScreener.SCREENER_HISTORY_WINDOW_DAYS``, so live shares the screen's one cached window per symbol.
WHEEL_LOOKBACK_DAYS = 400
#: live's window pad (``_fetch_history_bulk``: ``anchor - (lookback + 5)``), = ``live_sim.CALENDAR_PAD``
CALENDAR_PAD = 5

AVG_VOLUME_DAYS_MAX = 250
TREND_SMA_FAST = 50
TREND_SMA_SLOW = 200
TREND_RETURN_SESSIONS = 126
TREND_MIN_CLOSES = max(TREND_SMA_SLOW, TREND_RETURN_SESSIONS + 1)
VOLATILITY_SESSIONS = 21
VOLATILITY_ANNUALISATION = math.sqrt(252.0)
VOLATILITY_SORT_METRIC = "volatility_1m"
#: the rank key of a candidate without 22 closes: below every real volatility (>= 0), so it ranks last
VOLATILITY_UNKNOWN_KEY = -1.0

QUALITY_STATEMENT_FREQUENCY = "annual"
QUALITY_MIN_FCF = 0.0                # free cash flow > 0
QUALITY_MIN_REVENUE_GROWTH = 0.05    # revenue vs the prior fiscal year > +5 %
QUALITY_MIN_NET_MARGIN = 0.05        # net income / revenue > 5 %
QUALITY_MAX_DEBT_TO_EQUITY = 1.0     # total debt / stockholders' equity < 1 (equity <= 0 fails)
QUALITY_MIN_ROE = 0.10               # net income / stockholders' equity > 10 %
STATEMENT_KINDS = ("income", "balance", "cashflow")

#: unprefixed keys (the backtest gate's vocabulary; live reads ``screener_<key>``) and their OFF values
WHEEL_KEYS = ("avg_volume_min", "avg_volume_days", "trend_filter", "quality_filter")
WHEEL_OFF_VALUES = dict(SCREENER_OPTIONAL_OFF_VALUES)
assert tuple(WHEEL_OFF_VALUES) == WHEEL_KEYS


# ---------------------------------------------------------------------------------------------------- settings
@dataclass(frozen=True)
class WheelSettings:
    avg_volume_min: float
    avg_volume_days: int
    trend: bool
    quality: bool
    sort_volatility: bool

    @property
    def bar_stage_runs(self) -> bool:
        """The bar stage runs for the average-volume floor, the trend filter or the volatility ordering."""
        return self.avg_volume_min > 0 or self.trend or self.sort_volatility

    @property
    def active(self) -> bool:
        return self.bar_stage_runs or self.quality


def _flag(value: Any, key: str) -> bool:
    from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
    try:
        return coerce_bool(value)
    except ValueError:
        raise ValueError(f"screener setting {key}={value!r} is not a readable on/off value") from None


def _raw(settings: Dict[str, Any], key: str) -> Any:
    """The value of ``key`` under its unprefixed or ``screener_`` name; absent (or None) = the key's OFF value.

    NOTE on CLAUDE.md's "no .get() defaults" rule: these four keys are optional BY CONTRACT (module docstring). Their
    absence is the state of every pre-2026-12 instance, stored row and job, and reading it as OFF is what keeps them
    bit-for-bit unchanged; the OFF values are one explicit table shared with the deploy contract."""
    v = settings.get(key)
    if v is None:
        v = settings.get(f"screener_{key}")
    return WHEEL_OFF_VALUES[key] if v is None else v


def parse_avg_volume_min(value: Any) -> float:
    """``avg_volume_min`` as a finite number >= 0 (0 = off). Raises ``ValueError`` naming the key on anything else
    ("2M", "", NaN, a negative, a bool): never a silent default. THE reader of this key, live and backtest."""
    try:
        if isinstance(value, bool):
            raise TypeError
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"screener avg_volume_min must be a number >= 0 (0 = off), got {value!r}") from None
    if not math.isfinite(v) or v < 0:
        raise ValueError(f"screener avg_volume_min must be a finite number >= 0 (0 = off), got {value!r}")
    return v


def parse_avg_volume_days(value: Any) -> int:
    """``avg_volume_days`` as a whole number of sessions ("60", 60.0 and "60.0" are 60; 30.7, "sixty", a bool raise
    ``ValueError`` naming the key). THE reader of this key, live and backtest."""
    try:
        if isinstance(value, bool):
            raise TypeError
        f = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"screener avg_volume_days must be a whole number of sessions, got {value!r}") from None
    if not math.isfinite(f) or f != int(f):
        raise ValueError(f"screener avg_volume_days must be a whole number of sessions, got {value!r}")
    return int(f)


def wheel_settings(settings: Dict[str, Any], *, sort_metric: Optional[str]) -> WheelSettings:
    """The wheel criteria a settings dict turns on. Raises ``ValueError`` on a value nothing can mean."""
    vmin = parse_avg_volume_min(_raw(settings, "avg_volume_min"))
    days = parse_avg_volume_days(_raw(settings, "avg_volume_days"))
    if vmin > 0 and not 1 <= days <= AVG_VOLUME_DAYS_MAX:
        raise ValueError(f"screener avg_volume_days must be in [1, {AVG_VOLUME_DAYS_MAX}] when avg_volume_min is on, "
                         f"got {days}")
    return WheelSettings(avg_volume_min=vmin, avg_volume_days=days,
                         trend=_flag(_raw(settings, "trend_filter"), "trend_filter"),
                         quality=_flag(_raw(settings, "quality_filter"), "quality_filter"),
                         sort_volatility=(sort_metric == VOLATILITY_SORT_METRIC))


# ---------------------------------------------------------------------------------------------------- bar criteria
def window_cutoff(anchor_date: str) -> str:
    """First calendar date of the window for the morning of ``anchor_date`` (live's ``_fetch_history_bulk`` cut)."""
    return (date.fromisoformat(anchor_date[:10]) - timedelta(days=WHEEL_LOOKBACK_DAYS + CALENDAR_PAD)).isoformat()


def bars_window(bars: Sequence[Dict[str, Any]], anchor_date: str) -> Tuple[np.ndarray, np.ndarray]:
    """LIVE: ``(closes, volumes)`` (float64, oldest first) of the finished bars dated in [cutoff, anchor_date)."""
    cut = window_cutoff(anchor_date)
    closes, vols = [], []
    for b in bars:
        d = str(b.get("date") or "")[:10]
        c, v = b.get("close"), b.get("volume")
        if cut <= d < anchor_date[:10] and c is not None and v is not None:
            closes.append(float(c))
            vols.append(float(v))
    return np.array(closes, dtype=np.float64), np.array(vols, dtype=np.float64)


def avg_volume_last(volumes: np.ndarray, n: int) -> Optional[float]:
    """Mean volume of the last ``n`` finished sessions; None when there are fewer than ``n``."""
    if volumes.size < n:
        return None
    return float(np.mean(volumes[-n:]))


def trend_ok(closes: np.ndarray) -> Optional[bool]:
    """close > SMA50, close > SMA200, SMA50 > SMA200 and the 126-session return > 0; None below 200 closes."""
    if closes.size < TREND_MIN_CLOSES:
        return None
    c = float(closes[-1])
    sma_fast = float(np.mean(closes[-TREND_SMA_FAST:]))
    sma_slow = float(np.mean(closes[-TREND_SMA_SLOW:]))
    base = float(closes[-(TREND_RETURN_SESSIONS + 1)])
    if base <= 0:
        return False
    return bool(c > sma_fast and c > sma_slow and sma_fast > sma_slow and c / base - 1.0 > 0)


def volatility_1m(closes: np.ndarray) -> Optional[float]:
    """Annualised sample std of the last 21 daily close-to-close returns; None below 22 closes."""
    if closes.size < VOLATILITY_SESSIONS + 1:
        return None
    w = closes[-(VOLATILITY_SESSIONS + 1):]
    r = w[1:] / w[:-1] - 1.0
    return float(np.std(r, ddof=1) * VOLATILITY_ANNUALISATION)


def volatility_sort_key(v: Optional[float]) -> float:
    return VOLATILITY_UNKNOWN_KEY if v is None or not math.isfinite(v) else float(v)


@dataclass(frozen=True)
class BarCriteria:
    n_bars: int
    avg_volume: Optional[float]
    trend: Optional[bool]
    volatility: Optional[float]


def bar_criteria(closes: np.ndarray, volumes: np.ndarray, ws: WheelSettings) -> BarCriteria:
    """The bar criteria ``ws`` asks for (the others are None), from one symbol's finished-session window."""
    return BarCriteria(
        n_bars=int(closes.size),
        avg_volume=avg_volume_last(volumes, ws.avg_volume_days) if ws.avg_volume_min > 0 else None,
        trend=trend_ok(closes) if ws.trend else None,
        volatility=volatility_1m(closes) if ws.sort_volatility else None)


def insufficient(cr: BarCriteria, ws: WheelSettings) -> bool:
    """A criterion ``ws`` needs could not be computed for want of bars."""
    return ((ws.avg_volume_min > 0 and cr.avg_volume is None) or (ws.trend and cr.trend is None)
            or (ws.sort_volatility and cr.volatility is None))


def bar_filter_decisions(criteria: Sequence[BarCriteria], ws: WheelSettings) -> Tuple[List[bool], Dict[str, int]]:
    """Keep flags (candidate order) and the counted drop reasons of the bar stage. Order: the average-volume floor,
    then the trend.  ``wheel_no_bars`` = candidates with no finished bar in the window at all (the callers' outage
    guard; such a candidate is also counted under the filter that dropped it)."""
    st = {"dropped_avg_volume_no_history": 0, "dropped_avg_volume_min": 0, "dropped_trend_no_history": 0,
          "dropped_trend": 0, "wheel_no_bars": 0}
    keep: List[bool] = []
    for cr in criteria:
        if cr.n_bars == 0:
            st["wheel_no_bars"] += 1
        ok = True
        if ws.avg_volume_min > 0:
            if cr.avg_volume is None:
                st["dropped_avg_volume_no_history"] += 1
                ok = False
            elif not cr.avg_volume >= ws.avg_volume_min:
                st["dropped_avg_volume_min"] += 1
                ok = False
        if ok and ws.trend:
            if cr.trend is None:
                st["dropped_trend_no_history"] += 1
                ok = False
            elif not cr.trend:
                st["dropped_trend"] += 1
                ok = False
        keep.append(ok)
    return keep, st


# ---------------------------------------------------------------------------------------------------- quality
@dataclass(frozen=True)
class QualityState:
    status: str                       # "pass" | "fail" | "unavailable"
    reason: str                       # the first failed test / the missing input ("" on a pass)
    metrics: Dict[str, Any] = field(default_factory=dict)


def _num(row: Dict[str, Any], key: str) -> Optional[float]:
    v = row.get(key)
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def quality_state(income: Sequence[Dict[str, Any]], balance: Sequence[Dict[str, Any]],
                  cashflow: Sequence[Dict[str, Any]]) -> QualityState:
    """The quality verdict on VISIBLE raw FMP rows (newest fiscal year first). Pure."""
    if not income or not balance or not cashflow:
        return QualityState("unavailable", "no_statements")
    inc, bal, cf = income[0], balance[0], cashflow[0]
    fy = str(inc.get("date") or "")[:10]
    if not fy or str(bal.get("date") or "")[:10] != fy or str(cf.get("date") or "")[:10] != fy:
        return QualityState("unavailable", "misaligned_periods",
                            {"income": fy, "balance": str(bal.get("date"))[:10], "cashflow": str(cf.get("date"))[:10]})
    if len(income) < 2:
        return QualityState("unavailable", "no_prior_year", {"fiscal_date": fy})
    vals = {"revenue": _num(inc, "revenue"), "prior_revenue": _num(income[1], "revenue"),
            "netIncome": _num(inc, "netIncome"), "freeCashFlow": _num(cf, "freeCashFlow"),
            "totalStockholdersEquity": _num(bal, "totalStockholdersEquity"), "totalDebt": _num(bal, "totalDebt")}
    for k, v in vals.items():
        if v is None:
            name = "revenue" if k == "prior_revenue" else k
            return QualityState("unavailable", f"missing_field:{name}", {"fiscal_date": fy})
    rev, prev, net = vals["revenue"], vals["prior_revenue"], vals["netIncome"]
    fcf, eq, debt = vals["freeCashFlow"], vals["totalStockholdersEquity"], vals["totalDebt"]
    m: Dict[str, Any] = {"fiscal_date": fy, "fcf": fcf}
    if eq <= 0:
        return QualityState("fail", "non_positive_equity", m)
    if rev <= 0 or prev <= 0:
        return QualityState("fail", "non_positive_revenue", m)
    m.update(revenue_growth=rev / prev - 1.0, net_margin=net / rev, debt_to_equity=debt / eq, roe=net / eq)
    if not fcf > QUALITY_MIN_FCF:
        return QualityState("fail", "fcf", m)
    if not m["revenue_growth"] > QUALITY_MIN_REVENUE_GROWTH:
        return QualityState("fail", "revenue_growth", m)
    if not m["net_margin"] > QUALITY_MIN_NET_MARGIN:
        return QualityState("fail", "net_margin", m)
    if not m["debt_to_equity"] < QUALITY_MAX_DEBT_TO_EQUITY:
        return QualityState("fail", "debt_to_equity", m)
    if not m["roe"] > QUALITY_MIN_ROE:
        return QualityState("fail", "roe", m)
    return QualityState("pass", "", m)


def quality_at(rows: Dict[str, Sequence[Dict[str, Any]]], as_of: datetime) -> QualityState:
    """THE quality function: the statements visible at ``as_of`` (the provider's point-in-time filter: filed /
    accepted <= as_of, the newest two fiscal years) judged by :func:`quality_state`. Live and backtest both call it."""
    from ba2_providers.fundamentals.details.FMPCompanyDetailsProvider import filter_statements_by_date
    vis = {k: filter_statements_by_date(list(rows.get(k) or []), as_of, None, 2, as_of) for k in STATEMENT_KINDS}
    return quality_state(vis["income"], vis["balance"], vis["cashflow"])


def _naive(d: datetime) -> datetime:
    return d.replace(tzinfo=None) if d.tzinfo is not None else d


_UNAVAILABLE_BEFORE_FIRST = QualityState("unavailable", "no_statements")
_RANK = {"pass": 2, "fail": 1, "unavailable": 0}


class QualityTimeline:
    """One symbol's quality verdict over time: :func:`quality_at` evaluated at every distinct filing instant (the
    visible set -- hence the verdict -- only changes there), looked up by bisection.  A MEMO of the same function, never
    a second rule (``test_the_timeline_is_quality_at_for_every_instant``).  The instants follow the CURRENT thread's
    clock semantics (``statement_effective_date``: intraday backtest clock vs daily), so a timeline is built per clock."""

    def __init__(self, instants: List[datetime], states: List[QualityState]):
        self.instants = instants
        self.states = states

    @classmethod
    def build(cls, rows: Dict[str, Sequence[Dict[str, Any]]]) -> "QualityTimeline":
        from ba2_common.core.provider_utils import statement_effective_date
        effs = set()
        for k in STATEMENT_KINDS:
            for r in rows.get(k) or []:
                e = statement_effective_date(r)
                if e is not None:
                    effs.add(_naive(e))
        instants = sorted(effs)
        return cls(instants, [quality_at(rows, t) for t in instants])

    def state_at(self, t: datetime) -> QualityState:
        i = bisect.bisect_right(self.instants, _naive(t)) - 1
        return _UNAVAILABLE_BEFORE_FIRST if i < 0 else self.states[i]

    def state_over(self, t0: datetime, t1: datetime) -> QualityState:
        """The best verdict held at ANY instant of [t0, t1] (pass > fail > unavailable): the superset's test."""
        lo = bisect.bisect_right(self.instants, _naive(t0)) - 1
        hi = bisect.bisect_right(self.instants, _naive(t1)) - 1
        cands = ([_UNAVAILABLE_BEFORE_FIRST] if lo < 0 else []) + self.states[max(lo, 0):hi + 1]
        return max(cands, key=lambda s: _RANK[s.status])


def load_statement_rows(symbol: str) -> Dict[str, Any]:
    """``{kind: raw FMP rows}`` of the symbol's ANNUAL statements, from the reader every statement method uses
    (``FMPCompanyDetailsProvider.statement_history``): the hermetic disk cache in a backtest, the vendor live (memoised
    6 h across screens: the payload depends on the symbol only). Raises ``FMPError`` when the vendor fails."""
    from ba2_common.config import get_app_setting
    from ba2_providers.fmp_common import FMPError, fmp_live_cached
    from ba2_providers.fundamentals.details.FMPCompanyDetailsProvider import statement_history
    from ba2_providers import fmp_common as _fc
    frozen = _fc._is_ttl_frozen()
    api_key = get_app_setting("FMP_API_KEY")
    if not frozen and not api_key:
        raise FMPError("FMP_API_KEY not configured: the quality filter cannot read statements")
    out: Dict[str, Any] = {}
    for kind in STATEMENT_KINDS:
        rows = fmp_live_cached(f"screener:statements:{kind}:{QUALITY_STATEMENT_FREQUENCY}:{symbol.upper()}",
                               lambda kind=kind: statement_history(symbol, kind, QUALITY_STATEMENT_FREQUENCY, api_key))
        if not isinstance(rows, list):
            logger.warning(f"wheel quality: {kind} statements of {symbol} are not a list ({type(rows).__name__}); "
                           f"treated as none")
            rows = []
        out[kind] = rows
    return out


#: the reason of a candidate whose statements the VENDOR failed to deliver (live / ``as_of`` screen): a data outage,
#: not missing fundamentals -- counted under its own key, which the screener's outage guard reads
FETCH_FAILED = "fetch_failed"


def quality_decisions(states: Sequence[QualityState]) -> Tuple[List[bool], Dict[str, int]]:
    """Keep flags and the counted drop reasons: ``dropped_quality`` (a test failed), ``dropped_quality_unavailable``
    (no usable statements), ``dropped_quality_fetch_failed`` (the vendor call failed)."""
    st = {"dropped_quality": 0, "dropped_quality_unavailable": 0, "dropped_quality_fetch_failed": 0}
    keep = []
    for s in states:
        if s.status == "pass":
            keep.append(True)
            continue
        keep.append(False)
        if s.status == "unavailable":
            st["dropped_quality_fetch_failed" if s.reason == FETCH_FAILED else "dropped_quality_unavailable"] += 1
        else:
            st["dropped_quality"] += 1
    return keep, st


# --- backtest (panel) side: hermetic statements, one timeline per symbol and clock per process -------------------
#: PROCESS-LIFETIME memo, keyed (symbol, intraday clock). It is never invalidated: a backtest's statement cache is
#: immutable for the run (hermetic), and a worker serves one job at a time. Consequence: a symbol whose statements were
#: NOT pre-warmed when first asked (a hermetic miss = no rows) stays "unavailable" (``no_statements``) in this process
#: until :func:`clear_quality_memo` is called, even if the cache file appears later (a prewarm while a master or worker
#: is up). NOTE the miss is ALSO held by ``fmp_common``'s in-process history memo (the empty payload), so clearing this
#: memo alone does not re-read the disk: RESTART the process after re-warming statements. Live never uses this memo.
_TIMELINES: Dict[Tuple[str, bool], QualityTimeline] = {}
_TIMELINES_LOCK = threading.Lock()


def clear_quality_memo() -> None:
    with _TIMELINES_LOCK:
        _TIMELINES.clear()


def _panel_timeline(symbol: str) -> QualityTimeline:
    """The symbol's timeline from the hermetic statement cache, memoised for the PROCESS (``_TIMELINES``: a hermetic
    miss is memoised as "no statements" for the life of the process: see the note on ``_TIMELINES``)."""
    from ba2_common.core.knowability import intraday_decision_clock
    from ba2_providers.fmp_common import frozen_ttl_cache, hermetic_fmp_history
    key = (symbol.upper(), intraday_decision_clock())
    tl = _TIMELINES.get(key)
    if tl is None:
        # HERMETIC whatever the calling thread is (the launch's static universe runs on the master outside a backtest):
        # the screen may only read the pre-warmed statement cache, exactly what every trial reads. A miss is the
        # hermetic contract's own (counted, logged, fatal past its limit) and leaves the symbol without statements.
        with frozen_ttl_cache(), hermetic_fmp_history():
            rows = load_statement_rows(symbol)
        tl = QualityTimeline.build(rows)
        with _TIMELINES_LOCK:
            _TIMELINES[key] = tl
    return tl


def panel_quality_states(symbols: Sequence[str], t0: datetime, t1: datetime) -> List[QualityState]:
    """The verdict of each symbol at the decision instant (``t0 == t1``) or the best one over a window (the superset)."""
    out = []
    for s in symbols:
        tl = _panel_timeline(str(s))
        out.append(tl.state_at(t0) if t0 == t1 else tl.state_over(t0, t1))
    return out


# ---------------------------------------------------------------------------------------------------- store gate
def store_unsupported(settings: Dict[str, Any]) -> List[str]:
    """What the weekly metric-store gate cannot apply (it has no daily bars or statements): it must REFUSE these."""
    ws = wheel_settings(settings, sort_metric=settings.get("sort_metric"))
    out = []
    if ws.avg_volume_min > 0:
        out.append("avg_volume_min")
    if ws.trend:
        out.append("trend_filter")
    if ws.quality:
        out.append("quality_filter")
    if ws.sort_volatility:
        out.append(f"sort_metric={VOLATILITY_SORT_METRIC}")
    return out
