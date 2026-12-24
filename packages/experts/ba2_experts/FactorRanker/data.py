"""Bulk data-fetch adapters for FactorRanker.

Two layers:

* **Pure transforms** (``enterprise_value``, ``return_on_equity``,
  ``accruals_ratio``, ``days_since``, ``estimate_std_from_range``,
  ``build_value_inputs``, ``build_quality_inputs``) — derive the exact dict shapes
  the factor calculators in ``factors.py`` consume. These are unit tested.
* **Thin fetchers** (``fetch_close_prices``, ``fetch_value_inputs``,
  ``fetch_quality_inputs``, ``fetch_pead_inputs``) — loop the universe over the
  existing FMP providers, applying the pure transforms. Network I/O; not unit
  tested (the expert mocks these). Per-symbol failures are logged and skipped so
  one bad symbol never kills the batch.

v1 uses the most recent *annual* statements for value/quality (simpler and robust);
momentum uses ~400 calendar days of daily closes.

ERROR POLICY (fetch_value_inputs / fetch_quality_inputs / fetch_pead_inputs): the
per-symbol skip above is for SYMBOL-level gaps -- a thin small-cap missing a balance
sheet, no analyst estimates yet, that kind of thing -- and stays intentional; do not
make this file DeterministicScorer's "propagate everything but OSError" (that policy
is for a hermetic backtest, where any silent gap breaks reproducibility; it is wrong
here and would turn one normal missing-data symbol into a dead universe). The one
exception is ``FMPError``: a rate-limit/quota failure hits every symbol identically,
so 400 individual "dropping SYM (data unavailable)" warnings is worse than one loud
failure. Each fetcher below re-raises ``FMPError`` before its per-symbol catch-all.
``FMPNoAnswer`` (a timeout, a 5xx: no quota problem) is a symbol-level gap like the others, until
``NoAnswerTally`` calls it an outage: 3 in a row, or more than ``SCREENER_DATA_FAILURE_MAX_FRACTION``
(10 %, the limit of the screener that feeds this expert) of the list. A ranking of whatever survived an
outage would sell the held names it could not read; for the same reason ONE held name without an answer
fails the analysis (``held``, passed by the expert).
"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

import pandas as pd

from ba2_common.core.estimates_pit import EstimatesNotPointInTime
from ba2_common.logger import logger
from ba2_providers.fmp_common import FMPError, FMPNoAnswer, FMPOutage, NoAnswerTally
from ba2_providers.StockScreener import SCREENER_DATA_FAILURE_MAX_FRACTION


def _tally(what: str, symbols, held=()) -> NoAnswerTally:
    return NoAnswerTally(f"FactorRanker {what}", len(symbols), SCREENER_DATA_FAILURE_MAX_FRACTION, held=held)


def _routed_details(details=None):
    """The ``fundamentals_details()`` the fetchers read: the caller's (the expert passes its bundle's, so a
    backtest's estimates source applies), else the LIVE bundle's -- FMP statements, estimates from the
    ``data_provider_estimates`` setting. Replaces the direct ``FMPCompanyDetailsProvider()`` constructions."""
    if details is not None:
        return details
    from ba2_common.core.estimates_router import EstimatesRoutedDetails
    from ba2_common.core.estimates_source import live_estimates_source
    from ba2_providers import get_provider
    from ba2_providers.fundamentals.details.FMPCompanyDetailsProvider import FMPCompanyDetailsProvider
    base = FMPCompanyDetailsProvider()
    source = live_estimates_source()
    return EstimatesRoutedDetails(base, base if source == "fmp" else get_provider("estimates", source), source)


# --------------------------------------------------------------------------- #
# Pure transforms (unit tested)
# --------------------------------------------------------------------------- #

def enterprise_value(market_cap: Optional[float], total_debt: Optional[float],
                     cash: Optional[float]) -> float:
    """EV = market cap + total debt - cash. Missing components count as 0."""
    return (market_cap or 0.0) + (total_debt or 0.0) - (cash or 0.0)


def return_on_equity(net_income: Optional[float], equity: Optional[float]) -> Optional[float]:
    """ROE = net income / shareholder equity, or None if not computable."""
    if net_income is None or not equity:
        return None
    return net_income / equity


def accruals_ratio(net_income: Optional[float], operating_cash_flow: Optional[float],
                   total_assets: Optional[float]) -> Optional[float]:
    """Sloan accruals proxy = (net income - operating cash flow) / total assets.

    High accruals (earnings not backed by cash) signal lower quality. None when
    any input is missing or total assets is zero.
    """
    if net_income is None or operating_cash_flow is None or not total_assets:
        return None
    return (net_income - operating_cash_flow) / total_assets


def days_since(report_date: Optional[datetime], as_of: Optional[datetime] = None) -> Optional[int]:
    """Whole days between an earnings report date and ``as_of`` (default: now)."""
    if report_date is None:
        return None
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    return (as_of - report_date).days


def estimate_std_from_range(high: Optional[float], low: Optional[float]) -> Optional[float]:
    """Approximate cross-analyst EPS dispersion as range/4 (None if no usable range)."""
    if high is None or low is None:
        return None
    spread = high - low
    if spread <= 0:
        return None
    return spread / 4.0


def build_value_inputs(eps_ttm: Optional[float], price: Optional[float], fcf_ttm: Optional[float],
                       market_cap: Optional[float], total_debt: Optional[float],
                       cash: Optional[float]) -> Dict[str, Optional[float]]:
    """Assemble the dict consumed by ``factors.value_score``."""
    return {
        "eps_ttm": eps_ttm,
        "price": price,
        "fcf_ttm": fcf_ttm,
        "enterprise_value": enterprise_value(market_cap, total_debt, cash),
    }


def build_quality_inputs(net_income: Optional[float], equity: Optional[float],
                         gross_profit: Optional[float], total_assets: Optional[float],
                         operating_cash_flow: Optional[float]) -> Dict[str, Optional[float]]:
    """Assemble the dict consumed by ``factors.quality_score``."""
    return {
        "roe": return_on_equity(net_income, equity),
        "gross_profit": gross_profit,
        "total_assets": total_assets,
        "accruals_ratio": accruals_ratio(net_income, operating_cash_flow, total_assets),
    }


# --------------------------------------------------------------------------- #
# Thin fetchers (network I/O — not unit tested; the expert mocks these)
# --------------------------------------------------------------------------- #

def _first_statement(result: Optional[dict], key: str) -> dict:
    """Return the most recent statement dict from a provider's dict result."""
    if not result:
        return {}
    items = result.get(key) or []
    return items[0] if items else {}


