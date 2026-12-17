"""The backtest's screener gate on the DAILY criteria panel (``criteria_version`` ``live-daily-v2``).

ONE selection function (``ba2_providers.screener.live_sim.select_from_columns``) serves three callers, so they cannot
disagree:
  * ``PanelGate.symbols``      the per-decision gate (engine): the decision's own morning, "now" = the price
                               knowable at T (``price_source.screener_now_price``);
  * ``prune_symbols``          the per-trial preload prune: the same function with "now" replaced by the session's
                               [low, high] bounds and NO ``max_stocks`` cut (a cut is not monotone in "now");
  * ``static_universe``        the job's static superset: ``prune_symbols`` at the LOOSEST filter values of every
                               searched gene (``universe_superset.loosest_filter_variants``).

Decision-day mapping (``screen_days``).  INTRADAY clock: the decision at T on session D screens the morning of D
(bars of sessions < D are finished; "now" is the price at T, the opening print when T is inside the first bar).
DAILY clock (``execution_interval=1d``): the decision stamped D uses D's close and fills at D+1's open, so it
screens the morning of the NEXT session with data through D and "now" = D's close (the last price knowable).
"""
from __future__ import annotations

import bisect
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from ba2_common.core.ohlcv_history_stamp import HistorySourceMismatch, require_matching_history_source
from ba2_providers.screener import live_sim as ls
from ba2_providers.screener import metric_store as ms

_PANEL_MEMO: Dict[str, ls.DailyPanel] = {}


class ScreenerGateRefusal(RuntimeError):
    """The panel gate cannot be built or used for this run (panel missing / wrong version / day not covered)."""


def get_panel(path: str, expect_fp: Optional[str] = None, *, history_source: str) -> ls.DailyPanel:
    """The memory-mapped panel at ``path``, loaded ONCE per process and never reloaded (a worker cannot switch gates
    mid-job).  ``expect_fp`` = the fingerprint the job was launched with: a different panel at that path REFUSES.
    ``history_source`` = the OHLCV history the job runs on (``resolve_job_history_source(job_config)``): a panel
    built from the other history REFUSES (a panel without the stamp is an fmp panel)."""
    pan = _PANEL_MEMO.get(path)
    if pan is None:
        try:
            pan = ls.load_panel(path)
        except ls.SimulationRefusal as e:
            raise ScreenerGateRefusal(str(e)) from None
        _PANEL_MEMO[path] = pan
    try:
        require_matching_history_source(pan.manifest, history_source, what=f"the panel at {path}")
    except HistorySourceMismatch as e:
        raise ScreenerGateRefusal(str(e)) from None
    if expect_fp is not None and pan.manifest.get("panel_fingerprint") != expect_fp:
        raise ScreenerGateRefusal(
            f"the panel at {path} has fingerprint {pan.manifest.get('panel_fingerprint')!r}, the job was launched with "
            f"{expect_fp!r}: a job never switches panel (re-launch, or `cache push` the panel the job names)")
    return pan


def clear_panel_memo() -> None:
    _PANEL_MEMO.clear()


def valid_mask(panel: ls.DailyPanel, excluded_symbols: Optional[Iterable[str]],
               restrict_to: Optional[Iterable[str]] = None) -> np.ndarray:
    """Symbols allowed through the gate: everything but the module-level and the per-run exclusions and, when the job
    carries a ``universe_restriction`` (``restrict_to``), ONLY those symbols.  The restriction is part of the mask, so it
    acts BEFORE the max_stocks cut (the picks are the best N OF THE RESTRICTED LIST); live applies the same restriction to
    the vendor's candidates before its filters (``StockScreener`` setting ``screener_symbol_universe``)."""
    both = (set(ms.EXCLUDED_SYMBOLS) | {str(s).upper() for s in (excluded_symbols or ())}
            | {str(e["symbol"]).upper() for e in (panel.manifest.get("excluded_unusable") or [])})   # the reviewed list
    upper = np.char.upper(panel.symbols.astype(str))
    ok = np.ones(len(panel.symbols), dtype=bool)
    if both:
        ok &= ~np.isin(upper, np.array(sorted(both)))
    if restrict_to is not None:
        keep = sorted({str(s).upper() for s in restrict_to})
        if not keep:
            raise ScreenerGateRefusal("an empty universe_restriction would select nothing: refusing")
        ok &= np.isin(upper, np.array(keep))
    return ok


