"""Overview "Heatmap" tab: the persistent split-calendar store (``services.split_calendar_store``).

The page load only READS the stored calendars; symbols never checked or last checked more than a day ago are queued for
a background check (FMP's split calendar, on the shared download slots). Every test runs on a temporary cache folder
with a fake FMP: nothing here reaches a network or the real cache folder."""
import json
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from ba2_providers import symbol_info as _symbol_info
from ba2_trade_platform.services import split_calendar_store as st

#: the real function, captured before any test patches it
_ORIGINAL_FETCH_SPLITS = _symbol_info.fetch_splits

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
D1 = date(2026, 11, 2)
D2 = date(2026, 11, 27)


class Log:
    """Stands in for the module logger: records (level, message)."""

    def __init__(self):
        self.records = []

    def _add(self, level, msg, *a, **k):
        self.records.append((level, msg))

    def debug(self, msg, *a, **k):
        self._add("debug", msg)

    def info(self, msg, *a, **k):
        self._add("info", msg)

    def warning(self, msg, *a, **k):
        self._add("warning", msg)

    def error(self, msg, *a, **k):
        self._add("error", msg)

    def warnings(self):
        return [m for lvl, m in self.records if lvl == "warning"]


class FakeFMP:
    """``symbol_info.fetch_splits``: per-symbol payloads, an optional error, an optional gate that holds every call."""

    def __init__(self):
        self.calls = []
        self.days = {}
        self.error = None
        self.gate = None
        self.lock = threading.Lock()

    def __call__(self, api_key, symbol):
        with self.lock:
            self.calls.append(symbol)
        if self.gate is not None:
            assert self.gate.wait(5)
        if self.error is not None:
            raise self.error
        return {"symbol": symbol, "historical": [{"date": d.isoformat(), "numerator": 2, "denominator": 1}
                                                 for d in self.days.get(symbol, [])]}


@pytest.fixture
def clock(monkeypatch):
    box = {"now": NOW}
    monkeypatch.setattr(st, "_utcnow", lambda: box["now"])
    return box


@pytest.fixture
def fmp(monkeypatch):
    from ba2_providers import fmp_common, symbol_info
    fake = FakeFMP()
    monkeypatch.setattr(fmp_common, "_LIVE_BULK_CACHES", {})
    monkeypatch.setattr(symbol_info, "fetch_splits", fake)
    monkeypatch.setattr(st, "get_app_setting", lambda key: "k")
    return fake


@pytest.fixture
def store(tmp_path, monkeypatch, clock, fmp):
    from ba2_trade_platform import config
    monkeypatch.setattr(config, "CACHE_FOLDER", str(tmp_path))
    log = Log()
    monkeypatch.setattr(st, "logger", log)
    st.reset_state()
    st.log = log
    yield st
    if fmp.gate is not None:
        fmp.gate.set()
    assert st.wait_until_idle(5), "a background split check was still running at teardown"
    st.reset_state()


def _seed(tmp_path, symbols):
    path = tmp_path / "heatmap" / "split_calendar.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "symbols": symbols}), encoding="utf-8")
    return path


def _entry(days, checked_at, failed_at=None, failure=None):
    out = {"splits": [d.isoformat() for d in days], "checked_at": checked_at.isoformat()}
    if failed_at is not None:
        out.update(failed_at=failed_at.isoformat(), failure=failure)
    return out


def _check(store, symbols):
    queued = store.queue_due(symbols)
    assert store.wait_until_idle(5)
    return queued


# ---- the page load reads, never fetches ------------------------------------------------------------------------

def test_a_stored_calendar_of_any_age_is_used_without_a_fetch(store, fmp, tmp_path):
    _seed(tmp_path, {"AAPL": _entry([D1], NOW - timedelta(days=9))})
    got = store.split_inputs(["AAPL"])
    assert got.splits == {"AAPL": [D1]} and got.missing == {}
    assert got.checked_at == {"AAPL": NOW - timedelta(days=9)}
    assert fmp.calls == []                                 # reading is not checking


