"""Overview "Heatmap" tab: the loader (open transactions -> lots, the account's prices, history, market caps, splits,
the broker's quantities).

DB rows go through the in-memory test DB (conftest); brokers, the history provider and FMP are fakes, the cache folder
is a temporary one. The reference closes and market caps a load does not find in the stores are fetched by the REAL
background loader (``services.heatmap_loader``) from those fakes; ``_settled`` waits for it and redraws the data from
the stores, as the tab does. Nothing here reaches a network."""
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from ba2_trade_platform.core.db import add_instance
from ba2_trade_platform.core.models import Instrument, Transaction
from ba2_trade_platform.core.types import AssetClass, OrderDirection, OrderStatus, OrderType, TransactionStatus
from ba2_trade_platform.services import heatmap_loader as loader
from ba2_trade_platform.services import position_heatmap as svc
from ba2_trade_platform.services import reference_close_store as closes_store
from ba2_trade_platform.services import split_calendar_store as splits_store
from ba2_trade_platform.ui.utils.position_heatmap import NO_EXPERT
from tests.factories import create_account_definition, create_expert_instance, create_trading_order

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)        # Tuesday, 10:00 ET
#: the real background-queue entry point (``world`` replaces it with a recorder)
_REAL_QUEUE_DUE = splits_store.queue_due


class Broker:
    def __init__(self, positions, feed=None):
        self.positions = positions
        self.feed = feed or {}
        self.position_reads = 0
        self.feed_calls = 0
        self.raise_on_positions = None
        self.hang = None

    def get_positions(self):
        self.position_reads += 1
        if self.hang is not None:
            self.hang.wait(10)
        if self.raise_on_positions:
            raise self.raise_on_positions
        return self.positions

    def get_instrument_current_price(self, symbols, price_type=None):
        self.feed_calls += 1
        return {s: self.feed[s] for s in symbols if s in self.feed}


def _reference_sessions():
    """The four reference sessions at NOW (today, week, month, year), oldest first."""
    from ba2_trade_platform.ui.utils import position_heatmap as hm
    return sorted({hm.reference_session(tf, NOW) for tf in hm.TIMEFRAMES})


def _utc(y, m, d, hh=15):
    return datetime(y, m, d, hh, 0, tzinfo=timezone.utc)


def _open(account_id, symbol, qty=10.0, price=100.0, side=OrderDirection.BUY, expert_id=None,
          created=_utc(2026, 10, 1), asset_class=AssetClass.EQUITY, status=TransactionStatus.OPENED,
          order_type=OrderType.MARKET, with_order=True):
    # opened when its order filled (the factory's open_date is "now")
    tx = Transaction(symbol=symbol, quantity=qty, side=side, status=status, open_price=price, open_date=created,
                     expert_id=expert_id, asset_class=asset_class)
    add_instance(tx, expunge_after_flush=True)
    if with_order:
        create_trading_order(account_id, symbol=symbol, quantity=qty, side=side, transaction_id=tx.id,
                             status=OrderStatus.FILLED, filled_qty=qty, open_price=price, created_at=created,
                             asset_class=asset_class, order_type=order_type)
    return tx


class History:
    """The accounts' history provider: every reference close of ``level`` symbols; records ``(symbol, end_date)``;
    ``error`` raises on every read; ``gate`` holds every read."""

    def __init__(self):
        self.level = {"AAPL": 100.0, "XOM": 55.0, "MSFT": 300.0, "AAOI": 30.0, "BRK-B": 460.0}
        self.calls = []
        self.error = None
        self.gate = None

    def get_ohlcv_data(self, symbol, start_date=None, end_date=None, interval="1d"):
        import pandas as pd
        self.calls.append((symbol, end_date))
        if self.gate is not None:
            assert self.gate.wait(5)
        if self.error is not None:
            raise self.error
        from ba2_common.core.market_calendar import regular_session_dates
        days = regular_session_dates(start_date.date(), end_date.date()) if symbol in self.level else []
        return pd.DataFrame({"Date": pd.to_datetime([d.isoformat() for d in days], utc=True),
                             "Close": [self.level[symbol]] * len(days)})


class World(tuple):
    """``(account one, account two, brokers, history calls)``, plus the fakes as ``.history`` / ``.quote``."""


class Quote:
    """FMP ``/quote``: market caps of AAPL and XOM (no ``previousClose`` unless a test adds one)."""

    def __init__(self):
        self.rows = {"AAPL": {"symbol": "AAPL", "marketCap": 3.5e12}, "XOM": {"symbol": "XOM", "marketCap": 4.5e11}}
        self.calls = []
        self.gate = None

    def __call__(self, api_key, fmp_symbols):
        self.calls.append(sorted(fmp_symbols))
        if self.gate is not None:
            assert self.gate.wait(5)
        return [self.rows[s] for s in fmp_symbols if s in self.rows]


def _settled(data, now=NOW):
    """What the tab shows once the background loader is done: the data redrawn from the stores."""
    assert loader.wait_until_idle(10)
    return svc.refresh_market(data, now)


def _seed_split_store(folder, symbols):
    """Write the split-calendar store file in ``folder`` (the cache folder) with ``{symbol: entry}``."""
    import json
    path = folder / "heatmap" / "split_calendar.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "symbols": symbols}), encoding="utf-8")


