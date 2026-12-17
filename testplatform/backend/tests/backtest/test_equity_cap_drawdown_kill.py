"""A capped run dies when its cap-denominated drawdown reaches 100%.

Owner decision: "If we set 10k, a drawdown of 10k should kill it."  Cumulative REAL-dollar P&L
falling from its running peak by at least the cap stops the run exactly as net_liquidating_value
<= 0 does (``account_wiped_out`` True, so every metric returns WIPED_OUT_SENTINEL), and says why
(``account_wiped_out_reason`` / ``account_wiped_out_date``).  Without a cap nothing changes.

The engine tests drive the REAL ``DailyBacktestEngine`` loop (``run_engine`` of the equity-cap
e2e module) and move the account's cash ledger from the per-bar hook, which is the same effect a
losing/winning trade has on net liquidating value, with the P&L placed exactly.
"""
from __future__ import annotations

import pytest

from app.services.backtest import equity_cap as EC
from app.services.strategy_fitness import (
    WIPED_OUT_SENTINEL, _consistent_annual_return, compute_fitness,
)
from tests.backtest.test_equity_cap_e2e import (  # noqa: F401  (fixtures + harness)
    _CYCLE, _bars, _host_db, run_engine,
)

_CAP = 20_000.0
_BIG = 100_000.0     # real equity stays far above zero, so only the cap rule can fire


@pytest.fixture(scope="module")
def series():
    return _bars(12)   # 60 bars


def _run(series, deltas, *, cap, capital=_BIG):
    """Run with ``deltas`` = {bar_number: cash_change} applied before that bar's snapshot."""
    state = {"n": -1}

    def on_bar(account):
        state["n"] += 1
        if state["n"] in deltas:
            account._cash += deltas[state["n"]]

    out = run_engine(series, equity_cap=cap, initial_capital=capital, on_bar=on_bar)
    out["bars"] = state["n"] + 1
    return out


# ---- the shared arithmetic ------------------------------------------------------------------
def test_drawdown_pct_matches_the_curve_definition():
    pts = [{"date": f"d{i}", "equity": e} for i, e in enumerate([100.0, 130.0, 110.0, 90.0])]
    curve = EC.capped_drawdown_curve(pts, cap=40.0)
    assert [p["drawdown"] for p in curve] == [0.0, 0.0, -50.0, -100.0]
    assert EC.drawdown_reached_cap(pnl=-10.0, peak_pnl=30.0, cap=40.0) is True
    assert EC.drawdown_reached_cap(pnl=-9.0, peak_pnl=30.0, cap=40.0) is False


# ---- the engine stop ------------------------------------------------------------------------
def test_a_capped_run_that_loses_the_cap_from_the_start_stops(series):
    r = _run(series, {4: -_CAP}, cap=_CAP)
    res = r["results"]
    assert res["account_wiped_out"] is True
    assert res["account_wiped_out_reason"] == "equity_cap_drawdown"
    assert str(res["account_wiped_out_date"])[:10] == str(res["equity_curve"] and
                                                         res["drawdown_curve"][-1]["date"])[:10]
    assert r["bars"] < len(series)                       # stopped early, not run to the end
    assert res["drawdown_curve"][-1]["drawdown"] <= -100.0
    assert compute_fitness("calmar", {**res, "total_trades": 5}) == WIPED_OUT_SENTINEL


def test_a_capped_run_that_gains_then_gives_back_the_cap_stops(series):
    # +5k first, then -25k: real P&L is -20k (account still at 80k of 100k), but the drawdown
    # from the +5k peak is 25k >= the 20k cap. Not caught by net-liquidation alone.
    r = _run(series, {2: +5_000.0, 10: -25_000.0}, cap=_CAP)
    res = r["results"]
    assert r["account"].equity() > 0
    assert res["account_wiped_out"] is True
    assert res["account_wiped_out_reason"] == "equity_cap_drawdown"
    assert r["bars"] == 11


def test_a_99_percent_cap_drawdown_keeps_running(series):
    r = _run(series, {4: -19_800.0}, cap=_CAP)
    res = r["results"]
    assert res["account_wiped_out"] is False
    assert res["account_wiped_out_reason"] is None
    assert res["account_wiped_out_date"] is None
    assert r["bars"] == len(series)
    assert -100.0 < res["drawdown_curve"][-1]["drawdown"] <= -99.0 or \
        min(p["drawdown"] for p in res["drawdown_curve"]) <= -99.0


def test_the_cap_kills_and_a_loss_a_thousand_short_of_it_does_not(series):
    # (commissions add a few dollars to the injected loss, hence the margin)
    assert _run(series, {4: -_CAP}, cap=_CAP)["results"]["account_wiped_out"] is True
    assert _run(series, {4: -(_CAP - 1_000.0)}, cap=_CAP)["results"]["account_wiped_out"] is False


def test_the_same_loss_without_a_cap_is_not_a_wipe_out(series):
    r = _run(series, {4: -_CAP}, cap=None)
    res = r["results"]
    assert res["account_wiped_out"] is False
    assert res["account_wiped_out_reason"] is None
    assert r["bars"] == len(series)


def test_a_real_wipe_out_under_a_cap_reports_net_liquidation(series):
    r = _run(series, {4: -50_000.0}, cap=_CAP, capital=_CAP)   # nlv <= 0 AND dd >= cap
    res = r["results"]
    assert res["account_wiped_out"] is True
    assert res["account_wiped_out_reason"] == "net_liquidation"


def test_an_uncapped_real_wipe_out_reports_net_liquidation(series):
    r = _run(series, {4: -500_000.0}, cap=None)
    assert r["results"]["account_wiped_out_reason"] == "net_liquidation"


def test_the_stop_records_the_real_equity_point_unclamped(series):
    r = _run(series, {4: -_CAP}, cap=_CAP)
    assert len(r["results"]["equity_curve"]) == r["bars"]
    real = r["account"].get_balance_history()
    assert real[-1]["net_liquidating_value"] > 0     # the REAL point is recorded, not clamped
    assert r["account"].equity() > 0


# ---- the stock metric -----------------------------------------------------------------------
def _stock(dd):
    return {"total_trades": 300, "avg_trades_per_year": 100.0, "annualized_return": 30.0,
            "max_drawdown": dd, "total_return": 119.7, "profit_factor": 1.8,
            "win_rate": 61.0, "calmar_ratio": 1.5, "sqn": 2.4}


def test_stock_metric_survives_99_9_and_is_disqualified_at_100():
    assert _consistent_annual_return(_stock(-99.9)) > 0
    assert _consistent_annual_return(_stock(-100.0)) == WIPED_OUT_SENTINEL
    assert _consistent_annual_return(_stock(-137.0)) == WIPED_OUT_SENTINEL
    assert _consistent_annual_return(_stock(100.0)) == WIPED_OUT_SENTINEL   # positive spelling


def test_stock_metric_checks_the_drawdown_before_the_return():
    r = _stock(-100.0)
    r["annualized_return"] = -5.0
    assert _consistent_annual_return(r) == WIPED_OUT_SENTINEL
    r["annualized_return"] = None
    assert _consistent_annual_return(r) == WIPED_OUT_SENTINEL


def test_stock_metric_below_100_is_unchanged():
    base = _consistent_annual_return(_stock(-20.0))
    assert base == _consistent_annual_return(_stock(-20.0))
    assert _consistent_annual_return(_stock(None)) == _consistent_annual_return(_stock(0.0))
