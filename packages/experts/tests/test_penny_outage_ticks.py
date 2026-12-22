"""Penny: a tick that failed because FMP is down or throttling us says nothing about the position (2026-12-22).

A stop that cannot be measured for N ticks in a row is forced. That rule is for a symbol FMP has no data for. FMP throttles
us every day at the open; counted, those ticks would market-close every penny position on a morning like 2026-12-21."""
from __future__ import annotations

import logging

import pandas as pd
import pytest

from ba2_experts.PennyMomentumTrader import monitoring as mon
from ba2_experts.PennyMomentumTrader.conditions import ConditionEvaluator
from ba2_providers import fmp_common as fc

STOP = {"type": "percent_below_entry", "percent": 5}
EMA = {"type": "price_below_ema", "period": 9, "timeframe": "5m"}
DEAD, LIMITED = fc.FMPNoAnswer("dead"), fc.FMPError("still rate limited (Limit Reach)")


def _bars(price, n=60):
    return pd.DataFrame({"Date": pd.date_range("2026-12-21 14:30", periods=n, freq="5min", tz="UTC"), "Open": price,
                         "High": price, "Low": price, "Close": price, "Volume": 1000})


class Provider:
    """``answer``: an exception, a frame, or ``None`` / an empty frame (= FMP has no data)."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def get_ohlcv_data(self, symbol, interval="1d", lookback_days=30, **k):
        self.calls.append(interval)
        a = self.answer(interval) if callable(self.answer) else self.answer
        if isinstance(a, Exception):
            raise a
        return a


def _evaluator(answer, live=None):
    ev = ConditionEvaluator(Provider(answer))
    ev.clear_cache()
    ev.set_live_price("AAA", live)
    return ev


@pytest.mark.parametrize("exc", [DEAD, LIMITED, ConnectionError("dns")], ids=["dead", "rate-limited", "network"])
def test_an_outage_tick_neither_counts_nor_escalates(exc):
    streak = 2                                              # one more REAL blind tick would force the exit
    for _ in range(50):
        out = _evaluator(exc).evaluate_exit(EMA, "AAA", 10.0, unknown_streak=streak, max_unknown_ticks=3)
        assert out.verdict is None and not out.fire and not out.escalated
        assert out.unknown_streak == 2 and "not counted" in out.detail
        streak = out.unknown_streak


@pytest.mark.parametrize("nothing", [None, pd.DataFrame()])
def test_a_real_no_data_answer_still_counts_and_escalates(nothing):
    out = _evaluator(nothing).evaluate_exit(EMA, "AAA", 10.0, unknown_streak=1, max_unknown_ticks=3)
    assert out.unknown_streak == 2 and not out.fire
    out = _evaluator(nothing).evaluate_exit(EMA, "AAA", 10.0, unknown_streak=2, max_unknown_ticks=3)
    assert out.fire and out.escalated


def test_a_broken_condition_is_not_an_outage():
    out = _evaluator(_bars(10.0)).evaluate_exit({"type": "no_such_condition"}, "AAA", 10.0, unknown_streak=2)
    assert out.fire and out.escalated


@pytest.mark.parametrize("live,hit", [(9.0, True), (9.9, False)])
def test_a_price_stop_is_measured_on_the_ticks_live_price_when_the_bars_fail(live, hit):
    out = _evaluator(DEAD, live).evaluate_exit(STOP, "AAA", 10.0, unknown_streak=2, max_unknown_ticks=3)
    assert out.verdict is hit and out.fire is hit and not out.escalated and out.unknown_streak == 0


def test_the_live_price_beats_a_daily_close_from_the_cache():
    """1m bars fail, the daily cache still answers: yesterday's close is not the price the stop is about."""
    ev = _evaluator(lambda interval: DEAD if interval == "1m" else _bars(10.0), live=9.0)
    assert ev.evaluate_exit(STOP, "AAA", 10.0).fire


def test_bars_that_answer_are_used_as_before():
    ev = _evaluator(_bars(9.0), live=10.0)
    assert ev.evaluate_exit(STOP, "AAA", 10.0).fire and ev.ohlcv_provider.calls == ["1m"]


def test_a_failed_read_is_not_repeated_within_the_tick():
    """Naming the unmeasurable conditions re-walks them; under a throttle each re-read would wait out the backoff."""
    ev = _evaluator(LIMITED)
    ev.evaluate_exit({"all": [EMA, EMA]}, "AAA", 10.0)
    assert ev.ohlcv_provider.calls.count("5m") == 1


def test_the_next_symbol_starts_clean():
    ev = _evaluator(DEAD, 9.0)
    ev.evaluate_exit(EMA, "AAA", 10.0)
    ev.clear_cache()
    ev.ohlcv_provider.answer = None
    out = ev.evaluate_exit(STOP, "AAA", 10.0, unknown_streak=0)
    assert out.verdict is None and out.unknown_streak == 1


def test_the_monitor_keeps_the_positions_streak_over_an_outage():
    class M(mon.MonitoringPhasesMixin):
        logger = logging.getLogger("t")
    info = {"stop_unknown_streak": 2}
    for _ in range(5):
        assert not M()._evaluate_stop(_evaluator(DEAD), EMA, "AAA", 10.0, info, max_blind_ticks=3).fire
    assert info["stop_unknown_streak"] == 2
    assert M()._evaluate_stop(_evaluator(None), EMA, "AAA", 10.0, info, max_blind_ticks=3).escalated


def test_the_monitor_hands_the_tick_price_to_the_evaluator_and_starts_a_pass():
    import inspect
    src = inspect.getsource(mon.MonitoringPhasesMixin._phase_5_monitor)
    assert "evaluator.set_live_price(symbol, live_prices.get(symbol))" in src and "begin_fail_fast_pass()" in src
    assert "evaluator.set_live_price(symbol, live_prices.get(symbol))" in inspect.getsource(
        mon.MonitoringPhasesMixin.evaluate_conditions_now)


def test_an_intraday_error_body_is_a_rate_limit_not_an_empty_chart(monkeypatch):
    """HTTP 200 + "Limit Reach" for one 8-day window read as "no bars": a blind tick here, a hole in the cached history."""
    import importlib
    from datetime import datetime, timedelta, timezone
    mod = importlib.import_module("ba2_providers.ohlcv.FMPOHLCVProvider")
    p = object.__new__(mod.FMPOHLCVProvider)
    p.api_key = "k"
    monkeypatch.setattr(fc.time, "sleep", lambda s: None)
    monkeypatch.setattr(fc, "_gate_arm", lambda d: None)

    class R:
        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body
    bodies = [{"Error Message": "Limit Reach"}]
    monkeypatch.setattr(fc, "fmp_http_get", lambda *a, **k: R(bodies[0]))
    end = datetime(2026, 12, 22, tzinfo=timezone.utc)
    with pytest.raises(fc.FMPError, match="rate limited"):
        p._fetch_intraday_data("AAA", end - timedelta(days=2), end, "5min")
    bodies[0] = []
    assert p._fetch_intraday_data("AAA", end - timedelta(days=2), end, "5min").empty