def test_a_never_checked_symbol_is_drawn_as_no_split_and_queued(store, fmp):
    got = store.split_inputs(["MSFT"])
    assert got.splits == {} and got.missing == {} and got.checked_at == {}
    assert got.never_checked == ("MSFT",)
    assert _check(store, ["MSFT"]) == 1
    assert fmp.calls == ["MSFT"]
    after = store.split_inputs(["MSFT"])
    assert after.splits == {"MSFT": []} and after.checked_at == {"MSFT": NOW}


def test_a_symbol_checked_within_a_day_is_not_queued_an_older_one_is(store, fmp, tmp_path):
    _seed(tmp_path, {"FRESH": _entry([D1], NOW - timedelta(hours=23)),
                     "OLD": _entry([D1], NOW - timedelta(hours=25))})
    assert _check(store, ["FRESH", "OLD"]) == 1
    assert fmp.calls == ["OLD"]


def test_a_symbol_queued_or_in_flight_is_not_queued_twice(store, fmp):
    fmp.gate = threading.Event()
    assert store.queue_due(["A"]) == 1
    deadline = time.monotonic() + 5
    while not fmp.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert store.queue_due(["A", "B"]) == 1                # A is in flight, only B is new
    assert store.pending(["A", "B", "C"]) == {"A", "B"}
    fmp.gate.set()
    assert store.wait_until_idle(5)
    assert sorted(fmp.calls) == ["A", "B"]
    assert store.pending(["A", "B"]) == set()


def test_the_folder_is_read_when_called_not_at_import(store, tmp_path, monkeypatch):
    from ba2_trade_platform import config
    other = tmp_path / "other"
    monkeypatch.setattr(config, "CACHE_FOLDER", str(other))
    _check(store, ["MSFT"])
    assert (other / "heatmap" / "split_calendar.json").is_file()


# ---- results: stored, signalled only when the picture changes --------------------------------------------------

def test_a_success_is_stored_and_signals_a_change_only_when_the_dates_differ(store, fmp, clock, tmp_path):
    _seed(tmp_path, {"AAPL": _entry([D1], NOW - timedelta(days=2))})
    store.split_inputs(["AAPL"])
    gen = store.generation()
    fmp.days["AAPL"] = [D1]                                # the same calendar
    _check(store, ["AAPL"])
    assert store.generation() == gen
    stored = json.loads((tmp_path / "heatmap" / "split_calendar.json").read_text(encoding="utf-8"))
    assert stored["symbols"]["AAPL"]["checked_at"] == NOW.isoformat()
    clock["now"] = NOW + timedelta(days=1, minutes=1)
    fmp.days["AAPL"] = [D1, D2]                            # a new split
    _check(store, ["AAPL"])
    assert store.generation() > gen
    assert store.split_inputs(["AAPL"], reload=False).splits == {"AAPL": [D1, D2]}


def test_a_first_check_that_finds_no_split_is_not_a_change(store, fmp):
    gen = store.generation()
    _check(store, ["MSFT"])                                # drawn as "no split" before, and it has none
    assert store.generation() == gen


def test_a_failed_refresh_keeps_the_stored_dates_records_why_and_cools_down(store, fmp, clock, tmp_path,
                                                                            monkeypatch):
    _seed(tmp_path, {"AAPL": _entry([D1], NOW - timedelta(days=3))})
    store.split_inputs(["AAPL"])
    gen = store.generation()
    fmp.error = ConnectionError("429 Too Many Requests for https://x/api?apikey=SECRET123")
    assert _check(store, ["AAPL"]) == 1
    got = store.split_inputs(["AAPL"])
    assert got.splits == {"AAPL": [D1]} and got.missing == {}            # still drawn from the stored calendar
    assert got.checked_at == {"AAPL": NOW - timedelta(days=3)}
    assert store.generation() == gen                                      # nothing on screen changes
    stored = json.loads((tmp_path / "heatmap" / "split_calendar.json").read_text(encoding="utf-8"))["symbols"]["AAPL"]
    assert "ConnectionError" in stored["failure"] and "SECRET123" not in stored["failure"]
    assert stored["failed_at"] == NOW.isoformat()
    warned = store.log.warnings()
    assert len(warned) == 1 and "AAPL" in warned[0] and "SECRET123" not in warned[0]
    assert store.queue_due(["AAPL"]) == 0                                 # cooling down
    clock["now"] = NOW + timedelta(minutes=14)
    assert store.queue_due(["AAPL"]) == 0
    clock["now"] = NOW + timedelta(minutes=16)
    fmp.error = None
    fmp.days["AAPL"] = [D1]
    assert _check(store, ["AAPL"]) == 1
    # the worker's last-resort handler (an error outside the check's own handling) redacts too
    clock["now"] = NOW + timedelta(days=2)

    def broken_record(symbol, days, failure):
        raise RuntimeError("store write failed for https://x/api?apikey=SECRET123")

    monkeypatch.setattr(store, "_record", broken_record)
    assert _check(store, ["AAPL"]) == 1
    errors = [m for lvl, m in store.log.records if lvl == "error"]
    assert len(errors) == 1 and "RuntimeError" in errors[0] and "SECRET123" not in errors[0]


