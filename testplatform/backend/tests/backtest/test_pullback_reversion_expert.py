"""PullbackReversion: the expert contract around ``pullback_signal``.

Recommendation mapping, the platform's decision-session rule (the decision day's own candle
never enters a live or intraday decision), the SPY path, skips (recent listing, history gap,
stopped trading, stale entry history) versus fail-loud data handling, warmup, and registration:
backtest handler +
ba2_experts only, never the live registry.
"""
import ast
from datetime import date, datetime, timedelta, timezone
import importlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ba2_common.core.backtest_context import BacktestContext
from ba2_common.core.types import AnalysisUseCase, OrderRecommendation
from ba2_experts.PullbackReversion import (
    DIRECTIONS, EXIT_MODES, FETCH_DAYS, LOOKBACK_DAYS, TREND_GATES, PullbackReversion,
    completed_bars, decision_session, pullback_signal)
from ba2_providers.fmp_common import FMPHistoryCacheMiss

# Monday 2024-06-17 09:30 New York. The last completed session is Friday 2024-06-14.
AS_OF = datetime(2024, 6, 17, 13, 30, tzinfo=timezone.utc)
SESSION = date(2024, 6, 14)
LAST_SESSION = "2024-06-14"
N = 300
MODULE = importlib.import_module("ba2_experts.PullbackReversion")


def provider_frame(closes, end=LAST_SESSION):
    """The provider's real shape: a ``Date`` column on a RangeIndex."""
    closes = np.asarray(closes, dtype=float)
    dates = pd.bdate_range(end=end, periods=len(closes), tz="UTC")
    return pd.DataFrame({"Date": dates, "Open": closes, "High": closes * 1.01,
                         "Low": closes * 0.99, "Close": closes, "Volume": 1_000_000.0})


def with_today(frame, close, day="2024-06-17"):
    """Append the decision day's own (still forming) candle, as a provider returns it at as_of."""
    row = frame.iloc[[-1]].copy()
    row["Date"] = pd.Timestamp(day, tz="UTC")
    for col in ("Open", "High", "Low", "Close"):
        row[col] = close
    return pd.concat([frame, row], ignore_index=True)


def _wiggle(start, stop, n=N):
    return np.linspace(start, stop, n) + 0.2 * (-1.0) ** np.arange(n)


def uptrend():
    return _wiggle(100.0, 200.0)


def downtrend():
    return _wiggle(200.0, 100.0)


def long_dip(n=N):
    """An uptrend closing on three sharp down days: oversold, still far above SMA200."""
    closes = _wiggle(100.0, 200.0, n)
    closes[-3:] = closes[-4] - np.array([3.0, 6.0, 9.0])
    return closes


def long_mild_dip():
    """Below SMA5 but not oversold: neither entry nor exit."""
    closes = uptrend()
    closes[-2:] = closes[-3] - np.array([0.6, 1.2])
    return closes


def short_rally():
    closes = downtrend()
    closes[-3:] = closes[-4] + np.array([3.0, 6.0, 9.0])
    return closes


def settings_for(**overrides):
    settings = {"direction": "long", "trend_gate": "sma200", "rsi_period": 2,
                "entry_threshold": 5.0, "exit_mode": "sma5", "rsi_exit": 70.0}
    settings.update(overrides)
    return settings


class FakeOHLCV:
    """Returns the whole stored frame (a provider serving MORE than asked, like the backtest
    memo before its slice), or with ``honour=True`` only ``[start_date, end_date]``."""

    def __init__(self, frames, honour=False):
        self.frames = frames
        self.honour = honour
        self.calls = []

    def get_ohlcv_data(self, symbol, **kwargs):
        self.calls.append((symbol, kwargs))
        frame = self.frames.get(symbol)
        if frame is None or not self.honour:
            return frame
        dates = pd.to_datetime(frame["Date"], utc=True)
        keep = (dates >= kwargs["start_date"]) & (dates <= kwargs["end_date"])
        return frame[keep.to_numpy()].reset_index(drop=True)


class Recorder:
    def __init__(self):
        self.warnings = []
        self.debugs = []

    def warning(self, message, *args, **kwargs):
        self.warnings.append(message % args if args else message)

    def debug(self, message, *args, **kwargs):
        self.debugs.append(message % args if args else message)


