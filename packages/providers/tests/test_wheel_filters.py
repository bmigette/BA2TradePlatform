"""The wheel/CSP screen's shared criteria (``ba2_providers.screener.wheel_filters``): ONE function per computation,
called by the live ``StockScreener`` and by the backtest's daily panel (``live_sim``).

Pinned here on their own (pure, no vendor): the N-session average volume, the trend test (close > SMA50 > SMA200,
close > SMA200, 126-session return > 0), the 1-month volatility, the finished-session window, the stage decisions and
their counted drop reasons, the point-in-time quality filter (a statement filed after as_of is invisible; missing
fundamentals are dropped under their own reason, never "pass"), and the settings contract (absent = off)."""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta

import numpy as np
import pytest

from ba2_providers.screener import wheel_filters as wf


# ------------------------------------------------------------------------------------------------ settings contract
def test_absent_keys_are_off_and_equal_the_deploy_contract():
    from ba2_common.core.deploy_parity import SCREENER_OPTIONAL_OFF_VALUES
    ws = wf.wheel_settings({}, sort_metric="market_cap")
    assert (ws.avg_volume_min, ws.avg_volume_days, ws.trend, ws.quality, ws.sort_volatility) == (0.0, 30, False, False, False)
    assert not ws.bar_stage_runs and not ws.active
    assert wf.WHEEL_OFF_VALUES == SCREENER_OPTIONAL_OFF_VALUES


@pytest.mark.parametrize("raw,want", [(1, True), (0, False), ("1", True), ("0", False), (True, True), (False, False),
                                      ("true", True), ("False", False), (1.0, True)])
def test_flags_accept_every_stored_spelling(raw, want):
    for key in ("trend_filter", "screener_trend_filter"):
        assert wf.wheel_settings({key: raw}, sort_metric="market_cap").trend is want
    assert wf.wheel_settings({"screener_quality_filter": raw}, sort_metric="market_cap").quality is want


def test_an_unreadable_flag_raises_instead_of_reading_as_off():
    with pytest.raises(ValueError):
        wf.wheel_settings({"trend_filter": "maybe"}, sort_metric="market_cap")


@pytest.mark.parametrize("days", [0, -3, 251, 1000])
def test_avg_volume_days_out_of_range_is_refused_when_the_floor_is_on(days):
    with pytest.raises(ValueError):
        wf.wheel_settings({"avg_volume_min": 2e6, "avg_volume_days": days}, sort_metric="market_cap")
    # floor off: the window length decides nothing
    assert wf.wheel_settings({"avg_volume_min": 0, "avg_volume_days": days}, sort_metric="market_cap").avg_volume_min == 0


@pytest.mark.parametrize("raw", ["2M", "abc", "", "nan", "inf", -1, [1]])
def test_an_unreadable_avg_volume_min_raises(raw):
    with pytest.raises(ValueError, match="avg_volume_min"):
        wf.wheel_settings({"screener_avg_volume_min": raw}, sort_metric="market_cap")


@pytest.mark.parametrize("raw", [30.7, "30.5", "abc", "1e400", True])
def test_a_non_integral_or_unreadable_avg_volume_days_raises(raw):
    with pytest.raises(ValueError, match="avg_volume_days"):
        wf.wheel_settings({"avg_volume_min": 1e6, "screener_avg_volume_days": raw}, sort_metric="market_cap")


@pytest.mark.parametrize("raw,want", [(60, 60), (60.0, 60), ("60", 60), ("60.0", 60)])
def test_integral_avg_volume_days_spellings_are_read(raw, want):
    assert wf.wheel_settings({"avg_volume_min": "2000000", "avg_volume_days": raw},
                             sort_metric="market_cap").avg_volume_days == want


def test_sort_volatility_turns_the_bar_stage_on():
    ws = wf.wheel_settings({}, sort_metric="volatility_1m")
    assert ws.sort_volatility and ws.bar_stage_runs and ws.active


# ------------------------------------------------------------------------------------------------ bar criteria
def test_avg_volume_needs_n_finished_sessions():
    v = np.arange(1.0, 41.0)
    assert wf.avg_volume_last(v, 30) == pytest.approx(np.mean(v[-30:]))
    assert wf.avg_volume_last(v[:29], 30) is None


def _closes_trend(n=260, slope=0.002):
    return 100.0 * np.exp(slope * np.arange(n))


