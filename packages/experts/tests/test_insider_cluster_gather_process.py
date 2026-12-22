"""Phase 1 Task 6: FMPInsiderClusterBuy _gather/_process split + analyze_as_of parity.

Proves: _process is pure (no provider/DB reads), _gather threads as_of into the
insider provider (no datetime.now() leak; the corrected provider enforces the
filingDate no-lookahead anchor when as_of is set), and analyze_as_of runs the SAME
_gather+_process as the live path (logic-equality is the golden-test contract).

The insider transaction dicts use the dict-format keys the real provider emits
(insider_name / transaction_type / value), reused from the Phase-0
detect_insider_cluster fixtures for value parity.
"""
import contextlib
import importlib
import logging
from datetime import datetime, timezone

import pandas as pd
import pytest

from ba2_experts.FMPInsiderClusterBuy import FMPInsiderClusterBuy
from ba2_common.core.types import OrderRecommendation
from ba2_common.core.backtest_context import BacktestContext, LiveProviderBundle
from ba2_providers.fmp_common import hermetic_fmp_history

NOW = datetime(2026, 6, 13, tzinfo=timezone.utc)
SETTINGS = {"lookback_days": 30, "min_insiders": 3, "min_total_value": 200_000.0,
            "expected_profit_percent": 10.0}

THREE_BUYERS = {
    "start_date": "2026-05-14T00:00:00", "end_date": "2026-06-13T00:00:00",
    "transactions": [
        {"insider_name": "A", "transaction_type": "P-Purchase", "value": 100_000},
        {"insider_name": "B", "transaction_type": "P-Purchase", "value": 100_000},
        {"insider_name": "C", "transaction_type": "P-Purchase", "value": 100_000},
    ],
}
TWO_BUYERS = {
    "start_date": "2026-05-14T00:00:00", "end_date": "2026-06-13T00:00:00",
    "transactions": [
        {"insider_name": "A", "transaction_type": "P-Purchase", "value": 100_000},
        {"insider_name": "B", "transaction_type": "P-Purchase", "value": 100_000},
    ],
}


class FakeInsider:
    def __init__(self, payload):
        self._payload = payload

    def get_insider_transactions(self, symbol, end_date, lookback_days=None,
                                 as_of=None, format_type="dict", **kw):
        return self._payload


class FakeOHLCV:
    def get_ohlcv_data(self, symbol, end_date=None, lookback_days=7, interval="1d"):
        return pd.DataFrame({"Close": [100.0]})


def _provider_resolver(insider_payload):
    insider = FakeInsider(insider_payload)
    ohlcv = FakeOHLCV()
    return lambda cat, name, **kw: {"insider": insider, "ohlcv": ohlcv}[cat]


def _expert():
    e = FMPInsiderClusterBuy.__new__(FMPInsiderClusterBuy)
    e.id = 1
    e._gather_symbol = "AAPL"
    e._gather_lookback_days = 30
    return e


def test_process_buy_on_three_buyer_cluster():
    e = _expert()
    bundle = e._gather(LiveProviderBundle(_provider_resolver(THREE_BUYERS)), as_of=NOW)
    rec = e._process(bundle, SETTINGS, as_of=NOW)
    assert rec.signal == OrderRecommendation.BUY
    assert rec.confidence > 55.0
    assert rec.current_price == 100.0
    assert rec.expected_profit_percent == 10.0
    # cluster carried in raw_outputs for live state persistence
    assert rec.raw_outputs["cluster"]["buyer_count"] == 3
    assert rec.raw_outputs["cluster"]["buy_value"] == 300_000


def test_process_hold_below_min_insiders():
    """Only 2 distinct buyers => no cluster => HOLD, confidence 10, expected_profit 0."""
    e = _expert()
    bundle = e._gather(LiveProviderBundle(_provider_resolver(TWO_BUYERS)), as_of=NOW)
    rec = e._process(bundle, SETTINGS, as_of=NOW)
    assert rec.signal == OrderRecommendation.HOLD
    assert rec.confidence == 10.0
    assert rec.expected_profit_percent == 0.0
    assert rec.raw_outputs["cluster"]["buyer_count"] == 2


def test_gather_threads_as_of_into_provider():
    """_gather must pass as_of (and lookback) to the insider provider, not datetime.now()."""
    captured = {}

    class Spy(FakeInsider):
        def get_insider_transactions(self, symbol, end_date, lookback_days=None,
                                     as_of=None, format_type="dict", **kw):
            captured["as_of"] = as_of
            captured["end_date"] = end_date
            captured["lookback_days"] = lookback_days
            return super().get_insider_transactions(
                symbol, end_date, lookback_days=lookback_days,
                as_of=as_of, format_type=format_type)

    spy = Spy(THREE_BUYERS)
    e = _expert()
    e._gather(LiveProviderBundle(
        lambda c, n, **k: spy if c == "insider" else FakeOHLCV()), as_of=NOW)
    assert captured["as_of"] == NOW          # as_of threaded for the filingDate anchor
    assert captured["end_date"] == NOW       # as_of -> end_date (cached_get alias)
    assert captured["lookback_days"] == 30   # gather-time fetch window