def panel_excluded(panel: ls.DailyPanel) -> set:
    """The panel's reviewed exclusion list (``excluded_unusable``), upper-cased: names with knowingly unusable data."""
    return {str(e["symbol"]).upper() for e in (panel.manifest.get("excluded_unusable") or [])}


def _iso(d: Any) -> str:
    return d if isinstance(d, str) else d.isoformat()


def screen_days(panel: ls.DailyPanel, start_day: str, end_day: str, *, intraday: bool) -> List[str]:
    """The mornings the gate can screen for decisions on sessions in ``[start_day, end_day]``."""
    s, e = str(start_day)[:10], str(end_day)[:10]
    sess = panel.sessions
    lo = bisect.bisect_left(sess, s)
    hi = bisect.bisect_right(sess, e)
    days = sess[lo:hi]
    if intraday:
        return list(days)
    return [sess[i + 1] for i in range(lo, hi) if i + 1 < len(sess)]      # next session of every decision day


def next_session(panel: ls.DailyPanel, day: str) -> str:
    i = bisect.bisect_right(panel.sessions, day)
    if i >= len(panel.sessions):
        raise ScreenerGateRefusal(f"the daily panel has no session after {day} (panel ends {panel.sessions[-1]}): "
                                  f"rebuild it with a later end")
    return panel.sessions[i]


def prune_symbols(panel: ls.DailyPanel, start_day: str, end_day: str, settings: Dict[str, Any],
                  excluded_symbols: Optional[Iterable[str]], *, intraday: bool,
                  beh: Optional[ls.LiveBehaviour] = None, restrict_to: Optional[Iterable[str]] = None) -> List[str]:
    """Sorted union, over every morning of the window, of what the gate can return for ``settings`` at ANY decision
    time: the SAME selection as the gate, with "now" = the session's [low, high] and no ``max_stocks`` cut."""
    beh = beh or ls.POST_FIX
    valid = valid_mask(panel, excluded_symbols, restrict_to)
    out: set = set()
    for day in screen_days(panel, start_day, end_day, intraday=intraday):
        out.update(panel.select_bounds(day, settings, beh, cut=False, valid=valid, daily_clock=not intraday))
    return sorted(out)


def static_universe(panel: ls.DailyPanel, start_day: str, end_day: str, base: Dict[str, Any],
                    ranges: Dict[str, Dict[str, Any]], *, intraday: bool,
                    excluded_symbols: Optional[Iterable[str]] = None,
                    beh: Optional[ls.LiveBehaviour] = None,
                    restrict_to: Optional[Iterable[str]] = None) -> List[str]:
    """The job's static superset: ``prune_symbols`` at the loosest value of every searched FILTER gene (and, when a
    drop threshold is enforced at its loosest value, over every searched window length)."""
    from ba2_providers.screener import universe_superset as us
    out: set = set()
    for settings in us.loosest_filter_variants(base, ranges):
        out.update(prune_symbols(panel, start_day, end_day, settings, excluded_symbols,
                                 intraday=intraday, beh=beh, restrict_to=restrict_to))
    return sorted(out)