@pytest.fixture
def world(monkeypatch, tmp_path):
    from ba2_providers import fmp_common
    from ba2_trade_platform import config
    from ba2_trade_platform.services import _positions_cache
    _positions_cache.clear()
    # The split calendar: a stored one for AAPL (checked an hour ago) in a temporary cache folder; the background
    # check is a recorder (no thread, no FMP). Tests that want the real queue put ``_REAL_QUEUE_DUE`` back.
    monkeypatch.setattr(config, "CACHE_FOLDER", str(tmp_path))
    monkeypatch.setattr(fmp_common, "_LIVE_BULK_CACHES", {})
    splits_store.reset_state()
    closes_store.reset_state()
    loader.reset_state()
    _seed_split_store(tmp_path, {"AAPL": {"splits": ["2026-11-02"], "checked_at": (
        datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}})
    queued = []
    monkeypatch.setattr(splits_store, "queue_due", lambda symbols: queued.extend(symbols) or 0)
    svc.clear_caches()
    a1 = create_account_definition(name="One")
    a2 = create_account_definition(name="Two")
    brokers = {a1.id: Broker([{"symbol": "AAPL", "current_price": 110.0, "qty": 10.0, "asset_class": "us_equity"},
                              {"symbol": "AAPL250117C00100000", "current_price": 2.0, "qty": 1.0,
                               "asset_class": "us_option"}], feed={"MSFT": 305.0}),
               a2.id: Broker([{"symbol": "XOM", "current_price": 50.0, "qty": 7.0}])}
    monkeypatch.setattr(svc, "get_account_instance_from_id", lambda i: brokers.get(i))
    monkeypatch.setattr(svc, "_history_source", lambda account_id: "fmp:test")
    history = History()
    monkeypatch.setattr(svc.price_history, "history_provider", lambda account_id: history)
    quote = Quote()
    monkeypatch.setattr(loader, "_quote_rows", quote)
    monkeypatch.setattr(loader, "get_app_setting", lambda key: "k")
    monkeypatch.setattr(loader, "RETRY_DELAYS_S", (0.02, 0.04, 0.06))
    clock = {"now": NOW}                                    # the loader's reads happen at the load's moment
    monkeypatch.setattr(loader, "_utcnow", lambda: clock["now"])
    w = World((a1, a2, brokers, history.calls))
    w.history, w.quote, w.clock = history, quote, clock
    yield w
    for gate in (history.gate, quote.gate):
        if gate is not None:
            gate.set()
    assert loader.wait_until_idle(10)
    assert splits_store.wait_until_idle(5)
    splits_store.reset_state()
    closes_store.reset_state()
    loader.reset_state()


def test_open_equity_transactions_become_lots_with_their_expert_and_account(world):
    a1, *_ = world
    ex = create_expert_instance(a1.id, alias="Alpha")
    _open(a1.id, "AAPL", expert_id=ex.id)
    _open(a1.id, "MSFT", qty=2.0, price=300.0)
    data = svc.load_heatmap_data(a1.id, NOW)
    by_sym = {l.symbol: l for l in data.lots}
    assert by_sym["AAPL"].expert == f"Alpha-{ex.id}" and by_sym["AAPL"].account_id == a1.id
    assert by_sym["MSFT"].expert == NO_EXPERT
    assert by_sym["AAPL"].direction == "long" and by_sym["AAPL"].quantity == 10.0


def test_closed_and_waiting_transactions_are_not_lots(world):
    a1, *_ = world
    _open(a1.id, "AAPL", status=TransactionStatus.CLOSED)
    _open(a1.id, "MSFT", status=TransactionStatus.WAITING)
    assert svc.load_heatmap_data(a1.id, NOW).lots == []


def test_selected_account_scopes_the_lots(world):
    a1, a2, *_ = world
    _open(a1.id, "AAPL")
    _open(a2.id, "XOM")
    assert [l.symbol for l in svc.load_heatmap_data(a2.id, NOW).lots] == ["XOM"]
    assert sorted(l.symbol for l in svc.load_heatmap_data(None, NOW).lots) == ["AAPL", "XOM"]


def test_current_price_is_the_broker_position_then_the_account_feed(world):
    a1, _a2, brokers, _h = world
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    _open(a1.id, "NOPE")
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.prices == {"AAPL": 110.0, "MSFT": 305.0}
    assert "NOPE" in data.market.price_missing
    assert brokers[a1.id].position_reads == 1 and brokers[a1.id].feed_calls == 1


def test_broker_quantities_are_read_from_the_same_positions_read_options_skipped(world):
    a1, *_ = world
    _open(a1.id, "AAPL")
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.broker_qty == {a1.id: {"AAPL": 10.0}}


# ---- I2: the positions read --------------------------------------------------------------------------------

def test_positions_read_returning_none_costs_one_call_and_falls_back_to_the_feed(world):
    a1, _a2, brokers, _h = world
    brokers[a1.id].positions = None
    brokers[a1.id].feed = {"AAPL": 111.0}
    _open(a1.id, "AAPL")
    data = svc.load_heatmap_data(a1.id, NOW)
    assert brokers[a1.id].position_reads == 1
    assert data.market.prices == {"AAPL": 111.0}
    assert a1.id not in data.market.broker_qty                 # nothing to compare against


def test_positions_read_raising_falls_back_to_the_feed(world):
    a1, _a2, brokers, _h = world
    brokers[a1.id].raise_on_positions = ConnectionError("gateway down")
    brokers[a1.id].feed = {"AAPL": 112.0}
    _open(a1.id, "AAPL")
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.prices == {"AAPL": 112.0}
    assert brokers[a1.id].position_reads == 1


# ---- C2: one bad account, a hung broker ---------------------------------------------------------------------

def test_one_failing_history_account_leaves_the_other_accounts_closes(world, monkeypatch):
    a1, a2, _b, _h = world

    def provider(account_id):
        if account_id == a1.id:
            raise ValueError("ohlcv_history_source 'alpaca' needs Alpaca market-data keys")
        return world.history

    monkeypatch.setattr(svc, "_history_source", lambda account_id: f"src{account_id}:x")
    monkeypatch.setattr(svc.price_history, "history_provider", provider)
    _open(a1.id, "AAPL")
    _open(a2.id, "XOM")
    data = _settled(svc.load_heatmap_data(None, NOW))
    assert "XOM" in data.market.closes
    assert "AAPL" not in data.market.closes and "Alpaca market-data keys" in data.market.closes_missing["AAPL"]
    assert data.market.closes_loading == frozenset()


def test_a_history_source_that_cannot_be_resolved_marks_only_that_account(world, monkeypatch):
    a1, a2, _b, _h = world
    _open(a1.id, "AAPL")
    _open(a2.id, "XOM")

    def source(account_id):
        if account_id == a1.id:
            raise ValueError("unknown history source")
        return "fmp"

    monkeypatch.setattr(svc, "_history_source", source)
    data = svc.load_heatmap_data(None, NOW)
    assert "unknown history source" in data.market.closes_missing["AAPL"]       # at once: nothing to wait for
    assert "AAPL" not in data.market.closes_loading
    assert "XOM" in _settled(data).market.closes


def test_a_hung_broker_times_out_only_its_own_symbols(world, monkeypatch):
    a1, a2, brokers, _h = world
    monkeypatch.setattr(svc, "BROKER_DEADLINE_S", 0.3)
    release = threading.Event()
    brokers[a1.id].hang = release
    _open(a1.id, "AAPL")
    _open(a2.id, "XOM")
    try:
        began = time.monotonic()
        data = svc.load_heatmap_data(None, NOW)
        assert time.monotonic() - began < 5
    finally:
        release.set()
    assert data.market.prices == {"XOM": 50.0}
    assert "timed out" in data.market.price_missing["AAPL"]


def test_the_history_source_down_is_retried_then_names_its_symbols_with_the_reason(world):
    a1, _a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    world.history.error = ConnectionError("GET https://x/api?apikey=SECRET7 failed")
    world.history.gate = threading.Event()
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.closes_missing == {} and "AAPL" in data.market.closes_loading     # still trying
    world.history.gate.set()
    data = _settled(data)
    assert data.market.closes == {} and data.market.closes_loading == frozenset()
    why = data.market.closes_missing["AAPL"]
    assert "ConnectionError" in why and "SECRET7" not in why
    assert len([c for c in history_calls if c[0] == "AAPL"]) == 1 + len(loader.RETRY_DELAYS_S)


# ---- the stores: the page draws at once from what is known ---------------------------------------------------------

def test_a_first_load_with_empty_stores_draws_at_once_with_loading_tiles_and_no_issues(world):
    from ba2_trade_platform.ui.utils import position_heatmap as hm
    a1, *_ = world
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    world.history.gate = threading.Event()                  # every vendor call hangs ...
    world.quote.gate = threading.Event()
    began = time.monotonic()
    data = svc.load_heatmap_data(a1.id, NOW)
    assert time.monotonic() - began < 3                      # ... and the load does not wait for any of them
    assert data.market.closes == {} and data.market.closes_missing == {}
    assert data.market.closes_loading == frozenset({"AAPL", "MSFT"})
    assert data.market.market_caps_loading == frozenset({"AAPL", "MSFT"})
    view = hm.build_view(data.lots, data.market, hm.HeatmapState(), NOW)
    assert [t.symbol for t in view.tiles if t.loading] == ["AAPL"]       # MSFT: open on the platform, not held
    assert not [i for i in view.issues if "close" in i[1] or "market cap" in i[1]]
    world.history.gate.set()
    world.quote.gate.set()
    data = _settled(data)
    assert set(data.market.closes) == {"AAPL", "MSFT"} and data.market.closes_loading == frozenset()
    assert data.market.market_caps == {"AAPL": 3.5e12}
    assert data.market.market_caps_missing == {"MSFT": "FMP returned no market cap"}


def test_a_cold_load_asks_fmp_once_for_every_market_cap_and_the_newest_close(world):
    a1, _a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    newest = _reference_sessions()[-1]
    stamp = int(NOW.timestamp())                            # inside the 24 Nov session: previousClose = 23 Nov's
    world.quote.rows = {"AAPL": {"symbol": "AAPL", "marketCap": 3.5e12, "previousClose": 101.0, "timestamp": stamp},
                        "MSFT": {"symbol": "MSFT", "marketCap": 3e12, "previousClose": 301.0, "timestamp": stamp}}
    data = _settled(svc.load_heatmap_data(a1.id, NOW))
    assert world.quote.calls == [["AAPL", "MSFT"]]
    assert data.market.closes["AAPL"][newest.isoformat()] == 101.0
    # the older reference sessions come from the history provider's own files, pinned before the newest session
    assert history_calls and all(end.date() < newest for _sym, end in history_calls)


def test_a_stored_close_is_used_after_a_restart_with_no_read(world):
    a1, _a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    _settled(svc.load_heatmap_data(a1.id, NOW))
    reads = len(history_calls)
    svc.clear_caches()                                      # "a new process": only the files remain
    closes_store.reset_state()
    loader.reset_state()
    splits_store.reset_state()
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.closes_loading == frozenset() and data.market.closes_missing == {}
    assert data.market.closes["AAPL"]["2026-11-23"] == 100.0
    assert data.calls["closes_stored"] == 1 and data.calls["closes_queued"] == 0
    assert loader.wait_until_idle(10)
    assert len(history_calls) == reads


def test_reloading_rereads_nothing_that_is_stored_and_wipes_no_store(world, tmp_path):
    a1, _a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    _settled(svc.load_heatmap_data(a1.id, NOW))
    reads, quotes = len(history_calls), len(world.quote.calls)
    data = svc.load_heatmap_data(a1.id, NOW)                # the Refresh button: a new load
    assert loader.wait_until_idle(10)
    assert len(history_calls) == reads and len(world.quote.calls) == quotes
    assert data.market.closes["AAPL"] and data.market.market_caps == {"AAPL": 3.5e12}
    assert (tmp_path / "heatmap" / "reference_closes.json").is_file()


def test_a_later_day_asks_only_for_its_new_reference_close(world):
    a1, _a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    _settled(svc.load_heatmap_data(a1.id, NOW))
    before = len(history_calls)
    wednesday = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    world.clock["now"] = wednesday
    data = _settled(svc.load_heatmap_data(a1.id, wednesday), wednesday)
    asked = history_calls[before:]
    assert [(s, end.date()) for s, end in asked] == [("AAPL", date(2026, 11, 24))]
    assert "2026-11-24" in data.market.closes["AAPL"]


def test_a_tab_left_open_across_a_session_asks_for_the_new_reference_close_on_its_next_poll(world):
    a1, _a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    data = _settled(svc.load_heatmap_data(a1.id, NOW))
    before = len(history_calls)
    wednesday = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    world.clock["now"] = wednesday
    polled = svc.refresh_market(data, wednesday)               # the tab's poll, no new load
    assert date(2026, 11, 24) in polled.needed
    assert "AAPL" in polled.market.closes_loading
    settled = _settled(polled, wednesday)
    assert [(s, end.date()) for s, end in history_calls[before:]] == [("AAPL", date(2026, 11, 24))]
    assert "2026-11-24" in settled.market.closes["AAPL"]


def test_a_split_after_a_stored_close_hides_it_and_reads_it_again(world, tmp_path):
    a1, _a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    read_before = datetime(2026, 11, 19, 23, 0, tzinfo=timezone.utc)          # before the split took effect
    closes_store.put("fmp:test", {"AAPL": {d: 200.0 for d in _reference_sessions() if d < date(2026, 11, 20)}},
                     fetched_at=read_before, origin="history")
    _seed_split_store(tmp_path, {"AAPL": {"splits": ["2026-11-20"], "checked_at": datetime.now(
        timezone.utc).isoformat()}})
    data = svc.load_heatmap_data(a1.id, NOW)
    assert 200.0 not in data.market.closes.get("AAPL", {}).values()  # the old-basis closes are not used
    assert "AAPL" in data.market.closes_loading
    data = _settled(data)
    assert set(data.market.closes["AAPL"].values()) == {100.0}      # read again after the split
    assert history_calls


def test_two_tabs_on_overlapping_scopes_share_the_background_reads(world):
    a1, a2, _b, history_calls = world
    _open(a1.id, "AAPL")
    _open(a2.id, "XOM")
    world.history.gate = threading.Event()
    one = svc.load_heatmap_data(a1.id, NOW)
    both = svc.load_heatmap_data(None, NOW)
    assert "AAPL" in one.market.closes_loading and {"AAPL", "XOM"} <= set(both.market.closes_loading)
    world.history.gate.set()
    one, both = _settled(one), _settled(both)
    assert sorted(s for s, _end in history_calls) == ["AAPL", "XOM"]
    assert one.market.closes["AAPL"] == both.market.closes["AAPL"]


# ---- I5: transactions without an order ----------------------------------------------------------------------

def test_a_transaction_without_an_order_is_priced_through_its_experts_account(world):
    a1, *_ = world
    ex = create_expert_instance(a1.id, alias="Alpha")
    _open(a1.id, "AAPL", expert_id=ex.id, with_order=False)
    data = svc.load_heatmap_data(a1.id, NOW)              # also in the single-account scope
    assert [l.account_id for l in data.lots] == [a1.id]
    assert data.market.prices == {"AAPL": 110.0}


def test_a_transaction_with_no_order_and_no_expert_is_listed_with_the_reason(world):
    a1, *_ = world
    _open(a1.id, "ZZZ", with_order=False)                # no broker holds it, so nothing else prices it
    data = svc.load_heatmap_data(None, NOW)
    assert data.lots[0].account_id is None
    assert "account is unknown" in data.market.price_missing["ZZZ"]


# ---- fills ---------------------------------------------------------------------------------------------------

def test_fills_carry_side_quantity_price_order_time_and_kind(world):
    a1, *_ = world
    tx = _open(a1.id, "AAPL", qty=10.0, created=_utc(2026, 10, 1))
    create_trading_order(a1.id, symbol="AAPL", quantity=3.0, side=OrderDirection.SELL, transaction_id=tx.id,
                         status=OrderStatus.FILLED, filled_qty=3.0, open_price=108.0, order_type=OrderType.SELL_STOP,
                         created_at=_utc(2026, 11, 18))
    create_trading_order(a1.id, symbol="AAPL", quantity=5.0, side=OrderDirection.SELL, transaction_id=tx.id,
                         status=OrderStatus.PENDING, created_at=_utc(2026, 11, 20))      # not a fill
    lot = svc.load_heatmap_data(a1.id, NOW).lots[0]
    assert [(f.side, f.qty, f.price, f.placed, f.is_market) for f in lot.fills] == [
        ("BUY", 10.0, 100.0, _utc(2026, 10, 1), True), ("SELL", 3.0, 108.0, _utc(2026, 11, 18), False)]


def test_the_entry_fill_is_known_to_have_happened_by_the_transaction_open_date(world):
    a1, *_ = world
    tx = Transaction(symbol="AAPL", quantity=10.0, side=OrderDirection.BUY, status=TransactionStatus.OPENED,
                     open_price=100.0, open_date=_utc(2026, 11, 23))
    add_instance(tx, expunge_after_flush=True)
    create_trading_order(a1.id, symbol="AAPL", quantity=10.0, transaction_id=tx.id, status=OrderStatus.FILLED,
                         filled_qty=10.0, open_price=100.0, created_at=_utc(2026, 11, 20),
                         order_type=OrderType.BUY_LIMIT)
    f = svc.load_heatmap_data(a1.id, NOW).lots[0].fills[0]
    assert f.is_market is False and f.seen_by == _utc(2026, 11, 23)


def test_a_cancelled_order_that_partly_filled_counts_its_fill(world):
    a1, *_ = world
    tx = _open(a1.id, "AAPL")
    create_trading_order(a1.id, symbol="AAPL", quantity=5.0, side=OrderDirection.SELL, transaction_id=tx.id,
                         status=OrderStatus.CANCELED, filled_qty=2.0, open_price=107.0, created_at=_utc(2026, 11, 24))
    lot = svc.load_heatmap_data(a1.id, NOW).lots[0]
    assert ("SELL", 2.0) in [(f.side, f.qty) for f in lot.fills]


def test_option_transactions_are_lots_marked_as_options_and_not_priced(world):
    a1, _a2, brokers, history_calls = world
    brokers[a1.id].positions = [p for p in brokers[a1.id].positions if p["asset_class"] == "us_option"]
    _open(a1.id, "AAPL", asset_class=AssetClass.OPTION, qty=1.0, price=2.5)
    data = svc.load_heatmap_data(a1.id, NOW)
    assert [l.is_option for l in data.lots] == [True]
    assert loader.wait_until_idle(10)
    assert history_calls == [] and world.quote.calls == []


def test_labels_splits_and_market_caps_are_passed_through(world):
    a1, *_ = world
    add_instance(Instrument(name="AAPL", labels=["tech", "core"]))
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    data = _settled(svc.load_heatmap_data(a1.id, NOW))
    assert sorted(data.market.labels["AAPL"]) == ["core", "tech"]
    assert data.market.splits == {"AAPL": [date(2026, 11, 2)]}
    assert data.market.market_caps == {"AAPL": 3.5e12}
    assert data.market.market_caps_missing["MSFT"] == "FMP returned no market cap"


def test_company_names_come_from_the_quote_with_the_instrument_name_until_then(world):
    a1, *_ = world
    world.quote.rows["AAPL"] = {**world.quote.rows["AAPL"], "name": "Apple Inc."}
    add_instance(Instrument(name="AAPL", company_name="Apple (stored)"))
    add_instance(Instrument(name="MSFT", company_name="Microsoft Corporation"))
    add_instance(Instrument(name="XOM", company_name="  "))
    for s in ("AAPL", "MSFT", "XOM"):
        _open(a1.id, s)
    data = _settled(svc.load_heatmap_data(a1.id, NOW))
    # the quote's name over the stored one; the stored one where the quote has none; a blank name is no name
    assert data.market.names == {"AAPL": "Apple Inc.", "MSFT": "Microsoft Corporation"}


def test_load_reports_what_it_cost(world):
    a1, *_ = world
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.calls["positions"] == 1 and data.calls["feed_price_calls"] == 1
    assert data.calls["closes_queued"] == 2 and data.calls["market_caps_queued"] == 2


# ---- I6: one load per scope at a time ---------------------------------------------------------------------------

def test_concurrent_loads_of_the_same_scope_share_one_load(world, monkeypatch):
    a1, *_ = world
    gate = threading.Event()
    runs = []

    def slow(account_id, now, timing, progress=None):
        runs.append(account_id)
        gate.wait(5)
        return "the data"

    monkeypatch.setattr(svc, "_load", slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(svc.load_heatmap_data(a1.id, NOW)))
               for _ in range(2)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join(5)
    assert runs == [a1.id] and results == ["the data", "the data"]


# ---- FMP /quote (the background loader's market caps and newest close) ---------------------------------------

def test_the_fmp_quote_helpers_used_here_are_public():
    from ba2_providers.fmp_common import FMPError
    from ba2_trade_platform.core import fmp_live_price
    assert fmp_live_price.to_fmp_symbol("brk.b") == "BRK-B"
    rows = fmp_live_price.fetch_fmp_quote_rows("k", ["AAPL"], quote_fn=lambda k, s: [{"symbol": "AAPL"}])
    assert rows == [{"symbol": "AAPL"}]
    with pytest.raises(FMPError):
        fmp_live_price.fetch_fmp_quote_rows("k", ["AAPL"], quote_fn=lambda k, s: {"Error Message": "Limit Reach"})


# ---- the first load of the day: split calendar, step order, timing, progress ------------------------------------

def test_the_load_draws_from_the_stored_split_calendar_and_never_waits_for_fmp(world, monkeypatch):
    """AAPL has a stored calendar; MSFT was never checked: it is drawn as "no split" (neither split nor missing) and
    queued for the background check, which is still held when the load has returned."""
    from ba2_providers import symbol_info
    from ba2_trade_platform.services.load_timing import LoadBreakdown
    a1, *_ = world
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    gate = threading.Event()
    asked = []

    def held(key, sym):
        asked.append(sym)
        gate.wait(5)
        return {"symbol": sym, "historical": []}

    monkeypatch.setattr(symbol_info, "fetch_splits", held)
    monkeypatch.setattr(splits_store, "get_app_setting", lambda key: "k")
    monkeypatch.setattr(splits_store, "queue_due", _REAL_QUEUE_DUE)
    timing = LoadBreakdown("Heatmap", "account=1")
    try:
        data = svc.load_heatmap_data(a1.id, NOW, timing=timing)
        still_pending = splits_store.pending(["AAPL", "MSFT"])
    finally:
        gate.set()
        assert splits_store.wait_until_idle(5)
    assert still_pending == {"MSFT"}                       # the load returned while MSFT's check was held
    assert asked == ["MSFT"]
    assert data.market.splits == {"AAPL": [date(2026, 11, 2)]}
    assert data.market.splits_missing == {}
    assert data.split_symbols == ("AAPL", "MSFT")
    assert set(data.splits_checked_at) == {"AAPL"}
    assert "2 symbols: 1 stored, 1 never checked, 1 queued for the background check" in timing.summary()


def test_a_symbol_whose_only_checks_failed_is_missing_with_the_reason(world, tmp_path):
    a1, *_ = world
    _open(a1.id, "MSFT")
    _seed_split_store(tmp_path, {"MSFT": {"failed_at": datetime.now(timezone.utc).isoformat(),
                                          "failure": "the FMP split calendar failed (HTTPError: 429)"}})
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.splits_missing == {"MSFT": "the FMP split calendar failed (HTTPError: 429)"}
    assert "MSFT" not in data.market.splits


def test_the_timing_line_carries_each_steps_real_time_and_counts(world, monkeypatch):
    from ba2_trade_platform.services.load_timing import LoadBreakdown
    a1, *_ = world
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    world.history.gate = threading.Event()                 # the background holds: the counts are the load's own
    world.quote.gate = threading.Event()
    timing = LoadBreakdown("Heatmap", "account=1")
    svc.load_heatmap_data(a1.id, NOW, timing=timing)
    world.history.gate.set()
    world.quote.gate.set()
    line = timing.summary()
    for piece in ("broker ", "splits ", "2 symbols", "positions read", "stored", "closes ",
                  "0 stored, 2 queued for the background", "market caps ", "0 cached, 2 queued"):
        assert piece in line, (piece, line)


def test_progress_names_each_step_and_counts_symbols(world):
    a1, *_ = world
    _open(a1.id, "AAPL")
    _open(a1.id, "MSFT")
    seen = []
    svc.load_heatmap_data(a1.id, NOW, progress=seen.append)
    text = " | ".join(seen)
    for piece in ("broker", "split", "closes"):
        assert piece in text, (piece, text)


# ---- the broker's book is the truth (data layer) ----------------------------------------------------------------

def test_a_symbol_the_broker_holds_without_any_transaction_is_read_priced_and_has_history(world):
    a1, a2, brokers, history_calls = world
    _open(a1.id, "AAPL")
    data = _settled(svc.load_heatmap_data(None, NOW))
    assert data.market.broker_qty[a2.id] == {"XOM": 7.0}           # a2 has no platform rows at all
    assert data.market.prices["XOM"] == 50.0
    assert "XOM" in data.market.closes
    assert brokers[a2.id].position_reads == 1


def test_an_account_with_no_platform_rows_is_still_read_when_selected(world):
    _a1, a2, brokers, _h = world
    data = svc.load_heatmap_data(a2.id, NOW)
    assert data.lots == [] and data.market.broker_qty == {a2.id: {"XOM": 7.0}}


def test_a_failed_positions_read_is_reported_for_that_account_only(world):
    a1, a2, brokers, _h = world
    brokers[a1.id].positions = None
    _open(a1.id, "AAPL")
    data = svc.load_heatmap_data(None, NOW)
    assert a1.id in data.market.broker_failed and a1.id not in data.market.broker_qty
    assert a2.id in data.market.broker_qty


def test_a_hung_broker_is_reported_as_failed_for_that_account(world, monkeypatch):
    a1, a2, brokers, _h = world
    monkeypatch.setattr(svc, "BROKER_DEADLINE_S", 0.3)
    release = threading.Event()
    brokers[a1.id].hang = release
    try:
        data = svc.load_heatmap_data(None, NOW)
    finally:
        release.set()
    assert "timed out" in data.market.broker_failed[a1.id]


def test_option_rows_in_the_broker_book_are_counted_not_held(world):
    a1, *_ = world
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.broker_option_rows == {a1.id: 1}
    assert "AAPL250117C00100000" not in data.market.broker_qty[a1.id]


class AlpacaAccount:
    """Named like the real adapter on purpose: the load may ask it for its positions, ONCE, and nothing else. Any other
    attribute (a trade-history read, an execution window, a price feed call) is recorded as a violation."""

    def __init__(self, positions):
        self.positions = positions
        self.calls = []
        self.violations = []

    def get_positions(self):
        self.calls.append("get_positions")
        return self.positions

    def __getattr__(self, name):
        if not name.startswith("__"):
            self.violations.append(name)
        raise AttributeError(name)


def test_a_load_asks_the_broker_for_its_positions_once_and_nothing_else(world, monkeypatch):
    a1, *_ = world
    strict = AlpacaAccount([{"symbol": "AAPL", "current_price": 110.0, "qty": 10.0, "asset_class": "us_equity"}])
    monkeypatch.setattr(svc, "get_account_instance_from_id", lambda i: strict)
    _open(a1.id, "AAPL")
    svc.load_heatmap_data(a1.id, NOW)
    assert strict.calls == ["get_positions"]
    assert strict.violations == []


def test_the_whole_account_scope_is_every_account_the_scheduled_refresh_reads(world):
    a1, a2, brokers, _h = world
    svc.load_heatmap_data(None, NOW)
    assert brokers[a1.id].position_reads == 1 and brokers[a2.id].position_reads == 1


# ---- one symbol identity -----------------------------------------------------------------------------------------

def test_a_class_share_is_one_symbol_for_the_broker_the_platform_and_the_history(world, monkeypatch):
    a1, _a2, brokers, history_calls = world
    brokers[a1.id].positions = [{"symbol": "BRK.B", "current_price": 470.0, "qty": 3.0, "asset_class": "us_equity"}]
    _open(a1.id, "brk-b")
    data = _settled(svc.load_heatmap_data(a1.id, NOW))
    assert [l.symbol for l in data.lots] == ["BRK-B"]
    assert data.market.broker_qty == {a1.id: {"BRK-B": 3.0}}
    assert data.market.prices["BRK-B"] == 470.0
    assert {s for s, _end in history_calls} == {"BRK-B"} and "BRK-B" in data.market.closes
    from ba2_trade_platform.ui.utils import position_heatmap as hm
    view = hm.build_view(data.lots, data.market, hm.HeatmapState(), NOW)
    assert [t.symbol for t in view.tiles] == ["BRK-B"]
    assert not any("not held at the broker" in why for _s, why in view.issues)


def test_a_slash_class_share_from_the_broker_is_the_same_symbol(world):
    a1, _a2, brokers, _h = world
    brokers[a1.id].positions = [{"symbol": "BRK/B", "current_price": 470.0, "qty": 3.0}]
    _open(a1.id, "BRK.B")
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.broker_qty == {a1.id: {"BRK-B": 3.0}} and [l.symbol for l in data.lots] == ["BRK-B"]


# ---- TastyTrade: the stored broker transaction history -----------------------------------------------------------

class TastyLike:
    """Answers exactly two calls -- the positions read and the share-movement read -- and records their ORDER and how
    many history reads ran at once; anything else asked of it is a violation."""

    def __init__(self, positions, rows=(), fail=None, delay=0.0):
        self.positions = positions
        self.rows = list(rows)
        self.fail = fail
        self.delay = delay
        self.order = []
        self.violations = []
        self.in_flight = 0
        self.max_in_flight = 0

    def get_positions(self):
        self.order.append("positions")
        return self.positions

    def read_share_movements(self, start_date, *, stop=None):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            self.order.append(("history", start_date))
            if self.delay:
                time.sleep(self.delay)
            if self.fail is not None:
                raise self.fail
            return {"rows": [dict(r) for r in self.rows], "pages": 1, "total_items": len(self.rows),
                    "requested_from": start_date}
        finally:
            self.in_flight -= 1

    def __getattr__(self, name):
        if not name.startswith("__"):
            self.violations.append(name)
        raise AttributeError(name)


def _tasty(monkeypatch, account_id, **kw):
    fake = TastyLike([{"symbol": "AAOI", "current_price": 38.0, "qty": 10.6809}], **kw)
    monkeypatch.setattr(svc, "get_account_instance_from_id", lambda i: fake if i == account_id else None)
    return fake


def _row(rid=1, symbol="aaoi", qty=-2.0, when=datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)):
    return {"id": rid, "symbol": symbol, "underlying": symbol, "quantity": qty, "price": 35.0, "executed_at": when,
            "kind": "trade", "detail": "Trade / Sell to Close", "transaction_type": "Trade",
            "sub_type": "Sell to Close", "instrument_type": "Equity", "action": "Sell to Close", "reverses_id": None}