@pytest.fixture
def recorder(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(MODULE, "logger", recorder)
    return recorder


@pytest.fixture
def warnings(recorder):
    return recorder.warnings


#: The decision-time price the bundle's ``price_at_date`` answers on the daily clock (the test
#: clock): deliberately NOT any close of the fixtures, so a stored bar close is visible.
DECISION_PRICE = 321.25


def bundle_for(provider, price=DECISION_PRICE):
    """A backtest bundle: the OHLCV history and the decision-price read (``price_at_date``)."""
    return SimpleNamespace(ohlcv=lambda: provider, price_at_date=lambda symbol, as_of: price)


def analyze(frames, settings, symbol="AAA", as_of=AS_OF, honour=False, expert=None,
            subtype=None, default_spy=True, price=DECISION_PRICE):
    """``default_spy`` adds a sound SPY when the test gives none: every evaluation reads SPY
    for the gap check."""
    if default_spy and "SPY" not in frames:
        frames = {**frames, "SPY": provider_frame(uptrend())}
    provider = FakeOHLCV(frames, honour=honour)
    bundle = bundle_for(provider, price)
    expert = expert or object.__new__(PullbackReversion)
    rec = expert.analyze_as_of(as_of, BacktestContext(
        providers=bundle, settings=settings, subtype=subtype, extra={"symbol": symbol}))
    return rec, provider


def fetch_kwargs(session, as_of):
    start = datetime(session.year, session.month, session.day, tzinfo=timezone.utc) - timedelta(
        days=FETCH_DAYS)
    return {"start_date": start, "end_date": as_of, "lookback_days": FETCH_DAYS, "interval": "1d"}


def pure(closes, settings, spy=None):
    """The pure decision on the completed history, as the expert must hand it over."""
    bars = completed_bars(provider_frame(closes), SESSION, "AAA")
    spy_bars = None if spy is None else completed_bars(provider_frame(spy), SESSION, "SPY")
    return pullback_signal(bars, settings, spy_bars)


# --------------------------------------------------------------------------- mapping
def test_long_entry_is_buy_with_depth_confidence():
    settings = settings_for()
    assert pure(long_dip(), settings)["action"] == "entry"
    rec, _ = analyze({"AAA": provider_frame(long_dip())}, settings)
    assert rec.signal == OrderRecommendation.BUY
    rsi = rec.raw_outputs["rsi"]
    assert rec.confidence == pytest.approx(50 + 50 * min(max((5.0 - rsi) / 5.0, 0), 1))
    assert 50 < rec.confidence <= 100
    assert rec.expected_profit_percent == 0.0
    assert rec.current_price == DECISION_PRICE   # the decision-time price, not the session close
    assert rec.raw_outputs["session"] == LAST_SESSION
    assert rec.raw_outputs["action"] == "entry"


def test_long_exit_is_sell_100():
    settings = settings_for()
    assert pure(uptrend(), settings)["action"] == "exit"
    rec, _ = analyze({"AAA": provider_frame(uptrend())}, settings)
    assert rec.signal == OrderRecommendation.SELL
    assert rec.confidence == 100.0
    assert rec.expected_profit_percent == 0.0


def test_short_entry_is_sell_with_depth_confidence():
    settings = settings_for(direction="short")
    assert pure(short_rally(), settings)["action"] == "entry"
    rec, _ = analyze({"AAA": provider_frame(short_rally())}, settings)
    assert rec.signal == OrderRecommendation.SELL
    rsi = rec.raw_outputs["rsi"]
    assert rec.confidence == pytest.approx(50 + 50 * min(max((rsi - 95.0) / 5.0, 0), 1))
    assert 50 < rec.confidence <= 100
    assert rec.expected_profit_percent == 0.0


def test_short_exit_is_buy_100():
    settings = settings_for(direction="short")
    assert pure(downtrend(), settings)["action"] == "exit"
    rec, _ = analyze({"AAA": provider_frame(downtrend())}, settings)
    assert rec.signal == OrderRecommendation.BUY
    assert rec.confidence == 100.0


@pytest.mark.parametrize("closes, settings", [
    (long_mild_dip(), settings_for()),                        # below SMA5, not oversold
    (uptrend(), settings_for(exit_mode="time")),              # time never signals
    (long_dip(), settings_for(direction="short", exit_mode="time")),  # short gate fails
])
def test_no_signal_is_hold(closes, settings):
    assert pure(closes, settings)["action"] == "none"
    rec, _ = analyze({"AAA": provider_frame(closes)}, settings)
    assert rec.signal == OrderRecommendation.HOLD
    assert rec.skip is False
    assert rec.expected_profit_percent == 0.0


def test_recommendation_carries_the_pure_result():
    settings = settings_for()
    rec, _ = analyze({"AAA": provider_frame(long_dip())}, settings)
    expected = pure(long_dip(), settings)
    assert {k: rec.raw_outputs[k] for k in expected} == expected
    assert expected["reason"] in rec.details


# --------------------------------------------------------------------------- decision session
@pytest.mark.parametrize("as_of, backtest, expected", [
    # Daily clock: bar D is stamped D 00:00 UTC and reads D (backtest_decision_label parity).
    (datetime(2024, 6, 14, tzinfo=timezone.utc), True, date(2024, 6, 14)),
    (datetime(2024, 6, 18, tzinfo=timezone.utc), True, date(2024, 6, 18)),
    # A 5-minute stamp, 09:35 New York: the prior regular session, in a backtest and live.
    (datetime(2024, 6, 18, 13, 35, tzinfo=timezone.utc), True, date(2024, 6, 17)),
    (datetime(2024, 6, 18, 13, 35, tzinfo=timezone.utc), False, date(2024, 6, 17)),
    # Live after the close still reads the prior session; Monday reads Friday.
    (datetime(2024, 6, 18, 20, 30, tzinfo=timezone.utc), False, date(2024, 6, 17)),
    (AS_OF, False, SESSION),
    # Live at midnight UTC is 20:00 New York the day before: the helper's New York date.
    (datetime(2024, 6, 18, tzinfo=timezone.utc), False, date(2024, 6, 14)),
])
def test_decision_session_is_the_platform_parity_rule(as_of, backtest, expected):
    from ba2_common.core.market_calendar import (
        backtest_decision_label, decision_data_session, live_decision_label)
    assert decision_session(as_of, backtest) == expected
    helper = (decision_data_session(backtest_decision_label(as_of.date()))
              if backtest and as_of.hour == 0 and as_of.minute == 0
              else decision_data_session(live_decision_label(as_of)))
    assert helper == expected


def test_daily_clock_reads_bar_d_itself_not_d_minus_2():
    """Tuesday bar on the daily clock (midnight UTC): the decision reads Tuesday's close."""
    frame = provider_frame(long_dip(), end="2024-06-18")
    frame = with_today(frame, 999.0, day="2024-06-19")  # a later candle must never leak
    rec, provider = analyze({"AAA": frame}, settings_for(),
                            as_of=datetime(2024, 6, 18, tzinfo=timezone.utc))
    assert rec.raw_outputs["session"] == "2024-06-18"
    assert rec.signal == OrderRecommendation.BUY
    assert provider.calls[0][1] == fetch_kwargs(date(2024, 6, 18),
                                                datetime(2024, 6, 18, tzinfo=timezone.utc))


@pytest.mark.parametrize("hh, mm", [(9, 30), (12, 0), (15, 55)])
def test_engine_intraday_stamp_reads_d_minus_1(hh, mm):
    """The engine's 5-minute stamps are New York wall-clock times labelled UTC (09:30-15:55):
    the data session is D-1 and D's forming candle never enters."""
    stamp = datetime(2024, 6, 18, hh, mm, tzinfo=timezone.utc)
    assert decision_session(stamp, backtest=True) == date(2024, 6, 17)
    frame = with_today(provider_frame(long_dip(), end="2024-06-17"), 999.0, day="2024-06-18")
    rec, _ = analyze({"AAA": frame}, settings_for(), as_of=stamp, honour=True)
    assert rec.raw_outputs["session"] == "2024-06-17"
    assert rec.signal == OrderRecommendation.BUY


def test_five_minute_stamp_reads_the_prior_session():
    frame = with_today(provider_frame(long_dip(), end="2024-06-17"), 999.0, day="2024-06-18")
    rec, _ = analyze({"AAA": frame}, settings_for(),
                     as_of=datetime(2024, 6, 18, 13, 35, tzinfo=timezone.utc))
    assert rec.raw_outputs["session"] == "2024-06-17"
    assert rec.signal == OrderRecommendation.BUY


@pytest.mark.parametrize("as_of", [
    AS_OF,                                                    # 09:30 New York
    datetime(2024, 6, 17, 20, 30, tzinfo=timezone.utc),       # after the close
])
def test_decision_day_candle_cannot_change_the_decision(as_of):
    settings = settings_for()
    completed = provider_frame(long_dip())
    today = with_today(completed, long_dip()[-1] + 30.0)
    # Non-vacuous: were today's candle a completed session, the decision would flip to exit.
    leaked = today.set_index(pd.DatetimeIndex(today["Date"]))
    assert pullback_signal(leaked, settings)["action"] == "exit"

    rec, provider = analyze({"AAA": today}, settings, as_of=as_of)
    base, _ = analyze({"AAA": completed}, settings, as_of=as_of)
    assert rec.signal == OrderRecommendation.BUY
    assert rec.raw_outputs == base.raw_outputs
    assert rec.current_price == base.current_price == DECISION_PRICE
    assert provider.calls == [("AAA", fetch_kwargs(SESSION, as_of)),
                              ("SPY", fetch_kwargs(SESSION, as_of))]


def test_naive_as_of_is_refused():
    with pytest.raises(FMPHistoryCacheMiss, match="timezone-aware"):
        analyze({"AAA": provider_frame(long_dip())}, settings_for(),
                as_of=datetime(2024, 6, 17, 9, 30))


def test_completed_bars_is_the_window_through_the_session_on_a_utc_index():
    frame = with_today(provider_frame(uptrend()), 999.0)
    bars = completed_bars(frame, SESSION, "AAA")
    assert isinstance(bars.index, pd.DatetimeIndex) and str(bars.index.tz) == "UTC"
    assert bars.index[-1] == pd.Timestamp(LAST_SESSION, tz="UTC")
    assert list(bars.columns) == ["Open", "High", "Low", "Close", "Volume"]
    window = frame["Close"].to_numpy()[:-1][-len(bars):]
    assert (bars["Close"].to_numpy() == window).all()
    # Unordered provider rows are put in session order; naive dates are read as UTC.
    shuffled = frame.sample(frac=1.0, random_state=1).reset_index(drop=True)
    shuffled["Date"] = shuffled["Date"].dt.tz_localize(None)
    assert completed_bars(shuffled, SESSION, "AAA").equals(bars)


def test_history_is_trimmed_to_the_lookback_window():
    long_history = np.concatenate([np.linspace(50.0, 100.0, 500), uptrend()])
    bars = completed_bars(provider_frame(long_history), SESSION, "AAA")
    assert bars.index[0] == pd.Timestamp(SESSION - timedelta(days=LOOKBACK_DAYS), tz="UTC")
    assert len(bars) < len(long_history)


def test_more_history_than_the_window_decides_identically():
    """M8: a provider serving years more (the backtest memo) or exactly the fetch window (a
    provider honouring start_date) gives identical outputs."""
    frames = {"AAA": provider_frame(long_dip(900)), "SPY": provider_frame(_wiggle(80, 200, 900))}
    for gate in ("sma200", "sma200_and_spy", "slope_ohlcv_v1"):
        wide, _ = analyze(frames, settings_for(trend_gate=gate, exit_mode="sma5_or_choch"))
        exact, provider = analyze(frames, settings_for(trend_gate=gate,
                                                       exit_mode="sma5_or_choch"), honour=True)
        assert wide.raw_outputs == exact.raw_outputs
        assert wide.signal == exact.signal and wide.confidence == exact.confidence
        served = provider.get_ohlcv_data("AAA", **provider.calls[0][1])
        assert len(served) < 900  # the honouring provider really returned less
        assert provider.calls[0][1]["start_date"] == fetch_kwargs(SESSION, AS_OF)["start_date"]


# --------------------------------------------------------------------------- SPY
def test_spy_is_fetched_with_the_same_as_of_and_cut_only_for_the_spy_gate():
    settings = settings_for(trend_gate="sma200_and_spy")
    frames = {"AAA": with_today(provider_frame(long_dip()), 500.0),
              "SPY": with_today(provider_frame(uptrend()), 1.0)}
    rec, provider = analyze(frames, settings)
    assert rec.signal == OrderRecommendation.BUY
    assert [c[0] for c in provider.calls] == ["AAA", "SPY"]
    assert all(c[1] == fetch_kwargs(SESSION, AS_OF) for c in provider.calls)
    # A bear SPY blocks the same long entry.
    frames["SPY"] = provider_frame(downtrend())
    assert analyze(frames, settings)[0].signal != OrderRecommendation.BUY
    # Other gates read SPY too (the gap check), with the same arguments.
    _, provider = analyze(frames, settings_for())
    assert [c[0] for c in provider.calls] == ["AAA", "SPY"]
    assert all(c[1] == fetch_kwargs(SESSION, AS_OF) for c in provider.calls)


def test_spy_is_read_once_per_session_across_symbols():
    """M3: SPY's completed bars are memoised on the instance for the session."""
    settings = settings_for(trend_gate="sma200_and_spy")
    frames = {"AAA": provider_frame(long_dip()), "BBB": provider_frame(uptrend()),
              "SPY": provider_frame(uptrend())}
    provider = FakeOHLCV(frames)
    bundle = bundle_for(provider)
    expert = object.__new__(PullbackReversion)

    def run(symbol, as_of=AS_OF):
        return expert.analyze_as_of(as_of, BacktestContext(
            providers=bundle, settings=settings, extra={"symbol": symbol}))

    first, second = run("AAA"), run("BBB")
    assert [c[0] for c in provider.calls] == ["AAA", "SPY", "BBB"]
    assert first.signal == OrderRecommendation.BUY and second.signal == OrderRecommendation.SELL
    # A new session reads SPY again (and no stale SPY survives the session change).
    frames["AAA"] = with_today(provider_frame(long_dip()), 150.0)
    frames["SPY"] = with_today(provider_frame(uptrend()), 150.0)
    run("AAA", as_of=datetime(2024, 6, 18, 13, 35, tzinfo=timezone.utc))
    assert [c[0] for c in provider.calls] == ["AAA", "SPY", "BBB", "AAA", "SPY"]
    # Another provider object (another run) on the same session reads its own SPY.
    other = FakeOHLCV(frames)
    expert.analyze_as_of(datetime(2024, 6, 18, 13, 35, tzinfo=timezone.utc), BacktestContext(
        providers=bundle_for(other), settings=settings,
        extra={"symbol": "AAA"}))
    assert [c[0] for c in other.calls] == ["AAA", "SPY"]
    assert expert._spy_memo[1] is other


@pytest.mark.parametrize("spy", [
    provider_frame(uptrend(), end="2024-06-13"),   # misses the decision session
    None,                                           # not in the cache
])
def test_misaligned_or_missing_spy_aborts(spy):
    frames = {"AAA": provider_frame(long_dip())}
    if spy is not None:
        frames["SPY"] = spy
    with pytest.raises(FMPHistoryCacheMiss, match="PullbackReversion cannot evaluate AAA"):
        analyze(frames, settings_for(trend_gate="sma200_and_spy"), default_spy=False)


def test_short_spy_under_the_spy_gate_aborts():
    frames = {"AAA": provider_frame(long_dip()), "SPY": provider_frame(uptrend()[-150:])}
    with pytest.raises(FMPHistoryCacheMiss, match="Insufficient history in spy_bars"):
        analyze(frames, settings_for(trend_gate="sma200_and_spy"))


@pytest.mark.parametrize("gate", ["sma200", "sma200_and_spy", "slope_ohlcv_v1"])
def test_gappy_history_is_logged_whatever_the_gate(gate, recorder):
    """M1/M4: under 90% of SPY's sessions -> WARNING (once per symbol per instance, DEBUG
    after), still evaluated. SPY is read through the per-session cache."""
    frame = provider_frame(long_dip())
    drop = [i for i in range(40, 240) if i % 4 == 0]  # 50 missing sessions mid-window
    frame = frame.drop(index=drop).reset_index(drop=True)
    frames = {"AAA": frame, "SPY": provider_frame(uptrend())}
    expert = object.__new__(PullbackReversion)
    rec, provider = analyze(frames, settings_for(trend_gate=gate), expert=expert)
    assert rec.skip is False and rec.raw_outputs["action"] in ("entry", "exit", "none")
    assert [c[0] for c in provider.calls] == ["AAA", "SPY"]
    assert len(recorder.warnings) == 1
    assert "AAA has 250 sessions" in recorder.warnings[0] and "SPY" in recorder.warnings[0]
    analyze(frames, settings_for(trend_gate=gate), expert=expert)
    assert len(recorder.warnings) == 1 and len(recorder.debugs) == 1
    # A complete history is not reported.
    analyze({"AAA": provider_frame(long_dip())}, settings_for(trend_gate=gate))
    assert len(recorder.warnings) == 1


# --------------------------------------------------------------------------- fail loud
def _defect(kind):
    frame = provider_frame(long_dip())
    if kind == "missing":
        return None
    if kind == "empty":
        return frame.iloc[0:0]
    if kind == "gap":  # history reaches back to the window start, the middle is missing
        return pd.concat([frame.iloc[:50], frame.iloc[-100:]], ignore_index=True)
    if kind == "nan":
        frame.loc[N - 10, "Close"] = float("nan")
        return frame
    if kind == "duplicate":
        return pd.concat([frame, frame.iloc[[-1]]], ignore_index=True)
    if kind == "no_close":
        return frame.drop(columns=["Close"])
    if kind == "no_date":
        frame.loc[5, "Date"] = pd.NaT
        return frame
    raise AssertionError(kind)


@pytest.mark.parametrize("kind", ["missing", "empty", "nan", "duplicate", "no_close", "no_date"])
def test_bad_history_aborts_the_backtest(kind):
    # SPY is present and current: a skip would be possible, so an abort is the defect's own.
    frames = {"AAA": _defect(kind), "SPY": provider_frame(uptrend())}
    with pytest.raises(FMPHistoryCacheMiss):
        analyze(frames, settings_for())


def test_a_gap_is_skipped_and_not_mistaken_for_a_new_listing(warnings):
    """VFS, goal2027 pb-large (2026-11-21): 176 completed bars in the window, need 200, on a history
    reaching back before it. One thinly traded symbol on one decision aborted a whole training
    job. It is skipped for that decision under its OWN reason, logged once, and the run goes on."""
    from app.services.backtest.daily_engine import _recommendation_to_expert_recommendation
    from ba2_experts.PullbackReversion import SKIP_HISTORY_GAP, SKIP_INSUFFICIENT_HISTORY

    frames = {"AAA": _defect("gap"), "SPY": provider_frame(uptrend())}
    rec, provider = analyze(frames, settings_for())
    assert rec.skip is True and rec.skip_reason == SKIP_HISTORY_GAP == "history_gap"
    assert rec.skip_reason != SKIP_INSUFFICIENT_HISTORY
    assert rec.signal == OrderRecommendation.HOLD and rec.confidence == 0.0
    assert rec.current_price == pytest.approx(long_dip()[-1])
    assert "(150 < 200)" in rec.details and "not a new listing" in rec.details
    assert [c[0] for c in provider.calls] == ["AAA", "SPY"]     # SPY is still the reference
    assert len(warnings) == 1
    for part in ("AAA", "history_gap", "..2024-06-14", "SPY sessions"):
        assert part in warnings[0], part
    assert _recommendation_to_expert_recommendation(
        rec, expert_instance_id=1, symbol="AAA", as_of=AS_OF, allow_hold=True) is None


def test_a_gap_is_skipped_in_the_manage_pass_too():
    frames = {"AAA": _defect("gap"), "SPY": provider_frame(uptrend())}
    rec, _ = analyze(frames, settings_for(), subtype=AnalysisUseCase.OPEN_POSITIONS)
    assert rec.skip is True and rec.skip_reason == "history_gap"


@pytest.mark.parametrize("spy, match", [
    (provider_frame(uptrend()[-150:]), "benchmark always has history"),        # SPY short
    (provider_frame(uptrend()[-250:]), "provider does not cover the window"),  # warmup short
    (None, "Missing OHLCV history: SPY"),
])
def test_a_gap_is_only_skipped_against_a_sound_spy_reference(spy, match):
    """Skipping is safe only while SPY, read on the same decision, covers the whole window: when
    SPY is short too, the provider is not serving the window and EVERY symbol would be skipped,
    which is a run that silently evaluates nothing. That still aborts."""
    frames = {"AAA": _defect("gap")}
    if spy is not None:
        frames["SPY"] = spy
    with pytest.raises(FMPHistoryCacheMiss, match=match):
        analyze(frames, settings_for(), default_spy=False)


def test_a_gap_with_corrupt_closes_aborts():
    frame = _defect("gap")
    frame.loc[60, "Close"] = float("nan")
    with pytest.raises(FMPHistoryCacheMiss, match="Corrupt OHLCV history"):
        analyze({"AAA": frame, "SPY": provider_frame(uptrend())}, settings_for())


@pytest.mark.parametrize("bad", [{"direction": "sideways"}, {"rsi_period": 9},
                                 {"entry_threshold": 0.0}, {"exit_mode": "never"}])
def test_bad_settings_abort_the_backtest(bad):
    with pytest.raises(FMPHistoryCacheMiss):
        analyze({"AAA": provider_frame(long_dip())}, settings_for(**bad))


def test_missing_setting_aborts_the_backtest():
    settings = settings_for()
    del settings["trend_gate"]
    with pytest.raises(FMPHistoryCacheMiss):
        analyze({"AAA": provider_frame(long_dip())}, settings)


# --------------------------------------------------------------------------- stopped trading
def test_held_delisted_symbol_is_skipped_in_the_manage_pass(warnings):
    """C1: the manage pass analyses every held symbol each bar; one whose data ended must not
    abort the run while SPY is current."""
    from app.services.backtest.daily_engine import _recommendation_to_expert_recommendation
    frames = {"AAA": provider_frame(long_dip(), end="2024-05-31"), "SPY": provider_frame(uptrend())}
    rec, provider = analyze(frames, settings_for(), subtype=AnalysisUseCase.OPEN_POSITIONS)
    assert rec.skip is True and rec.skip_reason == "symbol_stopped_trading"
    assert rec.signal == OrderRecommendation.HOLD and rec.confidence == 0.0
    assert rec.expected_profit_percent == 0.0
    assert rec.current_price == pytest.approx(long_dip()[-1])
    assert [c[0] for c in provider.calls] == ["AAA", "SPY"]
    assert len(warnings) == 1
    assert "AAA" in warnings[0] and "symbol_stopped_trading" in warnings[0]
    assert "2024-05-31" in warnings[0] and "..2024-06-14" in warnings[0]
    # The engine's manage pass drops it (no row, no action) and carries on.
    assert _recommendation_to_expert_recommendation(
        rec, expert_instance_id=1, symbol="AAA", as_of=AS_OF, allow_hold=True,
        subtype=AnalysisUseCase.OPEN_POSITIONS) is None


def test_symbol_delisted_before_the_whole_window_is_still_skipped(warnings):
    """A position held for over a year after its last candle: nothing in the fetch window, but
    an older history exists (probe), so it stopped trading rather than never being cached."""
    frames = {"AAA": provider_frame(long_dip(), end="2023-01-31"), "SPY": provider_frame(uptrend())}
    rec, provider = analyze(frames, settings_for(), honour=True,
                            subtype=AnalysisUseCase.OPEN_POSITIONS)
    assert rec.skip_reason == "symbol_stopped_trading"
    assert [c[0] for c in provider.calls] == ["AAA", "AAA", "SPY"]
    assert "2023-01-31" in warnings[0]


@pytest.mark.parametrize("subtype", [AnalysisUseCase.OPEN_POSITIONS, None,
                                     AnalysisUseCase.ENTER_MARKET])
@pytest.mark.parametrize("spy_end", ["2024-05-31", "2024-06-13"])
def test_stale_symbol_with_stale_spy_aborts(spy_end, subtype):
    """Manage and entry pass alike: a stale symbol is skipped only against a current SPY. When
    SPY is stale too, the provider is not serving the data session and the run aborts."""
    frames = {"AAA": provider_frame(long_dip(), end="2024-05-31"),
              "SPY": provider_frame(uptrend(), end=spy_end)}
    with pytest.raises(FMPHistoryCacheMiss, match="missing data, not a symbol that stopped"):
        analyze(frames, settings_for(), subtype=subtype)


@pytest.mark.parametrize("subtype", [None, AnalysisUseCase.ENTER_MARKET])
def test_stale_symbol_in_the_entry_pass_without_spy_aborts(subtype):
    with pytest.raises(FMPHistoryCacheMiss, match="Missing OHLCV history: SPY"):
        analyze({"AAA": provider_frame(long_dip(), end="2024-05-31")}, settings_for(),
                subtype=subtype, default_spy=False)


@pytest.mark.parametrize("subtype", [None, AnalysisUseCase.ENTER_MARKET])
@pytest.mark.parametrize("end", ["2024-05-31", "2023-01-31"])
def test_stale_symbol_in_the_entry_pass_is_skipped_with_spy_current(subtype, end, warnings):
    """SIM (Grupo Simec ADR), goal2027 pb-small / pb-mid (2026-12-09): no bar 2020-04-16..23 nor
    2022-09-29..10-07, so the entry decision on the next bar found its last completed session
    over MAX_STALE_DAYS old and aborted the whole job. With SPY current it is skipped for that
    decision under its OWN reason (not symbol_stopped_trading, which stays the manage pass's)."""
    from app.services.backtest.daily_engine import _recommendation_to_expert_recommendation
    from ba2_experts.PullbackReversion import SKIP_STALE_HISTORY, SKIP_STOPPED_TRADING

    frames = {"AAA": provider_frame(long_dip(), end=end), "SPY": provider_frame(uptrend())}
    rec, provider = analyze(frames, settings_for(), subtype=subtype, honour=True)
    assert rec.skip is True and rec.skip_reason == SKIP_STALE_HISTORY == "stale_history"
    assert rec.skip_reason != SKIP_STOPPED_TRADING
    assert rec.signal == OrderRecommendation.HOLD and rec.confidence == 0.0
    assert rec.expected_profit_percent == 0.0
    assert rec.current_price == pytest.approx(long_dip()[-1])
    assert f"last completed session {end}, data session {SESSION}" in rec.details
    assert "SPY is current" in rec.details
    # The probe runs only when the fetch window holds nothing (2023-01-31); SPY is the reference.
    assert [c[0] for c in provider.calls] == (
        ["AAA", "SPY"] if end == "2024-05-31" else ["AAA", "AAA", "SPY"])
    assert len(warnings) == 1
    for part in ("AAA", "stale_history", f"..{end}", "SPY sessions"):
        assert part in warnings[0], part
    assert _recommendation_to_expert_recommendation(
        rec, expert_instance_id=1, symbol="AAA", as_of=AS_OF, allow_hold=True) is None
    # The open-positions pass is unchanged.
    rec, _ = analyze(frames, settings_for(), subtype=AnalysisUseCase.OPEN_POSITIONS, honour=True)
    assert rec.skip_reason == "symbol_stopped_trading"


def test_stale_symbol_with_corrupt_closes_aborts_in_the_entry_pass():
    frame = provider_frame(long_dip(), end="2024-05-31")
    frame.loc[200, "Close"] = float("nan")
    with pytest.raises(FMPHistoryCacheMiss, match="Corrupt OHLCV history"):
        analyze({"AAA": frame, "SPY": spy_full()}, settings_for())


def test_stale_history_warns_once_per_symbol_per_instance(recorder):
    """A thinly traded symbol stays stale over several consecutive decisions: one WARNING per
    (symbol, instance), DEBUG after; another symbol or another instance warns again."""
    expert = object.__new__(PullbackReversion)
    frames = {"AAA": provider_frame(long_dip(), end="2024-05-31"),
              "BBB": provider_frame(long_dip(), end="2024-05-31"), "SPY": spy_full()}
    friday = AS_OF - timedelta(days=3)
    frames_friday = {**frames, "SPY": frames["SPY"].iloc[:-1]}
    first, _ = analyze(frames_friday, settings_for(), as_of=friday, expert=expert)
    second, _ = analyze(frames, settings_for(), expert=expert)
    assert first.skip_reason == second.skip_reason == "stale_history"
    assert len(recorder.warnings) == 1 and len(recorder.debugs) == 1
    assert "AAA" in recorder.debugs[0] and "stale_history" in recorder.debugs[0]
    analyze(frames, settings_for(), symbol="BBB", expert=expert)            # another symbol
    analyze(frames, settings_for())                                         # another instance
    assert len(recorder.warnings) == 3 and len(recorder.debugs) == 1


# --------------------------------------------------------------------------- recent listings
def recent_listing():
    """120 sessions ending on the decision session: listed around Dec 2023, well inside the
    420-day window that starts 2023-04-21."""
    return provider_frame(long_dip()[-120:])


def spy_full():
    return provider_frame(uptrend())


@pytest.mark.parametrize("gate", ["sma200", "sma200_and_spy"])
def test_recent_listing_is_skipped_like_deterministic_scorer(gate, warnings):
    rec, provider = analyze({"AAA": recent_listing(), "SPY": spy_full()},
                            settings_for(trend_gate=gate))
    assert rec.skip is True
    assert rec.skip_reason == "insufficient_history"
    assert rec.signal == OrderRecommendation.HOLD
    assert rec.confidence == 0.0
    assert rec.expected_profit_percent == 0.0
    assert rec.current_price == pytest.approx(long_dip()[-1])
    assert "Insufficient OHLCV history (120 < 200)" in rec.details
    # The long probe (any row before the window?), then SPY once as the reference: the
    # listing is decided before any gate.
    assert [c[0] for c in provider.calls] == ["AAA", "AAA", "SPY"]
    assert all(c[1]["end_date"] == AS_OF for c in provider.calls)
    # I3: logged, since the backtest drops skips.
    assert len(warnings) == 1
    first = recent_listing()["Date"].iloc[0].date()
    for part in ("AAA", "insufficient_history", f"{first}..2024-06-14", "SPY sessions"):
        assert part in warnings[0], part


def test_listing_day_itself_is_a_recent_listing(warnings):
    """M2: only today's (forming) candle exists: no completed session, still a listing skip."""
    frame = provider_frame([50.0], end="2024-06-17")
    rec, _ = analyze({"AAA": frame, "SPY": spy_full()}, settings_for())
    assert rec.skip is True and rec.skip_reason == "insufficient_history"
    assert rec.current_price == 50.0  # the listing-day candle's OPEN, known at 09:30
    assert "(0 < 200)" in rec.details and "listed on 2024-06-17" in rec.details
    assert len(warnings) == 1
    # Without a sound SPY reference it still aborts.
    with pytest.raises(FMPHistoryCacheMiss, match="Missing OHLCV history: SPY"):
        analyze({"AAA": frame}, settings_for(), default_spy=False)


def test_each_skip_reason_warns_once_per_symbol_per_instance(recorder):
    """Consecutive skipped bars for the same (symbol, reason): one WARNING, then DEBUG. Another
    symbol, another reason, or another instance warns again; the skip itself is unchanged."""
    expert = object.__new__(PullbackReversion)
    frames = {"AAA": recent_listing(), "BBB": recent_listing(), "SPY": spy_full()}
    friday, monday = AS_OF - timedelta(days=3), AS_OF  # two consecutive sessions' decisions
    frames_friday = {k: v.iloc[:-1] for k, v in frames.items()}
    first, _ = analyze(frames_friday, settings_for(), as_of=friday, expert=expert)
    second, _ = analyze(frames, settings_for(), as_of=monday, expert=expert)
    assert first.skip_reason == second.skip_reason == "insufficient_history"
    assert first.raw_outputs == second.raw_outputs == {}
    assert len(recorder.warnings) == 1 and len(recorder.debugs) == 1
    assert "AAA" in recorder.debugs[0] and "insufficient_history" in recorder.debugs[0]
    analyze(frames, settings_for(), symbol="BBB", expert=expert)            # another symbol
    stopped = {"AAA": provider_frame(long_dip(), end="2024-05-31"), "SPY": spy_full()}
    held = AnalysisUseCase.OPEN_POSITIONS
    analyze(stopped, settings_for(), expert=expert, subtype=held)          # another reason
    analyze(stopped, settings_for(), expert=expert, subtype=held)
    analyze(frames, settings_for())                                         # another instance
    assert len(recorder.warnings) == 4 and len(recorder.debugs) == 2
    assert PullbackReversion._skips_logged is None  # never shared through the class


def test_a_skip_leaves_the_backtest_ledger_untouched():
    from app.services.backtest.daily_engine import _recommendation_to_expert_recommendation
    rec, _ = analyze({"AAA": recent_listing(), "SPY": spy_full()}, settings_for())
    assert _recommendation_to_expert_recommendation(
        rec, expert_instance_id=1, symbol="AAA", as_of=AS_OF, allow_hold=True) is None


@pytest.mark.parametrize("spy, match", [
    (provider_frame(uptrend()[-150:]), "benchmark always has history"),        # SPY short
    (provider_frame(uptrend()[-250:]), "provider does not cover the window"),  # warmup short
    (None, "Missing OHLCV history: SPY"),
])
def test_recent_listing_needs_a_sound_spy_reference(spy, match):
    frames = {"AAA": recent_listing()}
    if spy is not None:
        frames["SPY"] = spy
    with pytest.raises(FMPHistoryCacheMiss, match=match):
        analyze(frames, settings_for(), default_spy=False)


@pytest.mark.parametrize("honour", [False, True])
def test_gap_from_before_the_window_deep_into_it_is_a_gap_not_a_listing(honour):
    """History until 2023-03-31, nothing again until 2023-10-02: a provider honouring
    start_date only shows the part that resumes deep inside the window, which alone looks
    like a listing. The long probe finds the older rows, so it is skipped as a GAP."""
    old = provider_frame(_wiggle(80, 100, 300), end="2023-03-31")
    resumed = provider_frame(long_dip()[-185:])
    assert resumed["Date"].iloc[0].date() == date(2023, 10, 2)
    frames = {"AAA": pd.concat([old, resumed], ignore_index=True), "SPY": spy_full()}
    # Honouring start_date, only the probe can see it; serving everything, the fetch does.
    match = "before the window start" if honour else "history starts on 2022"
    rec, provider = analyze(frames, settings_for(), honour=honour)
    assert rec.skip is True and rec.skip_reason == "history_gap"
    assert match in rec.details
    assert [c[0] for c in provider.calls] == (["AAA", "AAA", "SPY"] if honour else ["AAA", "SPY"])


def test_recent_listing_with_corrupt_closes_aborts():
    frame = recent_listing()
    frame.loc[10, "Close"] = float("nan")
    with pytest.raises(FMPHistoryCacheMiss, match="Corrupt OHLCV history"):
        analyze({"AAA": frame, "SPY": spy_full()}, settings_for())


# --------------------------------------------------------------------------- settings
def test_settings_definitions_defaults_and_choices():
    defs = PullbackReversion.get_settings_definitions()
    assert set(defs) == set(PullbackReversion._SETTING_KEYS)
    defaults = {k: v["default"] for k, v in defs.items()}
    assert defaults == {"direction": "long", "trend_gate": "sma200", "rsi_period": 2,
                        "entry_threshold": 5.0, "exit_mode": "sma5", "rsi_exit": 70.0}
    assert defs["direction"]["valid_values"] == list(DIRECTIONS)
    assert defs["trend_gate"]["valid_values"] == list(TREND_GATES)
    assert defs["exit_mode"]["valid_values"] == list(EXIT_MODES)
    for spec in defs.values():
        assert spec["required"] is True and spec["type"] in ("str", "int", "float")
        assert spec["description"]
    # The defaults are a valid configuration of the pure function.
    assert pure(long_dip(), defaults)["action"] == "entry"


# --------------------------------------------------------------------------- live == backtest
def _live_expert(monkeypatch, frames, subtype=None, quote=DECISION_PRICE, quotes=None):
    """Live: the decision price is the ACCOUNT quote (``_get_current_price``); the bundle's
    bar-based ``price_at_date`` must never be read."""
    monkeypatch.setattr(MODULE, "_utc_now", lambda: AS_OF)
    captured, statuses = [], []
    monkeypatch.setattr(MODULE, "add_instance", lambda row: captured.append(row))
    monkeypatch.setattr(MODULE, "update_instance", lambda row: statuses.append(row.status))

    def no_bar_price(symbol, as_of):
        pytest.fail(f"live read price_at_date({symbol}, {as_of}) instead of the account quote")

    bundle = SimpleNamespace(ohlcv=lambda: FakeOHLCV(frames), price_at_date=no_bar_price)
    expert = object.__new__(PullbackReversion)
    expert.id = 1
    expert.logger = SimpleNamespace(error=lambda *a, **kw: pytest.fail(str(a)))
    expert._live_providers = lambda: bundle
    expert._resolve_settings = lambda keys: settings_for()

    def account_quote(symbol):
        if quotes is not None:
            quotes.append(symbol)
        return quote

    expert._get_current_price = account_quote
    analysis = SimpleNamespace(id=10, subtype=subtype, status=None, state={})
    expert.run_analysis("AAA", analysis)
    return analysis, captured, statuses


def test_live_run_analysis_persists_the_backtest_decision(monkeypatch):
    frames = {"AAA": with_today(provider_frame(long_dip()), 500.0), "SPY": spy_full()}
    analysis, captured, _ = _live_expert(monkeypatch, frames)
    rec, _ = analyze(frames, settings_for())
    row = captured[0]
    assert row.recommended_action == rec.signal == OrderRecommendation.BUY
    assert row.confidence == rec.confidence
    assert row.price_at_date == rec.current_price
    assert row.expected_profit_percent == 0.0
    assert row.data["PullbackReversion"] == rec.raw_outputs
    assert analysis.state == {"PullbackReversion": rec.raw_outputs}


def test_live_stores_the_account_quote_not_the_last_completed_close(monkeypatch):
    """Live passes the wall clock as ``as_of`` for the SESSION rule, but the stored price is the
    account quote (``_decision_price`` with as_of None), never the bundle's bar-based read."""
    frames = {"AAA": with_today(provider_frame(long_dip()), 500.0), "SPY": spy_full()}
    quotes = []
    _, captured, _ = _live_expert(monkeypatch, frames, quote=187.5, quotes=quotes)
    assert quotes == ["AAA"]
    assert captured[0].price_at_date == 187.5 != pytest.approx(long_dip()[-1])
    assert captured[0].recommended_action == OrderRecommendation.BUY


def test_live_without_an_account_quote_skips_instead_of_storing_a_bar_close(monkeypatch):
    from ba2_common.core.types import MarketAnalysisStatus
    from ba2_experts.PullbackReversion import SKIP_NO_PRICE
    frames = {"AAA": with_today(provider_frame(long_dip()), 500.0), "SPY": spy_full()}
    analysis, captured, statuses = _live_expert(monkeypatch, frames, quote=None)
    assert captured == []
    assert analysis.status == statuses[-1] == MarketAnalysisStatus.SKIPPED
    assert analysis.state["skipped"] is True and analysis.state["skip_reason"] == SKIP_NO_PRICE
    assert "AAA" in analysis.state["skip_message"]


# --------------------------------------------------------------------------- decision price
def test_signal_stays_on_completed_bars_while_the_stored_price_is_the_decision_price():
    """Owner decision (Q-PB): the RSI/SMA gates read the completed daily bars; only the STORED
    price is the decision-time price, as every other expert stores it."""
    settings = settings_for()
    cheap, _ = analyze({"AAA": provider_frame(long_dip())}, settings, price=10.0)
    rich, _ = analyze({"AAA": provider_frame(long_dip())}, settings, price=900.0)
    assert cheap.raw_outputs == rich.raw_outputs == {**pure(long_dip(), settings),
                                                     "session": LAST_SESSION}
    assert cheap.signal == rich.signal == OrderRecommendation.BUY
    assert (cheap.current_price, rich.current_price) == (10.0, 900.0)


def test_intraday_clock_stores_the_accounts_decision_price():
    """On an intraday clock the seam asks the run's account (the close of the latest ENDED bar)."""
    from ba2_common.core.knowability import intraday_decisions
    stamp = datetime(2024, 6, 18, 10, 0, tzinfo=timezone.utc)   # engine stamp: 10:00 New York
    frame = with_today(provider_frame(long_dip(), end="2024-06-17"), 999.0, day="2024-06-18")
    provider = FakeOHLCV({"AAA": frame, "SPY": provider_frame(uptrend(), end="2024-06-17")})
    bundle = bundle_for(provider, price=None)
    asked = []

    class Account:
        def get_instrument_current_price(self, symbol):
            asked.append(symbol)
            return 183.0

    expert = object.__new__(PullbackReversion)
    expert._decision_account_cache = (bundle, Account())
    with intraday_decisions(True):
        rec = expert.analyze_as_of(stamp, BacktestContext(
            providers=bundle, settings=settings_for(), extra={"symbol": "AAA"}))
    assert asked == ["AAA"]
    assert rec.signal == OrderRecommendation.BUY and rec.raw_outputs["session"] == "2024-06-17"
    assert rec.current_price == 183.0


def test_no_decision_price_skips_the_symbol_with_its_own_reason(warnings):
    """An intraday tick with no ended bar for the symbol (the account's NoDecisionPrice, turned into
    None by the seam): skipped for this decision, logged, never persisted, never a bar close."""
    from app.services.backtest.daily_engine import _recommendation_to_expert_recommendation
    from ba2_common.core.knowability import NoDecisionPrice, intraday_decisions
    from ba2_experts.PullbackReversion import SKIP_NO_PRICE

    provider = FakeOHLCV({"AAA": provider_frame(long_dip()), "SPY": provider_frame(uptrend())})
    bundle = bundle_for(provider, price=None)

    class Account:
        def get_instrument_current_price(self, symbol):
            raise NoDecisionPrice(f"no bar of {symbol} has ended")

    expert = object.__new__(PullbackReversion)
    expert._decision_account_cache = (bundle, Account())
    for subtype in (None, AnalysisUseCase.OPEN_POSITIONS):
        with intraday_decisions(True):
            rec = expert.analyze_as_of(AS_OF, BacktestContext(
                providers=bundle, settings=settings_for(), subtype=subtype, extra={"symbol": "AAA"}))
        assert rec.skip is True and rec.skip_reason == SKIP_NO_PRICE == "no_price"
        assert rec.signal == OrderRecommendation.HOLD and rec.confidence == 0.0
        assert rec.current_price is None
        assert "no decision price" in rec.details
        assert _recommendation_to_expert_recommendation(
            rec, expert_instance_id=1, symbol="AAA", as_of=AS_OF, allow_hold=True,
            subtype=subtype) is None
    assert len(warnings) == 1 and "AAA" in warnings[0] and "no_price" in warnings[0]


def test_daily_clock_without_a_decision_price_skips_too():
    rec, _ = analyze({"AAA": provider_frame(long_dip())}, settings_for(), price=None)
    assert rec.skip is True and rec.skip_reason == "no_price" and rec.current_price is None


def test_live_bar_d_reads_the_same_session_as_the_backtest_bar_d():
    """Parity: backtest daily bar D (midnight UTC) and the live decision during N(D) read D."""
    frames = {"AAA": with_today(provider_frame(long_dip()), 500.0)}
    bt, _ = analyze(frames, settings_for(), as_of=datetime(2024, 6, 14, tzinfo=timezone.utc))
    live, _ = analyze(frames, settings_for(), as_of=AS_OF)  # Monday 09:30, N(Friday)
    assert bt.raw_outputs == live.raw_outputs


@pytest.mark.parametrize("frames, reason, subtype", [
    ({"AAA": provider_frame(long_dip()[-120:]), "SPY": provider_frame(_wiggle(100, 200))},
     "insufficient_history", AnalysisUseCase.ENTER_MARKET),
    ({"AAA": provider_frame(long_dip(), end="2024-05-31"), "SPY": provider_frame(_wiggle(100, 200))},
     "symbol_stopped_trading", AnalysisUseCase.OPEN_POSITIONS),
    ({"AAA": provider_frame(long_dip(), end="2024-05-31"), "SPY": provider_frame(_wiggle(100, 200))},
     "stale_history", AnalysisUseCase.ENTER_MARKET),
])
def test_live_run_analysis_skips_like_deterministic_scorer(monkeypatch, frames, reason, subtype):
    from ba2_common.core.types import MarketAnalysisStatus
    analysis, captured, statuses = _live_expert(monkeypatch, frames, subtype=subtype)
    rec, _ = analyze(frames, settings_for(), subtype=subtype)
    assert captured == []  # no recommendation row, as DeterministicScorer
    assert analysis.status == MarketAnalysisStatus.SKIPPED
    assert statuses[-1] == MarketAnalysisStatus.SKIPPED
    assert analysis.state == {"skipped": True, "skip_reason": reason,
                              "skip_message": rec.details}


def test_live_entry_analysis_of_a_stale_symbol_with_stale_spy_fails_instead_of_skipping(
        monkeypatch):
    from ba2_common.core.types import MarketAnalysisStatus
    frames = {"AAA": provider_frame(long_dip(), end="2024-05-31"),
              "SPY": provider_frame(uptrend(), end="2024-06-13")}
    monkeypatch.setattr(MODULE, "_utc_now", lambda: AS_OF)
    monkeypatch.setattr(MODULE, "add_instance", lambda row: pytest.fail("no row expected"))
    monkeypatch.setattr(MODULE, "update_instance", lambda row: None)
    expert = object.__new__(PullbackReversion)
    expert.id = 1
    errors = []
    expert.logger = SimpleNamespace(error=lambda *a, **kw: errors.append(a))
    expert._live_providers = lambda: SimpleNamespace(ohlcv=lambda: FakeOHLCV(frames))
    expert._resolve_settings = lambda keys: settings_for()
    analysis = SimpleNamespace(id=10, subtype=AnalysisUseCase.ENTER_MARKET, status=None, state={})
    expert.run_analysis("AAA", analysis)
    assert analysis.status == MarketAnalysisStatus.FAILED and errors
    assert "missing data, not a symbol that stopped" in analysis.state["error"]


# --------------------------------------------------------------------------- registration
def test_registered_in_ba2_experts_and_the_backtest_handler():
    import ba2_experts
    from app.services.backtest import daily_backtest_handler as handler
    assert ba2_experts.get_expert_class("PullbackReversion") is PullbackReversion
    assert PullbackReversion in ba2_experts.experts
    assert handler._SUPPORTED_EXPERTS["PullbackReversion"] == "ba2_experts.PullbackReversion"
    module = importlib.import_module(handler._SUPPORTED_EXPERTS["PullbackReversion"])
    assert getattr(module, "PullbackReversion") is PullbackReversion


def test_derived_warmup_covers_the_fetch_window():
    """I2: the handler's own bars->days conversion of the class's warmup serves the whole
    fetch window (lookback + listing slack) from the first bar; the table agrees with the
    class, since derive_warmup_days falls back to it on an import failure."""
    from app.services.backtest import daily_backtest_handler as handler
    bars = PullbackReversion.BACKTEST_WARMUP_BARS
    assert handler._EXPERT_WARMUP_BARS["PullbackReversion"] == bars
    days = handler.derive_warmup_days([{"class": "PullbackReversion"}])
    assert days == int(bars * handler._BARS_TO_CALDAYS) + 10
    assert days >= FETCH_DAYS == LOOKBACK_DAYS + MODULE.LISTING_SLACK_DAYS


def _live_registry_file():
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "ba2_trade_platform" / "modules" / "experts" / "__init__.py"
        if candidate.is_file():
            return candidate
    pytest.fail("ba2_trade_platform/modules/experts/__init__.py not found above this test")


def test_live_registry_does_not_list_it():
    """Research-only, like ETFTrend. Read the source (importing it pulls TradingAgents/langchain):
    the names in the ``_build_experts_list`` return list ARE the live ``experts`` list."""
    path = _live_registry_file()
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    build = next(n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == "_build_experts_list")
    returned = next(n for n in ast.walk(build) if isinstance(n, ast.Return))
    names = {elt.id for elt in returned.value.elts}
    assert {"TradingAgents", "DeterministicScorer"} <= names  # non-vacuous
    assert "PullbackReversion" not in names
    assert "PullbackReversion" not in source
    assert not (path.parent / "PullbackReversion.py").exists()  # no alias shim either


def test_a_symbol_without_a_bar_on_spys_last_session_is_skipped_under_the_spy_gate():
    """A halted symbol (GSK, 2022-07-19..21) must not abort the run: under sma200_and_spy the
    stock and SPY cannot be read on one session, so the symbol is skipped for that decision."""
    from ba2_experts.PullbackReversion import SKIP_NO_SESSION_BAR

    halted = provider_frame(long_dip()).iloc[:-2].reset_index(drop=True)
    frames = {"AAA": halted, "SPY": provider_frame(uptrend())}
    rec, _ = analyze(frames, settings_for(trend_gate="sma200_and_spy"))
    assert rec.skip is True and rec.skip_reason == SKIP_NO_SESSION_BAR
    # The other gates still evaluate the symbol on its own last bar (unchanged behaviour).
    rec, _ = analyze(frames, settings_for(trend_gate="sma200"))
    assert rec.skip is not True
