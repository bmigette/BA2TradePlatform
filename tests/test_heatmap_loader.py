"""Overview "Heatmap" tab: the process-wide background loader (``services.heatmap_loader``) of reference closes and
market caps, and the shared download slots it uses (``services.price_history.background_slot``).

The history provider and FMP ``/quote`` are fakes; the cache folder is a temporary one. Nothing reaches a network."""
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from ba2_trade_platform.services import heatmap_loader as ld
from ba2_trade_platform.services import price_history
from ba2_trade_platform.services import reference_close_store as rc

FMP = "fmp:0123456789abcdef"
ALPACA = "alpaca_hist:fedcba9876543210"
NEWEST = date(2026, 11, 30)                   # Monday: "Today"'s reference during the 1 Dec session
OLDER = date(2026, 11, 20)                    # a week's reference
IN_SESSION = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)      # 10:00 ET, 1 Dec session
NOW = datetime(2026, 12, 1, 15, 5, tzinfo=timezone.utc)


def _epoch(moment: datetime) -> int:
    return int(moment.timestamp())


class Log:
    def __init__(self):
        self.records = []

    def _add(self, level, msg):
        self.records.append((level, msg))

    def debug(self, msg, *a, **k):
        self._add("debug", msg)

    def info(self, msg, *a, **k):
        self._add("info", msg)

    def warning(self, msg, *a, **k):
        self._add("warning", msg)

    def error(self, msg, *a, **k):
        self._add("error", msg)

    def at(self, level):
        return [m for lvl, m in self.records if lvl == level]


class Provider:
    """The account's history provider: ``closes[symbol] = {day: close}``; records ``(symbol, end_date)``; ``errors``
    (a list, consumed one per call) or ``error`` (every call) raise; ``gate`` holds every call."""

    def __init__(self, closes=None):
        self.closes = closes or {}
        self.calls = []
        self.error = None
        self.errors = []
        self.gate = None
        self.lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0
        self.call_times = []

    def get_ohlcv_data(self, symbol, start_date=None, end_date=None, interval="1d"):
        with self.lock:
            self.calls.append((symbol, end_date))
            self.call_times.append(time.monotonic())
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                assert self.gate.wait(5)
            if self.errors:
                raise self.errors.pop(0)
            if self.error is not None:
                raise self.error
            days = sorted(d for d in self.closes.get(symbol, {})
                          if start_date.date() <= d <= end_date.date())
            return pd.DataFrame({"Date": pd.to_datetime([d.isoformat() for d in days], utc=True),
                                 "Close": [self.closes[symbol][d] for d in days]})
        finally:
            with self.lock:
                self.in_flight -= 1


class Quote:
    """FMP ``/quote``: ``rows[fmp symbol] = row``; records each call's symbols; ``error`` raises."""

    def __init__(self):
        self.rows = {}
        self.calls = []
        self.error = None
        self.gate = None

    def __call__(self, api_key, fmp_symbols):
        self.calls.append(list(fmp_symbols))
        if self.gate is not None:
            assert self.gate.wait(5)
        if self.error is not None:
            raise self.error
        return [self.rows[s] for s in fmp_symbols if s in self.rows]


def _row(symbol, cap=1e9, previous_close=None, at=IN_SESSION):
    row = {"symbol": symbol, "marketCap": cap, "timestamp": _epoch(at)}
    if previous_close is not None:
        row["previousClose"] = previous_close
    return row


