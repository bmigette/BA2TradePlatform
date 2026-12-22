"""A FAILED FMP call must never read as "FMP has no data" (2026-12-22).

``fmpsdk`` swallows timeouts, connection errors, HTML 5xx bodies and JSON errors and returns ``None``;
it returns ``[]`` itself for a genuinely empty body. ``fmp_list_call`` used to map both to ``[]``, and the
direct HTTP readers took an HTTP-200 ``{"Error Message": ...}`` body for "no rows". Callers used that as
data, live memos kept it for hours and prewarm stored it as a permanent "checked, no data" sentinel.
"""
from __future__ import annotations

import importlib
import json
from datetime import date

import pytest

from ba2_providers import fmp_common as fc
from ba2_providers import symbol_info as SI
from ba2_providers import symbol_snapshot as SS
from ba2_providers.screener import metric_store as ms

SCR = importlib.import_module("ba2_providers.StockScreener")

LIMIT = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}


class _Resp:
    status_code = 200
    ok = True

    def __init__(self, body):
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture(autouse=True)
def _virtual_time(monkeypatch, tmp_path):
    """No real waits; clean gate, live memos and cache folder."""
    t = {"now": 0.0}

    def _sleep(s):
        t["now"] += s

    monkeypatch.setattr(fc.time, "sleep", _sleep)
    monkeypatch.setattr(fc, "_now", lambda: t["now"])
    monkeypatch.setattr(fc, "_GATE_UNTIL", 0.0)
    fc._LIVE_BULK_CACHES.clear()
    import ba2_common.config as cfg
    monkeypatch.setattr(cfg, "CACHE_FOLDER", str(tmp_path))
    monkeypatch.setattr(fc, "_HISTORY_MEM_CACHE", fc.TTLCache(86400.0))
    yield t
    fc._LIVE_BULK_CACHES.clear()


@pytest.fixture
def warned(monkeypatch):
    seen = []
    from ba2_common.logger import logger
    real = logger.warning
    monkeypatch.setattr(logger, "warning", lambda msg, *a, **k: (seen.append(str(msg)), real(msg, *a, **k))[1])
    return seen


# ------------------------------------------------------------------------------ fmp_list_call
def test_none_is_a_failed_call_retried_then_raised():
    calls, sleeps = [], []
    with pytest.raises(fc.FMPNoAnswer):
        fc.fmp_list_call(lambda: calls.append(1), symbol="AAPL", endpoint="income_statement",
                         delays=(15, 30, 60), sleep=sleeps.append)
    assert len(calls) == 2 and sleeps == [5]


def test_none_then_a_list_recovers():
    answers = iter([None, [{"a": 1}]])
    assert fc.fmp_list_call(lambda: next(answers), sleep=lambda s: None) == [{"a": 1}]


def test_an_empty_list_is_still_no_data_at_once():
    calls = []
    assert fc.fmp_list_call(lambda: calls.append(1) or [], sleep=lambda s: None) == []
    assert len(calls) == 1


def test_prewarm_never_stores_a_failure_as_the_no_data_sentinel(tmp_path):
    path = tmp_path / "fmp_history" / "income_statement_annual__AAA.json"
    with fc.frozen_ttl_cache(), fc.persist_empty_sentinel():
        with pytest.raises(fc.FMPError):
            fc.fmp_history_disk_cached("income_statement_annual", "AAA", lambda: fc.fmp_list_call(lambda: None))
        assert not path.exists()
        # a genuinely empty body is still the sentinel
        assert fc.fmp_history_disk_cached("income_statement_annual", "AAA",
                                          lambda: fc.fmp_list_call(lambda: [])) == []
    assert json.loads(path.read_text()) == []


# ------------------------------------------------------------------------------ fmp_json_call
def test_json_call_retries_a_rate_limit_body():
    answers = iter([_Resp(LIMIT), _Resp([{"a": 1}])])
    assert fc.fmp_json_call(lambda: next(answers), expect=list) == [{"a": 1}]


def test_json_call_retries_an_undecodable_body_then_raises():
    calls = []
    with pytest.raises(fc.FMPError, match="not JSON"):
        fc.fmp_json_call(lambda: calls.append(1) or _Resp(ValueError("html")), expect=list)
    assert len(calls) == 2


def test_json_call_other_error_bodies_raise_at_once():
    calls = []
    with pytest.raises(fc.FMPError, match="Exclusive"):
        fc.fmp_json_call(lambda: calls.append(1) or _Resp({"Error Message": "Exclusive Endpoint"}), expect=dict)
    assert len(calls) == 1


@pytest.mark.parametrize("expect,body,out", [(list, [], []), (list, {}, []), (dict, {}, {}),
                                             ((dict, list), [], [])])
