"""Single backtest screener universe = per-bar metric_store gate (no static-union lookahead).

Replaces the retired ScreenerHistoryCache static-union path: a single BT with
``universe.mode=='screener'`` now (1) uses the metric_store symbol UNION as the candidate
``enabled_instruments`` and (2) sets ``screener_runtime`` so the engine gates entries PER BAR via
``metric_store.screen_universe_as_of`` (point-in-time). This test proves both, and that a name
which only qualifies LATE is NOT admitted on an early bar (the lookahead the old union path had).
"""
import pandas as pd
import pytest

from ba2_providers.screener import metric_store as ms
from app.services.backtest.daily_backtest_handler import (
    _build_config,
    _metric_store_settings,
)
from app.services.backtest.daily_engine import _screened_symbols_for_bar
from datetime import datetime, timezone


def _build_store(tmp_path) -> str:
    """Tiny 2-symbol store: A qualifies on both scan dates; B only on the LATE one (mcap jumps)."""
    rows = [
        # date, symbol, market_cap, price, volume, relative_volume, price_drop_pct, weinstein_stage
        {"date": "2024-01-01", "symbol": "A", "market_cap": 2e9, "price": 50, "volume": 1e6,
         "relative_volume": 1.5, "price_drop_pct": 0.0, "weinstein_stage": 2, "sector": "X", "close": 50},
        {"date": "2024-02-01", "symbol": "A", "market_cap": 2e9, "price": 52, "volume": 1e6,
         "relative_volume": 1.5, "price_drop_pct": 0.0, "weinstein_stage": 2, "sector": "X", "close": 52},
        {"date": "2024-01-01", "symbol": "B", "market_cap": 5e8, "price": 10, "volume": 1e6,
         "relative_volume": 1.5, "price_drop_pct": 0.0, "weinstein_stage": 2, "sector": "X", "close": 10},
        {"date": "2024-02-01", "symbol": "B", "market_cap": 2e9, "price": 12, "volume": 1e6,
         "relative_volume": 1.5, "price_drop_pct": 0.0, "weinstein_stage": 2, "sector": "X", "close": 12},
    ]
    store = str(tmp_path / "ms")
    ms.write_partitions(store, pd.DataFrame(rows))
    ms.clear_store_memo()
    return store


def test_metric_store_settings_maps_and_filters_keys():
    # Strips the screener_ prefix and keeps the recognized subset. float_min/float_max ARE
    # supported (point-in-time free-float gate); price_drop_days IS supported (the optimizable
    # lookback window Y that selects the precomputed price_drop_pct_<Y> column). Unknown keys drop.
    out = _metric_store_settings({
        "screener_market_cap_min": 1e9,
        "market_cap_max": 0,
        "screener_price_drop_days": 5,   # supported -> mapped (lookback window)
        "screener_float_min": 1e6,       # supported -> mapped
        "screener_float_max": 5e8,       # supported -> mapped
        "sort_metric": "market_cap",
        "unknown_key": 1,                # unsupported -> dropped
        "missing": None,                 # None -> dropped
    })
    assert out == {"market_cap_min": 1e9, "market_cap_max": 0, "sort_metric": "market_cap",
                   "price_drop_days": 5, "float_min": 1e6, "float_max": 5e8}