@pytest.fixture
def world(tmp_path, monkeypatch):
    from ba2_providers import fmp_common
    from ba2_trade_platform import config
    from ba2_trade_platform.services import split_calendar_store
    monkeypatch.setattr(config, "CACHE_FOLDER", str(tmp_path))
    monkeypatch.setattr(fmp_common, "_LIVE_BULK_CACHES", {})
    rc.reset_state()
    ld.reset_state()
    split_calendar_store.reset_state()
    provider = Provider()
    quote = Quote()
    providers = []
    monkeypatch.setattr(price_history, "history_provider", lambda account_id: providers.append(account_id) or provider)
    monkeypatch.setattr(ld, "_quote_rows", quote)
    monkeypatch.setattr(ld, "get_app_setting", lambda key: "k")
    monkeypatch.setattr(ld, "_utcnow", lambda: NOW)
    log = Log()
    monkeypatch.setattr(ld, "logger", log)
    yield provider, quote, log
    if provider.gate is not None:
        provider.gate.set()
    if quote.gate is not None:
        quote.gate.set()
    assert ld.wait_until_idle(10), "a background read was still running at teardown"
    assert split_calendar_store.wait_until_idle(10)
    ld.reset_state()
    rc.reset_state()
    split_calendar_store.reset_state()


def _idle():
    assert ld.wait_until_idle(10)


def _stored(source, symbol):
    return rc.read(source, [symbol], {}, NOW, reload=False).get(symbol, {})


def _wait_for(condition, timeout=5.0):
    ends = time.monotonic() + timeout
    while time.monotonic() < ends:
        if condition():
            return True
        time.sleep(0.01)
    return False


# ---- the shared download slots --------------------------------------------------------------------------------

def test_a_background_slot_waits_for_a_free_shared_slot_instead_of_refusing():
    held = 0
    while price_history._SLOTS.acquire(blocking=False):
        held += 1
    got = threading.Event()

    def background():
        with price_history.background_slot():
            got.set()

    t = threading.Thread(target=background, daemon=True)
    try:
        t.start()
        assert not got.wait(0.3)                    # every shared slot is taken: it waits, nothing is refused
    finally:
        for _ in range(held):
            price_history._SLOTS.release()
    assert got.wait(5)
    t.join(5)


def test_background_work_holds_at_most_its_share_and_interactive_reads_still_find_slots(world, monkeypatch):
    """The heatmap loader and the split checker together never hold more than ``BACKGROUND_SLOTS`` of the shared
    slots; meanwhile an interactive ``fetch_closes`` (Account Growth, label growth, ...) is NOT refused as busy."""
    from ba2_providers import symbol_info
    from ba2_trade_platform.services import split_calendar_store
    provider, _quote, _log = world
    gate = threading.Event()
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def track(fn):
        def wrapped(*a, **k):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            try:
                assert gate.wait(5)
                return fn(*a, **k)
            finally:
                with lock:
                    state["now"] -= 1
        return wrapped

    provider.closes = {f"S{i}": {OLDER: 1.0} for i in range(6)}
    monkeypatch.setattr(provider, "get_ohlcv_data", track(provider.get_ohlcv_data))
    monkeypatch.setattr(symbol_info, "fetch_splits", track(lambda key, sym: {"historical": []}))
    monkeypatch.setattr(split_calendar_store, "get_app_setting", lambda key: "k")
    ld.request_closes([(1, ALPACA, f"S{i}", [OLDER]) for i in range(6)])
    split_calendar_store.queue_due([f"T{i}" for i in range(6)])
    try:
        assert _wait_for(lambda: state["now"] == price_history.BACKGROUND_SLOTS)
        time.sleep(0.2)
        assert state["now"] == price_history.BACKGROUND_SLOTS

        class Quick:
            def get_ohlcv_data(self, symbol, start_date=None, end_date=None, interval="1d"):
                return pd.DataFrame({"Date": pd.to_datetime(["2026-11-20"], utc=True), "Close": [5.0]})

        monkeypatch.setattr(price_history, "_provider", lambda account_id: Quick())
        got = price_history.fetch_closes({1: ["INTERACTIVE"]}, date(2026, 11, 1))   # not "busy"
        assert got == {"INTERACTIVE": {"2026-11-20": 5.0}}
    finally:
        gate.set()
    _idle()
    assert split_calendar_store.wait_until_idle(10)
    assert state["max"] == price_history.BACKGROUND_SLOTS < price_history.MAX_CONCURRENT
    assert all(_stored(ALPACA, f"S{i}") == {OLDER.isoformat(): 1.0} for i in range(6))
    checked = split_calendar_store.split_inputs([f"T{i}" for i in range(6)], reload=False)
    assert len(checked.checked_at) == 6 and checked.missing == {}      # the split checks really ran, on the slots