def _require_statement(result, key: str, label: str) -> dict:
    """Validate a provider result and return its most-recent record dict.

    The FMP providers return one of three shapes on failure that must NOT be
    treated as usable data:
      * an error *string* (statement methods' outer except),
      * a dict with an ``"error"`` key (earnings methods' outer except),
      * an unexpected shape missing the expected ``key``.

    Per the FactorRanker contract, any of these — or an empty record list —
    means the symbol must be dropped, so we raise a clear ValueError that the
    per-symbol caller logs and skips on.

    Args:
        result: Raw provider return value.
        key: Expected container key ("statements"/"earnings"/"estimates").
        label: Human-readable name for the dataset, used in the error message.

    Returns:
        The most recent record dict.

    Raises:
        ValueError: If the result is not a usable dict containing a non-empty
            list under ``key``.
    """
    if not isinstance(result, dict):
        raise ValueError(f"{label} unavailable (provider returned {type(result).__name__}: {result!r})")
    if "error" in result:
        raise ValueError(f"{label} error: {result['error']}")
    if key not in result:
        raise ValueError(f"{label} unexpected shape (missing '{key}'): {result!r}")
    items = result.get(key) or []
    if not items:
        raise ValueError(f"{label} empty")
    return items[0]


class OhlcvHistoryUnavailable(ValueError):
    """A point-in-time OHLCV read with no provider supplied: refused, and NOT swallowed per symbol."""


