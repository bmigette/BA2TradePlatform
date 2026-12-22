"""
Financial Modeling Prep (FMP) Company Fundamentals Details Provider

This provider uses the FMP API to retrieve detailed financial statements.

API Documentation: https://site.financialmodelingprep.com/developer/docs#financial-statements
"""

from typing import Dict, Any, Literal, Optional
from datetime import datetime

import fmpsdk
import requests

from ba2_common.core.interfaces import CompanyFundamentalsDetailsInterface
from ba2_common.core.knowability import earnings_visible_from, intraday_decision_clock
from ba2_common.core.provider_utils import validate_date_range, statement_effective_date
from ba2_common.core.replay.observe import observe_provider
from ba2_common.config import get_app_setting
from ba2_common.logger import logger
from ba2_common.core.estimates_pit import refuse_if_not_point_in_time
from ba2_providers.fundamentals.details.fmp_live_earnings_cache import LIVE_EARNINGS_HISTORY
from ba2_providers.fmp_common import (
    fmp_list_call, fmp_http_get, fmp_history_disk_cached, FMPError, _is_hermetic_fmp_history, _is_ttl_frozen)

# Depth of the CACHED statement history, deliberately independent of any caller's
# ``lookback_periods``.
#
# The disk cache is keyed by (namespace, symbol) only -- NOT by depth -- while the
# payload used to be fetched with ``limit=lookback_periods``. So the FIRST caller
# decided the depth for everyone: FactorRanker asks for 1 period, which pinned
# every statement cache file to a SINGLE row, and every later caller asking for 6
# silently inherited that one row. Point-in-time filtering then dropped it (its
# filing date is newer than any historical as_of), so the whole fundamental
# section came back empty and its settings became inert GA genes.
#
# Fetching a fixed depth makes the cache entry genuinely "full per-symbol history"
# as the comments below claim; ``_filter_statements_by_date`` still trims to each
# caller's lookback_periods afterwards, so no caller's RESULT changes -- only the
# cache stops being poisoned by whoever got there first.
STATEMENT_HISTORY_DEPTH = 20

#: statement kind -> (disk-cache namespace prefix, fmpsdk function name, endpoint label). ONE table for every reader of
#: the raw statement history (``get_balance_sheet`` / ``get_income_statement`` / ``get_cashflow_statement`` and the
#: screener's quality filter), so they read the SAME cached payload.
STATEMENT_SOURCES = {
    "balance": ("balance_sheet", "balance_sheet_statement", "balance_sheet_statement"),
    "income": ("income_statement", "income_statement", "income_statement"),
    "cashflow": ("cashflow_statement", "cash_flow_statement", "cash_flow_statement"),
}


def statement_history(symbol: str, statement: str, frequency: str, api_key: Optional[str]) -> Any:
    """The RAW FMP statement rows of ``symbol`` (FMP's own field names, ``fillingDate`` / ``acceptedDate`` included,
    newest fiscal period first), full cached depth (``STATEMENT_HISTORY_DEPTH``), never filtered.

    BACKTEST-ONLY disk cache keyed by symbol AND period so annual vs quarterly histories never collide on one cache
    file (``fmp_history_disk_cached``: a straight passthrough to the API live, the hermetic disk read in a backtest);
    ``fmp_list_call`` adds the rate gate. ``api_key`` is only used when the payload is actually fetched. The fmpsdk
    function is resolved at call time."""
    prefix, fn_name, endpoint = STATEMENT_SOURCES[statement]
    period = "annual" if frequency == "annual" else "quarter"
    return fmp_history_disk_cached(
        f"{prefix}_{period}", symbol,
        lambda: fmp_list_call(
            lambda: getattr(fmpsdk, fn_name)(
                apikey=api_key,
                symbol=symbol,
                period=period,
                limit=STATEMENT_HISTORY_DEPTH,  # cache depth: caller-independent
            ),
            symbol=symbol,
            endpoint=endpoint,
        ),
    )


def filter_statements_by_date(statements: list, end_date: datetime, start_date: Optional[datetime],
                              lookback_periods: Optional[int], as_of: Optional[datetime] = None) -> list:
    """Filter statements by date range or period count -- THE point-in-time statement filter.

    When ``as_of`` is set (LOOKAHEAD BUG FIX), statements are first restricted to
    those whose SEC effective date (``fillingDate``/``filingDate``/``acceptedDate``,
    or ``fiscalDateEnding`` + reporting-lag fallback) is on or before ``as_of`` —
    a statement is only knowable once it has been filed/accepted, not on its fiscal
    period-end date. When ``as_of`` is ``None`` (live) this pre-pass is skipped and
    the original ``fiscalDateEnding`` slicing applies byte-for-byte.

    Module-level so the screener's quality filter (``ba2_providers.screener.wheel_filters``) applies the SAME rule
    as every ``get_*`` statement method (and through them DeterministicScorer / FactorRanker).
    """
    if not statements:
        return []

    # No-lookahead anchor: drop statements not yet filed as of `as_of`. Compare both
    # sides tz-naive: statement_effective_date may return an aware datetime while the
    # caller's as_of is naive (backtest/screener), which otherwise raises
    # "can't compare offset-naive and offset-aware datetimes".
    if as_of is not None:
        as_of_cmp = as_of.replace(tzinfo=None) if as_of.tzinfo is not None else as_of
        kept = []
        for r in statements:
            eff = statement_effective_date(r)
            if eff is None:
                continue
            eff_cmp = eff.replace(tzinfo=None) if eff.tzinfo is not None else eff
            if eff_cmp <= as_of_cmp:
                kept.append(r)
        statements = kept
        if not statements:
            return []

    # If lookback_periods is specified, just take that many
    if lookback_periods:
        return statements[:lookback_periods]

    # Otherwise filter by date
    if start_date:
        # validate_date_range returns tuple (start_date, end_date)
        actual_start_date, actual_end_date = validate_date_range(start_date, end_date, lookback_periods)
        # Use validated end_date if provided
        if actual_end_date:
            end_date = actual_end_date
    else:
        actual_start_date = None

    if not actual_start_date:
        return statements

    filtered = []
    for stmt in statements:
        stmt_date_str = stmt.get("date", "")
        if stmt_date_str:
            try:
                stmt_date = datetime.fromisoformat(stmt_date_str.split("T")[0])
                if actual_start_date <= stmt_date <= end_date:
                    filtered.append(stmt)
            except (ValueError, AttributeError):
                continue

    return filtered

# Earnings-history fetch limit (fmpsdk.historical_earning_calendar defaults to only 10 periods).
# Large enough to cover full per-symbol history (e.g. AAPL = 164 rows back to 1985) so the as-of /
# lookback_periods filtering in get_past_earnings works for arbitrarily old backtest windows.
_PAST_EARNINGS_FETCH_LIMIT = 1000


# --------------------------------------------------------------------------- #
# Replay capture (spec step 2 / second-delivery Task A): the fundamentals reads
# DeterministicScorer and the analyst-target estimator consume are recorded HERE,
# at the return boundary of the provider methods themselves -- not at the
# ``cached_get`` alias layer, which those two callers do not go through.
#
# The identity functions are NAMED (not inline lambdas) because the offline
# replay tape imports them to look a recorded response up by exactly the identity
# the tap wrote; a second, hand-written copy would drift and turn a real match
# into a silent miss. Every argument that can change the RESPONSE is in the
# identity -- ``format_type`` included: the same window rendered as markdown is a
# different answer from the same window rendered as a dict.
# --------------------------------------------------------------------------- #
def statement_identity(args):
    """What makes one financial-statement response what it is.

    The METHOD (balance/income/cashflow) is recorded alongside this dict, so the
    statement kind is not repeated here.
    """
    return {
        "provider": type(args["self"]).__name__,
        "symbol": args["symbol"],
        "frequency": args["frequency"],
        "start_date": args["start_date"],
        "end_date": args["end_date"],
        "lookback_periods": args["lookback_periods"],
        "as_of": args["as_of"],
        "format_type": args["format_type"],
    }


