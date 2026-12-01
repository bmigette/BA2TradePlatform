"""LIVE Senate price cache: one window per symbol, a small check per New York day, never an unverified price."""
from datetime import date, datetime, timedelta, timezone

import pytest

from ba2_experts import senate_live_prices as slp
from ba2_experts.FMPSenateTraderWeight import FMPSenateTraderWeight
from ba2_providers.fmp_common import FMPError

TODAY = date(2026, 12, 1)


def _history(last: date, n: int = 60, factor: float = 1.0):
    """Calendar-day bars ending at ``last``: one open per day, distinct values."""
    return {(last - timedelta(days=i)).isoformat(): (200.0 - i) * factor for i in range(n)}


class Vendor:
    def __init__(self):
        self.data, self.calls, self.fail = {}, [], False

    def __call__(self, symbols, from_day):
        self.calls.append((list(symbols), from_day))
        if self.fail:
            raise FMPError("rate limited")
        out = {}
        for s in symbols:
            rows = {d: o for d, o in self.data.get(s, {}).items() if d >= from_day.isoformat()}
            if rows:
                out[s] = rows
        return out


@pytest.fixture()
def world(tmp_path):
    class W:
        today, now = TODAY, 0.0     # ``now``: seconds after 14:35 UTC (09:35 New York)

        def store(self):
            """A new one = a process restart: only the file survives."""
            return slp.LiveOpenStore(str(tmp_path / slp.STORE_FILE), now=lambda: datetime(
                self.today.year, self.today.month, self.today.day, 14, 35, tzinfo=timezone.utc)
                + timedelta(seconds=self.now))
    w = W()
    w.vendor = Vendor()
    w.vendor.data["VZ"] = _history(TODAY)
    return w


DAY = TODAY - timedelta(days=20)


def test_the_window_is_bounded_and_downloaded_once(world):
    st = world.store()
    assert [st.open_on("VZ", DAY - timedelta(days=i), world.vendor) for i in range(3)] == [180.0, 179.0, 178.0]
    assert world.vendor.calls == [(["VZ"], TODAY - timedelta(days=slp.WINDOW_DAYS))]


def test_a_restart_the_same_day_asks_nothing(world):
    world.store().open_on("VZ", DAY, world.vendor)
    world.vendor.calls.clear()
    assert world.store().open_on("VZ", DAY, world.vendor) == 180.0
    assert world.vendor.calls == []


def test_the_next_day_costs_one_small_check_and_appends(world):
    world.store().open_on("VZ", DAY, world.vendor)
    world.vendor.calls.clear()
    world.today = TODAY + timedelta(days=1)
    world.vendor.data["VZ"][world.today.isoformat()] = 333.0
    st = world.store()
    assert st.open_on("VZ", DAY, world.vendor) == 180.0
    assert st.open_on("VZ", world.today, world.vendor) == 333.0
    assert world.vendor.calls == [(["VZ"], TODAY - timedelta(days=slp.OVERLAP_DAYS))]


def test_a_split_overnight_redownloads_the_window(world):
    world.store().open_on("VZ", DAY, world.vendor)
    world.today = TODAY + timedelta(days=1)
    world.vendor.data["VZ"] = _history(TODAY, factor=0.5)
    world.vendor.calls.clear()
    assert world.store().open_on("VZ", DAY, world.vendor) == 90.0
    assert len(world.vendor.calls) == 2


def test_the_unfinished_bar_of_the_check_day_is_replaced_not_compared(world):
    world.vendor.data["VZ"][TODAY.isoformat()] = 1.0
    world.store().open_on("VZ", DAY, world.vendor)
    world.vendor.data["VZ"][TODAY.isoformat()] = 201.0
    world.vendor.calls.clear()
    world.today = TODAY + timedelta(days=1)
    assert world.store().open_on("VZ", TODAY, world.vendor) == 201.0
    assert len(world.vendor.calls) == 1


def test_a_failed_check_raises_and_never_serves_the_unverified_price(world):
    world.store().open_on("VZ", DAY, world.vendor)
    world.today = TODAY + timedelta(days=1)
    world.vendor.fail = True
    st = world.store()
    with pytest.raises(FMPError):
        st.open_on("VZ", DAY, world.vendor)
    world.vendor.fail = False
    world.now += slp.FAIL_TTL_S + 1
    assert st.open_on("VZ", DAY, world.vendor) == 180.0


def test_an_outage_costs_one_request_per_symbol_not_one_per_trade(world):
    world.vendor.fail = True
    st = world.store()
    for _ in range(5):
        with pytest.raises(FMPError):
            st.open_on("VZ", DAY, world.vendor)
    assert len(world.vendor.calls) == 1