def _history_provider(ohlcv_provider, as_of: Optional[datetime], where: str):
    """The OHLCV provider a fetcher reads, through the registry and never a hard-coded class.

    A caller-supplied provider (the backtest's in-memory ``MemoizedOHLCVProvider``, which already
    reads the JOB's history source) is used as is. Without one:

    * ``as_of`` given = a point-in-time (backtest / replay) read. The expert cannot know which
      history the job runs on, and defaulting to FMP here would silently price an Alpaca-history
      job from the FMP cache, so it REFUSES.
    * ``as_of`` None = live, which always reads the live registry's OHLCV provider (``fmp``).
    """
    if ohlcv_provider is not None:
        return ohlcv_provider
    if as_of is not None:
        raise OhlcvHistoryUnavailable(
            f"{where}: a point-in-time read (as_of={as_of}) needs the run's OHLCV provider "
            f"(ohlcv_provider=); refusing to fall back to a history source the job did not choose")
    from ba2_common.core.backtest_context import LIVE_OHLCV_PROVIDER
    from ba2_providers import get_provider
    return get_provider("ohlcv", LIVE_OHLCV_PROVIDER)


def fetch_close_prices(symbols, lookback_days: int = 400,
                       as_of: Optional[datetime] = None,
                       ohlcv_provider=None, held=()) -> Dict[str, pd.Series]:
    """{symbol: daily Close Series}. Symbols that fail to fetch are omitted.

    ``as_of`` is the point-in-time anchor (Phase 1 backtest contract): closes are
    fetched with ``end_date=as_of`` so momentum is computed only from bars on or
    before ``as_of``. ``as_of=None`` (live) maps to ``end_date=now``, which is
    byte-identical to the pre-refactor live fetch (the OHLCV provider's default
    end_date is also "now").

    ``ohlcv_provider`` (transparent backtest speedup): when the backtest threads its
    in-memory ``MemoizedOHLCVProvider`` (via ``_gather``), use it instead of a fresh
    ``FMPOHLCVProvider``. The fetch semantics are unchanged (same ``end_date=as_of``,
    ``lookback_days``, ``interval="1d"``); only the provider object differs, so the
    closes — and therefore momentum — are results-identical. ``None`` (live) falls
    back to the live registry provider (``_history_provider``); with an ``as_of`` it refuses.
    """
    provider = _history_provider(ohlcv_provider, as_of, "FactorRanker.fetch_close_prices")
    end = as_of or datetime.now(timezone.utc)
    out: Dict[str, pd.Series] = {}
    tally = _tally("prices", symbols, held)
    for sym in symbols:
        try:
            df = provider.get_ohlcv_data(sym, end_date=end, lookback_days=lookback_days, interval="1d")
            tally.answered()
            if df is not None and not df.empty and "Close" in df:
                out[sym] = df["Close"].reset_index(drop=True)
        except FMPNoAnswer as e:
            logger.warning(f"FactorRanker: price fetch failed for {sym}: {e}")
            tally.no_answer(sym, e)
        except Exception as e:
            if isinstance(e, FMPError) and sym.upper() in tally.held:
                raise                    # still rate limited after every retry: never sell a holding for that
            logger.warning(f"FactorRanker: price fetch failed for {sym}: {e}")
    return out