def test_a_first_check_that_fails_makes_the_symbol_missing_and_signals_a_change(store, fmp, clock):
    gen = store.generation()
    fmp.error = TimeoutError("read timed out")
    _check(store, ["NEW"])
    got = store.split_inputs(["NEW"], reload=False)
    assert got.splits == {} and "TimeoutError" in got.missing["NEW"]
    assert "FMP split calendar failed" in got.missing["NEW"]
    assert store.generation() > gen
    assert store.queue_due(["NEW"]) == 0                                  # cooling down
    fmp.error = None
    gen = store.generation()
    clock["now"] = NOW + timedelta(minutes=16)
    _check(store, ["NEW"])
    assert store.split_inputs(["NEW"], reload=False).missing == {}        # the issue goes away: a change
    assert store.generation() > gen


def test_no_fmp_key_is_a_recorded_failure(store, fmp, monkeypatch):
    monkeypatch.setattr(st, "get_app_setting", lambda key: None)
    _check(store, ["NEW"])
    assert "FMP_API_KEY is not configured" in store.split_inputs(["NEW"], reload=False).missing["NEW"]
    assert fmp.calls == []


# ---- the file -----------------------------------------------------------------------------------------------------

def test_a_corrupt_file_is_read_as_empty_warned_once_and_rewritten(store, fmp, tmp_path):
    path = _seed(tmp_path, {})
    path.write_text("{not json", encoding="utf-8")
    assert store.split_inputs(["AAPL"]).splits == {}
    assert store.split_inputs(["AAPL"]).splits == {}
    assert len([w for w in store.log.warnings() if "split_calendar.json" in w]) == 1
    fmp.days["AAPL"] = [D1]
    _check(store, ["AAPL"])
    assert json.loads(path.read_text(encoding="utf-8"))["symbols"]["AAPL"]["splits"] == [D1.isoformat()]


def test_a_malformed_entry_is_dropped_loudly_the_rest_stand(store, tmp_path):
    _seed(tmp_path, {"AAPL": _entry([D1], NOW), "BAD": {"splits": ["not a date"], "checked_at": "x"}})
    got = store.split_inputs(["AAPL", "BAD"])
    assert got.splits == {"AAPL": [D1]} and got.never_checked == ("BAD",)
    assert any("BAD" in w for w in store.log.warnings())


def test_the_store_survives_a_restart(store, fmp, tmp_path):
    fmp.days["AAPL"] = [D1]
    _check(store, ["AAPL"])
    store.reset_state()                                    # a new process: nothing in memory
    got = store.split_inputs(["AAPL"])
    assert got.splits == {"AAPL": [D1]} and got.checked_at == {"AAPL": NOW}
    assert store.queue_due(["AAPL"]) == 0


def test_a_write_keeps_what_another_instance_wrote_meanwhile(store, fmp, tmp_path):
    fmp.days["AAPL"] = [D1]
    _check(store, ["AAPL"])
    path = tmp_path / "heatmap" / "split_calendar.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["symbols"]["XOM"] = _entry([D2], NOW)              # the other instance's check
    path.write_text(json.dumps(doc), encoding="utf-8")
    _check(store, ["MSFT"])
    assert set(json.loads(path.read_text(encoding="utf-8"))["symbols"]) == {"AAPL", "MSFT", "XOM"}
    assert store.split_inputs(["XOM"]).splits == {"XOM": [D2]}