def past_earnings_identity(args):
    """What makes a ``get_past_earnings`` response what it is (see above)."""
    return {
        "provider": type(args["self"]).__name__,
        "symbol": args["symbol"],
        "frequency": args["frequency"],
        "end_date": args["end_date"],
        "lookback_periods": args["lookback_periods"],
        "format_type": args["format_type"],
    }


# --------------------------------------------------------------------------- #
# Parsed past-earnings history, memoized against the PAYLOAD OBJECT it was built
# from: {f"{SYMBOL}__{frequency}": (payload, [(date, entry), ...] newest-first)}.
#
# WHY. ``get_past_earnings`` is called once per (symbol, decision date). Its
# per-call work was re-``strptime``-ing and re-building a dict for every row of
# an immutable per-symbol history (~164 rows for AAPL, back to 1985) before
# throwing all but ``lookback_periods`` of them away. Measured on a real
# 10-symbol / 501-bar DeterministicScorer backtest: 5,010 calls, 10.7 s. Only the
# end_date cut and the lookback slice actually depend on the caller.
#
# STALENESS -- the same rule as the FRED parse memo. The key holds the payload
# object and it is re-checked with ``is`` on every read, so the parse can only be
# served for the exact list it was built from. That is what makes this safe LIVE:
# ``fmp_history_disk_cached`` is a straight passthrough to the API when the TTL
# freeze flag is not set, so a live call gets a FRESH list every time, misses
# here by construction, and re-parses. Only a frozen/backtest run -- where the
# history memo deliberately returns the same object -- ever hits.
_PAST_EARNINGS_PARSED: Dict[str, Any] = {}


def reset_past_earnings_parse_cache() -> None:
    """Drop the parsed past-earnings memo (tests, long-lived workers)."""
    _PAST_EARNINGS_PARSED.clear()


def _parse_past_earnings_rows(symbol: str, frequency: str, earnings_data: list) -> list:
    """``[(report date, earnings entry), ...]`` newest first, parsed once per payload.

    This is verbatim the body of ``get_past_earnings``' row loop minus the
    ``end_date`` test and the ``lookback_periods`` slice -- the two things that
    vary per call. Sorting here rather than after the cut is equivalent:
    ``list.sort`` is stable (``reverse=True`` does not reverse ties) and the cut
    preserves relative order, so filtering a sorted superset and sorting a
    filtered subset produce the same sequence.
    """
    key = f"{symbol.upper()}__{frequency}"
    entry = _PAST_EARNINGS_PARSED.get(key)
    if entry is not None and entry[0] is earnings_data:
        return entry[1]

    parsed = []
    for earning in earnings_data:
        # Parse the date from the earning record
        earning_date_str = earning.get("date", "")
        if not earning_date_str:
            continue

        try:
            earning_date = datetime.strptime(earning_date_str, "%Y-%m-%d")
        except:  # noqa: E722 -- preserved verbatim from the inline loop
            continue

        # Build earnings entry
        reported_eps = earning.get("eps", 0)
        estimated_eps = earning.get("epsEstimated", 0)

        earnings_entry = {
            "fiscal_date_ending": earning_date.strftime("%Y-%m-%d"),
            "report_date": earning_date_str,
            "reported_eps": float(reported_eps) if reported_eps else 0,
            "estimated_eps": float(estimated_eps) if estimated_eps else 0,
            # ADDITIVE (2026-09-01, FMPEarningsEvent): FMP's announcement slot.
            # Measured across 120 cached past_earnings_quarterly files (8,391 rows):
            # 'bmo' 4,935 / 'amc' 2,505 / '--' 663 / missing 288. It decides WHICH
            # session reacts to a print ('bmo' -> the event day itself, 'amc' -> the
            # next session), so an earnings-day move cannot be computed without it,
            # and '--'/None is FMP's "not confirmed yet" slot for a scheduled row.
            # Passed through raw (never defaulted) so a consumer can tell an unknown
            # slot apart from a real one. Every other consumer just sees one more key.
            "time": earning.get("time"),
            # ADDITIVE (2026-12-22): False while FMP has no actual EPS for the row (a report due today, or one it never
            # filled in). ``reported_eps`` spells both that and a real 0.00 as 0.
            "reported": earning.get("eps") is not None,
        }

        # Calculate surprise
        if reported_eps and estimated_eps:
            earnings_entry["surprise"] = earnings_entry["reported_eps"] - earnings_entry["estimated_eps"]
            if earnings_entry["estimated_eps"] != 0:
                earnings_entry["surprise_percent"] = (earnings_entry["surprise"] / abs(earnings_entry["estimated_eps"])) * 100
            else:
                earnings_entry["surprise_percent"] = 0
        else:
            earnings_entry["surprise"] = None
            earnings_entry["surprise_percent"] = None

        parsed.append((earning_date, earnings_entry))

    # Sort by date descending (most recent first)
    parsed.sort(key=lambda x: x[0], reverse=True)
    _PAST_EARNINGS_PARSED[key] = (earnings_data, parsed)
    return parsed


def earnings_estimates_identity(args):
    """What makes a ``get_earnings_estimates`` response what it is (see above)."""
    return {
        "provider": type(args["self"]).__name__,
        "symbol": args["symbol"],
        "frequency": args["frequency"],
        "as_of_date": args["as_of_date"],
        "lookback_periods": args["lookback_periods"],
        "format_type": args["format_type"],
    }