def test_a_busy_slot_is_waited_for_and_the_symbol_stays_loading(world):
    provider, _quote, _log = world
    provider.closes = {"AAPL": {OLDER: 10.0}}
    held = 0
    while price_history._SLOTS.acquire(blocking=False):
        held += 1
    try:
        ld.request_closes([(1, ALPACA, "AAPL", [OLDER])])
        time.sleep(0.3)
        assert ld.pending_closes([(ALPACA, "AAPL")]) == {(ALPACA, "AAPL")}
        assert ld.close_failures([(ALPACA, "AAPL")]) == {} and provider.calls == []
    finally:
        for _ in range(held):
            price_history._SLOTS.release()
    _idle()
    assert _stored(ALPACA, "AAPL") == {OLDER.isoformat(): 10.0}


# ---- FMP /quote: market caps and the newest reference close in one call -----------------------------------------

def test_one_quote_call_brings_the_market_caps_and_the_newest_close_of_fmp_symbols(world):
    provider, quote, _log = world
    symbols = [f"S{i:02d}" for i in range(92)]
    quote.rows = {s: _row(s, cap=1e9 + i, previous_close=10.0 + i) for i, s in enumerate(symbols)}
    ld.request(closes=[(1, FMP, s, [NEWEST]) for s in symbols], market_caps=symbols)
    _idle()
    assert len(quote.calls) == 1 and sorted(quote.calls[0]) == symbols
    assert provider.calls == []                                           # no history read at all
    assert _stored(FMP, "S05") == {NEWEST.isoformat(): 15.0}
    assert ld.cached_market_caps(["S05", "S91"]) == {"S05": 1e9 + 5, "S91": 1e9 + 91}
    assert rc.closes_from(FMP, "S05", "quote") == {NEWEST.isoformat(): 15.0}


def test_older_reference_closes_are_read_from_history_pinned_to_the_newest_one_still_missing(world):
    provider, quote, _log = world
    quote.rows = {"AAPL": _row("AAPL", previous_close=280.0)}
    provider.closes = {"AAPL": {OLDER: 270.0, NEWEST: 280.0}}
    ld.request_closes([(1, FMP, "AAPL", [OLDER, NEWEST])])
    _idle()
    assert provider.calls == [("AAPL", datetime(2026, 11, 20, 23, 59))]     # pinned: the provider reads its disk
    assert _stored(FMP, "AAPL") == {OLDER.isoformat(): 270.0, NEWEST.isoformat(): 280.0}


def test_more_than_a_hundred_symbols_are_asked_a_hundred_per_call(world):
    _provider, quote, _log = world
    symbols = [f"S{i:03d}" for i in range(150)]
    quote.rows = {s: _row(s) for s in symbols}
    ld.request_market_caps(symbols)
    _idle()
    assert sorted(len(c) for c in quote.calls) == [50, 100]
    assert len(ld.cached_market_caps(symbols)) == 150