def test_a_split_rebased_during_the_day_is_seen_within_the_hour(world):
    st = world.store()
    st.open_on("VZ", DAY, world.vendor)
    world.vendor.data["VZ"] = _history(TODAY, factor=0.5)
    world.now += slp.CHECK_TTL_S + 1
    assert st.open_on("VZ", DAY, world.vendor) == 90.0


def test_with_no_final_bar_to_compare_the_window_is_downloaded_again(world):
    world.vendor.data["IPO"] = {TODAY.isoformat(): 10.0}
    world.store().open_on("IPO", TODAY, world.vendor)
    world.today = TODAY + timedelta(days=1)
    world.vendor.data["IPO"] = {TODAY.isoformat(): 5.0}
    assert world.store().open_on("IPO", TODAY, world.vendor) == 5.0


def test_a_symbol_missing_from_a_batch_is_not_taken_as_checked(world):
    for s in ("A", "B"):
        world.vendor.data[s] = _history(TODAY)
        world.store().open_on(s, DAY, world.vendor)
    world.today = TODAY + timedelta(days=1)
    st = world.store()
    st.prime({"A": DAY, "B": DAY}, lambda syms, start: {"A": world.vendor(["A"], start)["A"]})
    world.vendor.calls.clear()
    assert st.open_on("A", DAY, world.vendor) == 180.0 and world.vendor.calls == []
    assert st.open_on("B", DAY, world.vendor) == 180.0 and len(world.vendor.calls) == 1


def test_one_old_trade_widens_only_its_own_symbol(world):
    for s in ("A", "B"):
        world.vendor.data[s] = _history(TODAY)
    st = world.store()
    st.prime({"A": DAY, "B": TODAY - timedelta(days=900)}, world.vendor)
    assert sorted(c[1] for c in world.vendor.calls) == [TODAY - timedelta(days=910),
                                                        TODAY - timedelta(days=slp.WINDOW_DAYS)]