@pytest.mark.api_db
def test_a_tastytrade_account_is_asked_for_its_positions_then_its_history_and_nothing_else(world, monkeypatch):
    a1, *_ = world
    fake = _tasty(monkeypatch, a1.id, rows=[_row()])
    data = svc.load_heatmap_data(a1.id, NOW)
    assert fake.order == ["positions", ("history", date(2025, 12, 28))]       # 3 days before the year's reference
    assert fake.violations == []
    hist = data.market.broker_history[a1.id]
    assert hist.failure is None
    assert [(m.symbol, m.quantity, m.price, m.kind, m.id) for m in hist.moves] == [("AAOI", -2.0, 35.0, "trade", 1)]
    assert hist.covers_from == datetime(2025, 12, 30, tzinfo=timezone.utc)
    assert hist.positions_at is not None


@pytest.mark.api_db
def test_after_a_restart_the_stored_copy_is_used_and_one_small_window_is_read(world, monkeypatch):
    from ba2_common.core.market_calendar import NY_TZ
    a1, *_ = world
    fake = _tasty(monkeypatch, a1.id, rows=[_row()])
    svc.load_heatmap_data(a1.id, NOW)
    svc.clear_caches()                                        # "a new process": only the database remains
    data = svc.load_heatmap_data(a1.id, NOW)
    today_ny = datetime.now(NY_TZ).date()
    assert [step for step in fake.order if step != "positions"] == [
        ("history", date(2025, 12, 28)), ("history", today_ny - timedelta(days=7))]
    assert [m.id for m in data.market.broker_history[a1.id].moves] == [1]


