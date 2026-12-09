"""Platform <-> TastyTrade equity symbol spelling (share classes: ``BRK.B`` <-> ``BRK/B``).

TastyTrade's market-data and instrument endpoints know a share class ONLY with a slash: probed
2026-12-05 against ``/market-data/by-type``, ``equity=BRK/B`` answered a quote while ``BRK.B`` and
``BRK-B`` were silently left out of the reply.
"""
import pytest

from ba2_common.core import tastytrade_symbols as T


@pytest.mark.parametrize("platform, tasty", [
    ("AAPL", "AAPL"),
    ("BRK.B", "BRK/B"),
    ("BF.B", "BF/B"),
    ("MOG.A", "MOG/A"),
    (" brk.b ", "BRK/B"),
    ("A", "A"),
])
def test_platform_to_tastytrade(platform, tasty):
    assert T.to_tastytrade_equity_symbol(platform) == tasty


@pytest.mark.parametrize("tasty, platform", [
    ("AAPL", "AAPL"),
    ("BRK/B", "BRK.B"),
    ("BF/B", "BF.B"),
    (" brk/b ", "BRK.B"),
])
def test_tastytrade_to_platform(tasty, platform):
    assert T.from_tastytrade_equity_symbol(tasty) == platform


@pytest.mark.parametrize("symbol", ["AAPL", "BRK.B", "BF.B", "X"])
def test_round_trip(symbol):
    assert T.from_tastytrade_equity_symbol(T.to_tastytrade_equity_symbol(symbol)) == symbol


@pytest.mark.parametrize("bad", [
    "BRK/B",        # the broker's own spelling handed in as a platform symbol
    "BRK-B",        # FMP's spelling: TastyTrade would silently answer nothing for it
    "BRK B",        # IB's spelling
    "BRK.B.C",
    ".B", "BRK.", "",
    None,
    "AAPL  260918C00150000",   # an OCC option symbol is not an equity
])
def test_an_unmappable_platform_symbol_is_refused_loudly(bad):
    with pytest.raises(T.UnmappableTastytradeSymbol) as info:
        T.to_tastytrade_equity_symbol(bad)
    assert isinstance(info.value, ValueError)


def test_the_refusal_of_a_slash_names_the_platform_spelling():
    with pytest.raises(T.UnmappableTastytradeSymbol, match=r"BRK\.B"):
        T.to_tastytrade_equity_symbol("BRK/B")


@pytest.mark.parametrize("bad", ["BRK.B", "BRK-B", "/ESZ6", "BRK/", "", None, "A/B/C"])
def test_an_unmappable_broker_symbol_is_refused_loudly(bad):
    with pytest.raises(T.UnmappableTastytradeSymbol):
        T.from_tastytrade_equity_symbol(bad)


@pytest.mark.parametrize("symbol, expected", [
    ("BRK/B", True), ("AAPL", True), ("/ESZ6", False), ("BRK.B", False),
    ("AAPL  260918C00150000", False), ("", False), (None, False),
])
def test_is_tastytrade_equity_symbol(symbol, expected):
    assert T.is_tastytrade_equity_symbol(symbol) is expected
