"""App <-> Alpaca EQUITY symbol spelling for share classes. Pure; used by the Alpaca adapter alone.

On an Alpaca account the app writes a share class with a DASH (``BRK-B``): that is what the screener, the experts, the price
history and the backtest use, so it is what orders and transactions store. Alpaca writes a DOT (``BRK.B``) and answers the dash
with "asset not found" (dev orders 3453 and 3461, 2026-12). Every equity symbol crossing the adapter goes through these two
functions, in BOTH directions: translating only what is sent would store a ``BRK-B`` transaction beside a ``BRK.B`` position,
which the reconciler reads as "the broker holds nothing" and closes in the books.

ONE spelling per account: an ORDER for a dotted symbol is refused (``to_alpaca_symbol``), because its position would come back
with a dash and match nothing. Lookups (price, asset facts) change nothing and take either (``alpaca_lookup_symbol``). (TastyTrade accounts use the dot, ``ba2_common.core.tastytrade_symbols``.)

Only a ONE-LETTER class suffix is translated. Everything else (plain tickers, option contracts, crypto pairs, preferreds,
warrants) passes unchanged in both directions.
"""
import re

_APP_CLASS = re.compile(r"([A-Z]{1,5})-([A-Z])")
_ALPACA_CLASS = re.compile(r"([A-Z]{1,5})\.([A-Z])")


class WrongShareClassSpelling(ValueError):
    """The app handed the Alpaca adapter a share class in Alpaca's spelling."""


def to_alpaca_symbol(symbol: str) -> str:
    """``BRK-B`` -> ``BRK.B``; raises for ``BRK.B``; anything else unchanged."""
    text = symbol.strip().upper()
    if _ALPACA_CLASS.fullmatch(text):
        raise WrongShareClassSpelling(
            f"{symbol!r}: on an Alpaca account the app writes share classes with a dash ({text.replace('.', '-')!r})")
    match = _APP_CLASS.fullmatch(text)
    return f"{match[1]}.{match[2]}" if match else symbol


def alpaca_lookup_symbol(symbol: str) -> str:
    """``BRK-B`` and ``BRK.B`` -> ``BRK.B``; anything else unchanged. For reads only."""
    return to_alpaca_symbol(from_alpaca_symbol(symbol))


def from_alpaca_symbol(symbol):
    """``BRK.B`` -> ``BRK-B``; anything else, None included, unchanged."""
    match = _ALPACA_CLASS.fullmatch(symbol) if isinstance(symbol, str) else None
    return f"{match[1]}-{match[2]}" if match else symbol