def test_an_account_without_the_share_read_gets_no_broker_history(world):
    a1, *_ = world
    _open(a1.id, "AAPL")
    assert svc.load_heatmap_data(a1.id, NOW).market.broker_history == {}


@pytest.mark.api_db
def test_a_failed_history_read_is_redacted_and_the_positions_stand(world, monkeypatch):
    a1, *_ = world
    _tasty(monkeypatch, a1.id, fail=ConnectionError("GET /accounts/5WX00000/transactions?apikey=SECRET9 failed"))
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.broker_qty == {a1.id: {"AAOI": 10.6809}}
    why = data.market.broker_history[a1.id].failure
    assert "ConnectionError" in why and "/accounts/***" in why
    assert "5WX00000" not in why and "SECRET9" not in why


@pytest.mark.api_db
def test_a_history_not_ready_in_time_says_still_loading_and_is_stored_for_the_next_load(world, monkeypatch):
    from ba2_trade_platform.services import broker_share_history as bsh
    a1, *_ = world
    monkeypatch.setattr(bsh, "WAIT_S", 0.05)
    _tasty(monkeypatch, a1.id, rows=[_row()], delay=0.5)
    began = time.monotonic()
    data = svc.load_heatmap_data(a1.id, NOW)
    assert time.monotonic() - began < 0.5
    assert data.market.broker_qty == {a1.id: {"AAOI": 10.6809}}
    assert data.market.broker_history[a1.id].failure == "broker history still loading, reload"
    for _ in range(40):
        if bsh.load_store(a1.id) is not None:
            break
        time.sleep(0.05)
    assert bsh.load_store(a1.id) is not None


