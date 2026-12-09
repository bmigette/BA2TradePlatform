"""Platform <-> TastyTrade EQUITY symbol spelling. Pure; broker-only (imported by ``TastyTradeAccount`` alone).

The platform writes a share class with a DOT (``BRK.B``: Alpaca's spelling, and IB's after
``ibkr_mapping.from_ib_symbol``). TastyTrade writes it with a SLASH (``BRK/B``) and does not know the dot:
probed 2026-12-05, ``/market-data/by-type?equity=BRK/B`` answered a quote while ``BRK.B`` and ``BRK-B`` were
silently LEFT OUT of the reply (no error) -- so an untranslated symbol reads as "unpriced" / "unknown at the
broker" instead of failing. Every symbol crossing the TastyTrade adapter boundary therefore goes through
these two functions, in both directions.

No guessing: a spelling outside the grammar below (an FMP ``BRK-B``, an IB ``BRK B``, the broker's own
``BRK/B`` handed in as a platform symbol, an OCC option string) raises ``UnmappableTastytradeSymbol``.
"""
import re
from typing import Optional

#: A platform equity ticker: letters/digits, optionally ONE ``.``-separated class suffix.
_PLATFORM_EQUITY = re.compile(r"[A-Z0-9]+(?:\.[A-Z0-9]+)?")
#: A TastyTrade equity symbol: letters/digits, optionally ONE ``/``-separated class suffix.
_TASTYTRADE_EQUITY = re.compile(r"[A-Z0-9]+(?:/[A-Z0-9]+)?")


class UnmappableTastytradeSymbol(ValueError):
    """A symbol that has no defined spelling on the other side of the TastyTrade boundary."""


def _norm(symbol) -> str:
    return symbol.strip().upper() if isinstance(symbol, str) else ""


def to_tastytrade_equity_symbol(symbol: Optional[str]) -> str:
    """Platform ticker -> TastyTrade equity symbol (``BRK.B`` -> ``BRK/B``; ``AAPL`` unchanged)."""
    s = _norm(symbol)
    if _PLATFORM_EQUITY.fullmatch(s):
        return s.replace(".", "/")
    hint = ""
    if _TASTYTRADE_EQUITY.fullmatch(s):
        hint = f" ({s!r} is TastyTrade's own spelling; the platform symbol is {s.replace('/', '.')!r})"
    elif re.fullmatch(r"[A-Z0-9]+[- ][A-Z0-9]+", s):
        hint = f" (share classes are written with a dot on the platform: {re.sub('[- ]', '.', s)!r})"
    raise UnmappableTastytradeSymbol(
        f"{symbol!r} is not a platform equity symbol TastyTrade can be asked about{hint}")


def from_tastytrade_equity_symbol(symbol: Optional[str]) -> str:
    """TastyTrade equity symbol -> platform ticker (``BRK/B`` -> ``BRK.B``; ``AAPL`` unchanged)."""
    s = _norm(symbol)
    if _TASTYTRADE_EQUITY.fullmatch(s):
        return s.replace("/", ".")
    raise UnmappableTastytradeSymbol(f"TastyTrade symbol {symbol!r} is not an equity symbol the platform can spell")


def is_tastytrade_equity_symbol(symbol: Optional[str]) -> bool:
    """Whether ``symbol`` has the shape of a TastyTrade equity symbol (a future ``/ESZ6`` or an OCC string does not)."""
    return bool(_TASTYTRADE_EQUITY.fullmatch(_norm(symbol)))