def fetch_value_inputs(symbols, as_of: Optional[datetime] = None,
                       ohlcv_provider=None,
                       price_as_of: Optional[Dict[str, float]] = None,
                       details=None, held=()) -> Dict[str, dict]:
    """{symbol: {eps_ttm, price, fcf_ttm, enterprise_value}} from latest annual fundamentals.

    NO-LOOKAHEAD: ``price`` and ``market_cap`` are computed from AS_OF-correct sources,
    NOT from ``FMPCompanyOverviewProvider`` (→ ``fmpsdk.company_profile``), which returns
    the CURRENT snapshot ``price``/``mktCap`` regardless of ``as_of``. Using those at a
    past ``as_of`` would contaminate earnings-yield (E/P) and FCF/EV with today's prices.

    * **price** = the OHLCV provider's close at ``as_of`` (the most recent bar on/before
      ``as_of`` — the same close the momentum factor + the rest of the backtest use).
    * **market cap** = ``as_of price × shares_outstanding``, where shares come from the
      DATED income statement (``weighted_average_shares_outstanding``, point-in-time
      filtered to statements filed on/before ``as_of``).

    If the as_of close or the dated shares are unavailable for a symbol, the symbol is
    dropped (no guessing, no fall-back to the current snapshot — that would re-introduce
    the lookahead).

    ``ohlcv_provider`` (transparent backtest speedup): when supplied (the backtest's
    in-memory ``MemoizedOHLCVProvider``, threaded via ``_gather``) the as_of close is
    read from it instead of a fresh ``FMPOHLCVProvider``. Same fetch semantics
    (``end_date=as_of``, ``lookback_days=400``, ``interval="1d"``), so the value-factor
    price reuses the memoized series and stays results-identical. ``None`` (live) falls
    back to the live registry's OHLCV provider (``_history_provider``).
    """
    explicit_as_of = as_of
    as_of = as_of or datetime.now(timezone.utc)
    details = _routed_details(details)
    # LAZY: only construct a real FMPOHLCVProvider if some symbol actually falls through to
    # the OHLCV-fetch price path below (price_as_of misses it, or the caller passed none at
    # all). When price_as_of fully covers the batch (the metric-store fast path this was
    # built for), this function should hold zero OHLCV history/connections — constructing it
    # unconditionally here defeated that goal and made a store-covered call needlessly depend
    # on FMP_API_KEY being configured.
    _ohlcv_cache: Dict[str, Any] = {}

    def _get_ohlcv():
        if "provider" not in _ohlcv_cache:
            _ohlcv_cache["provider"] = _history_provider(
                ohlcv_provider, explicit_as_of, "FactorRanker.fetch_value_inputs")
        return _ohlcv_cache["provider"]

    out: Dict[str, dict] = {}
    tally = _tally("value inputs", symbols, held)
    for sym in symbols:
        try:
            # as_of MUST be passed by KEYWORD. The 3rd positional parameter is
            # `end_date`, not `as_of`, so `(sym, "annual", as_of, ...)` alone left
            # as_of=None -- which SKIPS the provider's filing-date pre-pass. With
            # lookback_periods set, end_date is ignored too, so the call returned
            # the LATEST annual statement at every historical bar: a 2023 backtest
            # was reading FY2025 financials (verified: fiscal_date_ending
            # 2025-09-27 at as_of 2023-06-15). Live was unaffected (as_of == now).
            income = _require_statement(
                details.get_income_statement(sym, "annual", as_of, lookback_periods=1,
                                        as_of=as_of, format_type="dict"),
                "statements", "income statement",
            )
            balance = _require_statement(
                details.get_balance_sheet(sym, "annual", as_of, lookback_periods=1,
                                        as_of=as_of, format_type="dict"),
                "statements", "balance sheet",
            )
            cashflow = _require_statement(
                details.get_cashflow_statement(sym, "annual", as_of, lookback_periods=1,
                                        as_of=as_of, format_type="dict"),
                "statements", "cash flow statement",
            )
            # AS_OF price = the OHLCV close at as_of (no lookahead). Anchored at
            # end_date=as_of; the last bar (sorted ascending) is the as_of close.
            # When the caller supplies ``price_as_of`` (the metric store's precomputed point-in-time
            # ``close`` as-of), use it instead of an OHLCV fetch — same value (store close == the
            # as_of close at an aligned scan date), but no per-symbol 400-day series in memory.
            price = price_as_of.get(sym) if price_as_of is not None else _as_of_close(_get_ohlcv(), sym, as_of)
            tally.answered()
            if not price or price <= 0:
                logger.warning(
                    f"FactorRanker: dropping {sym} from value inputs "
                    f"(data unavailable): no positive as_of close (price={price!r})"
                )
                continue
            # AS_OF market cap = as_of price × dated shares outstanding (no lookahead).
            # If shares are missing, we cannot reconstruct market cap as_of-correctly;
            # drop the symbol rather than fall back to the current-snapshot mktCap.
            shares = income.get("weighted_average_shares_outstanding")
            if not shares or shares <= 0:
                logger.warning(
                    f"FactorRanker: dropping {sym} from value inputs (data unavailable): "
                    f"no as_of shares outstanding to reconstruct market cap (shares={shares!r})"
                )
                continue
            market_cap = price * float(shares)
            total_debt = (balance.get("short_term_debt") or 0.0) + (balance.get("long_term_debt") or 0.0)
            out[sym] = build_value_inputs(
                eps_ttm=income.get("eps"),
                price=price,
                fcf_ttm=cashflow.get("free_cash_flow"),
                market_cap=market_cap,
                total_debt=total_debt,
                cash=balance.get("cash_and_cash_equivalents"),
            )
        except FMPNoAnswer as e:
            logger.warning(f"FactorRanker: dropping {sym} from value inputs (FMP did not answer): {e}")
            tally.no_answer(sym, e)
        except (FMPError, OhlcvHistoryUnavailable):
            raise  # quota/rate-limit hits every symbol -- one loud failure, not a silent batch drop
        except Exception as e:
            logger.warning(
                f"FactorRanker: dropping {sym} from value inputs (data unavailable): {e}"
            )
    return out


