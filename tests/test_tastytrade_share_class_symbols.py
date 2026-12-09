"""Share-class tickers across the TastyTrade adapter boundary: the platform says ``BRK.B``, TastyTrade ``BRK/B``.

Probed 2026-12-05 (read-only ``/market-data/by-type``): ``equity=BRK/B`` is quoted, ``BRK.B`` / ``BRK-B`` are silently
left out of the reply. Before the mapping, a ``BRK.B`` label symbol was refused as "unknown at the broker", left
unpriced, given no margin data and could not be ordered; a held ``BRK/B`` position never matched the platform's
``BRK.B`` transactions. Every symbol in or out of the adapter now goes through ``ba2_common.core.tastytrade_symbols``.
"""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from tastytrade.order import InstrumentType as TTInstrumentType

from ba2_common.core.tastytrade_symbols import UnmappableTastytradeSymbol
from tests.test_tastytrade_account import (
    _FakeEquity, _bare_account, _history_by_type, _margin_entry, _margin_report, _money_movement,
    _placed_order, _precision, _quote, _quotes, _tt_position, _wire_margin_sources,
)


# --------------------------------------------------------------------------- symbol existence (the label "add" gate)

def test_symbols_exist_asks_the_broker_for_the_slash_and_answers_for_the_dot():
    acct = _bare_account()
    fake_get = AsyncMock(return_value=[_FakeEquity("BRK/B"), _FakeEquity("AAPL")])

    with patch("tastytrade.instruments.Equity.get", new=fake_get):
        result = acct.symbols_exist(["BRK.B", "AAPL"])

    assert fake_get.call_args.args[1] == ["BRK/B", "AAPL"]
    assert result == {"BRK.B": True, "AAPL": True}


def test_symbols_exist_refuses_an_unmappable_spelling_without_asking_the_broker():
    acct = _bare_account()
    fake_get = AsyncMock(return_value=[_FakeEquity("AAPL")])

    with patch("tastytrade.instruments.Equity.get", new=fake_get):
        result = acct.symbols_exist(["BRK-B", "AAPL"])

    assert result == {"BRK-B": False, "AAPL": True}
    assert fake_get.call_args.args[1] == ["AAPL"]


# --------------------------------------------------------------------------- prices

def test_bulk_price_is_asked_with_the_slash_and_keyed_by_the_dot(monkeypatch):
    asked = _quotes(monkeypatch, [_quote("BRK/B", mark="583.06"), _quote("AAPL", mark="344.86")])
    acct = _bare_account()

    prices = acct._get_instrument_current_price_impl(["BRK.B", "AAPL"], "mark")

    assert asked == [["BRK/B", "AAPL"]]
    assert prices == {"BRK.B": pytest.approx(583.06), "AAPL": pytest.approx(344.86)}


def test_bulk_price_leaves_an_unmappable_symbol_unpriced_and_unasked(monkeypatch):
    asked = _quotes(monkeypatch, [_quote("AAPL", mark="344.86")])
    acct = _bare_account()

    prices = acct._get_instrument_current_price_impl(["BRK-B", "AAPL"], "mark")

    assert asked == [["AAPL"]]
    assert prices == {"BRK-B": None, "AAPL": pytest.approx(344.86)}


def test_single_price_is_asked_with_the_slash(monkeypatch):
    asked = []

    async def fake(session, symbol, instrument_type):
        asked.append(symbol)
        return _quote(symbol, mark="583.06")

    monkeypatch.setattr("tastytrade.market_data.get_market_data", fake)
    acct = _bare_account()

    assert acct._get_instrument_current_price_impl("BRK.B", "mark") == pytest.approx(583.06)
    assert asked == ["BRK/B"]


def test_public_price_seam_keys_the_cache_by_the_platform_symbol(monkeypatch):
    _quotes(monkeypatch, [_quote("BRK/B", mark="583.06")])
    acct = _bare_account()

    assert acct.get_instrument_current_price(["BRK.B"], price_type="mark") == {"BRK.B": pytest.approx(583.06)}


# --------------------------------------------------------------------------- positions

def test_a_held_share_class_is_reported_with_the_platform_symbol_and_its_quote(monkeypatch):
    asked = _quotes(monkeypatch, [_quote("BRK/B", mark="583.06")])
    acct = _bare_account()
    acct._account.get_positions = AsyncMock(return_value=[
        _tt_position(symbol="BRK/B", quantity="2", average_open_price="500", close_price="580", mark_price="590")])

    positions = acct.get_positions()

    assert [p.symbol for p in positions] == ["BRK.B"]
    assert positions[0].current_price == pytest.approx(583.06)      # the quote mark, not the positions midpoint
    assert asked == [["BRK/B"]]