class WheelGate:
    """The wheel trend / quality (/ N-session average volume) filters of a GATE-ONLY run (``screener_opt.gate_only``
    with ``wheel_panel``: the option matrix, owner 2026-12-04). The weekly store gate keeps selecting exactly what it
    always selected (each structure's price cap, read at the weekly scan); this drops, at the decision, the selected
    names that fail the filters, through ``live_sim.wheel_stage_mask`` -- the stages the daily-panel gate runs, on the
    finished bars of the screened morning (decision-day mapping as ``PanelGate``) and the statements filed by the
    decision instant. Live (``StockScreener``) applies the same ``wheel_filters`` functions; no cut, no ordering."""

    def __init__(self, runtime: Dict[str, Any], *, intraday: bool, history_source: str):
        from ba2_providers.screener import wheel_filters as wf
        self.settings = dict(runtime["settings"])
        self.ws = wf.wheel_settings(self.settings, sort_metric=self.settings.get("sort_metric"))
        if self.ws.sort_volatility:
            raise ScreenerGateRefusal("sort_metric volatility_1m on a gate-only run: the weekly gate has no wheel cut to "
                                      "rank for (only the trend / quality filters ride on it)")
        self.panel = get_panel(ls.resolve_panel_path(runtime["wheel_panel"]), runtime["wheel_panel_fingerprint"],
                               history_source=history_source)
        if self.panel.manifest.get("criteria_version") != ls.CRITERIA_VERSION:
            raise ScreenerGateRefusal(f"wheel panel {runtime['wheel_panel']} was built with criteria "
                                      f"{self.panel.manifest.get('criteria_version')!r}, not {ls.CRITERIA_VERSION!r}")
        self.intraday = intraday
        self._cache: Dict[Any, List[str]] = {}
        self.dropped: Dict[str, int] = {}

    def screen_day(self, as_of_dt: datetime) -> str:
        d = as_of_dt.date().isoformat()
        return d if self.intraday else next_session(self.panel, d)

    def filter(self, symbols: List[str], as_of_dt: datetime) -> List[str]:
        """``symbols`` (the store gate's selection, its order kept) minus the names failing the active filters."""
        from ba2_providers.screener import wheel_filters as wf
        if not self.ws.active or not symbols:
            return list(symbols)
        day = self.screen_day(as_of_dt)
        key = (day, as_of_dt.time(), tuple(symbols)) if self.intraday else (day, tuple(symbols))
        got = self._cache.get(key)
        if got is not None:
            return got
        excluded = panel_excluded(self.panel)
        missing = [s for s in symbols if str(s).upper() not in self.panel.sym_index or str(s).upper() in excluded]
        if missing:
            raise ScreenerGateRefusal(f"{len(missing)} names selected by the gate are not in the wheel panel or are on "
                                      f"its reviewed exclusion list, so the trend / quality filters cannot judge them: "
                                      f"{missing[:15]} (rebuild the panel for them, or exclude them from the run)")
        p = self.panel.pos(day)
        idx = np.array([self.panel.sym_index[str(s).upper()] for s in symbols], dtype=np.int64)
        dg: Dict[str, int] = {}
        mask, _vol = ls.wheel_stage_mask(
            idx, self.ws, lambda ix: self.panel.wheel_bar_criteria(p, ix, self.ws),
            lambda ix: wf.panel_quality_states([str(self.panel.symbols[i]) for i in ix], as_of_dt, as_of_dt), dg)
        for k, v in dg.items():
            if k.startswith("dropped_"):
                self.dropped[k] = self.dropped.get(k, 0) + v
        out = [s for s, k in zip(symbols, mask) if k]
        self._cache[key] = out
        return out


