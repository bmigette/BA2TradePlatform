"""
Financial Modeling Prep (FMP) Insider Trading Provider

This provider uses the FMP API to retrieve insider trading data.

API Documentation: https://site.financialmodelingprep.com/developer/docs#insider-trading
"""

from typing import Dict, Any, Literal, Optional
from datetime import datetime, timezone

import requests

from ba2_providers.fmp_common import (
    FMPError, _is_ttl_frozen, fmp_history_disk_cached, fmp_http_get, fmp_json_call)
from ba2_common.core.interfaces import CompanyInsiderInterface
from ba2_common.core.provider_utils import (
    calculate_date_range,
    log_provider_call,
    insider_effective_date,
)
from ba2_common.core.knowability import intraday_decision_clock
from ba2_common.config import get_app_setting
from ba2_common.logger import logger

#: Symbols whose history was reported as cut at the page cap (one WARNING per symbol per process).
_CAP_WARNED: set = set()

_UNPARSED = object()  # sentinel: "date not yet parsed for this row" (distinct from a parsed None)


class FMPInsiderProvider(CompanyInsiderInterface):
    """
    Financial Modeling Prep Insider Trading Provider.
    
    Provides access to insider trading data from FMP API, including:
    - Insider transactions (buys, sells, exercises, etc.)
    - Aggregated insider sentiment metrics
    - SEC Form 4 filing data
    
    Requires FMP API key (free tier available).
    """
    
    def __init__(self):
        """Initialize the FMP Insider Provider with API key."""
        super().__init__()
        
        # Get API key from settings
        self.api_key = get_app_setting("FMP_API_KEY")
        
        if not self.api_key:
            raise ValueError(
                "FMP API key not configured. "
                "Please set 'FMP_API_KEY' in AppSetting table."
            )
        
        logger.info("FMPInsiderProvider initialized successfully")
    
    def get_provider_name(self) -> str:
        """Get the provider name."""
        return "fmp"
    
    def get_supported_features(self) -> list[str]:
        """Get supported features of this provider."""
        return ["insider_transactions", "insider_sentiment"]
    
    def validate_config(self) -> bool:
        """Validate provider configuration."""
        return bool(self.api_key)
    
    def _format_as_dict(self, data: Any) -> Dict[str, Any]:
        """Format insider data as dictionary."""
        if isinstance(data, dict):
            return data
        return {"data": data}
    
    def _format_as_markdown(self, data: Any) -> str:
        """Format insider data as markdown."""
        if isinstance(data, str):
            return data
        if isinstance(data, dict) and "markdown" in data:
            return data["markdown"]
        return str(data)

    # FMP returns Form-4 insider rows newest-first, 100 per page. ``fmpsdk.insider_trading``
    # only ever returns page 0 (the latest ~14 months) and ignores ``limit`` — so any backtest
    # whose as_of predates that window saw ZERO insider rows for every symbol. The v4 endpoint's
    # ``page`` param is the only way to reach history, so paginate it into the full per-symbol
    # series (which is then date/as_of-filtered downstream, and disk-cached per symbol).
    _INSIDER_V4_URL = "https://financialmodelingprep.com/api/v4/insider-trading"
    #: Page cap of the SHARED (disk-cached) history: 2,000 rows. Do not raise it on its own: the files
    #: already stored were cut there, and ``ml_features.INSIDER_ROW_CAP`` recognises a cut file by it.
    _INSIDER_MAX_PAGES = 20
    #: A LIVE read (nothing stored) goes on past that, up to here, while its window is not covered yet.
    _INSIDER_LIVE_MAX_PAGES = 100

    def _fetch_insider_history(self, symbol: str, window_start: Optional[datetime] = None) -> list:
        """Paginate FMP v4 insider-trading into the full per-symbol history (newest filing first).

        Returns ``[]`` on no data. RAISES when any page fails (``FMPError``, an HTTP-200 error body
        included): the pages already read are the newest rows only, and returned as the whole
        history they were cached as such.

        Without ``window_start`` (prewarm) the result is window-independent, so the per-symbol disk
        cache stays correct for any as_of/date range; it stops at ``_INSIDER_MAX_PAGES``. With it
        (live) it may read further, but only until a filing older than the window is reached.
        Older rows left behind for lack of pages are reported once per symbol."""
        rows: list = []
        start_day = window_start.date().isoformat() if window_start is not None else None
        max_pages = self._INSIDER_MAX_PAGES if start_day is None else self._INSIDER_LIVE_MAX_PAGES
        for page in range(max_pages):
            batch = fmp_json_call(
                lambda: fmp_http_get(
                    self._INSIDER_V4_URL,
                    params={"symbol": symbol, "page": page, "apikey": self.api_key},
                    symbol=symbol, endpoint="insider-trading",
                ), expect=list, symbol=symbol, endpoint="insider-trading")
            rows.extend(batch)
            if len(batch) < 100:  # last page reached (an empty one included)
                return rows
            if start_day is not None and page + 1 >= self._INSIDER_MAX_PAGES:
                # A trade is filed on or after its day, so once the filings are older than the
                # window every later page is outside it: nothing this read needs is missing.
                filed = [str(r.get("filingDate") or "")[:10] for r in batch]
                filed = [d for d in filed if d]
                if filed and min(filed) < start_day:
                    return rows
        if symbol not in _CAP_WARNED:
            _CAP_WARNED.add(symbol)
            logger.warning(
                f"FMP insider history of {symbol} is CUT at {len(rows)} rows ({max_pages} pages): older "
                f"transactions are missing (oldest filing kept: {str(rows[-1].get('filingDate') or '?')[:10]})")
        return rows

    @log_provider_call
    def get_insider_transactions(
        self,
        symbol: str,
        end_date: datetime,
        start_date: Optional[datetime] = None,
        lookback_days: Optional[int] = None,
        as_of: Optional[datetime] = None,
        format_type: Literal["dict", "markdown", "both"] = "markdown"
    ) -> Dict[str, Any] | str:
        """
        Get insider trading transactions for a company.

        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL', 'MSFT')
            end_date: End date (inclusive)
            start_date: Start date (use either this OR lookback_days, not both)
            lookback_days: Days to look back from end_date (use either this OR start_date, not both)
            as_of: Point-in-time anchor (LOOKAHEAD FIX). When set, a transaction is
                only included once its Form-4 ``filingDate`` (effective/publication
                date) is on or before ``as_of`` — ``transactionDate`` remains the
                value/display date and the window bound. When ``None`` (live) the
                behaviour is byte-identical to before: filtering keys solely on the
                ``transactionDate`` range.
            format_type: Output format ('dict', 'markdown', or 'both')

        Returns:
            Insider transaction data in requested format

        Raises:
            ValueError: If both start_date and lookback_days are provided, or if neither is provided
            FMPError / requests.RequestException: the history could not be fetched. Never an error
                string or an empty answer: "no insider bought" and "FMP did not answer" are
                different facts, and the caller decides on the first.
        """
        # Validate date parameters
        if start_date and lookback_days:
            raise ValueError("Provide either start_date OR lookback_days, not both")
        if not start_date and not lookback_days:
            raise ValueError("Must provide either start_date or lookback_days")
        
        # Calculate start_date if using lookback_days
        if lookback_days:
            actual_start_date, end_date = calculate_date_range(end_date, lookback_days)
        else:
            actual_start_date = start_date
        
        logger.debug(
            f"Fetching FMP insider transactions for {symbol} from "
            f"{actual_start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}"
        )
        
        try:
            # Full per-symbol insider history (paginated v4 fetch above), behind a BACKTEST-ONLY
            # disk cache keyed by symbol — the fetch is as_of-independent (the date-range /
            # no-lookahead filtering below is unchanged), so a per-symbol cache is safe and lets
            # spawned GA workers read it from disk instead of re-fetching. Namespace bumped
            # insider -> insider_v2 so stale single-page caches (latest ~14 months only) from
            # before the pagination fix are not reused.
            # In-process cache (added inside fmp_history_disk_cached) -> backtest-only disk cache
            # -> paginated FMP fetch. The in-process layer holds the loaded rows in memory so the
            # per-bar filter below neither re-reads disk nor re-parses the full history (date
            # parsing memoizes on the SAME row objects across bars).
            # Live (not frozen) nothing is stored, so the read may follow its own window.
            fetch = ((lambda: self._fetch_insider_history(symbol)) if _is_ttl_frozen() else
                     (lambda: self._fetch_insider_history(symbol, window_start=actual_start_date)))
            insider_data = fmp_history_disk_cached("insider_v2", symbol, fetch)

            if not insider_data:
                logger.warning(f"No insider data returned from FMP for {symbol}")
                return self._format_empty_transactions(symbol, actual_start_date, end_date, format_type)
            
            # Filter transactions by date range
            filtered_transactions = []
            total_purchase_value = 0.0
            total_sale_value = 0.0
            
            for transaction in insider_data:
                # Parse transaction date — MEMOIZED on the row (``_td_memo``) so a multi-bar
                # backtest parses each row's date once instead of every analysis bar (the rows are
                # the SAME objects held in the in-process cache above). Mirrors FMPRating._pd.
                trans_date = transaction.get("_td_memo", _UNPARSED)
                if trans_date is _UNPARSED:
                    trans_date_str = transaction.get("transactionDate", "")
                    try:
                        td = datetime.fromisoformat(trans_date_str.split("T")[0]) if trans_date_str else None
                        if td is not None and td.tzinfo is None:
                            td = td.replace(tzinfo=timezone.utc)
                    except (ValueError, AttributeError):
                        td = None
                    trans_date = td
                    transaction["_td_memo"] = td
                if trans_date is None:
                    continue

                # No-lookahead anchor (LOOKAHEAD BUG FIX): when as_of is set, a trade
                # is only knowable once its Form-4 filingDate (effective date) <= as_of.
                # When as_of is None (live) this branch is skipped, preserving the
                # original transactionDate-range-only behaviour byte-for-byte. The effective
                # date is likewise memoized per row (``_eff_memo``).
                if as_of is not None:
                    # The memo is keyed by the clock kind: these rows live in a process-wide
                    # cache shared by every run, and the intraday-clock effective date (a filing
                    # INSTANT) differs from the legacy one (a date).
                    _kind = intraday_decision_clock()
                    _memo = transaction.get("_eff_memo", _UNPARSED)
                    if _memo is _UNPARSED or _memo[0] != _kind:
                        eff = insider_effective_date(transaction)
                        transaction["_eff_memo"] = (_kind, eff)
                    else:
                        eff = _memo[1]
                    if eff is None or eff > as_of:
                        continue

                # Check if in date range
                if actual_start_date <= trans_date <= end_date:
                    filtered_transactions.append(transaction)
                    
                    # Calculate transaction values
                    trans_type = transaction.get("transactionType", "").upper()
                    securities_transacted = float(transaction.get("securitiesTransacted", 0) or 0)
                    price = float(transaction.get("price", 0) or 0)
                    value = securities_transacted * price
                    
                    # Accumulate purchase/sale values
                    # P-Purchase, S-Sale, M-Option Exercise, A-Award, D-Disposition
                    if trans_type in ["P-PURCHASE", "M-EXEMPT"]:
                        total_purchase_value += abs(value)
                    elif trans_type in ["S-SALE", "D-RETURN"]:
                        total_sale_value += abs(value)
            
            net_value = total_purchase_value - total_sale_value
            
            # Build dict response
            dict_response = {
                "symbol": symbol,
                "start_date": actual_start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "transaction_count": len(filtered_transactions),
                "total_purchase_value": total_purchase_value,
                "total_sale_value": total_sale_value,
                "net_transaction_value": net_value,
                "transactions": [
                    {
                        "filing_date": t.get("filingDate", ""),
                        "transaction_date": t.get("transactionDate", ""),
                        "insider_name": t.get("reportingName", ""),
                        "title": t.get("typeOfOwner", ""),
                        "transaction_type": t.get("transactionType", ""),
                        "shares": float(t.get("securitiesTransacted", 0) or 0),
                        "price": float(t.get("price", 0) or 0),
                        "value": float(t.get("securitiesTransacted", 0) or 0) * float(t.get("price", 0) or 0),
                        "shares_owned_following": float(t.get("securitiesOwned", 0) or 0),
                        "form_type": t.get("formType", ""),
                        "sec_link": t.get("link", "")
                    }
                    for t in filtered_transactions
                ]
            }
            
            # Build markdown response
            markdown = f"# Insider Transactions for {symbol}\n\n"
            markdown += f"**Period:** {actual_start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}\n"
            markdown += f"**Transactions:** {len(filtered_transactions)}\n\n"
            markdown += f"**Summary:**\n"
            markdown += f"- Total Purchases: ${total_purchase_value:,.2f}\n"
            markdown += f"- Total Sales: ${total_sale_value:,.2f}\n"
            markdown += f"- Net Activity: ${net_value:,.2f}\n\n"
            
            if filtered_transactions:
                markdown += "## Recent Transactions\n\n"
                markdown += "| Date | Insider | Type | Shares | Price | Value |\n"
                markdown += "|------|---------|------|--------|-------|-------|\n"
                
                for t in filtered_transactions[:20]:  # Limit to 20 most recent
                    trans_date = t.get("transactionDate", "")[:10]
                    insider = t.get("reportingName", "Unknown")[:30]
                    trans_type = t.get("transactionType", "")
                    shares = float(t.get("securitiesTransacted", 0) or 0)
                    price = float(t.get("price", 0) or 0)
                    value = shares * price
                    
                    markdown += f"| {trans_date} | {insider} | {trans_type} | {shares:,.0f} | ${price:.2f} | ${value:,.2f} |\n"
                
                if len(filtered_transactions) > 20:
                    markdown += f"\n*Showing 20 of {len(filtered_transactions)} transactions*\n"
            
            # Return based on format_type
            if format_type == "dict":
                return dict_response
            elif format_type == "both":
                return {
                    "text": markdown,
                    "data": dict_response
                }
            else:  # markdown
                return markdown
                
        except (FMPError, requests.exceptions.RequestException) as e:
            logger.error(f"Error fetching FMP insider transactions for {symbol}: {e}")
            raise
        except Exception as e:
            logger.error(f"Error fetching FMP insider transactions for {symbol}: {e}")
            return f"Error fetching insider transactions: {str(e)}"
    
    @log_provider_call
    def get_insider_sentiment(
        self,
        symbol: str,
        end_date: datetime,
        start_date: Optional[datetime] = None,
        lookback_days: Optional[int] = None,
        format_type: Literal["dict", "markdown", "both"] = "markdown"
    ) -> Dict[str, Any] | str:
        """
        Get aggregated insider sentiment metrics for a company.
        
        This calculates sentiment based on insider transaction patterns.
        
        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL', 'MSFT')
            end_date: End date (inclusive)
            start_date: Start date (use either this OR lookback_days, not both)
            lookback_days: Days to look back from end_date (use either this OR start_date, not both)
            format_type: Output format ('dict', 'markdown', or 'both')
        
        Returns:
            Insider sentiment data in requested format
        
        Raises:
            ValueError: If both start_date and lookback_days are provided, or if neither is provided
        """
        # Default to 90 days if neither start_date nor lookback_days provided
        if not start_date and not lookback_days:
            lookback_days = 90
            logger.warning(f"No date range provided for insider sentiment, defaulting to lookback_days=90")
        
        # Get transaction data first
        transactions_dict = self.get_insider_transactions(
            symbol=symbol,
            end_date=end_date,
            start_date=start_date,
            lookback_days=lookback_days,
            format_type="dict"
        )
        
        if isinstance(transactions_dict, str):
            # Error occurred
            return transactions_dict
        
        # Calculate sentiment metrics
        purchase_count = 0
        sale_count = 0
        total_shares_purchased = 0
        total_shares_sold = 0
        
        for trans in transactions_dict.get("transactions", []):
            trans_type = trans.get("transaction_type", "").upper()
            shares = abs(trans.get("shares", 0))
            
            if trans_type in ["P-PURCHASE", "M-EXEMPT"]:
                purchase_count += 1
                total_shares_purchased += shares
            elif trans_type in ["S-SALE", "D-RETURN"]:
                sale_count += 1
                total_shares_sold += shares
        
        # Calculate sentiment score (-1 to 1)
        total_transactions = purchase_count + sale_count
        if total_transactions > 0:
            sentiment_score = (purchase_count - sale_count) / total_transactions
        else:
            sentiment_score = 0.0
        
        # Determine sentiment label
        if sentiment_score > 0.3:
            sentiment_label = "bullish"
        elif sentiment_score < -0.3:
            sentiment_label = "bearish"
        else:
            sentiment_label = "neutral"
        
        # Validate date parameters
        if start_date and lookback_days:
            raise ValueError("Provide either start_date OR lookback_days, not both")
        if not start_date and not lookback_days:
            raise ValueError("Must provide either start_date or lookback_days")
        
        # Calculate start_date if using lookback_days
        if lookback_days:
            actual_start_date, end_date = calculate_date_range(end_date, lookback_days)
        else:
            actual_start_date = start_date
        
        # Build dict response
        dict_response = {
            "symbol": symbol,
            "start_date": actual_start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "sentiment_score": round(sentiment_score, 3),
            "sentiment_label": sentiment_label,
            "total_transactions": total_transactions,
            "purchase_transactions": purchase_count,
            "sale_transactions": sale_count,
            "total_shares_purchased": total_shares_purchased,
            "total_shares_sold": total_shares_sold,
            "net_shares": total_shares_purchased - total_shares_sold,
            "total_purchase_value": transactions_dict.get("total_purchase_value", 0),
            "total_sale_value": transactions_dict.get("total_sale_value", 0),
            "net_transaction_value": transactions_dict.get("net_transaction_value", 0)
        }
        
        # Build markdown response
        markdown = f"# Insider Sentiment for {symbol}\n\n"
        markdown += f"**Period:** {actual_start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}\n\n"
        markdown += f"## Overall Sentiment: **{sentiment_label.upper()}** ({sentiment_score:+.2f})\n\n"
        markdown += f"**Transaction Summary:**\n"
        markdown += f"- Total Transactions: {total_transactions}\n"
        markdown += f"- Purchases: {purchase_count} ({total_shares_purchased:,.0f} shares)\n"
        markdown += f"- Sales: {sale_count} ({total_shares_sold:,.0f} shares)\n"
        markdown += f"- Net Shares: {total_shares_purchased - total_shares_sold:+,.0f}\n\n"
        markdown += f"**Value Summary:**\n"
        markdown += f"- Purchase Value: ${transactions_dict.get('total_purchase_value', 0):,.2f}\n"
        markdown += f"- Sale Value: ${transactions_dict.get('total_sale_value', 0):,.2f}\n"
        markdown += f"- Net Value: ${transactions_dict.get('net_transaction_value', 0):+,.2f}\n\n"
        
        # Return based on format_type
        if format_type == "dict":
            return dict_response
        elif format_type == "both":
            return {
                "text": markdown,
                "data": dict_response
            }
        else:  # markdown
            return markdown
    
    def _format_empty_transactions(
        self,
        symbol: str,
        start_date: datetime,
        end_date: datetime,
        format_type: Literal["dict", "markdown", "both"]
    ) -> Dict[str, Any] | str:
        """Format an empty response when no transactions are found."""
        if format_type == "dict":
            return {
                "symbol": symbol,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "transaction_count": 0,
                "total_purchase_value": 0.0,
                "total_sale_value": 0.0,
                "net_transaction_value": 0.0,
                "transactions": []
            }
        else:
            return f"# Insider Transactions for {symbol}\n\nNo insider transactions found for the specified period.\n"