def test_json_call_empty_bodies_are_no_data(expect, body, out):
    assert fc.fmp_json_call(lambda: _Resp(body), expect=expect) == out


def test_json_call_refuses_an_unexpected_shape():
    with pytest.raises(fc.FMPError, match="unexpected"):
        fc.fmp_json_call(lambda: _Resp({"foo": 1}), expect=list)


# ------------------------------------------------------------------------------ symbol_info
def test_a_throttled_split_calendar_raises_and_is_not_memoised(monkeypatch):
    monkeypatch.setattr(SI, "fmp_http_get", lambda *a, **k: _Resp(LIMIT))
    with pytest.raises(fc.FMPError):
        SI.fetch_splits("k", "AAPL")
    good = {"symbol": "AAPL", "historical": [{"date": "2020-08-31", "numerator": 4, "denominator": 1}]}
    monkeypatch.setattr(SI, "fmp_http_get", lambda *a, **k: _Resp(good))
    assert [s.ratio for s in SI.parse_splits(SI.fetch_splits("k", "AAPL"))] == [4.0]


def test_a_throttled_split_calendar_reaches_the_topup_guard_as_failed(monkeypatch):
    prov_cls = importlib.import_module("ba2_providers.ohlcv.FMPOHLCVProvider").FMPOHLCVProvider
    p = object.__new__(prov_cls)
    p.api_key = "k"
    monkeypatch.setattr(SI, "fmp_http_get", lambda *a, **k: _Resp(LIMIT))
    assert p._topup_split_calendar("AAPL", "1d") == (None, True)


@pytest.mark.parametrize("fetch", [lambda: SI.fetch_dividends("k", "AAPL"),
                                   lambda: SI.fetch_price_history("k", "AAPL", date(2026, 1, 1), date(2026, 2, 1))])
def test_the_other_symbol_info_reads_raise_too(monkeypatch, fetch):
    monkeypatch.setattr(SI, "fmp_http_get", lambda *a, **k: _Resp(LIMIT))
    with pytest.raises(fc.FMPError):
        fetch()


def test_a_symbol_without_splits_is_still_no_data(monkeypatch):
    monkeypatch.setattr(SI, "fmp_http_get", lambda *a, **k: _Resp({}))
    assert SI.parse_splits(SI.fetch_splits("k", "AAPL")) == []


def test_a_failed_profile_is_not_memoised_as_unknown(monkeypatch):
    monkeypatch.setattr(SS.fmpsdk, "company_profile", lambda apikey, symbol: None)
    with pytest.raises(fc.FMPError):
        SI.fetch_profile("k", "XLK")
    monkeypatch.setattr(SS.fmpsdk, "company_profile", lambda apikey, symbol: [{"isEtf": True}])
    assert SI.fetch_profile("k", "XLK") == {"isEtf": True}


# ------------------------------------------------------------------------------ StockScreener
@pytest.fixture
def screener(monkeypatch):
    monkeypatch.setattr(SCR, "get_app_setting", lambda *a, **k: "test")
    return SCR.StockScreener({})


def _serve(monkeypatch, body, calls=None):
    def _get(url, *a, **k):
        if calls is not None:
            calls.append(url)
        return _Resp(body)
    monkeypatch.setattr(fc, "fmp_http_get", _get)


def _bars(sym):
    d = date.today().isoformat()
    return {"symbol": sym, "historical": [{"date": d, "close": 1.0, "volume": 5}]}


def test_screener_history_error_body_is_a_failed_chunk_not_empty_history(screener, monkeypatch):
    _serve(monkeypatch, LIMIT)
    assert screener._fetch_history_bulk(["AAA", "BBB"], 30) == {}
    assert screener._hist["chunks_failed"] == 1 and sorted(screener._hist["failed_symbols"]) == ["AAA", "BBB"]
    _serve(monkeypatch, {"historicalStockList": [_bars("AAA"), _bars("BBB")]})
    out = screener._fetch_history_bulk(["AAA", "BBB"], 30)
    assert len(out["AAA"]) == len(out["BBB"]) == 1


def test_screener_omitted_symbol_is_remembered_minutes_not_hours(screener, monkeypatch):
    calls = []
    _serve(monkeypatch, {"historicalStockList": [_bars("AAA"), {"symbol": "CCC", "historical": []}]}, calls)
    screener._fetch_history_bulk(["AAA", "BBB", "CCC"], 30)
    screener._fetch_history_bulk(["AAA", "BBB", "CCC"], 30)
    assert len(calls) == 1                                   # the passes of one screen share the answer
    clock = {"now": fc.time.time() + SCR.SCREENER_EMPTY_HISTORY_TTL_S + 1}
    for c in fc._LIVE_BULK_CACHES.values():
        c._clock = lambda: clock["now"]
    out = screener._fetch_history_bulk(["AAA", "BBB", "CCC"], 30)
    assert len(calls) == 2 and "BBB" in calls[1] and "CCC" in calls[1] and "AAA" not in calls[1]
    assert len(out["AAA"]) == 1