def test_two_threads_share_one_download(world):
    import threading
    st, got = world.store(), []
    ts = [threading.Thread(target=lambda: got.append(st.open_on("VZ", DAY, world.vendor))) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert got == [180.0] * 8 and len(world.vendor.calls) == 1


def test_a_vanished_history_gives_no_price_and_is_not_asked_for_every_trade(world):
    world.store().open_on("VZ", DAY, world.vendor)
    world.today = TODAY + timedelta(days=1)
    world.vendor.data.clear()
    world.vendor.calls.clear()
    st = world.store()
    assert [st.open_on("VZ", DAY, world.vendor) for _ in range(5)] == [None] * 5
    assert len(world.vendor.calls) == 2


def test_an_unknown_ticker_is_remembered_for_minutes_only(world):
    st = world.store()
    assert [st.open_on("NOPE", DAY, world.vendor) for _ in range(5)] == [None] * 5
    assert len(world.vendor.calls) == 1
    world.now += slp.EMPTY_TTL_S + 1
    world.vendor.data["NOPE"] = _history(TODAY)
    assert st.open_on("NOPE", DAY, world.vendor) == 180.0


def test_a_delisted_symbol_is_checked_without_a_new_download(world):
    world.vendor.data["DEAD"] = _history(TODAY - timedelta(days=100))
    day = TODAY - timedelta(days=110)
    assert world.store().open_on("DEAD", day, world.vendor) == 190.0
    world.today = TODAY + timedelta(days=1)
    world.vendor.calls.clear()
    assert world.store().open_on("DEAD", day, world.vendor) == 190.0
    assert len(world.vendor.calls) == 1


def test_a_date_before_the_window_widens_it_once(world):
    old = TODAY - timedelta(days=600)
    world.vendor.data["VZ"][old.isoformat()] = 55.0
    st = world.store()
    st.open_on("VZ", DAY, world.vendor)
    assert st.open_on("VZ", old, world.vendor) == 55.0
    assert st.open_on("VZ", old + timedelta(days=1), world.vendor) is None
    assert len(world.vendor.calls) == 2


def test_todays_open_is_asked_again_only_after_a_while(world):
    world.vendor.data["VZ"].pop(TODAY.isoformat())
    st = world.store()
    assert st.open_on("VZ", TODAY, world.vendor) is None
    world.vendor.data["VZ"][TODAY.isoformat()] = 222.0
    assert st.open_on("VZ", TODAY, world.vendor) is None
    world.now += slp.FORMING_TTL_S + 1
    assert st.open_on("VZ", TODAY, world.vendor) == 222.0


def test_prime_batches_cold_and_stale_symbols_then_lookups_are_free(world):
    syms = [f"S{i}" for i in range(12)]
    for s in syms:
        world.vendor.data[s] = _history(TODAY)
    world.store().prime(dict.fromkeys(syms, DAY), world.vendor)
    assert sorted(len(c[0]) for c in world.vendor.calls) == [2, 5, 5]
    world.vendor.calls.clear()
    world.today = TODAY + timedelta(days=1)
    st = world.store()
    world.vendor.data["S3"] = _history(TODAY, factor=0.5)      # a split: left to open_on
    st.prime(dict.fromkeys(syms, DAY), world.vendor)
    assert len(world.vendor.calls) == 3
    assert all(c[1] == TODAY - timedelta(days=slp.OVERLAP_DAYS) for c in world.vendor.calls)
    world.vendor.calls.clear()
    assert [st.open_on(s, DAY, world.vendor) for s in syms if s != "S3"] == [180.0] * 11
    assert world.vendor.calls == []
    assert st.open_on("S3", DAY, world.vendor) == 90.0


def test_a_failed_prime_is_not_fatal_and_stores_nothing(world):
    world.vendor.fail = True
    st = world.store()
    st.prime({"VZ": DAY}, world.vendor)
    world.vendor.fail = False
    assert st.open_on("VZ", DAY, world.vendor) == 180.0


def test_an_unusable_file_costs_downloads_not_prices(tmp_path, world):
    (tmp_path / slp.STORE_FILE).write_bytes(b"not a database, long enough to be rejected" * 40)
    st = world.store()
    assert st.open_on("VZ", DAY, world.vendor) == 180.0
    assert st.open_on("VZ", DAY, world.vendor) == 180.0
    assert len(world.vendor.calls) == 1


def test_the_file_is_hidden_from_the_worker_cache_push():
    assert slp.STORE_FILE.startswith(".")


@pytest.mark.parametrize("payload,expected", [
    ({"symbol": "VZ", "historical": [{"date": "2026-11-30", "open": 40.5}]}, {"VZ": {"2026-11-30": 40.5}}),
    ({"historicalStockList": [{"symbol": "VZ", "historical": [{"date": "2026-11-30", "open": 40.5},
                                                              {"date": "2026-11-27", "open": None}]},
                              {"symbol": "BRK-B", "historical": []}]},
     {"VZ": {"2026-11-30": 40.5}, "BRK-B": {}}),
    ({}, {}),
])
def test_the_request_is_windowed_and_both_answer_shapes_are_read(monkeypatch, payload, expected):
    import ba2_providers.fmp_common as fc
    seen = {}

    class R:
        def json(self):
            return payload

    def get(url, params, **kw):
        seen.update(url=url, params=params)
        return R()

    monkeypatch.setattr(fc, "fmp_http_get", get)
    ex = FMPSenateTraderWeight.__new__(FMPSenateTraderWeight)
    ex._api_key = "k"
    assert ex._fetch_live_opens(["VZ", "BRK-B"], date(2025, 9, 27)) == expected
    assert seen["url"].endswith("/historical-price-full/VZ,BRK-B")
    assert seen["params"]["from"] == "2025-09-27"


@pytest.mark.parametrize("status", [400, 404])
def test_a_definitive_refusal_is_no_history_and_other_errors_raise(monkeypatch, status):
    import requests
    import ba2_providers.fmp_common as fc

    def get(url, params, **kw):
        r = requests.Response()
        r.status_code = get.status
        raise requests.exceptions.HTTPError("x", response=r)

    monkeypatch.setattr(fc, "fmp_http_get", get)
    ex = FMPSenateTraderWeight.__new__(FMPSenateTraderWeight)
    ex._api_key = "k"
    get.status = status
    assert ex._fetch_live_opens(["VZ"], TODAY) == {}
    get.status = 401
    with pytest.raises(requests.exceptions.HTTPError):
        ex._fetch_live_opens(["VZ"], TODAY)


def test_a_single_answer_is_accepted_under_the_requested_name(monkeypatch):
    import ba2_providers.fmp_common as fc

    class R:
        def json(self):
            return {"symbol": "BRK.B", "historical": [{"date": "2026-11-30", "open": 500.0}]}

    monkeypatch.setattr(fc, "fmp_http_get", lambda *a, **k: R())
    ex = FMPSenateTraderWeight.__new__(FMPSenateTraderWeight)
    ex._api_key = "k"
    assert ex._fetch_live_opens(["BRK-B"], TODAY) == {"BRK-B": {"2026-11-30": 500.0}}


def test_prime_from_the_basket_uses_each_symbols_oldest_trade(monkeypatch):
    got = {}

    class Store:
        def prime(self, oldest, fetch):
            got.update(oldest)

    monkeypatch.setattr(slp, "get_store", lambda: Store())
    ex = FMPSenateTraderWeight.__new__(FMPSenateTraderWeight)
    ex._api_key = "k"
    ex._prime_live_opens({"VZ": [{"transactionDate": "2026-05-04"}, {"transactionDate": ""}],
                          "TJX": [{"transactionDate": "2026-02-03"}, {"transactionDate": "2026-01-02"}],
                          "X": [{"transactionDate": None}]})
    assert got == {"VZ": date(2026, 5, 4), "TJX": date(2026, 1, 2)}
