"""
FMP OHLCV Provider

Historical stock price data provider using Financial Modeling Prep API.
Provides OHLCV (Open, High, Low, Close, Volume) data for stocks.

API Documentation: 
- Intraday (1-30min): https://site.financialmodelingprep.com/developer/docs#intraday-30-min
- Historical Daily: https://site.financialmodelingprep.com/developer/docs#historical-price-eod-full
"""

from typing import Annotated, Optional, Dict, Any
from datetime import datetime, timedelta
import pandas as pd
import requests

from ba2_common.core.interfaces.MarketDataProviderInterface import MarketDataProviderInterface
from ba2_common.logger import logger
from ba2_common.config import get_app_setting


#: How long an EMPTY history answer is remembered before the provider asks again.
#: Minutes, not hours: an empty window is usually a weekend/holiday tail that will
#: stay empty for a while, but it can also be a symbol whose first bar is about to
#: publish, and the rule is that a transient absence must never become a permanent one.
_EMPTY_HISTORY_MEMO_TTL_S = 600.0


class FMPOHLCVProvider(MarketDataProviderInterface):
    """
    Financial Modeling Prep OHLCV data provider.
    
    Uses FMP API to retrieve historical stock price data.
    Supports multiple timeframes (1min, 5min, 15min, 30min, 1hour, 4hour, 1day).
    
    API Endpoints:
        - Intraday: /api/v3/historical-chart/{interval}/{symbol}
        - Daily: /api/v3/historical-price-full/{symbol}
    
    Requires:
        - FMP API key in app settings (FMP_API_KEY)
    """
    
    # Timeframe mapping: user format -> FMP API interval
    TIMEFRAME_MAP = {
        "1m": "1min",
        "1min": "1min",
        "5m": "5min",
        "5min": "5min",
        "15m": "15min",
        "15min": "15min",
        "30m": "30min",
        "30min": "30min",
        "1h": "1hour",
        "1hour": "1hour",
        "4h": "4hour",
        "4hour": "4hour",
        "1d": "daily",
        "1day": "daily",
    }
    
    # Base URL for FMP API
    BASE_URL = "https://financialmodelingprep.com/api/v3"
    
    def __init__(self, *, api_key: Optional[str] = None):
        """Initialize FMP OHLCV provider with caching support."""
        # Call parent __init__ to set up caching
        super().__init__()
        
        # Get API key from settings
        # Maintenance tools can supply a key read from a read-only settings DB
        # without initializing the application's writable database engine.
        self.api_key = get_app_setting("FMP_API_KEY") if api_key is None else api_key
        
        if not self.api_key:
            raise ValueError(
                "FMP API key not configured. "
                "Please set FMP_API_KEY in app settings."
            )
        
        logger.debug("Initialized FMPOHLCVProvider with caching")
    
    def _get_ohlcv_data_impl(
        self,
        symbol: Annotated[str, "Stock ticker symbol"],
        start_date: Annotated[datetime, "Start date for data"],
        end_date: Annotated[datetime, "End date for data"],
        interval: Annotated[str, "Data interval (1m, 5m, 15m, 30m, 1h, 4h, 1d)"] = "1d"
    ) -> pd.DataFrame:
        """
        Fetch OHLCV data from FMP API (internal implementation).
        
        This method is called by the parent class's get_ohlcv_data() method
        when cache is invalid or disabled.
        
        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL', 'MSFT')
            start_date: Start date for data
            end_date: End date for data
            interval: Data interval (1m, 5m, 15m, 30m, 1h, 4h, 1d)
        
        Returns:
            DataFrame with columns: Date, Open, High, Low, Close, Volume
        
        Raises:
            ValueError: If interval not supported
            requests.HTTPError: If API request fails
        """
        # Map interval to FMP format
        if interval not in self.TIMEFRAME_MAP:
            raise ValueError(
                f"Interval '{interval}' not supported by FMP. "
                f"Supported intervals: {list(self.TIMEFRAME_MAP.keys())}"
            )
        
        fmp_interval = self.TIMEFRAME_MAP[interval]
        
        logger.debug(
            f"Fetching FMP OHLCV data for {symbol} from {start_date.date()} "
            f"to {end_date.date()} with interval {interval} (FMP: {fmp_interval})"
        )
        
        try:
            # Choose endpoint based on interval
            if fmp_interval == "daily":
                # Use historical-price-full for daily data
                df = self._fetch_daily_data(symbol, start_date, end_date)
            else:
                # Use historical-chart for intraday data
                df = self._fetch_intraday_data(symbol, start_date, end_date, fmp_interval)
            
            if df.empty:
                logger.warning(f"No data returned from FMP for {symbol}")
                return pd.DataFrame(columns=['Date', 'Open', 'High', 'Low', 'Close', 'Volume'])
            
            logger.info(f"Retrieved {len(df)} bars from FMP for {symbol}")
            
            return df
            
        except Exception as e:
            logger.error(f"Failed to get FMP OHLCV data for {symbol}: {e}", exc_info=True)
            raise
    
    def _fetch_daily_data(
        self, 
        symbol: str, 
        start_date: datetime, 
        end_date: datetime
    ) -> pd.DataFrame:
        """
        Fetch daily OHLCV data from FMP API.
        
        Uses /api/v3/historical-price-full/{symbol} endpoint.
        
        Args:
            symbol: Stock ticker symbol
            start_date: Start date for data
            end_date: End date for data
        
        Returns:
            DataFrame with columns: Date, Open, High, Low, Close, Volume
        """
        url = f"{self.BASE_URL}/historical-price-full/{symbol}"
        
        params = {
            "apikey": self.api_key,
            "from": start_date.strftime("%Y-%m-%d"),
            "to": end_date.strftime("%Y-%m-%d")
        }
        
        safe_params = {k: v for k, v in params.items() if k != "apikey"}
        logger.debug(f"FMP API request: {url} with params: {safe_params}")

        # Shared FMP GET with backoff retry on 429/5xx + transient errors.
        from ba2_providers.fmp_common import (
            FMP_LIVE_CACHE_MISS, fmp_http_get, fmp_live_cache_get, fmp_live_cache_put,
        )
        import time as _time
        _empty = pd.DataFrame(columns=['Date', 'Open', 'High', 'Low', 'Close', 'Volume'])

        # FMP intermittently returns HTTP 200 with NO 'historical' key (or an empty list) for a
        # symbol — a transient under-load hiccup, not a real "no data" (it usually succeeds on a
        # re-request). fmp_http_get only backs off on HTTP errors (429/5xx), so the empty-200 isn't
        # retried there; do a few backoff'd re-GETs here (each reuses fmp_http_get's own 429/5xx
        # backoff + global rate-limit gate) before giving up.
        # A WINDOW THAT REALLY IS EMPTY must not be re-asked all day. The retry below is
        # right for a transient empty-200, but nothing recorded that we had just asked:
        # prod logged SPY giving up 37 times on 2026-09-08 -- 111 HTTP calls and ~220
        # seconds of backoff sleeping -- for a weekend tail with no new bars to return.
        #
        # SHORT, and deliberately not durable. The platform rule is never to cache a
        # transient failure as permanent absence, so this remembers "asked recently and
        # got nothing" for minutes, not for the session: real data appearing is picked up
        # on the next expiry, while a refresh loop firing every few seconds stops being
        # multiplied by three.
        empty_key = f"fmp:empty-history:{symbol}:{params.get('from')}:{params.get('to')}"
        if fmp_live_cache_get(empty_key, _EMPTY_HISTORY_MEMO_TTL_S) is not FMP_LIVE_CACHE_MISS:
            logger.debug(f"FMP returned no history for {symbol} moments ago; not re-asking "
                         f"until that memo expires")
            return _empty

        historical = None
        for _attempt in range(3):
            response = fmp_http_get(url, params=params, symbol=symbol, endpoint="historical-price-full")
            data = response.json()
            if isinstance(data, dict) and data.get("historical"):
                historical = data["historical"]
                break
            if _attempt < 2:
                logger.warning(f"No/empty 'historical' for {symbol} (attempt {_attempt + 1}/3) — backing off")
                _time.sleep(2.0 * (_attempt + 1))  # 2s, 4s
        if not historical:
            logger.warning(f"No 'historical' data from FMP for {symbol} after 3 attempts")
            fmp_live_cache_put(empty_key, True, _EMPTY_HISTORY_MEMO_TTL_S)
            return _empty
        
        # Convert to DataFrame
        df = pd.DataFrame(historical)
        
        # Rename columns to match expected format
        df = df.rename(columns={
            "date": "Date",
            "open": "Open",
            "high": "High",
            "low": "Low",
            "close": "Close",
            "volume": "Volume"
        })
        
        # Select only needed columns
        df = df[['Date', 'Open', 'High', 'Low', 'Close', 'Volume']]
        
        # Convert Date to datetime with UTC timezone
        df['Date'] = pd.to_datetime(df['Date'], utc=True)
        
        # Sort by date (FMP returns newest first)
        df = df.sort_values('Date')
        
        # Reset index
        df = df.reset_index(drop=True)
        
        return df
    
    def _fetch_intraday_data(
        self, 
        symbol: str, 
        start_date: datetime, 
        end_date: datetime,
        fmp_interval: str
    ) -> pd.DataFrame:
        """
        Fetch intraday OHLCV data from FMP API.
        
        Uses /api/v3/historical-chart/{interval}/{symbol} endpoint.
        
        Note: FMP intraday API has limitations:
        - Free tier: Last 5 days only
        - Premium: More historical data available
        
        Args:
            symbol: Stock ticker symbol
            start_date: Start date for data
            end_date: End date for data
            fmp_interval: FMP interval format (1min, 5min, 15min, 30min, 1hour, 4hour)
        
        Returns:
            DataFrame with columns: Date, Open, High, Low, Close, Volume
        """
        url = f"{self.BASE_URL}/historical-chart/{fmp_interval}/{symbol}"

        # FMP caps each intraday response at ~624 bars (~8 trading days) ending at `to`: a single
        # wide request therefore returns ONLY the tail of the range. Chunk into <=8-calendar-day
        # windows (<=~6 trading days, safely under the cap) and concatenate so we get full history.
        import os as _os
        from datetime import timedelta as _td
        from concurrent.futures import ThreadPoolExecutor
        from ba2_providers.fmp_common import carry_fail_fast, fmp_http_get, fmp_json_call
        from ba2_common.core.replay.context import run_in_capture_context

        def _day(d):
            return d.date() if hasattr(d, "date") else pd.Timestamp(d).date()

        chunk_days = 8
        # Build the <=8-day (from,to) windows up front, then fetch them CONCURRENTLY: FMP caps each
        # call at ~624 bars so deep history needs many small calls — parallelising turns a long
        # serial chain into a fan-out. fmp_http_get's backoff absorbs the rate-limit pressure.
        windows: list = []
        win_start = _day(start_date)
        end_day = _day(end_date)
        while win_start <= end_day:
            win_end = min(win_start + _td(days=chunk_days), end_day)
            windows.append((win_start, win_end))
            win_start = win_end + _td(days=1)

        def _fetch_window(w):
            ws, we = w
            params = {
                "apikey": self.api_key,
                "from": ws.strftime("%Y-%m-%d"),
                "to": we.strftime("%Y-%m-%d"),
            }
            # An HTTP-200 error body raises: read as "no bars" it left a hole of up to 8 days in the history.
            return fmp_json_call(
                lambda: fmp_http_get(url, params=params, symbol=symbol, endpoint="historical-chart"),
                expect=list, symbol=symbol, endpoint="historical-chart")

        records: list = []
        if windows:
            max_workers = max(1, min(int(_os.environ.get("FMP_FETCH_WORKERS", "8")), len(windows)))
            with ThreadPoolExecutor(max_workers=max_workers) as _ex:
                # run_in_capture_context: identity when capture is off; with a
                # capture context active it re-enters it inside each worker so a
                # tap below this fan-out still records (spec step 2). Safe to
                # reuse concurrently, unlike a shared contextvars.Context.
                for chunk in _ex.map(run_in_capture_context(carry_fail_fast(_fetch_window)), windows):
                    if chunk:
                        records.extend(chunk)

        logger.debug(f"FMP intraday {symbol} {fmp_interval}: {len(windows)} chunked call(s) "
                     f"({max_workers if windows else 0} parallel), {len(records)} raw bars")
        if not records:
            logger.warning(f"No data or invalid format from FMP intraday API for {symbol}")
            return pd.DataFrame(columns=['Date', 'Open', 'High', 'Low', 'Close', 'Volume'])

        # Convert to DataFrame
        df = pd.DataFrame(records)

        # Rename columns to match expected format
        df = df.rename(columns={
            "date": "Date",
            "open": "Open",
            "high": "High",
            "low": "Low",
            "close": "Close",
            "volume": "Volume"
        })
        
        # Select only needed columns
        df = df[['Date', 'Open', 'High', 'Low', 'Close', 'Volume']]
        
        # Convert Date to datetime with UTC timezone
        df['Date'] = pd.to_datetime(df['Date'], utc=True)
        
        # Ensure start_date and end_date are timezone-aware for comparison
        # Convert to pandas Timestamp with UTC timezone if needed
        start_date_tz = pd.Timestamp(start_date).tz_localize('UTC') if pd.Timestamp(start_date).tz is None else pd.Timestamp(start_date).tz_convert('UTC')
        end_date_tz = pd.Timestamp(end_date).tz_localize('UTC') if pd.Timestamp(end_date).tz is None else pd.Timestamp(end_date).tz_convert('UTC')
        
        # Filter by date range (FMP may return more data than requested)
        df = df[(df['Date'] >= start_date_tz) & (df['Date'] <= end_date_tz)]

        # Sort by date (FMP returns newest first) + dedup any chunk-boundary overlap
        df = df.sort_values('Date').drop_duplicates(subset='Date')

        # Reset index
        df = df.reset_index(drop=True)

        return df

    #: FMP delivers daily history split-adjusted as of the fetch, so a cold full fill records a
    #: full-fetch marker (see ``ba2_common.core.split_basis``).
    WRITES_FULL_FETCH_MARKER = True

    #: The daily and the intraday cache of a symbol are fetched at different times and so can sit on
    #: different split bases; ``_intraday_basis_problem`` compares their price levels
    #: (``ba2_providers.ohlcv.cross_interval_basis``), which lets the base class mark / refuse them.
    HAS_CROSS_INTERVAL_CHECK = True

    def _intraday_basis_problem(self, symbol: str, interval: str, provider_name: str, *,
                                frame=None, window=None, daily_frame=None):
        from ba2_providers.ohlcv import cross_interval_basis as cib
        store = cib.store_for(provider_name)
        if frame is not None:
            res = store.check_frame(symbol, interval, frame, daily_frame=daily_frame)
        else:
            lo, hi = window if window is not None else cib.WHOLE_HISTORY
            res = store.check(symbol, interval, lo, hi)
        return res.describe() if res.mismatched else None

    def _split_calendar(self, symbol: str, interval: str):
        """FMP's split calendar for ``symbol`` (daily-or-longer intervals only).

        Endpoint: ``/api/v3/historical-price-full/stock_split/{symbol}`` through the existing
        ``symbol_info.fetch_splits`` (shared rate-limit gate, 1-day live memo) and
        ``parse_splits``. A split with an unknown ratio is dropped (it cannot be checked)."""
        if interval not in self.TIMEFRAME_MAP or self.TIMEFRAME_MAP[interval] != "daily":
            return None   # an interval this provider does not serve daily bars for
        from ba2_common.core.split_basis import CalendarSplit
        from ba2_providers import symbol_info
        events = symbol_info.parse_splits(symbol_info.fetch_splits(self.api_key, symbol))
        return [CalendarSplit(e.date, float(e.ratio)) for e in events if e.ratio]

    def get_provider_name(self) -> str:
        """Get the provider name."""
        return "fmp"
    
    def get_supported_features(self) -> list[str]:
        """Get supported features of this provider."""
        return ["ohlcv", "intraday", "daily"]
    
    def validate_config(self) -> bool:
        """
        Validate provider configuration.
        
        Returns:
            bool: True if configuration is valid
        """
        # FMP API key validated by FMP common module
        return True