def test_a_class_share_is_asked_in_fmps_spelling_and_answered_in_the_callers(world):
    _provider, quote, _log = world
    quote.rows = {"BRK-B": _row("BRK-B", cap=9e11, previous_close=470.0)}
    ld.request(closes=[(1, FMP, "BRK.B", [NEWEST])], market_caps=["BRK.B"])
    _idle()
    assert quote.calls == [["BRK-B"]]
    assert ld.cached_market_caps(["BRK.B"]) == {"BRK.B": 9e11}
    assert _stored(FMP, "BRK.B") == {NEWEST.isoformat(): 470.0}


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize("stamp,read_at,expected", [
    (IN_SESSION, NOW, NEWEST),                                                   # 10:00 / 10:05 ET Tuesday
    (_utc(2026, 12, 1, 14, 30), _utc(2026, 12, 1, 14, 31), NEWEST),              # the opening bell
    (_utc(2026, 11, 27, 17, 0), _utc(2026, 11, 27, 17, 1), date(2026, 11, 25)),  # half day, before 13:00 ET
    # (a) next-day pre-market: the quote still carries yesterday's closing print, FMP may have rolled previousClose
    (_utc(2026, 12, 1, 20, 59), _utc(2026, 12, 2, 13, 0), None),
    (_utc(2026, 12, 1, 21, 0), _utc(2026, 12, 2, 13, 0), None),
    # (b) illiquid: the last trade is from the previous session, read during today's
    (_utc(2026, 11, 30, 20, 0), NOW, None),
    (_utc(2026, 12, 1, 21, 0), _utc(2026, 12, 1, 20, 59, 59), None),             # the closing-bell print itself
    (_utc(2026, 12, 1, 20, 59), _utc(2026, 12, 1, 21, 30), None),                # read after hours
    (_utc(2026, 12, 1, 13, 0), NOW, None),                                       # pre-market stamp
    (_utc(2026, 11, 27, 20, 0), _utc(2026, 11, 28, 15, 0), None),                # read on a Saturday
    (_utc(2026, 11, 25, 20, 0), _utc(2026, 11, 26, 15, 0), None),                # read on Thanksgiving
    (_utc(2026, 11, 27, 17, 59), _utc(2026, 11, 27, 18, 30), None),              # half day, read after its close
])
def test_previous_close_is_taken_only_when_quote_and_read_share_one_open_session(stamp, read_at, expected):
    got = ld.previous_close_session(_row("AAPL", previous_close=100.0, at=stamp), read_at)
    assert got == (None if expected is None else (expected, 100.0))


@pytest.mark.parametrize("row", [
    {"symbol": "AAPL", "previousClose": 100.0},                                     # no timestamp
    {"symbol": "AAPL", "previousClose": 100.0, "timestamp": "yesterday"},
    {"symbol": "AAPL", "previousClose": 0, "timestamp": _epoch(IN_SESSION)},
    {"symbol": "AAPL", "previousClose": float("nan"), "timestamp": _epoch(IN_SESSION)},
    {"symbol": "AAPL", "timestamp": _epoch(IN_SESSION)},
])
def test_an_unusable_previous_close_is_rejected(row):
    assert ld.previous_close_session(row, NOW) is None


def test_a_quote_read_in_next_day_pre_market_is_not_filed_and_the_history_decides(world, monkeypatch):
    provider, quote, _log = world
    monkeypatch.setattr(ld, "_utcnow", lambda: datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc))
    quote.rows = {"AAPL": _row("AAPL", previous_close=999.0, at=datetime(2026, 12, 1, 20, 59, tzinfo=timezone.utc))}
    provider.closes = {"AAPL": {NEWEST: 280.0}}
    ld.request_closes([(1, FMP, "AAPL", [NEWEST])])
    _idle()
    assert _stored(FMP, "AAPL") == {NEWEST.isoformat(): 280.0}


def test_a_history_read_that_disagrees_with_a_quote_close_wins_and_warns_once(world):
    provider, _quote, log = world
    rc.put(FMP, {"AAPL": {OLDER: 280.0, date(2026, 11, 19): 100.0}}, fetched_at=NOW - timedelta(hours=1),
           origin="quote")
    provider.closes = {"AAPL": {date(2026, 11, 13): 260.0, date(2026, 11, 19): 100.2, OLDER: 270.0, NEWEST: 275.0}}
    ld.request_closes([(1, FMP, "AAPL", [date(2026, 11, 13), NEWEST])])       # the read spans OLDER and 19 Nov
    _idle()
    stored = _stored(FMP, "AAPL")
    assert stored[OLDER.isoformat()] == 270.0                                  # 3.6 % apart: history wins
    assert stored["2026-11-19"] == 100.0                                       # 0.2 % apart: the quote stands
    warned = [m for m in log.at("warning") if "AAPL" in m and OLDER.isoformat() in m]
    assert len(warned) == 1
    ld.request_closes([(1, FMP, "AAPL", [date(2026, 11, 12)])])                 # read again: no second warning
    _idle()
    assert len([m for m in log.at("warning") if "AAPL" in m and OLDER.isoformat() in m]) == 1