class PanelGate:
    """Per-run gate.  ``runtime`` = the engine's ``screener_runtime`` ({"panel", "settings", "excluded_symbols",
    "criteria_version"[, "universe_restriction"]}); ``price_source`` supplies "now"."""

    def __init__(self, runtime: Dict[str, Any], price_source: Any, *, intraday: bool, history_source: str,
                 beh: Optional[ls.LiveBehaviour] = None):
        if runtime["criteria_version"] != ls.CRITERIA_VERSION:
            raise ScreenerGateRefusal(
                f"this run was built for screener criteria {runtime['criteria_version']!r}, the code simulates "
                f"{ls.CRITERIA_VERSION!r}: re-launch the job (a job run under another definition is a different job)")
        if runtime.get("panel_fingerprint") is None:
            raise ScreenerGateRefusal("screener_runtime carries no panel_fingerprint (the job must stamp the panel it was "
                                      "launched with)")
        self.panel = get_panel(runtime["panel"], runtime["panel_fingerprint"], history_source=history_source)
        if self.panel.manifest.get("criteria_version") != ls.CRITERIA_VERSION:
            raise ScreenerGateRefusal(f"panel {runtime['panel']} was built with criteria "
                                      f"{self.panel.manifest.get('criteria_version')!r}, not {ls.CRITERIA_VERSION!r}")
        self.settings = dict(runtime["settings"])
        self.valid = valid_mask(self.panel, runtime.get("excluded_symbols"), runtime.get("universe_restriction"))
        self.beh = beh or ls.POST_FIX
        ls.require_complete_settings(self.settings, where="PanelGate")
        self.ps = price_source
        self.intraday = intraday
        self._cache: Dict[Any, List[str]] = {}
        self.no_price_decisions = 0
        self.outside_preload_decisions = 0
        self.no_price_symbols: Dict[str, int] = {}
        # names that were NOT loaded in the price source although the bounds-based selection (the prune's own function) returns them
        # for that day: a missing cache file or a price basis the daily bounds cannot see.  Checked at job end (assert_complete).
        self.unloaded_selectable: Dict[str, int] = {}
        self._bounds_memo: Dict[str, set] = {}
        ls.check_settings(self.settings, self.beh)
        if float(self.settings.get("volume_min") or 0) > 0 and not self.beh.volume_is_average and not intraday:
            raise ScreenerGateRefusal("pre-fix volume_min (session volume so far) cannot be simulated on a daily clock")

    def _in_first_bar(self, as_of_dt: datetime) -> bool:
        """T inside the session's first bar: the opening-print decision (the vendor's cap is struck on the previous close for
        the names that have not printed yet); from the next bar on the band is tested on the price at T."""
        from datetime import time as _t
        import re
        iv = str(self.ps.interval).lower()                 # required: the price source states its bar interval
        m = re.fullmatch(r"(\d+)\s*(min|m|h|hour)", iv)
        if not m:
            raise ScreenerGateRefusal(f"cannot read the bar interval {iv!r} of the price source (expected e.g. '5min', '15m', '1h')")
        mins = int(m.group(1)) * (60 if m.group(2) in ("h", "hour") else 1)
        t = as_of_dt.time()
        return _t(9, 30) <= t < (datetime(2000, 1, 1, 9, 30) + timedelta(minutes=mins)).time()

    def screen_day(self, as_of_dt: datetime) -> str:
        d = as_of_dt.date().isoformat()
        return d if self.intraday else next_session(self.panel, d)

    def symbols(self, as_of_dt: datetime) -> List[str]:
        day = self.screen_day(as_of_dt)
        key = (day, as_of_dt.time()) if self.intraday else (day,)
        got = self._cache.get(key)
        if got is not None:
            return got
        panel, ps, syms = self.panel, self.ps, self.panel.symbols
        memo: Dict[int, float] = {}
        hmemo: Dict[int, float] = {}
        outside: set = set()

        def _now(idx: np.ndarray):
            vals = np.empty(idx.size)
            missing = []
            for j, i in enumerate(idx):
                v = memo.get(i)
                if v is None:
                    px = ps.screener_now_price(str(syms[i]), as_of_dt)
                    v = float("nan") if px is None else float(px)
                    memo[i] = v
                vals[j] = v
                if v != v:
                    missing.append(str(syms[i]))
            if missing:
                # NO FALLBACK PRICE.  Two kinds of candidate without a price:
                #  * NOT LOADED in this trial's price source: outside the per-trial prune, which is the set of every
                #    symbol that can pass the drop / price tests at ANY price of the session, so it cannot be selected:
                #    silently not a candidate (counted separately);
                #  * LOADED but nothing knowable at T (no intraday bar yet in the cache, or a long halt): not a
                #    candidate either -- the engine's own ``resolve_universe`` rule (undecidable symbol-days) -- but
                #    COUNTED and listed in the run's results; losing more than live's data-outage share of the LOADED
                #    candidates is a defective cache, not a screen (ScreenerDataOutage, job-fatal).
                loaded_missing = [m_ for m_ in missing if ps.has_symbol(m_)]
                lm_set = set(loaded_missing)
                outside.update(m_ for m_ in missing if m_ not in lm_set)
                self.outside_preload_decisions += len(missing) - len(loaded_missing)
                if loaded_missing:
                    self.no_price_decisions += len(loaded_missing)
                    for m_ in loaded_missing:
                        self.no_price_symbols[m_] = self.no_price_symbols.get(m_, 0) + 1
                    n_loaded = sum(1 for i in idx if ps.has_symbol(str(syms[i])))
                    if n_loaded >= 10 and len(loaded_missing) / n_loaded > ls.SCREENER_DATA_FAILURE_MAX_FRACTION:
                        raise ls.ScreenerDataOutage(
                            f"{len(loaded_missing)} of {n_loaded} loaded screened candidates have no knowable price at "
                            f"{as_of_dt} (screen day {day}): {loaded_missing[:8]}; the intraday cache of this run is "
                            f"incomplete")
            return vals, vals

        def _forming_hi(idx: np.ndarray) -> np.ndarray:
            """High of the forming daily bar through T (session open + bars ended <= T), NaN -> the price now."""
            out = np.empty(idx.size)
            for j, i in enumerate(idx):
                v = hmemo.get(i)
                if v is None:
                    h = ps.screener_session_high(str(syms[i]), as_of_dt)
                    v = float("nan") if h is None else float(h)
                    hmemo[i] = v
                out[j] = v if np.isfinite(v) else memo.get(i, float("nan"))
            return out

        vol = None
        if not self.beh.volume_is_average:
            def vol(idx):                                   # pre-fix validation mode only
                return np.array([ps.volume_so_far(str(syms[i]), as_of_dt) or 0.0 for i in idx])
        res = panel.select(day, self.settings, self.beh, now=_now, vol_today=vol, valid=self.valid,
                           band_at_now=self.intraday and not self._in_first_bar(as_of_dt),
                           forming_hi=_forming_hi if self.intraday else None,
                           # the quality filter's point in time: the statements filed by the decision instant itself
                           quality_window=(as_of_dt, as_of_dt))
        if outside:
            bset = self._bounds_memo.get(day)
            if bset is None:
                bset = self._bounds_memo[day] = set(panel.select_bounds(
                    day, self.settings, self.beh, cut=False, valid=self.valid, daily_clock=not self.intraday))
            for sy in outside & bset:
                self.unloaded_selectable[sy] = self.unloaded_selectable.get(sy, 0) + 1
        self._cache[key] = res
        return res

    def assert_complete(self) -> None:
        """JOB END.  A candidate that had no price because it was not loaded, although the bounds-based selection (the prune's
        function: every symbol that can pass at ANY price of the session) returns it for that day, means the run's price source
        is missing a name the screen needs (no 5-minute file, or a price basis the daily bounds cannot see): the result omits
        picks.  Job-fatal (ScreenerGateRefusal), naming them."""
        if self.unloaded_selectable:
            top = sorted(self.unloaded_selectable.items(), key=lambda kv: -kv[1])[:20]
            raise ScreenerGateRefusal(
                f"{len(self.unloaded_selectable)} screened symbols were candidates but have no bars in this run's price source "
                f"although the screen can select them (symbol: decisions): {dict(top)}; fetch/repair their intraday cache or "
                f"exclude them (reviewed exclusion list)")
    def diagnostics(self) -> Dict[str, Any]:
        """For ``results["screener_gate"]``: candidates dropped for want of a price (symbol -> decisions, top 20)."""
        top = sorted(self.no_price_symbols.items(), key=lambda kv: -kv[1])[:20]
        return {"no_price_candidate_decisions": self.no_price_decisions, "no_price_symbols": dict(top),
                "outside_preload_candidate_decisions": self.outside_preload_decisions,
                "unloaded_selectable_symbols": dict(sorted(self.unloaded_selectable.items(), key=lambda kv: -kv[1])[:20]),
                "no_price_symbol_count": len(self.no_price_symbols)}