class BadInsider(FakeInsider):
    """The provider's error answer: text, not a transaction dict."""
    def get_insider_transactions(self, *a, **k):
        return "Error fetching insider transactions: boom"


def _bad_bundle():
    return LiveProviderBundle(lambda c, n, **k: BadInsider(None) if c == "insider" else FakeOHLCV())


@pytest.mark.parametrize("as_of", [None, NOW])
def test_an_error_answer_fails_the_gather_it_is_not_an_empty_cluster(as_of):
    """UGI, 2026-12-01: an exhausted 429 was read as "no insider bought" and stored as a COMPLETED HOLD."""
    with pytest.raises(ValueError, match="AAPL.*boom"):
        _expert()._gather(_bad_bundle(), as_of=as_of)


def test_a_failed_fetch_marks_the_live_analysis_failed_and_stores_no_recommendation(monkeypatch):
    from types import SimpleNamespace
    from ba2_common.core.types import MarketAnalysisStatus
    mod = importlib.import_module("ba2_experts.FMPInsiderClusterBuy")
    stored = []
    monkeypatch.setattr(mod, "add_instance", lambda obj, *a, **k: stored.append(obj))
    monkeypatch.setattr(mod, "update_instance", lambda *a, **k: None)
    e = _expert()
    e.logger = logging.getLogger("test")
    monkeypatch.setattr(e, "_resolve_settings", lambda keys: dict(SETTINGS), raising=False)
    monkeypatch.setattr(e, "_live_providers", _bad_bundle, raising=False)
    monkeypatch.setattr(e, "_use_case_of", lambda ma: None, raising=False)
    monkeypatch.setattr(e, "_analysis_capture", lambda *a, **k: contextlib.nullcontext(), raising=False)
    ma = SimpleNamespace(id=1, status=None, state=None, symbol="AAPL")
    with pytest.raises(ValueError, match="unavailable"):       # recorded, then re-raised to the worker
        e.run_analysis("AAPL", ma)
    assert ma.status == MarketAnalysisStatus.FAILED and "unavailable" in ma.state["error"] and stored == []


def test_a_hermetic_backtest_keeps_its_empty_cluster():
    e = _expert()
    with hermetic_fmp_history():
        bundle = e._gather(_bad_bundle(), as_of=NOW)
    assert bundle["insider_data"] == {"transactions": [], "start_date": "", "end_date": ""}
    rec = e._process(bundle, SETTINGS, as_of=NOW)
    assert rec.signal == OrderRecommendation.HOLD


def test_analyze_as_of_equals_live_process():
    """analyze_as_of(now) drives the same _gather+_process as _process(_gather(live, None))."""
    e = _expert()
    ctx = BacktestContext(
        providers=LiveProviderBundle(_provider_resolver(THREE_BUYERS)),
        settings=SETTINGS, as_of=NOW, extra={"symbol": "AAPL"})
    rec_asof = e.analyze_as_of(NOW, ctx)

    # "live" path with as_of=None against the same fake providers, then pin the same now
    bundle_live = e._gather(LiveProviderBundle(_provider_resolver(THREE_BUYERS)), as_of=None)
    rec_live = e._process(bundle_live, SETTINGS, as_of=NOW)

    assert rec_asof.almost_equals(rec_live)
    assert rec_asof.signal == OrderRecommendation.BUY
    assert rec_asof.details == rec_live.details


def test_analyze_as_of_sets_gather_lookback_from_settings():
    """analyze_as_of must resolve the gather-time lookback from context.settings BEFORE _gather."""
    captured = {}

    class Spy(FakeInsider):
        def get_insider_transactions(self, symbol, end_date, lookback_days=None,
                                     as_of=None, format_type="dict", **kw):
            captured["lookback_days"] = lookback_days
            return super().get_insider_transactions(
                symbol, end_date, lookback_days=lookback_days,
                as_of=as_of, format_type=format_type)

    spy = Spy(THREE_BUYERS)
    e = FMPInsiderClusterBuy.__new__(FMPInsiderClusterBuy)
    e.id = 1
    # deliberately do NOT pre-set _gather_lookback_days; analyze_as_of must set it
    ctx = BacktestContext(
        providers=LiveProviderBundle(lambda c, n, **k: spy if c == "insider" else FakeOHLCV()),
        settings={**SETTINGS, "lookback_days": 45}, as_of=NOW, extra={"symbol": "AAPL"})
    e.analyze_as_of(NOW, ctx)
    assert captured["lookback_days"] == 45


# --------------------------------------------------------------------------- #
# expected_profit_mode='model' (ba2_experts.analyst_target_model, opt-in, default off)
# --------------------------------------------------------------------------- #
def _reported(ttm_eps, base_eps, quarters=9):
    """Newest-first reported quarters for the point-in-time 'reported' method: 4 quarters at
    ttm_eps then base_eps (growth = ttm_eps / base_eps)."""
    return ([{"report_date": "2026-06-10", "reported_eps": ttm_eps, "time": "bmo"}] * 4
            + [{"report_date": "2025-06-10", "reported_eps": base_eps, "time": "bmo"}] * (quarters - 4))