def test_a_rejected_previous_close_falls_back_to_the_history_read(world):
    provider, quote, _log = world
    quote.rows = {"AAPL": _row("AAPL", previous_close=999.0, at=datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc))}
    provider.closes = {"AAPL": {NEWEST: 280.0}}
    ld.request_closes([(1, FMP, "AAPL", [NEWEST])])
    _idle()
    assert _stored(FMP, "AAPL") == {NEWEST.isoformat(): 280.0}
    assert [s for s, _end in provider.calls] == ["AAPL"]


def test_a_previous_close_of_a_session_nobody_asked_for_is_not_stored(world):
    provider, quote, _log = world
    quote.rows = {"AAPL": _row("AAPL", previous_close=280.0)}                     # NEWEST's close
    provider.closes = {"AAPL": {OLDER: 270.0}}
    ld.request_closes([(1, FMP, "AAPL", [OLDER])])
    _idle()
    assert _stored(FMP, "AAPL") == {OLDER.isoformat(): 270.0}


def test_a_failed_quote_call_sends_the_closes_to_the_history_read_at_once(world):
    provider, quote, _log = world
    quote.error = ConnectionError("429 for https://x/api/v3/quote/AAPL?apikey=SECRET1")
    provider.closes = {"AAPL": {NEWEST: 280.0}}
    ld.request_closes([(1, FMP, "AAPL", [NEWEST])])
    _idle()
    assert _stored(FMP, "AAPL") == {NEWEST.isoformat(): 280.0}


def test_a_source_that_is_not_fmp_never_takes_a_close_from_the_quote(world):
    provider, quote, _log = world
    quote.rows = {"AAPL": _row("AAPL", previous_close=999.0)}
    provider.closes = {"AAPL": {NEWEST: 280.0}}
    ld.request_closes([(1, ALPACA, "AAPL", [NEWEST])])
    ld.request_market_caps(["AAPL"])
    _idle()
    assert _stored(ALPACA, "AAPL") == {NEWEST.isoformat(): 280.0}
    assert rc.closes_from(ALPACA, "AAPL", "history") == {NEWEST.isoformat(): 280.0}


# ---- market caps ------------------------------------------------------------------------------------------------

def test_a_zero_absent_or_non_finite_market_cap_is_named_not_a_number(world):
    _provider, quote, _log = world
    quote.rows = {"SPY": _row("SPY", cap=0), "INF": _row("INF", cap=float("inf"))}
    ld.request_market_caps(["SPY", "GONE", "INF"])
    _idle()
    assert ld.cached_market_caps(["SPY", "GONE", "INF"]) == {}
    assert ld.market_cap_failures(["SPY", "GONE", "INF"]) == {s: "FMP returned no market cap"
                                                              for s in ("SPY", "GONE", "INF")}


def test_a_failed_market_cap_call_is_retried_then_names_its_symbols_redacted(world, monkeypatch):
    _provider, quote, log = world
    monkeypatch.setattr(ld, "RETRY_DELAYS_S", (0.02, 0.04, 0.06))
    quote.error = ConnectionError("429 for https://x/api/v3/quote/AAPL?apikey=SECRET1")
    ld.request_market_caps(["AAPL"])
    _idle()
    assert len(quote.calls) == 4
    why = ld.market_cap_failures(["AAPL"])["AAPL"]
    assert "ConnectionError" in why and "SECRET1" not in why
    assert not any("SECRET1" in m for _lvl, m in log.records)


def test_without_an_fmp_key_the_market_caps_say_so_at_once(world, monkeypatch):
    _provider, quote, _log = world
    monkeypatch.setattr(ld, "get_app_setting", lambda key: None)
    ld.request_market_caps(["AAPL"])
    _idle()
    assert quote.calls == []
    assert "FMP_API_KEY" in ld.market_cap_failures(["AAPL"])["AAPL"]