def test_trend_passes_a_steady_uptrend_and_fails_a_downtrend():
    assert wf.trend_ok(_closes_trend()) is True
    assert wf.trend_ok(_closes_trend(slope=-0.002)) is False


def test_trend_each_condition_can_fail_on_its_own():
    up = _closes_trend()
    # close below SMA50 but above SMA200 (a sharp last-day drop of 6%)
    c = up.copy(); c[-1] = np.mean(c[-50:]) * 0.97
    assert wf.trend_ok(c) is False
    # 126-session return <= 0: today equal to 126 sessions ago
    c = up.copy(); c[-1] = c[-127]
    assert wf.trend_ok(c) is False


def test_trend_needs_200_closes():
    assert wf.trend_ok(_closes_trend(199)) is None
    assert wf.trend_ok(_closes_trend(200)) is True


def test_volatility_is_the_annualised_sample_std_of_21_daily_returns():
    rng = np.random.default_rng(3)
    c = 50 * np.exp(np.cumsum(rng.normal(0, 0.02, 40)))
    w = c[-22:]
    r = w[1:] / w[:-1] - 1.0
    assert wf.volatility_1m(c) == pytest.approx(float(np.std(r, ddof=1) * math.sqrt(252)))
    assert wf.volatility_1m(c[:21]) is None


def test_volatility_sort_key_ranks_unknown_last():
    assert wf.volatility_sort_key(None) < wf.volatility_sort_key(0.0) < wf.volatility_sort_key(0.3)


def _bars(dates, closes, volumes):
    return [{"date": d, "close": c, "volume": v, "open": c, "high": c, "low": c}
            for d, c, v in zip(dates, closes, volumes)]