@pytest.mark.api_db
def test_concurrent_loads_never_issue_concurrent_history_requests(world, monkeypatch):
    a1, *_ = world
    fake = _tasty(monkeypatch, a1.id, rows=[_row()], delay=0.2)
    loads = [threading.Thread(target=svc.load_heatmap_data, args=(scope, NOW)) for scope in (a1.id, None)]
    for t in loads:
        t.start()
    for t in loads:
        t.join(10)
    assert fake.max_in_flight == 1
    # one sync, plus at most one queued behind it for the load whose positions came after it started
    assert 1 <= len([step for step in fake.order if step != "positions"]) <= 2


@pytest.mark.api_db
def test_the_platforms_filled_orders_reach_the_cross_check(world, monkeypatch):
    a1, *_ = world
    _tasty(monkeypatch, a1.id)
    create_trading_order(a1.id, symbol="AAOI", quantity=1.38986, side=OrderDirection.BUY, transaction_id=None,
                         status=OrderStatus.FILLED, filled_qty=1.38986, open_price=30.0,
                         created_at=datetime(2026, 11, 23, 14, 59, tzinfo=timezone.utc))
    data = svc.load_heatmap_data(a1.id, NOW)
    [order] = data.market.platform_orders[a1.id]
    assert (order.symbol, order.side, order.quantity) == ("AAOI", "BUY", 1.38986)


