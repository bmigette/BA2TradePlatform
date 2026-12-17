"""Overview "Heatmap" tab: the persistent reference-close store (``services.reference_close_store``).

A finished session's close never changes, so a stored close is used with no TTL -- across a restart too -- except
when a split that has taken effect is dated after it and the close was read before that split. Every test runs on a
temporary cache folder: nothing here reaches a network or the real cache folder."""
import json
import os
from datetime import date, datetime, timedelta, timezone

import pytest

from ba2_trade_platform.services import reference_close_store as rc

SRC = "fmp:0123456789abcdef"
D1 = date(2026, 11, 27)                         # Friday (half day)
D2 = date(2026, 11, 30)                         # Monday
AFTER_D2 = datetime(2026, 12, 1, 14, 43, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


class Log:
    def __init__(self):
        self.records = []

    def debug(self, msg, *a, **k):
        self.records.append(("debug", msg))

    def info(self, msg, *a, **k):
        self.records.append(("info", msg))

    def warning(self, msg, *a, **k):
        self.records.append(("warning", msg))

    def error(self, msg, *a, **k):
        self.records.append(("error", msg))

    def warnings(self):
        return [m for lvl, m in self.records if lvl == "warning"]


@pytest.fixture
def store(tmp_path, monkeypatch):
    from ba2_trade_platform import config
    monkeypatch.setattr(config, "CACHE_FOLDER", str(tmp_path))
    log = Log()
    monkeypatch.setattr(rc, "logger", log)
    rc.reset_state()
    rc.log = log
    yield rc
    rc.reset_state()


def _path(tmp_path):
    return tmp_path / "heatmap" / "reference_closes.json"


def test_a_stored_close_survives_a_restart_with_no_ttl(store, tmp_path):
    store.put(SRC, {"AAPL": {D1: 278.85, D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    store.reset_state()                                          # a new process: only the file remains
    much_later = NOW + timedelta(days=40)
    assert store.read(SRC, ["AAPL", "MSFT"], {}, much_later) == {"AAPL": {D1.isoformat(): 278.85,
                                                                         D2.isoformat(): 280.1}}


def test_the_file_shape_names_the_source_the_close_when_and_where_from(store, tmp_path):
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="quote")
    doc = json.loads(_path(tmp_path).read_text(encoding="utf-8"))
    assert doc == {"version": 1, "sources": {SRC: {"AAPL": {D2.isoformat(): {
        "close": 280.1, "fetched_at": AFTER_D2.isoformat(), "origin": "quote"}}}}}


def test_a_session_not_finished_when_read_is_never_stored(store):
    during_d2 = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)          # 13:00 ET, the session is open
    store.put(SRC, {"AAPL": {D1: 278.85, D2: 279.0}}, fetched_at=during_d2, origin="history")
    assert store.read(SRC, ["AAPL"], {}, NOW) == {"AAPL": {D1.isoformat(): 278.85}}


def test_non_positive_or_non_finite_closes_are_never_stored(store):
    store.put(SRC, {"AAPL": {D1: 0.0, D2: float("nan")}, "MSFT": {D2: -1.0}}, fetched_at=AFTER_D2, origin="history")
    assert store.read(SRC, ["AAPL", "MSFT"], {}, NOW) == {}


def test_sources_are_kept_apart(store):
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    assert store.read("alpaca_hist:ffff", ["AAPL"], {}, NOW) == {}


def test_a_newer_read_of_the_same_close_replaces_the_older_one(store):
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="quote")
    store.put(SRC, {"AAPL": {D2: 280.2}}, fetched_at=AFTER_D2 + timedelta(hours=1), origin="history")
    store.put(SRC, {"AAPL": {D2: 999.0}}, fetched_at=AFTER_D2 - timedelta(hours=1), origin="history")   # older: loses
    assert store.read(SRC, ["AAPL"], {}, NOW) == {"AAPL": {D2.isoformat(): 280.2}}


# ---- splits ----------------------------------------------------------------------------------------------------

def test_a_split_after_a_stored_close_read_before_the_split_hides_the_closes_before_it(store):
    """A 2:1 split on Monday D2: the closes read on Saturday are on the old basis; D2's own close is not affected."""
    saturday = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    store.put(SRC, {"AAPL": {date(2026, 11, 25): 100.0, D1: 101.0}}, fetched_at=saturday, origin="history")
    store.put(SRC, {"AAPL": {D2: 51.0}}, fetched_at=AFTER_D2, origin="history")
    assert store.read(SRC, ["AAPL"], {"AAPL": [D2]}, NOW) == {"AAPL": {D2.isoformat(): 51.0}}


def test_a_close_read_after_the_split_took_effect_is_used(store):
    store.put(SRC, {"AAPL": {D1: 50.5}}, fetched_at=AFTER_D2, origin="history")     # re-read after the split
    assert store.read(SRC, ["AAPL"], {"AAPL": [D2]}, NOW) == {"AAPL": {D1.isoformat(): 50.5}}


def test_a_split_that_has_not_taken_effect_yet_hides_nothing(store):
    store.put(SRC, {"AAPL": {D1: 101.0}}, fetched_at=AFTER_D2, origin="history")
    announced = date(2026, 12, 15)
    assert store.read(SRC, ["AAPL"], {"AAPL": [announced]}, NOW) == {"AAPL": {D1.isoformat(): 101.0}}


def test_a_split_before_the_stored_close_hides_nothing(store):
    store.put(SRC, {"AAPL": {D2: 51.0}}, fetched_at=AFTER_D2, origin="history")
    assert store.read(SRC, ["AAPL"], {"AAPL": [date(2020, 8, 31)]}, NOW) == {"AAPL": {D2.isoformat(): 51.0}}


# ---- the file ---------------------------------------------------------------------------------------------------

def test_read_without_reload_uses_memory_only(store, tmp_path):
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    doc = json.loads(_path(tmp_path).read_text(encoding="utf-8"))
    doc["sources"][SRC]["XOM"] = {D2.isoformat(): {"close": 120.0, "fetched_at": AFTER_D2.isoformat(),
                                                   "origin": "history"}}
    _path(tmp_path).write_text(json.dumps(doc), encoding="utf-8")       # another instance wrote meanwhile
    assert store.read(SRC, ["XOM"], {}, NOW, reload=False) == {}
    assert store.read(SRC, ["XOM"], {}, NOW) == {"XOM": {D2.isoformat(): 120.0}}


def test_a_write_keeps_what_another_instance_wrote_meanwhile(store, tmp_path):
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    doc = json.loads(_path(tmp_path).read_text(encoding="utf-8"))
    doc["sources"][SRC]["XOM"] = {D2.isoformat(): {"close": 120.0, "fetched_at": AFTER_D2.isoformat(),
                                                   "origin": "history"}}
    _path(tmp_path).write_text(json.dumps(doc), encoding="utf-8")
    store.put(SRC, {"MSFT": {D2: 400.0}}, fetched_at=AFTER_D2, origin="history")
    assert set(json.loads(_path(tmp_path).read_text(encoding="utf-8"))["sources"][SRC]) == {"AAPL", "MSFT", "XOM"}


def test_a_corrupt_file_is_read_as_empty_warned_once_and_rewritten(store, tmp_path):
    _path(tmp_path).parent.mkdir(parents=True)
    _path(tmp_path).write_text("{not json", encoding="utf-8")
    assert store.read(SRC, ["AAPL"], {}, NOW) == {}
    assert store.read(SRC, ["AAPL"], {}, NOW) == {}
    assert len([w for w in store.log.warnings() if "reference_closes.json" in w]) == 1
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    assert json.loads(_path(tmp_path).read_text(encoding="utf-8"))["sources"][SRC]["AAPL"][D2.isoformat()][
        "close"] == 280.1


def test_a_malformed_entry_is_dropped_loudly_the_rest_stand(store, tmp_path):
    _path(tmp_path).parent.mkdir(parents=True)
    good = {"close": 280.1, "fetched_at": AFTER_D2.isoformat(), "origin": "history"}
    _path(tmp_path).write_text(json.dumps({"version": 1, "sources": {SRC: {
        "AAPL": {D2.isoformat(): good}, "BAD": {D2.isoformat(): {"close": "x"}}}}}), encoding="utf-8")
    assert store.read(SRC, ["AAPL", "BAD"], {}, NOW) == {"AAPL": {D2.isoformat(): 280.1}}
    assert any("BAD" in w for w in store.log.warnings())


def test_a_write_that_fails_is_a_warning_and_memory_keeps_the_close(store, tmp_path, monkeypatch):
    def refuse(src, dst):
        raise PermissionError("the file is locked")

    monkeypatch.setattr(rc.os, "replace", refuse)
    monkeypatch.setattr(rc, "_REPLACE_RETRY_S", 0.0)
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    assert store.read(SRC, ["AAPL"], {}, NOW, reload=False) == {"AAPL": {D2.isoformat(): 280.1}}
    assert any("could not write" in w for w in store.log.warnings())
    assert [f for f in os.listdir(tmp_path / "heatmap") if f.endswith(".tmp")] == []


def test_the_write_is_atomic_no_temp_file_left(store, tmp_path):
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    assert sorted(os.listdir(tmp_path / "heatmap")) == ["reference_closes.json"]


def test_closes_older_than_the_keep_window_are_pruned_on_write(store, tmp_path):
    old = date(2024, 12, 31)
    store.put(SRC, {"AAPL": {old: 10.0, D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    assert set(json.loads(_path(tmp_path).read_text(encoding="utf-8"))["sources"][SRC]["AAPL"]) == {D2.isoformat()}


def test_the_folder_is_read_when_called_not_at_import(store, tmp_path, monkeypatch):
    from ba2_trade_platform import config
    other = tmp_path / "other"
    monkeypatch.setattr(config, "CACHE_FOLDER", str(other))
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    assert (other / "heatmap" / "reference_closes.json").is_file()


# ---- pruning, stale temp files, batched writes -----------------------------------------------------------------

def test_a_write_prunes_memory_too_and_drops_symbols_and_sources_left_empty(store):
    old = date(2024, 12, 31)
    store.put("gone:aaaa", {"OLD": {old: 10.0}}, fetched_at=datetime(2025, 1, 2, tzinfo=timezone.utc),
              origin="history")
    store.put(SRC, {"AAPL": {old: 10.0, D2: 280.1}, "DEAD": {old: 5.0}}, fetched_at=AFTER_D2, origin="history")
    assert store.read(SRC, ["AAPL", "DEAD"], {}, NOW, reload=False) == {"AAPL": {D2.isoformat(): 280.1}}
    with store._STATE_LOCK:
        assert "gone:aaaa" not in store._MIRROR and "DEAD" not in store._MIRROR[SRC]


def test_the_first_write_sweeps_temp_files_older_than_an_hour(store, tmp_path):
    import time as _time
    folder = tmp_path / "heatmap"
    folder.mkdir()
    stale, fresh = folder / "reference_closes.json.1.2.tmp", folder / "split_calendar.json.3.4.tmp"
    stale.write_text("x", encoding="utf-8")
    fresh.write_text("x", encoding="utf-8")
    two_hours_ago = _time.time() - 7200
    os.utime(stale, (two_hours_ago, two_hours_ago))
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="history")
    assert not stale.exists() and fresh.exists()          # another instance may be writing the fresh one


def test_a_put_without_persist_is_in_memory_at_once_and_one_flush_writes_it_all(store, tmp_path, monkeypatch):
    writes = []
    real = rc.write_atomically
    monkeypatch.setattr(rc, "write_atomically", lambda *a, **k: writes.append(1) or real(*a, **k))
    for i, sym in enumerate(["A", "B", "C"]):
        store.put(SRC, {sym: {D2: 10.0 + i}}, fetched_at=AFTER_D2, origin="history", persist=False)
    assert store.read(SRC, ["A", "B", "C"], {}, NOW, reload=False) == {
        "A": {D2.isoformat(): 10.0}, "B": {D2.isoformat(): 11.0}, "C": {D2.isoformat(): 12.0}}
    assert writes == [] and not _path(tmp_path).exists()
    store.flush()
    store.flush()                                          # nothing new: no second write
    assert writes == [1]
    assert set(json.loads(_path(tmp_path).read_text(encoding="utf-8"))["sources"][SRC]) == {"A", "B", "C"}


def test_a_flush_that_cannot_write_keeps_the_closes_for_the_next_one(store, tmp_path, monkeypatch):
    def refuse(*a, **k):
        raise PermissionError("the file is locked")

    real = rc.write_atomically
    store.put(SRC, {"A": {D2: 10.0}}, fetched_at=AFTER_D2, origin="history", persist=False)
    monkeypatch.setattr(rc, "write_atomically", refuse)
    store.flush()
    assert any("could not write" in w for w in store.log.warnings())
    monkeypatch.setattr(rc, "write_atomically", real)
    store.flush()
    assert set(json.loads(_path(tmp_path).read_text(encoding="utf-8"))["sources"][SRC]) == {"A"}


def test_quote_closes_are_listed_with_their_origin(store):
    store.put(SRC, {"AAPL": {D1: 278.85}}, fetched_at=AFTER_D2, origin="history")
    store.put(SRC, {"AAPL": {D2: 280.1}}, fetched_at=AFTER_D2, origin="quote")
    assert store.closes_from(SRC, "AAPL", "quote") == {D2.isoformat(): 280.1}