class FakeDetails:
    def __init__(self, earnings=None, estimates=None):
        self._earnings = earnings if earnings is not None else _reported(1.2, 1.0)
        self._estimates = estimates if estimates is not None else [
            {"estimated_eps_avg": 5.0}, {"estimated_eps_avg": 6.0}]

    def get_past_earnings(self, symbol, frequency, end_date, lookback_periods, format_type, **kw):
        return {"earnings": self._earnings}

    def get_earnings_estimates(self, symbol, frequency, as_of_date, lookback_periods, format_type, **kw):
        return {"estimates": self._estimates}


def _model_provider(insider_payload, **details_kwargs):
    insider, ohlcv, details = FakeInsider(insider_payload), FakeOHLCV(), FakeDetails(**details_kwargs)
    return lambda c, n, **k: {"insider": insider, "ohlcv": ohlcv, "fundamentals_details": details}[c]


def test_process_model_mode_replaces_the_flat_constant():
    e = _expert()
    settings = {**SETTINGS, "expected_profit_mode": "model", "model_target_method": "reported"}
    e._gather_expected_profit_mode = "model"
    e._gather_model_target_method = "reported"
    bundle = e._gather(LiveProviderBundle(_model_provider(THREE_BUYERS)), as_of=NOW)
    rec = e._process(bundle, settings, as_of=NOW)
    assert rec.signal == OrderRecommendation.BUY
    # current_price=100, TTM 4.8 vs prior 4.0 -> growth 1.2 -> target 120 -> +20%
    assert rec.expected_profit_percent == pytest.approx(20.0)


def test_process_model_mode_falls_back_to_flat_percent_when_uncomputable():
    e = _expert()
    settings = {**SETTINGS, "expected_profit_mode": "model", "model_target_method": "reported"}
    e._gather_expected_profit_mode = "model"
    e._gather_model_target_method = "reported"
    bundle = e._gather(
        LiveProviderBundle(_model_provider(THREE_BUYERS, earnings=_reported(0.9, 1.0))),
        as_of=NOW)  # shrinking EPS -- no bullish target
    rec = e._process(bundle, settings, as_of=NOW)
    assert rec.expected_profit_percent == 10.0  # SETTINGS' flat expected_profit_percent


def test_process_model_mode_respects_max_expected_profit_percent_cap():
    e = _expert()
    settings = {**SETTINGS, "expected_profit_mode": "model", "max_expected_profit_percent": 5.0,
                "model_target_method": "reported"}
    e._gather_expected_profit_mode = "model"
    e._gather_model_target_method = "reported"
    bundle = e._gather(LiveProviderBundle(_model_provider(THREE_BUYERS)), as_of=NOW)  # uncapped +20%
    rec = e._process(bundle, settings, as_of=NOW)
    assert rec.expected_profit_percent == pytest.approx(5.0)


def test_process_model_mode_only_applies_on_a_real_cluster():
    """A HOLD (no cluster) must stay expected_profit=0 even in 'model' mode -- the model
    should never be consulted for a symbol that isn't actually a BUY."""
    e = _expert()
    settings = {**SETTINGS, "expected_profit_mode": "model", "model_target_method": "reported"}
    e._gather_expected_profit_mode = "model"
    e._gather_model_target_method = "reported"
    bundle = e._gather(LiveProviderBundle(_model_provider(TWO_BUYERS)), as_of=NOW)
    rec = e._process(bundle, settings, as_of=NOW)
    assert rec.signal == OrderRecommendation.HOLD
    assert rec.expected_profit_percent == 0.0


def test_static_mode_is_still_the_default_and_ignores_estimator_data():
    """Default settings (no expected_profit_mode key) must behave exactly as before this
    feature existed -- the flat constant, untouched."""
    e = _expert()
    e._gather_expected_profit_mode = "static"
    bundle = e._gather(LiveProviderBundle(_provider_resolver(THREE_BUYERS)), as_of=NOW)
    rec = e._process(bundle, SETTINGS, as_of=NOW)
    assert rec.expected_profit_percent == 10.0


def test_gather_does_not_fetch_estimator_inputs_when_mode_is_not_model():
    class ExplodingDetails(FakeDetails):
        def get_earnings_estimates(self, *a, **k):
            raise AssertionError("estimator inputs fetched even though mode != 'model'")

    e = _expert()
    e._gather_expected_profit_mode = "static"
    provider = lambda c, n, **k: {"insider": FakeInsider(THREE_BUYERS), "ohlcv": FakeOHLCV(),
                                  "fundamentals_details": ExplodingDetails()}[c]
    bundle = e._gather(LiveProviderBundle(provider), as_of=NOW)
    assert "estimator_inputs" not in bundle