def test_the_write_is_atomic_no_temp_file_left(store, fmp, tmp_path):
    _check(store, ["AAPL"])
    assert sorted(os.listdir(tmp_path / "heatmap")) == ["split_calendar.json"]


# ---- the FMP side -------------------------------------------------------------------------------------------------

def test_a_calendar_already_in_the_fmp_memo_costs_no_request(store, monkeypatch):
    from ba2_providers import symbol_info
    requests = []

    def get_json(path, api_key, symbol, endpoint, extra=None, base=None):
        requests.append(symbol)
        return {"symbol": symbol, "historical": [{"date": D1.isoformat(), "numerator": 2, "denominator": 1}]}

    monkeypatch.setattr(symbol_info, "fetch_splits", _ORIGINAL_FETCH_SPLITS)
    monkeypatch.setattr(symbol_info, "_get_json", get_json)
    symbol_info.fetch_splits("k", "AAPL")                  # what the FMP history provider's refresh does
    _check(store, ["AAPL", "MSFT"])
    assert requests == ["AAPL", "MSFT"]                    # AAPL was not asked again
    assert store.split_inputs(["AAPL"], reload=False).splits == {"AAPL": [D1]}


def test_background_checks_never_exceed_the_shared_download_cap(store, monkeypatch):
    from ba2_trade_platform.services import price_history
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def tracked(key, sym):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return {"historical": []}

    monkeypatch.setattr(_symbol_info, "fetch_splits", tracked)
    symbols = [f"S{i:02d}" for i in range(24)]
    for _ in range(3):                                     # another page is downloading with three of the shared slots
        assert price_history._SLOTS.acquire(timeout=1.0)
    try:
        _check(store, symbols)
    finally:
        for _ in range(3):
            price_history._SLOTS.release()
    assert len(store.split_inputs(symbols, reload=False).checked_at) == 24
    assert state["max"] == 1                               # the one slot left: waited for, never refused


def test_background_checks_leave_half_the_download_slots_to_interactive_reads(store, monkeypatch):
    from ba2_trade_platform.services import price_history
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def tracked(key, sym):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.03)
        with lock:
            state["now"] -= 1
        return {"historical": []}

    monkeypatch.setattr(_symbol_info, "fetch_splits", tracked)
    _check(store, [f"S{i:02d}" for i in range(20)])
    assert state["max"] == store.WORKERS < price_history.MAX_CONCURRENT


# ---- robustness: a dying worker, a failed write ------------------------------------------------------------------

def test_a_worker_that_dies_releases_its_slot_and_the_queue_still_drains(store, fmp, monkeypatch):
    def broken_record(symbol, days, failure):
        raise RuntimeError("store write failed")

    def broken_error(msg, *a, **k):                                       # even the last-resort log call fails
        raise ValueError("logging is broken")

    died = []
    real_record, real_error = store._record, store.log.error
    monkeypatch.setattr(threading, "excepthook", lambda args: died.append(args.exc_type))
    monkeypatch.setattr(store, "_record", broken_record)
    monkeypatch.setattr(store.log, "error", broken_error)
    store.queue_due(["DIES"])
    assert store.wait_until_idle(5)                                       # the worker's count was released
    for t in threading.enumerate():
        if t.name.startswith("heatmap-split-check"):
            t.join(5)
    assert died == [ValueError]                                           # the worker really died
    assert store.pending(["DIES"]) == set() and store._WORKERS["alive"] == 0
    monkeypatch.setattr(store, "_record", real_record)                    # healthy again (never monkeypatch.undo():
    monkeypatch.setattr(store.log, "error", real_error)                   # it would drop the temp cache folder too)
    assert _check(store, ["LATER"]) == 1
    assert store.split_inputs(["LATER"], reload=False).splits == {"LATER": []}


def test_a_write_that_fails_with_a_non_os_error_leaves_no_temp_file(store, tmp_path):
    with store._STATE_LOCK:
        store._MIRROR["BAD"] = store._Entry(splits=None, checked_at=None, failed_at=NOW, failure=object())
    with pytest.raises(TypeError):                                        # json.dump cannot write the object
        store._persist()
    with store._STATE_LOCK:
        store._MIRROR.pop("BAD")
    assert [f for f in os.listdir(tmp_path / "heatmap") if f.endswith(".tmp")] == []