def _as_of_close(ohlcv, symbol: str, as_of: datetime) -> Optional[float]:
    """The OHLCV close at ``as_of`` (most recent bar on/before as_of), or None.

    Closes are fetched with ``end_date=as_of`` and sorted ascending by date, so the
    last row is the as_of close — the same point-in-time price the momentum factor and
    the rest of the backtest use. A short lookback suffices (we only need the last bar),
    but we keep the default window so a recent gap (holiday/halt) still resolves a bar.
    """
    df = ohlcv.get_ohlcv_data(symbol, end_date=as_of, lookback_days=400, interval="1d")
    if df is None or df.empty or "Close" not in df:
        return None
    closes = df["Close"].dropna()
    if closes.empty:
        return None
    return float(closes.iloc[-1])


def fetch_quality_inputs(symbols, as_of: Optional[datetime] = None, details=None, held=()) -> Dict[str, dict]:
    """{symbol: {roe, gross_profit, total_assets, accruals_ratio}} from latest annual fundamentals."""
    as_of = as_of or datetime.now(timezone.utc)
    details = _routed_details(details)
    out: Dict[str, dict] = {}
    tally = _tally("quality inputs", symbols, held)
    for sym in symbols:
        try:
            # as_of MUST be passed by KEYWORD. The 3rd positional parameter is
            # `end_date`, not `as_of`, so `(sym, "annual", as_of, ...)` alone left
            # as_of=None -- which SKIPS the provider's filing-date pre-pass. With
            # lookback_periods set, end_date is ignored too, so the call returned
            # the LATEST annual statement at every historical bar: a 2023 backtest
            # was reading FY2025 financials (verified: fiscal_date_ending
            # 2025-09-27 at as_of 2023-06-15). Live was unaffected (as_of == now).
            income = _require_statement(
                details.get_income_statement(sym, "annual", as_of, lookback_periods=1,
                                        as_of=as_of, format_type="dict"),
                "statements", "income statement",
            )
            balance = _require_statement(
                details.get_balance_sheet(sym, "annual", as_of, lookback_periods=1,
                                        as_of=as_of, format_type="dict"),
                "statements", "balance sheet",
            )
            cashflow = _require_statement(
                details.get_cashflow_statement(sym, "annual", as_of, lookback_periods=1,
                                        as_of=as_of, format_type="dict"),
                "statements", "cash flow statement",
            )
            tally.answered()
            inputs = build_quality_inputs(
                net_income=income.get("net_income"),
                equity=balance.get("total_shareholder_equity"),
                gross_profit=income.get("gross_profit"),
                total_assets=balance.get("total_assets"),
                operating_cash_flow=cashflow.get("operating_cash_flow"),
            )
            # Quality requires at least one usable signal: ROE present, or both
            # gross_profit and total_assets (for gross profitability). Otherwise
            # the symbol carries no quality information — drop it, don't default.
            has_signal = inputs.get("roe") is not None or (
                inputs.get("gross_profit") is not None and inputs.get("total_assets") is not None
            )
            if not has_signal:
                logger.warning(
                    f"FactorRanker: dropping {sym} from quality inputs "
                    f"(data unavailable): no ROE and no gross_profit/total_assets pair"
                )
                continue
            out[sym] = inputs
        except FMPNoAnswer as e:
            logger.warning(f"FactorRanker: dropping {sym} from quality inputs (FMP did not answer): {e}")
            tally.no_answer(sym, e)
        except FMPError:
            raise  # quota/rate-limit hits every symbol -- one loud failure, not a silent batch drop
        except Exception as e:
            logger.warning(
                f"FactorRanker: dropping {sym} from quality inputs (data unavailable): {e}"
            )
    return out


