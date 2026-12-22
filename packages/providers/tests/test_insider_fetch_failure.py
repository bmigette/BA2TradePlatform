"""FMPInsiderProvider: a failed fetch is a failure (UGI, 2026-12-01) and a cut history is visible.

An exhausted 429/5xx fetch became an error STRING the insider expert read as "no transactions" (a
COMPLETED HOLD); an HTTP-200 error page in the middle of the pagination ended the loop and the newest
pages were cached as the complete history; the 2,000-row cap was silent.
"""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest
import requests

from ba2_providers import fmp_common as fc

mod = importlib.import_module("ba2_providers.insider.FMPInsiderProvider")
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
LIMIT = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}


class _Resp:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _page(n, day):
    d = day.date().isoformat()
    return [{"reportingName": f"P{i}", "transactionType": "P-Purchase", "transactionDate": d,
             "filingDate": f"{d} 16:00:00", "securitiesTransacted": 10, "price": 5.0} for i in range(n)]


@pytest.fixture
def provider():
    p = object.__new__(mod.FMPInsiderProvider)
    p.api_key = "test"
    return p


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    import ba2_common.config as cfg
    monkeypatch.setattr(cfg, "CACHE_FOLDER", str(tmp_path))
    monkeypatch.setattr(fc, "_HISTORY_MEM_CACHE", fc.TTLCache(86400.0))
    monkeypatch.setattr(fc.time, "sleep", lambda s: None)
    monkeypatch.setattr(fc, "_gate_arm", lambda d: None)
    # test_hermetic_miss_policy reloads fmp_common: the provider would keep the old exception class
    monkeypatch.setattr(mod, "FMPError", fc.FMPError)
    monkeypatch.setattr(mod, "_CAP_WARNED", set(), raising=False)


@pytest.fixture
def warned(monkeypatch):
    seen = []
    monkeypatch.setattr(mod.logger, "warning", lambda msg, *a, **k: seen.append(str(msg)))
    return seen


def _serve(monkeypatch, page_body):
    """``page_body(page) -> body``; returns the list of asked pages."""
    asked = []

    def _get(url, params=None, **k):
        asked.append(params["page"])
        return _Resp(page_body(params["page"]))
    monkeypatch.setattr(mod, "fmp_http_get", _get)
    return asked


def _read(p, **kw):
    return p.get_insider_transactions("UGI", end_date=NOW, lookback_days=30, format_type="dict", **kw)


def _raise(exc):
    def _get(*a, **k):
        raise exc
    return _get


@pytest.mark.parametrize("make", [
    lambda: fc.FMPError("FMP insider-trading failed after 4 attempts (last: HTTP 429)"),
    lambda: requests.exceptions.HTTPError("403 Client Error")])
def test_a_failed_fetch_raises_it_is_not_an_error_string(provider, monkeypatch, make):
    exc = make()
    monkeypatch.setattr(mod, "fmp_http_get", _raise(exc))
    with pytest.raises(type(exc)):
        _read(provider)
    with pytest.raises(type(exc)):
        provider.get_insider_sentiment("UGI", end_date=NOW, lookback_days=30, format_type="dict")


def test_no_transactions_is_still_an_empty_answer(provider, monkeypatch):
    _serve(monkeypatch, lambda page: [])
    assert _read(provider)["transactions"] == []


def test_an_error_page_mid_pagination_raises_and_caches_nothing(provider, monkeypatch, tmp_path):
    _serve(monkeypatch, lambda page: _page(100, NOW) if page == 0 else LIMIT)
    with fc.frozen_ttl_cache(), fc.persist_empty_sentinel(), pytest.raises(fc.FMPError):
        _read(provider)
    assert not list(tmp_path.rglob("insider_v2__*"))


def test_a_transient_error_page_is_retried(provider, monkeypatch):
    bodies = iter([_page(100, NOW), LIMIT, _page(3, NOW)])
    _serve(monkeypatch, lambda page: next(bodies))
    assert _read(provider)["transaction_count"] == 103


def test_the_shared_history_keeps_its_2000_row_cap_and_says_so_once(provider, monkeypatch, warned, tmp_path):
    asked = _serve(monkeypatch, lambda page: _page(100, NOW - timedelta(days=page)))
    with fc.frozen_ttl_cache():
        _read(provider)
    assert len(asked) == 20                                 # prewarm content unchanged
    assert [m for m in warned if "UGI" in m and "2000" in m] and len(warned) == 1
    provider._fetch_insider_history("UGI")
    assert len(warned) == 1


def test_a_live_read_goes_past_the_cap_only_while_its_window_is_not_covered(provider, monkeypatch, warned):
    # one day per page: 20 pages reach back 19 days, the window needs 30
    asked = _serve(monkeypatch, lambda page: _page(100, NOW - timedelta(days=page)))
    out = _read(provider)
    assert 30 <= len(asked) <= 33 and out["transaction_count"] == 30 * 100 and warned == []


def test_a_live_read_whose_window_is_covered_asks_no_extra_page(provider, monkeypatch, warned):
    asked = _serve(monkeypatch, lambda page: _page(100, NOW - timedelta(days=10 * page)))
    _read(provider)
    assert len(asked) == 20 and warned == []


def test_a_live_read_still_cut_at_its_own_limit_warns(provider, monkeypatch, warned):
    asked = _serve(monkeypatch, lambda page: _page(100, NOW))
    _read(provider)
    assert len(asked) == mod.FMPInsiderProvider._INSIDER_LIVE_MAX_PAGES
    assert len(warned) == 1 and "UGI" in warned[0]