class FMPCompanyDetailsProvider(CompanyFundamentalsDetailsInterface):
    """
    Financial Modeling Prep Company Fundamentals Details Provider.
    
    Provides access to detailed financial statements from FMP API:
    - Balance sheets (annual and quarterly)
    - Income statements (annual and quarterly)
    - Cash flow statements (annual and quarterly)
    
    Requires FMP API key (free tier available).
    """
    
    def __init__(self):
        """Initialize the FMP Company Details Provider with API key."""
        super().__init__()
        
        # Get API key from settings
        self.api_key = get_app_setting("FMP_API_KEY")
        
        if not self.api_key:
            raise ValueError(
                "FMP API key not configured. "
                "Please set 'FMP_API_KEY' in AppSetting table."
            )
        
        logger.info("FMPCompanyDetailsProvider initialized successfully")
    
    def get_provider_name(self) -> str:
        """Get the provider name."""
        return "fmp"
    
    def get_supported_features(self) -> list[str]:
        """Get supported features of this provider."""
        return ["balance_sheet", "income_statement", "cashflow_statement", "past_earnings", "earnings_estimates"]
    
    def validate_config(self) -> bool:
        """Validate provider configuration."""
        return bool(self.api_key)
    
    def _format_as_dict(self, data: Any) -> Dict[str, Any]:
        """Format fundamentals data as dictionary."""
        if isinstance(data, dict):
            return data
        return {"data": data}
    
    def _format_as_markdown(self, data: Any) -> str:
        """Format fundamentals data as markdown."""
        if isinstance(data, str):
            return data
        if isinstance(data, dict) and "markdown" in data:
            return data["markdown"]
        return str(data)
    
    @observe_provider("fundamentals_details", "get_balance_sheet",
                      identity=statement_identity)
    def get_balance_sheet(
        self,
        symbol: str,
        frequency: Literal["annual", "quarterly"],
        end_date: datetime,
        start_date: Optional[datetime] = None,
        lookback_periods: Optional[int] = None,
        as_of: Optional[datetime] = None,
        format_type: Literal["dict", "markdown"] = "markdown"
    ) -> Dict[str, Any] | str:
        """
        Get balance sheet(s) for a company.
        
        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL', 'MSFT')
            frequency: Annual or quarterly reporting
            end_date: End date (inclusive) - gets most recent statement as of this date
            start_date: Start date (use either this OR lookback_periods, not both)
            lookback_periods: Number of periods to look back (use either this OR start_date, not both)
            format_type: Output format ('dict' or 'markdown')
        
        Returns:
            Balance sheet data in requested format
        
        Raises:
            ValueError: If both start_date and lookback_periods are provided, or if neither is provided
        """
        logger.debug(f"Fetching FMP balance sheet for {symbol} ({frequency})")
        
        try:
            # FMP balance_sheet_statement returns list of balance sheets (full per-symbol
            # history; the filing-date <= as_of filtering below is unchanged and as_of-independent).
            # BACKTEST-ONLY disk cache keyed by symbol AND period so annual vs quarterly histories
            # never collide on one cache file; fmp_list_call adds the rate gate.
            balance_data = statement_history(symbol, "balance", frequency, self.api_key)
            
            if not balance_data:
                logger.warning(f"No balance sheet data returned from FMP for {symbol}")
                return self._format_empty_statement(symbol, frequency, "balance_sheet", end_date, format_type)
            
            # Filter by date if needed
            filtered_statements = self._filter_statements_by_date(
                balance_data, end_date, start_date, lookback_periods, as_of
            )
            
            if format_type == "dict":
                return {
                    "symbol": symbol,
                    "frequency": frequency,
                    "end_date": end_date.isoformat(),
                    "statement_count": len(filtered_statements),
                    "statements": [
                        {
                            "fiscal_date_ending": stmt.get("date", ""),
                            "reported_currency": stmt.get("reportedCurrency", "USD"),
                            "total_assets": stmt.get("totalAssets"),
                            "total_current_assets": stmt.get("totalCurrentAssets"),
                            "cash_and_cash_equivalents": stmt.get("cashAndCashEquivalents"),
                            "cash_and_short_term_investments": stmt.get("cashAndShortTermInvestments"),
                            "inventory": stmt.get("inventory"),
                            "current_net_receivables": stmt.get("netReceivables"),
                            "total_non_current_assets": stmt.get("totalNonCurrentAssets"),
                            "property_plant_equipment": stmt.get("propertyPlantEquipmentNet"),
                            "intangible_assets": stmt.get("intangibleAssets"),
                            "goodwill": stmt.get("goodwill"),
                            "long_term_investments": stmt.get("longTermInvestments"),
                            "short_term_investments": stmt.get("shortTermInvestments"),
                            "other_current_assets": stmt.get("otherCurrentAssets"),
                            "other_non_current_assets": stmt.get("otherNonCurrentAssets"),
                            "total_liabilities": stmt.get("totalLiabilities"),
                            "total_current_liabilities": stmt.get("totalCurrentLiabilities"),
                            "current_accounts_payable": stmt.get("accountPayables"),
                            "deferred_revenue": stmt.get("deferredRevenue"),
                            "short_term_debt": stmt.get("shortTermDebt"),
                            "total_non_current_liabilities": stmt.get("totalNonCurrentLiabilities"),
                            "long_term_debt": stmt.get("longTermDebt"),
                            "other_current_liabilities": stmt.get("otherCurrentLiabilities"),
                            "other_non_current_liabilities": stmt.get("otherNonCurrentLiabilities"),
                            "total_shareholder_equity": stmt.get("totalStockholdersEquity"),
                            "retained_earnings": stmt.get("retainedEarnings"),
                            "common_stock": stmt.get("commonStock"),
                            "common_stock_shares_outstanding": stmt.get("commonStock")  # FMP doesn't have separate field
                        }
                        for stmt in filtered_statements
                    ]
                }
            else:
                # Markdown format
                return self._format_balance_sheet_markdown(symbol, frequency, filtered_statements)
                
        except FMPError:
            # A genuine FMP failure (rate-limit/quota) must fail the caller loud -- see the
            # matching comment on get_past_earnings for the incident this guards against.
            raise
        except Exception as e:
            logger.error(f"Error fetching FMP balance sheet for {symbol}: {e}")
            return f"Error fetching balance sheet: {str(e)}"
    
    @observe_provider("fundamentals_details", "get_income_statement",
                      identity=statement_identity)
    def get_income_statement(
        self,
        symbol: str,
        frequency: Literal["annual", "quarterly"],
        end_date: datetime,
        start_date: Optional[datetime] = None,
        lookback_periods: Optional[int] = None,
        as_of: Optional[datetime] = None,
        format_type: Literal["dict", "markdown"] = "markdown"
    ) -> Dict[str, Any] | str:
        """
        Get income statement(s) for a company.
        
        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL', 'MSFT')
            frequency: Annual or quarterly reporting
            end_date: End date (inclusive) - gets most recent statement as of this date
            start_date: Start date (use either this OR lookback_periods, not both)
            lookback_periods: Number of periods to look back (use either this OR start_date, not both)
            format_type: Output format ('dict' or 'markdown')
        
        Returns:
            Income statement data in requested format
        
        Raises:
            ValueError: If both start_date and lookback_periods are provided, or if neither is provided
        """
        logger.debug(f"Fetching FMP income statement for {symbol} ({frequency})")
        
        try:
            # FMP income_statement returns list of income statements (full per-symbol history;
            # the filing-date <= as_of filtering below is unchanged and as_of-independent).
            # BACKTEST-ONLY disk cache keyed by symbol AND period so annual vs quarterly histories
            # never collide on one cache file; fmp_list_call adds the rate gate.
            income_data = statement_history(symbol, "income", frequency, self.api_key)
            
            if not income_data:
                logger.warning(f"No income statement data returned from FMP for {symbol}")
                return self._format_empty_statement(symbol, frequency, "income_statement", end_date, format_type)
            
            # Filter by date if needed
            filtered_statements = self._filter_statements_by_date(
                income_data, end_date, start_date, lookback_periods, as_of
            )
            
            if format_type == "dict":
                return {
                    "symbol": symbol,
                    "frequency": frequency,
                    "end_date": end_date.isoformat(),
                    "statement_count": len(filtered_statements),
                    "statements": [
                        {
                            "fiscal_date_ending": stmt.get("date", ""),
                            "reported_currency": stmt.get("reportedCurrency", "USD"),
                            "total_revenue": stmt.get("revenue"),
                            "cost_of_revenue": stmt.get("costOfRevenue"),
                            "gross_profit": stmt.get("grossProfit"),
                            "operating_expenses": stmt.get("operatingExpenses"),
                            "research_and_development": stmt.get("researchAndDevelopmentExpenses"),
                            "selling_general_administrative": stmt.get("sellingGeneralAndAdministrativeExpenses"),
                            "operating_income": stmt.get("operatingIncome"),
                            "interest_expense": stmt.get("interestExpense"),
                            "interest_income": stmt.get("interestIncome"),
                            "other_income_expense": stmt.get("otherIncomeExpenses"),
                            "income_before_tax": stmt.get("incomeBeforeTax"),
                            "income_tax_expense": stmt.get("incomeTaxExpense"),
                            "net_income": stmt.get("netIncome"),
                            "eps": stmt.get("eps"),
                            "eps_diluted": stmt.get("epsdiluted"),
                            "weighted_average_shares_outstanding": stmt.get("weightedAverageShsOut"),
                            "weighted_average_shares_diluted": stmt.get("weightedAverageShsOutDil"),
                            "ebitda": stmt.get("ebitda"),
                            "depreciation_and_amortization": stmt.get("depreciationAndAmortization")
                        }
                        for stmt in filtered_statements
                    ]
                }
            else:
                # Markdown format
                return self._format_income_statement_markdown(symbol, frequency, filtered_statements)
                
        except FMPError:
            raise
        except Exception as e:
            logger.error(f"Error fetching FMP income statement for {symbol}: {e}")
            return f"Error fetching income statement: {str(e)}"
    
    @observe_provider("fundamentals_details", "get_cashflow_statement",
                      identity=statement_identity)
    def get_cashflow_statement(
        self,
        symbol: str,
        frequency: Literal["annual", "quarterly"],
        end_date: datetime,
        start_date: Optional[datetime] = None,
        lookback_periods: Optional[int] = None,
        as_of: Optional[datetime] = None,
        format_type: Literal["dict", "markdown"] = "markdown"
    ) -> Dict[str, Any] | str:
        """
        Get cash flow statement(s) for a company.
        
        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL', 'MSFT')
            frequency: Annual or quarterly reporting
            end_date: End date (inclusive) - gets most recent statement as of this date
            start_date: Start date (use either this OR lookback_periods, not both)
            lookback_periods: Number of periods to look back (use either this OR start_date, not both)
            format_type: Output format ('dict' or 'markdown')
        
        Returns:
            Cash flow statement data in requested format
        
        Raises:
            ValueError: If both start_date and lookback_periods are provided, or if neither is provided
        """
        logger.debug(f"Fetching FMP cash flow statement for {symbol} ({frequency})")
        
        try:
            # FMP cash_flow_statement returns list of cash flow statements (full per-symbol
            # history; the filing-date <= as_of filtering below is unchanged and as_of-independent).
            # BACKTEST-ONLY disk cache keyed by symbol AND period so annual vs quarterly histories
            # never collide on one cache file; fmp_list_call adds the rate gate.
            cashflow_data = statement_history(symbol, "cashflow", frequency, self.api_key)
            
            if not cashflow_data:
                logger.warning(f"No cash flow data returned from FMP for {symbol}")
                return self._format_empty_statement(symbol, frequency, "cashflow_statement", end_date, format_type)
            
            # Filter by date if needed
            filtered_statements = self._filter_statements_by_date(
                cashflow_data, end_date, start_date, lookback_periods, as_of
            )
            
            if format_type == "dict":
                return {
                    "symbol": symbol,
                    "frequency": frequency,
                    "end_date": end_date.isoformat(),
                    "statement_count": len(filtered_statements),
                    "statements": [
                        {
                            "fiscal_date_ending": stmt.get("date", ""),
                            "reported_currency": stmt.get("reportedCurrency", "USD"),
                            "operating_cash_flow": stmt.get("operatingCashFlow"),
                            "net_income": stmt.get("netIncome"),
                            "depreciation_and_amortization": stmt.get("depreciationAndAmortization"),
                            "deferred_income_tax": stmt.get("deferredIncomeTax"),
                            "stock_based_compensation": stmt.get("stockBasedCompensation"),
                            "change_in_working_capital": stmt.get("changeInWorkingCapital"),
                            "change_in_receivables": stmt.get("accountsReceivables"),
                            "change_in_inventory": stmt.get("inventory"),
                            "change_in_payables": stmt.get("accountsPayables"),
                            "other_operating_activities": stmt.get("otherOperatingActivities"),
                            "investing_cash_flow": stmt.get("netCashUsedForInvestingActivites"),
                            "capital_expenditures": stmt.get("capitalExpenditure"),
                            "investments": stmt.get("investments"),
                            "acquisitions": stmt.get("acquisitionsNet"),
                            "other_investing_activities": stmt.get("otherInvestingActivites"),
                            "financing_cash_flow": stmt.get("netCashUsedProvidedByFinancingActivities"),
                            "debt_repayment": stmt.get("debtRepayment"),
                            "common_stock_issued": stmt.get("commonStockIssued"),
                            "common_stock_repurchased": stmt.get("commonStockRepurchased"),
                            "dividends_paid": stmt.get("dividendsPaid"),
                            "other_financing_activities": stmt.get("otherFinancingActivites"),
                            "net_change_in_cash": stmt.get("netChangeInCash"),
                            "free_cash_flow": stmt.get("freeCashFlow")
                        }
                        for stmt in filtered_statements
                    ]
                }
            else:
                # Markdown format
                return self._format_cashflow_statement_markdown(symbol, frequency, filtered_statements)
                
        except FMPError:
            raise
        except Exception as e:
            logger.error(f"Error fetching FMP cash flow statement for {symbol}: {e}")
            return f"Error fetching cash flow statement: {str(e)}"
    
    def _filter_statements_by_date(
        self,
        statements: list,
        end_date: datetime,
        start_date: Optional[datetime],
        lookback_periods: Optional[int],
        as_of: Optional[datetime] = None
    ) -> list:
        """Filter statements by date range or period count: the module-level
        :func:`filter_statements_by_date` (the ONE point-in-time statement rule)."""
        return filter_statements_by_date(statements, end_date, start_date, lookback_periods, as_of)

    def _format_balance_sheet_markdown(self, symbol: str, frequency: str, statements: list) -> str:
        """Format balance sheet as markdown table."""
        if not statements:
            return f"# Balance Sheet for {symbol}\n\nNo data available.\n"
        
        markdown = f"# Balance Sheet for {symbol} ({frequency.title()})\n\n"
        markdown += "| Metric | " + " | ".join([s.get("date", "")[:10] for s in statements[:5]]) + " |\n"
        markdown += "|--------|" + "|".join(["--------:"] * min(5, len(statements))) + "|\n"
        
        metrics = [
            ("Total Assets", "totalAssets"),
            ("Total Current Assets", "totalCurrentAssets"),
            ("Cash & Equivalents", "cashAndCashEquivalents"),
            ("Total Liabilities", "totalLiabilities"),
            ("Total Equity", "totalStockholdersEquity"),
        ]
        
        for label, key in metrics:
            values = [f"${s.get(key, 0)/1e9:.2f}B" if s.get(key) else "N/A" for s in statements[:5]]
            markdown += f"| {label} | " + " | ".join(values) + " |\n"
        
        return markdown
    
    def _format_income_statement_markdown(self, symbol: str, frequency: str, statements: list) -> str:
        """Format income statement as markdown table."""
        if not statements:
            return f"# Income Statement for {symbol}\n\nNo data available.\n"
        
        markdown = f"# Income Statement for {symbol} ({frequency.title()})\n\n"
        markdown += "| Metric | " + " | ".join([s.get("date", "")[:10] for s in statements[:5]]) + " |\n"
        markdown += "|--------|" + "|".join(["--------:"] * min(5, len(statements))) + "|\n"
        
        metrics = [
            ("Revenue", "revenue"),
            ("Gross Profit", "grossProfit"),
            ("Operating Income", "operatingIncome"),
            ("Net Income", "netIncome"),
            ("EPS (Diluted)", "epsdiluted"),
        ]
        
        for label, key in metrics:
            if key == "epsdiluted":
                values = [f"${s.get(key, 0):.2f}" if s.get(key) else "N/A" for s in statements[:5]]
            else:
                values = [f"${s.get(key, 0)/1e9:.2f}B" if s.get(key) else "N/A" for s in statements[:5]]
            markdown += f"| {label} | " + " | ".join(values) + " |\n"
        
        return markdown
    
    def _format_cashflow_statement_markdown(self, symbol: str, frequency: str, statements: list) -> str:
        """Format cash flow statement as markdown table."""
        if not statements:
            return f"# Cash Flow Statement for {symbol}\n\nNo data available.\n"
        
        markdown = f"# Cash Flow Statement for {symbol} ({frequency.title()})\n\n"
        markdown += "| Metric | " + " | ".join([s.get("date", "")[:10] for s in statements[:5]]) + " |\n"
        markdown += "|--------|" + "|".join(["--------:"] * min(5, len(statements))) + "|\n"
        
        metrics = [
            ("Operating Cash Flow", "operatingCashFlow"),
            ("Investing Cash Flow", "netCashUsedForInvestingActivites"),
            ("Financing Cash Flow", "netCashUsedProvidedByFinancingActivities"),
            ("Free Cash Flow", "freeCashFlow"),
            ("Net Change in Cash", "netChangeInCash"),
        ]
        
        for label, key in metrics:
            values = [f"${s.get(key, 0)/1e9:.2f}B" if s.get(key) else "N/A" for s in statements[:5]]
            markdown += f"| {label} | " + " | ".join(values) + " |\n"
        
        return markdown
    
    def _format_empty_statement(
        self,
        symbol: str,
        frequency: str,
        statement_type: str,
        end_date: datetime,
        format_type: Literal["dict", "markdown"]
    ) -> Dict[str, Any] | str:
        """Format an empty response when no statements are found."""
        if format_type == "dict":
            return {
                "symbol": symbol,
                "frequency": frequency,
                "end_date": end_date.isoformat(),
                "statement_count": 0,
                "statements": []
            }
        else:
            statement_label = statement_type.replace("_", " ").title()
            return f"# {statement_label} for {symbol}\n\nNo statements found.\n"
    
    @observe_provider("fundamentals_details", "get_past_earnings",
                      identity=past_earnings_identity, record_errors=True)
    def get_past_earnings(
        self,
        symbol: str,
        frequency: Literal["annual", "quarterly"],
        end_date: datetime,
        lookback_periods: int = 8,
        format_type: Literal["dict", "markdown"] = "markdown"
    ) -> Dict[str, Any] | str:
        """
        Get historical earnings data for a company from FMP.
        
        Uses FMP's historical earnings endpoint which provides actual vs estimated EPS.
        
        Args:
            symbol: Stock ticker symbol
            frequency: Data frequency ('quarterly' or 'annual')
            end_date: End date (inclusive) - gets most recent earnings as of this date
            lookback_periods: Number of periods to look back (default 8 quarters = 2 years)
            format_type: Output format ('dict' or 'markdown')
        
        Returns:
            Historical earnings data in requested format
        """
        logger.debug(f"Fetching FMP past earnings for {symbol} ({frequency})")
        
        try:
            # FMP uses 'quarter' and 'annual' for the period parameter
            period = "quarter" if frequency.lower() == "quarterly" else "annual"
            
            # Fetch earnings data using FMP SDK (full per-symbol history; the lookback/end_date
            # filtering below is unchanged). BACKTEST-ONLY disk cache keyed by symbol AND frequency
            # so annual vs quarterly histories never collide on one cache file; spawned GA workers
            # read it from disk instead of re-fetching; fmp_list_call adds the gate.
            # NOTE: fmpsdk.historical_earning_calendar defaults to limit=10, i.e. only the ~10 most
            # recent periods (≈2.5y, incl. future estimated rows). That silently returned ZERO
            # earnings for any as-of/backtest window older than ~now-2.5y (the as-of filter below
            # found nothing before the truncated window) — e.g. an EarningsDrift backtest of
            # Feb-2024 run in 2026. FMP itself serves full history (AAPL = 164 rows back to 1985),
            # so request a large limit and let the end_date + lookback_periods filtering below trim
            # it. Cached per (symbol, frequency), so the full history is fetched once.
            earnings_data = fmp_history_disk_cached(
                f"past_earnings_{frequency}", symbol,
                self._earnings_history_fetch(symbol, fresh_today=False),
            )
            
            if not earnings_data:
                logger.warning(f"No earnings data found for {symbol}")
                if format_type == "dict":
                    return {
                        "symbol": symbol,
                        "frequency": frequency,
                        "end_date": end_date.isoformat(),
                        "lookback_periods": lookback_periods,
                        "earnings": [],
                        "retrieved_at": datetime.now().isoformat()
                    }
                else:
                    return f"# Past Earnings for {symbol}\n\nNo earnings data available.\n"
            
            # Filter and process earnings data
            result = {
                "symbol": symbol.upper(),
                "frequency": frequency,
                "end_date": end_date.isoformat(),
                "lookback_periods": lookback_periods,
                "earnings": [],
                "retrieved_at": datetime.now().isoformat()
            }
            
            # FMP dates parse as naive; normalize end_date to naive so the
            # comparison never mixes offset-naive and offset-aware datetimes
            # (FactorRanker passes a tz-aware as_of).
            end_date_cmp = end_date.replace(tzinfo=None) if end_date.tzinfo else end_date

            # Rows are parsed ONCE per payload and handed back newest-first (see
            # _parse_past_earnings_rows); all that is left per call is the end_date
            # cut and the lookback slice.
            parsed = _parse_past_earnings_rows(symbol, frequency, earnings_data)

            # Filter by end_date. Descending order means every row after the cut is a
            # contiguous prefix, so skipping it is the same set the old row-by-row
            # ``if earning_date > end_date_cmp: continue`` produced, in the same order.
            #
            # INTRADAY backtest clock: a row is visible from the first decision that can know
            # its RESULT, not from its date. An ``amc`` report dated D is published after D's
            # close (live at D 09:30 receives that row with its EPS still null), so it is
            # visible from the next session; only ``bmo`` is visible on D. ``--`` / a missing
            # slot is not confirmed, so it takes the conservative reading too. Shifting every
            # row by at most one day keeps the newest-first order, so the prefix cut still holds.
            start = 0
            if intraday_decision_clock():
                while (start < len(parsed)
                       and earnings_visible_from(parsed[start][0], parsed[start][1].get("time"))
                       > end_date_cmp):
                    start += 1
            else:
                while start < len(parsed) and parsed[start][0] > end_date_cmp:
                    start += 1

            # Apply lookback_periods limit -- the same slice as before, so a 0 or a
            # negative lookback still means what it always did.
            filtered_earnings = parsed[start:][:lookback_periods]

            # Extract just the earnings data. Copied: the parsed entries are memoized
            # and a caller that mutated one would poison every later read.
            result["earnings"] = [dict(e[1]) for e in filtered_earnings]

            logger.info(f"Retrieved {len(result['earnings'])} past earnings periods for {symbol}")
            
            # Format output
            if format_type == "dict":
                return result
            else:
                return self._format_past_earnings_markdown(result)
        
        except FMPError:
            # A genuine FMP failure (e.g. rate-limit/quota exhaustion) must fail the caller
            # loud, exactly like every other FMP-backed fetch in this provider -- swallowing
            # it here into an {"error": ...} dict let callers that only check for the
            # "earnings" key (e.g. FMPEarningsDrift._gather) silently read it as "no earnings
            # data" and report a false HOLD instead of failing the analysis. See
            # packages/experts/tests/test_earnings_drift_calendar_shortcut.py and
            # packages/providers/tests/test_fmp_past_earnings_error_propagation.py.
            raise
        except Exception as e:
            logger.error(f"Error retrieving past earnings for {symbol}: {e}")
            if format_type == "dict":
                return {"error": str(e), "symbol": symbol}
            return f"Error retrieving past earnings for {symbol}: {str(e)}"

    @observe_provider("fundamentals_details", "get_earnings_estimates",
                      identity=earnings_estimates_identity)
    def get_earnings_estimates(
        self,
        symbol: str,
        frequency: Literal["annual", "quarterly"],
        as_of_date: datetime,
        lookback_periods: int = 4,
        format_type: Literal["dict", "markdown"] = "markdown"
    ) -> Dict[str, Any] | str:
        """
        Get future earnings estimates for a company from FMP.

        Uses FMP's analyst estimates endpoint for forward-looking EPS estimates.
        Note: FMP SDK doesn't have analyst_estimates method, so we use direct API call.

        .. warning::
           **``frequency`` does NOT reach FMP — the rows are always ANNUAL.** The request
           below sends only ``apikey`` and ``limit``; ``/api/v3/analyst-estimates`` defaults
           to ``period=annual``, so ``frequency="quarterly"`` selects nothing but the disk
           cache namespace. Verified against the 4,695 cached
           ``earnings_estimates_quarterly__*.json`` payloads: every one holds ~20 rows, one
           per fiscal YEAR (MSFT 2017-06-29 .. 2036-06-30).

           This is why ``DaysToEarningsCondition`` reads ``get_past_earnings`` (FMP's
           ``historical_earning_calendar``, genuinely quarterly and carrying the actual
           announcement ``report_date``) and keeps this method only as a fallback: taking a
           "next earnings" from here yields the next fiscal-year end, e.g. 2024-06-30 (107
           days) instead of the real 2024-04-25 (41 days) print for MSFT.

           NOT fixed here on purpose. Adding ``"period": "quarter"`` cannot be validated
           without a live FMP call, would change the shape every existing consumer
           (``FactorRanker.data``, the TradingAgents "Forward Earnings Estimates" section)
           has been tuned against, and would leave 4,695 cached files holding annual rows
           under a namespace that now claims to be quarterly.

        Args:
            symbol: Stock ticker symbol
            frequency: Data frequency ('quarterly' or 'annual')
            as_of_date: Date for estimates (returns most recent estimates as of this date)
            lookback_periods: Number of future periods to retrieve estimates for (default 4)
            format_type: Output format ('dict' or 'markdown')
        
        Returns:
            Future earnings estimates in requested format
        """
        logger.debug(f"Fetching FMP earnings estimates for {symbol} ({frequency})")

        # FMP keeps ONE snapshot (today's consensus): a hermetic backtest reading it at a past as_of would
        # see later revisions. Raised BEFORE the try below, whose broad handler would turn it into an
        # {"error": ...} dict. Live (hermetic flag unset) and as_of today are unchanged.
        refuse_if_not_point_in_time(as_of_date, hermetic=_is_hermetic_fmp_history(),
                                    what=f"FMP get_earnings_estimates({symbol})")

        try:
            # Use direct API call since fmpsdk doesn't have analyst_estimates method
            # FMP API: https://financialmodelingprep.com/api/v3/analyst-estimates/{symbol}
            url = f"https://financialmodelingprep.com/api/v3/analyst-estimates/{symbol}"
            params = {
                "apikey": self.api_key,
                "limit": 20  # Get extra to ensure we have enough future estimates
            }

            def _fetch_estimates():
                # Through fmp_http_get: shares the global FMP rate-limit gate (a raw requests.get
                # would bypass it and storm the limit under the parallel GA grid) + handles the
                # 200-with-error-body case. Raises on an FMP error/unexpected payload so the disk
                # cache NEVER persists an error (it only caches a truthy, valid result) and the
                # call is retried next run.
                response = fmp_http_get(url, params, symbol=symbol,
                                        endpoint="analyst-estimates", timeout=30)
                data = response.json()
                # FMP returns rate-limit / API errors as HTTP 200 with a JSON dict
                # (e.g. {"Error Message": "Limit Reach."}).
                if isinstance(data, dict):
                    err = (data.get("Error Message")
                           or data.get("error")
                           or data.get("message"))
                    if err:
                        logger.error(
                            f"FMP analyst-estimates error for {symbol}. Payload: {data!r}"
                        )
                        raise FMPError(f"FMP analyst-estimates error for {symbol}: {err}")
                    logger.error(
                        f"FMP analyst-estimates unexpected payload for {symbol}. Payload: {data!r}"
                    )
                    raise FMPError(
                        f"FMP analyst-estimates returned unexpected payload for {symbol}"
                    )
                return data

            # BACKTEST-ONLY disk cache keyed by (namespace, symbol): analyst-estimates was the ONE
            # FactorRanker/PEAD input not disk-cached (earnings/balance/income/cashflow/grades are),
            # so it re-fetched over the network per symbol per rebalance — profiled as ~96% of a
            # FactorRanker forward/optimization run's wall time (SSL/connect + rate-limit sleeps).
            # Cached, spawned GA workers read the full history from disk once. Live path (TTL not
            # frozen) is an unchanged passthrough to the fetch above.
            estimates_data = fmp_history_disk_cached(
                f"earnings_estimates_{frequency}", symbol, _fetch_estimates,
            )

            if not estimates_data:
                logger.warning(f"No earnings estimates found for {symbol}")
                if format_type == "dict":
                    return {
                        "symbol": symbol,
                        "frequency": frequency,
                        "as_of_date": as_of_date.isoformat(),
                        "estimates": [],
                        "retrieved_at": datetime.now().isoformat()
                    }
                else:
                    return f"# Earnings Estimates for {symbol}\n\nNo estimates available.\n"
            
            # Filter and process estimates data
            result = {
                "symbol": symbol.upper(),
                "frequency": frequency,
                "as_of_date": as_of_date.isoformat(),
                "estimates": [],
                "retrieved_at": datetime.now().isoformat()
            }
            
            # FMP dates parse as naive; normalize as_of_date to naive so the
            # comparison never mixes offset-naive and offset-aware datetimes.
            as_of_cmp = as_of_date.replace(tzinfo=None) if as_of_date.tzinfo else as_of_date

            filtered_estimates = []
            for estimate in estimates_data:
                # Parse the date from the estimate record
                estimate_date_str = estimate.get("date", "")
                if not estimate_date_str:
                    continue

                try:
                    estimate_date = datetime.strptime(estimate_date_str, "%Y-%m-%d")
                except:
                    continue

                # Only include future estimates (after as_of_date)
                if estimate_date < as_of_cmp:
                    continue
                
                # Build estimate entry
                estimate_entry = {
                    "fiscal_date_ending": estimate_date.strftime("%Y-%m-%d"),
                    "estimated_eps_avg": float(estimate.get("estimatedEpsAvg", 0)),
                    "estimated_eps_high": float(estimate.get("estimatedEpsHigh", 0)),
                    "estimated_eps_low": float(estimate.get("estimatedEpsLow", 0)),
                    # FMP spells the EPS analyst count "numberAnalystsEstimatedEps" (plural
                    # "Analysts") -- only the REVENUE one is singular
                    # ("numberAnalystEstimatedRevenue"). This read used the singular spelling,
                    # which appears in NO cached payload, so number_of_analysts was silently 0
                    # for every symbol (verified against the 4,728 cached
                    # earnings_estimates_quarterly__*.json files, all of which carry the plural
                    # key). Both spellings are accepted so the pre-existing fixtures that use
                    # the singular one keep resolving; real payloads now resolve too.
                    "number_of_analysts": int(
                        estimate.get("numberAnalystsEstimatedEps")
                        or estimate.get("numberAnalystEstimatedEps")
                        or 0),
                }
                
                filtered_estimates.append((estimate_date, estimate_entry))
            
            # Sort by date ascending (earliest future period first)
            filtered_estimates.sort(key=lambda x: x[0])
            
            # Apply lookback_periods limit (here it means "forward periods")
            filtered_estimates = filtered_estimates[:lookback_periods]
            
            # Extract just the estimates data
            result["estimates"] = [e[1] for e in filtered_estimates]
            
            logger.info(f"Retrieved {len(result['estimates'])} earnings estimates for {symbol}")
            
            # Format output
            if format_type == "dict":
                return result
            else:
                return self._format_earnings_estimates_markdown(result)
        
        except FMPError:
            raise
        except Exception as e:
            logger.error(f"Error retrieving earnings estimates for {symbol}: {e}")
            if format_type == "dict":
                return {"error": str(e), "symbol": symbol}
            return f"Error retrieving earnings estimates for {symbol}: {str(e)}"
    
    def _earnings_history_fetch(self, symbol: str, *, fresh_today: bool):
        """The fetch behind both earnings-history reads (``get_past_earnings`` and the consensus).

        One FMP request (``historical_earning_calendar``, full history) serves both. A backtest
        (TTL-frozen) read goes straight to it -- ``fmp_history_disk_cached`` around it is unchanged.
        A LIVE read goes through ``LIVE_EARNINGS_HISTORY``: reused until the symbol reports (per FMP's
        bulk earnings calendar) or ages out; ``fresh_today`` (the consensus) only reuses today's fetch.
        """
        def fetch():
            return fmp_list_call(
                lambda: fmpsdk.historical_earning_calendar(
                    apikey=self.api_key, symbol=symbol, limit=_PAST_EARNINGS_FETCH_LIMIT),
                symbol=symbol, endpoint="historical_earning_calendar")
        if _is_ttl_frozen():
            return fetch
        return lambda: LIVE_EARNINGS_HISTORY.get(symbol, fetch, self._earnings_calendar_rows,
                                                 fresh_today=fresh_today)

    def _earnings_calendar_rows(self, start, end) -> list:
        """FMP's market-wide earnings calendar for [start, end]: one call, every symbol."""
        return fmp_list_call(
            lambda: fmpsdk.earning_calendar(apikey=self.api_key, from_date=start.isoformat(),
                                            to_date=end.isoformat()),
            endpoint="earning_calendar")

    def get_quarterly_eps_consensus(self, symbol: str, as_of: Optional[datetime] = None) -> Dict[str, Any]:
        """Next UNREPORTED quarters' consensus from FMP's earnings calendar (``epsEstimated``). LIVE ONLY.

        The calendar carries one consensus per quarter (today's), no snapshot dates, no history: a hermetic
        backtest with a historical ``as_of`` raises ``EstimatesNotPointInTime``. Basis: the calendar is
        fetched now and FMP states its estimates on today's split basis, the same basis as FMP's adjusted
        earnings and our split-adjusted prices, so no adjustment is applied (and none is needed: the value
        is as of today by construction). High/low/analyst count are not in the calendar (None).
        """
        refuse_if_not_point_in_time(as_of, hermetic=_is_hermetic_fmp_history(),
                                    what=f"FMP get_quarterly_eps_consensus({symbol})")
        today = (as_of or datetime.now()).date()
        raw = fmp_history_disk_cached(
            "past_earnings_quarterly", symbol, self._earnings_history_fetch(symbol, fresh_today=True))
        quarters = []
        for row in raw or []:
            day = str(row.get("date") or "")[:10]
            est = row.get("epsEstimated")
            if not day or est is None or row.get("eps") is not None or day <= today.isoformat():
                continue                    # reported, already past, or no consensus: not an open quarter
            quarters.append({
                "fiscal_period_end": (str(row.get("fiscalDateEnding"))[:10] if row.get("fiscalDateEnding") else None),
                "report_date": day, "eps_avg": float(est), "eps_high": None, "eps_low": None,
                "analyst_count": None, "snapshot_date": today.isoformat(), "snapshot_age_days": 0,
                "label_verified": True, "split_factor": 1.0,
            })
        quarters.sort(key=lambda q: q["report_date"])
        return {"symbol": symbol.upper(), "as_of": None if as_of is None else as_of.isoformat(),
                "source": "fmp", "quarters": quarters}

    def _format_past_earnings_markdown(self, data: Dict[str, Any]) -> str:
        """Format past earnings data as markdown."""
        md = f"# Past Earnings: {data['symbol']} ({data['frequency']})\n\n"
        md += f"**Retrieved**: {data['retrieved_at']}\n"
        md += f"**Lookback Periods**: {data['lookback_periods']}\n\n"
        
        if "error" in data:
            md += f"**Error**: {data['error']}\n"
            return md
        
        if not data["earnings"]:
            md += "*No earnings data available*\n"
            return md
        
        md += "| Date | Reported EPS | Estimated EPS | Surprise | Surprise % |\n"
        md += "|------|--------------|---------------|----------|------------|\n"
        
        for earning in data["earnings"]:
            date = earning["fiscal_date_ending"]
            reported = f"${earning['reported_eps']:.2f}" if earning["reported_eps"] else "N/A"
            estimated = f"${earning['estimated_eps']:.2f}" if earning["estimated_eps"] else "N/A"
            surprise = f"${earning['surprise']:.2f}" if earning["surprise"] is not None else "N/A"
            surprise_pct = f"{earning['surprise_percent']:.1f}%" if earning["surprise_percent"] is not None else "N/A"
            
            md += f"| {date} | {reported} | {estimated} | {surprise} | {surprise_pct} |\n"
        
        return md
    
    def _format_earnings_estimates_markdown(self, data: Dict[str, Any]) -> str:
        """Format earnings estimates data as markdown."""
        md = f"# Earnings Estimates: {data['symbol']} ({data['frequency']})\n\n"
        md += f"**Retrieved**: {data['retrieved_at']}\n"
        md += f"**As of Date**: {data['as_of_date']}\n\n"
        
        if "error" in data:
            md += f"**Error**: {data['error']}\n"
            return md
        
        if not data["estimates"]:
            md += "*No earnings estimates available*\n"
            return md
        
        md += "| Date | Avg Estimate | High Estimate | Low Estimate | # Analysts |\n"
        md += "|------|--------------|---------------|--------------|------------|\n"
        
        for estimate in data["estimates"]:
            date = estimate["fiscal_date_ending"]
            avg = f"${estimate['estimated_eps_avg']:.2f}" if estimate["estimated_eps_avg"] else "N/A"
            high = f"${estimate['estimated_eps_high']:.2f}" if estimate["estimated_eps_high"] else "N/A"
            low = f"${estimate['estimated_eps_low']:.2f}" if estimate["estimated_eps_low"] else "N/A"
            analysts = estimate["number_of_analysts"]
            
            md += f"| {date} | {avg} | {high} | {low} | {analysts} |\n"

        return md

    # ------------------------------------------------------------------
    # Financial ratios / key metrics / quality (TTM)
    # ------------------------------------------------------------------
    @staticmethod
    def _rf(value):
        """Safe float (None on failure)."""
        if value is None or value == "" or value == "None":
            return None
        try:
            return float(value)
        except (ValueError, TypeError):
            return None

    def get_financial_ratios(self, symbol, as_of_date, format_type="markdown"):
        """FMP valuation / profitability / leverage / growth ratios + quality scores (TTM).

        Aggregates several FMP endpoints (each best-effort, so a missing one doesn't
        break the rest): financial_ratios_ttm, key_metrics_ttm, financial_growth,
        rating, and the v4 financial-score (Altman Z / Piotroski).
        """
        sym = symbol.upper()
        m: Dict[str, Any] = {}

        def _merge(rows):
            if rows and isinstance(rows, list) and isinstance(rows[0], dict):
                m.update(rows[0])

        # TTM ratios + key metrics + growth + rating (fmpsdk, wrapped for FMP error dicts)
        try:
            _merge(fmp_list_call(lambda: fmpsdk.financial_ratios_ttm(apikey=self.api_key, symbol=sym),
                                 symbol=sym, endpoint="financial_ratios_ttm"))
        except Exception as e:
            logger.warning(f"FMP financial_ratios_ttm failed for {sym}: {e}")
        try:
            _merge(fmp_list_call(lambda: fmpsdk.key_metrics_ttm(apikey=self.api_key, symbol=sym),
                                 symbol=sym, endpoint="key_metrics_ttm"))
        except Exception as e:
            logger.warning(f"FMP key_metrics_ttm failed for {sym}: {e}")
        growth = {}
        try:
            g = fmp_list_call(lambda: fmpsdk.financial_growth(apikey=self.api_key, symbol=sym, period="annual"),
                              symbol=sym, endpoint="financial_growth")
            if g and isinstance(g, list):
                growth = g[0]
        except Exception as e:
            logger.warning(f"FMP financial_growth failed for {sym}: {e}")
        rating = {}
        try:
            r = fmp_list_call(lambda: fmpsdk.rating(apikey=self.api_key, symbol=sym),
                              symbol=sym, endpoint="rating")
            if r and isinstance(r, list):
                rating = r[0]
        except Exception as e:
            logger.warning(f"FMP rating failed for {sym}: {e}")
        scores = {}
        try:
            # Through fmp_http_get so this shares the global FMP rate-limit gate (a raw
            # requests.get would bypass it and storm the limit under the parallel GA grid).
            resp = fmp_http_get("https://financialmodelingprep.com/api/v4/score",
                                {"symbol": sym, "apikey": self.api_key},
                                symbol=sym, endpoint="v4/score", timeout=30)
            if resp.ok:
                js = resp.json()
                if isinstance(js, list) and js and isinstance(js[0], dict):
                    scores = js[0]
        except Exception as e:
            logger.warning(f"FMP financial score failed for {sym}: {e}")

        def pick(*keys):
            for k in keys:
                if k in m and m[k] is not None:
                    return self._rf(m[k])
            return None

        def gpick(*keys):
            for k in keys:
                if k in growth and growth[k] is not None:
                    return self._rf(growth[k])
            return None

        metrics = {
            # Valuation
            "pe_ttm": pick("peRatioTTM", "priceEarningsRatioTTM"),
            "peg_ttm": pick("pegRatioTTM", "priceEarningsToGrowthRatioTTM"),
            "pb_ttm": pick("priceToBookRatioTTM", "pbRatioTTM"),
            "ps_ttm": pick("priceToSalesRatioTTM", "priceSalesRatioTTM"),
            "pfcf_ttm": pick("priceToFreeCashFlowsRatioTTM", "pfcfRatioTTM"),
            "ev_ebitda_ttm": pick("enterpriseValueOverEBITDATTM", "evToEBITDATTM"),
            "ev_sales_ttm": pick("evToSalesTTM"),
            "dividend_yield_ttm": pick("dividendYieldTTM", "dividendYielTTM"),
            "payout_ratio_ttm": pick("payoutRatioTTM", "dividendPayoutRatioTTM"),
            # Profitability
            "gross_margin_ttm": pick("grossProfitMarginTTM"),
            "operating_margin_ttm": pick("operatingProfitMarginTTM"),
            "net_margin_ttm": pick("netProfitMarginTTM"),
            "roe_ttm": pick("returnOnEquityTTM"),
            "roa_ttm": pick("returnOnAssetsTTM"),
            "roic_ttm": pick("roicTTM", "returnOnInvestedCapitalTTM"),
            # Leverage & liquidity
            "debt_to_equity_ttm": pick("debtEquityRatioTTM", "debtToEquityTTM"),
            "net_debt_to_ebitda_ttm": pick("netDebtToEBITDATTM"),
            "interest_coverage_ttm": pick("interestCoverageTTM"),
            "current_ratio_ttm": pick("currentRatioTTM"),
            "quick_ratio_ttm": pick("quickRatioTTM"),
            # Cash flow / per share
            "fcf_yield_ttm": pick("freeCashFlowYieldTTM"),
            "fcf_per_share_ttm": pick("freeCashFlowPerShareTTM"),
            "eps_ttm": pick("netIncomePerShareTTM", "epsTTM"),
            "book_value_per_share_ttm": pick("bookValuePerShareTTM"),
            "revenue_per_share_ttm": pick("revenuePerShareTTM"),
            # Growth
            "revenue_growth": gpick("revenueGrowth"),
            "eps_growth": gpick("epsgrowth", "epsGrowth"),
            "fcf_growth": gpick("freeCashFlowGrowth"),
            "revenue_growth_3y": gpick("threeYRevenueGrowthPerShare"),
            "revenue_growth_5y": gpick("fiveYRevenueGrowthPerShare"),
            # Quality / rating
            "fmp_rating": rating.get("rating"),
            "fmp_rating_recommendation": rating.get("ratingRecommendation"),
            "fmp_rating_score": rating.get("ratingScore"),
            "altman_z_score": self._rf(scores.get("altmanZScore")),
            "piotroski_score": self._rf(scores.get("piotroskiScore")),
        }

        dict_response = {"symbol": sym, "as_of_date": as_of_date.isoformat(), "metrics": metrics}
        if format_type == "dict":
            return dict_response
        markdown = self._format_ratios_markdown(sym, metrics)
        if format_type == "both":
            return {"text": markdown, "data": dict_response}
        return markdown

    @staticmethod
    def _format_ratios_markdown(symbol, m):
        def num(v, d=2):
            return f"{v:.{d}f}" if isinstance(v, (int, float)) else "N/A"

        def pct(v):
            return f"{v * 100:.1f}%" if isinstance(v, (int, float)) else "N/A"

        lines = [f"# Financial Ratios & Key Metrics (TTM): {symbol}", ""]
        lines += [
            "## Valuation",
            f"- **P/E (TTM):** {num(m['pe_ttm'])}",
            f"- **PEG:** {num(m['peg_ttm'])}",
            f"- **P/B:** {num(m['pb_ttm'])}",
            f"- **P/S:** {num(m['ps_ttm'])}",
            f"- **P/FCF:** {num(m['pfcf_ttm'])}",
            f"- **EV/EBITDA:** {num(m['ev_ebitda_ttm'])}",
            f"- **EV/Sales:** {num(m['ev_sales_ttm'])}",
            f"- **Dividend Yield:** {pct(m['dividend_yield_ttm'])}",
            f"- **Payout Ratio:** {pct(m['payout_ratio_ttm'])}",
            "",
            "## Profitability",
            f"- **Gross Margin:** {pct(m['gross_margin_ttm'])}",
            f"- **Operating Margin:** {pct(m['operating_margin_ttm'])}",
            f"- **Net Margin:** {pct(m['net_margin_ttm'])}",
            f"- **ROE:** {pct(m['roe_ttm'])}",
            f"- **ROA:** {pct(m['roa_ttm'])}",
            f"- **ROIC:** {pct(m['roic_ttm'])}",
            "",
            "## Leverage & Liquidity",
            f"- **Debt/Equity:** {num(m['debt_to_equity_ttm'])}",
            f"- **Net Debt/EBITDA:** {num(m['net_debt_to_ebitda_ttm'])}",
            f"- **Interest Coverage:** {num(m['interest_coverage_ttm'])}",
            f"- **Current Ratio:** {num(m['current_ratio_ttm'])}",
            f"- **Quick Ratio:** {num(m['quick_ratio_ttm'])}",
            "",
            "## Cash Flow & Per-Share",
            f"- **FCF Yield:** {pct(m['fcf_yield_ttm'])}",
            f"- **FCF / Share:** {num(m['fcf_per_share_ttm'])}",
            f"- **EPS (TTM):** {num(m['eps_ttm'])}",
            f"- **Book Value / Share:** {num(m['book_value_per_share_ttm'])}",
            f"- **Revenue / Share:** {num(m['revenue_per_share_ttm'])}",
            "",
            "## Growth",
            f"- **Revenue Growth (YoY):** {pct(m['revenue_growth'])}",
            f"- **EPS Growth (YoY):** {pct(m['eps_growth'])}",
            f"- **FCF Growth (YoY):** {pct(m['fcf_growth'])}",
            f"- **Revenue/Share 3Y CAGR:** {pct(m['revenue_growth_3y'])}",
            f"- **Revenue/Share 5Y CAGR:** {pct(m['revenue_growth_5y'])}",
            "",
            "## Quality & Rating",
            f"- **FMP Rating:** {m.get('fmp_rating') or 'N/A'} "
            f"({m.get('fmp_rating_recommendation') or 'N/A'}, score {m.get('fmp_rating_score') or 'N/A'})",
            f"- **Altman Z-Score:** {num(m['altman_z_score'])}",
            f"- **Piotroski Score:** {num(m['piotroski_score'], 0)}",
        ]
        return "\n".join(lines)