def test_a_cached_market_cap_is_not_asked_again(world):
    _provider, quote, _log = world
    quote.rows = {"AAPL": _row("AAPL", cap=3e12)}
    ld.request_market_caps(["AAPL"])
    _idle()
    assert ld.request_market_caps(["AAPL"]) == 0
    _idle()
    assert len(quote.calls) == 1


def test_the_quote_round_keeps_the_company_name_beside_the_market_cap(world):
    _provider, quote, _log = world
    quote.rows = {"SLVO": {**_row("SLVO", cap=1.4e8), "name": "  Credit Suisse X-Links Silver ETN "},
                  "BRK-B": {**_row("BRK-B", cap=1e12), "name": "Berkshire Hathaway Inc."},
                  "NONAME": {**_row("NONAME"), "name": "   "}, "NULL": {**_row("NULL"), "name": None}}
    ld.request_market_caps(["SLVO", "BRK.B", "NONAME", "NULL", "GONE"])
    _idle()
    assert len(quote.calls) == 1                                  # no request of its own
    assert ld.cached_names(["SLVO", "BRK.B", "NONAME", "NULL", "GONE"]) == {
        "SLVO": "Credit Suisse X-Links Silver ETN", "BRK.B": "Berkshire Hathaway Inc."}


# ---- the history read ---------------------------------------------------------------------------------------------

def test_a_pinned_read_is_topped_up_by_a_latest_read_only_when_it_lacks_a_close(world):
    provider, _quote, _log = world
    provider.closes = {"AAPL": {OLDER: 1.0, NEWEST: 2.0}, "MSFT": {OLDER: 3.0}}
    real = provider.get_ohlcv_data

    def by_end(symbol, start_date=None, end_date=None, interval="1d"):
        if symbol == "MSFT" and end_date.date() > NEWEST:                    # only a LATEST read finds NEWEST
            provider.closes["MSFT"][NEWEST] = 4.0
        return real(symbol, start_date=start_date, end_date=end_date, interval=interval)

    provider.get_ohlcv_data = by_end
    ld.request_closes([(1, ALPACA, "AAPL", [OLDER, NEWEST]), (1, ALPACA, "MSFT", [OLDER, NEWEST])])
    _idle()
    pinned = datetime(2026, 11, 30, 23, 59)
    assert sorted((s, e == pinned) for s, e in provider.calls) == [("AAPL", True), ("MSFT", False), ("MSFT", True)]
    assert _stored(ALPACA, "MSFT") == {OLDER.isoformat(): 3.0, NEWEST.isoformat(): 4.0}


def test_a_symbol_queued_or_in_flight_is_not_queued_twice_and_every_tab_shares_the_result(world):
    provider, _quote, _log = world
    provider.closes = {"AAPL": {OLDER: 10.0}}
    provider.gate = threading.Event()
    assert ld.request_closes([(1, ALPACA, "AAPL", [OLDER])]) == 1           # tab one
    assert _wait_for(lambda: provider.calls)
    assert ld.request_closes([(2, ALPACA, "AAPL", [OLDER])]) == 0           # tab two, another account, same source
    provider.gate.set()
    _idle()
    assert len(provider.calls) == 1
    assert _stored(ALPACA, "AAPL") == {OLDER.isoformat(): 10.0}