#: Rows read to find the last reported quarter (the newest one can be a report still due).
PEAD_LOOKBACK_ROWS = 4


def fetch_pead_inputs(symbols, as_of: Optional[datetime] = None, details=None, held=()) -> Dict[str, dict]:
    """{symbol: {actual, estimate, estimate_std, days_since}} from latest earnings + estimates."""
    as_of = as_of or datetime.now(timezone.utc)
    details = _routed_details(details)
    out: Dict[str, dict] = {}
    tally = _tally("PEAD inputs", symbols, held)
    # Optional input: a name (held or not) without it keeps its rank, so only an outage matters here.
    estimates_tally = _tally("earnings estimates", symbols)
    for sym in symbols:
        try:
            # Earnings are the critical PEAD input — drop the symbol if missing/error.
            history = details.get_past_earnings(sym, "quarterly", as_of, lookback_periods=PEAD_LOOKBACK_ROWS,
                                                format_type="dict")
            tally.answered()
            _require_statement(history, "earnings", "past earnings")
            # The last REPORTED quarter: a row due today carries no actual yet, and its 0 scored as a total miss.
            earnings = next((e for e in history["earnings"] if e.get("reported", True)), None)
            if earnings is None:
                raise ValueError(f"no reported quarter in the last {PEAD_LOOKBACK_ROWS} earnings rows")
            # Estimates only feed the (optional) dispersion std; if they are
            # missing/error we keep the symbol with estimate_std=None rather than
            # dropping it, since SUE still needs only actual vs estimate.
            try:
                raw_estimates = details.get_earnings_estimates(sym, "quarterly", as_of, lookback_periods=1,
                                                               format_type="dict")
                estimates_tally.answered()
                estimates = _require_statement(raw_estimates, "estimates", "earnings estimates")
            except FMPNoAnswer as est_err:
                logger.warning(f"FactorRanker: {sym} earnings estimates not answered by FMP "
                               f"(continuing without dispersion std): {est_err}")
                estimates_tally.no_answer(sym, est_err)
                estimates = {}
            except (FMPError, EstimatesNotPointInTime):
                raise  # same quota/rate-limit reasoning as the outer catch below; a lookahead read is loud
            except Exception as est_err:
                logger.warning(
                    f"FactorRanker: {sym} earnings estimates unavailable "
                    f"(continuing without dispersion std): {est_err}"
                )
                estimates = {}
            report_date = _parse_date(earnings.get("report_date"))
            out[sym] = {
                "actual": earnings.get("reported_eps"),
                "estimate": earnings.get("estimated_eps"),
                "estimate_std": estimate_std_from_range(
                    estimates.get("estimated_eps_high"), estimates.get("estimated_eps_low")
                ),
                "days_since": days_since(report_date, as_of),
            }
        except FMPOutage:
            raise                        # the estimates tally's verdict: not one more symbol without an answer
        except FMPNoAnswer as e:
            logger.warning(f"FactorRanker: dropping {sym} from PEAD inputs (FMP did not answer): {e}")
            tally.no_answer(sym, e)
        except (FMPError, EstimatesNotPointInTime):
            raise  # quota/rate-limit hits every symbol -- one loud failure, not a silent batch drop
        except Exception as e:
            logger.warning(
                f"FactorRanker: dropping {sym} from PEAD inputs (data unavailable): {e}"
            )
    return out


def _parse_date(value) -> Optional[datetime]:
    """Best-effort parse of a provider date string/datetime into an aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value)[:10])
        return dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
