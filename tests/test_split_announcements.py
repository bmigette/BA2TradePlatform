"""One market-wide request a day tells which held symbols split, when, and by how much."""
import threading
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ba2_trade_platform.services import split_announcements as sa

NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
ROWS = [{"date": "2026-11-20", "symbol": "SNDK", "numerator": 8, "denominator": 1},
        {"date": "2026-11-23", "symbol": "BRK-B", "numerator": 1, "denominator": 10},
        {"date": "2026-11-23", "symbol": "BAD", "numerator": 1, "denominator": 0}, {"symbol": "WORSE"}]


@pytest.fixture
def fmp(monkeypatch, tmp_path):
    from ba2_trade_platform import config
    asked = []
    answer = {"rows": ROWS}

    def get(url, params, **kw):
        asked.append((params["from"], params["to"]))
        if isinstance(answer["rows"], Exception):
            raise answer["rows"]
        return SimpleNamespace(json=lambda: answer["rows"])
    monkeypatch.setattr(config, "CACHE_FOLDER", str(tmp_path))
    monkeypatch.setattr("ba2_providers.fmp_common.fmp_http_get", get)
    monkeypatch.setattr(sa, "get_app_setting", lambda name: "x")
    sa.reset_state()
    yield SimpleNamespace(asked=asked, answer=answer)
    sa.reset_state()


def due(now):
    sa.refresh_if_due(now)
    for t in threading.enumerate():
        if t.name == "split-announcements":
            t.join(10)


def test_one_request_a_day_for_the_whole_market(fmp):
    assert sa.events(["SNDK"]) == {}
    for hours in (0, 1, 5):
        due(NOW + timedelta(hours=hours))
    assert fmp.asked == [("2026-11-08", "2026-12-02")]
    assert sa.events(["SNDK", "BRK.B", "BAD", "AAPL"]) == {"SNDK": {date(2026, 11, 20): 8.0}, "BRK.B": {date(2026, 11, 23): 0.1}}
    due(NOW + timedelta(days=1))
    assert len(fmp.asked) == 2


def test_a_restart_reads_the_stored_answer(fmp):
    due(NOW)
    sa.reset_state()
    due(NOW + timedelta(hours=1))
    assert len(fmp.asked) == 1 and sa.events(["SNDK"]) == {"SNDK": {date(2026, 11, 20): 8.0}}


def test_a_failure_keeps_what_is_known_and_waits(fmp):
    due(NOW)
    fmp.answer["rows"] = RuntimeError("down")
    tomorrow = NOW + timedelta(days=1)
    due(tomorrow)
    due(tomorrow + timedelta(minutes=5))
    assert len(fmp.asked) == 2 and sa.events(["SNDK"])
    fmp.answer["rows"] = ROWS
    due(tomorrow + timedelta(minutes=16))
    assert len(fmp.asked) == 3


def test_without_a_key_nothing_is_asked(fmp, monkeypatch):
    monkeypatch.setattr(sa, "get_app_setting", lambda name: None)
    due(NOW)
    assert fmp.asked == []