def test_single_bt_screener_union_runtime_and_no_lookahead(tmp_path):
    store = _build_store(tmp_path)
    payload = {
        "backtest_id": 1,
        "start_date": "2024-01-01",
        "end_date": "2024-03-01",
        "experts": ["FMPRating"],
        "initial_capital": 100000.0,
        "commission": 1.0,
        "slippage": 0.0,
        "fill_model": "next_bar_open",
        "seed": 42,
        "universe": {
            "mode": "screener",
            "screener_store": store,
            "screener_settings": {"market_cap_min": 1e9},
        },
    }
    cfg = _build_config(payload)

    # (1) candidate universe = the store's symbol UNION (superset; engine loads OHLCV for all).
    assert cfg["enabled_instruments"] == ["A", "B"]

    # (2) screener_runtime wired for the per-bar gate (mapped, unprefixed settings).
    rt = cfg["screener_runtime"]
    assert rt is not None
    assert rt["store"] == store
    assert rt["settings"] == {"market_cap_min": 1e9}
    assert rt["cadence_days"] == 7

    # (3) NO lookahead: B only qualifies on 2024-02-01, so an early bar must NOT admit it.
    early = _screened_symbols_for_bar(rt, datetime(2024, 1, 15, tzinfo=timezone.utc), None, intraday=False)
    late = _screened_symbols_for_bar(rt, datetime(2024, 2, 15, tzinfo=timezone.utc), None, intraday=False)
    assert "A" in early and "B" not in early   # was admitted by the old static-union (the bug)
    assert "A" in late and "B" in late

    # (3b) The same on the INTRADAY clock, plus its scan-visibility rule: a scan dated S holds the close of
    # S, so it is visible only once every session dated <= S has FINISHED. B's scan is dated 2024-02-01:
    # not visible at a 10:00 decision on 02-01 itself (the session is still open), visible the next day.
    same_day = _screened_symbols_for_bar(rt, datetime(2024, 2, 1, 10, 0, tzinfo=timezone.utc), None, intraday=True)
    next_day = _screened_symbols_for_bar(rt, datetime(2024, 2, 2, 10, 0, tzinfo=timezone.utc), None, intraday=True)
    assert "A" in same_day and "B" not in same_day
    assert "A" in next_day and "B" in next_day
    # ...and on the DAILY clock the scan dated on the decision day IS visible (unchanged behaviour).
    daily_same = _screened_symbols_for_bar(rt, datetime(2024, 2, 1, tzinfo=timezone.utc), None, intraday=False)
    assert "B" in daily_same
    # early intraday bar (before any B scan): still no lookahead
    early_i = _screened_symbols_for_bar(rt, datetime(2024, 1, 15, 10, 0, tzinfo=timezone.utc), None, intraday=True)
    assert "B" not in early_i


def test_screener_mode_defaults_to_store_dir(tmp_path, monkeypatch):
    """Omitting universe.screener_store now DEFAULTS to SCREENER_STORE_DIR (where
    build-screener-metrics writes), so a single screener BT 'just works' against the built store
    without the caller passing the path."""
    store = _build_store(tmp_path)
    import ba2_common.config as _cfg
    monkeypatch.setattr(_cfg, "SCREENER_STORE_DIR", store)
    payload = {
        "backtest_id": 2, "start_date": "2024-01-01", "end_date": "2024-03-01",
        "experts": ["FMPRating"], "initial_capital": 100000.0, "commission": 1.0,
        "slippage": 0.0, "fill_model": "next_bar_open", "seed": 42,
        "universe": {"mode": "screener", "screener_settings": {"market_cap_min": 1e9}},  # no store
    }
    cfg = _build_config(payload)
    assert cfg["enabled_instruments"] == ["A", "B"]            # resolved from the default store
    assert cfg["screener_runtime"]["store"] == store


def test_screener_mode_missing_store_dir_errors(tmp_path, monkeypatch):
    """If neither an explicit store nor the default dir exists, fail with an actionable message."""
    import ba2_common.config as _cfg
    monkeypatch.setattr(_cfg, "SCREENER_STORE_DIR", str(tmp_path / "does-not-exist"))
    payload = {
        "backtest_id": 2, "start_date": "2024-01-01", "end_date": "2024-03-01",
        "experts": ["FMPRating"], "initial_capital": 100000.0, "commission": 1.0,
        "slippage": 0.0, "fill_model": "next_bar_open", "seed": 42,
        "universe": {"mode": "screener", "screener_settings": {"market_cap_min": 1e9}},
    }
    with pytest.raises(ValueError, match="metric_store not found"):
        _build_config(payload)


def test_static_mode_unaffected(tmp_path):
    payload = {
        "backtest_id": 3, "start_date": "2024-01-01", "end_date": "2024-03-01",
        "experts": ["FMPRating"], "initial_capital": 100000.0, "commission": 1.0,
        "slippage": 0.0, "fill_model": "next_bar_open", "seed": 42,
        "enabled_instruments": ["AAPL", "MSFT"],
        "universe": {"mode": "static", "symbols": ["AAPL", "MSFT"]},
    }
    cfg = _build_config(payload)
    assert cfg["enabled_instruments"] == ["AAPL", "MSFT"]
    assert cfg["screener_runtime"] is None  # engine gate no-op for static runs