def test_screener_quote_error_body_is_a_failed_chunk_and_not_memoised(screener, monkeypatch):
    _serve(monkeypatch, LIMIT)
    failed = []
    assert screener._fetch_quotes_chunked(["AAA"], failed_chunks=failed) == {} and failed == [0]
    _serve(monkeypatch, [{"symbol": "AAA", "price": 2.0}])
    assert screener._fetch_quotes_chunked(["AAA"])["AAA"]["price"] == 2.0


# ------------------------------------------------------------------------------ metric_store
def test_market_cap_error_body_never_records_the_range_as_covered(monkeypatch, warned):
    monkeypatch.setattr(ms, "fmp_http_get", lambda *a, **k: _Resp(LIMIT))
    assert ms.fetch_historical_market_cap("AAA", "k", "2024-01-01", "2024-06-30").empty
    assert ms._read_fetched_from(ms._fund_meta_path(ms._fund_cache_path("market_cap", "AAA"))) is None
    assert any("AAA" in m and "market" in m for m in warned)
    monkeypatch.setattr(ms, "fmp_http_get", lambda *a, **k: _Resp([{"date": "2024-03-01", "marketCap": 7}]))
    assert list(ms.fetch_historical_market_cap("AAA", "k", "2024-01-01", "2024-06-30")) == [7]


def test_float_error_body_never_records_the_range_as_covered(monkeypatch, warned):
    path = ms._fund_cache_path("float", "AAA")
    row = [{"date": "2023-03-01", "floatShares": 5}]
    monkeypatch.setattr(ms, "fmp_http_get", lambda *a, **k: _Resp(row))
    ms.fetch_historical_float("AAA", "k", "2023-01-01", "2023-06-30")
    before = ms._read_meta(ms._fund_meta_path(path))
    monkeypatch.setattr(ms, "fmp_http_get", lambda *a, **k: _Resp(LIMIT))
    out = ms.fetch_historical_float("AAA", "k", "2020-01-01", "2024-06-30")
    assert list(out) == [5]                                  # the cached rows are still served
    assert ms._read_meta(ms._fund_meta_path(path)) == before
    assert any("AAA" in m and "float" in m for m in warned)


def test_an_empty_market_cap_answer_is_still_coverage(monkeypatch):
    monkeypatch.setattr(ms, "fmp_http_get", lambda *a, **k: _Resp([]))
    ms.fetch_historical_market_cap("NONE", "k", "2024-01-01", "2024-06-30")
    assert ms._read_fetched_from(ms._fund_meta_path(ms._fund_cache_path("market_cap", "NONE"))) == "2024-01-01"


# ------------------------------------------------------------------------------ hermetic backtest: unchanged
def test_a_hermetic_run_still_refuses_before_any_call_and_reads_stored_files_as_before(tmp_path):
    d = tmp_path / "fmp_history"
    d.mkdir()
    (d / "income_statement_annual__AAA.json").write_text("[]")
    (d / "income_statement_annual__BBB.json").write_text('[{"date": "2024-12-31"}]')
    calls = []
    with fc.frozen_ttl_cache(), fc.hermetic_fmp_history():
        with pytest.raises(fc.FMPHermeticViolation):
            fc.fmp_list_call(lambda: calls.append(1), endpoint="income_statement")
        with pytest.raises(fc.FMPHermeticViolation):
            fc.fmp_json_call(lambda: fc.fmp_http_get("https://example.invalid", endpoint="x",
                                                     getter=lambda *a, **k: calls.append(1)), expect=list)
        read = lambda s: fc.fmp_history_disk_cached(                                    # noqa: E731
            "income_statement_annual", s, lambda: fc.fmp_list_call(lambda: calls.append(1)))
        assert read("AAA") == [] and read("BBB") == [{"date": "2024-12-31"}]
    assert calls == [] and fc.gate_remaining_seconds() == 0.0


def test_a_lost_quality_stage_stops_asking_a_dead_vendor(screener, monkeypatch):
    asked = []

    def dead(sym):
        asked.append(sym)
        raise fc.FMPNoAnswer(sym)
    monkeypatch.setattr(SCR.wf, "load_statement_rows", dead)
    with pytest.raises(SCR.ScreenerDataError, match="could not be fetched"):
        screener._apply_quality_stage([{"symbol": f"S{i}"} for i in range(100)])
    assert len(asked) <= 11 + 4                             # the 10 % limit plus the workers in flight