def test_a_failed_read_is_retried_with_backoff_then_named_with_its_redacted_reason(world, monkeypatch):
    provider, _quote, log = world
    monkeypatch.setattr(ld, "RETRY_DELAYS_S", (0.05, 0.1, 0.15))
    provider.error = ConnectionError("GET https://x/api?apikey=SECRET9 failed")
    gen = ld.generation()
    ld.request_closes([(1, ALPACA, "AAPL", [OLDER])])
    assert _wait_for(lambda: len(provider.calls) >= 1)
    assert ld.close_failures([(ALPACA, "AAPL")]) == {}                      # retrying: still loading, not failed
    _idle()
    assert len(provider.calls) == 4                                          # the first read + 3 retries
    gaps = [b - a for a, b in zip(provider.call_times, provider.call_times[1:])]
    assert all(g >= d * 0.9 for g, d in zip(gaps, (0.05, 0.1, 0.15))), gaps
    why = ld.close_failures([(ALPACA, "AAPL")])[(ALPACA, "AAPL")]
    assert "ConnectionError" in why and "SECRET9" not in why
    assert ld.pending_closes([(ALPACA, "AAPL")]) == set()
    assert ld.generation() > gen
    warnings = log.at("warning")
    assert len(warnings) == 1 and "AAPL" in warnings[0]
    assert not any("SECRET9" in m for _lvl, m in log.records)


def test_a_read_that_fails_once_then_succeeds_is_stored_with_no_failure(world, monkeypatch):
    provider, _quote, _log = world
    monkeypatch.setattr(ld, "RETRY_DELAYS_S", (0.02, 0.04, 0.06))
    provider.closes = {"AAPL": {OLDER: 10.0}}
    provider.errors = [TimeoutError("read timed out")]
    ld.request_closes([(1, ALPACA, "AAPL", [OLDER])])
    _idle()
    assert _stored(ALPACA, "AAPL") == {OLDER.isoformat(): 10.0}
    assert ld.close_failures([(ALPACA, "AAPL")]) == {}


def test_an_answer_without_the_close_is_named_at_once_and_not_asked_again_until_the_cooldown(world, monkeypatch):
    provider, _quote, _log = world
    clock = {"now": NOW}
    monkeypatch.setattr(ld, "_utcnow", lambda: clock["now"])
    ld.request_closes([(1, ALPACA, "GONE", [OLDER])])
    _idle()
    assert len(provider.calls) == 2                                          # pinned, then latest: no retries
    assert ld.close_failures([(ALPACA, "GONE")]) == {
        (ALPACA, "GONE"): "the history source has no daily closes for it"}
    assert ld.request_closes([(1, ALPACA, "GONE", [OLDER])]) == 0
    clock["now"] = NOW + timedelta(seconds=ld.FAILURE_COOLDOWN_S + 1)
    assert ld.request_closes([(1, ALPACA, "GONE", [OLDER])]) == 1
    _idle()


def test_a_partial_answer_stores_what_came_and_names_the_rest(world):
    provider, _quote, _log = world
    provider.closes = {"AAPL": {OLDER: 10.0}}
    ld.request_closes([(1, ALPACA, "AAPL", [OLDER, NEWEST])])
    _idle()
    assert _stored(ALPACA, "AAPL") == {OLDER.isoformat(): 10.0}
    assert ld.close_failures([(ALPACA, "AAPL")]) == {
        (ALPACA, "AAPL"): "the history source has no close for 2026-11-30"}


def test_a_result_leaves_pending_only_once_it_is_stored(world, monkeypatch):
    provider, _quote, _log = world
    provider.closes = {"AAPL": {OLDER: 10.0}}
    seen = []
    real_put = rc.put

    def put(*a, **k):
        seen.append(ld.pending_closes([(ALPACA, "AAPL")]))
        return real_put(*a, **k)

    monkeypatch.setattr(rc, "put", put)
    ld.request_closes([(1, ALPACA, "AAPL", [OLDER])])
    _idle()
    assert seen == [{(ALPACA, "AAPL")}]
    assert ld.pending_closes([(ALPACA, "AAPL")]) == set()


# ---- robustness: a worker that exits while a request comes in, a call that never returns, batched writes ---------