def test_an_equity_position_with_an_unspellable_symbol_keeps_its_raw_symbol_and_is_named(monkeypatch, caplog):
    """One odd broker symbol must not blind the whole book (refresh, allocator, floating P/L, protective sweeps):
    that row is reported exactly as before the mapping (raw), named at ERROR; every other row is unaffected."""
    _quotes(monkeypatch, [_quote("AAPL", mark="151"), _quote("BRK/B", mark="583.06")])
    acct = _bare_account()
    acct._account.get_positions = AsyncMock(return_value=[
        _tt_position(symbol="AAPL"), _tt_position(symbol="ODD-X", mark_price="12.5"),
        _tt_position(symbol="BRK/B")])

    with caplog.at_level("ERROR"):
        positions = acct.get_positions()

    assert positions is not None
    prices = {p.symbol: p.current_price for p in positions}
    assert prices == {"AAPL": pytest.approx(151.0), "ODD-X": pytest.approx(12.5), "BRK.B": pytest.approx(583.06)}
    assert any("ODD-X" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


def test_a_mixed_book_maps_only_the_equity_share_class(monkeypatch):
    """Equity (incl. BRK/B), an equity option, a future and crypto together: the book is readable, BRK/B is BRK.B,
    and the non-equity rows are skipped exactly as before the mapping (get_positions is the EQUITY book)."""
    asked = _quotes(monkeypatch, [_quote("AAPL", mark="151"), _quote("BRK/B", mark="583.06")])
    acct = _bare_account()
    acct._account.get_positions = AsyncMock(return_value=[
        _tt_position(symbol="AAPL"),
        _tt_position(symbol="BRK/B"),
        _tt_position(symbol="BRK/B 261218C00500000", multiplier=100, instrument_type=TTInstrumentType.EQUITY_OPTION),
        _tt_position(symbol="/ESZ6", multiplier=50, instrument_type=TTInstrumentType.FUTURE),
        _tt_position(symbol="BTC/USD", instrument_type=TTInstrumentType.CRYPTOCURRENCY)])

    positions = acct.get_positions()

    assert positions is not None
    assert [p.symbol for p in positions] == ["AAPL", "BRK.B"]
    assert asked == [["AAPL", "BRK/B"]]                       # only equities are quoted, in the broker's spelling


# --------------------------------------------------------------------------- margin / fractionable metadata

def test_margin_info_describes_the_share_class_under_its_platform_symbol():
    from ba2_trade_platform.core.account_types import MARGIN_SOURCE_POSITION

    acct = _bare_account()
    acct._account.margin_or_cash = "Margin"
    acct._load_margin_rate_cache = lambda: {}
    acct._store_margin_rate_cache = lambda learned: None
    equity_patch, precision_patch = _wire_margin_sources(
        acct,
        equities=[_FakeEquity("BRK/B")],
        report=_margin_report(_margin_entry("BRK/B", "580")),
        precisions=[_precision(value=5), _precision(value=3, symbol="BRK/B")],
        positions=[_tt_position(symbol="BRK/B", quantity="2", mark_price="580")])

    with equity_patch as fake_get, precision_patch, \
            patch("tastytrade.market_data.get_market_data_by_type",
                  new=AsyncMock(return_value=[_quote("BRK/B", mark="580")])):
        info = acct.get_symbol_margin_info(["brk.b"])

    assert fake_get.call_args.args[1] == ["BRK/B"]
    assert list(info) == ["BRK.B"]
    assert info["BRK.B"].symbol == "BRK.B"
    assert info["BRK.B"].initial_margin_rate == pytest.approx(0.5)     # 580 / (2 x 580)
    assert info["BRK.B"].source == MARGIN_SOURCE_POSITION
    assert info["BRK.B"].fractionable is True
    assert info["BRK.B"].min_trade_increment == pytest.approx(0.001)  # the broker's per-symbol row, keyed BRK/B


def test_margin_info_skips_only_an_unspellable_row_of_the_broker_reply(caplog):
    acct = _bare_account()
    acct._account.margin_or_cash = "Margin"
    acct._load_margin_rate_cache = lambda: {}
    acct._store_margin_rate_cache = lambda learned: None
    equity_patch, precision_patch = _wire_margin_sources(
        acct,
        equities=[_FakeEquity("ODD-X"), _FakeEquity("BRK/B")],
        report=_margin_report(),
        precisions=[_precision(value=5)],
        positions=[])

    with equity_patch, precision_patch, caplog.at_level("ERROR"):
        info = acct.get_symbol_margin_info(["BRK.B"])

    assert list(info) == ["BRK.B"]
    assert any("ODD-X" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


# --------------------------------------------------------------------------- orders

def test_an_order_for_the_dot_is_built_on_the_slash_instrument():
    from tests.test_tastytrade_account import _tt_trading_order
    _account_def, order = _tt_trading_order(symbol="BRK.B", quantity=2.0)
    acct = _bare_account()
    fake_get = AsyncMock(return_value=_FakeEquity("BRK/B", is_fractional_quantity_eligible=False))

    with patch("tastytrade.instruments.Equity.get", new=fake_get):
        new_order = acct._build_new_order(order)

    assert fake_get.call_args.args[1] == "BRK/B"
    assert new_order.legs[0].symbol == "BRK/B"


def test_an_order_for_an_unmappable_symbol_is_refused_before_the_broker_is_asked():
    from tests.test_tastytrade_account import _tt_trading_order
    _account_def, order = _tt_trading_order(symbol="BRK-B", quantity=2.0)
    acct = _bare_account()
    fake_get = AsyncMock(return_value=_FakeEquity("BRK-B"))

    with patch("tastytrade.instruments.Equity.get", new=fake_get), \
            pytest.raises(UnmappableTastytradeSymbol):
        acct._build_new_order(order)
    fake_get.assert_not_called()


def test_a_broker_order_maps_back_to_the_platform_symbol():
    acct = _bare_account()

    assert acct.tastytrade_order_to_tradingorder(_placed_order(symbol="BRK/B")).symbol == "BRK.B"


def test_an_equity_option_order_on_brk_b_maps_its_underlying_to_the_dot():
    from tastytrade.order import Leg, OrderAction

    acct = _bare_account()
    order = _placed_order(symbol="BRK/B").model_copy(update={"legs": [
        Leg(instrument_type=TTInstrumentType.EQUITY_OPTION, symbol="BRK/B 261218C00500000",
            action=OrderAction.BUY_TO_OPEN, quantity=Decimal("1"))]})

    assert acct.tastytrade_order_to_tradingorder(order).symbol == "BRK.B"


def test_protective_tick_lookup_asks_for_the_slash():
    acct = _bare_account()
    fake_get = AsyncMock(return_value=SimpleNamespace(symbol="BRK/B", tick_sizes=None))

    with patch("tastytrade.instruments.Equity.get", new=fake_get):
        acct.equity_tick_sizes("BRK.B")

    assert fake_get.call_args.args[1] == "BRK/B"


# --------------------------------------------------------------------------- history: fills, dividends, transfers

def _trade(underlying, action="Buy to Open", instrument_type=TTInstrumentType.EQUITY, qty="2", price="580"):
    return SimpleNamespace(underlying_symbol=underlying, symbol=underlying, quantity=Decimal(qty),
                           transaction_date=date(2026, 12, 1), price=Decimal(price), action=action,
                           instrument_type=instrument_type)


def test_filled_trades_report_the_platform_symbol_and_filter_with_the_slash():
    acct = _bare_account()
    acct._account.get_history = AsyncMock(return_value=[_trade("BRK/B")])

    trades = acct.get_filled_trades_strict(symbol="BRK.B")

    assert acct._account.get_history.call_args.kwargs["symbol"] == "BRK/B"
    assert [t["symbol"] for t in trades] == ["BRK.B"]


def test_filled_trades_leave_non_equity_symbols_as_the_broker_wrote_them():
    acct = _bare_account()
    acct._account.get_history = AsyncMock(return_value=[
        _trade("/ESZ6", instrument_type=TTInstrumentType.FUTURE),
        _trade("BTC/USD", instrument_type=TTInstrumentType.CRYPTOCURRENCY)])

    assert [t["symbol"] for t in acct.get_filled_trades_strict()] == ["/ESZ6", "BTC/USD"]


def test_dividends_and_cash_transfers_report_the_platform_symbol():
    acct = _bare_account()
    acct._account.get_history = _history_by_type(money_movement=[
        _money_movement(1, "Dividend", "1.50", symbol="BRK/B", underlying_symbol="BRK/B")])

    dividends = acct.get_dividends_strict(symbol="BRK.B")
    transfers = acct.get_cash_transfers()

    assert [d["symbol"] for d in dividends] == ["BRK.B"]
    assert [t.symbol for t in transfers] == ["BRK.B"]
    assert all(c.kwargs.get("symbol") == "BRK/B" for c in acct._account.get_history.call_args_list[:2])


def test_dividend_metadata_is_asked_with_the_slash_and_keyed_by_the_dot():
    acct = _bare_account()
    fake = AsyncMock(return_value=[SimpleNamespace(symbol="BRK/B", dividend_rate_per_share=None,
                                                   dividend_ex_date=None, dividend_next_date=None,
                                                   dividend_pay_date=None, dividend_yield=None)])

    with patch("tastytrade.metrics.get_market_metrics", new=fake):
        meta = acct.get_dividend_metadata(["BRK.B"])

    assert fake.call_args.args[1] == ["BRK/B"]
    assert list(meta) == ["BRK.B"]


# --------------------------------------------------------------------------- the allocator, end to end on the seam

def test_the_allocator_sees_a_held_and_priced_brk_b(monkeypatch):
    from ba2_trade_platform.core import portfolio_allocation_service as svc

    _quotes(monkeypatch, [_quote("BRK/B", mark="583.06")])
    monkeypatch.setattr(svc, "_partition_open_transaction_ids", lambda account_id, symbols: ({}, {}))
    acct = _bare_account()
    acct._account.get_positions = AsyncMock(return_value=[
        _tt_position(symbol="BRK/B", quantity="2", average_open_price="500", mark_price="590")])

    states = svc.build_position_states(acct, ["brk.b"])

    assert list(states) == ["BRK.B"]
    assert states["BRK.B"].quantity == pytest.approx(2.0)
    assert states["BRK.B"].price == pytest.approx(583.06)