def test_per_bar_gate_filters_on_price_max_point_in_time(tmp_path):
    """The engine's per-bar entry gate applies price_max POINT-IN-TIME: A is priced 120 on the
    Jan scan (gated out) and 80 on the Feb scan (admitted). This is the exact semantics the
    options grid's max-stock-price gate relies on — a stock crossing the cap mid-backtest is
    only excluded while above it."""
    rows = [
        {"date": "2024-01-01", "symbol": "A", "market_cap": 2e9, "price": 120.0, "volume": 1e6,
         "relative_volume": 1.5, "price_drop_pct": 0.0, "weinstein_stage": 2, "sector": "X", "close": 120.0},
        {"date": "2024-02-01", "symbol": "A", "market_cap": 2e9, "price": 80.0, "volume": 1e6,
         "relative_volume": 1.5, "price_drop_pct": 0.0, "weinstein_stage": 2, "sector": "X", "close": 80.0},
    ]
    store = str(tmp_path / "ms")
    ms.write_partitions(store, pd.DataFrame(rows))
    ms.clear_store_memo()

    rt = {"store": store, "settings": {"price_max": 100.0, "max_stocks": 10000},
          "cadence_days": 7}
    cache = {}
    # Bar between the two scans resolves to the Jan scan (price 120 > 100): gated out.
    assert _screened_symbols_for_bar(rt, datetime(2024, 1, 15, tzinfo=timezone.utc), cache, intraday=False) == []
    # Bar after the Feb scan (price 80 <= 100): admitted again.
    assert _screened_symbols_for_bar(rt, datetime(2024, 2, 15, tzinfo=timezone.utc), cache, intraday=False) == ["A"]
    # INTRADAY clock: the Feb 1 scan (price 80) is not visible during Feb 1 itself, so a 10:00 decision that
    # day still resolves to the Jan scan (price 120: gated out); the next day it is admitted.
    icache = {}
    assert _screened_symbols_for_bar(rt, datetime(2024, 2, 1, 10, 0, tzinfo=timezone.utc), icache, intraday=True) == []
    assert _screened_symbols_for_bar(rt, datetime(2024, 2, 2, 10, 0, tzinfo=timezone.utc), icache, intraday=True) == ["A"]


def _weekly_store(tmp_path) -> str:
    """Weekly Saturday scans 2026-01-03 .. 2026-06-27, four symbols that all pass empty settings."""
    rows = []
    for d in pd.date_range("2026-01-03", "2026-06-27", freq="7D").strftime("%Y-%m-%d"):
        for i, s in enumerate(("AAA", "BBB", "CCC", "DDD")):
            rows.append({"date": d, "symbol": s, "market_cap": 2e9 + i * 1e9, "price": 20.0 + i,
                         "close": 20.0 + i, "volume": 1e6, "relative_volume": 1.5,
                         "price_drop_pct": 5.0, "weinstein_stage": 2.0, "momentum_12_1": 0.1,
                         "sector": "T"})
    store = str(tmp_path / "s")
    ms.write_partitions(store, pd.DataFrame(rows))
    ms.clear_store_memo()
    return store


@pytest.mark.parametrize("intraday", [False, True])
def test_daily_engine_reader_shares_the_staleness_rule(tmp_path, intraday):
    """The per-bar engine gate refuses a stale store with the SAME rule every metric_store reader uses
    (``ms.check_scan_freshness``, 3bb23e69): inside the 14-day grace window it screens, past it it raises
    ``MetricStoreStaleError``. Moved here from packages/providers/tests/test_metric_store_read_staleness.py,
    which cannot import the backend."""
    rt = {"store": _weekly_store(tmp_path), "settings": {}}
    assert _screened_symbols_for_bar(rt, datetime(2026, 6, 30, 10, 0), None, intraday=intraday) != []
    # Monday 09:35 right after the Saturday scan (2026-06-27): visible, never stale
    assert _screened_symbols_for_bar(rt, datetime(2026, 6, 29, 9, 35), None, intraday=intraday) != []
    with pytest.raises(ms.MetricStoreStaleError):
        _screened_symbols_for_bar(rt, datetime(2026, 9, 26, 10, 0), None, intraday=intraday)
    assert _screened_symbols_for_bar(rt, datetime(2025, 12, 1), None, intraday=intraday) == []
    assert _screened_symbols_for_bar(None, datetime(2026, 9, 26), None, intraday=intraday) is None