# ---- the tiles never wait on, or fail because of, the history ------------------------------------------------------

@pytest.mark.api_db
@pytest.mark.parametrize("target,error", [("platform_orders", RuntimeError("database is locked")),
                                          ("request_sync", AttributeError("no attribute 'read_share_movements'")),
                                          ("history_from_store", KeyError("executed_at"))])
def test_a_failure_in_the_history_path_leaves_every_tile_standing(world, monkeypatch, target, error):
    from ba2_trade_platform.services import broker_share_history as bsh
    a1, _a2, _b, history_calls = world
    _tasty(monkeypatch, a1.id, rows=[_row()])

    def boom(*a, **k):
        raise error

    if target == "platform_orders":
        monkeypatch.setattr(svc, "_platform_orders", boom)
    else:
        monkeypatch.setattr(bsh, target, boom)
    data = svc.load_heatmap_data(a1.id, NOW)
    assert data.market.broker_qty == {a1.id: {"AAOI": 10.6809}}
    assert data.market.prices["AAOI"] == 38.0
    assert "AAOI" in data.market.closes_loading or "AAOI" in data.market.closes   # the closes were asked for
    assert "AAOI" in data.split_symbols                                    # and the split calendar
    assert data.market.broker_history[a1.id].failure


@pytest.mark.api_db
def test_the_history_is_read_while_the_tile_inputs_are_read(world, monkeypatch):
    a1, _a2, _b, _h = world
    _tasty(monkeypatch, a1.id, rows=[_row()], delay=1.5)
    real_labels = svc._labels

    def slow_labels(*a, **k):                # a slow tile-input step: the history read runs beside it
        time.sleep(1.5)
        return real_labels(*a, **k)

    monkeypatch.setattr(svc, "_labels", slow_labels)
    began = time.monotonic()
    data = svc.load_heatmap_data(a1.id, NOW)
    assert time.monotonic() - began < 2.6                       # side by side (1.5 s), not one after the other (3 s)
    assert data.market.broker_history[a1.id].failure is None