def test_a_request_that_comes_in_while_the_last_worker_exits_still_gets_a_worker(world, monkeypatch):
    """The exiting worker's decision and its count release are one locked step: a request arriving right after the
    decision (forced here) finds a free worker place and starts one -- the job is never stranded as "loading"."""
    provider, _quote, _log = world
    provider.closes = {"FIRST": {OLDER: 1.0}, "LATE": {OLDER: 2.0}}
    monkeypatch.setattr(ld, "WORKERS", 1)
    real_next, real_wake = ld._next_task, ld._WAKE
    deciding = threading.local()
    fired = threading.Event()

    def next_task():
        task = real_next()
        deciding.exit = task is None
        return task

    class Hooked:
        """``_WAKE``: when a worker leaves the locked section in which it decided to exit, a request comes in."""

        def __enter__(self):
            return real_wake.__enter__()

        def __exit__(self, *exc):
            out = real_wake.__exit__(*exc)
            if getattr(deciding, "exit", False) and not fired.is_set():
                deciding.exit = False
                fired.set()
                ld.request_closes([(1, ALPACA, "LATE", [OLDER])])
            return out

        def __getattr__(self, name):
            return getattr(real_wake, name)

    monkeypatch.setattr(ld, "_next_task", next_task)
    monkeypatch.setattr(ld, "_WAKE", Hooked())
    ld.request_closes([(1, ALPACA, "FIRST", [OLDER])])
    assert fired.wait(5)
    assert _wait_for(lambda: _stored(ALPACA, "LATE") == {OLDER.isoformat(): 2.0}, 3), "LATE was stranded"


def test_a_call_that_never_returns_is_a_failed_attempt_and_keeps_its_slot_until_it_returns(world, monkeypatch):
    provider, _quote, log = world
    monkeypatch.setattr(ld, "CALL_DEADLINE_S", 0.2)
    monkeypatch.setattr(ld, "RETRY_DELAYS_S", (0.02, 0.04, 0.06))
    provider.closes = {"HUNG": {OLDER: 5.0}}
    stuck = threading.Event()
    real = provider.get_ohlcv_data

    def first_call_hangs(symbol, **kw):
        if len(provider.calls) == 0:
            provider.calls.append((symbol, kw.get("end_date")))
            assert stuck.wait(10)
            return real(symbol, **kw)
        return real(symbol, **kw)

    provider.get_ohlcv_data = first_call_hangs
    try:
        ld.request_closes([(1, ALPACA, "HUNG", [OLDER])])
        assert _wait_for(lambda: _stored(ALPACA, "HUNG") == {OLDER.isoformat(): 5.0}), "the retry did not run"
        # the hung call still holds its background turn and its shared slot: background work stays within its share
        assert price_history._BACKGROUND._value == price_history.BACKGROUND_SLOTS - 1
        assert any("HUNG" in m and "did not answer" in m for m in log.at("warning"))
    finally:
        stuck.set()
    _idle()
    assert _wait_for(lambda: price_history._BACKGROUND._value == price_history.BACKGROUND_SLOTS)


def test_a_quote_call_that_never_returns_sends_the_closes_to_the_history_read(world, monkeypatch):
    provider, quote, _log = world
    monkeypatch.setattr(ld, "CALL_DEADLINE_S", 0.2)
    quote.gate = threading.Event()
    provider.closes = {"AAPL": {NEWEST: 280.0}}
    try:
        ld.request_closes([(1, FMP, "AAPL", [NEWEST])])
        assert _wait_for(lambda: _stored(FMP, "AAPL") == {NEWEST.isoformat(): 280.0})
    finally:
        quote.gate.set()


def test_store_writes_are_batched_per_round_not_one_per_symbol(world, monkeypatch, tmp_path):
    import json
    provider, _quote, _log = world
    writes = []
    real_write = rc.write_atomically
    monkeypatch.setattr(rc, "write_atomically", lambda *a, **k: writes.append(1) or real_write(*a, **k))
    symbols = [f"S{i:02d}" for i in range(20)]
    provider.closes = {s: {OLDER: 1.0} for s in symbols}
    ld.request_closes([(1, ALPACA, s, [OLDER]) for s in symbols])
    _idle()
    assert 1 <= len(writes) <= 4, writes
    on_disk = json.loads((tmp_path / "heatmap" / "reference_closes.json").read_text(encoding="utf-8"))
    assert sorted(on_disk["sources"][ALPACA]) == symbols
