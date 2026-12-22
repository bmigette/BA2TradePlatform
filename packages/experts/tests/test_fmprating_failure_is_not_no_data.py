"""FMPRating's analyst reads: an HTTP-200 error body is a failure, never "no analyst coverage" (2026-12-22).

Read as ``[]`` it was a decision on missing data live, and prewarm stored it as the permanent
"checked, no data" sentinel every later backtest reads."""
from __future__ import annotations

import importlib
import json
import logging

import pytest

from ba2_providers import fmp_common as fc

mod = importlib.import_module("ba2_experts.FMPRating")
LIMIT = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}


class _Resp:
    def __init__(self, body):
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    import ba2_common.config as cfg
    monkeypatch.setattr(cfg, "CACHE_FOLDER", str(tmp_path))
    monkeypatch.setattr(fc, "_HISTORY_MEM_CACHE", fc.TTLCache(86400.0))
    monkeypatch.setattr(fc.time, "sleep", lambda s: None)
    monkeypatch.setattr(fc, "_gate_arm", lambda d: None)
    for name in ("_GRADES_HISTORICAL_CACHE", "_PRICE_TARGET_HISTORY_CACHE", "_ANALYST_GRADES_CACHE",
                 "_CONSENSUS_CACHE", "_UPGRADE_CACHE"):
        monkeypatch.setattr(mod, name, fc.TTLCache(900))


def _expert():
    e = mod.FMPRating.__new__(mod.FMPRating)
    e._api_key, e.logger = "k", logging.getLogger("t")
    return e


HISTORIES = {
    "grades_historical": lambda: mod.fetch_grades_historical_cached("k", "AAA"),
    "price_target": lambda: mod.fetch_price_target_history_cached("k", "AAA"),
    "analyst_grades": lambda: mod.fetch_analyst_grades_cached("k", "AAA"),
}
LIVE = {
    "consensus": lambda: _expert()._fetch_price_target_consensus("AAA"),
    "upgrades": lambda: _expert()._fetch_upgrade_downgrade("AAA"),
}


def _serve(monkeypatch, *bodies):
    seq = list(bodies)
    monkeypatch.setattr(mod, "fmp_http_get", lambda *a, **k: _Resp(seq.pop(0) if len(seq) > 1 else seq[0]))


@pytest.mark.parametrize("body", [LIMIT, {"Error Message": "Exclusive Endpoint"}, ValueError("<html>")])
@pytest.mark.parametrize("name", sorted({**HISTORIES, **LIVE}))
def test_a_failed_read_raises(name, body, monkeypatch):
    _serve(monkeypatch, body)
    with pytest.raises(ValueError):                        # the callers' existing failure contract
        {**HISTORIES, **LIVE}[name]()


@pytest.mark.parametrize("name", sorted(HISTORIES))
def test_prewarm_never_stores_a_failure_as_no_data(name, monkeypatch, tmp_path):
    path = tmp_path / "fmp_history" / f"{name}__AAA.json"
    _serve(monkeypatch, LIMIT)
    with fc.frozen_ttl_cache(), fc.persist_empty_sentinel():
        with pytest.raises(ValueError):
            HISTORIES[name]()
        assert not path.exists()
        _serve(monkeypatch, [])                            # really no coverage: the sentinel, as before
        assert HISTORIES[name]() == []
    assert json.loads(path.read_text()) == []


@pytest.mark.parametrize("name", sorted(HISTORIES))
def test_a_transient_rate_limit_is_retried(name, monkeypatch):
    rows = [{"date": "2026-01-01"}]
    _serve(monkeypatch, LIMIT, rows)
    assert HISTORIES[name]() == rows


def test_the_live_snapshots_keep_their_answers(monkeypatch):
    _serve(monkeypatch, [{"targetConsensus": 5}])
    assert LIVE["consensus"]() == {"targetConsensus": 5}
    mod._CONSENSUS_CACHE.invalidate("AAA")
    _serve(monkeypatch, [])
    assert LIVE["consensus"]() is None
    _serve(monkeypatch, [{"buy": 1}])
    assert LIVE["upgrades"]() == [{"buy": 1}]


@pytest.mark.parametrize("name", sorted(HISTORIES))
def test_a_hermetic_backtest_reads_the_stored_file_and_never_the_vendor(name, monkeypatch, tmp_path):
    d = tmp_path / "fmp_history"
    d.mkdir()
    (d / f"{name}__AAA.json").write_text('[{"date": "2024-01-01"}]')
    monkeypatch.setattr(mod, "fmp_http_get", lambda *a, **k: pytest.fail("a backtest asked the vendor"))
    with fc.frozen_ttl_cache(), fc.hermetic_fmp_history():
        assert HISTORIES[name]() == [{"date": "2024-01-01"}]