def test_the_window_is_finished_sessions_only_and_live_s_calendar_cut():
    days = [(datetime(2025, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(500)]
    anchor = days[450]
    bars = _bars(days, list(range(500)), [10 * i for i in range(500)])
    closes, vols = wf.bars_window(bars, anchor)
    cut = (datetime.fromisoformat(anchor) - timedelta(days=wf.WHEEL_LOOKBACK_DAYS + wf.CALENDAR_PAD)).strftime("%Y-%m-%d")
    want = [b for b in bars if cut <= b["date"] < anchor]
    assert closes.tolist() == [float(b["close"]) for b in want]
    assert vols.tolist() == [float(b["volume"]) for b in want]
    # the anchor day's own (forming) bar and later bars are never read
    assert float(450) not in closes.tolist()
    # a bar with no close or no volume is not a finished bar
    bars[440]["close"] = None
    bars[441]["volume"] = None
    c2, v2 = wf.bars_window(bars, anchor)
    assert len(c2) == len(closes) - 2 and len(v2) == len(c2)


def _crit(n_bars=300, avg=None, trend=None, vol=None):
    return wf.BarCriteria(n_bars=n_bars, avg_volume=avg, trend=trend, volatility=vol)


def test_bar_decisions_count_every_drop_under_its_own_reason():
    ws = wf.wheel_settings({"avg_volume_min": 1000, "avg_volume_days": 30, "trend_filter": 1}, sort_metric="market_cap")
    crits = [_crit(avg=5000, trend=True), _crit(avg=None, trend=True), _crit(avg=500, trend=True),
             _crit(avg=5000, trend=None), _crit(avg=5000, trend=False), _crit(n_bars=0)]
    keep, st = wf.bar_filter_decisions(crits, ws)
    assert keep == [True, False, False, False, False, False]
    assert st == {"dropped_avg_volume_no_history": 2, "dropped_avg_volume_min": 1, "dropped_trend_no_history": 1,
                  "dropped_trend": 1, "wheel_no_bars": 1}


def test_bar_decisions_drop_nothing_when_only_sorting():
    ws = wf.wheel_settings({}, sort_metric="volatility_1m")
    keep, st = wf.bar_filter_decisions([_crit(vol=None), _crit(n_bars=0), _crit(vol=0.2)], ws)
    assert keep == [True, True, True] and st["wheel_no_bars"] == 1


def test_bar_criteria_only_computes_what_is_asked():
    c = _closes_trend(); v = np.full(c.size, 3e6)
    ws = wf.wheel_settings({"trend_filter": 1}, sort_metric="market_cap")
    cr = wf.bar_criteria(c, v, ws)
    assert cr.trend is True and cr.avg_volume is None and cr.volatility is None and cr.n_bars == c.size
    ws = wf.wheel_settings({"avg_volume_min": 1, "avg_volume_days": 30}, sort_metric="volatility_1m")
    cr = wf.bar_criteria(c, v, ws)
    assert cr.trend is None and cr.avg_volume == pytest.approx(3e6) and cr.volatility is not None


# ------------------------------------------------------------------------------------------------ quality
def _inc(fy, filed, revenue, net):
    return {"date": f"{fy}-12-31", "fillingDate": filed, "acceptedDate": f"{filed} 16:05:00",
            "revenue": revenue, "netIncome": net}


def _bal(fy, filed, equity, debt):
    return {"date": f"{fy}-12-31", "fillingDate": filed, "acceptedDate": f"{filed} 16:05:00",
            "totalStockholdersEquity": equity, "totalDebt": debt}


def _cf(fy, filed, fcf):
    return {"date": f"{fy}-12-31", "fillingDate": filed, "acceptedDate": f"{filed} 16:05:00", "freeCashFlow": fcf}


def _rows(**over):
    """Three fiscal years, newest first; FY2024 passes every test."""
    inc = [_inc(2024, "2025-02-10", 110.0, 12.0), _inc(2023, "2024-02-12", 100.0, 9.0), _inc(2022, "2023-02-13", 90.0, 8.0)]
    bal = [_bal(2024, "2025-02-10", 100.0, 50.0), _bal(2023, "2024-02-12", 95.0, 60.0), _bal(2022, "2023-02-13", 90.0, 70.0)]
    cf = [_cf(2024, "2025-02-10", 5.0), _cf(2023, "2024-02-12", -1.0), _cf(2022, "2023-02-13", 4.0)]
    rows = {"income": inc, "balance": bal, "cashflow": cf}
    rows.update(over)
    return rows


def test_quality_passes_when_every_threshold_is_met():
    st = wf.quality_at(_rows(), datetime(2025, 6, 1))
    assert st.status == "pass", st
    assert st.metrics["revenue_growth"] == pytest.approx(0.10)
    assert st.metrics["net_margin"] == pytest.approx(12 / 110)
    assert st.metrics["debt_to_equity"] == pytest.approx(0.5)
    assert st.metrics["roe"] == pytest.approx(0.12)


@pytest.mark.parametrize("field,value,reason", [
    ("fcf", 0.0, "fcf"), ("fcf", -1.0, "fcf"),
    ("rev", 104.0, "revenue_growth"),           # +4% < 5%
    ("net", 5.0, "net_margin"),                 # 4.5% margin (and ROE 5% fails later)
    ("debt", 100.0, "debt_to_equity"),          # D/E 1.0 is not < 1
    ("equity", -10.0, "non_positive_equity"), ("equity", 0.0, "non_positive_equity"),
])
def test_each_quality_threshold_fails_on_its_own(field, value, reason):
    r = _rows()
    if field == "fcf":
        r["cashflow"][0]["freeCashFlow"] = value
    elif field == "rev":
        r["income"][0]["revenue"] = value
    elif field == "net":
        r["income"][0]["netIncome"] = value
    elif field == "debt":
        r["balance"][0]["totalDebt"] = value
    elif field == "equity":
        r["balance"][0]["totalStockholdersEquity"] = value
    st = wf.quality_at(r, datetime(2025, 6, 1))
    assert st.status == "fail" and st.reason == reason, st


def test_roe_below_ten_percent_fails():
    r = _rows()
    r["balance"][0]["totalStockholdersEquity"] = 130.0      # ROE 12/130 = 9.2%, D/E 0.38
    st = wf.quality_at(r, datetime(2025, 6, 1))
    assert st.status == "fail" and st.reason == "roe"


def test_a_statement_filed_after_as_of_is_invisible():
    """FY2024 (passes) is filed 2025-02-10. The day before, the latest VISIBLE year is FY2023, whose FCF is negative."""
    rows = _rows()
    assert wf.quality_at(rows, datetime(2025, 2, 9, 23, 59)).reason == "fcf"
    assert wf.quality_at(rows, datetime(2025, 2, 10)).status == "pass"
    # the fiscal year END date is not the visibility date: Dec 31 2024 .. Feb 9 2025 still sees FY2023
    assert wf.quality_at(rows, datetime(2025, 1, 15)).metrics["fiscal_date"] == "2023-12-31"


@pytest.mark.parametrize("rows,reason", [
    ({"income": [], "balance": [], "cashflow": []}, "no_statements"),
    ("one_year", "no_prior_year"),
    ("missing_fcf", "missing_field:freeCashFlow"),
    ("missing_debt", "missing_field:totalDebt"),
    ("misaligned", "misaligned_periods"),
])
def test_missing_fundamentals_are_unavailable_never_pass(rows, reason):
    r = _rows()
    if rows == "one_year":
        r = {k: v[:1] for k, v in r.items()}
    elif rows == "missing_fcf":
        r["cashflow"][0].pop("freeCashFlow")
    elif rows == "missing_debt":
        r["balance"][0]["totalDebt"] = None
    elif rows == "misaligned":
        r["cashflow"] = r["cashflow"][1:]          # newest cash-flow statement absent: periods disagree
    elif isinstance(rows, dict):
        r = rows
    st = wf.quality_at(r, datetime(2025, 6, 1))
    assert st.status == "unavailable" and st.reason == reason, st


def test_before_the_first_filing_nothing_is_visible():
    st = wf.quality_at(_rows(), datetime(2020, 1, 1))
    assert st.status == "unavailable" and st.reason == "no_statements"


def test_quality_decisions_count_unavailable_separately():
    S = wf.QualityState
    states = [S("pass", "", {}), S("fail", "fcf", {}), S("unavailable", "no_statements", {}),
              S("unavailable", "fetch_failed", {}), S("pass", "", {})]
    keep, st = wf.quality_decisions(states)
    assert keep == [True, False, False, False, True]
    # a vendor FETCH failure is not missing fundamentals: its own key (the outage guard reads it)
    assert st == {"dropped_quality": 1, "dropped_quality_unavailable": 1, "dropped_quality_fetch_failed": 1}


@pytest.mark.parametrize("seed", range(12))
def test_the_timeline_is_quality_at_for_every_instant(seed):
    """The backtest's per-symbol memo (state per filing instant, bisected) equals evaluating the point-in-time filter at
    the instant itself -- the SAME function, never a second rule."""
    rng = random.Random(seed)
    inc, bal, cf = [], [], []
    for fy in range(2024, 2012, -1):
        filed = (datetime(fy + 1, 1, 20) + timedelta(days=rng.randint(0, 60))).strftime("%Y-%m-%d")
        inc.append(_inc(fy, filed, rng.uniform(50, 150), rng.uniform(-5, 25)))
        bal.append(_bal(fy, filed if rng.random() > 0.1 else
                        (datetime.fromisoformat(filed) + timedelta(days=3)).strftime("%Y-%m-%d"),
                        rng.uniform(-10, 200), rng.uniform(0, 150)))
        cf.append(_cf(fy, filed, rng.uniform(-10, 20)))
    rows = {"income": inc, "balance": bal, "cashflow": cf}
    tl = wf.QualityTimeline.build(rows)
    for _ in range(300):
        t = datetime(2012, 6, 1) + timedelta(hours=rng.randint(0, 24 * 365 * 14))
        assert tl.state_at(t) == wf.quality_at(rows, t), t


def test_timeline_over_a_window_passes_if_any_state_inside_passes():
    tl = wf.QualityTimeline.build(_rows())
    # FY2023 (fails, FCF<0) until 2025-02-10, FY2024 (passes) after
    assert tl.state_over(datetime(2025, 2, 8), datetime(2025, 2, 9)).status == "fail"
    assert tl.state_over(datetime(2025, 2, 8), datetime(2025, 2, 11)).status == "pass"
    assert tl.state_over(datetime(2025, 2, 11), datetime(2025, 2, 11)).status == "pass"


def test_panel_quality_reads_hermetically_and_memoises(monkeypatch):
    seen = []

    def loader(sym):
        from ba2_providers import fmp_common as fc
        seen.append((sym, fc._is_ttl_frozen(), fc._is_hermetic_fmp_history()))
        return _rows()

    monkeypatch.setattr(wf, "load_statement_rows", loader)
    wf.clear_quality_memo()
    a = wf.panel_quality_states(["AAA", "BBB"], datetime(2025, 6, 1), datetime(2025, 6, 1))
    b = wf.panel_quality_states(["AAA"], datetime(2025, 1, 1), datetime(2025, 1, 1))
    assert [s.status for s in a] == ["pass", "pass"] and b[0].reason == "fcf"
    assert seen == [("AAA", True, True), ("BBB", True, True)]        # once per symbol, frozen + hermetic
    wf.clear_quality_memo()
