from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest, LimitOrderRequest, StopOrderRequest, StopLimitOrderRequest, ReplaceOrderRequest, TakeProfitRequest, StopLossRequest, OptionLegRequest, GetAssetsRequest
from alpaca.trading.enums import OrderSide, TimeInForce, OrderType, OrderClass, PositionIntent, AssetClass, AssetStatus
from alpaca.trading.models import Asset
from alpaca.common.exceptions import APIError
from typing import Any, Dict, List, Optional, Tuple
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
import re
import time
import threading
import functools

from ...core.alpaca_symbols import WrongShareClassSpelling, from_alpaca_symbol, to_alpaca_symbol
from ...core.fmp_live_price import fetch_fmp_last_prices, FMPPriceError
from ba2_providers.fmp_common import FMPHermeticViolation, redact
from ...logger import logger
from ...core.models import TradingOrder, Position, Transaction
from ...core.pending_cancel import (
    mark_pending_cancel, get_pending_cancel_since, PENDING_CANCEL_SINCE_KEY)
from ...core.types import (
    OrderDirection, OrderStatus, OrderOpenType, OrderType as CoreOrderType, TransactionStatus,
    # Aliased: the module-level `AssetClass` imported above from alpaca.trading.enums is
    # the BROKER's (us_equity/us_option/crypto), a different enum from ours.
    AssetClass as CoreAssetClass,
)
from ...core.interfaces import AccountInterface
from ...core.account_types import (
    AccountSnapshot, CashTransfer, MarginInfo, MarketHours, FractionalPreview,
    CASH_TRANSFER_DEPOSIT, CASH_TRANSFER_WITHDRAWAL, CASH_TRANSFER_DIVIDEND,
    MARGIN_SOURCE_ASSET, MARKET_HOURS_SOURCE_BROKER,
    FRACTIONAL_OUTCOME_WHOLE, FRACTIONAL_OUTCOME_KEPT, FRACTIONAL_OUTCOME_REJECTED,
)
import pytz
from ...core.interfaces.OptionsAccountInterface import OptionsAccountInterface
from ...core.db import get_db, get_instance, update_instance, add_instance, InstanceNotFound
from ba2_common.core.assignment_hold import assigned_stock_entry_data, decide_live_assigned_stock
from ba2_common.core.assignment_liquidation import (
    LIQUIDATION_META_KEY, PENDING_META, pending_meta, sweep_pending_liquidations)
from ba2_common.core.entry_tag import order_entry_tag
from ba2_common.core.protective_legs import forget_owner_cancel
from ba2_common.core.stock_splits import fill_price, price_today
from sqlmodel import Session, select, or_
from .alpaca_cover_protection import (
    CoverProtectionMixin, PROTECTION_SUSPENDED_KEY, is_protection_suspended)

# Namespace of the external_id get_cash_transfers() mints for dividends, whether
# from the broker's own DIV activity id or from the symbol/date fallback. Keeps the
# dividend key space disjoint from the verbatim CSD/CSW broker ids that share the
# same upsert column.
_DIVIDEND_KEY_PREFIX = "DIV:"

# Every datetime Alpaca's trading API publishes is EXCHANGE time. `Clock` arrives
# tz-aware; other endpoints do not -- `Calendar.open` / `.close` arrive NAIVE, built by
# Calendar.__init__ with strptime("%Y-%m-%d %H:%M") (alpaca/trading/models.py:374-388).
_MARKET_TZ = pytz.timezone("America/New_York")

# How far past its stop the price must be before TradeManager._force_close_breached_stops
# treats a still-held position as "stop breached without filling" and closes it at market.
#
# Until APP 2026.09.1261 this was also the OCO stop leg's limit offset (the leg was a
# stop-LIMIT, which rests unfilled once a gap clears stop AND cushion: prod RARE/ENOV
# 2026-09-10, PLTR 2026-11-03). Alpaca stop legs are now PLAIN stops, so the safety net only
# catches what should not happen any more: a legacy stop-limit leg still resting at the
# broker, or a stop that is held/missing. The name is kept because IBKR's protective legs
# (ba2_common.core.protective_legs) pin the same value for their own stop-limit leg.
OCO_STOP_LIMIT_CUSHION = 0.005

# PENDING_CANCEL lifetime. A cancel is a WAIT for the broker's confirmation, and a wait
# that can never end is a deadlock. Measured on dev 2026-09-22: four protective SELL_STOPs
# (orders behind txns 28/29/131/133) sat in PENDING_CANCEL for up to 8 days while the
# broker had them CANCELED all along — they were OCO legs, so refresh_orders' Step 4 put
# them in its "safe set" and never asked about them, and the paginated list had long since
# stopped returning them. _reconcile_pending_cancel_orders now asks by id every refresh, so
# these ages are only reached when the BROKER keeps answering non-terminally (or stops
# recognising the id at all). Past the max, the local PENDING_CANCEL fiction is dropped and
# the broker's own last answer is adopted; see the method for what each case resolves to.
_PENDING_CANCEL_MAX_AGE_HOURS = 24.0
# Below the max but past this, log at WARNING instead of DEBUG. The 2026-08-05 wash-trade
# deadlock went unnoticed for 9 days precisely because a still-waiting order logged at DEBUG.
_PENDING_CANCEL_WARN_AGE_HOURS = 1.0

# Hard ceiling on by-id broker lookups issued by ONE refresh for stuck PENDING_CANCEL
# orders. THIS IS NOT A POLLER, and this constant is what keeps it from becoming one.
#
# The by-id pass runs only inside refresh_orders, only for orders whose LOCAL status is
# PENDING_CANCEL, and only for those the refresh's own order listing did not already
# answer for free. In a healthy account that set is EMPTY and the pass costs zero extra
# API calls; the whole dev database had FOUR such orders at its worst (2026-09-22). So a
# ceiling in the low tens is generous, and anything above it means something is wrong in a
# way that more API calls will not fix. Past the cap the oldest go first and the rest are
# deferred to the next refresh with a WARNING naming the count: a pathological state must
# degrade into "slower to heal", never into hundreds of calls per cycle.
_PENDING_CANCEL_LOOKUP_BUDGET = 20

# --- Orders still active here that the refresh's listing does not return ---------------------------
# Hard ceiling on by-id reads of them in ONE refresh (its own budget, next to the one above; 200 requests
# a minute are shared by everything on the account). Normally nothing is left to read: orders still
# working are answered by ONE listing of the open orders, so only an order that ENDED is read, once.
_UNLISTED_LOOKUP_BUDGET = 20
#: {account id: {order id: time.monotonic() of its last by-id read}}: oldest check first. Module level
#: because TradeManager builds a new account object per refresh. Lost at a restart = start with the oldest.
_UNLISTED_LAST_CHECK: Dict[int, Dict[int, float]] = {}
#: ``TradingOrder.data``: since when the broker answers "no such order" about an order older than
#: ``_ABSENT_RECENT_DAYS`` (a younger one is written CANCELED at once). After ``_ABSENT_MAX_AGE_HOURS``
#: of it the row is written CANCELED too: a row that stays active for ever hides a position with no stop.
_ABSENT_SINCE_KEY = "broker_absent_since"
_ABSENT_RECENT_DAYS = 30.0
_ABSENT_MAX_AGE_HOURS = 24.0
#: Statuses the unlisted-order pass never touches: the broker has said its last word.
_SETTLED_STATUSES = (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REPLACED,
                     OrderStatus.REJECTED)
#: Final for this app, but not the broker's word about the order: asked about once a day, not every refresh.
_ENDED_HERE_STATUSES = (OrderStatus.CLOSED, OrderStatus.STOPPED, OrderStatus.ERROR)
_ENDED_HERE_RECHECK_SECONDS = 24 * 3600.0


def _broker_not_answering(e: Exception) -> bool:
    """An outage, a rate limit or a refused login: the next order would get the same answer. Anything else (an order
    the SDK cannot parse, a refused id) is about ONE order."""
    if isinstance(e, APIError):
        return e.status_code is None or e.status_code in (401, 403, 429) or e.status_code >= 500
    return isinstance(e, OSError)

# --- Stock delivered by an option EXERCISE / ASSIGNMENT (BT/live parity) -------------------------
# ``Transaction.meta_data["origin"]`` of the equity lots the option-activity reconciler books.
# NOT ``csp_assignment``: that origin marks wheel stock (``has_assigned_shares``, the called-away
# preference), and neither of these lots is wheel stock.
#: Shares an Alpaca auto-exercise (OPEXC) delivered: +100/contract for a long CALL, -100/contract
#: (a SHORT lot) for a long PUT. The backtest never exercises a long (it cash-settles an ITM long
#: at intrinsic), so this stock is ALWAYS liquidated -- no hold policy applies.
TXN_ORIGIN_OPTION_EXERCISE = "option_exercise"
#: SHORT stock an assigned short CALL delivered when no held long absorbed it (a naked call, or
#: the residual of a butterfly/ratio). Held or liquidated by the SAME policy as a CSP's stock.
TXN_ORIGIN_CALL_ASSIGNMENT = "call_assignment"
#: ``meta_data[LIQUIDATION_META_KEY]`` value of a to-be-liquidated lot whose option structure
#: still has a leg of the SAME expiry unsettled in the ledger. Its sibling's activity may yet net
#: the shares away (a fully-ITM vertical's other half arriving on a later refresh), so the lot is
#: released to the sweep (-> ``PENDING_META``) only once those legs settle, or after
#: ``_AWAITING_LEGS_MAX_DAYS`` (ERROR) so a sibling the ledger never settles cannot strand it.
LIQUIDATION_AWAITING_LEGS = "awaiting_legs"
_AWAITING_LEGS_MAX_DAYS = 3
_AWAITING_EXPIRY_KEY = "liquidation_awaits_expiry"
#: ``meta_data`` key naming the option transaction (structure) whose settlement delivered the lot;
#: deliveries from one structure net against each other first (``_open_equity_lots``).
_SOURCE_OPTION_TXN_KEY = "source_option_transaction_id"


def _to_market_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Normalise a broker datetime to tz-aware UTC.

    A NAIVE value is read as EASTERN -- not as UTC, and not as this machine's local
    time. pytz's localize() (never `replace(tzinfo=...)`) is what picks EST vs EDT
    correctly; `replace` would attach pytz's LMT offset and be 56 minutes out. This is
    why this adapter keeps pytz rather than moving to the packages' `NY_TZ` ZoneInfo.

    Idempotent on an already-aware value, and this is the tz-awareness boundary
    contract 1.13 requires: `MarketHours.__post_init__` raises ValueError on any naive
    datetime, so nothing may reach it unnormalised.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return _MARKET_TZ.localize(value).astimezone(pytz.utc)
    return value.astimezone(pytz.utc)


def plan_fractional_submission(symbol: str, quantity: float, order_type_value: str,
                               use_complex_order: bool = False,
                               fractionable: Optional[bool] = None) -> FractionalPreview:
    """Preview broker constraints without changing the caller's share quantity.

    Alpaca supports fractional market, limit, stop and stop-limit orders with DAY
    duration: https://docs.alpaca.markets/us/docs/fractional-trading.
    OCO/BRACKET/OTO eligibility is a separate broker restriction, not permission to
    floor the quantity. The exact request is submitted, and any broker rejection is
    recorded as an error by the normal submission path. Never silently under-cover a
    stop, cancel a sub-share exit, or leave a fractional close remainder behind.

    Shared by submission and the allocation preview. Unknown symbol eligibility
    remains unknown; the broker makes the final acceptance decision.
    """
    qty = float(quantity)
    if not math.isfinite(qty) or qty <= 0:
        raise ValueError(f"Invalid share quantity for {symbol}: {quantity!r}")
    if qty.is_integer():
        return FractionalPreview(symbol=symbol, requested_quantity=qty,
                                 submit_quantity=qty, outcome=FRACTIONAL_OUTCOME_WHOLE,
                                 fractionable=fractionable)

    if use_complex_order or order_type_value == CoreOrderType.OCO.value.lower():
        constraint = "Alpaca restricts fractional complex orders (OCO/BRACKET/OTO)"
        return FractionalPreview(
            symbol=symbol, requested_quantity=qty, submit_quantity=qty,
            outcome=FRACTIONAL_OUTCOME_REJECTED, requires_day_tif=True,
            fractionable=fractionable, constraint=constraint,
            reason=f"{constraint}; preserving qty {qty}, never substituting a smaller order")

    if fractionable is False:
        constraint = f"Alpaca does not make {symbol} fractionable"
        return FractionalPreview(
            symbol=symbol, requested_quantity=qty, submit_quantity=qty,
            outcome=FRACTIONAL_OUTCOME_REJECTED, requires_day_tif=True,
            fractionable=False, constraint=constraint,
            reason=(f"{constraint}; a fractional qty {qty} would be refused by the broker "
                    f"— size this symbol in whole shares"))

    if fractionable is True:
        reason = f"fractional qty {qty} is preserved on a DAY {order_type_value} order"
    else:
        reason = (f"fractional qty {qty} is preserved on a DAY {order_type_value} order "
                  f"(Alpaca's fractionable flag for {symbol} is unknown)")
    return FractionalPreview(
        symbol=symbol, requested_quantity=qty, submit_quantity=qty,
        outcome=FRACTIONAL_OUTCOME_KEPT, requires_day_tif=True,
        fractionable=fractionable, reason=reason)


# ======================================================================
# Raw option snapshots (BT/live option parity B3)
# ======================================================================
# WHY RAW. alpaca-py's ``OptionsSnapshot`` model (0.43.4, and 0.44.0) keeps only
# latest_quote / latest_trade / implied_volatility / greeks and DROPS ``dailyBar`` and
# ``prevDailyBar`` although the REST response carries them -- and those two bars are the only
# place a snapshot says how much a contract TRADED. Without them the live chain had no volume,
# so the grid's ``option_min_volume`` gate refused every live chain
# (``OptionLiquidityDataUnavailable``) and a grid option strategy deployed live never traded.
# The account therefore reads the ``raw_data=True`` client and parses the documented REST shape:
#   {latestQuote:{t,ax,ap,as,bx,bp,bs,c}, latestTrade:{t,x,p,s,c}, minuteBar, dailyBar,
#    prevDailyBar (option_bar: t,o,h,l,c,v,n,vw -- all required),
#    greeks:{delta,gamma,rho,theta,vega}, impliedVolatility}

def _parse_alpaca_timestamp(value: Any, where: str) -> datetime:
    """An Alpaca RFC-3339 timestamp as an AWARE datetime (nanoseconds truncated to micros).
    A value without a zone is refused: which day it belongs to would be a guess."""
    if not isinstance(value, str):
        raise ValueError(f"Alpaca option snapshot {where}.t is not a timestamp string: {value!r}")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"Alpaca option snapshot {where}.t has no timezone: {value!r}")
    return parsed


def _parse_alpaca_option_bar(bar: Any, where: str) -> Tuple[Any, Any]:
    """``(New York date, volume)`` of a present daily bar; a bar without ``t`` or ``v`` is a
    parse bug (Alpaca's option_bar requires both) and raises.

    Alpaca stamps a daily bar at New York MIDNIGHT (04:00Z under EDT, 05:00Z under EST), so the
    bar's session is its America/New_York calendar date -- never its UTC date."""
    from ba2_common.core.market_calendar import NY_TZ

    if not isinstance(bar, dict):
        raise ValueError(f"Alpaca option snapshot {where} is not an object: {bar!r}")
    for key in ("t", "v"):
        if bar.get(key) is None:
            raise ValueError(f"Alpaca option snapshot {where} has no '{key}': {bar!r}")
    return (_parse_alpaca_timestamp(bar["t"], where).astimezone(NY_TZ).date(), bar["v"])


def parse_alpaca_option_bars(raw: Dict[str, Any]) -> List[Tuple[Any, Any]]:
    """``[(ny_date, volume)]`` from a raw snapshot's ``dailyBar`` and ``prevDailyBar``,
    whichever are present. Raises ValueError on a present bar without ``t``/``v`` (an empty
    ``{}`` bar included) or a timestamp without a zone. Split out so the QUOTE path can
    degrade only the volume when the bars are malformed (``get_option_quote``)."""
    if not isinstance(raw, dict):
        raise ValueError(f"Alpaca option snapshot is not an object: {raw!r}")
    return [_parse_alpaca_option_bar(raw[key], key)
            for key in ("dailyBar", "prevDailyBar") if raw.get(key) is not None]


def parse_alpaca_option_quote_fields(raw: Dict[str, Any]) -> Dict[str, Any]:
    """The quote / trade / greeks fields of a raw snapshot (everything but the bars).

    Each is ``None`` when Alpaca did not send it -- a missing field stays MISSING. Raises
    ValueError on a snapshot that is not an object or a quote/trade timestamp without a zone.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"Alpaca option snapshot is not an object: {raw!r}")
    quote = raw.get("latestQuote") or {}
    trade = raw.get("latestTrade") or {}
    greeks = raw.get("greeks") or {}
    return {
        "bid": quote.get("bp"),
        "ask": quote.get("ap"),
        "bid_size": quote.get("bs"),
        "ask_size": quote.get("as"),
        "quote_time": (_parse_alpaca_timestamp(quote["t"], "latestQuote")
                       if quote.get("t") is not None else None),
        "last": trade.get("p"),
        "last_time": (_parse_alpaca_timestamp(trade["t"], "latestTrade")
                      if trade.get("t") is not None else None),
        "iv": raw.get("impliedVolatility"),
        "delta": greeks.get("delta"),
        "gamma": greeks.get("gamma"),
        "theta": greeks.get("theta"),
        "vega": greeks.get("vega"),
        "rho": greeks.get("rho"),
    }


def parse_alpaca_option_snapshot(raw: Dict[str, Any]) -> Dict[str, Any]:
    """One raw Alpaca option snapshot -> the flat fields the live chain uses.

    Returns ``bid, ask, bid_size, ask_size, quote_time, last, last_time, iv, delta, gamma,
    theta, vega, rho`` (each ``None`` when Alpaca did not send it -- a missing field stays
    MISSING, the liquidity checks report it) and ``bars``: ``[(ny_date, volume)]`` from
    ``dailyBar`` and ``prevDailyBar``, whichever are present. The volume is left as sent;
    ``option_session.session_volume`` validates the one bar a decision may read. ``minuteBar``
    and unknown keys are ignored.

    Raises ValueError on a snapshot that is not an object (e.g. ``None``), a present bar
    without ``t``/``v`` (an empty ``{}`` bar included) or a timestamp without a zone.
    """
    fields = parse_alpaca_option_quote_fields(raw)
    fields["bars"] = parse_alpaca_option_bars(raw)
    return fields


def alpaca_api_retry(func):
    """
    Decorator to retry Alpaca API calls with exponential backoff on rate limit errors.
    
    Retries on "too many requests" errors with delays: 1s, 3s, 10s, then fails.
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        delays = [1.0, 3.0, 10.0]  # Exponential backoff: 1s, 3s, 10s
        last_exception = None
        
        for attempt in range(len(delays) + 1):  # 4 total attempts (initial + 3 retries)
            try:
                return func(*args, **kwargs)
            except APIError as e:
                last_exception = e
                error_message = str(e).lower()
                
                # Check if this is a rate limit error
                if "too many requests" in error_message or "429" in error_message:
                    if attempt < len(delays):  # Still have retries left
                        delay = delays[attempt]
                        logger.warning(f"Alpaca API rate limit hit in {func.__name__}, retrying in {delay}s (attempt {attempt + 1}/{len(delays) + 1})")
                        time.sleep(delay)
                        continue
                    else:
                        logger.error(f"Alpaca API rate limit exceeded after {len(delays) + 1} attempts in {func.__name__}")
                        raise
                else:
                    # Not a rate limit error, don't retry
                    raise
            except Exception as e:
                # Non-API errors, don't retry
                raise
        
        # This should never be reached, but just in case
        raise last_exception
    
    return wrapper



class AlpacaAccount(CoverProtectionMixin, AccountInterface, OptionsAccountInterface):
    """
    A class that implements the AccountInterface for interacting with Alpaca trading accounts.
    This class provides methods for managing orders, positions, and account information through
    the Alpaca trading API.

    Also implements OptionsAccountInterface (option chain/quote/ATM-IV market data;
    positions / order submission / close / IV-rank land in later tasks).
    """

    #: Where this account's option greeks come from (OptionsAccountInterface; recorded on
    #: every leg of an option entry_record): Alpaca's own snapshot greeks.
    OPTION_GREEKS_SOURCE = "broker"

    # Lifetime of one _margin_info_cache entry. A CLASS attribute so that a bare
    # instance built with object.__new__ (the test idiom) still has it.
    _MARGIN_INFO_CACHE_TTL = 24 * 60 * 60

    # Lifetime of one _asset_cache entry. Deliberately the SAME as the margin TTL:
    # the margin entry is a pure derivation of the Asset, so two different lifetimes
    # would let a "fresh" derived entry outlive the facts it was derived from.
    _ASSET_CACHE_TTL = 24 * 60 * 60

    # Cache misses at or above which one bulk /assets call beats N per-symbol calls.
    # get_all_assets returns the whole active US-equity universe (~11k rows), so it is
    # the wrong tool for three symbols and the only tool for two thousand. 20 is an
    # engineering judgement, not a measurement: at Alpaca's 200 req/min trading-API
    # limit, 20 sequential lookups is about where one large response stops costing
    # more than N round trips.
    _BULK_ASSET_FETCH_THRESHOLD = 20

    # Lifetime of the _account_snapshot_cache. Deliberately FIVE SECONDS, not the
    # margin cache's 24 hours: that one holds STATIC ASSET FACTS, this one holds
    # MONEY (equity, buying power, cash), and a stale equity used for a risk check
    # is its own bug.
    #
    # 5.0 because it is the SAME NUMBER as _BALANCE_CACHE_TTL and the same
    # underlying endpoint (client.get_account()) publishing the same fields. Two
    # different staleness windows over one source would let get_balance() and
    # get_account_snapshot().equity disagree in the same pass for no reason.
    #
    # It is short enough to stay honest -- the position-size cap is a PERCENTAGE of
    # equity (typically 5-20%), and intraday equity cannot move enough in 5 s to
    # flip such a comparison -- and long enough to collapse the real burst, which is
    # an allocation / rebalance pass validating and submitting a whole basket
    # back-to-back inside one second. The events that DO move buying power
    # discontinuously are OUR OWN submissions, and those are handled by explicit
    # invalidation (invalidate_balance_cache), not by waiting out a TTL.
    _ACCOUNT_SNAPSHOT_CACHE_TTL = 5.0

    def __init__(self, id: int):
        """
        Initialize the AlpacaAccount with API credentials.
        Establishes connection with Alpaca trading API using credentials from config.

        Args:
            id (int): The unique identifier for the account.
        
        Raises:
            Exception: If initialization of Alpaca TradingClient fails.
        """
        super().__init__(id)

        # Initialize client as None first
        self.client = None
        self._authentication_error = None

        # RAW Asset facts, {symbol: (fetched_at, Asset)} -- the single fetch behind BOTH
        # get_symbol_margin_info() and get_fractionability(), so the two consumers of
        # `Asset.fractionable` can never disagree about a symbol.
        #
        # A cold basket of ~2,500 symbols is served by ONE get_all_assets() call
        # (alpaca/trading/client.py:376) rather than 2,500 get_asset() calls, which at
        # Alpaca's 200 req/min trading-API limit is ~12 minutes inside a page load.
        # Small baskets stay on the per-symbol endpoint -- see _BULK_ASSET_FETCH_THRESHOLD.
        self._asset_cache: Dict[str, Tuple[float, Asset]] = {}

        # Per-symbol margin metadata cache, {symbol: (fetched_at, MarginInfo)} -- the
        # DERIVED view, kept separately because a precheck-sourced entry
        # (MARGIN_SOURCE_PRECHECK) has no Asset behind it at all.
        #
        # The entries EXPIRE after _MARGIN_INFO_CACHE_TTL. The ASSET facts do not change
        # intraday, but get_account_instance_from_id() hands out the same account object
        # for the whole PROCESS lifetime, and on a server up for weeks Alpaca does revoke
        # marginability / fractionability on individual names -- a frozen marginable=True
        # understates bp_cost. clear_margin_info_cache() drops them on demand for an
        # explicit user Refresh. bp_factor is re-derived on every hit (the multiplier
        # moves between 1/2/4 far more often than the asset facts do).
        self._margin_info_cache: Dict[str, Tuple[float, MarginInfo]] = {}

        # Account-level snapshot cache, (fetched_at, AccountSnapshot) or None.
        #
        # get_account_snapshot() costs TWO REST round trips on Alpaca -- get_account()
        # for the money plus get_account_configurations() for the fractional flag --
        # and it is on the LIVE order path: _validate_position_size_limits reads
        # equity through it on every market-order validation, so a basket paid for
        # two calls per order. See _ACCOUNT_SNAPSHOT_CACHE_TTL for why the window is
        # 5 s and not the margin cache's 24 h. Cleared explicitly by
        # clear_account_snapshot_cache(), and by invalidate_balance_cache() because a
        # submitted order changes the buying power this snapshot carries.
        self._account_snapshot_cache: Optional[Tuple[float, AccountSnapshot]] = None

        # Balance cache (5s TTL; serves stale value on fetch failure)
        self._balance_cache: Optional[float] = None
        self._balance_cache_time: float = 0.0
        self._balance_cache_lock = threading.Lock()
        self._BALANCE_CACHE_TTL = 5.0

        try:
            # Check if we have the required settings
            required_settings = ["api_key", "api_secret", "paper_account"]
            missing_settings = [key for key in required_settings if key not in self.settings or self.settings[key] is None]
            
            if missing_settings:
                error_msg = f"Missing required settings: {', '.join(missing_settings)}"
                self._authentication_error = error_msg
                logger.error(f"AlpacaAccount {id}: {error_msg}")
                raise ValueError(error_msg)
         
            self.client = TradingClient(
                api_key=self.settings["api_key"],
                secret_key=self.settings["api_secret"],
                paper=self.settings["paper_account"], # True if "paper" in APCA_API_BASE_URL else False
            )
            logger.info(f"Alpaca TradingClient initialized for account {id}.")
        except Exception as e:
            self._authentication_error = str(e)
            logger.error(f"Failed to initialize Alpaca TradingClient for account {id}: {e}", exc_info=True)
            raise
    
    def _check_authentication(self) -> bool:
        """
        Check if the account is properly authenticated.
        
        Returns:
            bool: True if authenticated, False otherwise
        """
        if self.client is None:
            logger.error(f"AlpacaAccount {self.id}: Not authenticated - {self._authentication_error}")
            return False
        return True
        
    def get_settings_definitions() -> Dict[str, Any]:
        """
        Return the settings definitions required for AlpacaAccount.

        Returns:
            dict: Dictionary with setting names and their types.
        """
        return {
            "api_key": {"type": 'str', "required": True, "secret": True, "description": "Alpaca API Key ID"},
            "api_secret": {"type": 'str', "required": True, "secret": True, "description": "Alpaca API Secret Key"},
            "paper_account": {"type": 'bool', "required": True, "description": "Is this a paper trading account?"},
            "data_feed": {
                "type": "str",
                "required": False,
                "default": "fmp",
                "description": "Live stock price source",
                "valid_values": ["fmp", "delayed_sip", "sip", "iex", "otc"],
                "tooltip": "fmp = real-time FMP quote (last price; needs the FMP API key; never falls back to Alpaca; no bid/ask). delayed_sip = 15 min late (free Alpaca tier). iex = real-time IEX-only prints, free. sip = real-time consolidated, paid. otc = OTC data.",
            },
            "options_feed": {"type": "str", "required": False, "default": "indicative",
                             "valid_values": ["indicative", "opra"],
                             "description": "Options market data feed (indicative = free fallback; opra requires subscription)"},
        }
    
    @staticmethod
    def _round_price(price: float, symbol: str = None) -> float:
        """
        Round price to comply with Alpaca's pricing requirements.
        
        Alpaca pricing rules:
        - Stocks >= $1: Round to 2 decimal places (penny increments only)
        - Stocks < $1: Round to 4 decimal places (sub-penny allowed)
        
        Args:
            price: The price to round
            symbol: Optional symbol for logging
            
        Returns:
            float: Rounded price
        """
        if price is None:
            logger.warning(f"_round_price_for_alpaca received None price" + (f" for {symbol}" if symbol else ""))
            return None
        
        # For stocks >= $1, round to 2 decimal places (penny increments)
        # For stocks < $1, round to 4 decimal places (sub-penny allowed)
        if price >= 1.0:
            rounded = round(price, 2)
        else:
            rounded = round(price, 4)
        
        if rounded != price:
            logger.debug(f"Rounded price from {price} to {rounded}" + (f" for {symbol}" if symbol else ""))
        
        return rounded
    
    @staticmethod
    def _generate_tpsl_comment(order_type: str, account_id: int, transaction_id: int, parent_order_id: int) -> str:
        """
        Generate unique timestamp-based comment for TP/SL orders.
        
        Format: timestamp-TYPE-[ACC:XX/TR:YY/PORD:ZZZ]
        where TYPE can be TP, SL, or TPSL
        
        Args:
            order_type: "TP", "SL", or "TPSL"
            account_id: Account ID
            transaction_id: Transaction ID
            parent_order_id: Parent order ID (entry order)
            
        Returns:
            str: Formatted comment string
        """
        from ba2_common.core.TransactionHelper import TransactionHelper
        return TransactionHelper.tpsl_comment(order_type, account_id, transaction_id, parent_order_id)

    def _generate_replacement_tpsl_comment(self, kind: str, replaced: TradingOrder) -> str:
        """The TP/SL mark for a price replacement's NEW row, tracing the row it replaces."""
        return self._generate_tpsl_comment(
            kind, replaced.account_id, replaced.transaction_id, replaced.depends_on_order,
        ) + f" (replaces order {replaced.id})"

    @staticmethod
    def _sanitize_enum_field(value, enum_class, field_name, nullable=True, default_value=None):
        """
        Sanitize enum values from Alpaca API with proper logging and error handling.

        Args:
            value: The value to sanitize
            enum_class: The enum class to validate against
            field_name: Name of the field for logging
            nullable: Whether the field can be None
            default_value: Default value if sanitization fails (only for non-nullable fields)

        Returns:
            Sanitized enum value or None/default_value

        Raises:
            ValueError: If field is not nullable and sanitization fails
        """
        if value is None:
            if nullable:
                return None
            elif default_value is not None:
                return default_value
            else:
                raise ValueError(f"Required enum field '{field_name}' cannot be None")

        # Handle Alpaca enum objects - extract the .value attribute
        if hasattr(value, 'value'):
            str_value = str(value.value).lower()
        else:
            # Convert value to string for comparison
            str_value = str(value).lower()

        # Try to find matching enum value (case-insensitive)
        for enum_item in enum_class:
            if enum_item.value.lower() == str_value:
                return enum_item

        # Special handling for OrderStatus
        if enum_class == OrderStatus:
            if str_value in ['unknown', 'invalid', '']:
                return OrderStatus.UNKNOWN
            else:
                logger.warning(f"Unknown Alpaca order status '{value}' for field '{field_name}', setting to UNKNOWN")
                return OrderStatus.UNKNOWN

        # For other enums, log warning and handle based on nullability
        if nullable:
            logger.warning(f"Unknown value '{value}' for enum field '{field_name}', setting to None")
            return None
        elif default_value is not None:
            logger.warning(f"Unknown value '{value}' for required enum field '{field_name}', using default value")
            return default_value
        else:
            raise ValueError(f"Unknown value '{value}' for required enum field '{field_name}' and no default provided")

    def _leg_is_settled(self, leg_order: TradingOrder, raw_legs) -> bool:
        """True when a leg row is final AND the listing's nested copy of the leg says the same.

        Such a leg needs no by-id read. They were 9 of 10 reads of a refresh (prod 2026-12-22: 132 reads, 12.5 s, every
        5 minutes, for legs of OCOs that ended weeks ago)."""
        if leg_order.status not in _SETTLED_STATUSES:
            return False
        for leg in raw_legs or []:
            if str(getattr(leg, 'id', None)) == leg_order.broker_order_id:
                status = self._sanitize_enum_field(getattr(leg, 'status', None), OrderStatus, 'status', nullable=True)
                filled = self._safe_float(getattr(leg, 'filled_qty', None))
                if leg_order.open_price is None and self._safe_float(getattr(leg, 'filled_avg_price', None)):
                    return False                        # it traded and the row does not know at what price
                return status == leg_order.status and (filled or 0.0) == float(leg_order.filled_qty or 0.0)
        return False

    def _update_existing_oco_legs(self, parent_order: TradingOrder, raw_legs=None) -> int:
        """
        Update status and other fields of existing OCO leg orders in the database.

        CRITICAL FIX: OCO leg orders are NOT returned by Alpaca's get_orders() API as separate items.
        They are only returned as metadata on the parent OCO order. However, they exist in our database
        as separate TradingOrder records. During refresh_orders(), we must explicitly update these legs
        because they won't be processed by the main loop.

        This method:
        1. Finds all leg orders linked to this parent OCO order in the database
        2. For each leg, fetches its current status from Alpaca (via get_order API)
        3. Updates the database record if the status or filled_qty changed

        Args:
            parent_order: The parent OCO TradingOrder record
            raw_legs: the legs nested in the listing's copy of the parent, when there is one; a leg that is final
                both there and here is not read again (``_leg_is_settled``)

        Returns:
            int: Number of leg orders updated
        """
        try:
            from sqlmodel import Session, select
            
            updated_count = 0
            
            # Find all leg orders linked to this parent OCO
            with Session(get_db().bind) as session:
                leg_orders = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.parent_order_id == parent_order.id,
                        TradingOrder.account_id == self.id
                    )
                ).all()
            
            if not leg_orders:
                logger.debug(f"Parent OCO order {parent_order.id} has no linked leg orders in database")
                return 0
            
            #logger.debug(f"Found {len(leg_orders)} leg orders to update for parent OCO {parent_order.id}")
            
            for leg_order in leg_orders:
                if not leg_order.broker_order_id:
                    logger.warning(f"Leg order {leg_order.id} has no broker_order_id, cannot fetch from Alpaca")
                    continue
                if self._leg_is_settled(leg_order, raw_legs):
                    continue
                
                try:
                    # Fetch the current status of this leg from Alpaca
                    alpaca_leg_order = self.get_order(leg_order.broker_order_id)
                    if not alpaca_leg_order:
                        logger.warning(f"Could not fetch OCO leg order {leg_order.broker_order_id} (order {leg_order.id}) from Alpaca")
                        continue
                    
                    # Check if any fields have changed
                    has_changes = False
                    
                    # Check status
                    if leg_order.status != alpaca_leg_order.status:
                        logger.debug(f"OCO leg order {leg_order.id} status changed: {leg_order.status} -> {alpaca_leg_order.status}")
                        leg_order.status = alpaca_leg_order.status
                        has_changes = True
                    
                    # Check filled_qty
                    if (leg_order.filled_qty is None or 
                        float(leg_order.filled_qty) != float(alpaca_leg_order.filled_qty)):
                        logger.debug(f"OCO leg order {leg_order.id} filled_qty changed: {leg_order.filled_qty} -> {alpaca_leg_order.filled_qty}")
                        leg_order.filled_qty = alpaca_leg_order.filled_qty
                        has_changes = True
                    
                    # Check open_price
                    if (leg_order.open_price is None and alpaca_leg_order.open_price is not None) or \
                       (leg_order.open_price is not None and 
                        (alpaca_leg_order.open_price is None or 
                         float(leg_order.open_price) != float(alpaca_leg_order.open_price))):
                        logger.debug(f"OCO leg order {leg_order.id} open_price changed: {leg_order.open_price} -> {alpaca_leg_order.open_price}")
                        leg_order.open_price = alpaca_leg_order.open_price
                        has_changes = True
                    
                    # Persist changes if any
                    if has_changes:
                        update_instance(leg_order)
                        updated_count += 1
                        logger.info(f"Updated OCO leg order {leg_order.id}: status={leg_order.status}, filled_qty={leg_order.filled_qty}")
                    
                except Exception as e:
                    logger.error(f"Error updating OCO leg order {leg_order.id}: {e}", exc_info=True)
                    continue
            
            return updated_count
            
        except Exception as e:
            logger.error(f"Error in _update_existing_oco_legs for parent order {parent_order.id}: {e}", exc_info=True)
            return 0
    
    def _insert_oco_legs_from_broker_ids(self, parent_order: TradingOrder, legs_broker_ids: list[str]) -> int:
        """
        Insert OCO leg orders by fetching them from Alpaca using their broker IDs.
        
        Used during account refresh when we have the leg broker IDs but not the full leg objects.
        Fetches each leg from Alpaca and creates database records linked to the parent OCO order.
        
        Args:
            parent_order: The parent OCO TradingOrder record
            legs_broker_ids: List of broker order IDs for the OCO legs (from Alpaca submit response)
            
        Returns:
            int: Number of leg orders successfully inserted
        """
        if not legs_broker_ids:
            return 0
        
        inserted_count = 0
        
        for leg_broker_id in legs_broker_ids:
            try:
                # Check if leg already exists in database to prevent duplicates
                with Session(get_db().bind) as session:
                    existing_leg = session.exec(
                        select(TradingOrder).where(
                            TradingOrder.broker_order_id == leg_broker_id,
                            TradingOrder.account_id == self.id
                        )
                    ).first()
                
                if existing_leg:
                    #logger.debug(f"OCO leg {leg_broker_id} already exists in database as order {existing_leg.id}, skipping insertion")
                    continue
                
                # Fetch the leg order from Alpaca
                alpaca_leg_order = self.get_order(leg_broker_id)
                if not alpaca_leg_order:
                    logger.warning(f"Could not fetch OCO leg order {leg_broker_id} from Alpaca")
                    continue
                
                # Determine leg type from the leg order's properties
                is_tp_leg = alpaca_leg_order.order_type in [CoreOrderType.BUY_LIMIT, CoreOrderType.SELL_LIMIT] and alpaca_leg_order.limit_price and not alpaca_leg_order.stop_price
                is_sl_leg = alpaca_leg_order.stop_price
                
                leg_type_label = "TP" if is_tp_leg else ("SL" if is_sl_leg else "LEG")
                
                # Create leg order record with proper linkage to parent OCO order
                leg_order = TradingOrder(
                    account_id=self.id,
                    symbol=parent_order.symbol,
                    quantity=parent_order.quantity,
                    side=alpaca_leg_order.side,
                    order_type=alpaca_leg_order.order_type,
                    broker_order_id=leg_broker_id,
                    limit_price=alpaca_leg_order.limit_price,
                    stop_price=alpaca_leg_order.stop_price,
                    good_for=alpaca_leg_order.good_for,
                    status=alpaca_leg_order.status,
                    filled_qty=alpaca_leg_order.filled_qty,
                    open_price=alpaca_leg_order.open_price,
                    comment=f"{int(datetime.now(timezone.utc).timestamp())}-OCO-{leg_type_label}-[PARENT:{parent_order.id}/BROKER:{parent_order.broker_order_id}]",
                    transaction_id=parent_order.transaction_id,
                    parent_order_id=parent_order.id,  # Link to parent OCO order
                    created_at=alpaca_leg_order.created_at
                )
                
                # Insert into database
                leg_order_id = add_instance(leg_order)
                logger.info(f"Inserted OCO {leg_type_label} leg order {leg_order_id} from broker_id {leg_broker_id}")
                inserted_count += 1
                
            except Exception as e:
                logger.error(f"Error inserting OCO leg {leg_broker_id}: {e}", exc_info=True)
                continue
        
        return inserted_count
    
    def _insert_oco_order_legs(self, alpaca_oco_order, parent_order: TradingOrder, transaction_id: int | None) -> None:
        """
        Extract and insert OCO order legs (TP/SL orders) from Alpaca response into database.
        
        When an OCO order is submitted to Alpaca, the response includes leg orders for TP and SL.
        Per Alpaca API docs: https://docs.alpaca.markets/reference/postorder
        The response includes a 'legs' array where each leg is an order object with:
        - id: broker order ID for the leg
        - side: OrderSide (SELL for take-profit/stop-loss on long entry)
        - type: order type (limit, stop, etc.)
        - limit_price: limit price (for take-profit or stop-loss limit)
        - stop_price: stop price (for stop-loss)
        - status: order status
        - filled_qty: quantity filled
        - filled_avg_price: average fill price
        
        Args:
            alpaca_oco_order: Alpaca order response object (order_class=OCO with legs array)
            parent_order: The parent OCO TradingOrder record
            transaction_id: Transaction ID to link the leg orders to
        """
        try:
            # Check if this is an OCO order with legs array
            if not hasattr(alpaca_oco_order, 'legs'):
                logger.debug(f"OCO order {alpaca_oco_order.id} has no legs attribute")
                return
            
            legs = getattr(alpaca_oco_order, 'legs', None)
            if not legs:
                logger.debug(f"OCO order {alpaca_oco_order.id} legs list is empty")
                return
            
            logger.info(f"Processing {len(legs)} OCO order legs for parent order {parent_order.id} (broker_order_id={alpaca_oco_order.id})")
            
            for leg_index, leg in enumerate(legs):
                try:
                    # Extract leg information from Alpaca response
                    # Each leg is an Order object from alpaca-py library
                    leg_broker_id = str(leg.id) if hasattr(leg, 'id') and leg.id else None
                    
                    if not leg_broker_id:
                        logger.warning(f"OCO leg {leg_index} missing broker ID, skipping")
                        continue
                    
                    # Extract core leg attributes from Alpaca response
                    # Alpaca returns OrderSide enum (lowercase 'buy'/'sell'), convert to OrderDirection enum
                    leg_side_raw = leg.side if hasattr(leg, 'side') else None
                    if leg_side_raw:
                        leg_side_str = str(leg_side_raw).lower()
                        leg_side = OrderDirection.BUY if 'buy' in leg_side_str else OrderDirection.SELL
                    else:
                        leg_side = None
                    
                    leg_status = leg.status if hasattr(leg, 'status') else OrderStatus.UNKNOWN
                    leg_filled_qty = leg.filled_qty if hasattr(leg, 'filled_qty') else None
                    leg_filled_avg_price = leg.filled_avg_price if hasattr(leg, 'filled_avg_price') else None
                    leg_time_in_force = leg.time_in_force if hasattr(leg, 'time_in_force') else None
                    
                    # Extract price information based on leg type
                    # Take-profit leg: has limit_price (SELL at this price), no stop_price
                    # Stop-loss leg: has stop_price and optional limit_price (SELL at limit if stopped)
                    leg_limit_price = leg.limit_price if hasattr(leg, 'limit_price') else None
                    leg_stop_price = leg.stop_price if hasattr(leg, 'stop_price') else None
                    
                    # Determine leg type label for identification in comment
                    if leg_limit_price and not leg_stop_price:
                        leg_type_label = "TP"  # Take profit leg (limit order only)
                        # TP legs are SELL_LIMIT for short/SELL positions, BUY_LIMIT for long/BUY
                        leg_order_type = CoreOrderType.SELL_LIMIT if leg_side == OrderDirection.SELL else CoreOrderType.BUY_LIMIT
                    elif leg_stop_price:
                        leg_type_label = "SL"  # Stop loss leg
                        # SL legs are SELL_STOP_LIMIT for short/SELL, BUY_STOP_LIMIT for long/BUY
                        if leg_limit_price:
                            leg_order_type = CoreOrderType.SELL_STOP_LIMIT if leg_side == OrderDirection.SELL else CoreOrderType.BUY_STOP_LIMIT
                        else:
                            leg_order_type = CoreOrderType.SELL_STOP if leg_side == OrderDirection.SELL else CoreOrderType.BUY_STOP
                    else:
                        leg_type_label = "LEG"
                        leg_order_type = CoreOrderType.SELL_LIMIT  # Default to sell limit
                    
                    logger.debug(f"Processing OCO {leg_type_label} leg: id={leg_broker_id}, "
                               f"limit_price={leg_limit_price}, stop_price={leg_stop_price}, "
                               f"status={leg_status}, filled_qty={leg_filled_qty}")
                    
                    # Create leg order record
                    leg_order = TradingOrder(
                        account_id=self.id,
                        symbol=parent_order.symbol,
                        quantity=parent_order.quantity,
                        side=leg_side,
                        order_type=leg_order_type,
                        broker_order_id=leg_broker_id,
                        limit_price=leg_limit_price,
                        stop_price=leg_stop_price,
                        good_for=leg_time_in_force,
                        status=leg_status,
                        filled_qty=leg_filled_qty,
                        open_price=leg_filled_avg_price,  # Average fill price
                        comment=f"{int(datetime.now(timezone.utc).timestamp())}-OCO-{leg_type_label}-[PARENT:{parent_order.id}/BROKER:{alpaca_oco_order.id}]",
                        transaction_id=transaction_id,
                        parent_order_id=parent_order.id,  # Link to parent OCO order
                        created_at=datetime.now(timezone.utc)
                    )
                    
                    # Insert into database
                    leg_order_id = add_instance(leg_order)
                    logger.info(f"Created OCO {leg_type_label} leg order {leg_order_id}: "
                              f"broker_id={leg_broker_id}, status={leg_status}, "
                              f"limit=${leg_limit_price}, stop=${leg_stop_price}, "
                              f"filled_qty={leg_filled_qty}")
                    
                except Exception as leg_error:
                    logger.error(f"Error processing OCO leg {leg_index}: {leg_error}", exc_info=True)
                    continue
            
        except Exception as e:
            logger.error(f"Error inserting OCO order legs for order {parent_order.id}: {e}", exc_info=True)

    def _reconcile_option_leg_fills(self, parent_order: TradingOrder, raw_order) -> int:
        """Copy each broker leg's own fill onto the matching child order row.

        A multi-leg option order is stored as one parent plus N children sharing a
        ``transaction_id``. The parent is the row the broker fills, and it carries only the
        NET price of the structure; the children carry the contract identity — the OCC
        symbol, strike, right — and are therefore the only place per-leg economics can live.
        Until this method existed nothing ever updated them: measured on the live DB,
        transaction 660's children 2148/2149 held the right ``broker_order_id`` and sat at
        ``ACCEPTED / filled_qty=0 / open_price=NULL`` for the whole life of the position and
        beyond its close. "Which leg killed this trade?" had no answer, and the executed
        position had to be inferred from rows the database itself said never executed.

        The link is ``parent.legs_broker_ids`` ↔ ``child.broker_order_id``: both were
        written from the same broker ids at submit time, and ``_fetch_raw_alpaca_orders``
        sets ``nested = True`` so the refresh response carries those same legs as full order
        objects. Matching is on that id and nothing else — NOT on list position. The broker
        is under no obligation to return the legs in submission order, and positional
        matching would put the long leg's price on the short leg: two rows that still look
        entirely plausible and a structure whose P&L is exactly wrong.

        WHAT SILENCE MEANS. A leg the broker does not return is left completely untouched —
        not marked filled, not marked anything. "The response didn't mention this leg" is
        not "this leg didn't fill", the same distinction as ``get_positions()`` returning
        ``None`` (fetch failed) versus ``[]`` (confirmed flat), whose conflation has caused
        five separate incidents here. That covers both an absent leg and ``legs=None``.
        Likewise a value the broker omits: a leg with no ``filled_avg_price`` keeps its NULL
        rather than gaining a zero, because unknown is never a value.

        The parent is not touched at all — the caller has already reconciled it from the
        top-level response, and its ``open_price`` is the structure's net debit/credit,
        which is not any leg's price.

        Args:
            parent_order: the persisted multi-leg parent (already reconciled by the caller)
            raw_order: the raw Alpaca order for that parent, from a nested fetch

        Returns:
            int: number of child rows actually changed.
        """
        broker_legs = getattr(raw_order, 'legs', None)
        if not broker_legs:
            logger.debug(
                f"Order {parent_order.id}: broker returned no legs — leaving all leg "
                f"children untouched (silence is not a fill)"
            )
            return 0

        legs_by_broker_id = {}
        for leg in broker_legs:
            leg_id = getattr(leg, 'id', None)
            if leg_id:
                legs_by_broker_id[str(leg_id)] = leg
        if not legs_by_broker_id:
            logger.warning(
                f"Order {parent_order.id}: broker returned {len(broker_legs)} leg(s) with no "
                f"ids — cannot match them to leg children, leaving the children untouched"
            )
            return 0

        with Session(get_db().bind) as session:
            child_ids = [row.id for row in session.exec(
                select(TradingOrder).where(TradingOrder.parent_order_id == parent_order.id)
            ).all()]

        updated = 0
        for child_id in child_ids:
            child = get_instance(TradingOrder, child_id)
            leg = legs_by_broker_id.get(child.broker_order_id) if child.broker_order_id else None
            if leg is None:
                logger.debug(
                    f"Leg child {child.id} ({child.contract_symbol}, "
                    f"broker_order_id={child.broker_order_id}) was not in the broker's "
                    f"response for order {parent_order.id} — left unchanged"
                )
                continue

            has_changes = False

            leg_status = self._sanitize_enum_field(
                getattr(leg, 'status', None), OrderStatus, 'status', nullable=True
            )
            if leg_status is not None and leg_status != child.status:
                logger.debug(f"Leg child {child.id} status changed: {child.status} -> {leg_status}")
                child.status = leg_status
                has_changes = True

            leg_filled_qty = self._safe_float(getattr(leg, 'filled_qty', None))
            if leg_filled_qty is not None and (child.filled_qty is None
                                               or float(child.filled_qty) != leg_filled_qty):
                logger.debug(f"Leg child {child.id} filled_qty changed: {child.filled_qty} -> {leg_filled_qty}")
                child.filled_qty = leg_filled_qty
                has_changes = True

            # A working leg reports filled_avg_price as null (or, outside market hours, as
            # "0"): neither is a price, so the row keeps its NULL instead of recording a
            # fill at zero that the P&L would then believe.
            leg_price = self._safe_float(getattr(leg, 'filled_avg_price', None))
            if leg_price and (child.open_price is None or float(child.open_price) != leg_price):
                logger.debug(f"Leg child {child.id} open_price changed: {child.open_price} -> {leg_price}")
                child.open_price = leg_price
                has_changes = True

            if has_changes:
                update_instance(child)
                updated += 1

        if updated:
            logger.info(
                f"Order {parent_order.id}: reconciled {updated} option leg child order(s) "
                f"from the broker's per-leg fills"
            )
        return updated

    @staticmethod
    def _map_order_type(alpaca_type, side: OrderDirection) -> "CoreOrderType":
        """Map an Alpaca order type to our directional OrderType.

        Alpaca's ``type`` is non-directional (market/limit/stop/stop_limit/
        trailing_stop); our OrderType is directional for limit/stop variants, so
        we combine it with the order side. Falls back to MARKET for unknown types.
        """
        if alpaca_type is None:
            return CoreOrderType.MARKET
        t = str(getattr(alpaca_type, "value", alpaca_type)).lower()
        is_buy = side == OrderDirection.BUY
        if t == "market":
            return CoreOrderType.MARKET
        if t == "limit":
            return CoreOrderType.BUY_LIMIT if is_buy else CoreOrderType.SELL_LIMIT
        if t == "stop":
            return CoreOrderType.BUY_STOP if is_buy else CoreOrderType.SELL_STOP
        if t == "stop_limit":
            return CoreOrderType.BUY_STOP_LIMIT if is_buy else CoreOrderType.SELL_STOP_LIMIT
        if t == "trailing_stop":
            return CoreOrderType.TRAILING_STOP
        return CoreOrderType.MARKET

    def alpaca_order_to_tradingorder(self, order):
        """
        Convert an Alpaca order object to a TradingOrder object.
        """
        # Classify order_class up front: OCO and MLEG (multi-leg option) orders
        # both legitimately have NO top-level side in Alpaca's response (the side
        # lives on each leg), so side must be nullable for them.
        order_class_val = getattr(order, "order_class", None)
        order_class_str = str(order_class_val).lower() if order_class_val else ""
        is_oco = "oco" in order_class_str
        is_mleg = "mleg" in order_class_str

        # Sanitize enum fields
        side = self._sanitize_enum_field(
            getattr(order, "side", None),
            OrderDirection,
            "side",
            nullable=is_mleg
        )

        # Alpaca's order type is non-directional (market/limit/stop/stop_limit);
        # combine it with side to get our directional OrderType. (A plain
        # _sanitize_enum_field would collapse limit/stop/stop_limit to MARKET
        # because our enum values are directional.)
        order_type = self._map_order_type(getattr(order, "type", None), side)

        status = self._sanitize_enum_field(
            getattr(order, "status", None), 
            OrderStatus, 
            "status", 
            nullable=False, 
            default_value=OrderStatus.UNKNOWN
        )
        
        # Determine order type: Check for OCO order_class first, then fall back to type field
        # OCO orders have order_class="oco" in Alpaca response, not a type-based designation
        final_order_type = order_type
        legs_broker_ids = None

        if is_oco:
            final_order_type = CoreOrderType.OCO

        # OCO and MLEG orders both carry their child legs in the `legs` array;
        # capture the broker leg ids for upstream leg tracking.
        if (is_oco or is_mleg) and getattr(order, "legs", None):
            legs_broker_ids = [str(leg.id) for leg in order.legs
                               if getattr(leg, "id", None)]

        return TradingOrder(
            broker_order_id=str(getattr(order, "id", None)) if getattr(order, "id", None) else None,  # Set Alpaca order ID as broker_order_id
            symbol=from_alpaca_symbol(getattr(order, "symbol", None)),
            # Alpaca returns qty as a string ("0.4018"); the model field is a float.
            quantity=self._safe_float(getattr(order, "qty", None)),
            side=side,
            order_type=final_order_type,
            good_for=getattr(order, "time_in_force", None),
            limit_price=getattr(order, "limit_price", None),
            stop_price=getattr(order, "stop_price", None),
            status=status,
            filled_qty=getattr(order, "filled_qty", None),
            open_price=getattr(order, "filled_avg_price", None),  # Use broker's filled_avg_price as open_price
            comment=None,
            created_at=getattr(order, "created_at", None),
            legs_broker_ids=legs_broker_ids,  # Store OCO leg broker IDs for upstream processing
        )
    
    def alpaca_position_to_position(self, position):
        """
        Convert an Alpaca position object to a Position object.
        
        Args:
            position: An Alpaca position object containing position details.
            
        Returns:
            Position: A Position object containing the position information.
        """
        return Position(
            symbol=from_alpaca_symbol(getattr(position, "symbol", None)),
            qty=float(getattr(position, "qty")) if getattr(position, "qty") is not None else None,
            qty_available=float(getattr(position, "qty_available")) if getattr(position, "qty_available") is not None else None,
            avg_entry_price=float(getattr(position, "avg_entry_price")) if getattr(position, "avg_entry_price") is not None else None,
            avg_entry_swap_rate=float(getattr(position, "avg_entry_swap_rate")) if getattr(position, "avg_entry_swap_rate") is not None else None,
            current_price=float(getattr(position, "current_price")) if getattr(position, "current_price") is not None else None,
            lastday_price=float(getattr(position, "lastday_price")) if getattr(position, "lastday_price") is not None else None,
            change_today=float(getattr(position, "change_today")) if getattr(position, "change_today") is not None else None,
            unrealized_pl=float(getattr(position, "unrealized_pl")) if getattr(position, "unrealized_pl") is not None else None,
            unrealized_plpc=float(getattr(position, "unrealized_plpc")) if getattr(position, "unrealized_plpc") is not None else None,
            unrealized_intraday_pl=float(getattr(position, "unrealized_intraday_pl")) if getattr(position, "unrealized_intraday_pl") is not None else None,
            unrealized_intraday_plpc=float(getattr(position, "unrealized_intraday_plpc")) if getattr(position, "unrealized_intraday_plpc") is not None else None,
            market_value=float(getattr(position, "market_value")) if getattr(position, "market_value") is not None else None,
            cost_basis=float(getattr(position, "cost_basis")) if getattr(position, "cost_basis") is not None else None,
            side=OrderDirection.BUY if getattr(position, "side") == "long" or getattr(position, "side") == "buy" else OrderDirection.SELL,
            exchange=getattr(position, "exchange", None),
            asset_class=getattr(position, "asset_class", None),
            swap_rate=getattr(position, "swap_rate", None)
        )
        
    @alpaca_api_retry
    def _fetch_raw_alpaca_orders(self, status: Optional[OrderStatus] = OrderStatus.ALL, fetch_all: bool = False,
                                 full_history: bool = False) -> list:
        """
        Fetch raw Alpaca order objects from the API.

        Returns raw Alpaca SDK order objects (not converted to TradingOrder).
        Used internally by get_orders() and refresh_orders().

        Args:
            status: Filter by order status. Defaults to ALL.
            fetch_all: If True, fetches ALL orders using date-based pagination.
                       If False, returns first 500 orders.
            full_history: Opt-in (only with fetch_all) for callers that need the COMPLETE history
                       (``get_filled_trades``). Alpaca's ``limit`` counts nested legs, so the
                       legacy stop check ends paging early and the history is truncated; this
                       mode counts legs, overlaps pages by 1s, keeps the copy of an order with
                       the most legs, and RAISES on a failed page instead of returning [].
                       Default False keeps the legacy (cheap, bounded) behaviour used by the
                       refresh/TP-SL flows.

        Returns:
            list: Raw Alpaca order objects. Empty list if authentication fails or (legacy mode) error occurs.
        """
        if not self._check_authentication():
            return []

        try:
            page = 0
            limit = 500  # Always use 500 as limit per Alpaca's maximum
            all_orders_dict = {}  # Use dict to deduplicate by broker_order_id

            if fetch_all:
                # Paginate through all orders using date-based pagination
                until_date = None  # Start with no date filter (gets most recent orders)
                page = 0

                while True:
                    # Build filter with optional until parameter
                    filter_params = {
                        "status": status,
                        "limit": limit
                    }
                    if until_date:
                        filter_params["until"] = until_date

                    filter = GetOrdersRequest(**filter_params)
                    filter.nested = True  # Get nested orders (for OCO)
                    alpaca_orders = self.client.get_orders(filter)

                    # If no orders returned, we've fetched everything
                    if not alpaca_orders:
                        logger.debug(f"No more orders to fetch at page {page + 1}")
                        break

                    # Add orders to dict (deduplicates by broker_order_id)
                    new_order_count = 0
                    oldest_order_date = None

                    for order in alpaca_orders:
                        if order.id:  # Alpaca's order.id is the broker_order_id
                            if order.id not in all_orders_dict:
                                all_orders_dict[order.id] = order
                                new_order_count += 1
                            elif full_history and len(getattr(order, 'legs', None) or []) > len(
                                    getattr(all_orders_dict[order.id], 'legs', None) or []):
                                # Overlapping pages: keep the copy that carries more legs.
                                all_orders_dict[order.id] = order

                            # Track the oldest order date in this batch
                            if order.created_at:
                                if oldest_order_date is None or order.created_at < oldest_order_date:
                                    oldest_order_date = order.created_at

                    logger.debug(
                        f"Fetched page {page + 1}: {len(alpaca_orders)} orders returned, "
                        f"{new_order_count} new unique orders (total unique: {len(all_orders_dict)})"
                    )

                    if full_history:
                        # Alpaca's ``limit`` counts nested legs too, so compare the TOTAL
                        # (orders + legs) against the limit.
                        def _row_count(orders):
                            return sum(1 + _row_count(getattr(o, 'legs', None) or []) for o in orders)
                        page_is_last = _row_count(alpaca_orders) < limit
                    else:
                        page_is_last = len(alpaca_orders) < limit

                    # If we got fewer than limit, we've reached the end
                    if page_is_last:
                        logger.debug(f"Received fewer than {limit} orders, pagination complete")
                        break

                    # If no new unique orders were added, we're seeing duplicates - stop
                    if new_order_count == 0:
                        logger.debug(f"No new unique orders in this batch, pagination complete")
                        break

                    # Set until_date for the next iteration ('until' = created BEFORE this
                    # date, so we walk backwards in time).
                    if oldest_order_date:
                        if full_history:
                            # +1s overlap (deduped by id) so a parent/leg pair split at a page
                            # boundary survives even if Alpaca's 'until' is exclusive.
                            until_date = oldest_order_date + timedelta(seconds=1)
                        else:
                            until_date = oldest_order_date - timedelta(days=1)
                    else:
                        # No date found, can't continue pagination
                        logger.warning("No created_at date found in orders, stopping pagination")
                        break

                    page += 1

                    # Safety limit: stop after 100 pages to prevent infinite loops
                    if page >= 100:
                        logger.warning(f"Reached maximum pagination limit of 100 pages, stopping")
                        break

                # Convert dict values to list
                alpaca_orders = list(all_orders_dict.values())
                logger.info(f"Fetched {len(alpaca_orders)} unique orders across {page + 1} page(s)")

            else:
                # Just fetch first batch (up to 500 orders)
                filter = GetOrdersRequest(
                    status=status,
                    limit=limit
                )
                filter.nested = True  # Get nested orders (for OCO)
                alpaca_orders = self.client.get_orders(filter)
                logger.debug(f"Fetched {len(alpaca_orders)} orders (single page, no pagination)")

            return alpaca_orders

        except Exception as e:
            logger.error(
                f"Error fetching Alpaca orders (page {page + 1 if fetch_all else 1}, "
                f"full_history={full_history}): {e}", exc_info=True)
            if full_history:
                # Never hand back a silently truncated history; let the retry decorator /
                # caller see the failure.
                raise
            return []

    def get_orders(self, status: Optional[OrderStatus] = OrderStatus.ALL, fetch_all: bool = False):
        """
        Retrieve a list of orders based on the provided filter.

        Args:
            status: Filter by order status. Defaults to ALL.
            fetch_all: If True, fetches ALL orders using date-based pagination. If False, returns first 500 orders.

        Returns:
            list: A list of TradingOrder objects representing the orders.
            Returns empty list if an error occurs.
        """
        raw_orders = self._fetch_raw_alpaca_orders(status=status, fetch_all=fetch_all)
        orders = [self.alpaca_order_to_tradingorder(order) for order in raw_orders]
        logger.debug(f"Converted {len(raw_orders)} raw orders to {len(orders)} TradingOrder objects")
        return orders

    def _classify_order_error(self, exc: Exception) -> "BrokerOrderErrorReason":
        """Map an Alpaca ``APIError`` onto the shared broker-agnostic taxonomy.

        Alpaca's numeric ``code`` is NOT enough on its own — 42210000 (422 Unprocessable) has
        been observed for both a breached stop price ("stop price must be less than current
        price") AND an unrelated invalid-symbol rejection ("invalid underlying symbols"), and
        40310000 (403) covers both "insufficient buying power" and a wash-trade rejection — so
        classification also inspects ``message``. Non-APIError exceptions (network errors,
        etc.) fall through to UNKNOWN.
        """
        from ...core.types import BrokerOrderErrorReason

        if not isinstance(exc, APIError):
            return BrokerOrderErrorReason.UNKNOWN
        try:
            code = exc.code
            message = (exc.message or "").lower()
        except Exception:  # noqa: BLE001 — malformed error body, treat as unknown
            return BrokerOrderErrorReason.UNKNOWN

        if code == 42210000 and "stop price" in message and "current price" in message:
            return BrokerOrderErrorReason.STOP_THROUGH_MARKET
        if code == 42210000 and "invalid underlying symbols" in message:
            return BrokerOrderErrorReason.INVALID_SYMBOL
        if code == 40310000 and "insufficient buying power" in message:
            return BrokerOrderErrorReason.INSUFFICIENT_FUNDS
        if code == 40310000 and "wash trade" in message:
            return BrokerOrderErrorReason.WASH_TRADE
        if code == 40310000 and ("insufficient qty" in message or "insufficient quantity" in message):
            return BrokerOrderErrorReason.INSUFFICIENT_QTY
        return BrokerOrderErrorReason.UNKNOWN

    @staticmethod
    def _order_opens_short(trading_order: TradingOrder, is_closing_order: bool) -> bool:
        """True when submitting ``trading_order`` would OPEN (or extend) an equity short.

        Decided from the order and its TRANSACTION, never from the order side alone:
        every long's TP/SL leg is a SELL too, and those reach ``submit_order`` without
        ``is_closing_order`` (``_create_broker_tp_order`` / ``_create_broker_sl_order`` /
        ``_create_broker_oco_order`` and the dependent-order trigger).

        * ``is_closing_order`` -- close/reduce paths (``close_transaction``,
          ``reduce_transaction``, the breached-stop MARKET retry): never opens.
        * a BUY never opens a short.
        * an OPTION order: not an equity short (and options submit through
          ``_submit_option_order_impl`` anyway).
        * the transaction's ``side`` is BUY for a long and SELL for a short
          (``Transaction.side``), and a short's own exits are BUYs. So a non-closing
          SELL on a SELL transaction opens the short, and a SELL on a BUY transaction
          is a long's protective leg.
        * a SELL with NO transaction is not checked. It cannot arrive through
          ``submit_order``, which gives every non-closing order a transaction (created or
          validated in ``_handle_transaction_requirements``) and lets only a CLOSING order
          through without one. So only a direct ``_submit_order_impl`` call reaches this
          branch, and existing callers use it for protective legs. Should a short ever
          arrive this way, Alpaca still rejects it and the order is marked ERROR.
        """
        if is_closing_order:
            return False
        if trading_order.side != OrderDirection.SELL:
            return False
        if getattr(trading_order, 'asset_class', None) == CoreAssetClass.OPTION:
            return False
        if not trading_order.transaction_id:
            return False
        # A dependent order (a TP/SL leg waiting on its entry) never opens a position, so it
        # is never gated -- and skipping it also keeps a protective stop leg clear of the
        # transaction lookup below.
        if getattr(trading_order, 'depends_on_order', None):
            return False
        # A dangling transaction_id must NOT refuse the order: the non-closing SELLs that
        # reach here are overwhelmingly a long's protective legs, and blocking a stop leg
        # is worse than skipping this gate (Alpaca still rejects a genuinely unshortable
        # short, and the order is marked ERROR). Log it loudly instead.
        try:
            transaction = get_instance(Transaction, trading_order.transaction_id)
        except InstanceNotFound:
            logger.warning(
                f"Shortability gate skipped for order {trading_order.id} ({trading_order.symbol}): "
                f"transaction {trading_order.transaction_id} not found, so it cannot be told "
                f"whether this SELL opens a short or protects a long")
            return False
        return transaction.side == OrderDirection.SELL

    def _require_shortable(self, symbol: str) -> None:
        """Raise ValueError unless Alpaca reports ``symbol`` shortable AND easy to borrow.

        Reads the shared ``_asset_cache`` through ``_load_assets`` (the same Asset rows
        behind get_symbol_margin_info / get_fractionability, same _ASSET_CACHE_TTL), so a
        repeat short on the same symbol costs no extra broker call.

        A symbol the broker could not describe (fetch error, nothing returned, or not
        authenticated) is REFUSED: shortability is never assumed.
        """
        normalised = (symbol or '').strip().upper()
        asset = self._load_assets([normalised]).get(normalised)
        if asset is None:
            raise ValueError(
                f"Cannot open SHORT position for {symbol}: the Alpaca asset could not be "
                f"fetched, so shortable/easy_to_borrow are unknown. Refusing rather than "
                f"assuming the stock can be shorted.")
        failed = [flag for flag in ('shortable', 'easy_to_borrow')
                  if getattr(asset, flag, None) is not True]
        if failed:
            flags = ', '.join(f"{flag}={getattr(asset, flag, None)}" for flag in failed)
            raise ValueError(
                f"Cannot open SHORT position for {symbol}: Alpaca reports {flags}. "
                f"Only shortable, easy-to-borrow stocks can be shorted.")
        logger.debug(f"[Account {self.id}] {normalised} is shortable and easy to borrow")

    @alpaca_api_retry
    def _submit_order_impl(self, trading_order: TradingOrder, tp_price: Optional[float] = None, sl_price: Optional[float] = None, is_closing_order: bool = False, use_complex_order: bool = False) -> TradingOrder:
        """
        Submit a new order to Alpaca.
        
        Logic:
        1. If order.id is None, create new database record with status PENDING
        2. Submit order to broker (with bracket orders if tp_price and sl_price provided)
        3. Update database record with broker response (broker_order_id, status)
        4. If error occurs, mark order as ERROR in database
        
        Args:
            trading_order: A TradingOrder object containing all order details
            tp_price: Optional take profit price for bracket orders
            sl_price: Optional stop loss price for bracket orders
            
        Returns:
            TradingOrder: The database order record (updated with broker info), or None if failed
        """
        if not self._check_authentication():
            return None

        # Idempotency guard: an order that already carries a broker_order_id was already
        # sent to the broker. Never re-submit it — this protects against the race where a
        # concurrent refresh picks the same dependent order before its status is committed.
        if trading_order.broker_order_id:
            logger.warning(
                f"Order {trading_order.id} already has broker_order_id "
                f"{trading_order.broker_order_id} — skipping re-submission"
            )
            return trading_order

        # A protective SELL on a lot whose shares are pledged to an open short call is never
        # sent: the broker would count them as held for the order and the call would be
        # uncovered (alpaca_cover_protection). The net under every path that writes a leg.
        if self._protective_leg_blocked_by_suspension(trading_order):
            return None

        from sqlmodel import Session
        from ...core.db import add_instance

        try:
            # Step 1: Create database record if it doesn't exist yet
            if trading_order.id is None:
                logger.debug(f"Order has no ID, creating new database record")
                
                # Set initial status to PENDING
                trading_order.status = OrderStatus.PENDING
                
                # Round prices before saving
                if trading_order.limit_price is not None:
                    trading_order.limit_price = self._round_price(trading_order.limit_price, trading_order.symbol)
                if trading_order.stop_price is not None:
                    trading_order.stop_price = self._round_price(trading_order.stop_price, trading_order.symbol)
                
                # Insert into database
                order_id = add_instance(trading_order)
                trading_order.id = order_id
                logger.info(f"Created new order {order_id} in database with status PENDING")
            else:
                logger.debug(f"Order {trading_order.id} already exists in database")
            
            # Log dependency information if provided
            if trading_order.depends_on_order is not None:
                logger.info(f"Submitting order with dependency: depends on order {trading_order.depends_on_order} reaching status {trading_order.depends_order_status_trigger}")
            
            # Step 2: Submit order to Alpaca broker
            
            # CRITICAL CHECK: For entry orders of new transactions, verify no opposite-direction positions exist
            # This prevents accidentally closing existing positions when trying to open new ones
            # Skip this check for close orders (they intentionally sell/buy against existing positions)
            if trading_order.transaction_id and not trading_order.depends_on_order and not is_closing_order:
                from ...core.models import Transaction
                transaction = get_instance(Transaction, trading_order.transaction_id)
                
                # Only check for entry orders (first order of new transaction)
                if transaction and transaction.status == TransactionStatus.WAITING:
                    try:
                        positions = self.client.get_all_positions()
                        broker_position = next((pos for pos in positions
                                                if from_alpaca_symbol(pos.symbol) == trading_order.symbol), None)
                        
                        if broker_position:
                            position_qty = float(broker_position.qty)
                            order_side = trading_order.side
                            
                            # Check for conflicting position direction
                            # LONG position (qty > 0) conflicts with BUY entry order (would add to position instead of opening new)
                            # SHORT position (qty < 0) conflicts with SELL entry order (would add to short instead of opening new)
                            if position_qty > 0 and order_side == OrderDirection.SELL:
                                logger.error(f"Cannot open SHORT position for {trading_order.symbol}: LONG position of {position_qty} shares already exists at broker")
                                raise ValueError(f"Cannot open SHORT position for {trading_order.symbol}: Existing LONG position of {position_qty} shares would be closed instead. Close all existing positions first.")
                            elif position_qty < 0 and order_side == OrderDirection.BUY:
                                logger.error(f"Cannot open LONG position for {trading_order.symbol}: SHORT position of {position_qty} shares already exists at broker")
                                raise ValueError(f"Cannot open LONG position for {trading_order.symbol}: Existing SHORT position of {position_qty} shares would be closed instead. Close all existing positions first.")
                            
                            logger.debug(f"Entry order check passed: {order_side.value} order compatible with existing position qty={position_qty}")
                    except Exception as e:
                        if "Cannot open" in str(e) or "already exists" in str(e):
                            raise  # Re-raise position conflict errors
                        logger.warning(f"Failed to check broker positions for entry order {trading_order.id}: {e}")
                        # Continue anyway - let broker handle validation

            # SHORTABILITY GATE: an order that OPENS a short is refused here, before the
            # request is built, unless Alpaca says the asset is shortable AND easy to
            # borrow. Raised inside this try so it surfaces exactly like the position
            # conflict above: FAILURE activity + order marked ERROR with the reason.
            if self._order_opens_short(trading_order, is_closing_order):
                self._require_shortable(trading_order.symbol)

            broker_symbol = to_alpaca_symbol(trading_order.symbol)

            # Convert side to Alpaca enum
            side = OrderSide.BUY if trading_order.side == OrderDirection.BUY else OrderSide.SELL
            
            # Map good_for to TimeInForce enum
            good_for_value = (trading_order.good_for or '').lower()
            tif_map = {
                'day': TimeInForce.DAY,
                'gtc': TimeInForce.GTC,
                'opg': TimeInForce.OPG,
                'ioc': TimeInForce.IOC,
                'fok': TimeInForce.FOK,
                'cls': TimeInForce.CLS,
            }
            time_in_force = tif_map.get(good_for_value, TimeInForce.GTC)
            
            # Get order type value - handle both enum and string
            if hasattr(trading_order.order_type, 'value'):
                order_type_value = trading_order.order_type.value.lower()
            else:
                order_type_value = str(trading_order.order_type).lower()
            
            # Import OrderType enum from core.types to compare values
            from ...core.types import OrderType as CoreOrderType

            # ---- Fractional quantities -----------------------------------------------
            # Submission preserves the quantity chosen by the caller for every order
            # type. Only the broker's DAY duration requirement is applied here.
            # The allocation preview uses the same plan_fractional_submission helper.
            #
            # `fractionable` is deliberately NOT looked up here. The allocation engine
            # already gated sizing on the broker's per-symbol flag
            # (MarginInfo.fractionable), and an asset round-trip on the hot order path
            # would buy nothing. Passing it as unknown reproduces exactly the behaviour
            # this method had before the rule was extracted.
            quantity_value = float(trading_order.quantity)
            fractional = plan_fractional_submission(
                trading_order.symbol, quantity_value, order_type_value,
                use_complex_order=use_complex_order)

            if fractional.outcome == FRACTIONAL_OUTCOME_REJECTED:
                logger.warning(
                    f"Order {trading_order.id} ({trading_order.symbol}): {fractional.reason}"
                )
            if fractional.requires_day_tif and time_in_force != TimeInForce.DAY:
                logger.info(
                    f"Order {trading_order.id} ({trading_order.symbol}) has fractional "
                    f"qty={quantity_value}; forcing time_in_force DAY (was "
                    f"{time_in_force.value}) — Alpaca rejects fractional on any other TIF"
                )
                time_in_force = TimeInForce.DAY

            # Note: We do NOT create bracket orders. TP/SL will be handled separately
            # as STOP_LIMIT orders after the entry order fills.
            # The parent AccountInterface.submit_order() will create pending_trigger orders.
            
            # Create the appropriate order request based on order type
            if order_type_value == CoreOrderType.MARKET.value.lower():
                # Validate order has ID before submission
                if not trading_order.id:
                    raise ValueError(f"Order must be saved to database before broker submission (missing ID)")
                
                order_request = MarketOrderRequest(
                    symbol=broker_symbol,
                    qty=trading_order.quantity,
                    side=side,
                    time_in_force=time_in_force,
                    client_order_id=str(trading_order.id)
                )
            elif order_type_value in [CoreOrderType.BUY_LIMIT.value.lower(), 
                                      CoreOrderType.SELL_LIMIT.value.lower()]:
                if not trading_order.limit_price:
                    raise ValueError("Limit price is required for limit orders")
                
                # Validate order has ID before submission
                if not trading_order.id:
                    raise ValueError(f"Order must be saved to database before broker submission (missing ID)")
                
                # Round limit price using Alpaca pricing rules
                rounded_limit_price = self._round_price(trading_order.limit_price, trading_order.symbol)
                    
                order_request = LimitOrderRequest(
                    symbol=broker_symbol,
                    qty=trading_order.quantity,
                    side=side,
                    time_in_force=time_in_force,
                    limit_price=rounded_limit_price,
                    client_order_id=str(trading_order.id)
                )
            elif order_type_value in [CoreOrderType.BUY_STOP.value.lower(), 
                                      CoreOrderType.SELL_STOP.value.lower()]:
                if not trading_order.stop_price:
                    raise ValueError("Stop price is required for stop orders")
                
                # Validate order has ID before submission
                if not trading_order.id:
                    raise ValueError(f"Order must be saved to database before broker submission (missing ID)")
                
                # Round stop price using Alpaca pricing rules
                rounded_stop_price = self._round_price(trading_order.stop_price, trading_order.symbol)
                    
                order_request = StopOrderRequest(
                    symbol=broker_symbol,
                    qty=trading_order.quantity,
                    side=side,
                    time_in_force=time_in_force,
                    stop_price=rounded_stop_price,
                    client_order_id=str(trading_order.id)
                )
            elif order_type_value in [CoreOrderType.BUY_STOP_LIMIT.value.lower(), 
                                      CoreOrderType.SELL_STOP_LIMIT.value.lower()]:
                if not trading_order.stop_price:
                    raise ValueError("Stop price is required for stop-limit orders")
                if not trading_order.limit_price:
                    raise ValueError("Limit price is required for stop-limit orders")
                
                # Round prices using Alpaca pricing rules
                rounded_stop_price = self._round_price(trading_order.stop_price, trading_order.symbol)
                rounded_limit_price = self._round_price(trading_order.limit_price, trading_order.symbol)
                    
                order_request = StopLimitOrderRequest(
                    symbol=broker_symbol,
                    qty=trading_order.quantity,
                    side=side,
                    time_in_force=time_in_force,
                    stop_price=rounded_stop_price,
                    limit_price=rounded_limit_price,
                    client_order_id=str(trading_order.id)
                )
            elif order_type_value == CoreOrderType.OCO.value.lower():
                # OCO (One-Cancels-Other): Both TP and SL in one submission
                # Per Alpaca API: OCO orders don't have limit_price on main order, only in take_profit/stop_loss legs
                if not trading_order.limit_price or trading_order.limit_price <= 0:
                    logger.error(f"Invalid take profit price for OCO order {trading_order.id}: {trading_order.limit_price}")
                    raise ValueError("Limit price (take profit) is required for OCO orders")
                if not trading_order.stop_price or trading_order.stop_price <= 0:
                    logger.error(f"Invalid stop loss price for OCO order {trading_order.id}: {trading_order.stop_price}")
                    raise ValueError("Stop price (stop loss) is required for OCO orders")
                
                # Round prices using Alpaca pricing rules
                rounded_tp_price = self._round_price(trading_order.limit_price, trading_order.symbol)
                rounded_sl_stop_price = self._round_price(trading_order.stop_price, trading_order.symbol)
                # The stop leg is a PLAIN stop (no limit_price): triggered, it becomes a market
                # order and fills at the stop or at the gap open, exactly what the backtest
                # models (_gap_stop_fill). A stop-LIMIT leg rests unfilled once a gap clears its
                # limit (prod PLTR 2026-11-03, RARE/ENOV 2026-09-10). Alpaca accepts an OCO whose
                # stop_loss has no limit_price (paper test 2026-11-03: leg stored as type "stop").

                # Validate order has ID before submission
                if not trading_order.id:
                    raise ValueError(f"Order must be saved to database before broker submission (missing ID)")
                
                # OCO order: MarketOrderRequest (no limit_price) with take_profit and stop_loss legs
                order_request = LimitOrderRequest(
                    symbol=broker_symbol,
                    qty=trading_order.quantity,
                    side=side,
                    time_in_force=time_in_force,
                    order_class=OrderClass.OCO,
                    take_profit=TakeProfitRequest(limit_price=rounded_tp_price),
                    stop_loss=StopLossRequest(stop_price=rounded_sl_stop_price),
                    client_order_id=str(trading_order.id)
                )
                logger.info(f"Submitting OCO order: TP=${rounded_tp_price:.4f}, SL stop=${rounded_sl_stop_price:.4f} (market on trigger)")
                
            else:
                raise ValueError(f"Unsupported order type: {trading_order.order_type} (value: {order_type_value})")

            # Wash-trade escape: attach the protective legs to THIS order so it goes to Alpaca as
            # a complex order. Alpaca exempts BRACKET/OTO/OCO from the wash-trade check that
            # rejects plain orders with 40310000 when an opposite-side market/stop order is
            # working (verified against the paper API 2026-08-05 — see docs/WASHTRADE-LOCK.md).
            # submit_order() sets this flag only on the blocked branch, and guarantees at least
            # one of tp_price/sl_price is present. The order type is unchanged; only order_class
            # gains legs, so an unblocked order is untouched by this.
            if use_complex_order:
                if trading_order.order_type == CoreOrderType.OCO:
                    # Already a complex order — it carries its own legs and is exempt as-is.
                    logger.debug(f"Order {trading_order.id} is already OCO; no extra legs needed")
                else:
                    legs = {}
                    if tp_price:
                        legs['take_profit'] = TakeProfitRequest(
                            limit_price=self._round_price(tp_price, trading_order.symbol))
                    if sl_price:
                        rounded_sl = self._round_price(sl_price, trading_order.symbol)
                        legs['stop_loss'] = StopLossRequest(stop_price=rounded_sl)
                    if not legs:
                        raise ValueError(
                            f"use_complex_order set for order {trading_order.id} but neither "
                            f"tp_price nor sl_price was provided"
                        )
                    # Legs FIRST, class LAST. alpaca-py >= 0.44 validates on every assignment
                    # and refuses a BRACKET/OCO that has no take_profit/stop_loss yet, so
                    # setting the class first raised before the legs could be attached.
                    for leg_name, leg in legs.items():
                        setattr(order_request, leg_name, leg)
                    order_request.order_class = (
                        OrderClass.BRACKET if len(legs) == 2 else OrderClass.OTO)
                    logger.info(
                        f"Order {trading_order.id} ({trading_order.symbol}) submitted as "
                        f"{order_request.order_class.value.upper()} to bypass the wash-trade block "
                        f"(tp={tp_price}, sl={sl_price})"
                    )

            logger.debug(f"Submitting Alpaca order: {order_request} (client_order_id={trading_order.id})")
            alpaca_order = self.client.submit_order(order_request)
            logger.info(f"Successfully submitted order to Alpaca: broker_order_id={alpaca_order.id}")

            # Invalidate balance cache — a submitted order immediately changes buying power
            self.invalidate_balance_cache()

            # Step 3: Update database record with broker response using thread-safe function
            fresh_order = get_instance(TradingOrder, trading_order.id)
            if fresh_order:
                # Update with broker order ID (only if not already set)
                new_broker_order_id = str(alpaca_order.id) if alpaca_order.id else None
                if fresh_order.broker_order_id and fresh_order.broker_order_id != new_broker_order_id:
                    logger.warning(
                        f"Order {fresh_order.id} already has broker_order_id={fresh_order.broker_order_id}, "
                        f"not overwriting with new value: {new_broker_order_id}"
                    )
                else:
                    fresh_order.broker_order_id = new_broker_order_id
                
                # Update status from broker response
                result_order = self.alpaca_order_to_tradingorder(alpaca_order)
                if result_order.status:
                    fresh_order.status = result_order.status
                # Keep the local row's duration aligned with the actual request. This
                # is metadata only; the share quantity is never changed here.
                fresh_order.good_for = time_in_force.value
                
                # Use thread-safe update function with retry logic
                update_instance(fresh_order)
                
                logger.info(f"Updated order {fresh_order.id} in database: broker_order_id={fresh_order.broker_order_id}, status={fresh_order.status}")
                
                # Step 4a: Handle OCO order legs - extract leg order IDs from broker response
                logger.debug(f"Checking for OCO legs: fresh_order.order_type={fresh_order.order_type}, is OCO: {fresh_order.order_type == CoreOrderType.OCO}")
                logger.debug(f"Alpaca order: has order_class={hasattr(alpaca_order, 'order_class')}, value={getattr(alpaca_order, 'order_class', None)}")
                submitted_class = getattr(alpaca_order, 'order_class', None)
                if fresh_order.order_type == CoreOrderType.OCO and submitted_class == OrderClass.OCO:
                    logger.info(f"Order {fresh_order.id} is OCO, inserting legs...")
                    self._insert_oco_order_legs(alpaca_order, fresh_order, trading_order.transaction_id)
                elif submitted_class in (OrderClass.BRACKET, OrderClass.OTO):
                    # Wash-trade escape path: this entry went out as a complex order, so ALPACA
                    # created the protective legs, not us. Adopt them into our own TradingOrder
                    # rows now — submit_order() skipped its adjust_tp/adjust_sl block precisely
                    # so we would not place a duplicate set. The leg reader is generic over the
                    # legs array (it classifies TP vs SL by which prices are present), so the
                    # same helper works for BRACKET/OTO as for OCO.
                    logger.info(
                        f"Order {fresh_order.id} submitted as {submitted_class.value.upper()}, "
                        f"adopting broker-created protective legs..."
                    )
                    self._insert_oco_order_legs(alpaca_order, fresh_order, trading_order.transaction_id)
                else:
                    logger.debug(f"Skipping OCO leg insertion for order {fresh_order.id}")
                
                # Step 4b: Handle TP/SL if provided (delegate to adjust methods which handle pending triggers)
                if tp_price or sl_price:
                    # Get the transaction for this order
                    if fresh_order.transaction_id:
                        from ...core.models import Transaction
                        transaction = get_instance(Transaction, fresh_order.transaction_id)
                        if transaction:
                            # Update transaction TP/SL values if provided
                            if tp_price:
                                transaction.take_profit = tp_price
                            if sl_price:
                                transaction.stop_loss = sl_price
                            update_instance(transaction)
                            
                            # Create TP/SL orders using adjust_tp_sl (avoids code duplication)
                            # The skip logic in adjust_tp_sl will prevent redundant calls if caller calls again
                            if tp_price and sl_price:
                                logger.debug(f"Creating TP/SL orders for transaction {transaction.id} via adjust_tp_sl")
                                self.adjust_tp_sl(transaction, tp_price, sl_price, source="initial_setup")
                            elif tp_price:
                                logger.debug(f"Creating TP order for transaction {transaction.id} via adjust_tp")
                                self.adjust_tp(transaction, tp_price, source="initial_setup")
                            elif sl_price:
                                logger.debug(f"Creating SL order for transaction {transaction.id} via adjust_sl")
                                self.adjust_sl(transaction, sl_price, source="initial_setup")
                        else:
                            logger.warning(f"Transaction {fresh_order.transaction_id} not found for setting TP/SL")
                    else:
                        logger.warning(f"Order {fresh_order.id} has no transaction_id, cannot set TP/SL")
                
                return fresh_order
            else:
                logger.error(f"Could not find order {trading_order.id} in database to update")
                return None
                    
        except Exception as e:
            logger.error(f"Error submitting order {trading_order} to Alpaca: {e}", exc_info=True)
            
            # Log activity with actual error details
            try:
                from ...core.db import log_activity
                from ...core.types import ActivityLogSeverity, ActivityLogType
                
                error_message = str(e)
                activity_data = {
                    "order_id": trading_order.id,
                    "symbol": trading_order.symbol,
                    "side": trading_order.side.value if hasattr(trading_order.side, 'value') else str(trading_order.side),
                    "quantity": trading_order.quantity,
                    "order_type": trading_order.order_type.value if hasattr(trading_order.order_type, 'value') else str(trading_order.order_type),
                    "error": error_message
                }
                
                if trading_order.transaction_id:
                    activity_data["transaction_id"] = trading_order.transaction_id
                
                # Get expert_id from transaction if available
                expert_id = None
                if trading_order.transaction_id:
                    from ...core.models import Transaction
                    transaction = get_instance(Transaction, trading_order.transaction_id)
                    if transaction:
                        expert_id = transaction.expert_id
                
                log_activity(
                    severity=ActivityLogSeverity.FAILURE,
                    activity_type=ActivityLogType.ORDER_SUBMITTED,
                    description=f"Failed to submit {trading_order.side.value if hasattr(trading_order.side, 'value') else str(trading_order.side)} order for {trading_order.symbol}: {error_message[:100]}",
                    data=activity_data,
                    source_account_id=self.id,
                    source_expert_id=expert_id
                )
            except Exception as log_error:
                logger.warning(f"Failed to log order submission error to activity log: {log_error}")
            
            # Step 4: broker-agnostic error handling (classify + retry-as-market on a
            # breached stop + mark ERROR with the reason recorded in comment). Centralized
            # in AccountInterface so the stop-breach retry isn't Alpaca-specific.
            if trading_order.id:
                return self._handle_order_submit_error(trading_order, e)
            logger.warning("Cannot mark order as ERROR - order has no ID")
            return None

    @alpaca_api_retry
    def modify_order(self, order_id: str, trading_order: TradingOrder):
        """
        Modify an existing order in Alpaca.
        
        Note: Alpaca's replace_order_by_id() replaces an order by canceling the existing one
        and creating a new one with the updated parameters.
        
        Args:
            order_id (str): The ID of the order to modify.
            trading_order (TradingOrder): The new order details.
            
        Returns:
            TradingOrder: The modified order if successful, None if an error occurs.
        """
        try:
            # Round price fields to Alpaca's grid: an option contract is on the cent grid at every
            # price (42210000), an equity keeps 4 decimals below $1.
            if getattr(trading_order, 'asset_class', None) == CoreAssetClass.OPTION:
                # Same direction rule as submission: an MLEG net (no contract) rounds up.
                up = (not getattr(trading_order, 'contract_symbol', None)
                      or trading_order.side == OrderDirection.BUY)
                limit_price = self._round_option_limit(trading_order.limit_price, up=up) if trading_order.limit_price is not None else None
                stop_price = self._round_option_limit(trading_order.stop_price, up=up) if trading_order.stop_price is not None else None
            else:
                limit_price = self._round_price(trading_order.limit_price, trading_order.symbol) if trading_order.limit_price is not None else None
                stop_price = self._round_price(trading_order.stop_price, trading_order.symbol) if trading_order.stop_price is not None else None
            
            # Map good_for to TimeInForce enum if provided
            time_in_force = None
            if trading_order.good_for:
                good_for_value = trading_order.good_for.lower()
                tif_map = {
                    'day': TimeInForce.DAY,
                    'gtc': TimeInForce.GTC,
                    'opg': TimeInForce.OPG,
                    'ioc': TimeInForce.IOC,
                    'fok': TimeInForce.FOK,
                    'cls': TimeInForce.CLS,
                }
                time_in_force = tif_map.get(good_for_value, TimeInForce.GTC)

            # Alpaca's replace schema types qty as int and documents that fractional
            # quantities cannot be changed. Omitting qty preserves the broker's exact
            # fractional quantity. A resize must be implemented as cancel + new order;
            # it must never be silently rounded here.
            replacement_quantity = trading_order.quantity
            if (replacement_quantity is not None
                    and not float(replacement_quantity).is_integer()):
                replacement_quantity = None
                time_in_force = TimeInForce.DAY
            
            # Validate order has ID
            if not trading_order.id:
                raise ValueError(f"Order must be saved to database before modification (missing ID)")
            
            # Create ReplaceOrderRequest using order ID (already unique, no need to regenerate)
            replace_request = ReplaceOrderRequest(
                qty=replacement_quantity,
                time_in_force=time_in_force,
                limit_price=limit_price,
                stop_price=stop_price,
                client_order_id=str(trading_order.id)
            )
            
            # Alpaca uses replace_order_by_id() method
            order = self.client.replace_order_by_id(
                order_id=order_id,
                order_data=replace_request
            )
            
            logger.info(f"Modified Alpaca order: {order.id}")
            return self.alpaca_order_to_tradingorder(order)
        except Exception as e:
            logger.error(f"Error modifying Alpaca order {order_id}: {e}", exc_info=True)
            return None

    @alpaca_api_retry
    def get_order(self, order_id: str):
        """
        Retrieve a specific order by its ID.
        
        Args:
            order_id (str): The ID of the order to retrieve.
            
        Returns:
            TradingOrder: The requested order if found, None if an error occurs.
        """
        try:
            order = self.client.get_order_by_id(order_id)
            #logger.debug(f"Fetched Alpaca order: {order.id}")
            return self.alpaca_order_to_tradingorder(order)
        except Exception as e:
            logger.error(f"Error fetching Alpaca order {order_id}: {e}", exc_info=True)
            return None

    @alpaca_api_retry
    def cancel_order(self, order_id: str):
        """
        Cancel an existing order.
        
        Args:
            order_id (str): Either our database order ID or broker_order_id (UUID).
                           If it's a UUID (contains dashes), it's treated as broker_order_id.
                           Otherwise, it's treated as database order ID.
            
        Returns:
            bool: True if cancellation was successful, False otherwise.
        """
        try:
            # Determine if order_id is a broker_order_id (UUID) or database ID
            if '-' in str(order_id):
                # It's a broker_order_id (UUID format)
                broker_order_id = str(order_id)
                # Look up database order by broker_order_id
                with Session(get_db().bind) as session:
                    statement = select(TradingOrder).where(TradingOrder.broker_order_id == broker_order_id)
                    db_order = session.exec(statement).first()
                    if db_order:
                        db_order_id = db_order.id
                    else:
                        logger.warning(f"Order with broker_order_id {broker_order_id} not found in database, attempting cancellation anyway")
                        db_order_id = None
            else:
                # It's a database order ID
                db_order_id = int(order_id)
                db_order = get_instance(TradingOrder, db_order_id)
                if not db_order:
                    logger.error(f"Order {order_id} not found in database")
                    return False
                
                if not db_order.broker_order_id:
                    logger.error(f"Order {order_id} has no broker_order_id")
                    return False
                
                broker_order_id = db_order.broker_order_id
            
            # Cancel using the broker's order ID (UUID)
            self.client.cancel_order_by_id(broker_order_id)
            logger.info(f"Cancelled Alpaca order: broker_order_id={broker_order_id}" + 
                       (f", database_id={db_order_id}" if db_order_id else ""))
            
            # Mark the order PENDING_CANCEL — NOT optimistically CANCELED. The cancel
            # has only been *requested*; the account refresh promotes it to CANCELED
            # once the broker confirms (and the qty is actually released). This keeps a
            # dependent replacement (e.g. a trailing-stop OCO swap) waiting until the
            # cancellation is real, instead of firing early and getting rejected.
            if db_order_id:
                db_order = get_instance(TradingOrder, db_order_id)
                if db_order:
                    mark_pending_cancel(db_order)   # status + the moment the cancel was SENT
                    update_instance(db_order)

            return True
        except APIError as e:
            if "pending cancel" in str(e).lower():
                logger.debug(f"Order {order_id} already pending cancel at Alpaca — treating as success")
                return True
            logger.error(f"Error cancelling Alpaca order {order_id}: {e}", exc_info=True)
            return False
        except Exception as e:
            logger.error(f"Error cancelling Alpaca order {order_id}: {e}", exc_info=True)
            return False

    @alpaca_api_retry
    def get_positions(self):
        """
        Retrieve all current positions in the Alpaca account.

        Returns:
            list: A list of position objects if the fetch succeeded (empty list is a REAL flat
            account). None if the fetch itself failed (network/DNS/auth/API error) — distinct
            from a real empty list so callers that gate auto-close logic on "we actually
            confirmed the broker's book" (e.g. ReadOnlyAccountInterface.
            reconcile_externally_closed_transactions, overview._compare_positions_with_broker)
            can skip rather than mistake a fetch failure for a fully-flat account and mass-close
            real open positions. See the 2026-07-03 incident: a transient local DNS outage
            (`getaddrinfo failed` resolving api.alpaca.markets) made this swallow to `[]`, which
            reconcile read as "broker holds nothing" and closed 8 real open transactions in the
            DB while they remained open at the broker the whole time.
        """
        try:
            positions = self.client.get_all_positions()
            logger.debug(f"Listed {len(positions)} Alpaca positions.")
            return [self.alpaca_position_to_position(position) for position in positions]
        except Exception as e:
            logger.error(f"Error listing Alpaca positions: {e}", exc_info=True)
            return None

    def get_available_position_quantity(self, symbol: str) -> float:
        """Broker-side AVAILABLE (not held-for-orders) quantity for ``symbol``.

        Used to confirm a prior order has actually released its qty before a
        cancel-and-replace order is submitted, so the replacement isn't rejected
        with 40310000 "insufficient qty available" and hard-ERRORed — which leaves
        the position with no protective stop.

        This is a FAST override of the interface default: ``get_open_position``
        is ONE targeted call, where the base has to pull the whole book via
        ``get_positions()``. It honours the same contract (see
        ``ReadOnlyAccountInterface.get_available_position_quantity``) and in
        particular NEVER RETURNS ``None``: ``None`` is the caller's "unknown → do
        NOT block" value, so every case where we cannot get a real answer —
        including the 404 Alpaca raises when the account holds nothing in the
        symbol, and any network failure — is reported as ``0.0``. That DEFERS the
        replacement (it stays WAITING_TRIGGER and the next refresh retries)
        instead of submitting it blind into a certain rejection.

        Returns the absolute quantity (a short reports negative; the buy-to-cover
        replacement needs the magnitude).
        """
        try:
            position = self.client.get_open_position(to_alpaca_symbol(symbol))
        except Exception as e:
            # Includes the 404 "position does not exist" — the broker holds
            # nothing, so nothing is available — and any transport failure.
            logger.debug(
                f"[Account {self.id}] get_available_position_quantity({symbol}): "
                f"get_open_position failed ({e}); reporting 0 available "
                f"(defer, retry next refresh)"
            )
            return 0.0
        # qty_available is the number Alpaca actually enforces; qty is the fallback
        # for the (unexpected) case where it is absent — the broker has confirmed
        # it HOLDS the shares and only the encumbrance is unknown.
        for field in ("qty_available", "qty"):
            raw = getattr(position, field, None)
            if raw is None:
                continue
            try:
                return abs(float(raw))
            except (TypeError, ValueError):
                logger.warning(
                    f"[Account {self.id}] position {symbol}.{field}={raw!r} is not numeric"
                )
        logger.warning(
            f"[Account {self.id}] position {symbol} publishes no usable quantity; "
            f"reporting 0 available (defer, retry next refresh)"
        )
        return 0.0

    def invalidate_balance_cache(self) -> None:
        """Invalidate the balance cache so the next call fetches a fresh value."""
        with self._balance_cache_lock:
            self._balance_cache_time = 0.0
        # The snapshot carries the SAME buying_power / cash / equity off the SAME
        # get_account() call, so anything that stales the balance stales it too --
        # otherwise the next TradeActions.increase_instrument_share would size
        # against pre-trade buying power for up to a full TTL.
        self.clear_account_snapshot_cache()
        logger.debug("Balance cache invalidated")

    def get_balance(self) -> Optional[float]:
        """
        Get the current account balance/equity from Alpaca.

        Caches the result for 5 seconds. On fetch failure, waits 10 seconds and
        retries once. If the retry also fails, returns the last cached value (if
        any) and logs a warning.

        Returns:
            Optional[float]: The current account equity if available, None if error occurred
        """
        # Serve from cache if still fresh
        with self._balance_cache_lock:
            if self._balance_cache is not None and (time.time() - self._balance_cache_time) < self._BALANCE_CACHE_TTL:
                logger.debug(f"Alpaca account balance (cached): ${self._balance_cache}")
                return self._balance_cache

        def _fetch() -> Optional[float]:
            account = self.client.get_account()
            if account and hasattr(account, 'equity'):
                return float(account.equity)
            logger.warning("No equity field found in Alpaca account info")
            return None

        try:
            balance = _fetch()
            if balance is not None:
                with self._balance_cache_lock:
                    self._balance_cache = balance
                    self._balance_cache_time = time.time()
                logger.debug(f"Alpaca account balance: ${balance}")
                return balance
        except Exception as e:
            logger.warning(f"get_balance first attempt failed: {e}. Waiting 10s before retry.")

        # First attempt failed — wait 10 s then retry once
        time.sleep(10.0)
        try:
            balance = _fetch()
            if balance is not None:
                with self._balance_cache_lock:
                    self._balance_cache = balance
                    self._balance_cache_time = time.time()
                logger.info(f"Alpaca account balance (after retry): ${balance}")
                return balance
        except Exception as e:
            logger.warning(f"get_balance retry also failed: {e}. Returning cached value if available.", exc_info=True)

        # Both attempts failed — return stale cache if we have one
        with self._balance_cache_lock:
            cached = self._balance_cache
        if cached is not None:
            logger.warning(f"Returning stale cached balance ${cached} after fetch failures")
        return cached

    @alpaca_api_retry
    def get_account_info(self):
        """
        Retrieve current account information from Alpaca.
        
        Returns:
            object: Account information if successful, None if an error occurs.
        """
        if not self._check_authentication():
            return None
            
        try:
            account = self.client.get_account()
            logger.debug("Fetched Alpaca account info.")
            return account
        except Exception as e:
            logger.error(f"Error fetching Alpaca account info: {e}", exc_info=True)
            return None

    def get_broker_balances(self):
        """Alpaca's own ``TradeAccount`` money fields, raw names and values, for the
        Overview widget (``broker_balances.ALPACA_FIELDS``).

        Calls ``client.get_account()`` directly -- not ``get_account_info()``, which turns
        a failure into ``None`` -- and bypasses the 5 s snapshot cache: this is a person
        asking what the broker says NOW. Read-only. Raises ``BrokerBalancesError``
        (redacted: no key, no secret).
        """
        from .broker_balances import (
            BrokerBalancesError, alpaca_rows, raise_redacted, redact_error_text, sensitive_values,
        )
        values = sensitive_values(self.settings)
        if not self._check_authentication():
            raise BrokerBalancesError(redact_error_text(
                f'not authenticated with Alpaca: {self._authentication_error}', values))
        try:
            account = self.client.get_account()
        except Exception as e:
            raise_redacted(self.id, e, str(e).strip() or 'the broker gave no reason', values)
        if account is None:
            raise BrokerBalancesError('Alpaca returned no account object')
        return alpaca_rows(account)

    def get_account_snapshot(self) -> AccountSnapshot:
        """Broker-agnostic cash / equity / buying-power view of this Alpaca account.

        Overrides the tolerant base probe because Alpaca needs a SECOND endpoint
        (get_account_configurations) for the fractional-trading capability, which
        the base must not call. Every money field on the pydantic TradeAccount is
        Optional[str] -- including multiplier ("1"/"2"/"4") -- so everything goes
        through float().

        Returns an ALL-None AccountSnapshot (never None) when get_account_info()
        returns None on auth failure: the type stays stable and the caller must
        refuse to plan rather than substitute zeros.

        CACHED for _ACCOUNT_SNAPSHOT_CACHE_TTL (5 s). Those two endpoints are the
        cost of reading equity, and _validate_position_size_limits reads equity on
        every market-order validation, so a basket used to pay two REST round trips
        per order. The window is deliberately tiny because this is money -- see
        _ACCOUNT_SNAPSHOT_CACHE_TTL -- and it is dropped outright by
        invalidate_balance_cache() after every submission, so the one event that
        moves these numbers discontinuously never waits it out.

        A FAILED read is NOT cached: caching the all-None snapshot would keep a
        recovered account looking dead for the rest of the window.
        """
        cached_entry = getattr(self, '_account_snapshot_cache', None)
        if cached_entry is not None:
            fetched_at, cached = cached_entry
            if (time.time() - fetched_at) < self._ACCOUNT_SNAPSHOT_CACHE_TTL:
                logger.debug(f"[Account {self.id}] Account snapshot served from cache")
                return cached
            self._account_snapshot_cache = None

        info = self.get_account_info()
        if info is None:
            logger.error(f"[Account {self.id}] get_account_info() returned None -- empty snapshot")
            return AccountSnapshot()

        def _f(name: str) -> Optional[float]:
            val = getattr(info, name, None)
            if val is None:
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                logger.warning(f"[Account {self.id}] TradeAccount.{name}={val!r} is not numeric")
                return None

        multiplier = _f('multiplier')
        equity = _f('equity')

        # TradeAccount carries no fractional flag; AccountConfiguration does.
        # A failure here must not lose the balances we already have.
        #
        # This flag stays BOOLEAN, not tri-state, on purpose. "Couldn't ask" and "known
        # not fractional" are collapsed to False because the only defensible handling of
        # an unknown is the same as False -- and the failure is one-directional: a
        # degraded read can only SUPPRESS fractional sizing (a smaller, always-legal
        # whole-share order), never wrongly enable it. Fractional also requires the
        # per-symbol `fractionable` flag from get_symbol_margin_info(), an independent
        # read from a different endpoint, so this is not a single point of truth. What
        # a tri-state would really have bought is visibility, and that is what the
        # WARNING below gives -- a silent debug line was the actual defect.
        supports_fractional = False
        try:
            supports_fractional = bool(getattr(self.client.get_account_configurations(),
                                               'fractional_trading', False))
        except Exception as e:
            # alpaca-py's AccountConfiguration model requires dtbp_check/pdt_check with no
            # default; observed live (2026-08-31) failing across ALL 3 dev accounts at once
            # with "2 validation errors ... Field required" even though the raw JSON DOES
            # carry fractional_trading -- the only field this snapshot actually needs. A raw
            # GET to the same endpoint sidesteps the SDK's stricter-than-necessary parse.
            try:
                raw = self.client.get("/account/configurations")
                supports_fractional = bool((raw or {}).get('fractional_trading', False))
                logger.warning(
                    f"[Account {self.id}] Typed account-configurations read failed ({e}); "
                    f"recovered fractional_trading={supports_fractional} via raw fallback"
                )
            except Exception as e2:
                logger.warning(
                    f"[Account {self.id}] Could not read account configurations ({e}), raw "
                    f"fallback also failed ({e2}) — reporting supports_fractional=False; this "
                    f"run will size whole shares even if the account is fractional-capable"
                )

        # ``buying_power`` is the REMAINING stock buying power (what
        # ``get_buying_power`` promises, and what TastyTrade publishes as
        # equity_buying_power). On Alpaca that is ``regt_buying_power``: the Reg-T
        # figure, 2 x (equity - initial_margin) on a 2:1 account, which is what the
        # account can still finance overnight. Alpaca's own ``buying_power`` is the
        # dashboard's "Effective Buying Power" -- an intraday-oriented number that sat
        # at $2,077 on a 2:1 account whose Reg-T power was $869 (2026-09-15, operator:
        # "real BP is the RegT one"). It is kept in ``raw`` for diagnostics only.
        regt_bp = _f('regt_buying_power')
        effective_bp = _f('buying_power')
        if regt_bp is None and effective_bp is not None:
            logger.warning(
                f"[Account {self.id}] TradeAccount published buying_power={effective_bp} but "
                f"no regt_buying_power -- reporting buying power as unknown rather than the "
                f"effective figure")
        snapshot = AccountSnapshot(
            cash=_f('cash'),
            equity=equity,
            net_liquidation=equity,
            buying_power=regt_bp,
            non_marginable_buying_power=_f('non_marginable_buying_power'),
            option_buying_power=_f('options_buying_power'),
            margin_multiplier=multiplier,
            is_margin_account=bool(multiplier is not None and multiplier > 1.0),
            long_market_value=_f('long_market_value'),
            short_market_value=_f('short_market_value'),
            pending_transfer_in=_f('pending_transfer_in'),
            supports_fractional=supports_fractional,
            raw={'account_number': getattr(info, 'account_number', None),
                 'status': str(getattr(info, 'status', None)),
                 # Alpaca's effective / day-trading figures, for diagnostics only --
                 # NOT the remaining buying power the platform sizes and displays with.
                 'effective_buying_power': effective_bp,
                 'daytrading_buying_power': _f('daytrading_buying_power')},
        )
        self._account_snapshot_cache = (time.time(), snapshot)
        return snapshot

    def clear_account_snapshot_cache(self) -> None:
        """Drop the cached account snapshot so the next call refetches.

        The companion to _ACCOUNT_SNAPSHOT_CACHE_TTL, mirroring
        clear_margin_info_cache(). The TTL alone is not enough: the account object
        lives for the whole PROCESS, and the moment these numbers change
        discontinuously is a submission of our own, which must not be allowed to
        read pre-trade buying power for the rest of the window. Called by
        invalidate_balance_cache() (i.e. after every submit) and available for an
        explicit user Refresh.
        """
        self._account_snapshot_cache = None
        logger.debug(f"[Account {self.id}] Cleared cached account snapshot")

    def _get_market_hours_impl(self, now: datetime) -> MarketHours:
        """US equity regular-session hours, from Alpaca's own clock.

        THE OVERRIDE POINT, per contract 1.4. `get_market_hours()` and
        `is_market_open()` are concrete, cached and effectively final on
        ReadOnlyAccountInterface and are NOT overridden here. Caching, session-boundary
        expiry and the explicit cache-clearing entry point are all provided by
        `ReadOnlyAccountInterface.get_market_hours()`, which also wraps this method in
        try/except so it can never raise out of a page render.

        `now` is injected and tz-aware, and this method MUST use it rather than reading
        a clock of its own -- `now=` is the canonical clock-freeze seam for tests.

        `TradingClient.get_clock()` (alpaca/trading/client.py:422) returns
        `Clock(timestamp, is_open, next_open, next_close)` (models.py:348-362); all four
        fields are REQUIRED and non-Optional, so they are read directly rather than
        through `getattr(..., None)` defaults.

        `is_open` covers the REGULAR session only -- user decision D4. Alpaca still
        ACCEPTS a DAY market order outside it and queues it to the next open
        (alpaca/trading/enums.py:237), so this seam answers "submit now?", not "can I
        trade at all?".

        Field mapping (contract 1.5). `close_at` is always `clock.next_close`. `open_at`
        is `clock.next_open` ONLY while the market is closed -- where contract 1.1
        requires `open_at == next_open` -- and is None while it is open, because `Clock`
        does not publish the CURRENT session's start and `next_open` is then TOMORROW's
        opening bell. It is left None, never guessed and never fetched from /calendar.
        `status` stays None: Alpaca publishes no status word, and `status` is a
        display-only echo of the broker's own vocabulary.

        On ANY failure (no credentials, clock error, empty response) this returns
        `dataclasses.replace(super()._get_market_hours_impl(now), detail=<reason>)` --
        the shared offline NYSE calendar in `ba2_common.core.market_calendar`, tagged
        with why we are on it. It calls `super()._get_market_hours_impl(now)` and NEVER
        the public template method on super, which is what calls THIS one -- delegating
        to it from here is infinite recursion. The source is deliberately NOT forced to
        `fallback` -- when the offline calendar is dead too, super returns
        `MARKET_HOURS_SOURCE_UNAVAILABLE` and that honest "we do not know" must survive
        to the UI instead of being flattened into "closed".
        """
        if not self._check_authentication():
            logger.warning(
                f"[Account {self.id}] Not authenticated — market hours fall back to the "
                f"shared offline NYSE calendar")
            return replace(super()._get_market_hours_impl(now),
                           detail="Alpaca account is not authenticated")

        try:
            clock = self.client.get_clock()
        except Exception as e:
            logger.warning(
                f"[Account {self.id}] get_clock() failed: {e} — market hours fall back to "
                f"the shared offline NYSE calendar")
            return replace(super()._get_market_hours_impl(now),
                           detail=f"Alpaca get_clock() failed: {e}")
        if clock is None:
            logger.warning(
                f"[Account {self.id}] get_clock() returned nothing — market hours fall back "
                f"to the shared offline NYSE calendar")
            return replace(super()._get_market_hours_impl(now),
                           detail="Alpaca get_clock() returned nothing")

        is_open = bool(clock.is_open)
        next_open = _to_market_utc(clock.next_open)
        next_close = _to_market_utc(clock.next_close)
        hours = MarketHours(
            is_open=is_open,
            open_at=(None if is_open else next_open),
            close_at=next_close,
            next_open=next_open,
            next_close=next_close,
            source=MARKET_HOURS_SOURCE_BROKER,
            status=None,
            detail=None,
            as_of=_to_market_utc(clock.timestamp),
        )
        logger.debug(
            f"[Account {self.id}] Market {'OPEN' if is_open else 'CLOSED'} per Alpaca "
            f"(open_at={hours.open_at}, close_at={hours.close_at})")
        return hours

    @alpaca_api_retry
    def _fetch_all_assets(self) -> List[Asset]:
        """The whole ACTIVE US-equity universe in ONE /assets call (~11k rows).

        Alpaca DOES have a bulk asset endpoint: `TradingClient.get_all_assets`
        (alpaca/trading/client.py:376-397) with `GetAssetsRequest`
        (alpaca/trading/requests.py:127-141). The comment that used to sit in this file
        claiming otherwise is what made a cold basket cost one HTTP call per symbol.

        Decorated with @alpaca_api_retry because it is ONE request whose 429 is worth
        waiting out. The per-symbol path in _load_assets deliberately is NOT: it swallows
        each symbol's exception so one bad ticker never aborts the basket, so the
        decorator would never see anything to retry there.
        """
        return self.client.get_all_assets(
            GetAssetsRequest(asset_class=AssetClass.US_EQUITY, status=AssetStatus.ACTIVE))

    def _load_assets(self, symbols: List[str]) -> Dict[str, Asset]:
        """Raw `Asset` rows for `symbols`, cached, bulk-fetched when that is cheaper.

        Args:
            symbols: symbols to describe; blanks are dropped and duplicates collapsed.

        Returns:
            Dict[str, Asset]: keyed by NORMALISED symbol (.strip().upper()). A symbol the
            broker cannot describe is OMITTED, never defaulted -- one symbol's failure
            never aborts the basket.
        """
        if not self._check_authentication():
            return {}

        now = time.time()
        cache = self._asset_cache
        out: Dict[str, Asset] = {}
        missing: List[str] = []
        seen = set()
        for raw_symbol in symbols:
            symbol = (raw_symbol or '').strip().upper()
            if not symbol or symbol in seen:
                continue
            seen.add(symbol)
            entry = cache.get(symbol)
            if entry is not None and (now - entry[0]) >= self._ASSET_CACHE_TTL:
                logger.debug(f"[Account {self.id}] Asset facts for {symbol} expired; refetching")
                entry = None
            if entry is not None:
                out[symbol] = entry[1]
            else:
                missing.append(symbol)

        if not missing:
            return out

        if len(missing) >= self._BULK_ASSET_FETCH_THRESHOLD:
            try:
                universe = self._fetch_all_assets()
            except Exception as e:
                logger.warning(
                    f"[Account {self.id}] Bulk /assets fetch failed ({e}); falling back to "
                    f"{len(missing)} per-symbol lookups")
                universe = None
            if universe is not None:
                wanted = set(missing)
                resolved = 0
                for asset in universe:
                    sym = from_alpaca_symbol((getattr(asset, 'symbol', '') or '').strip().upper())
                    if sym in wanted:
                        cache[sym] = (now, asset)
                        out[sym] = asset
                        resolved += 1
                logger.debug(
                    f"[Account {self.id}] Bulk /assets resolved {resolved}/{len(missing)} "
                    f"requested symbols in one call")
                missing = [s for s in missing if s not in out]
                if missing:
                    # The bulk list is ACTIVE US EQUITY only, so anything else has to be
                    # asked for individually or it silently vanishes from the basket.
                    logger.warning(
                        f"[Account {self.id}] {len(missing)} symbol(s) absent from the active "
                        f"US-equity universe; asking per symbol: {', '.join(missing[:10])}")

        for symbol in missing:
            try:
                asset = self.client.get_asset(to_alpaca_symbol(symbol))
            except Exception as e:
                logger.warning(f"[Account {self.id}] get_asset({symbol}) failed: {e}")
                continue
            if asset is None:
                logger.warning(f"[Account {self.id}] get_asset({symbol}) returned nothing")
                continue
            cache[symbol] = (now, asset)
            out[symbol] = asset

        return out

    def get_fractionability(self, symbols: List[str]) -> Dict[str, bool]:
        """Which of these symbols Alpaca will trade in fractional quantities.

        ALPACA-INTERNAL (contract 1.10). Nothing outside this class calls it; the
        cross-broker eligibility channel is `MarginInfo.fractionable`, which this
        adapter populates in get_symbol_margin_info() below.

        Reads `Asset.fractionable` (alpaca/trading/models.py:65 -- REQUIRED, non-Optional)
        through the shared asset cache, so this costs nothing extra when
        get_symbol_margin_info() has already run for the same basket. Because the field
        is non-Optional, a PRESENT entry in the returned dict is always a real broker
        answer -- which is why a plain `Dict[str, bool]` is honest here.

        Args:
            symbols: symbols to describe; blanks dropped, duplicates collapsed.

        Returns:
            Dict[str, bool]: keyed by normalised symbol. A symbol the broker cannot
            describe is OMITTED, and the caller MUST treat that absence as UNKNOWN
            rather than as False -- a fabricated False makes the dry run promise a
            whole-share rounding that will not happen, and a fabricated True promises a
            fraction the broker then refuses.
        """
        return {symbol: bool(asset.fractionable)
                for symbol, asset in self._load_assets(symbols).items()}

    def get_symbol_margin_info(self, symbols: List[str]) -> Dict[str, MarginInfo]:
        """Per-symbol margin / fractionability metadata for buying-power sizing.

        The `Asset` rows come from _load_assets(), which serves a cold basket with ONE
        bulk /assets call and a warm one from cache -- so passing the whole basket at
        once is both allowed and much cheaper than symbol-by-symbol calls.

        Alpaca's Asset exposes no INITIAL margin field, only
        maintenance_margin_requirement (a percentage, e.g. 30.0), so the initial
        rate is DERIVED from three facts:

          * marginable -> 0.5 (Reg-T), otherwise 1.0;
          * but only where the ACCOUNT can borrow: at multiplier 1 (cash /
            limited-margin, or a margin account under $2,000 equity)
            buying_power == cash, so the rate is 1.0 for every symbol;
          * floored by maintenance_margin_requirement / 100 -- an initial
            requirement below the maintenance requirement is not a thing.

        The maintenance number is also reported separately as
        maintenance_margin_rate. Then bp_factor = initial_rate * account
        multiplier -- 1.0 for an ordinary marginable symbol and 2.0 for a
        non-marginable one in a 2:1 account, and 1.0 for everything at 1x.

        The multiplier is read from get_account_info() (ONE get_account() call),
        not from get_account_snapshot(), which would add a get_account_configurations()
        round-trip for a fractional flag this method does not use. It is read
        fresh on every call and re-applied to cached entries, because Alpaca
        moves an account between 1/2/4 and this process is long-lived; only the
        Asset facts, which do not change intraday, are actually cached.

        `MarginInfo.fractionable` is TRI-STATE, Optional[bool] (contract 1.2), and is
        the ONE cross-chunk carrier of per-symbol fractional eligibility.
        `Asset.fractionable` is a REQUIRED non-Optional bool, so where there IS an
        Asset the answer is a real True/False and is written as `bool(asset.fractionable)`
        -- NEVER `bool(getattr(asset, 'fractionable', False))`, whose default silently
        turns "the attribute was missing" into "the broker said no". Any MarginInfo ever
        built here WITHOUT an Asset behind it (a future precheck-sourced entry) must pass
        `fractionable=None`.

        A symbol the broker cannot describe is OMITTED, never defaulted here --
        the caller falls back to the conservative bp_factor = account multiplier, and
        the allocation engine reads the absent key as `m is None`, i.e. unknown
        eligibility. One symbol's failure never aborts the batch.
        """
        if not self._check_authentication():
            return {}

        info = self.get_account_info()
        multiplier = self._safe_float(getattr(info, 'multiplier', None)) if info is not None else None
        if multiplier is None:
            logger.warning(f"[Account {self.id}] No account multiplier -- cannot size bp_factor")
            return {}

        cache = self._margin_info_cache
        now = time.time()
        out: Dict[str, MarginInfo] = {}
        needs_asset: List[str] = []
        pending = set()
        for raw_symbol in symbols:
            symbol = (raw_symbol or '').strip().upper()
            if not symbol:
                continue

            entry = cache.get(symbol)
            if entry is not None and (now - entry[0]) >= self._MARGIN_INFO_CACHE_TTL:
                logger.debug(f"[Account {self.id}] Margin info for {symbol} expired; refetching")
                entry = None
                # Drop the Asset it was derived from as well. The whole point of the
                # expiry is to re-ask the broker; a still-fresh cached Asset would rebuild
                # the identical MarginInfo from the identical stale facts.
                self._asset_cache.pop(symbol, None)
            if entry is not None:
                fetched_at, cached = entry
                # Only the Asset facts are cached; bp_factor is re-derived from the
                # multiplier read on THIS call. The None guard keeps an entry from a
                # future non-asset source (a precheck, whose bp_factor the broker
                # measured and which carries no initial rate to multiply) out of the
                # REPRICING -- the entry is still returned as-is.
                rate = cached.initial_margin_rate
                if rate is not None and cached.bp_factor != rate * multiplier:
                    cached = replace(cached, bp_factor=rate * multiplier)
                    cache[symbol] = (fetched_at, cached)
                out[symbol] = cached
                continue

            if symbol not in pending:
                pending.add(symbol)
                needs_asset.append(symbol)

        assets = self._load_assets(needs_asset) if needs_asset else {}
        for symbol in needs_asset:
            asset = assets.get(symbol)
            if asset is None:
                # _load_assets already logged why. OMITTED, never defaulted -- and
                # never fabricated as fractionable=False, which would tell the engine
                # the broker said no when it said nothing at all.
                continue

            marginable = bool(getattr(asset, 'marginable', False))
            maint = self._safe_float(getattr(asset, 'maintenance_margin_requirement', None))
            # `Asset.marginable` describes the SECURITY, not the ACCOUNT. Alpaca reports
            # multiplier="1" for cash and limited-margin accounts (and drops a margin
            # account to 1 while its equity is under $2,000); there buying_power == cash
            # and nothing is lent, so Reg-T's 50% does not apply to ANY symbol and the
            # effective initial requirement is 100%. Without the multiplier gate the
            # asset-sourced answer was HALF the conservative fallback that is used when
            # the lookup fails -- more information made the plan bigger, which is the
            # wrong direction for a feasibility guard.
            initial_rate = 0.5 if (marginable and multiplier > 1.0) else 1.0
            # An initial requirement below the MAINTENANCE requirement is not a thing:
            # Alpaca publishes 30/50/75/100 per name and still flags hard-to-margin
            # names marginable, so the derived Reg-T rate is floored by it.
            if maint is not None:
                initial_rate = max(initial_rate, maint / 100.0)
            margin_info = MarginInfo(
                symbol=symbol,
                bp_factor=initial_rate * multiplier,
                marginable=marginable,
                # REQUIRED non-Optional field (models.py:65) -- read it directly. A
                # getattr default here is the failure-becomes-False antipattern.
                fractionable=bool(asset.fractionable),
                # Alpaca's own "some Assets are not tradable with Alpaca ... marked
                # with the flag tradable=false" (models.py:34-36, 61). REQUIRED and
                # non-Optional there too, so it is read directly for the same reason.
                # An order on one of these is refused every time, and until the
                # allocation pre-submit check existed nothing here ever asked.
                tradable=bool(asset.tradable),
                min_order_size=self._safe_float(getattr(asset, 'min_order_size', None)),
                min_trade_increment=self._safe_float(getattr(asset, 'min_trade_increment', None)),
                initial_margin_rate=initial_rate,
                maintenance_margin_rate=(maint / 100.0) if maint is not None else None,
                source=MARGIN_SOURCE_ASSET,
            )
            cache[symbol] = (now, margin_info)
            out[symbol] = margin_info

        return out

    def preview_fractional_submission(self, symbol: str, quantity: float,
                                      order_type: Any = CoreOrderType.MARKET,
                                      use_complex_order: bool = False) -> FractionalPreview:
        """What Alpaca would do with this quantity, computed BEFORE anything is sent.

        ALPACA-INTERNAL (contract 1.10). There is no interface default for this and no
        `getattr` guard is needed anywhere, because nothing outside AlpacaAccount calls
        it. The cross-broker eligibility channel is `MarginInfo.fractionable`.

        The allocation dry run's window into the submission path: it calls the same
        `plan_fractional_submission()` that `_submit_order_impl` calls, so a row the
        wizard reports as "2.5 shares" cannot come back as a silently CANCELED order.

        The one fact this knows and the submission path does not is the broker's
        per-symbol `Asset.fractionable` flag, read through the shared asset cache
        (`get_fractionability`, one bulk call for a whole basket). A symbol the broker
        cannot describe yields ``fractionable=None`` -- UNKNOWN, never coerced to False.

        Args:
            symbol: the instrument; normalised here (.strip().upper()).
            quantity: the quantity as sized, fractional or not. Shares, never dollars.
            order_type: the core OrderType enum, or its lower-case string value.
            use_complex_order: True when the wash-trade escape will re-class the request
                as BRACKET/OTO, which refuses fractions even on a market order.

        Returns:
            FractionalPreview: the outcome, the quantity that would really trade, and the
            sentence to show the operator.
        """
        if hasattr(order_type, 'value'):
            order_type_value = str(order_type.value).lower()
        else:
            order_type_value = str(order_type).lower()
        normalised = (symbol or '').strip().upper()
        fractionable = self.get_fractionability([normalised]).get(normalised)
        return plan_fractional_submission(
            normalised, quantity, order_type_value,
            use_complex_order=use_complex_order, fractionable=fractionable)

    def clear_asset_cache(self) -> None:
        """Drop every cached raw Asset so the next lookup refetches.

        The EXPLICIT path behind a user's Refresh, for the facts under both
        get_symbol_margin_info() and get_fractionability(). Alpaca revokes marginability
        and fractionability on individual names and this account object lives for the
        whole process, so the automatic _ASSET_CACHE_TTL expiry is not always soon enough.
        """
        count = len(self._asset_cache)
        self._asset_cache = {}
        logger.debug(f"[Account {self.id}] Cleared {count} cached symbol asset entries")

    def clear_margin_info_cache(self) -> None:
        """Drop every cached per-symbol margin fact so the next call refetches.

        The cache expires on its own after _MARGIN_INFO_CACHE_TTL; this is the
        EXPLICIT path, for a user who hits Refresh because they know the broker
        changed something (Alpaca revokes marginability / fractionability on
        individual names, and this account object lives for the whole process).

        Clears the raw Asset cache TOO: the margin entries are a pure derivation of
        those assets, so keeping them would rebuild the identical MarginInfo from the
        identical stale facts and make this a no-op.
        """
        count = len(self._margin_info_cache)
        self._margin_info_cache = {}
        logger.debug(f"[Account {self.id}] Cleared {count} cached symbol margin entries")
        self.clear_asset_cache()

    def _safe_float(self, value: Any) -> Optional[float]:
        """Coerce a broker-supplied number to a plain float, None when not numeric.

        Alpaca types these Optional[str] or Optional[float] depending on the
        field (TradeAccount.multiplier is a string, Asset.min_order_size a float),
        and the value dataclasses only carry floats.
        """
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            logger.warning(f"[Account {self.id}] Non-numeric broker value {value!r}")
            return None

    def _fetch_activities(self, act_type: str,
                          params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """Raw non-trade activities of one type, always a list, [] on failure.

        TradingClient exposes no get_account_activities, so every caller here
        (get_cash_transfers, get_balance_history) goes through the raw REST get()
        and has to normalise the single-object / None responses the same way.
        One activity type failing never aborts the others.
        """
        try:
            raw = self.client.get(f"/account/activities/{act_type}", params or None)
        except Exception as e:
            # Loud: both callers silently degrade (an empty ledger window, a
            # transfer-blind P/L) rather than surfacing this to the user.
            logger.error(f"[Account {self.id}] Could not fetch {act_type} activities: {e}",
                         exc_info=True)
            return []
        if isinstance(raw, list):
            return raw
        return [raw] if raw else []

    #: Pages of 100 FILL activities read at most when looking for an external close: enough for
    #: months of this platform's trading, and a hard stop so a lookup can never loop.
    CLOSING_FILL_MAX_PAGES = 20

    def get_closing_fill(self, symbol: str, side, quantity: float,
                         since: Optional[datetime]) -> Optional[Tuple[float, datetime]]:
        """The Alpaca FILL activities on ``side`` that closed ``quantity`` of ``symbol`` after
        ``since``: ``(quantity-weighted average price, time of the last fill)``, or None.

        Fills are taken oldest first from ``since`` (the transaction's open) until they cover
        ``quantity``: the first closing fills after the entry are the ones that closed it, and
        partial fills of one order arrive as separate activities. None when they never cover
        the quantity, or when the activities cannot be read (logged at ERROR); a partly matched
        close is not a price.

        No fill at all may mean the position was BOUGHT OUT, not sold: a cash merger
        (``_cash_merger_close``) is the second source."""
        found, fills_read = self._closing_fill_from_fills(symbol, side, quantity, since)
        if found is not None or not fills_read:
            return found
        return self._cash_merger_close(symbol, side, quantity, since)

    def _closing_fill_from_fills(self, symbol: str, side, quantity: float,
                                 since: Optional[datetime]):
        """``(get_closing_fill's answer from FILL activities, whether they could be read)``."""
        from ba2_common.core.types import OrderDirection
        sides = {"sell", "sell_short"} if side == OrderDirection.SELL else {"buy"}
        params: Dict[str, Any] = {"direction": "asc", "page_size": 100}
        if since is not None:
            params["after"] = since.astimezone(timezone.utc).isoformat()
        qty = value = 0.0
        last_time = None
        for _ in range(self.CLOSING_FILL_MAX_PAGES):
            try:
                page = self.client.get("/account/activities/FILL", params)
            except Exception as e:  # noqa: BLE001 -- the REST client raises its own types
                logger.error(f"[Account {self.id}] Could not read FILL activities for "
                             f"{symbol}: {e}", exc_info=True)
                return None, False
            page = page if isinstance(page, list) else ([page] if page else [])
            for act in page:
                if from_alpaca_symbol(act.get("symbol")) != symbol or act.get("side") not in sides:
                    continue
                q = float(act["qty"])
                take = min(q, quantity - qty)
                qty += take
                value += take * float(act["price"])
                last_time = datetime.fromisoformat(
                    str(act["transaction_time"]).replace("Z", "+00:00"))
                if qty >= quantity - 1e-9:
                    return (value / qty, last_time), True
            if len(page) < params["page_size"]:
                return None, True
            params["page_token"] = page[-1]["id"]
        logger.error(f"[Account {self.id}] Closing fill for {symbol} not found within "
                     f"{self.CLOSING_FILL_MAX_PAGES} pages of FILL activities after {since}")
        return None, True

    def _cash_merger_close(self, symbol: str, side, quantity: float,
                           since: Optional[datetime]) -> Optional[Tuple[float, datetime]]:
        """``(cash paid per share, date)`` when ``symbol`` left the account in an all-CASH
        merger after ``since``, else None.

        Alpaca books a buyout as MA activities on one date (prod DSGR, 2026-12-02, "Cash Merger
        $35 per share"): a SHARE leg (``qty`` -4 for a long; its ``price`` is the position's
        COST BASIS, not the payout) and a CASH leg (``net_amount`` 140, no qty). The close price
        is cash / shares. Refused (None) unless the share leg covers ``quantity`` exactly and
        nothing on that date hands shares back -- in a stock or cash-and-stock deal the cash
        alone is not what the position was worth."""
        from ba2_common.core.types import OrderDirection
        params: Dict[str, Any] = {"direction": "asc", "page_size": 100}
        if since is not None:
            params["after"] = since.astimezone(timezone.utc).isoformat()
        acts = [{**a, "symbol": from_alpaca_symbol(a.get("symbol"))} for a in self._fetch_activities("MA", params)]
        # Shares LEAVE the account: negative qty for a long (closed by a SELL), positive for a short.
        leaving = -1.0 if side == OrderDirection.SELL else 1.0
        for share_leg in acts:
            if share_leg.get("symbol") != symbol or share_leg.get("qty") in (None, ""):
                continue
            moved = float(share_leg["qty"])
            if moved * leaving <= 0 or abs(abs(moved) - quantity) > 1e-9:
                continue
            day, desc = share_leg.get("date"), share_leg.get("description")
            same_event = [a for a in acts if a is not share_leg and a.get("date") == day
                          and (a.get("symbol") == symbol or a.get("description") == desc)]
            if any(a.get("qty") not in (None, "") and float(a["qty"]) != 0 for a in same_event):
                logger.error(f"[Account {self.id}] {symbol} left the account in a merger on {day} "
                             f"({desc!r}) that also delivered shares: no cash price")
                return None
            cash = sum(float(a.get("net_amount") or 0) for a in same_event
                       if a.get("symbol") == symbol)
            if cash * leaving >= 0:      # a long is PAID (cash > 0), a short PAYS
                continue
            price = abs(cash) / quantity
            logger.info(f"[Account {self.id}] {symbol}: closed by a cash merger on {day} "
                        f"({desc!r}): {abs(cash)} for {quantity} shares = {price}")
            return price, datetime.fromisoformat(str(day)).replace(tzinfo=timezone.utc)
        return None

    @staticmethod
    def _activity_date(raw):
        try:
            return datetime.fromisoformat(str(raw)[:10]).date()
        except (ValueError, TypeError):
            return None

    def _deposits_and_withdrawals(self, fetch, params: Dict[str, Any]) -> List[CashTransfer]:
        """The CSD / CSW activities ``fetch`` reads, as ``CashTransfer`` rows (see ``get_cash_transfers``)."""
        transfers: List[CashTransfer] = []
        for act_type, event_type in (("CSD", CASH_TRANSFER_DEPOSIT),
                                     ("CSW", CASH_TRANSFER_WITHDRAWAL)):
            for act in fetch(act_type, params):
                event_date = self._activity_date(act.get('date') or act.get('transaction_time'))
                if event_date is None:
                    logger.warning(f"[Account {self.id}] Skipping {act_type} activity "
                                   f"with no usable date: {act}")
                    continue
                amount = self._safe_float(act.get('net_amount'))
                if amount is None:
                    logger.warning(f"[Account {self.id}] Skipping {act_type} activity "
                                   f"with no usable amount: {act}")
                    continue
                external_id = str(act.get('id')
                                  or f"{act_type}:{event_date.isoformat()}:{amount}")
                if external_id.startswith(_DIVIDEND_KEY_PREFIX):
                    # Unreachable with real Alpaca ids (<17 digits>::<uuid>), but
                    # external_id is an UPSERT key: a broker id that shadowed a
                    # synthetic dividend key would silently merge two different
                    # events into one ledger row. Namespace it instead of hoping.
                    external_id = f"{act_type}:{external_id}"
                transfers.append(CashTransfer(
                    external_id=external_id,
                    event_date=event_date,
                    event_type=event_type,
                    amount=amount if event_type == CASH_TRANSFER_DEPOSIT else -abs(amount),
                    symbol=None,
                    description=act.get('description'),
                ))
        return transfers

    def get_cash_transfers_strict(self, start_date=None, end_date=None) -> List[CashTransfer]:
        """The deposits and withdrawals of ``get_cash_transfers`` (no dividends), RAISING when the broker cannot be
        read: [] means there were none."""
        self._require_client()
        params = {key: day.isoformat() for key, day in (("after", start_date), ("until", end_date)) if day}
        return self._deposits_and_withdrawals(self._fetch_activities_strict, params)

    def get_cash_transfers(self, start_date=None, end_date=None) -> List[CashTransfer]:
        """Deposits, withdrawals and dividends over a window, from the activities API.

        Reuses the request idiom of get_balance_history and get_dividends
        (raw REST get() on /account/activities/<TYPE> with after/until), shared
        through _fetch_activities().

        external_id is the (account_id, external_id) idempotency key of
        portfolio_income_event, so it must be stable across re-syncs AND unique
        per event. CSD/CSW activities carry the broker's own id and it is passed
        through verbatim. Dividends carry one too -- Alpaca stamps an id on every
        non-trade activity -- so they are keyed DIV:<activity id>, namespaced so
        a dividend key can never be mistaken for, or collide with, a CSD/CSW id.
        Only when an activity arrives with no id does the synthetic
        DIV:<symbol>:<YYYY-MM-DD> fallback apply; that form cannot separate two
        DIV activities for one payer on one pay date (a special dividend
        alongside the regular one, a correction) and would upsert them into a
        single ledger row.

        event_date is the ACTIVITY date, not the T+1 settled date that
        get_balance_history shifts to. That shift exists to line a transfer up
        with the equity-curve day it moved equity (a P/L attribution concern);
        the ledger instead answers "what money arrived", and the shift target
        depends on which portfolio-history days happen to be in the window, so
        it would make event_date wobble between syncs.

        Signs are only normalised where that cannot destroy information: a CSW
        is forced negative (a WITHDRAWAL is never income, so its sign carries
        nothing), but a CSD keeps the broker's sign, because a NEGATIVE deposit
        is a clawed-back ACH and CashTransfer.is_income's ``amount > 0`` guard
        exists precisely to reject it.

        Returns [] and logs on failure -- this seam does NOT distinguish a broker
        outage from a genuinely empty window.
        """
        if not self._check_authentication():
            return []

        params: Dict[str, Any] = {}
        if start_date:
            params["after"] = start_date.isoformat()
        if end_date:
            params["until"] = end_date.isoformat()

        transfers = self._deposits_and_withdrawals(self._fetch_activities, params)

        for div in self.get_dividends(start_date=start_date, end_date=end_date):
            event_date = self._activity_date(div.get('date'))
            if event_date is None:
                logger.warning(f"[Account {self.id}] Skipping dividend with no usable date: {div}")
                continue
            symbol = div.get('symbol')
            if not symbol:
                # Dropped even when the broker id below could key it: a dividend that
                # names no payer cannot be attributed to an instrument, and the
                # fallback key DIV:None:<date> would be a fabricated identity on an
                # UPSERT column. Loud, never guessed.
                logger.warning(f"[Account {self.id}] Skipping dividend with no payer "
                               f"symbol: {div}")
                continue
            amount = self._safe_float(div.get('amount'))
            if amount is None:
                logger.warning(f"[Account {self.id}] Skipping dividend with no usable "
                               f"amount: {div}")
                continue
            # Prefer the broker's own DIV activity id -- it is the only thing that
            # separates two dividends from one payer on one pay date. The
            # symbol/date form stays as the fallback for an activity that somehow
            # arrives without one.
            div_id = div.get('id')
            external_id = (f"{_DIVIDEND_KEY_PREFIX}{div_id}" if div_id
                           else f"{_DIVIDEND_KEY_PREFIX}{symbol}:{event_date.isoformat()}")
            transfers.append(CashTransfer(
                external_id=external_id,
                event_date=event_date,
                event_type=CASH_TRANSFER_DIVIDEND,
                amount=amount,
                symbol=symbol,
                description=None,
            ))

        logger.debug(f"[Account {self.id}] Retrieved {len(transfers)} cash transfers")
        return transfers

    @alpaca_api_retry
    def symbols_exist(self, symbols: List[str]) -> Dict[str, bool]:
        """
        Check if multiple symbols exist and are tradeable on Alpaca.
        
        Uses Alpaca's get_asset API to verify each symbol exists and is tradeable.
        Share classes are asked in the app's spelling (BRK-B); BRK.B is answered False (core/alpaca_symbols).
        
        Args:
            symbols (List[str]): List of stock symbols to check
        
        Returns:
            Dict[str, bool]: Dictionary mapping each symbol to True if tradeable, False otherwise
        """
        if not self._check_authentication():
            return {symbol: False for symbol in symbols}
        
        results = {}
        
        for symbol in symbols:
            try:
                # No guessing: only the app's own spelling is translated, any other is False
                symbol_upper = symbol.upper()
                
                # Fetch asset info from Alpaca
                asset = self.client.get_asset(to_alpaca_symbol(symbol_upper))
                
                # Check if asset exists and is tradeable
                if asset and hasattr(asset, 'tradable') and asset.tradable:
                    results[symbol] = True
                    logger.debug(f"Symbol {symbol} is tradeable on Alpaca")
                else:
                    results[symbol] = False
                    status = getattr(asset, 'status', 'unknown') if asset else 'not found'
                    logger.debug(f"Symbol {symbol} exists but not tradeable (status: {status})")
                    
            except WrongShareClassSpelling as e:
                results[symbol] = False
                logger.warning(f"[Account {self.id}] {e}")
            except Exception as e:
                # Symbol doesn't exist or API error
                results[symbol] = False
                error_msg = str(e)
                # Don't log full exception for expected "not found" errors
                if '404' in error_msg or 'not found' in error_msg.lower() or 'invalid symbol' in error_msg.lower():
                    logger.debug(f"Symbol {symbol} not found/invalid on Alpaca: {error_msg}")
                else:
                    logger.warning(f"Error checking symbol {symbol} on Alpaca: {e}")
        
        return results

    def get_instrument_current_price(self, symbol_or_symbols, price_type='bid'):
        """The cached price read (base class), with ONE cache entry per symbol on the fmp feed: FMP
        /quote has a last price only, so 'bid'/'mid'/'mark'/... are the same figure and must not each
        cost an FMP request. 'ask' keeps its own key and is refused by the implementation."""
        if price_type != 'ask' and (self.settings.get("data_feed") or "fmp").lower() == "fmp":
            price_type = 'bid'
        return super().get_instrument_current_price(symbol_or_symbols, price_type=price_type)

    def _fmp_current_price(self, symbol_or_symbols):
        """FMP last price(s); None for any symbol FMP did not price (never another source)."""
        single = isinstance(symbol_or_symbols, str)
        symbols = [symbol_or_symbols] if single else list(symbol_or_symbols)
        try:
            prices = fetch_fmp_last_prices(symbols)
        except FMPHermeticViolation:
            raise
        except FMPPriceError as e:
            logger.error(f"[Account {self.id}] FMP price feed unavailable: {e}")
            prices = {}
        except Exception as e:
            logger.error(f"[Account {self.id}] FMP price feed failed for {symbols}: {redact(e)}")
            prices = {}
        if single:
            return prices.get(symbol_or_symbols)
        return {s: prices.get(s) for s in symbols}

    @alpaca_api_retry
    def _get_instrument_current_price_impl(self, symbol_or_symbols, price_type='bid'):
        """
        Internal implementation of price fetching for Alpaca. Supports both single and bulk fetching.
        This is called by the base class get_instrument_current_price() when cache is stale.
        
        Alpaca's API natively supports fetching multiple symbols in a single request via symbol_or_symbols parameter.
        
        Args:
            symbol_or_symbols (Union[str, List[str]]): Single symbol or list of symbols to fetch prices for
            price_type (str): Type of price to return - 'bid', 'ask', or 'avg' (default: 'bid')
                             - 'bid': Use bid price divided by bid size
                             - 'ask': Use ask price divided by ask size
                             - 'avg': Average of bid and ask prices (both adjusted by their sizes)
        
        Returns:
            Union[Optional[float], Dict[str, Optional[float]]]:
                - If symbol_or_symbols is str: Returns Optional[float] (single price or None)
                - If symbol_or_symbols is List[str]: Returns Dict[str, Optional[float]] (symbol -> price mapping)
        """
        feed_setting = (self.settings.get("data_feed") or "fmp").lower()
        feed_names = ("fmp", "delayed_sip", "sip", "iex", "otc")
        if feed_setting not in feed_names:
            raise ValueError(
                f"Unknown Alpaca data_feed {feed_setting!r} (account {self.id}); "
                f"valid values: {', '.join(feed_names)}")

        if feed_setting == "fmp":
            # Real-time FMP /quote LAST price. FMP /quote carries no bid/ask. 'bid' is the
            # interface DEFAULT price_type (every plain get_instrument_current_price(sym) call
            # arrives as 'bid' and means "the price"), so it cannot be refused: it is the last
            # price, like mid/avg/mark/trade. An explicit 'ask' is a quote SIDE we do not have:
            # refused loudly, never answered with a last price or an Alpaca quote.
            if price_type == "ask":
                raise ValueError(
                    f"data_feed 'fmp' cannot serve price_type 'ask': FMP /quote has no ask "
                    f"(account {self.id}). Use the default/'mid'/'mark' for a last price, or "
                    f"switch the account's data_feed to an Alpaca feed.")
            return self._fmp_current_price(symbol_or_symbols)

        if not self._check_authentication():
            # Return appropriate type based on input
            if isinstance(symbol_or_symbols, str):
                return None
            else:
                return {symbol: None for symbol in symbol_or_symbols}
            
        try:
            from alpaca.data.historical import StockHistoricalDataClient
            from alpaca.data.requests import StockLatestQuoteRequest, StockLatestTradeRequest
            from alpaca.data.enums import DataFeed
            # Create data client for market data
            data_client = StockHistoricalDataClient(
                api_key=self.settings["api_key"],
                secret_key=self.settings["api_secret"]
            )

            # Normalize input to list for uniform processing
            is_single_symbol = isinstance(symbol_or_symbols, str)
            symbols_list = [symbol_or_symbols] if is_single_symbol else symbol_or_symbols

            feed_map = {
                "delayed_sip": DataFeed.DELAYED_SIP,
                "sip": DataFeed.SIP,
                "iex": DataFeed.IEX,
                "otc": DataFeed.OTC,
            }
            feed = feed_map[feed_setting]
            # Either spelling is priced: one odd symbol must not cost the whole basket its prices.
            broker_symbols = {s: to_alpaca_symbol(from_alpaca_symbol(s)) for s in symbols_list}

            # Fetch last trade prices — these match what the Alpaca broker displays and are
            # reliable even for thinly traded stocks where bid/ask can be stale.
            trade_request = StockLatestTradeRequest(symbol_or_symbols=list(broker_symbols.values()), feed=feed)
            trades = data_client.get_stock_latest_trade(trade_request)

            # Fetch quotes as fallback for symbols with no trade data
            quote_request = StockLatestQuoteRequest(symbol_or_symbols=list(broker_symbols.values()), feed=feed)
            quotes = data_client.get_stock_latest_quote(quote_request)

            def get_trade_price(symbol):
                """Return last trade price for symbol, or None if unavailable."""
                if broker_symbols[symbol] in trades:
                    trade = trades[broker_symbols[symbol]]
                    price = float(trade.price) if trade.price else None
                    return price if price and price > 0 else None
                return None

            def get_quote_price(symbol):
                """Return quote-based price for symbol using price_type, or None if unavailable."""
                if broker_symbols[symbol] not in quotes:
                    return None
                quote = quotes[broker_symbols[symbol]]
                bid_price = float(quote.bid_price) if quote.bid_price else None
                ask_price = float(quote.ask_price) if quote.ask_price else None
                if price_type == 'bid':
                    return bid_price if bid_price else ask_price
                elif price_type == 'ask':
                    return ask_price if ask_price else bid_price
                elif price_type in ('avg', 'mid'):
                    if bid_price and ask_price:
                        return (bid_price + ask_price) / 2
                    return bid_price or ask_price
                else:
                    logger.warning(f"Invalid price_type '{price_type}', defaulting to trade/bid")
                    return bid_price if bid_price else ask_price

            def resolve_price(symbol):
                """Use last trade price primarily; fall back to quote if trade unavailable."""
                trade_price = get_trade_price(symbol)
                if trade_price is not None:
                    return trade_price
                quote_price = get_quote_price(symbol)
                if quote_price is not None:
                    logger.debug(f"No trade data for {symbol}, using quote price {quote_price}")
                return quote_price

            # Handle single symbol case (backward compatibility)
            if is_single_symbol:
                symbol = symbol_or_symbols
                current_price = resolve_price(symbol)
                if current_price is not None:
                    logger.debug(f"Current price for {symbol}: {current_price}")
                else:
                    logger.warning(f"No price data found for symbol {symbol}")
                return current_price

            # Handle multiple symbols case
            else:
                result = {}
                for symbol in symbols_list:
                    current_price = resolve_price(symbol)
                    result[symbol] = current_price
                    if current_price is not None:
                        logger.debug(f"Bulk fetch - Current price for {symbol}: {current_price}")
                    else:
                        logger.warning(f"Bulk fetch - No price data found for symbol {symbol}")

                logger.info(f"Bulk fetched prices for {len(symbols_list)} symbols in single API call")
                return result
                
        except Exception as e:
            logger.error(f"Error getting current price for {symbol_or_symbols}: {e}", exc_info=True)
            # Return appropriate type based on input
            if isinstance(symbol_or_symbols, str):
                return None
            else:
                return {symbol: None for symbol in symbol_or_symbols}
        
        
    def refresh_positions(self) -> bool:
        """
        Refresh/synchronize account positions from Alpaca broker.
        This method updates any cached position data with fresh data from the broker.
        
        Returns:
            bool: True if refresh was successful, False otherwise
        """
        try:
            positions = self.get_positions()
            if positions is None:
                logger.error("Error refreshing positions from Alpaca: fetch failed")
                return False
            logger.info(f"Successfully refreshed {len(positions)} positions from Alpaca")
            return True
        except Exception as e:
            logger.error(f"Error refreshing positions from Alpaca: {e}", exc_info=True)
            return False

    @alpaca_api_retry
    def _read_raw_order_or_absent(self, broker_order_id: str):
        """Ask Alpaca about ONE order by id. Returns ``(raw Alpaca order | None, absent)``.

        ``absent`` is True ONLY when the broker positively answers that it does not know
        this id (``40410000`` / HTTP 404). Every other failure — transport, auth, rate
        limit — RAISES, because "I could not ask" and "the broker says it never existed"
        are different facts and collapsing them into one None is how a live order gets
        written off. (``get_order`` above deliberately collapses them, which is why this
        exists alongside it rather than replacing it.)

        PROBE TRAP (docs/WASHTRADE-LOCK.md): a 40410000 also appears when the id belongs
        to a DIFFERENT Alpaca account. Callers must only pass ids of orders whose
        ``account_id`` is this account's, which is what makes ``absent`` meaningful.

        HOW ABSENCE IS READ. From the HTTP status alpaca-py attaches to the error
        (``APIError.status_code``, taken from the HTTPError it wraps), never from a
        substring of the body: a 5xx whose text happens to contain "not found" or "404"
        is a failure to ask, not an answer. Only an APIError carrying NO HTTP response
        (alpaca-py's REST client always attaches one) falls back to the structured Alpaca
        error code in the JSON body; a body that is not that JSON is not an answer either.
        """
        try:
            raw = self.client.get_order_by_id(broker_order_id)
        except APIError as e:
            http_status = e.status_code
            if http_status is not None:
                if http_status == 404:
                    return None, True
                raise
            try:
                alpaca_code = e.code
            except (ValueError, KeyError, TypeError):
                raise e
            if str(alpaca_code) == "40410000":
                return None, True
            raise
        return raw, False

    def _get_broker_order_or_absent(self, broker_order_id: str):
        """``_read_raw_order_or_absent`` with the order converted: ``(TradingOrder | None, absent)``."""
        raw, absent = self._read_raw_order_or_absent(broker_order_id)
        return (None if raw is None else self.alpaca_order_to_tradingorder(raw)), absent

    def _reconcile_pending_cancel_orders(self, listed_broker_ids) -> int:
        """Resolve STUCK PENDING_CANCEL orders by asking the broker about each DIRECTLY.

        WHY IT CANNOT BE LEFT TO THE LIST. ``refresh_orders`` promotes PENDING_CANCEL from
        the paginated ``GetOrdersRequest`` listing, so an order the listing stops returning
        is never revisited and waits forever. Two things guarantee that happens: Alpaca's
        listing does not carry OCO LEGS at all (they are metadata on their parent, and the
        parent is itself gone once cancelled), and old orders fall out of the window.
        Measured on dev 2026-09-22 — four protective SELL_STOPs stuck in PENDING_CANCEL for
        up to 8 days, every one of them ``CANCELED`` at the broker, filled 0, and answered
        instantly by ``get_order_by_id``. Step 4's "not in the listing" sweep could not
        catch them either: it adds every OCO leg's broker id to its own safe set.

        THIS IS NOT A POLLER, and four properties keep it from becoming one:

        1. **Only PENDING_CANCEL.** No other status earns a by-id call. Nothing else in
           the platform acquires a per-order round trip because of this method.
        2. **Only inside the refresh cycle.** It has exactly one caller,
           ``refresh_orders``. No timer, no background task, and nothing on a submit /
           fill / render path.
        3. **Only what the refresh did not already answer.** ``listed_broker_ids`` is the
           set of broker ids the listing just returned; those were already resolved for
           free by the main loop, so they are skipped here. In a healthy account the
           remainder is EMPTY and this costs ZERO extra API calls — that empty set is the
           normal case, and the stuck orders are precisely the ones outside it.
        4. **Capped.** At most ``_PENDING_CANCEL_LOOKUP_BUDGET`` lookups per refresh,
           oldest first, with a WARNING naming how many were deferred to the next pass.

        WHAT IT WILL NOT DO. It never marks an order CANCELED on its own authority. The
        promotion goes through ``OrderStatus.resolve_pending_cancel``, exactly as the list
        path does, so a dependent replacement still fires only on a real terminal answer
        (see ``cancel_order``'s note on why optimistic CANCELED is refused).

        LAST RESORT. Past ``_PENDING_CANCEL_MAX_AGE_HOURS`` the local PENDING_CANCEL is
        dropped — not replaced by another endless wait — and the BROKER'S OWN last answer
        is adopted: its reported (non-terminal) status when it still knows the order, or
        CANCELED when it has consistently not known it for a full day. Neither invents a
        fact; both end the wait.

        Args:
            listed_broker_ids: broker ids the just-completed listing returned. Orders
                whose id is in this set are skipped — the refresh already answered them.

        Returns the number of orders whose status this pass changed.
        """
        from sqlmodel import Session, select

        covered = set(listed_broker_ids or ())
        with Session(get_db().bind) as session:
            rows = session.exec(
                select(TradingOrder).where(
                    TradingOrder.account_id == self.id,
                    TradingOrder.status == OrderStatus.PENDING_CANCEL,
                )
            ).all()
            pending = [
                (r.id, r.broker_order_id, r.symbol, dict(r.data) if r.data else None) for r in rows
                if r.broker_order_id is None or r.broker_order_id not in covered
            ]
            skipped_free = len(rows) - len(pending)

        if skipped_free:
            logger.debug(
                f"{skipped_free} PENDING_CANCEL order(s) were answered by the order "
                f"listing itself — no by-id lookup needed for them")

        if not pending:
            logger.debug("No unresolved PENDING_CANCEL orders — no by-id lookups issued")
            return 0

        # Oldest first, so a capped pass always makes progress on the worst offenders.
        # Sorted on the NORMALISED age (created_at can be naive or aware in this table,
        # and comparing the two raises); undated rows go last rather than crashing.
        def _oldest_first(row):
            age = self._order_age_hours(row[3])
            return (age is None, -age if age is not None else 0.0)

        # LEGACY ROWS: PENDING_CANCEL with no recorded cancel moment (written before the
        # stamp existed). Their true start is unknown; created_at is NOT it (it made every
        # cancelled leg of a long-held position look 24 h old at once). Start the clock NOW:
        # never reset on this pass, and say so once (the stamp ends the repetition).
        # A failure on ONE row (corrupt stamp, DB write) must not abort the others: that row
        # is treated as starting now, so it is never reset on this pass.
        for idx, (order_id, broker_order_id, symbol, raw_data) in enumerate(pending):
            try:
                since = get_pending_cancel_since(raw_data)
                if since is None:
                    since = self._stamp_legacy_pending_cancel(order_id, symbol)
            except Exception as e:
                logger.error(
                    f"Order {order_id} ({symbol}): cannot read/record pending_cancel_since "
                    f"({type(e).__name__}: {e}); treating the cancel as starting now so the "
                    f"order is not reset on this pass", exc_info=True)
                since = datetime.now(timezone.utc)
            pending[idx] = (order_id, broker_order_id, symbol, since)

        pending.sort(key=_oldest_first)
        if len(pending) > _PENDING_CANCEL_LOOKUP_BUDGET:
            deferred = len(pending) - _PENDING_CANCEL_LOOKUP_BUDGET
            logger.warning(
                f"{len(pending)} PENDING_CANCEL orders are unresolved by the order listing, "
                f"more than the {_PENDING_CANCEL_LOOKUP_BUDGET}-lookup budget for one "
                f"refresh: resolving the {_PENDING_CANCEL_LOOKUP_BUDGET} oldest and "
                f"deferring {deferred} to the next refresh. A healthy account has none of "
                f"these; this many means something upstream is not cancelling cleanly")
            pending = pending[:_PENDING_CANCEL_LOOKUP_BUDGET]

        logger.debug(f"Reconciling {len(pending)} PENDING_CANCEL order(s) by direct lookup")
        resolved_count = 0

        for order_id, broker_order_id, symbol, created_at in pending:
            try:
                age_hours = self._order_age_hours(created_at)
                if not broker_order_id:
                    # PENDING_CANCEL is only ever written by cancel_order, which needs a
                    # broker id to call the broker at all. A row without one contradicts
                    # itself and cannot be resolved by asking anyone.
                    logger.error(
                        f"Order {order_id} ({symbol}) is PENDING_CANCEL with NO "
                        f"broker_order_id — nothing can be asked about it; an operator "
                        f"must resolve this row")
                    continue

                try:
                    broker_order, absent = self._get_broker_order_or_absent(broker_order_id)
                except (APIError, OSError) as e:
                    logger.warning(
                        f"Order {order_id} ({symbol}) PENDING_CANCEL: could not read "
                        f"broker order {broker_order_id} this pass ({e}); retrying next refresh")
                    continue

                if absent:
                    logger.error(
                        f"Order {order_id} ({symbol}) is PENDING_CANCEL but Alpaca does NOT "
                        f"KNOW broker order {broker_order_id} (40410000). That is not a "
                        f"confirmation of cancellation — it also happens when an id belongs "
                        f"to a different Alpaca account (see docs/WASHTRADE-LOCK.md). "
                        f"Order age: {f'{age_hours:.1f}h' if age_hours is not None else 'unknown'}")
                    if age_hours is not None and age_hours >= _PENDING_CANCEL_MAX_AGE_HOURS:
                        logger.error(
                            f"Order {order_id} ({symbol}): the broker has not recognised "
                            f"{broker_order_id} for {age_hours:.1f}h (limit "
                            f"{_PENDING_CANCEL_MAX_AGE_HOURS}h) — marking CANCELED as a last "
                            f"resort so the wait ends; nothing is working under this id")
                        if self._write_pending_cancel_result(order_id, OrderStatus.CANCELED, None):
                            resolved_count += 1
                    continue

                resolved = OrderStatus.resolve_pending_cancel(broker_order.status)
                if resolved is not None:
                    logger.info(
                        f"Order {order_id} ({symbol}) PENDING_CANCEL -> {resolved.value} "
                        f"(direct lookup of {broker_order_id}; broker reported "
                        f"{broker_order.status})")
                    if self._write_pending_cancel_result(order_id, resolved, broker_order):
                        resolved_count += 1
                    continue

                # Still working at the broker: the cancel has not landed.
                msg = (
                    f"Order {order_id} ({symbol}) still PENDING_CANCEL after "
                    f"{age_hours:.1f}h — broker reports {broker_order.status}"
                    if age_hours is not None else
                    f"Order {order_id} ({symbol}) still PENDING_CANCEL — broker reports "
                    f"{broker_order.status}"
                )
                if age_hours is not None and age_hours >= _PENDING_CANCEL_MAX_AGE_HOURS:
                    logger.error(
                        f"{msg}. Past the {_PENDING_CANCEL_MAX_AGE_HOURS}h limit: the cancel "
                        f"never took, so the order is NOT pending cancel — adopting the "
                        f"broker's own status. It is a WORKING order and must be treated as one")
                    if self._write_pending_cancel_result(order_id, broker_order.status, broker_order):
                        resolved_count += 1
                elif age_hours is not None and age_hours >= _PENDING_CANCEL_WARN_AGE_HOURS:
                    logger.warning(msg)
                else:
                    logger.debug(msg)
            except Exception as e:
                logger.error(
                    f"Error reconciling PENDING_CANCEL order {order_id}: {e}", exc_info=True)

        return resolved_count

    @staticmethod
    def _stamp_legacy_pending_cancel(order_id: int, symbol) -> datetime:
        """Record 'now' as the cancel moment of a PENDING_CANCEL row that has none."""
        now = datetime.now(timezone.utc)
        fresh = get_instance(TradingOrder, order_id)
        if fresh is not None and fresh.status == OrderStatus.PENDING_CANCEL:
            data = dict(fresh.data) if fresh.data else {}
            if get_pending_cancel_since(data) is None:
                data[PENDING_CANCEL_SINCE_KEY] = now.isoformat()
                fresh.data = data
                update_instance(fresh)
                logger.warning(
                    f"Order {order_id} ({symbol}) is PENDING_CANCEL with no pending_cancel_since "
                    f"(legacy row): its true cancel time is unknown, so the "
                    f"{_PENDING_CANCEL_MAX_AGE_HOURS}h timeout now starts from this moment "
                    f"instead of from created_at")
        return now

    def _write_pending_cancel_result(self, order_id: int, new_status, broker_order) -> bool:
        """Persist the broker's answer onto a PENDING_CANCEL order. Returns True if written.

        Copies any execution the cancel raced (``filled_qty`` / ``open_price``) and folds a
        partial fill back into its transaction, exactly as the list path does — a cancel
        that lost the race to a fill leaves real shares behind.
        """
        fresh = get_instance(TradingOrder, order_id)
        if not fresh or fresh.status != OrderStatus.PENDING_CANCEL:
            logger.debug(
                f"Order {order_id} left PENDING_CANCEL before the direct lookup landed; "
                f"not overwriting")
            return False
        fresh.status = new_status
        if new_status != OrderStatus.PENDING_CANCEL and fresh.data and PENDING_CANCEL_SINCE_KEY in fresh.data:
            fresh.data = {k: v for k, v in fresh.data.items() if k != PENDING_CANCEL_SINCE_KEY}
        if broker_order is not None:
            if broker_order.filled_qty is not None:
                fresh.filled_qty = float(broker_order.filled_qty)
            if broker_order.open_price:
                fresh.open_price = broker_order.open_price
        update_instance(fresh)
        # A NULL filled_qty is UNKNOWN, not zero: it means the broker's answer carried no
        # quantity, so there is nothing to reconcile and nothing to assume either.
        filled = fresh.filled_qty
        if (fresh.status == OrderStatus.CANCELED
                and filled is not None and float(filled) > 0):
            from ba2_trade_platform.core.TransactionHelper import TransactionHelper
            TransactionHelper.reconcile_canceled_partial_fill(fresh)
        return True

    @staticmethod
    def _order_age_hours(created_at) -> Optional[float]:
        """Hours since ``created_at``, or None when it is missing.

        A missing timestamp must never read as age 0 (silently disabling an expiry) nor as
        infinitely old (expiring a fresh order); callers skip the age checks on None. Same
        contract as ``TradeManager._washtrade_lock_age_hours``.
        """
        if not created_at:
            return None
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created_at).total_seconds() / 3600.0

    def _apply_broker_order(self, db_order: TradingOrder, raw_order) -> bool:
        """Write one raw Alpaca order's state (status, filled quantity, fill price) onto its row; True when it changed.

        The one path for every order the refresh hears about: listed, nested under a listed parent, or read by id."""
        has_changes = False

        # Convert Alpaca status to our OrderStatus enum
        alpaca_status = self._sanitize_enum_field(
            getattr(raw_order, 'status', None),
            OrderStatus,
            'status',
            nullable=False,
            default_value=OrderStatus.UNKNOWN
        )
        alpaca_filled_qty = self._safe_float(getattr(raw_order, 'filled_qty', None))
        alpaca_open_price = self._safe_float(getattr(raw_order, 'filled_avg_price', None))
        broker_order_id = str(raw_order.id)

        # PENDING_CANCEL: we've requested a cancel and are waiting for the broker
        # to confirm it (a dependent replacement triggers on the real CANCELED, so
        # it must not fire until the broker actually releases the qty). Advance only
        # once the order reaches a FINAL broker state — CANCELED (confirmed) or a
        # completion the cancel raced (FILLED/EXPIRED/REJECTED/...); otherwise stay
        # PENDING_CANCEL and keep waiting.
        if db_order.status == OrderStatus.PENDING_CANCEL:
            resolved = OrderStatus.resolve_pending_cancel(alpaca_status)
            if resolved is not None and resolved != db_order.status:
                logger.info(f"Order {db_order.id} PENDING_CANCEL -> {resolved.value} (broker reported {alpaca_status})")
                db_order.status = resolved
                has_changes = True
            else:
                logger.debug(f"Order {db_order.id} in PENDING_CANCEL - broker {alpaca_status}, still waiting for confirmation")
        # Normal status update for non-PENDING_CANCEL orders
        elif db_order.status != alpaca_status:
            logger.debug(f"Order {db_order.id} status changed: {db_order.status} -> {alpaca_status}")
            db_order.status = alpaca_status
            has_changes = True

        if alpaca_filled_qty is not None and (db_order.filled_qty is None or float(db_order.filled_qty) != float(alpaca_filled_qty)):
            logger.debug(f"Order {db_order.id} filled_qty changed: {db_order.filled_qty} -> {alpaca_filled_qty}")
            db_order.filled_qty = alpaca_filled_qty
            has_changes = True

        # Update open_price if it changed (use broker's filled_avg_price)
        if alpaca_open_price and (db_order.open_price is None or float(db_order.open_price) != float(alpaca_open_price)):
            logger.debug(f"Order {db_order.id} open_price changed: {db_order.open_price} -> {alpaca_open_price}")
            db_order.open_price = alpaca_open_price
            has_changes = True

        # Update broker_order_id if it wasn't set before
        if not db_order.broker_order_id:
            logger.debug(f"Order {db_order.id} broker_order_id set to: {broker_order_id}")
            db_order.broker_order_id = broker_order_id
            has_changes = True

        # The broker answered about it: an earlier "no such order" no longer counts.
        if db_order.data and _ABSENT_SINCE_KEY in db_order.data:
            db_order.data = {k: v for k, v in db_order.data.items() if k != _ABSENT_SINCE_KEY}
            has_changes = True

        # Use thread-safe update if there were changes
        if has_changes:
            update_instance(db_order)
            logger.debug(f"Updated database order {db_order.id} with changes from Alpaca order {broker_order_id}")

            # A cancel that raced a live fill leaves the order CANCELED with
            # filled_qty > 0: those shares really traded at the broker, so fold
            # them back into the transaction (otherwise the book over-counts the
            # position -> "Quantity Mismatch" warning). Idempotent no-op otherwise.
            if db_order.status == OrderStatus.CANCELED and (db_order.filled_qty or 0) > 0:
                from ba2_trade_platform.core.TransactionHelper import TransactionHelper
                TransactionHelper.reconcile_canceled_partial_fill(db_order)

        return has_changes

    #: ``get_available_position_quantity`` leaves out the shares held for open orders (Alpaca's ``qty_available``). Asked by
    #: ``TradeManager._reprotect_lost_exits``, which sends nothing on an account that cannot say so.
    reports_shares_held_for_orders = True

    def open_orders_by_symbol(self) -> Dict[str, list]:
        """Every raw order open at the broker, legs included, by symbol. Complete, and RAISES when it cannot be read."""
        result: Dict[str, list] = {}
        done = OrderStatus.get_terminal_statuses() | {OrderStatus.FILLED}
        for parent in self._fetch_raw_alpaca_orders(OrderStatus.OPEN, fetch_all=True, full_history=True):
            for order in (parent, *(getattr(parent, 'legs', None) or [])):
                status = self._sanitize_enum_field(getattr(order, 'status', None), OrderStatus, 'status', nullable=True)
                if order.symbol and status not in done:
                    result.setdefault(order.symbol, []).append(order)
        return result

    def _refresh_unlisted_orders(self, listed, answered) -> Tuple[int, int, bool]:
        """Update every order that is active here and that the refresh's listing did not return as an order of its own.

        WHY. The listing is the newest ~500 rows, and Alpaca's limit counts nested legs. An order that falls out of it, and any
        leg of a parent that is not a listed OCO, was never refreshed again. Dev 8080, 2026-12-22: SYRE's stop leg 814 was
        CANCELED at the broker for six weeks and HELD here, so the market close staged behind it was never sent; BAC's stop leg
        255 was gone at the broker and NEW here. A FILL out there was missed the same way.

        HOW, cheapest answer first:
        1. a leg nested under a listed parent: its state is in the listing already (no request);
        2. if anything is left, ONE listing of the OPEN orders, complete (paged by rows): an order that still works is in it,
           however old, with its legs;
        3. what is still left has ENDED (or sits under a finished parent): read BY ID, at most ``_UNLISTED_LOOKUP_BUDGET`` per
           refresh, never-checked first, then the oldest check, so every order gets its turn whatever the others answer.

        WHY NOT THE FULL HISTORY every 5 minutes: it costs a page per ~500 rows ever sent, for orders that ended long ago, and
        it brings back broker orders from before a DB wipe, whose ``client_order_id`` names an unrelated row by now (SQLite
        reuses ids). For the same reason a match here is by broker id only.

        A failed read changes nothing. An outage or a rate limit ends the pass (the next refresh starts with the others); an
        order that cannot be read or applied is an ERROR and the pass goes on. Rows that ended here only
        (``_ENDED_HERE_STATUSES``) are asked about once a day.
        PENDING_CANCEL rows belong to ``_reconcile_pending_cancel_orders``.

        ``listed``: the listing's raw orders. ``answered``: the broker ids whose rows the caller has already settled (the listed
        orders, and the legs of the listed OCOs, which it reads by id). Returns ``(rows updated, of which CANCELED, did the
        broker answer)``.
        """
        now = datetime.now(timezone.utc)
        with Session(get_db().bind) as session:
            rows = session.exec(select(TradingOrder).where(
                TradingOrder.account_id == self.id, TradingOrder.broker_order_id.is_not(None),
                TradingOrder.status.not_in([*_SETTLED_STATUSES, OrderStatus.PENDING_CANCEL]))).all()
            left = {}      # broker id -> row id, oldest row first
            ended_here = {r.id for r in rows if r.status in _ENDED_HERE_STATUSES}
            for r in sorted(rows, key=lambda r: r.id):
                age = self._order_age_hours(r.created_at)
                if age is None or age * 60 >= 5:       # just sent: may not be in Alpaca's answers yet
                    left[r.broker_order_id] = r.id
        counts = [0, 0]

        def apply(raw) -> None:
            row_id = left.pop(str(raw.id))
            fresh = get_instance(TradingOrder, row_id)
            if fresh.status in _SETTLED_STATUSES:       # settled by another thread since the query above
                return
            before = fresh.status
            changed = self._apply_broker_order(fresh, raw)
            if fresh.asset_class == CoreAssetClass.OPTION and getattr(raw, 'legs', None):
                self._reconcile_option_leg_fills(fresh, raw)
            if not changed:
                return
            counts[0] += 1
            counts[1] += fresh.status == OrderStatus.CANCELED
            if fresh.status in _SETTLED_STATUSES and before != fresh.status:
                logger.warning(
                    f"Order {row_id} ({fresh.symbol}, broker_order_id={raw.id}) had ended at the broker: "
                    f"{before.value} -> {fresh.status.value} (filled {fresh.filled_qty} of {fresh.quantity})")

        def apply_all(raws) -> None:
            for raw in raws:
                for candidate in (raw, *(getattr(raw, 'legs', None) or [])):
                    if str(candidate.id) not in left:
                        continue
                    row_id = left[str(candidate.id)]
                    try:
                        apply(candidate)
                    except Exception as e:  # noqa: BLE001 -- one order must not cost the others their update
                        logger.error(f"Order {row_id} (broker_order_id={candidate.id}): the broker's answer could not be "
                                     f"applied, skipped: {e}", exc_info=True)

        for broker_order_id in answered:
            left.pop(broker_order_id, None)
        apply_all(listed)

        checked = _UNLISTED_LAST_CHECK.setdefault(self.id, {})
        now_s = time.monotonic()
        for broker_order_id, row_id in list(left.items()):
            if row_id in ended_here and now_s - checked.get(row_id, float("-inf")) < _ENDED_HERE_RECHECK_SECONDS:
                left.pop(broker_order_id)

        answers = bool(listed)
        if left:
            try:
                apply_all(self._fetch_raw_alpaca_orders(OrderStatus.OPEN, fetch_all=True, full_history=True))
                answers = True
            except Exception as e:  # noqa: BLE001 -- the by-id reads below cover the same orders, more slowly
                logger.warning(f"Alpaca's open orders could not be listed ({type(e).__name__}: {e}): {len(left)} old "
                               f"order(s) are read one by one instead")
                if not listed and _broker_not_answering(e):
                    return counts[0], counts[1], False

        for row_id in set(checked) - set(left.values()) - ended_here:
            checked.pop(row_id, None)
        queue = sorted(left.items(), key=lambda kv: (checked.get(kv[1], float("-inf")), kv[1]))
        for done, (broker_order_id, row_id) in enumerate(queue):
            if done == _UNLISTED_LOOKUP_BUDGET:
                logger.warning(f"{len(queue)} active orders are in none of Alpaca's listings: {done} read by id, "
                               f"{len(queue) - done} left to the next refresh")
                break
            checked[row_id] = time.monotonic()
            try:
                raw, absent = self._read_raw_order_or_absent(broker_order_id)
                if absent:
                    counts[1] += self._handle_absent_order(row_id, now)
                else:
                    apply(raw)
            except Exception as e:  # noqa: BLE001 -- see the two cases
                if _broker_not_answering(e):
                    logger.warning(
                        f"Order {row_id} (broker_order_id={broker_order_id}) is in none of Alpaca's listings and could not be "
                        f"read by id ({type(e).__name__}: {e}): its broker status is UNKNOWN, it is left unchanged. "
                        f"{len(queue) - done - 1} more order(s) wait for the next refresh")
                    break
                logger.error(f"Order {row_id} (broker_order_id={broker_order_id}) could not be read or updated, left unchanged "
                             f"and skipped ({type(e).__name__}: {e})", exc_info=True)
        return counts[0], counts[1], answers

    def _handle_absent_order(self, row_id: int, now: datetime) -> bool:
        """The broker CONFIRMED (HTTP 404) that it does not know this active order. True when the row was written CANCELED.

        Younger than ``_ABSENT_RECENT_DAYS``: CANCELED at once, nothing works under that id. Older: only after
        ``_ABSENT_MAX_AGE_HOURS`` of the same answer. Always an ERROR: Alpaca knows every order it accepted on this account."""
        fresh = get_instance(TradingOrder, row_id)
        if fresh.status in _SETTLED_STATUSES or fresh.status == OrderStatus.PENDING_CANCEL:
            return False
        what = (f"Order {row_id} ({fresh.symbol}, {fresh.status.value}): Alpaca does NOT KNOW broker order "
                f"{fresh.broker_order_id}")
        age = self._order_age_hours(fresh.created_at)
        if age is None or age > _ABSENT_RECENT_DAYS * 24:
            since = (fresh.data or {}).get(_ABSENT_SINCE_KEY)
            if since is None:
                fresh.data = {**(fresh.data or {}), _ABSENT_SINCE_KEY: now.isoformat()}
                update_instance(fresh)
                logger.error(f"{what}. The row is left as it is; it is marked CANCELED if the broker says so for "
                             f"{_ABSENT_MAX_AGE_HOURS:g} h")
                return False
            if now - datetime.fromisoformat(since) < timedelta(hours=_ABSENT_MAX_AGE_HOURS):
                logger.debug(f"{what} (since {since})")
                return False
        logger.error(f"{what}: marked CANCELED, nothing is working under this id")
        fresh.status = OrderStatus.CANCELED
        if fresh.data and _ABSENT_SINCE_KEY in fresh.data:
            fresh.data = {k: v for k, v in fresh.data.items() if k != _ABSENT_SINCE_KEY}
        update_instance(fresh)
        return True

    def refresh_orders(self, heuristic_mapping: bool = False, fetch_all: bool = True) -> bool:
        """
        Refresh/synchronize account orders from Alpaca broker.
        This method updates database records with current order states from the broker.

        Uses raw Alpaca orders directly to access client_order_id (which is our database
        order ID) as the primary matching mechanism.

        Args:
            heuristic_mapping (bool): If True, pre-loads all database orders into memory for
                                      faster broker_order_id lookups (performance optimization
                                      for large order sets).
            fetch_all (bool): If True, fetches all orders from Alpaca using pagination.
                              If False, fetches only first 500 orders (faster but incomplete).
                              Defaults to True for complete synchronization.

        Returns:
            bool: True if refresh was successful, False otherwise
        """
        try:
            # Get raw Alpaca orders (not converted to TradingOrder)
            raw_alpaca_orders = self._fetch_raw_alpaca_orders(OrderStatus.ALL, fetch_all=fetch_all)

            if not raw_alpaca_orders:
                logger.warning("No orders returned from Alpaca during refresh")
                # The listing answered NOTHING: the broker is down, or one order in it cannot be parsed (and then
                # it fails every time). The open orders are asked for on their own; when they answer, the refresh
                # goes on without the history. PENDING_CANCEL rows are read by id, capped, so this is no flood.
                answers = False
                if self._check_authentication():
                    _, _, answers = self._refresh_unlisted_orders([], set())
                self._reconcile_pending_cancel_orders(listed_broker_ids=())
                if answers:
                    self._check_and_submit_dependent_orders()
                return True

            updated_count = 0
            mapped_count = 0
            answered = {str(o.id) for o in raw_alpaca_orders if o.id}   # broker ids whose rows this pass has settled

            # Pre-load broker_order_id map for faster lookups when heuristic_mapping is enabled
            broker_id_map = {}
            if heuristic_mapping:
                with Session(get_db().bind) as session:
                    db_orders = session.exec(
                        select(TradingOrder).where(TradingOrder.account_id == self.id)
                    ).all()
                    broker_id_map = {order.broker_order_id: order for order in db_orders if order.broker_order_id}

            # Process each raw Alpaca order
            for raw_order in raw_alpaca_orders:
                broker_order_id = str(raw_order.id) if raw_order.id else None
                if not broker_order_id:
                    continue

                db_order = None

                # Step 1: Try client_order_id first (primary match)
                # client_order_id is set to str(trading_order.id) during submission
                client_order_id = getattr(raw_order, 'client_order_id', None)
                if client_order_id:
                    try:
                        order_id = int(client_order_id)
                    except (ValueError, TypeError):
                        # client_order_id is not a valid int (e.g., OCO legs set by Alpaca)
                        order_id = None
                    if order_id is not None:
                        # Use session.get (returns None on miss) instead of get_instance
                        # (which raises). When a broker still reports a client_order_id
                        # for a row that no longer exists locally (e.g. after a DB wipe),
                        # we just skip and let Step 2 try to map by broker_order_id.
                        with Session(get_db().bind) as session:
                            candidate = session.get(TradingOrder, order_id)
                            if (candidate and candidate.account_id == self.id
                                    and candidate.open_type == OrderOpenType.EXTERNAL
                                    and not candidate.broker_order_id):
                                # A row the platform recorded for something it did NOT place (an
                                # option assignment, a manual quantity reconciliation) was never
                                # submitted, so no broker order can be its own. This one only
                                # shares the row id: SQLite reuses ids, and adopting it would
                                # overwrite the recorded shares with an old order's status and fill.
                                logger.debug(
                                    f"Broker order {broker_order_id} carries client_order_id={order_id}, the id "
                                    f"of an EXTERNAL row that was never submitted; not mapped")
                            elif candidate and candidate.account_id == self.id:
                                db_order = candidate
                                # Backfill broker_order_id if missing
                                if not db_order.broker_order_id:
                                    db_order.broker_order_id = broker_order_id
                                    update_instance(db_order)
                                    mapped_count += 1
                                    logger.info(f"Mapped database order {db_order.id} to broker order {broker_order_id} via client_order_id")
                            elif candidate is None:
                                logger.debug(
                                    f"Broker reports client_order_id={order_id} for broker_order_id={broker_order_id}, "
                                    f"but local TradingOrder {order_id} no longer exists — falling back to broker_order_id match"
                                )

                # Step 2: Fallback to broker_order_id lookup
                if not db_order:
                    if heuristic_mapping and broker_order_id in broker_id_map:
                        db_order = broker_id_map[broker_order_id]
                    else:
                        with Session(get_db().bind) as session:
                            statement = select(TradingOrder).where(
                                TradingOrder.broker_order_id == broker_order_id,
                                TradingOrder.account_id == self.id
                            )
                            result = session.exec(statement).first()
                            if result:
                                db_order = get_instance(TradingOrder, result.id)

                # Step 3: Update order state if we found a match
                try:
                    if db_order:
                        if self._apply_broker_order(db_order, raw_order):
                            updated_count += 1

                        # Step 3a: Update or insert OCO order legs if this is an OCO order
                        if db_order.order_type == CoreOrderType.OCO:
                            legs_inserted = 0
                            legs_updated = 0

                            # Extract legs_broker_ids from raw order's legs array
                            raw_legs = getattr(raw_order, 'legs', None)
                            legs_broker_ids = None
                            if raw_legs:
                                legs_broker_ids = [str(leg.id) for leg in raw_legs if hasattr(leg, 'id') and leg.id]

                            if legs_broker_ids:
                                answered.update(legs_broker_ids)
                                # Update existing OCO legs in database
                                legs_updated = self._update_existing_oco_legs(db_order, raw_legs)
                                # Insert any legs that don't exist yet (has duplicate check by broker_order_id)
                                legs_inserted = self._insert_oco_legs_from_broker_ids(db_order, legs_broker_ids)
                            elif raw_legs:
                                # Fallback: full leg objects but no broker IDs extracted — use raw leg insertion
                                self._insert_oco_order_legs(raw_order, db_order, db_order.transaction_id)
                            else:
                                # OCO order but no legs in response -- update existing legs from individual API calls
                                legs_updated = self._update_existing_oco_legs(db_order)

                            if legs_inserted > 0 or legs_updated > 0:
                                logger.info(f"Order {db_order.id}: Updated {legs_updated} OCO legs, Inserted {legs_inserted} OCO leg orders")

                        # Step 3b: Reconcile a multi-leg OPTION order's per-leg fills onto its
                        # children. Separate from the OCO branch above because these are not
                        # OCO legs: nothing cancels anything, all N legs execute together, and
                        # the children already exist with their broker ids (written at submit).
                        # They are simply never updated afterwards, which is why every leg row
                        # of every spread in the live DB still says it did not execute.
                        elif db_order.asset_class == CoreAssetClass.OPTION:
                            self._reconcile_option_leg_fills(db_order, raw_order)
                except Exception as e:  # noqa: BLE001 -- one order must not cost the others, nor the steps below
                    logger.error(f"Order {db_order.id} ({db_order.symbol}, broker_order_id={broker_order_id}): the "
                                 f"listing's answer could not be applied, skipped: {e}", exc_info=True)

            # Step 4: Every order still active here that the listing did not return (it holds the newest ~500 rows only),
            # legs included. Runs before Step 5 for the same reason as Step 4b.
            updated, canceled_count, _ = self._refresh_unlisted_orders(raw_alpaca_orders, answered)
            updated_count += updated

            # Step 4b: Any PENDING_CANCEL the listing did NOT mention is stuck — the list
            # can never end its wait, because being absent from the list is exactly why it
            # is stuck (OCO legs are never listed separately; old orders fall out of the
            # window). Ask the broker about those, and ONLY those, by id. Everything the
            # listing did mention was already resolved for free in Step 3 above, so a
            # healthy account issues zero calls here. Budgeted; see the method.
            #
            # Runs BEFORE Step 5 so a newly confirmed CANCELED can trigger its dependent
            # replacement in this same pass.
            self._reconcile_pending_cancel_orders(
                listed_broker_ids={str(o.id) for o in raw_alpaca_orders if o.id})

            # Step 5: Check for dependent orders that can now be submitted
            triggered_count = self._check_and_submit_dependent_orders()

            if mapped_count > 0:
                logger.info(f"Successfully refreshed orders from Alpaca: {updated_count} updated, {mapped_count} mapped via client_order_id, {canceled_count} marked as canceled, {triggered_count} dependent orders triggered")
            else:
                logger.info(f"Successfully refreshed orders from Alpaca: {updated_count} updated, {canceled_count} marked as canceled, {triggered_count} dependent orders triggered")
            return True

        except Exception as e:
            logger.error(f"Error refreshing orders from Alpaca: {e}", exc_info=True)
            return False
    
    def _check_and_submit_dependent_orders(self) -> int:
        """
        Check for PENDING orders with depends_on_order and submit them if dependency is met.

        Division of responsibility (do not confuse the two dependent-order paths):
        - THIS method handles **PENDING** dependents that have **no explicit**
          depends_order_status_trigger and fire on *any terminal status* of the parent.
          It is the live handler for the OCO cancel-replace flow, where a replacement
          TP/SL order is created with status=PENDING + depends_on_order = the old order,
          waiting for that old order to reach CANCELED (see _replace_broker_*_order).
        - **WAITING_TRIGGER** dependents (the common entry-fill TP/SL case, exact-match
          trigger) are handled by TradeManager._check_all_waiting_trigger_orders, NOT here.

        Called from refresh_orders().

        This handles the workflow where:
        1. Order A is PENDING_CANCEL waiting for cancellation
        2. Order A transitions to CANCELED
        3. Order B (depends_on_order=A, status=PENDING) should now be submitted

        Returns:
            int: Number of dependent orders submitted
        """
        try:
            from sqlmodel import Session, select
            
            # Phase 1: Collect orders to submit (within session, read-only)
            # We collect IDs and necessary data, then close session before submitting
            orders_to_submit = []  # List of (order_id, parent_id) tuples
            orders_to_error = []   # List of (order_id, reason) tuples for invalid orders
            
            with Session(get_db().bind) as session:
                # Find all PENDING orders with dependencies
                dependent_orders = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.account_id == self.id,
                        TradingOrder.status == OrderStatus.PENDING,
                        TradingOrder.depends_on_order.is_not(None)
                    )
                ).all()
                
                for order in dependent_orders:
                    # Get the parent order
                    parent_order = session.exec(
                        select(TradingOrder).where(
                            TradingOrder.id == order.depends_on_order
                        )
                    ).first()
                    
                    if not parent_order:
                        logger.warning(f"Order {order.id} depends on non-existent order {order.depends_on_order}")
                        continue
                    
                    # Check if dependency is met
                    dependency_met = False
                    if order.depends_order_status_trigger:
                        # Specific status trigger (e.g., wait for FILLED)
                        if parent_order.status == order.depends_order_status_trigger:
                            dependency_met = True
                            logger.info(f"Order {order.id} dependency met: parent order {parent_order.id} reached status {parent_order.status}")
                    else:
                        # Default: wait for any terminal status (FILLED, CANCELED, etc.)
                        if parent_order.status in OrderStatus.get_terminal_statuses():
                            dependency_met = True
                            logger.info(f"Order {order.id} dependency met: parent order {parent_order.id} reached terminal status {parent_order.status}")
                    
                    if dependency_met:
                        # Verify parent order has valid quantity before submitting dependent order
                        if not parent_order.quantity or parent_order.quantity <= 0:
                            logger.warning(f"Cannot submit dependent order {order.id}: parent order {parent_order.id} has invalid quantity {parent_order.quantity}. Will mark as ERROR.")
                            orders_to_error.append((order.id, f"parent order {parent_order.id} has invalid quantity {parent_order.quantity}"))
                            continue
                        
                        # Queue for submission (will submit outside session)
                        orders_to_submit.append((order.id, parent_order.id))
            
            # Session is now closed - safe to perform database operations
            
            # Phase 2: Mark invalid orders as ERROR
            for order_id, reason in orders_to_error:
                try:
                    order = get_instance(TradingOrder, order_id)
                    if order:
                        order.status = OrderStatus.ERROR
                        update_instance(order)
                except Exception as e:
                    logger.error(f"Failed to mark order {order_id} as ERROR: {e}", exc_info=True)
            
            # Phase 3: Submit dependent orders (outside the session to avoid locks)
            triggered_count = 0
            for order_id, parent_id in orders_to_submit:
                logger.info(f"Submitting dependent order {order_id} (depends on {parent_id})")
                try:
                    # Re-fetch the order fresh for submission
                    order = get_instance(TradingOrder, order_id)
                    if order and order.status == OrderStatus.PENDING:
                        self.submit_order(order)
                        triggered_count += 1
                    else:
                        logger.warning(f"Order {order_id} no longer PENDING (status={order.status if order else 'NOT FOUND'}), skipping submission")
                except Exception as e:
                    logger.error(f"Failed to submit dependent order {order_id}: {e}", exc_info=True)
                    # Mark order as ERROR status
                    try:
                        order = get_instance(TradingOrder, order_id)
                        if order:
                            order.status = OrderStatus.ERROR
                            update_instance(order)
                    except Exception as e2:
                        logger.error(f"Failed to mark order {order_id} as ERROR after submission failure: {e2}", exc_info=True)
            
            if triggered_count > 0:
                logger.info(f"Triggered {triggered_count} dependent orders")
            
            return triggered_count
            
        except Exception as e:
            logger.error(f"Error checking dependent orders: {e}", exc_info=True)
            return 0



    def _update_broker_tp_order(self, tp_order: TradingOrder, new_tp_price: float) -> None:
        """
        Update an already-submitted Alpaca TP order with a new price.
        
        IMPORTANT: Alpaca's replace_order only works on orders in specific states:
        - Can replace: new, pending_new, held
        - Cannot replace: accepted, filled, cancelled, expired, rejected
        
        Our testing shows "accepted" orders CANNOT be replaced (error 42210000).
        This means we can only replace orders that haven't been accepted by the broker yet.
        
        Alpaca's replace_order API creates a NEW replacement order and marks the original as REPLACED.
        This method:
        1. Sends replace request to Alpaca (creates NEW order, marks old as REPLACED)
        2. Creates NEW database TradingOrder record with new broker_order_id
        3. Calls refresh_orders() to sync the old order status (REPLACED)
        
        Args:
            tp_order: The TP order TradingOrder object (with broker_order_id set)
            new_tp_price: The new take profit price
        """
        try:
            from ...core.db import add_instance
            from datetime import datetime, timezone
            
            if not self.client:
                raise ValueError("Alpaca client not initialized")
            
            if not tp_order.broker_order_id:
                logger.warning(f"TP order {tp_order.id} has no broker_order_id, cannot update at Alpaca")
                return
            
            old_broker_order_id = tp_order.broker_order_id
            old_order_id = tp_order.id
            
            # Log replacement operation
            logger.info(
                f"Replacing Alpaca TP order {old_broker_order_id} (database ID: {old_order_id}) "
                f"from ${tp_order.limit_price:.2f} to ${new_tp_price:.2f}"
            )
            
            # Clone the tp_order for the replacement request
            temp_order = TradingOrder(
                account_id=tp_order.account_id,
                symbol=tp_order.symbol,
                quantity=tp_order.quantity,
                side=tp_order.side,
                order_type=tp_order.order_type,
                limit_price=new_tp_price,  # New price
                stop_price=tp_order.stop_price,
                transaction_id=tp_order.transaction_id,
                status=tp_order.status,
                good_for=tp_order.good_for,
                comment=tp_order.comment
            )
            
            # Send replace request to Alpaca - this creates a NEW order and marks old one as REPLACED
            replacement_order = self.modify_order(old_broker_order_id, temp_order)
            
            if not replacement_order:
                raise Exception(f"Failed to replace Alpaca TP order {old_broker_order_id} - modify_order returned None")
            
            # Create NEW database order record with the replacement order details
            new_broker_order_id = replacement_order.broker_order_id
            new_tp_order = TradingOrder(
                account_id=tp_order.account_id,
                symbol=tp_order.symbol,
                quantity=tp_order.quantity,
                side=tp_order.side,
                order_type=tp_order.order_type,
                limit_price=new_tp_price,
                stop_price=tp_order.stop_price,
                transaction_id=tp_order.transaction_id,
                status=replacement_order.status,  # Use status from Alpaca
                broker_order_id=new_broker_order_id,
                depends_on_order=tp_order.depends_on_order,
                depends_order_status_trigger=tp_order.depends_order_status_trigger,
                expert_recommendation_id=tp_order.expert_recommendation_id,
                open_type=tp_order.open_type,
                # The TP mark, not the broker mapping's comment (None): a replaced ROOT TP with
                # no mark reads as a pending close and skips the exit rules.
                comment=self._generate_replacement_tpsl_comment("TP", tp_order),
                data=tp_order.data,  # Preserve TP/SL metadata
                good_for=tp_order.good_for,
                created_at=datetime.now(timezone.utc)
            )
            
            new_order_id = add_instance(new_tp_order, expunge_after_flush=True)
            
            logger.info(
                f"Successfully replaced Alpaca TP order: "
                f"Old database_id={old_order_id}, broker_order_id={old_broker_order_id} → "
                f"New database_id={new_order_id}, broker_order_id={new_broker_order_id}, "
                f"New price=${new_tp_price:.2f}"
            )
            
            # Refresh orders from broker to sync the old order status (should now be REPLACED)
            logger.debug(f"Refreshing orders from broker to sync old TP order {old_broker_order_id} status to REPLACED")
            self.refresh_orders()
            
        except Exception as e:
            logger.error(
                f"Error replacing broker TP order {tp_order.broker_order_id}: {e}",
                exc_info=True
            )
            raise

    def _update_broker_sl_order(self, sl_order: TradingOrder, new_sl_price: float) -> None:
        """
        Replace an already-submitted Alpaca SL order with a new price.
        
        IMPORTANT: Alpaca's replace_order only works on orders in specific states:
        - Can replace: new, pending_new, held
        - Cannot replace: accepted, filled, cancelled, expired, rejected
        
        Our testing shows "accepted" orders CANNOT be replaced (error 42210000).
        This means we can only replace orders that haven't been accepted by the broker yet.
        
        Alpaca's replace_order API creates a NEW replacement order and marks the original as REPLACED.
        This method creates a NEW database record for the replacement order to preserve order history.
        
        Process:
        1. Store old order details (database ID and broker_order_id)
        2. Create temporary order with new stop_price for API call
        3. Submit replacement request to Alpaca (creates NEW order at broker)
        4. Create NEW TradingOrder database record with replacement broker_order_id
        5. Call refresh_orders() to mark old order as REPLACED
        
        After this method:
        - Old database order: status=REPLACED (synced by refresh_orders)
        - New database order: status=NEW/ACCEPTED with new broker_order_id
        
        Args:
            sl_order: The SL order TradingOrder object (with broker_order_id set)
            new_sl_price: The new stop loss price
        """
        try:
            if not self.client:
                raise ValueError("Alpaca client not initialized")
            
            if not sl_order.broker_order_id:
                logger.warning(f"SL order {sl_order.id} has no broker_order_id, cannot update at Alpaca")
                return
            
            # Store old order identifiers for logging
            old_order_id = sl_order.id
            old_broker_order_id = sl_order.broker_order_id
            
            logger.info(
                f"Replacing Alpaca SL order {old_broker_order_id} (database ID: {old_order_id}) "
                f"from ${sl_order.stop_price:.2f} to ${new_sl_price:.2f}"
            )
            
            # Create temporary order for API call with new price
            # We don't modify sl_order itself since we'll create a NEW database record
            temp_order = TradingOrder(
                transaction_id=sl_order.transaction_id,
                broker_order_id=old_broker_order_id,  # For the API call
                symbol=sl_order.symbol,
                quantity=sl_order.quantity,
                side=sl_order.side,
                order_type=sl_order.order_type,
                # good_for, NOT time_in_force: TradingOrder has never had a
                # time_in_force field, so this both dropped the kwarg AND raised
                # AttributeError on the READ. Matches _update_broker_tp_order.
                good_for=sl_order.good_for,
                stop_price=new_sl_price,  # New price
                limit_price=sl_order.limit_price,
                status=sl_order.status,
                comment=sl_order.comment,
            )
            
            # Send replace request to Alpaca - this creates a NEW order and marks old one as REPLACED
            replacement_order = self.modify_order(old_broker_order_id, temp_order)
            
            if not replacement_order:
                raise Exception(f"Failed to replace Alpaca SL order {old_broker_order_id} - modify_order returned None")
            
            # Create NEW database record for the replacement order
            new_tp_order = TradingOrder(
                # account_id is NOT NULL: without it this insert failed AFTER the broker had
                # already replaced the stop, leaving the DB on the old, REPLACED row.
                account_id=sl_order.account_id,
                transaction_id=sl_order.transaction_id,
                broker_order_id=replacement_order.broker_order_id,  # NEW broker order ID
                symbol=sl_order.symbol,
                quantity=sl_order.quantity,
                side=sl_order.side,
                order_type=sl_order.order_type,
                good_for=sl_order.good_for,
                stop_price=new_sl_price,
                limit_price=sl_order.limit_price,
                status=replacement_order.status,  # Status from broker (typically NEW or ACCEPTED)
                depends_on_order=sl_order.depends_on_order,
                depends_order_status_trigger=sl_order.depends_order_status_trigger,
                expert_recommendation_id=sl_order.expert_recommendation_id,
                open_type=sl_order.open_type,
                data=sl_order.data,  # Preserve TP/SL metadata (as the TP replacement does)
                # The SL mark (see _update_broker_tp_order).
                comment=self._generate_replacement_tpsl_comment("SL", sl_order),
                created_at=datetime.now(timezone.utc),
            )
            
            # Add NEW order to database
            new_order_id = add_instance(new_tp_order, expunge_after_flush=True)
            
            logger.info(
                f"Successfully replaced Alpaca SL order - created NEW database record: "
                f"Old database_id={old_order_id}, Old broker_order_id={old_broker_order_id} → "
                f"New database_id={new_order_id}, New broker_order_id={replacement_order.broker_order_id}, "
                f"New price=${new_sl_price:.2f}"
            )
            
            # Refresh orders from broker to sync the old order status (will be marked REPLACED)
            logger.debug(
                f"Refreshing orders from broker to sync old SL order {old_broker_order_id} "
                f"(database ID: {old_order_id}) status to REPLACED"
            )
            self.refresh_orders()
            
        except Exception as e:
            logger.error(
                f"Error replacing broker SL order {sl_order.broker_order_id}: {e}",
                exc_info=True
            )
            raise
    
    def _replace_tp_order(self, existing_tp: TradingOrder, new_tp_price: float) -> TradingOrder:
        """
        Replace an existing TP order at Alpaca with a new price using replace_order API.
        
        Args:
            existing_tp: The existing TP order to replace
            new_tp_price: The new take profit price
            
        Returns:
            TradingOrder: The new TP order (old one marked as REPLACED)
        """
        try:
            from alpaca.trading.requests import ReplaceOrderRequest
            from ...core.db import add_instance, update_instance, get_db
            from sqlmodel import Session
            from ...core.types import OrderType as CoreOrderType
            
            logger.info(f"Replacing TP order {existing_tp.id} (broker_id={existing_tp.broker_order_id}) with new price ${new_tp_price:.2f}")
            
            # Build replace request - use STOP_LIMIT for both TP and SL
            replace_request = ReplaceOrderRequest(
                limit_price=new_tp_price,
                stop_price=new_tp_price  # STOP_LIMIT: trigger and execute at same price
            )
            
            # Send replace request to Alpaca
            replaced_order = self.client.replace_order_by_id(
                order_id=existing_tp.broker_order_id,
                order_data=replace_request
            )
            
            # Create new database record for the replacement order
            with Session(get_db().bind) as session:
                new_tp = TradingOrder(
                    account_id=existing_tp.account_id,
                    symbol=existing_tp.symbol,
                    quantity=existing_tp.quantity,
                    side=existing_tp.side,
                    order_type=CoreOrderType.SELL_STOP_LIMIT if existing_tp.side == OrderDirection.SELL else CoreOrderType.BUY_STOP_LIMIT,
                    limit_price=new_tp_price,
                    stop_price=new_tp_price,
                    transaction_id=existing_tp.transaction_id,
                    broker_order_id=str(replaced_order.id),
                    status=OrderStatus.PENDING_NEW,
                    depends_on_order=existing_tp.depends_on_order,
                    depends_order_status_trigger=existing_tp.depends_order_status_trigger,
                    expert_recommendation_id=existing_tp.expert_recommendation_id,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=f"TP STOP_LIMIT (replaced {existing_tp.id})",
                    created_at=datetime.now(timezone.utc)
                )
                session.add(new_tp)
                session.commit()
                session.refresh(new_tp)
                new_tp_id = new_tp.id
            
            # Mark old order as REPLACED
            existing_tp.status = OrderStatus.REPLACED
            update_instance(existing_tp)
            
            logger.info(f"Successfully replaced TP: old={existing_tp.id}, new={new_tp_id}, broker_id={replaced_order.id}")
            
            # Refresh to sync broker state
            self.refresh_orders()
            
            # Return the new order
            return get_instance(TradingOrder, new_tp_id)
            
        except Exception as e:
            logger.error(f"Error replacing TP order {existing_tp.id}: {e}", exc_info=True)
            raise
    
    def _replace_sl_order(self, existing_sl: TradingOrder, new_sl_price: float) -> TradingOrder:
        """
        Replace an existing SL order at Alpaca with a new price using replace_order API.
        
        Args:
            existing_sl: The existing SL order to replace
            new_sl_price: The new stop loss price
            
        Returns:
            TradingOrder: The new SL order (old one marked as REPLACED)
        """
        try:
            from alpaca.trading.requests import ReplaceOrderRequest
            from ...core.db import add_instance, update_instance, get_db
            from sqlmodel import Session
            from ...core.types import OrderType as CoreOrderType
            
            logger.info(f"Replacing SL order {existing_sl.id} (broker_id={existing_sl.broker_order_id}) with new price ${new_sl_price:.2f}")
            
            # Build replace request - use STOP_LIMIT for both TP and SL
            replace_request = ReplaceOrderRequest(
                limit_price=new_sl_price,
                stop_price=new_sl_price  # STOP_LIMIT: trigger and execute at same price
            )
            
            # Send replace request to Alpaca
            replaced_order = self.client.replace_order_by_id(
                order_id=existing_sl.broker_order_id,
                order_data=replace_request
            )
            
            # Create new database record for the replacement order
            with Session(get_db().bind) as session:
                new_sl = TradingOrder(
                    account_id=existing_sl.account_id,
                    symbol=existing_sl.symbol,
                    quantity=existing_sl.quantity,
                    side=existing_sl.side,
                    order_type=CoreOrderType.SELL_STOP_LIMIT if existing_sl.side == OrderDirection.SELL else CoreOrderType.BUY_STOP_LIMIT,
                    limit_price=new_sl_price,
                    stop_price=new_sl_price,
                    transaction_id=existing_sl.transaction_id,
                    broker_order_id=str(replaced_order.id),
                    status=OrderStatus.PENDING_NEW,
                    depends_on_order=existing_sl.depends_on_order,
                    depends_order_status_trigger=existing_sl.depends_order_status_trigger,
                    expert_recommendation_id=existing_sl.expert_recommendation_id,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=f"SL STOP_LIMIT (replaced {existing_sl.id})",
                    created_at=datetime.now(timezone.utc)
                )
                session.add(new_sl)
                session.commit()
                session.refresh(new_sl)
                new_sl_id = new_sl.id
            
            # Mark old order as REPLACED
            existing_sl.status = OrderStatus.REPLACED
            update_instance(existing_sl)
            
            logger.info(f"Successfully replaced SL: old={existing_sl.id}, new={new_sl_id}, broker_id={replaced_order.id}")
            
            # Refresh to sync broker state
            self.refresh_orders()
            
            # Return the new order
            return get_instance(TradingOrder, new_sl_id)
            
        except Exception as e:
            logger.error(f"Error replacing SL order {existing_sl.id}: {e}", exc_info=True)
            raise
    
    def _replace_order_with_stop_limit(self, existing_order: TradingOrder, tp_price: float, sl_price: float) -> TradingOrder:
        """
        Replace an existing TP or SL order with a STOP_LIMIT order containing both TP and SL.
        
        This is the critical method for Alpaca's constraint - they only allow ONE opposite-direction order.
        When setting both TP and SL together, or adding TP to existing SL (or vice versa),
        we replace the single existing order with a STOP_LIMIT that has both prices.
        
        Args:
            existing_order: The existing TP or SL order to replace
            tp_price: The take profit (limit) price
            sl_price: The stop loss (trigger) price
            
        Returns:
            TradingOrder: The new STOP_LIMIT order with both TP and SL (old one marked as REPLACED)
        """
        try:
            from alpaca.trading.requests import ReplaceOrderRequest
            from ...core.db import add_instance, update_instance, get_db, get_instance
            from sqlmodel import Session
            from ...core.types import OrderType as CoreOrderType
            
            logger.info(f"Replacing order {existing_order.id} (broker_id={existing_order.broker_order_id}) with STOP_LIMIT (TP=${tp_price:.2f}, SL=${sl_price:.2f})")
            
            # Build replace request - STOP_LIMIT with both prices
            replace_request = ReplaceOrderRequest(
                limit_price=tp_price,  # Take profit execution price
                stop_price=sl_price    # Stop loss trigger price
            )
            
            # Send replace request to Alpaca
            replaced_order = self.client.replace_order_by_id(
                order_id=existing_order.broker_order_id,
                order_data=replace_request
            )
            
            # Determine correct order type based on side
            if existing_order.side == OrderDirection.SELL:
                order_type = CoreOrderType.SELL_STOP_LIMIT
            else:
                order_type = CoreOrderType.BUY_STOP_LIMIT
            
            # Create new database record for the replacement order
            with Session(get_db().bind) as session:
                new_order = TradingOrder(
                    account_id=existing_order.account_id,
                    symbol=existing_order.symbol,
                    quantity=existing_order.quantity,
                    side=existing_order.side,
                    order_type=order_type,
                    limit_price=tp_price,
                    stop_price=sl_price,
                    transaction_id=existing_order.transaction_id,
                    broker_order_id=str(replaced_order.id),
                    status=OrderStatus.PENDING_NEW,
                    depends_on_order=existing_order.depends_on_order,
                    depends_order_status_trigger=existing_order.depends_order_status_trigger,
                    expert_recommendation_id=existing_order.expert_recommendation_id,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=f"TP/SL STOP_LIMIT (replaced {existing_order.id})",
                    created_at=datetime.now(timezone.utc)
                )
                session.add(new_order)
                session.commit()
                session.refresh(new_order)
                new_order_id = new_order.id
            
            # Mark old order as REPLACED
            existing_order.status = OrderStatus.REPLACED
            update_instance(existing_order)
            
            logger.info(f"Successfully replaced with STOP_LIMIT: old={existing_order.id}, new={new_order_id}, broker_id={replaced_order.id}")
            
            # Refresh to sync broker state
            self.refresh_orders()
            
            # Return the new order
            return get_instance(TradingOrder, new_order_id)
            
        except Exception as e:
            logger.error(f"Error replacing order {existing_order.id} with STOP_LIMIT: {e}", exc_info=True)
            raise
    
    def _is_tp_order(self, order: TradingOrder, entry_order: TradingOrder) -> bool:
        """
        Determine if an order is a take profit order based on its characteristics.
        
        TP orders are identified by:
        - Having limit_price set (exit at better price than entry)
        - Side opposite to entry order
        - For BUY entry: TP is SELL with limit_price > entry price
        - For SELL entry: TP is BUY with limit_price < entry price
        
        Supports legacy order types: SELL_LIMIT, BUY_LIMIT, STOP_LIMIT, OTO, OCO
        """
        if not order.limit_price:
            return False
        
        # TP is opposite side of entry
        if entry_order.side == OrderDirection.BUY:
            return order.side == OrderDirection.SELL and order.limit_price > (fill_price(entry_order) or 0)
        else:
            return order.side == OrderDirection.BUY and order.limit_price < (fill_price(entry_order) or 0)
    
    def _is_sl_order(self, order: TradingOrder, entry_order: TradingOrder) -> bool:
        """
        Determine if an order is a stop loss order based on its characteristics.
        
        SL orders are identified by:
        - Having stop_price set (exit at worse price than entry)
        - Side opposite to entry order
        - For BUY entry: SL is SELL with stop_price < entry price
        - For SELL entry: SL is BUY with stop_price > entry price
        
        Supports legacy order types: SELL_STOP, BUY_STOP, STOP_LIMIT, OTO, OCO
        """
        if not order.stop_price:
            return False
        
        # SL is opposite side of entry
        if entry_order.side == OrderDirection.BUY:
            return order.side == OrderDirection.SELL and order.stop_price < (fill_price(entry_order) or 0)
        else:
            return order.side == OrderDirection.BUY and order.stop_price > (fill_price(entry_order) or 0)
    
    def adjust_tp(self, transaction: Transaction, new_tp_price: float, source: str = "") -> bool:
        """
        Adjust take profit for a transaction.

        Args:
            transaction: Transaction to adjust TP for
            new_tp_price: New take profit price
            source: Origin of adjustment (e.g. "manual", "ruleset", "smart_risk_manager")

        Returns:
            bool: True if adjustment succeeded
        """
        return self.adjust_tp_sl(transaction, new_tp_price=new_tp_price, new_sl_price=None, source=source)

    def adjust_sl(self, transaction: Transaction, new_sl_price: float, source: str = "") -> bool:
        """
        Adjust stop loss for a transaction.

        Args:
            transaction: Transaction to adjust SL for
            new_sl_price: New stop loss price
            source: Origin of adjustment (e.g. "manual", "ruleset", "smart_risk_manager")

        Returns:
            bool: True if adjustment succeeded
        """
        return self.adjust_tp_sl(transaction, new_tp_price=None, new_sl_price=new_sl_price, source=source)

    def adjust_tp_sl(
        self,
        transaction: Transaction,
        new_tp_price: float | None = None,
        new_sl_price: float | None = None,
        source: str = ""
    ) -> bool:
        """
        Adjust take profit and/or stop loss for a transaction.

        This is the main implementation for transaction-level TP/SL management. It handles:
        - Entry order in PENDING state (creates/updates WAITING_TRIGGER orders)
        - Entry order FILLED (creates/updates broker orders)
        - Mixed states (OCO vs separate TP/SL orders)

        Args:
            transaction: Transaction to adjust
            new_tp_price: New take profit price (None = don't adjust TP)
            new_sl_price: New stop loss price (None = don't adjust SL)
            source: Origin of adjustment (e.g. "manual", "ruleset", "smart_risk_manager")

        Returns:
            bool: True if adjustment succeeded
        """
        return self._adjust_tpsl_internal(
            transaction=transaction,
            new_tp_price=new_tp_price,
            new_sl_price=new_sl_price,
            source=source
        )

    def _adjust_tpsl_internal(
        self,
        transaction: Transaction,
        new_tp_price: float | None = None,
        new_sl_price: float | None = None,
        source: str = ""
    ) -> bool:
        """
        Internal unified helper for adjusting TP and/or SL.

        This consolidates all the duplicated logic from adjust_tp(), adjust_sl(), and adjust_tp_sl().

        Args:
            transaction: Transaction to adjust
            new_tp_price: New take profit price (None = don't adjust TP)
            new_sl_price: New stop loss price (None = don't adjust SL)
            source: Origin of adjustment (e.g. "manual", "ruleset", "smart_risk_manager")

        Returns:
            bool: True if adjustment succeeded
        """
        try:
            # Capture old values before any modification for activity logging
            old_tp = transaction.take_profit
            old_sl = transaction.stop_loss

            adjustment_type = []
            if new_tp_price is not None:
                adjustment_type.append(f"TP=${new_tp_price:.2f}")
            if new_sl_price is not None:
                adjustment_type.append(f"SL=${new_sl_price:.2f}")
            source_label = f" (source: {source})" if source else ""
            logger.info(f"Adjusting {', '.join(adjustment_type)} for transaction {transaction.id}{source_label}")
            
            # Use a single session context to avoid SQLAlchemy session conflicts
            from sqlmodel import Session, select
            with Session(get_db().bind) as session:
                # 1. Get fresh transaction in this session (avoids session attachment conflicts)
                transaction_in_session = session.get(Transaction, transaction.id)
                if not transaction_in_session:
                    logger.error(f"Transaction {transaction.id} not found in database")
                    return False

                # Manual-override lock enforcement: if the user has locked a side,
                # drop any non-manual update to that side BEFORE any work happens.
                # Manual updates always pass through and also set/keep the lock.
                # NOTE: a call with BOTH prices None from the start is a RECONCILE
                # request — it falls through so the standing exit order gets rebuilt
                # (or cancelled) to match the transaction's current TP/SL values.
                requested_any = new_tp_price is not None or new_sl_price is not None
                if requested_any and source != "manual":
                    # A rule or an expert computing on prices from before a split that is not applied yet; its level would be
                    # divided once more when it is.
                    from ...core.split_day import open_question
                    question = open_question(self.id, transaction_in_session.symbol,
                                             opened=transaction_in_session.open_date or transaction_in_session.created_at)
                    if question:
                        logger.error(f"TP/SL of transaction {transaction.id} not changed ({source or 'auto'}): {question}")
                        return False
                if source == "manual":
                    if new_tp_price is not None:
                        transaction_in_session.tp_manual_override = True
                    if new_sl_price is not None:
                        transaction_in_session.sl_manual_override = True
                    forget_owner_cancel(transaction_in_session)
                    # The owner's intent survives whatever happens below, the "unchanged" return included.
                    session.add(transaction_in_session)
                    session.commit()
                else:
                    if new_tp_price is not None and transaction_in_session.tp_manual_override:
                        logger.info(
                            f"Transaction {transaction.id}: ignoring {source or 'auto'} TP adjustment "
                            f"to ${new_tp_price:.2f} — TP is manually locked (current ${transaction_in_session.take_profit})"
                        )
                        new_tp_price = None
                    if new_sl_price is not None and transaction_in_session.sl_manual_override:
                        logger.info(
                            f"Transaction {transaction.id}: ignoring {source or 'auto'} SL adjustment "
                            f"to ${new_sl_price:.2f} — SL is manually locked (current ${transaction_in_session.stop_loss})"
                        )
                        new_sl_price = None
                    if requested_any and new_tp_price is None and new_sl_price is None:
                        logger.debug(
                            f"Transaction {transaction.id}: all sides of {source or 'auto'} TP/SL "
                            f"adjustment are manually locked — nothing to do"
                        )
                        return True  # Not a failure — caller asked for changes that are blocked by policy

                # 2. Get entry order (first market/limit order for this transaction, not TP/SL)
                entry_order = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.transaction_id == transaction.id,
                        TradingOrder.order_type.in_([
                            CoreOrderType.MARKET,
                            CoreOrderType.BUY_LIMIT,
                            CoreOrderType.SELL_LIMIT
                        ])
                    ).order_by(TradingOrder.created_at)
                ).first()

                if not entry_order:
                    logger.error(f"No entry order found for transaction {transaction.id}")
                    return False

                # WHICH ORDERS ARE EXIT LEGS -- review finding C1, 2026-09-29. This used to be
                # "every non-terminal order but the first entry", which swept up whatever ELSE
                # was working on the transaction: a FactorRanker rebalance's market SELL (trim)
                # or BUY (add). The filled-entry path then cancelled that order at the broker
                # (reversing a trim, killing an add), staged the new stop to wait for IT to be
                # cancelled, and reported success. Only the position's OWN resting protection
                # (TransactionHelper.is_resting_protection: OCO/OTO, broker legs, TP/SL-marked
                # rows, never MARKET) is maintained here; every other working order is left
                # exactly as it is -- it only changes the SIZE the protection must cover.
                from ba2_common.core.TransactionHelper import TransactionHelper
                from ba2_common.core.trade_store import orders_where
                entry_filled = entry_order.status in OrderStatus.get_executed_statuses()
                # The size the protection must cover once the working orders fill; None while
                # the entry itself is unfilled (that path sizes on the entry order).
                post_fill_qty = None
                if entry_filled:
                    txn_orders = orders_where(transaction_id=transaction.id)
                    try:
                        post_fill_qty = TransactionHelper.post_fill_position_quantity(
                            transaction_in_session, entry_order.side, txn_orders)
                    except ValueError as e:
                        # An executed row with no filled_qty (legacy rows exist). With nothing
                        # else working, the position is what it has always been sized as here
                        # -- transaction.quantity -- so keep that, loudly. With an add, trim or
                        # close in flight there is no way to know what the leg must cover:
                        # refuse rather than guess.
                        in_flight = [o for o in txn_orders
                                     if o.status in (OrderStatus.get_unfilled_statuses()
                                                     | OrderStatus.get_unsent_statuses())
                                     and o.id != entry_order.id
                                     and not TransactionHelper.is_resting_protection(o)]
                        if in_flight:
                            logger.error(
                                f"Refusing TP/SL adjustment for transaction {transaction.id}: {e}, "
                                f"and order(s) {[o.id for o in in_flight]} are still working")
                            return False
                        logger.error(
                            f"Transaction {transaction.id}: {e}; sizing its exit on "
                            f"transaction.quantity={transaction_in_session.quantity} as before")

                # 3. Early skip check: if values unchanged and the existing exit orders already
                # have the right STRUCTURE (OCO vs plain limit vs plain stop) and prices, skip.
                tp_unchanged = (new_tp_price is None or
                               (transaction_in_session.take_profit is not None and
                                abs(transaction_in_session.take_profit - new_tp_price) < 0.01))
                sl_unchanged = (new_sl_price is None or
                               (transaction_in_session.stop_loss is not None and
                                abs(transaction_in_session.stop_loss - new_sl_price) < 0.01))

                if tp_unchanged and sl_unchanged:
                    target_spec = self._target_exit_spec(transaction_in_session, entry_order)
                    valid_tpsl_orders = session.exec(
                        select(TradingOrder).where(
                            TradingOrder.transaction_id == transaction.id,
                            TradingOrder.order_type.in_([
                                CoreOrderType.OCO,
                                CoreOrderType.SELL_LIMIT, CoreOrderType.BUY_LIMIT,
                                CoreOrderType.SELL_STOP, CoreOrderType.BUY_STOP
                            ]),
                            # an ended exit is not one, and one being cancelled is about to be none
                            TradingOrder.status.notin_([
                                *OrderStatus.get_terminal_statuses(), OrderStatus.PENDING_CANCEL
                            ])
                        )
                    ).all()
                    valid_tpsl_orders = [o for o in valid_tpsl_orders
                                         if TransactionHelper.is_resting_protection(o)]

                    if target_spec is None:
                        if not valid_tpsl_orders:
                            logger.info(f"Skipping TP/SL adjustment for transaction {transaction.id}: "
                                       f"no TP/SL set and no exit orders exist")
                            return True
                        # else: fall through to cancel the leftover exit orders
                    elif valid_tpsl_orders:
                        target_type, want_tp, want_sl, _ = target_spec
                        orders_match = True
                        container_ids = {o.id for o in valid_tpsl_orders
                                         if o.order_type == target_type
                                         and target_type in (CoreOrderType.OCO, CoreOrderType.OTO)}
                        for order in valid_tpsl_orders:
                            if order.parent_order_id is not None and order.parent_order_id in container_ids:
                                # A LEG of the bracket being kept (Alpaca's OCO stop leg is a
                                # SELL_STOP child row, typically HELD): not a second exit order of
                                # the wrong type. Measured on the side it carries only -- the
                                # container holds the other price and the size. Before this, every
                                # unchanged pass on an OCO position cancelled and re-placed it
                                # (prod 2026-12-03, MSM/TTMI "Adjusted SL $97.97 -> $97.97").
                                is_stop_leg = order.order_type in (CoreOrderType.SELL_STOP, CoreOrderType.BUY_STOP)
                                leg_want = want_sl if is_stop_leg else want_tp
                                leg_price = order.stop_price if is_stop_leg else order.limit_price
                                if leg_want is not None and (leg_price is None or abs(leg_price - leg_want) >= 0.01):
                                    logger.debug(f"Exit leg {order.id} of {order.parent_order_id} is at "
                                                 f"{leg_price}, expected ${leg_want:.2f}")
                                    orders_match = False
                                    break
                                continue
                            if order.order_type != target_type:
                                logger.debug(f"Exit order {order.id} is {order.order_type}, target structure is {target_type}")
                                orders_match = False
                                break
                            if want_tp is not None and (order.limit_price is None or abs(order.limit_price - want_tp) >= 0.01):
                                logger.debug(f"Exit order {order.id} has TP={order.limit_price}, expected ${want_tp:.2f}")
                                orders_match = False
                                break
                            if want_sl is not None and (order.stop_price is None or abs(order.stop_price - want_sl) >= 0.01):
                                logger.debug(f"Exit order {order.id} has SL={order.stop_price}, expected ${want_sl:.2f}")
                                orders_match = False
                                break
                            # The right price on the wrong SIZE is not "unchanged": an add or a
                            # trim moves the position the leg has to cover. A leg of an OCO
                            # container is sized by its container; a leg of an ENTRY's or
                            # ADD's own complex order covers that order's shares only, so it
                            # is measured too (a 5-share leg of an add to a 10-share position
                            # with no stop of its own read as "already protected").
                            sized_here = order.parent_order_id is None
                            if not sized_here:
                                leg_parent = session.get(TradingOrder, order.parent_order_id)
                                sized_here = (leg_parent is not None and not
                                              TransactionHelper.is_resting_protection(leg_parent))
                            if (post_fill_qty is not None and sized_here
                                    and (order.quantity is None
                                         or abs(float(order.quantity) - post_fill_qty) > 1e-9)):
                                logger.debug(f"Exit order {order.id} covers {order.quantity}, "
                                             f"position after working orders fill is {post_fill_qty}")
                                orders_match = False
                                break

                        if orders_match:
                            logger.info(f"Skipping TP/SL adjustment for transaction {transaction.id}: "
                                       f"values unchanged and {len(valid_tpsl_orders)} valid order(s) already exist with correct structure and prices")
                            return True
                        else:
                            logger.info(f"Proceeding with TP/SL adjustment for transaction {transaction.id}: "
                                       f"existing orders have wrong structure or prices")

                # 4. Update transaction (source of truth)
                forget_owner_cancel(transaction_in_session)
                if new_tp_price is not None:
                    transaction_in_session.take_profit = new_tp_price
                if new_sl_price is not None:
                    transaction_in_session.stop_loss = new_sl_price
                session.add(transaction_in_session)
                session.commit()

                # 4b. The shares are pledged to an open short call (alpaca_cover_protection):
                # the values above ARE stored (the source of truth, re-staged when the call is
                # gone) but nothing may be put on the shares meanwhile. Not a failure.
                if is_protection_suspended(transaction_in_session):
                    logger.warning(
                        f"Transaction {transaction.id} ({transaction_in_session.symbol}): "
                        f"TP={transaction_in_session.take_profit} SL={transaction_in_session.stop_loss} "
                        f"stored{source_label} but NOT staged at the broker -- the shares are "
                        f"pledged to an open short call (protection suspended until it is gone)")
                    return True

                # 5. Find the existing exit orders: the position's resting PROTECTION that is
                # still working (see the C1 note above). A FILLED leg is excluded -- it fired,
                # protects nothing and has nothing left to cancel. A PARTIALLY_FILLED one is
                # NOT: it still holds its remainder at the broker, so it must be cancelled
                # before its replacement goes in (dev 2026-11-05 CELH: skipping it sent a new
                # OCO the broker rejected for insufficient qty, and the remainder kept no stop).
                all_orders = [
                    o for o in session.exec(
                        select(TradingOrder).where(
                            TradingOrder.transaction_id == transaction.id,
                            TradingOrder.status.notin_(OrderStatus.get_terminal_statuses()),
                            TradingOrder.id != entry_order.id
                        )
                    ).all()
                    if o.status != OrderStatus.FILLED
                    and TransactionHelper.is_resting_protection(o)
                ]

                # 6. Decide target structure from what's actually set (see _target_exit_spec):
                # both -> OCO, TP-only -> plain limit, SL-only -> plain stop, neither -> no exit order.
                spec = self._target_exit_spec(transaction_in_session, entry_order)

                spec_desc = f"{spec[0].value} TP={spec[1]} SL={spec[2]}" if spec else "none (cancel exits)"
                logger.debug(f"Entry order {entry_order.id} status: {entry_order.status}, "
                           f"existing exit orders: {[o.id for o in all_orders]}, "
                           f"target exit structure: {spec_desc}")

                # 7. Determine action based on entry order state
                result = False
                if entry_order.status in (OrderStatus.get_unsent_statuses() | OrderStatus.get_unfilled_statuses()):
                    # Entry not filled yet - maintain a WAITING_TRIGGER exit order that
                    # fires when the entry fills
                    result = self._handle_unfilled_entry_exit(
                        session, transaction_in_session, entry_order, spec, all_orders
                    )

                elif entry_order.status in OrderStatus.get_executed_statuses():
                    # Entry filled - work with broker
                    result = self._handle_filled_entry_exit(
                        session, transaction_in_session, entry_order, spec, all_orders,
                        quantity=post_fill_qty,
                    )

                else:
                    logger.warning(f"Entry order {entry_order.id} in unexpected state: {entry_order.status.value}")
                    result = False
                
                # Log activity for TP/SL adjustment
                if result:
                    try:
                        from ...core.db import log_activity
                        from ...core.types import ActivityLogSeverity, ActivityLogType

                        adjustment_desc = []
                        if new_tp_price is not None:
                            old_tp_str = f"${old_tp:.2f}" if old_tp else "none"
                            adjustment_desc.append(f"TP {old_tp_str} → ${new_tp_price:.2f}")
                        if new_sl_price is not None:
                            old_sl_str = f"${old_sl:.2f}" if old_sl else "none"
                            adjustment_desc.append(f"SL {old_sl_str} → ${new_sl_price:.2f}")

                        source_suffix = f" (source: {source})" if source else ""
                        log_activity(
                            severity=ActivityLogSeverity.SUCCESS,
                            activity_type=ActivityLogType.TP_SL_ADJUSTED,
                            description=f"Adjusted {' and '.join(adjustment_desc)} for {transaction_in_session.symbol}{source_suffix}",
                            data={
                                "transaction_id": transaction_in_session.id,
                                "symbol": transaction_in_session.symbol,
                                "old_tp": old_tp,
                                "new_tp": new_tp_price,
                                "old_sl": old_sl,
                                "new_sl": new_sl_price,
                                "source": source,
                                "entry_order_status": entry_order.status.value
                            },
                            source_account_id=self.id,
                            source_expert_id=transaction_in_session.expert_id
                        )
                    except Exception as log_error:
                        logger.warning(f"Failed to log TP/SL adjustment activity: {log_error}")

                else:
                    # result=False without exception means broker rejected the order
                    try:
                        from ...core.db import log_activity
                        from ...core.types import ActivityLogSeverity, ActivityLogType

                        adjustment_desc = []
                        if new_tp_price is not None:
                            old_tp_str = f"${old_tp:.2f}" if old_tp else "none"
                            adjustment_desc.append(f"TP {old_tp_str} → ${new_tp_price:.2f}")
                        if new_sl_price is not None:
                            old_sl_str = f"${old_sl:.2f}" if old_sl else "none"
                            adjustment_desc.append(f"SL {old_sl_str} → ${new_sl_price:.2f}")

                        source_suffix = f" (source: {source})" if source else ""
                        log_activity(
                            severity=ActivityLogSeverity.FAILURE,
                            activity_type=ActivityLogType.TP_SL_ADJUSTED,
                            description=f"Failed to adjust {' and '.join(adjustment_desc)} for {transaction_in_session.symbol}{source_suffix}: broker rejected order",
                            data={
                                "transaction_id": transaction_in_session.id,
                                "symbol": transaction_in_session.symbol,
                                "old_tp": old_tp,
                                "new_tp": new_tp_price,
                                "old_sl": old_sl,
                                "new_sl": new_sl_price,
                                "source": source,
                                "error": "broker rejected order"
                            },
                            source_account_id=self.id,
                            source_expert_id=transaction_in_session.expert_id
                        )
                    except Exception as log_error:
                        logger.warning(f"Failed to log TP/SL adjustment failure activity: {log_error}")

                return result
                    
        except Exception as e:
            logger.error(f"Error adjusting TP/SL for transaction {transaction.id}: {e}", exc_info=True)
            
            # Log activity for failed TP/SL adjustment
            try:
                from ...core.db import log_activity
                from ...core.types import ActivityLogSeverity, ActivityLogType

                adjustment_desc = []
                if new_tp_price is not None:
                    old_tp_str = f"${old_tp:.2f}" if old_tp else "none"
                    adjustment_desc.append(f"TP {old_tp_str} → ${new_tp_price:.2f}")
                if new_sl_price is not None:
                    old_sl_str = f"${old_sl:.2f}" if old_sl else "none"
                    adjustment_desc.append(f"SL {old_sl_str} → ${new_sl_price:.2f}")

                source_suffix = f" (source: {source})" if source else ""
                log_activity(
                    severity=ActivityLogSeverity.FAILURE,
                    activity_type=ActivityLogType.TP_SL_ADJUSTED,
                    description=f"Failed to adjust {' and '.join(adjustment_desc)} for {transaction.symbol}{source_suffix}: {str(e)}",
                    data={
                        "transaction_id": transaction.id,
                        "symbol": transaction.symbol,
                        "old_tp": old_tp,
                        "new_tp": new_tp_price,
                        "old_sl": old_sl,
                        "new_sl": new_sl_price,
                        "source": source,
                        "error": str(e)
                    },
                    source_account_id=self.id,
                    source_expert_id=transaction.expert_id
                )
            except Exception as log_error:
                logger.warning(f"Failed to log TP/SL adjustment failure activity: {log_error}")
            
            return False
    
    def _handle_pending_entry_tpsl(
        self,
        session: Session,
        transaction: Transaction,
        entry_order: TradingOrder,
        new_tp_price: float | None,
        new_sl_price: float | None,
        existing_tp: TradingOrder | None,
        existing_sl: TradingOrder | None,
        existing_oco: TradingOrder | None,
        need_oco: bool
    ) -> bool:
        """Handle TP/SL adjustment when entry order is still pending (not sent to broker).
        
        Note: Entry orders may have quantity=0 at this stage because quantity is calculated
        later by the risk management system. TP/SL orders created here will have their
        quantity synced from the parent order when it's submitted to the broker.
        """
        
        # Skip quantity validation for dependent orders (orders with parent_order_id)
        # Dependent orders (TP/SL) get their quantity from the parent entry order
        if entry_order.depends_on_order is not None:
            logger.debug(
                f"Skipping quantity validation for dependent order {entry_order.id} "
                f"(parent order: {entry_order.depends_on_order})"
            )
        elif not entry_order.quantity or entry_order.quantity <= 0:
            # Entry order without parent has quantity=0 - this is normal for PENDING orders
            # The quantity will be calculated by risk management and synced to dependent orders
            logger.debug(
                f"Entry order {entry_order.id} has quantity {entry_order.quantity} - "
                f"TP/SL orders will be created with quantity=0 and synced later"
            )
        
        if need_oco:
            # Need OCO order with both TP and SL
            if existing_oco:
                # Update existing OCO
                if new_tp_price is not None:
                    existing_oco.limit_price = new_tp_price
                if new_sl_price is not None:
                    existing_oco.stop_price = new_sl_price
                session.add(existing_oco)
                session.commit()
                logger.info(f"Updated pending OCO order {existing_oco.id}")
            else:
                # Cancel separate TP/SL orders if they exist
                if existing_tp:
                    existing_tp.status = OrderStatus.CANCELED
                    session.add(existing_tp)
                if existing_sl:
                    existing_sl.status = OrderStatus.CANCELED
                    session.add(existing_sl)
                
                # Create new OCO order
                oco_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
                oco_comment = self._generate_tpsl_comment("TPSL", self.id, transaction.id, entry_order.id)
                
                # Double-check TP/SL values before creating OCO order
                if not transaction.take_profit or transaction.take_profit <= 0:
                    logger.error(f"Cannot create OCO order for transaction {transaction.id}: invalid take_profit {transaction.take_profit}")
                    return False
                if not transaction.stop_loss or transaction.stop_loss <= 0:
                    logger.error(f"Cannot create OCO order for transaction {transaction.id}: invalid stop_loss {transaction.stop_loss}")
                    return False
                
                oco_order = TradingOrder(
                    account_id=self.id,
                    symbol=entry_order.symbol,
                    quantity=entry_order.quantity,
                    side=oco_side,
                    order_type=CoreOrderType.OCO,
                    limit_price=transaction.take_profit,
                    stop_price=transaction.stop_loss,
                    transaction_id=transaction.id,
                    status=OrderStatus.WAITING_TRIGGER,  # Dependent order should wait for trigger
                    depends_on_order=entry_order.id,
                    depends_order_status_trigger=OrderStatus.FILLED,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=oco_comment,
                    data={
                        "tp_percent_target": self._calculate_tp_percent(entry_order, transaction.take_profit) if transaction.take_profit else 0,
                        "sl_percent_target": self._calculate_sl_percent(entry_order, transaction.stop_loss) if transaction.stop_loss else 0,
                        "tpsl_reference_price": self._tpsl_reference_price(entry_order, transaction)
                    },
                    created_at=datetime.now(timezone.utc)
                )
                session.add(oco_order)
                session.commit()
                logger.info(f"Created pending OCO order {oco_order.id}")
        else:
            # Need separate TP and/or SL orders
            if new_tp_price is not None:
                if existing_oco:
                    # Had OCO, now only need TP - cancel OCO and create TP
                    existing_oco.status = OrderStatus.CANCELED
                    session.add(existing_oco)
                if existing_tp:
                    # Update existing TP
                    existing_tp.limit_price = new_tp_price
                    # Upgrade legacy order types
                    order_type_value = existing_tp.order_type.value if hasattr(existing_tp.order_type, 'value') else str(existing_tp.order_type)
                    if order_type_value not in ["sell_limit", "buy_limit"]:
                        tp_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
                        existing_tp.order_type = CoreOrderType.SELL_LIMIT if tp_side == OrderDirection.SELL else CoreOrderType.BUY_LIMIT
                    session.add(existing_tp)
                    session.commit()
                    logger.info(f"Updated pending TP order {existing_tp.id}")
                else:
                    # Create new TP order
                    tp_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
                    tp_comment = self._generate_tpsl_comment("TP", self.id, transaction.id, entry_order.id)
                    order_type = CoreOrderType.SELL_LIMIT if tp_side == OrderDirection.SELL else CoreOrderType.BUY_LIMIT
                    tp_order = TradingOrder(
                        account_id=self.id,
                        symbol=entry_order.symbol,
                        quantity=entry_order.quantity,
                        side=tp_side,
                        order_type=order_type,
                        limit_price=new_tp_price,
                        transaction_id=transaction.id,
                        status=OrderStatus.WAITING_TRIGGER,  # Dependent order should wait for trigger
                        depends_on_order=entry_order.id,
                        depends_order_status_trigger=OrderStatus.FILLED,
                        open_type=OrderOpenType.AUTOMATIC,
                        comment=tp_comment,
                        data={"tp_percent_target": self._calculate_tp_percent(entry_order, new_tp_price)},
                        created_at=datetime.now(timezone.utc)
                    )
                    session.add(tp_order)
                    session.commit()
                    logger.info(f"Created pending TP order {tp_order.id}")
            
            if new_sl_price is not None:
                if existing_oco:
                    # Had OCO, now only need SL - cancel OCO and create SL
                    existing_oco.status = OrderStatus.CANCELED
                    session.add(existing_oco)
                if existing_sl:
                    # Update existing SL
                    existing_sl.stop_price = new_sl_price
                    # Upgrade legacy order types
                    order_type_value = existing_sl.order_type.value if hasattr(existing_sl.order_type, 'value') else str(existing_sl.order_type)
                    if order_type_value not in ["sell_stop", "buy_stop"]:
                        sl_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
                        existing_sl.order_type = CoreOrderType.SELL_STOP if sl_side == OrderDirection.SELL else CoreOrderType.BUY_STOP
                    session.add(existing_sl)
                    session.commit()
                    logger.info(f"Updated pending SL order {existing_sl.id}")
                else:
                    # Create new SL order
                    sl_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
                    sl_comment = self._generate_tpsl_comment("SL", self.id, transaction.id, entry_order.id)
                    order_type = CoreOrderType.SELL_STOP if sl_side == OrderDirection.SELL else CoreOrderType.BUY_STOP
                    sl_order = TradingOrder(
                        account_id=self.id,
                        symbol=entry_order.symbol,
                        quantity=entry_order.quantity,
                        side=sl_side,
                        order_type=order_type,
                        stop_price=new_sl_price,
                        transaction_id=transaction.id,
                        status=OrderStatus.WAITING_TRIGGER,  # Dependent order should wait for trigger
                        depends_on_order=entry_order.id,
                        depends_order_status_trigger=OrderStatus.FILLED,
                        open_type=OrderOpenType.AUTOMATIC,
                        comment=sl_comment,
                        data={"sl_percent_target": self._calculate_sl_percent(entry_order, new_sl_price)},
                        created_at=datetime.now(timezone.utc)
                    )
                    session.add(sl_order)
                    session.commit()
                    logger.info(f"Created pending SL order {sl_order.id}")
        
        return True
    
    def _handle_filled_entry_tpsl(
        self,
        session: Session,
        transaction: Transaction,
        entry_order: TradingOrder,
        new_tp_price: float | None,
        new_sl_price: float | None,
        existing_tp: TradingOrder | None,
        existing_sl: TradingOrder | None,
        existing_oco: TradingOrder | None,
        all_orders: list,
        need_oco: bool
    ) -> bool:
        """Handle TP/SL adjustment when entry order is filled (at broker)."""
        
        # Cancel ALL existing TP/SL/OCO orders before creating new ones
        orders_to_cancel = []
        if existing_tp:
            orders_to_cancel.append(existing_tp)
        if existing_sl:
            orders_to_cancel.append(existing_sl)
        if existing_oco:
            orders_to_cancel.append(existing_oco)
        
        # Also check for any other non-terminal TP/SL orders we might have missed
        for order in all_orders:
            if order not in orders_to_cancel and order.id not in [
                existing_tp.id if existing_tp else None,
                existing_sl.id if existing_sl else None,
                existing_oco.id if existing_oco else None
            ]:
                orders_to_cancel.append(order)
        
        if orders_to_cancel:
            logger.info(f"Cancelling {len(orders_to_cancel)} existing TP/SL/OCO orders before creating new ones")
            for order in orders_to_cancel:
                if order.broker_order_id:
                    # Order at broker - cancel via API
                    try:
                        self.cancel_order(order.id)
                        logger.info(f"Cancelled broker order {order.id} (broker_id={order.broker_order_id})")
                    except Exception as e:
                        logger.warning(f"Failed to cancel broker order {order.id}: {e}")
                else:
                    # Pending order - just mark as cancelled in DB
                    order.status = OrderStatus.CANCELED
                    session.add(order)
                    logger.info(f"Cancelled pending order {order.id}")
            session.commit()
        
        # Create new order(s) at broker
        if need_oco:
            # Create OCO order with both TP and SL
            return self._create_broker_oco_order(session, transaction, entry_order, transaction.take_profit, transaction.stop_loss)
        else:
            # Create separate TP and/or SL orders
            success = True
            if new_tp_price is not None:
                success = success and self._create_broker_tp_order(session, transaction, entry_order, new_tp_price)
            if new_sl_price is not None:
                success = success and self._create_broker_sl_order(session, transaction, entry_order, new_sl_price)
            return success
    
    def _handle_submitted_entry_tpsl(
        self,
        session: Session,
        transaction: Transaction,
        entry_order: TradingOrder,
        new_tp_price: float | None,
        new_sl_price: float | None,
        existing_tp: TradingOrder | None,
        existing_sl: TradingOrder | None,
        existing_oco: TradingOrder | None,
        all_orders: list,
        need_oco: bool
    ) -> bool:
        """Handle TP/SL adjustment when entry order is submitted but not yet filled (PENDING_NEW, OPEN, etc.)."""
        
        logger.info(f"Creating triggered TP/SL orders for submitted entry order {entry_order.id} in state {entry_order.status}")
        
        # Cancel ALL existing TP/SL/OCO orders before creating triggered ones
        orders_to_cancel = []
        if existing_tp:
            orders_to_cancel.append(existing_tp)
        if existing_sl:
            orders_to_cancel.append(existing_sl)
        if existing_oco:
            orders_to_cancel.append(existing_oco)
        
        # Also check for any other non-terminal TP/SL orders we might have missed
        for order in all_orders:
            if order not in orders_to_cancel and order.id not in [
                existing_tp.id if existing_tp else None,
                existing_sl.id if existing_sl else None,
                existing_oco.id if existing_oco else None
            ]:
                orders_to_cancel.append(order)
        
        if orders_to_cancel:
            logger.info(f"Cancelling {len(orders_to_cancel)} existing TP/SL/OCO orders before creating triggered ones")
            for order in orders_to_cancel:
                if order.broker_order_id:
                    # Order at broker - cancel via API
                    try:
                        self.cancel_order(order.id)
                        logger.info(f"Cancelled broker order {order.id} (broker_id={order.broker_order_id})")
                    except Exception as e:
                        logger.warning(f"Failed to cancel broker order {order.id}: {e}")
                else:
                    # Pending order - just mark as cancelled in DB
                    order.status = OrderStatus.CANCELED
                    session.add(order)
                    logger.info(f"Cancelled pending order {order.id}")
            session.commit()
        
        # Create triggered order(s) in database only - they'll be submitted when entry order fills
        if need_oco:
            # Validate TP/SL prices before creating OCO order
            if not new_tp_price or new_tp_price <= 0:
                logger.error(f"Cannot create triggered OCO order for transaction {transaction.id}: invalid take_profit {new_tp_price}")
                return False
            if not new_sl_price or new_sl_price <= 0:
                logger.error(f"Cannot create triggered OCO order for transaction {transaction.id}: invalid stop_loss {new_sl_price}")
                return False
                
            # Create triggered OCO order with both TP and SL
            oco_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
            oco_comment = self._generate_tpsl_comment("TPSL", self.id, transaction.id, entry_order.id)
            oco_order = TradingOrder(
                account_id=self.id,
                symbol=entry_order.symbol,
                quantity=entry_order.quantity,
                side=oco_side,
                order_type=CoreOrderType.OCO,
                limit_price=new_tp_price,
                stop_price=new_sl_price,
                transaction_id=transaction.id,
                status=OrderStatus.WAITING_TRIGGER,
                depends_on_order=entry_order.id,
                depends_order_status_trigger=OrderStatus.FILLED,
                open_type=OrderOpenType.AUTOMATIC,
                comment=oco_comment,
                data={
                    "tp_percent_target": self._calculate_tp_percent(entry_order, new_tp_price) if new_tp_price else 0,
                    "sl_percent_target": self._calculate_sl_percent(entry_order, new_sl_price) if new_sl_price else 0
                },
                created_at=datetime.now(timezone.utc)
            )
            session.add(oco_order)
            session.commit()
            logger.info(f"Created triggered OCO order {oco_order.id} waiting for entry order {entry_order.id} to fill")
        else:
            # Create separate triggered TP and/or SL orders
            success = True
            
            if new_tp_price is not None:
                tp_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
                tp_order_type = CoreOrderType.SELL_LIMIT if tp_side == OrderDirection.SELL else CoreOrderType.BUY_LIMIT
                tp_comment = self._generate_tpsl_comment("TP", self.id, transaction.id, entry_order.id)
                tp_order = TradingOrder(
                    account_id=self.id,
                    symbol=entry_order.symbol,
                    quantity=entry_order.quantity,
                    side=tp_side,
                    order_type=tp_order_type,
                    limit_price=new_tp_price,
                    transaction_id=transaction.id,
                    status=OrderStatus.WAITING_TRIGGER,
                    depends_on_order=entry_order.id,
                    depends_order_status_trigger=OrderStatus.FILLED,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=tp_comment,
                    data={"tp_percent_target": self._calculate_tp_percent(entry_order, new_tp_price)},
                    created_at=datetime.now(timezone.utc)
                )
                session.add(tp_order)
                logger.info(f"Created triggered TP order {tp_order.id} waiting for entry order {entry_order.id} to fill")
                
            if new_sl_price is not None:
                sl_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
                sl_order_type = CoreOrderType.SELL_STOP if sl_side == OrderDirection.SELL else CoreOrderType.BUY_STOP
                sl_comment = self._generate_tpsl_comment("SL", self.id, transaction.id, entry_order.id)
                sl_order = TradingOrder(
                    account_id=self.id,
                    symbol=entry_order.symbol,
                    quantity=entry_order.quantity,
                    side=sl_side,
                    order_type=sl_order_type,
                    stop_price=new_sl_price,
                    transaction_id=transaction.id,
                    status=OrderStatus.WAITING_TRIGGER,
                    depends_on_order=entry_order.id,
                    depends_order_status_trigger=OrderStatus.FILLED,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=sl_comment,
                    data={"sl_percent_target": self._calculate_sl_percent(entry_order, new_sl_price)},
                    created_at=datetime.now(timezone.utc)
                )
                session.add(sl_order)
                logger.info(f"Created triggered SL order {sl_order.id} waiting for entry order {entry_order.id} to fill")
                
            session.commit()
            
        logger.info(f"Successfully created triggered TP/SL orders for submitted entry order {entry_order.id}")
        return True
    
    # ==================== NEW OCO-ONLY HANDLERS ====================
    # These simplified handlers ALWAYS use OCO orders with default TP/SL values
    # This eliminates the complexity of managing separate limit/stop orders
    
    def _handle_unfilled_entry_exit(
        self,
        session: Session,
        transaction: Transaction,
        entry_order: TradingOrder,
        spec: tuple | None,
        all_orders: list
    ) -> bool:
        """Handle TP/SL adjustment while the entry order is not filled yet
        (unsent OR submitted-but-unfilled).

        Maintains at most ONE exit order in WAITING_TRIGGER state that fires when
        the entry fills, shaped by the target spec (OCO / plain limit / plain stop).
        spec=None means no TP and no SL -> no exit order at all.
        """
        spec_desc = f"{spec[0].value} TP={spec[1]} SL={spec[2]}" if spec else "none"
        logger.info(f"[Exit] Maintaining exit order for unfilled entry {entry_order.id} "
                    f"(transaction {transaction.id}): target {spec_desc}")

        # Keep one existing DB-only WAITING_TRIGGER order if it already has the
        # target type (update prices in place); cancel everything else.
        keep: TradingOrder | None = None
        terminal = OrderStatus.get_terminal_statuses()
        for order in all_orders:
            if (order.parent_order_id == entry_order.id and order.broker_order_id
                    and order.status not in terminal):
                # A leg of the entry's OWN complex order (the OTO/bracket of the wash-trade
                # escape). Cancelling it cancels the unfilled entry at Alpaca: 2026-10-29 RAPP
                # entry 1438 had filled 34 of 35 shares when its stop leg was cancelled here,
                # and the order died with the 34 shares untracked. The leg stays; once the
                # entry fills, TradeManager cancels it and submits the exit staged below.
                logger.info(f"Keeping leg {order.id} of entry {entry_order.id}'s own complex order "
                            f"until the entry fills")
                continue
            if (spec and keep is None
                    and order.order_type == spec[0]
                    and order.status == OrderStatus.WAITING_TRIGGER
                    and not order.broker_order_id
                    and order.depends_on_order == entry_order.id):
                keep = order
                continue
            if order.broker_order_id:
                try:
                    self.cancel_order(order.id)
                    logger.info(f"Cancelled broker order {order.id}")
                except Exception as e:
                    logger.warning(f"Failed to cancel broker order {order.id}: {e}")
            else:
                order.status = OrderStatus.CANCELED
                session.add(order)
        session.commit()

        if spec is None:
            logger.info(f"No TP/SL set for transaction {transaction.id} — no exit order created")
            return True

        order_type, tp_price, sl_price, label = spec
        if keep:
            keep.limit_price = tp_price
            keep.stop_price = sl_price
            session.add(keep)
            session.commit()
            logger.info(f"Updated pending {order_type.value} exit order {keep.id}: TP={tp_price}, SL={sl_price}")
        else:
            exit_order = self._build_exit_order(
                transaction, entry_order, spec,
                quantity=entry_order.quantity,
                depends_on=entry_order.id,
                trigger_status=OrderStatus.FILLED
            )
            session.add(exit_order)
            session.commit()
            logger.info(f"Created pending {order_type.value} exit order {exit_order.id} "
                        f"waiting for entry {entry_order.id} to fill: TP={tp_price}, SL={sl_price}")

        return True

    @staticmethod
    def _buys_in_flight_behind_legs(session: Session, protection: list,
                                    entry_order: TradingOrder) -> dict:
        """``{order id: order}`` of every entry-side order still working at the broker whose
        OWN complex-order leg is among ``protection``.

        That is an ADD sent as an OTO/bracket, or the first entry itself while it is only
        PARTIALLY_FILLED (RAPP 2026-10-29: 34 of 35 filled when its leg was cancelled). A
        leg's parent counts when it is on the entry side and is not itself protection (an OCO
        container is the parent of its legs too, and is never an entry)."""
        from ba2_common.core.TransactionHelper import TransactionHelper
        in_flight = (OrderStatus.get_unfilled_statuses() | OrderStatus.get_unsent_statuses()
                     | {OrderStatus.PARTIALLY_FILLED})
        buys = {}
        for leg in protection:
            if leg.parent_order_id is None:
                continue
            parent = session.get(TradingOrder, leg.parent_order_id)
            if (parent is not None and parent.status in in_flight
                    and parent.side == entry_order.side
                    and not TransactionHelper.is_resting_protection(parent)):
                buys[parent.id] = parent
        return buys

    def _handle_filled_entry_exit(
        self,
        session: Session,
        transaction: Transaction,
        entry_order: TradingOrder,
        spec: tuple | None,
        all_orders: list,
        quantity: float | None = None,
    ) -> bool:
        """Handle TP/SL adjustment when entry is filled - maintain the target exit
        structure at the broker (OCO / plain limit / plain stop / none).

        When an existing live broker order needs to be replaced, we don't submit
        the new exit order inline (Alpaca would reject with 'insufficient qty /
        held_for_orders' until the cancel fully clears). Instead we create the
        new order in WAITING_TRIGGER state linked to the cancellation of the
        outgoing order — TradeManager will submit it on the next refresh once
        the parent reaches CANCELED.

        ``all_orders`` holds the position's resting PROTECTION only -- never an add, trim or
        close working on the same transaction (review finding C1): nothing else is cancelled
        here and nothing is chained on anything else. ``quantity`` is the position once those
        working orders fill (``TransactionHelper.post_fill_position_quantity``), which is what
        the replacement covers; ``transaction.quantity`` (gross entry size) only when a caller
        gives none. Returns False -- never a hollow True -- when the replacement cannot be
        staged: nothing left to protect, or a protection cancel the broker did not accept.
        """
        order_quantity = transaction.quantity if quantity is None else quantity
        spec_desc = f"{spec[0].value} TP={spec[1]} SL={spec[2]}" if spec else "none"
        logger.info(f"[Exit] Adjusting broker exit order for filled entry {entry_order.id} "
                    f"(transaction {transaction.id}): target {spec_desc}")

        # A staged replacement may be on its way to the broker right now (prompt_replacement, the refresh): take its claim
        # first, then judge the row as it is, so it is either withdrawn before the send or cancelled as a live order.
        from ...core.TradeManager import _release_dependent_submit, claim_staged_for_withdrawal
        claimed = []
        try:
            for order in all_orders:
                if (order is entry_order or order.status != OrderStatus.WAITING_TRIGGER or order.broker_order_id):
                    continue
                if not claim_staged_for_withdrawal(order.id):
                    logger.error(
                        f"TP/SL change of transaction {transaction.id} not applied at the broker: staged exit order "
                        f"{order.id} has been in submission for too long; the next adjustment retries")
                    return False
                claimed.append(order.id)
                session.refresh(order)
            return self._replace_exit_orders(session, transaction, entry_order, spec, all_orders, order_quantity)
        finally:
            for order_id in claimed:
                _release_dependent_submit(order_id)

    def _replace_exit_orders(self, session: Session, transaction: Transaction, entry_order: TradingOrder,
                             spec: tuple | None, all_orders: list, order_quantity: float) -> bool:
        """The body of ``_handle_filled_entry_exit``, run with the claim of every staged exit held."""
        # Split existing exit orders into "live at broker" vs "DB-only / already terminal"
        terminal_statuses = OrderStatus.get_terminal_statuses()
        existing_set = [o for o in all_orders if o is not entry_order]
        live_broker_orders = [
            o for o in existing_set
            if o.broker_order_id and o.status not in terminal_statuses
        ]
        db_only_orders = [o for o in existing_set if o not in live_broker_orders]

        # 1. DB-only / dead orders: just mark cancelled inline
        for order in db_only_orders:
            if order.status not in terminal_statuses:
                order.status = OrderStatus.CANCELED
                session.add(order)
        if db_only_orders:
            session.commit()

        # 2. No TP and no SL -> just cancel whatever is live; no standing exit order.
        #    (A leftover placeholder SELL would wash-trade-block new BUYs on the symbol.)
        # A leg of a buy that is still working is never cancelled here: at Alpaca that cancels
        # the buy itself (see 2b).
        buys_in_flight = self._buys_in_flight_behind_legs(session, live_broker_orders, entry_order)
        if spec is None:
            for order in live_broker_orders:
                if order.parent_order_id in buys_in_flight:
                    logger.warning(
                        f"Keeping leg {order.id} of order {order.parent_order_id}, which is still "
                        f"working, although transaction {transaction.id} has no TP/SL: "
                        f"cancelling the leg would cancel that order")
                    continue
                try:
                    self.cancel_order(order.id)
                    logger.info(f"Cancelled broker exit order {order.id} — transaction has no TP/SL")
                except Exception as e:
                    logger.warning(f"Failed to cancel broker order {order.id}: {e}")
            return True

        order_type, tp_price, sl_price, label = spec

        if not order_quantity or order_quantity <= 0:
            # A full exit is working (or done): there is nothing left to protect, and a stop
            # placed now would reserve the very shares the exit needs.
            logger.error(
                f"Not placing a {order_type.value} exit for transaction {transaction.id}: the "
                f"position is {order_quantity} once its working orders fill -- nothing to protect")
            return False

        # 2b. An ADD is in flight as a complex order (the OTO/bracket of the wash-trade escape)
        #     and its own leg is among the live protection. Cancelling that leg cancels the
        #     unfilled add at Alpaca: dev 2026-11-16, SOLS order 2400 / VRT order 2405 -- buy
        #     and leg cancelled 2 ms apart, the replacement then waited for ever for shares
        #     that never came, and the old stop was gone too. Same rule as the unfilled FIRST
        #     entry (_handle_unfilled_entry_exit, RAPP 2026-10-29): nothing is cancelled now.
        #     The replacement waits for the add to FILL; TradeManager then cancels the add's
        #     leg and the position's other protection and submits it
        #     (_rechain_behind_entry_legs). If the add dies, the replacement is dropped and
        #     the protection left in place here keeps working.
        if buys_in_flight:
            pending_add = buys_in_flight[max(buys_in_flight)]
            from ...core.TradeManager import PROTECTION_AFTER_ADD_KEY
            waiting_exit = self._build_exit_order(
                transaction, entry_order, spec,
                quantity=order_quantity,
                depends_on=pending_add.id,
                trigger_status=OrderStatus.FILLED,
                comment_suffix=f" (after add {pending_add.id} fills)"
            )
            waiting_exit.data = {**(waiting_exit.data or {}), PROTECTION_AFTER_ADD_KEY: True}
            session.add(waiting_exit)
            session.commit()
            logger.info(
                f"Staged {order_type.value} exit order {waiting_exit.id} (WAITING_TRIGGER) for "
                f"transaction {transaction.id}, {order_quantity:g} shares — add {pending_add.id} "
                f"is in flight as a complex order, so protective order(s) "
                f"{[o.id for o in live_broker_orders]} stay in place until it fills"
            )
            return True

        # 3. No live broker order — straight path, submit immediately
        if not live_broker_orders:
            if order_type == CoreOrderType.OCO:
                return self._create_broker_oco_order(session, transaction, entry_order, tp_price,
                                                     sl_price, quantity=order_quantity)
            elif tp_price:
                return self._create_broker_tp_order(session, transaction, entry_order, tp_price,
                                                    quantity=order_quantity)
            else:
                return self._create_broker_sl_order(session, transaction, entry_order, sl_price,
                                                    quantity=order_quantity)

        # 4. Live broker order(s) — chain the new exit order behind the cancellation
        #    of the most recent (highest-id) live order, then cancel all live
        #    orders. TradeManager's _check_all_waiting_trigger_orders will submit
        #    the new order once that parent reaches CANCELED.
        live_broker_orders.sort(key=lambda o: o.id, reverse=True)
        parent_for_trigger = live_broker_orders[0]

        waiting_exit = self._build_exit_order(
            transaction, entry_order, spec,
            quantity=order_quantity,
            depends_on=parent_for_trigger.id,
            trigger_status=OrderStatus.CANCELED,
            comment_suffix=f" (chained on cancel of {parent_for_trigger.id})"
        )
        session.add(waiting_exit)
        session.commit()
        logger.info(
            f"Staged replacement {order_type.value} exit order {waiting_exit.id} (WAITING_TRIGGER) for "
            f"transaction {transaction.id} — will submit when order {parent_for_trigger.id} "
            f"reaches CANCELED at broker"
        )

        # Submit cancel to broker for ALL live protection legs. A cancel the broker does not
        # accept is a FAILURE: the staged replacement waits on it and would never go live.
        failed = []
        for order in live_broker_orders:
            try:
                ok = self.cancel_order(order.id)
            except Exception as e:  # noqa: BLE001 -- reported below
                ok = False
                logger.error(f"Failed to cancel broker order {order.id}: {e}", exc_info=True)
            if ok:
                logger.info(f"Submitted cancel for broker order {order.id} (broker_id={order.broker_order_id})")
            else:
                failed.append(order.id)
        if failed:
            withdrawn = parent_for_trigger.id in failed
            if withdrawn:
                waiting_exit.status = OrderStatus.CANCELED
                session.add(waiting_exit)
                session.commit()
            logger.error(
                f"Exit replacement for transaction {transaction.id} NOT complete: the broker did "
                f"not accept the cancel of protective order(s) {failed}"
                + (f"; staged order {waiting_exit.id} withdrawn" if withdrawn else ""))
            return False

        # Do not leave the position without a resting exit until the next 5-minute refresh.
        from ...core import prompt_replacement
        prompt_replacement.start(self, waiting_exit.id, [o.id for o in live_broker_orders])
        return True

    # ==================== END EXIT-ORDER HANDLERS ====================
    
    def adjust_tp(self, transaction: Transaction, new_tp_price: float, source: str = "") -> bool:
        """
        Adjust take profit for a transaction.

        Args:
            transaction: Transaction to adjust TP for
            new_tp_price: New take profit price
            source: Origin of adjustment (e.g. "manual", "ruleset", "smart_risk_manager")

        Returns:
            bool: True if adjustment succeeded
        """
        return self._adjust_tpsl_internal(transaction, new_tp_price=new_tp_price, new_sl_price=None, source=source)

    def _calculate_tp_percent(self, entry_order: TradingOrder, tp_price: float) -> float:
        """Calculate TP percent from entry price"""
        entry_price = fill_price(entry_order)
        return ((tp_price - entry_price) / entry_price) * 100 if entry_price else 0.0
    
    def _create_broker_tp_order(self, session: Session, transaction: Transaction, entry_order: TradingOrder, tp_price: float,
                                quantity: float | None = None) -> bool:
        """Create new TP order at broker using OCO (both TP+SL) or simple limit order (TP only)"""
        try:
            # ``quantity``: the post-fill position from _handle_filled_entry_exit; else the
            # transaction's quantity (the historical source).
            order_quantity = transaction.quantity if quantity is None else quantity
            if not order_quantity or order_quantity <= 0:
                logger.error(f"Cannot create TP order for transaction {transaction.id}: transaction has invalid quantity {order_quantity}")
                return False
            
            logger.info(f"Creating TP order at broker for transaction {transaction.id} with qty={order_quantity}")
            
            # Determine if we need OCO (both TP and SL) or simple limit order (only TP)
            has_sl = transaction.stop_loss is not None and transaction.stop_loss > 0
            
            # Validate TP price
            if not tp_price or tp_price <= 0:
                logger.error(f"Cannot create TP order for transaction {transaction.id}: invalid take_profit {tp_price}")
                return False
            
            # Validate SL price if creating OCO
            if has_sl:
                if not transaction.stop_loss or transaction.stop_loss <= 0:
                    logger.error(f"Cannot create OCO TP order for transaction {transaction.id}: invalid stop_loss {transaction.stop_loss}")
                    return False
            
            # Create TP order
            tp_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
            
            # Determine order type based on whether we have SL
            if has_sl:
                order_type = CoreOrderType.OCO
            else:
                # Use direction-specific limit type
                order_type = CoreOrderType.SELL_LIMIT if tp_side == OrderDirection.SELL else CoreOrderType.BUY_LIMIT
            
            tp_comment = self._generate_tpsl_comment(
                "TPSL" if has_sl else "TP",
                self.id,
                transaction.id,
                entry_order.id
            )
            tp_order = TradingOrder(
                account_id=self.id,
                symbol=entry_order.symbol,
                quantity=order_quantity,
                side=tp_side,
                order_type=order_type,
                limit_price=tp_price,
                stop_price=transaction.stop_loss if has_sl else None,  # Include SL if OCO
                transaction_id=transaction.id,
                status=OrderStatus.PENDING,
                open_type=OrderOpenType.AUTOMATIC,
                comment=tp_comment,
                data={"tp_percent_target": self._calculate_tp_percent(entry_order, tp_price)},
                created_at=datetime.now(timezone.utc)
            )
            session.add(tp_order)
            session.commit()
            session.refresh(tp_order)
            
            # Submit to broker
            logger.info(f"Submitting {order_type.value} TP order {tp_order.id} to broker")
            try:
                self.submit_order(tp_order)
                # submit_order handles broker errors internally (sets status=ERROR, logs FAILURE)
                # without raising exceptions, so we must re-check the actual order status.
                session.refresh(tp_order)
                if tp_order.status == OrderStatus.ERROR:
                    logger.error(f"TP order {tp_order.id} was rejected by broker (status=ERROR) for transaction {transaction.id}")
                    return False
                logger.info(f"Successfully submitted {order_type.value} TP order {tp_order.id} for transaction {transaction.id}")
                return True
            except Exception as e:
                logger.error(f"Failed to submit TP order to broker: {e}", exc_info=True)
                return False
            
        except Exception as e:
            logger.error(f"Error creating broker TP order: {e}", exc_info=True)
            return False
    
    def _replace_broker_tp_order(self, session: Session, existing_tp: TradingOrder, new_tp_price: float) -> bool:
        """
        Replace existing TP order at broker.
        
        Handles SELL_LIMIT/BUY_LIMIT ↔ OCO transitions based on current transaction state.
        """
        try:
            logger.info(f"Attempting to replace TP order {existing_tp.id} at broker")
            
            # Get transaction to check if we need limit or OCO
            transaction = get_instance(Transaction, existing_tp.transaction_id)
            has_sl = transaction.stop_loss is not None and transaction.stop_loss > 0
            
            # Validate TP price
            if not new_tp_price or new_tp_price <= 0:
                logger.error(f"Cannot replace TP order {existing_tp.id}: invalid take_profit {new_tp_price}")
                return False
            
            # Validate SL price if creating OCO
            if has_sl:
                if not transaction.stop_loss or transaction.stop_loss <= 0:
                    logger.error(f"Cannot replace TP order {existing_tp.id} with OCO: invalid stop_loss {transaction.stop_loss}")
                    return False
            
            # Determine correct order type
            if has_sl:
                new_order_type = CoreOrderType.OCO
            else:
                # Use direction-specific limit type
                new_order_type = CoreOrderType.SELL_LIMIT if existing_tp.side == OrderDirection.SELL else CoreOrderType.BUY_LIMIT
            
            # Check if order type needs to change (SELL_LIMIT/BUY_LIMIT ↔ OCO transition)
            old_order_type = existing_tp.order_type.value if hasattr(existing_tp.order_type, 'value') else str(existing_tp.order_type)
            
            # Check if we need to change order type (between limit types and OCO, or legacy OTO)
            type_change_needed = False
            if has_sl and old_order_type not in ["oco"]:
                type_change_needed = True
            elif not has_sl and old_order_type not in ["sell_limit", "buy_limit"]:
                type_change_needed = True
            
            if type_change_needed:
                logger.info(f"Order type transition detected: {old_order_type} → {new_order_type.value}. Canceling old order and creating new one.")
                # Can't replace when order type changes - must cancel and create new
                mark_pending_cancel(existing_tp)
                session.add(existing_tp)
                
                # Create new pending order with correct type
                new_tp = TradingOrder(
                    account_id=existing_tp.account_id,
                    symbol=existing_tp.symbol,
                    quantity=existing_tp.quantity,
                    side=existing_tp.side,
                    order_type=new_order_type,
                    limit_price=new_tp_price,
                    stop_price=transaction.stop_loss if has_sl else None,  # Include SL if OCO
                    transaction_id=existing_tp.transaction_id,
                    status=OrderStatus.PENDING,
                    depends_on_order=existing_tp.id,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=f"TP order (type change: {old_order_type}→{new_order_type.value}, pending cancel of {existing_tp.id})",
                    data={k: v for k, v in (existing_tp.data or {}).items() if k != PENDING_CANCEL_SINCE_KEY},
                    created_at=datetime.now(timezone.utc)
                )
                session.add(new_tp)
                session.commit()
                
                # Cancel the old order
                self.cancel_order(existing_tp.id)
                
                logger.info(f"Created new pending {new_order_type.value} order {new_tp.id} to replace {existing_tp.id}")
                return True
            
            # Try to use replace_order API (same order type, just price change)
            try:
                self._update_broker_tp_order(existing_tp, new_tp_price)
                logger.info(f"Successfully replaced TP order {existing_tp.id}")
                return True
            except APIError as e:
                error_msg = str(e).lower()
                if "cannot replace order" in error_msg or "42210000" in error_msg:
                    # Replace failed - create PENDING_CANCEL order
                    logger.warning(f"Cannot replace TP order {existing_tp.id} (error: {e}), creating PENDING_CANCEL order")
                    
                    # Mark existing order as PENDING_CANCEL
                    mark_pending_cancel(existing_tp)
                    session.add(existing_tp)
                    
                    # Create new pending TP order to replace it
                    new_tp = TradingOrder(
                        account_id=existing_tp.account_id,
                        symbol=existing_tp.symbol,
                        quantity=existing_tp.quantity,
                        side=existing_tp.side,
                        order_type=new_order_type,  # Use determined order type
                        limit_price=new_tp_price,
                        stop_price=transaction.stop_loss if has_sl else None,
                        transaction_id=existing_tp.transaction_id,
                        status=OrderStatus.PENDING,
                        depends_on_order=existing_tp.id,  # Depends on old order being cancelled
                        open_type=OrderOpenType.AUTOMATIC,
                        comment=f"TP order (pending cancel of {existing_tp.id})",
                        data={k: v for k, v in (existing_tp.data or {}).items() if k != PENDING_CANCEL_SINCE_KEY},
                        created_at=datetime.now(timezone.utc)
                    )
                    session.add(new_tp)
                    session.commit()
                    
                    # Cancel the old order
                    self.cancel_order(existing_tp.id)
                    
                    logger.info(f"Created new pending TP order {new_tp.id} to replace {existing_tp.id}")
                    return True
                else:
                    raise
                    
        except Exception as e:
            logger.error(f"Error replacing broker TP order: {e}", exc_info=True)
            return False
    
    def adjust_sl(self, transaction: Transaction, new_sl_price: float, source: str = "") -> bool:
        """
        Adjust stop loss for a transaction.

        Args:
            transaction: Transaction to adjust SL for
            new_sl_price: New stop loss price
            source: Origin of adjustment (e.g. "manual", "ruleset", "smart_risk_manager")

        Returns:
            bool: True if adjustment succeeded
        """
        return self._adjust_tpsl_internal(transaction, new_tp_price=None, new_sl_price=new_sl_price, source=source)

    def _calculate_sl_percent(self, entry_order: TradingOrder, sl_price: float) -> float:
        """Calculate SL percent from entry price"""
        entry_price = fill_price(entry_order)
        return ((entry_price - sl_price) / entry_price) * 100 if entry_price else 0.0

    def _tpsl_reference_price(self, entry_order: TradingOrder, transaction=None):
        """Best pre-fill anchor the TP/SL were computed against, so a pending OCO can be
        re-based to the entry's ACTUAL fill on trigger.

        Prefers the realized fill if present, else the limit price, else the originating
        recommendation's snapshot price (what the rule's order_open_price/current-price
        reference resolved to for a not-yet-filled market order), else the live price.
        The preference order is the shared ``resolve_tpsl_reference_price`` (the backtest
        resolves the same anchor through it); only the two lookups are live-specific.
        """
        from ba2_common.core.tpsl_fill_rebase import resolve_tpsl_reference_price

        def _rec_price():
            rec_id = getattr(entry_order, "expert_recommendation_id", None)
            if not rec_id:
                return None
            try:
                from ...core.db import get_instance
                from ...core.models import ExpertRecommendation
                rec = get_instance(ExpertRecommendation, rec_id)
                if rec and getattr(rec, "price_at_date", None):
                    return rec.price_at_date
            except Exception:
                pass
            return None

        def _live_price():
            try:
                return self.get_instrument_current_price(entry_order.symbol)
            except Exception:
                return None

        from ba2_common.core.tpsl_fill_rebase import read_anchor
        return resolve_tpsl_reference_price(
            fill_price(entry_order), price_today(entry_order, entry_order.limit_price), _rec_price, _live_price,
            stamped_stop_anchor=read_anchor(getattr(transaction, "meta_data", None), "stop"))

    def _target_exit_spec(self, transaction: Transaction, entry_order: TradingOrder):
        """Decide which exit-order structure a transaction needs at the broker.

        Exactly one standing exit order per position, shaped by what is actually set:
          - TP and SL set  -> OCO (limit leg = TP, stop leg = SL)
          - TP only        -> plain limit order (no stop leg)
          - SL only        -> plain stop order (no limit leg)
          - neither        -> None (no standing exit order at all)

        Alpaca's OCO requires BOTH legs, and a placeholder leg is not an option:
        besides price-reasonability rejections on far-away limits, any standing
        SELL blocks new BUY orders on the same symbol with a wash-trade rejection
        (code 40310000) — so a position without TP/SL must have no resting exit
        order at the broker.

        Returns (order_type, limit_price, stop_price, comment_label) or None.
        """
        has_tp = transaction.take_profit is not None and transaction.take_profit > 0
        has_sl = transaction.stop_loss is not None and transaction.stop_loss > 0
        exit_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
        if has_tp and has_sl:
            return (CoreOrderType.OCO, transaction.take_profit, transaction.stop_loss, "TPSL")
        if has_tp:
            order_type = CoreOrderType.SELL_LIMIT if exit_side == OrderDirection.SELL else CoreOrderType.BUY_LIMIT
            return (order_type, transaction.take_profit, None, "TP")
        if has_sl:
            order_type = CoreOrderType.SELL_STOP if exit_side == OrderDirection.SELL else CoreOrderType.BUY_STOP
            return (order_type, None, transaction.stop_loss, "SL")
        return None

    def _build_exit_order(
        self,
        transaction: Transaction,
        entry_order: TradingOrder,
        spec: tuple,
        quantity: float,
        depends_on: int,
        trigger_status: OrderStatus,
        comment_suffix: str = ""
    ) -> TradingOrder:
        """Build (not persist) a WAITING_TRIGGER exit order for the given spec."""
        order_type, tp_price, sl_price, label = spec
        exit_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
        comment = self._generate_tpsl_comment(label, self.id, transaction.id, entry_order.id) + comment_suffix
        data = {}
        if tp_price:
            data["tp_percent_target"] = self._calculate_tp_percent(entry_order, tp_price)
        if sl_price:
            data["sl_percent_target"] = self._calculate_sl_percent(entry_order, sl_price)
        ref_price = self._tpsl_reference_price(entry_order, transaction)
        if ref_price:
            data["tpsl_reference_price"] = ref_price
        return TradingOrder(
            account_id=self.id,
            symbol=entry_order.symbol,
            quantity=quantity,
            side=exit_side,
            order_type=order_type,
            limit_price=tp_price,
            stop_price=sl_price,
            transaction_id=transaction.id,
            status=OrderStatus.WAITING_TRIGGER,
            depends_on_order=depends_on,
            depends_order_status_trigger=trigger_status,
            open_type=OrderOpenType.AUTOMATIC,
            comment=comment,
            data=data,
            created_at=datetime.now(timezone.utc)
        )

    def _create_broker_oco_order(self, session: Session, transaction: Transaction, entry_order: TradingOrder, tp_price: float, sl_price: float,
                                 quantity: float | None = None) -> bool:
        """Create new OCO order at broker with both TP and SL."""
        try:
            # Validate TP/SL prices before creating OCO order
            if not tp_price or tp_price <= 0:
                logger.error(f"Cannot create broker OCO order for transaction {transaction.id}: invalid take_profit {tp_price}")
                return False
            if not sl_price or sl_price <= 0:
                logger.error(f"Cannot create broker OCO order for transaction {transaction.id}: invalid stop_loss {sl_price}")
                return False
            
            # ``quantity``: the post-fill position from _handle_filled_entry_exit; else the
            # transaction's quantity (the historical source).
            order_quantity = transaction.quantity if quantity is None else quantity
            if not order_quantity or order_quantity <= 0:
                logger.error(f"Cannot create OCO order for transaction {transaction.id}: transaction has invalid quantity {order_quantity}")
                return False
            
            logger.info(f"Creating OCO order at broker for transaction {transaction.id} with TP=${tp_price:.2f}, SL=${sl_price:.2f}, qty={order_quantity}")
            
            oco_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
            oco_comment = self._generate_tpsl_comment("TPSL", self.id, transaction.id, entry_order.id)
            
            oco_order = TradingOrder(
                account_id=self.id,
                symbol=entry_order.symbol,
                quantity=order_quantity,
                side=oco_side,
                order_type=CoreOrderType.OCO,
                limit_price=tp_price,
                stop_price=sl_price,
                transaction_id=transaction.id,
                status=OrderStatus.PENDING,
                open_type=OrderOpenType.AUTOMATIC,
                comment=oco_comment,
                data={
                    "tp_percent_target": self._calculate_tp_percent(entry_order, tp_price),
                    "sl_percent_target": self._calculate_sl_percent(entry_order, sl_price),
                    "tpsl_reference_price": self._tpsl_reference_price(entry_order, transaction)
                },
                created_at=datetime.now(timezone.utc)
            )
            session.add(oco_order)
            session.commit()
            session.refresh(oco_order)
            
            # Submit to broker
            logger.info(f"Submitting OCO order {oco_order.id} to broker")
            try:
                self.submit_order(oco_order)
                # submit_order handles broker errors internally (sets status=ERROR, logs FAILURE)
                # without raising exceptions, so we must re-check the actual order status.
                session.refresh(oco_order)
                if oco_order.status == OrderStatus.ERROR:
                    logger.error(f"OCO order {oco_order.id} was rejected by broker (status=ERROR) for transaction {transaction.id}")
                    return False
                logger.info(f"Successfully submitted OCO order {oco_order.id} for transaction {transaction.id}")
                return True
            except Exception as e:
                logger.error(f"Failed to submit OCO order to broker: {e}", exc_info=True)
                return False
            
        except Exception as e:
            logger.error(f"Error creating broker OCO order: {e}", exc_info=True)
            return False
    
    def _create_broker_sl_order(self, session: Session, transaction: Transaction, entry_order: TradingOrder, sl_price: float,
                                quantity: float | None = None) -> bool:
        """Create new SL order at broker using OCO (both TP+SL) or simple stop order (SL only)"""
        try:
            # ``quantity``: the post-fill position from _handle_filled_entry_exit; else the
            # transaction's quantity (the historical source).
            order_quantity = transaction.quantity if quantity is None else quantity
            if not order_quantity or order_quantity <= 0:
                logger.error(f"Cannot create SL order for transaction {transaction.id}: transaction has invalid quantity {order_quantity}")
                return False
            
            logger.info(f"Creating SL order at broker for transaction {transaction.id} with qty={order_quantity}")
            
            has_tp = transaction.take_profit is not None and transaction.take_profit > 0
            
            # Validate SL price
            if not sl_price or sl_price <= 0:
                logger.error(f"Cannot create SL order for transaction {transaction.id}: invalid stop_loss {sl_price}")
                return False
            
            # Validate TP price if creating OCO
            if has_tp:
                if not transaction.take_profit or transaction.take_profit <= 0:
                    logger.error(f"Cannot create OCO SL order for transaction {transaction.id}: invalid take_profit {transaction.take_profit}")
                    return False
            
            sl_side = OrderDirection.SELL if entry_order.side == OrderDirection.BUY else OrderDirection.BUY
            
            # Determine order type based on whether we have TP
            if has_tp:
                order_type = CoreOrderType.OCO
            else:
                # Use direction-specific stop type
                order_type = CoreOrderType.SELL_STOP if sl_side == OrderDirection.SELL else CoreOrderType.BUY_STOP
            
            sl_comment = self._generate_tpsl_comment(
                "TPSL" if has_tp else "SL",
                self.id,
                transaction.id,
                entry_order.id
            )
            sl_order = TradingOrder(
                account_id=self.id,
                symbol=entry_order.symbol,
                quantity=order_quantity,
                side=sl_side,
                order_type=order_type,
                stop_price=sl_price,
                limit_price=transaction.take_profit if has_tp else None,  # Include TP if OCO
                transaction_id=transaction.id,
                status=OrderStatus.PENDING,
                open_type=OrderOpenType.AUTOMATIC,
                comment=sl_comment,
                data={"sl_percent_target": self._calculate_sl_percent(entry_order, sl_price)},
                created_at=datetime.now(timezone.utc)
            )
            session.add(sl_order)
            session.commit()
            session.refresh(sl_order)
            
            # Submit to broker
            logger.info(f"Submitting {order_type.value} SL order {sl_order.id} to broker")
            try:
                self.submit_order(sl_order)
                # submit_order handles broker errors internally (sets status=ERROR, logs FAILURE)
                # without raising exceptions, so we must re-check the actual order status.
                session.refresh(sl_order)
                if sl_order.status == OrderStatus.ERROR:
                    logger.error(f"SL order {sl_order.id} was rejected by broker (status=ERROR) for transaction {transaction.id}")
                    return False
                logger.info(f"Successfully submitted {order_type.value} SL order {sl_order.id} for transaction {transaction.id}")
                return True
            except Exception as e:
                logger.error(f"Failed to submit SL order to broker: {e}", exc_info=True)
                return False
            
        except Exception as e:
            logger.error(f"Error creating broker SL order: {e}", exc_info=True)
            return False
    
    def _replace_broker_sl_order(self, session: Session, existing_sl: TradingOrder, new_sl_price: float) -> bool:
        """
        Replace existing SL order at broker.
        
        Handles SELL_STOP/BUY_STOP ↔ OCO transitions based on current transaction state.
        """
        try:
            logger.info(f"Attempting to replace SL order {existing_sl.id} at broker")
            
            # Get transaction to check if we need stop or OCO
            transaction = get_instance(Transaction, existing_sl.transaction_id)
            has_tp = transaction.take_profit is not None and transaction.take_profit > 0
            
            # Validate SL price
            if not new_sl_price or new_sl_price <= 0:
                logger.error(f"Cannot replace SL order {existing_sl.id}: invalid stop_loss {new_sl_price}")
                return False
            
            # Validate TP price if creating OCO
            if has_tp:
                if not transaction.take_profit or transaction.take_profit <= 0:
                    logger.error(f"Cannot replace SL order {existing_sl.id} with OCO: invalid take_profit {transaction.take_profit}")
                    return False
            
            # Determine correct order type
            if has_tp:
                new_order_type = CoreOrderType.OCO
            else:
                # Use direction-specific stop type
                new_order_type = CoreOrderType.SELL_STOP if existing_sl.side == OrderDirection.SELL else CoreOrderType.BUY_STOP
            
            # Check if order type needs to change (SELL_STOP/BUY_STOP ↔ OCO transition)
            old_order_type = existing_sl.order_type.value if hasattr(existing_sl.order_type, 'value') else str(existing_sl.order_type)
            
            # Check if we need to change order type (between stop types and OCO, or legacy OTO)
            type_change_needed = False
            if has_tp and old_order_type not in ["oco"]:
                type_change_needed = True
            elif not has_tp and old_order_type not in ["sell_stop", "buy_stop"]:
                type_change_needed = True
            
            if type_change_needed:
                logger.info(f"Order type transition detected: {old_order_type} → {new_order_type.value}. Canceling old order and creating new one.")
                # Can't replace when order type changes - must cancel and create new
                mark_pending_cancel(existing_sl)
                session.add(existing_sl)
                
                # Create new pending order with correct type
                new_sl = TradingOrder(
                    account_id=existing_sl.account_id,
                    symbol=existing_sl.symbol,
                    quantity=existing_sl.quantity,
                    side=existing_sl.side,
                    order_type=new_order_type,
                    limit_price=transaction.take_profit if has_tp else None,  # Include TP if OCO
                    stop_price=new_sl_price,
                    transaction_id=existing_sl.transaction_id,
                    status=OrderStatus.PENDING,
                    depends_on_order=existing_sl.id,
                    open_type=OrderOpenType.AUTOMATIC,
                    comment=f"SL order (type change: {old_order_type}→{new_order_type.value}, pending cancel of {existing_sl.id})",
                    data={k: v for k, v in (existing_sl.data or {}).items() if k != PENDING_CANCEL_SINCE_KEY},
                    created_at=datetime.now(timezone.utc)
                )
                session.add(new_sl)
                session.commit()
                
                # Cancel the old order
                self.cancel_order(existing_sl.id)
                
                logger.info(f"Created new pending {new_order_type.value} order {new_sl.id} to replace {existing_sl.id}")
                return True
            
            # Try to use replace_order API (same order type, just price change)
            try:
                self._update_broker_sl_order(existing_sl, new_sl_price)
                logger.info(f"Successfully replaced SL order {existing_sl.id}")
                return True
            except APIError as e:
                error_msg = str(e).lower()
                if "cannot replace order" in error_msg or "42210000" in error_msg:
                    logger.warning(f"Cannot replace SL order {existing_sl.id} (error: {e}), creating PENDING_CANCEL order")
                    
                    mark_pending_cancel(existing_sl)
                    session.add(existing_sl)
                    
                    new_sl = TradingOrder(
                        account_id=existing_sl.account_id,
                        symbol=existing_sl.symbol,
                        quantity=existing_sl.quantity,
                        side=existing_sl.side,
                        order_type=new_order_type,  # Use determined order type
                        limit_price=transaction.take_profit if has_tp else None,
                        stop_price=new_sl_price,
                        transaction_id=existing_sl.transaction_id,
                        status=OrderStatus.PENDING,
                        depends_on_order=existing_sl.id,
                        open_type=OrderOpenType.AUTOMATIC,
                        comment=f"SL order (pending cancel of {existing_sl.id})",
                        data={k: v for k, v in (existing_sl.data or {}).items() if k != PENDING_CANCEL_SINCE_KEY},
                        created_at=datetime.now(timezone.utc)
                    )
                    session.add(new_sl)
                    session.commit()
                    
                    self.cancel_order(existing_sl.id)
                    
                    logger.info(f"Created new pending SL order {new_sl.id} to replace {existing_sl.id}")
                    return True
                else:
                    raise
                    
        except Exception as e:
            logger.error(f"Error replacing broker SL order: {e}", exc_info=True)
            return False
    
    def adjust_tp_sl(self, transaction: Transaction, new_tp_price: float, new_sl_price: float, source: str = "") -> bool:
        """
        Adjust both take profit and stop loss for a transaction.

        Args:
            transaction: Transaction to adjust TP/SL for
            new_tp_price: New take profit price
            new_sl_price: New stop loss price
            source: Origin of adjustment (e.g. "manual", "ruleset", "smart_risk_manager")

        Returns:
            bool: True if adjustment succeeded
        """
        return self._adjust_tpsl_internal(transaction, new_tp_price=new_tp_price, new_sl_price=new_sl_price, source=source)
    
    def _replace_broker_oco_order(self, session: Session, existing_oco: TradingOrder, new_tp_price: float, new_sl_price: float) -> bool:
        """
        Replace existing OCO order at broker with new TP/SL prices.
        
        Attempts replace first, falls back to PENDING_CANCEL + new order on failure.
        """
        try:
            logger.info(f"Attempting to replace OCO order {existing_oco.id} at broker")
            
            # Try to use replace_order API
            try:
                from alpaca.trading.requests import ReplaceOrderRequest
                
                replace_request = ReplaceOrderRequest(
                    limit_price=new_tp_price,
                    stop_price=new_sl_price
                )
                
                replaced_order = self.client.replace_order_by_id(
                    order_id=existing_oco.broker_order_id,
                    order_data=replace_request
                )
                
                # Update existing order record with new prices and broker ID
                existing_oco.limit_price = new_tp_price
                existing_oco.stop_price = new_sl_price
                existing_oco.broker_order_id = str(replaced_order.id)
                existing_oco.data = {
                    "tp_percent_target": existing_oco.data.get("tp_percent_target", 0) if existing_oco.data else 0,
                    "sl_percent_target": existing_oco.data.get("sl_percent_target", 0) if existing_oco.data else 0
                }
                session.add(existing_oco)
                session.commit()
                
                logger.info(f"Successfully replaced OCO order {existing_oco.id} with new broker ID {replaced_order.id}")
                return True
                
            except APIError as e:
                error_msg = str(e).lower()
                if "cannot replace order" in error_msg or "42210000" in error_msg:
                    # Replace failed - create PENDING_CANCEL order
                    logger.warning(f"Cannot replace OCO order {existing_oco.id} (error: {e}), creating PENDING_CANCEL order")
                    
                    # Mark existing order as PENDING_CANCEL
                    mark_pending_cancel(existing_oco)
                    session.add(existing_oco)
                    
                    # Validate TP/SL prices before creating replacement OCO order
                    if not new_tp_price or new_tp_price <= 0:
                        logger.error(f"Cannot create replacement OCO order: invalid take_profit {new_tp_price}")
                        raise ValueError(f"Invalid take_profit price for OCO replacement: {new_tp_price}")
                    if not new_sl_price or new_sl_price <= 0:
                        logger.error(f"Cannot create replacement OCO order: invalid stop_loss {new_sl_price}")
                        raise ValueError(f"Invalid stop_loss price for OCO replacement: {new_sl_price}")
                        
                    # Create new pending OCO order to replace it
                    new_oco = TradingOrder(
                        account_id=existing_oco.account_id,
                        symbol=existing_oco.symbol,
                        quantity=existing_oco.quantity,
                        side=existing_oco.side,
                        order_type=CoreOrderType.OCO,
                        limit_price=new_tp_price,
                        stop_price=new_sl_price,
                        transaction_id=existing_oco.transaction_id,
                        status=OrderStatus.PENDING,
                        depends_on_order=existing_oco.id,  # Depends on old order being cancelled
                        open_type=OrderOpenType.AUTOMATIC,
                        comment=f"OCO order (TP+SL) (pending cancel of {existing_oco.id})",
                        data={
                            "tp_percent_target": existing_oco.data.get("tp_percent_target", 0) if existing_oco.data else 0,
                            "sl_percent_target": existing_oco.data.get("sl_percent_target", 0) if existing_oco.data else 0
                        },
                        created_at=datetime.now(timezone.utc)
                    )
                    session.add(new_oco)
                    session.commit()
                    
                    # Cancel the old order
                    self.cancel_order(existing_oco.id)
                    
                    logger.info(f"Created new pending OCO order {new_oco.id} to replace {existing_oco.id}")
                    return True
                else:
                    raise
                    
        except Exception as e:
            logger.error(f"Error replacing broker OCO order: {e}", exc_info=True)
            return False

    def _dividends_from_activities(self, raw_activities, raw_nra, symbol=None):
        """The platform dividend records from the raw DIV and DIVNRA activities (shared by the lenient and the strict
        read, so the two cannot disagree about the same activities)."""
        # Build map of tax withholding by (symbol, date)
        nra_map = {}
        for nra in raw_nra:
            nra_symbol = from_alpaca_symbol(nra.get('symbol'))
            nra_date = nra.get('date') or nra.get('transaction_time')
            if nra_symbol and nra_date:
                nra_date_str = str(nra_date)[:10]  # Extract YYYY-MM-DD
                key = (nra_symbol, nra_date_str)
                nra_map[key] = nra_map.get(key, 0) + abs(float(nra.get('net_amount', 0) or 0))

        dividends = []
        for activity in raw_activities:
            act_symbol = from_alpaca_symbol(activity.get('symbol'))
            if symbol and act_symbol != symbol:
                continue

            date_str = activity.get('date') or activity.get('transaction_time')
            try:
                date_val = datetime.fromisoformat(str(date_str)) if date_str else None
            except (ValueError, TypeError):
                date_val = date_str

            # Look up matching tax withholding
            date_key = str(date_str)[:10] if date_str else None
            tax_withheld = nra_map.get((act_symbol, date_key), 0.0) if date_key else 0.0

            gross = float(activity.get('net_amount', 0) or 0)
            div_record = {
                # Alpaca stamps an id on every non-trade activity. It is the only
                # thing that tells two DIV activities for one payer on one date
                # apart (a special dividend alongside the regular one, a
                # correction), so get_cash_transfers() keys the income ledger on
                # it. Netting DIVNRA withholding into `amount` below is a separate
                # concern and does not make the id any less the broker's.
                'id': activity.get('id'),
                'symbol': act_symbol,
                'amount': round(gross - tax_withheld, 2),   # NET dividend (income kept)
                'gross_amount': gross,
                'date': date_val,
                'drip_quantity': None,
                'drip_price': None,
                'tax_withheld': tax_withheld,
            }
            dividends.append(div_record)
        return dividends

    #: Page size of the activities endpoint (its maximum) and a hard stop on the number of pages read.
    ACTIVITIES_PAGE_SIZE = 100
    ACTIVITIES_MAX_PAGES = 200

    def _fetch_activities_strict(self, act_type: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """EVERY activity of one type in the window, paged (page_size 100, page_token = the last id), and RAISING on
        any failure -- unlike ``_fetch_activities`` (one page, [] on failure). Raises ``RuntimeError`` if the page
        limit is hit (ValueError), because a silently truncated history is not a history."""
        query: Dict[str, Any] = dict(params or {})
        query["page_size"] = self.ACTIVITIES_PAGE_SIZE
        rows: List[Dict[str, Any]] = []
        for _ in range(self.ACTIVITIES_MAX_PAGES):
            raw = self.client.get(f"/account/activities/{act_type}", query)
            page = raw if isinstance(raw, list) else ([raw] if raw else [])
            rows.extend(page)
            if len(page) < self.ACTIVITIES_PAGE_SIZE:
                return rows
            query["page_token"] = page[-1]["id"]
        raise ValueError(f"{act_type} activities exceed {self.ACTIVITIES_MAX_PAGES} pages: the history is truncated")

    def _require_client(self) -> None:
        if not self._check_authentication():
            raise ConnectionError(f"AlpacaAccount {self.id}: not authenticated with the broker")

    def get_dividends_strict(self, symbol=None, start_date=None, end_date=None):
        """``get_dividends`` that RAISES instead of answering ``[]`` when the broker cannot be read (not
        authenticated, DIV or DIVNRA fetch failed, ...) and reads EVERY page of activities. [] means no dividends."""
        self._require_client()
        params = {}
        if start_date:
            params["after"] = start_date.isoformat() if hasattr(start_date, 'isoformat') else str(start_date)
        if end_date:
            params["until"] = end_date.isoformat() if hasattr(end_date, 'isoformat') else str(end_date)
        raw_activities = self._fetch_activities_strict("DIV", params)
        raw_nra = self._fetch_activities_strict("DIVNRA", params)
        return self._dividends_from_activities(raw_activities, raw_nra, symbol)

    def get_dividends(self, symbol=None, start_date=None, end_date=None):
        """Get dividend history from Alpaca activities API."""
        if not self._check_authentication():
            return []

        try:
            params = {}
            if start_date:
                params["after"] = start_date.isoformat() if hasattr(start_date, 'isoformat') else str(start_date)
            if end_date:
                params["until"] = end_date.isoformat() if hasattr(end_date, 'isoformat') else str(end_date)

            # TradingClient doesn't expose get_account_activities; use REST get() directly
            raw_activities = self.client.get("/account/activities/DIV", params or None)

            if not isinstance(raw_activities, list):
                raw_activities = [raw_activities] if raw_activities else []

            # Fetch DIVNRA (non-resident alien tax withholding) activities
            try:
                raw_nra = self.client.get("/account/activities/DIVNRA", params or None)
                if not isinstance(raw_nra, list):
                    raw_nra = [raw_nra] if raw_nra else []
            except Exception:
                raw_nra = []

            dividends = self._dividends_from_activities(raw_activities, raw_nra, symbol)

            logger.debug(f"[Account {self.id}] Retrieved {len(dividends)} dividend activities")
            return dividends

        except Exception as e:
            logger.error(f"[Account {self.id}] Error fetching dividends: {e}", exc_info=True)
            return []

    def _balance_history_impl(self, start_date, end_date, fetch_activities, strict: bool):
        """Portfolio history -> snapshots. ``fetch_activities`` reads the CSD/CSW transfers (lenient: one page, []
        on failure; strict: every page, raising). ``strict`` also refuses a missing equity value instead of
        reading it as 0."""
        from alpaca.trading.requests import GetPortfolioHistoryRequest

        params = {"timeframe": "1D", "period": "1A"}
        if start_date:
            params["start"] = start_date.strftime("%Y-%m-%d")
            params.pop("period", None)  # start overrides period
        if end_date:
            params["end"] = end_date.strftime("%Y-%m-%d")

        history = self.client.get_portfolio_history(GetPortfolioHistoryRequest(**params))

        # Fetch cash transfers (deposits/withdrawals) to compute actual daily P/L.
        # Alpaca's profit_loss from portfolio history does NOT exclude withdrawals,
        # so we need to subtract transfer amounts from equity changes ourselves.
        transfer_by_date = {}
        for act_type in ['CSD', 'CSW']:
            for act in fetch_activities(act_type):
                act_date = str(act.get('date', ''))[:10]
                amount = self._safe_float(act.get('net_amount'))
                if amount is None:
                    continue
                transfer_by_date[act_date] = transfer_by_date.get(act_date, 0.0) + amount

        snapshots = []
        timestamps = getattr(history, 'timestamp', []) or []
        equity_values = getattr(history, 'equity', []) or []

        # Build list of history dates for T+1 settlement shifting.
        # Transfers settle T+1: activity on Oct 29 → equity change on Oct 30.
        all_history_dates = []
        for ts in timestamps:
            d_obj = datetime.fromtimestamp(ts, tz=timezone.utc) if isinstance(ts, (int, float)) else ts
            all_history_dates.append(d_obj.strftime('%Y-%m-%d'))

        shifted_transfers = {}
        for act_date, amount in transfer_by_date.items():
            shifted = False
            for hd in all_history_dates:
                if hd > act_date:
                    shifted_transfers[hd] = shifted_transfers.get(hd, 0.0) + amount
                    shifted = True
                    break
            if not shifted:
                shifted_transfers[act_date] = shifted_transfers.get(act_date, 0.0) + amount
        transfer_by_date = shifted_transfers

        prev_equity = None
        for i, ts in enumerate(timestamps):
            if strict and (i >= len(equity_values) or equity_values[i] is None):
                raise ValueError(f"portfolio history has no equity for {ts}")
            equity = float(equity_values[i]) if i < len(equity_values) and equity_values[i] is not None else 0.0
            date_obj = datetime.fromtimestamp(ts, tz=timezone.utc) if isinstance(ts, (int, float)) else ts
            date_str = date_obj.strftime('%Y-%m-%d')

            # Compute actual daily market P/L by subtracting transfers
            if prev_equity is not None:
                equity_change = equity - prev_equity
                transfer = transfer_by_date.get(date_str, 0.0)
                daily_pl = equity_change - transfer
            else:
                daily_pl = 0.0

            snapshots.append({
                'date': date_obj,
                'net_liquidating_value': equity,
                'cash_balance': 0.0,
                'equity_value': equity,
                'profit_loss': daily_pl,
            })
            prev_equity = equity

        logger.debug(f"[Account {self.id}] Retrieved {len(snapshots)} balance history snapshots")
        return snapshots

    def get_balance_history_strict(self, start_date=None, end_date=None):
        """``get_balance_history`` that RAISES when the portfolio history or the transfers cannot be read (the
        lenient one answers [] or a transfer-blind history) and refuses a missing equity value."""
        self._require_client()
        return self._balance_history_impl(start_date, end_date, self._fetch_activities_strict, True)

    def get_balance_history(self, start_date=None, end_date=None):
        """Get portfolio history from Alpaca portfolio history API."""
        if not self._check_authentication():
            return []

        try:
            return self._balance_history_impl(start_date, end_date, self._fetch_activities, False)

        except Exception as e:
            logger.error(f"[Account {self.id}] Error fetching balance history: {e}", exc_info=True)
            return []

    def get_filled_trades(self, symbol=None, start_date=None, end_date=None):
        """Get filled trade history from Alpaca closed orders."""
        if not self._check_authentication():
            return []

        try:
            raw_orders = self._fetch_raw_alpaca_orders(
                status=OrderStatus.CLOSED, fetch_all=True, full_history=True)
            trades = []
            seen_ids = set()

            def _walk(orders):
                # Orders are fetched with nested=True, so a bracket/OCO exit leg
                # (stop-loss / take-profit) is returned only inside its parent's
                # ``legs``. Walk them recursively so filled legs are not lost.
                for o in orders or []:
                    yield o
                    yield from _walk(getattr(o, 'legs', None))

            for order in _walk(raw_orders):
                order_id = getattr(order, 'id', None)
                if order_id is not None:
                    key = str(order_id)
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)

                filled_qty = float(getattr(order, 'filled_qty', 0) or 0)
                if filled_qty <= 0:
                    continue

                order_symbol = from_alpaca_symbol(getattr(order, 'symbol', None))
                if symbol and order_symbol != symbol:
                    continue

                filled_at = getattr(order, 'filled_at', None) or getattr(order, 'created_at', None)
                if filled_at:
                    if start_date and filled_at < start_date:
                        continue
                    if end_date and filled_at > end_date:
                        continue

                # Normalize side from Alpaca enum
                side_raw = getattr(order, 'side', None)
                side_str = str(side_raw).lower() if side_raw else ''
                if 'buy' in side_str:
                    side = 'BUY'
                else:
                    side = 'SELL'

                filled_price = float(getattr(order, 'filled_avg_price', 0) or 0)

                trades.append({
                    'symbol': order_symbol,
                    'qty': filled_qty,
                    'side': side,
                    'date': filled_at,
                    'price': filled_price,
                })

            logger.debug(f"[Account {self.id}] Retrieved {len(trades)} filled trades")
            return trades

        except Exception as e:
            # Raise (not []) so the caller can tell a failed fetch from "no trades"
            # (the Overview keeps its old rows on a failed fetch).
            logger.error(f"[Account {self.id}] Error fetching filled trades: {e}", exc_info=True)
            raise

    def get_filled_trades_strict(self, symbol=None, start_date=None, end_date=None):
        """``get_filled_trades`` that RAISES when not authenticated (the lenient one answers []); a failed orders
        fetch already raises there."""
        self._require_client()
        return self.get_filled_trades(symbol, start_date, end_date)

    # ======================================================================
    # OptionsAccountInterface — market data (chain / quote / ATM-IV)
    # ======================================================================
    def _get_option_data_client_raw(self):
        """Lazily create & cache a ``raw_data=True`` OptionHistoricalDataClient.

        The chain and quote read snapshots through this client because the SDK's typed
        ``OptionsSnapshot`` drops ``dailyBar``/``prevDailyBar`` (see
        ``parse_alpaca_option_snapshot``); it is the account's only option market-data client.
        A pre-set/monkeypatched ``self._option_data_client_raw`` is honored.
        """
        client = getattr(self, "_option_data_client_raw", None)
        if client is None:
            from alpaca.data.historical.option import OptionHistoricalDataClient
            client = OptionHistoricalDataClient(
                api_key=self.settings["api_key"],
                secret_key=self.settings["api_secret"],
                raw_data=True,
            )
            self._option_data_client_raw = client
        return client

    def _option_data_session(self):
        """The completed session a live option read takes its VOLUME from:
        ``decision_data_session(self.decision_label())`` -- the label of the live decision
        instant (``OptionsAccountInterface.decision_label``, the same clock the action's DTE
        window uses), and ``prior_session_v1``: the regular session before that New York
        date, even after today's close. A backtest bar D reads D, and bar D is the live
        decision made during the next session -- the same bar either way."""
        from ba2_common.core.market_calendar import decision_data_session
        return decision_data_session(self.decision_label())

    def _options_feed(self):
        """Return the OptionsFeed to use. Defaults to INDICATIVE unless an OPRA
        subscription is configured via the optional ``options_feed`` setting."""
        from alpaca.data.enums import OptionsFeed
        feed_setting = (self.settings.get("options_feed") or "indicative").lower()
        if feed_setting == "opra":
            return OptionsFeed.OPRA
        return OptionsFeed.INDICATIVE

    @staticmethod
    def _option_right_to_contract_type(option_type):
        """Map our OptionRight -> alpaca ContractType (or None for both sides)."""
        if option_type is None:
            return None
        from alpaca.trading.enums import ContractType
        from ...core.types import OptionRight
        if option_type == OptionRight.CALL:
            return ContractType.CALL
        if option_type == OptionRight.PUT:
            return ContractType.PUT
        return None

    @alpaca_api_retry
    def _get_option_contracts_meta(self, underlying: str, expiry_min, expiry_max,
                                   option_type=None, strike_min=None, strike_max=None) -> Dict[str, Any]:
        """Fetch option contract metadata (strike / expiry / type / open interest)
        for the underlying within the given filters, paging through all results.

        Returns a dict keyed by OCC contract symbol -> alpaca OptionContract.
        Strike filters must be passed to Alpaca as STRINGS on this request.
        """
        from alpaca.trading.requests import GetOptionContractsRequest

        contract_type = self._option_right_to_contract_type(option_type)
        meta: Dict[str, Any] = {}
        page_token = None

        while True:
            request = GetOptionContractsRequest(
                underlying_symbols=[underlying],
                expiration_date_gte=expiry_min,
                expiration_date_lte=expiry_max,
                type=contract_type,
                strike_price_gte=(str(strike_min) if strike_min is not None else None),
                strike_price_lte=(str(strike_max) if strike_max is not None else None),
                limit=10000,
                page_token=page_token,
            )
            response = self.client.get_option_contracts(request)
            contracts = getattr(response, "option_contracts", None) or []
            for contract in contracts:
                symbol = getattr(contract, "symbol", None)
                if symbol:
                    meta[symbol] = contract

            page_token = getattr(response, "next_page_token", None)
            if not page_token:
                break

        return meta

    #: Standard OCC option symbol: 1-6 char alphabetic root, 6-digit date, C/P, 8-digit
    #: strike. A corporate-action ADJUSTED contract carries a non-standard root
    #: ("AAPL1260116C00150000", "1SPY..."). Same rule the two historical providers already
    #: apply (``ba2_providers/options/alpaca.py``, ``tastytrade.py``).
    _STANDARD_OCC_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")

    def _is_standard_deliverable(self, occ_symbol: str, meta, underlying: str) -> bool:
        """Does this contract deliver the 100 shares every money site assumes? (OPT-L7)

        Two independent checks, because neither alone is sufficient:

        * ``meta.size`` is the AUTHORITATIVE shares-per-contract when the broker publishes
          it. An UNREADABLE value is refused rather than assumed to be 100 — assuming the
          standard size is the entire defect, one field further in. A value the broker
          simply does not send (``None``) falls through to the root check, because refusing
          the whole live chain over one optional field would be worse than the risk.
        * the OCC ROOT catches the adjusted contracts whose deliverable is not expressible
          as a share count at all — shares plus cash, or a different security — where a
          published ``size`` of 100 would be actively misleading.
        """
        from ...core.interfaces.OptionsAccountInterface import DEFAULT_OPTION_MULTIPLIER

        size_raw = getattr(meta, "size", None)
        if size_raw is not None:
            try:
                size = float(size_raw)
                if not math.isfinite(size):
                    raise ValueError("not finite")
            except (TypeError, ValueError):
                logger.warning(
                    f"Dropping option contract {occ_symbol}: its deliverable size is "
                    f"UNREADABLE ({size_raw!r}) and must not be assumed to be 100 — every "
                    f"sizing, reserve and assignment calculation would use the wrong "
                    f"multiplier.")
                return False
            if abs(size - DEFAULT_OPTION_MULTIPLIER) > 1e-9:
                logger.warning(
                    f"Dropping option contract {occ_symbol}: it delivers {size_raw} shares "
                    f"per contract, not {DEFAULT_OPTION_MULTIPLIER}. Every money site in "
                    f"the platform prices a contract at {DEFAULT_OPTION_MULTIPLIER} shares, "
                    f"so a 'covered' call written against it would be partly naked.")
                return False

        root = getattr(meta, "root_symbol", None)
        if root and str(root).upper() != str(underlying).upper():
            logger.warning(
                f"Dropping option contract {occ_symbol}: its root {root!r} is not the "
                f"underlying {underlying!r}, which marks a corporate-action ADJUSTED "
                f"contract whose deliverable is not {DEFAULT_OPTION_MULTIPLIER} ordinary "
                f"shares.")
            return False
        if not self._STANDARD_OCC_RE.match(occ_symbol or ""):
            logger.warning(
                f"Dropping option contract {occ_symbol}: non-standard OCC root, which marks "
                f"a corporate-action ADJUSTED contract. Both historical providers filter "
                f"the same class.")
            return False
        return True

    @alpaca_api_retry
    def get_option_chain(self, underlying: str, expiry_min, expiry_max,
                         option_type=None, strike_min=None, strike_max=None) -> List[Any]:
        """Return option-chain rows (quote + Greeks + liquidity) for the underlying
        within the given expiry / strike / type filters.

        Joins live snapshot data (the RAW OptionHistoricalDataClient.get_option_chain, parsed
        by ``parse_alpaca_option_snapshot``) with contract metadata
        (TradingClient.get_option_contracts) on the OCC symbol. The raw client returns ONE
        dict keyed by OCC symbol: the SDK's ``_get_marketdata`` follows ``next_page_token``
        and merges every page's ``snapshots`` itself.

        ``volume`` is what the contract traded in the decision's data session
        (``_option_data_session``, computed ONCE per call; ``option_session.session_volume``
        of the snapshot's daily bars): the same session a backtest bar reads (BT/live
        option parity B3). A contract whose snapshot is MALFORMED is excluded with an ERROR
        naming it (plus one summary line per call); the rest of the chain is kept.

        Contracts whose DELIVERABLE is not the standard 100 shares are dropped — see
        ``_is_standard_deliverable`` (OPT-L7).
        """
        from alpaca.data.requests import OptionChainRequest
        from ba2_common.core.option_session import session_volume
        from ...core.option_types import OptionContract
        from ...core.types import OptionRight

        contract_type = self._option_right_to_contract_type(option_type)

        request = OptionChainRequest(
            underlying_symbol=underlying,
            feed=self._options_feed(),
            type=contract_type,
            strike_price_gte=strike_min,
            strike_price_lte=strike_max,
            expiration_date_gte=expiry_min,
            expiration_date_lte=expiry_max,
        )

        data_session = self._option_data_session()
        snapshots = self._get_option_data_client_raw().get_option_chain(request) or {}
        meta_by_symbol = self._get_option_contracts_meta(
            underlying, expiry_min, expiry_max,
            option_type=option_type, strike_min=strike_min, strike_max=strike_max,
        )

        chain: List[OptionContract] = []
        excluded: List[str] = []
        for occ_symbol, snapshot in snapshots.items():
            meta = meta_by_symbol.get(occ_symbol)
            if meta is None:
                # No contract metadata (strike/expiry/type) — skip; we cannot build a row.
                continue

            # --- Contract metadata (guard every field) ---
            meta_type = getattr(meta, "type", None)
            type_value = str(getattr(meta_type, "value", meta_type) or "").lower()
            if type_value == OptionRight.CALL.value:
                row_type = OptionRight.CALL
            elif type_value == OptionRight.PUT.value:
                row_type = OptionRight.PUT
            else:
                row_type = None

            strike = getattr(meta, "strike_price", None)
            expiry = getattr(meta, "expiration_date", None)

            # DELIVERABLE SIZE (OPT-L7). Every money site in the platform hardcodes 100
            # shares per contract — `floor(held / 100)` sizes a covered call, `strike * 100`
            # reserves a CSP, `put_assignment_cost` prices delivery — and this loop used to
            # drop both fields that say whether that is true. A corporate-action ADJUSTED
            # contract can deliver 150 shares, or shares plus cash, or another security, and
            # it entered the chain looking exactly like an ordinary one. Writing one
            # "covered" call against 100 held shares when the contract obliges 150 is a
            # 50-share naked short that no gate downstream can see.
            #
            # REFUSED, not adjusted: this is the rule both HISTORICAL providers already
            # apply (`ba2_providers/options/alpaca.py`'s standard-OCC-root regex,
            # `tastytrade.py`'s `shares-per-contract != 100`), the live chain was the single
            # un-plugged hole, and a %OTM/delta selection never wants an adjusted contract
            # anyway. Making the whole stack multiplier-aware is a much larger change.
            if not self._is_standard_deliverable(occ_symbol, meta, underlying):
                continue

            # Defensive filtering (the API already filters, but enforce anyway).
            if option_type is not None and row_type is not None and row_type != option_type:
                continue
            if strike is not None:
                if strike_min is not None and strike < strike_min:
                    continue
                if strike_max is not None and strike > strike_max:
                    continue
            if expiry is not None:
                if expiry_min is not None and expiry < expiry_min:
                    continue
                if expiry_max is not None and expiry > expiry_max:
                    continue

            open_interest = None
            oi_raw = getattr(meta, "open_interest", None)
            if oi_raw is not None:
                try:
                    open_interest = int(float(oi_raw))
                except (TypeError, ValueError):
                    open_interest = None

            # --- Snapshot quote / trade / greeks / session volume ---
            # A MALFORMED snapshot (a present bar without t/v, a zoneless timestamp, a
            # non-count volume on the session's bar) excludes THAT contract, loudly -- one bad
            # row must not take the whole underlying's chain down with it. Never a default:
            # the contract is absent, not priced or sized from a guess.
            try:
                snap = parse_alpaca_option_snapshot(snapshot)
                volume = session_volume(snap["bars"], data_session)
            except (ValueError, TypeError) as e:
                excluded.append(occ_symbol)
                logger.error(
                    f"Excluding option contract {occ_symbol} from the {underlying} chain: "
                    f"its Alpaca snapshot is malformed ({e}).")
                continue

            chain.append(OptionContract(
                symbol=occ_symbol,
                underlying=getattr(meta, "underlying_symbol", None) or underlying,
                option_type=row_type,
                strike=strike,
                expiry=expiry,
                bid=snap["bid"],
                ask=snap["ask"],
                last=snap["last"],
                implied_volatility=snap["iv"],
                delta=snap["delta"],
                gamma=snap["gamma"],
                theta=snap["theta"],
                vega=snap["vega"],
                open_interest=open_interest,
                volume=volume,
                rho=snap["rho"],
                quote_time=snap["quote_time"],
                greeks_source=self.OPTION_GREEKS_SOURCE,
            ))

        if excluded:
            logger.error(
                f"{underlying} option chain: excluded {len(excluded)} of {len(snapshots)} "
                f"contract(s) with a malformed Alpaca snapshot "
                f"(data session {data_session}): {', '.join(excluded[:10])}"
                f"{' ...' if len(excluded) > 10 else ''}")
        return chain

    @alpaca_api_retry
    def get_option_quote(self, contract_symbol: str) -> Optional[Any]:
        """Return the latest quote + Greeks for a single OCC option contract, or
        None if no snapshot is available.

        Read from the RAW snapshot like ``get_option_chain`` (the typed SDK model drops the
        daily bars), so the quote carries the data session's ``volume`` and ``rho`` too.

        ONLY THE VOLUME DEGRADES. Closes price off this quote (``CloseOptionAction``, the
        exit seams), so a malformed daily bar -- or a market calendar that cannot answer the
        data session -- must not fail a live close: it is logged at ERROR naming the contract
        and the defect, and the quote is returned with ``volume=None`` (MISSING, never 0) and
        its bid/ask/greeks intact. A malformed QUOTE itself (not an object, a zoneless quote
        or trade time) still raises: that is the price the close would be sent at."""
        from alpaca.data.requests import OptionSnapshotRequest
        from ba2_common.core.market_calendar import MarketCalendarUnavailable
        from ba2_common.core.option_session import session_volume
        from ...core.option_types import OptionQuote

        request = OptionSnapshotRequest(
            symbol_or_symbols=contract_symbol,
            feed=self._options_feed(),
        )
        snapshots = self._get_option_data_client_raw().get_option_snapshot(request) or {}
        snapshot = snapshots.get(contract_symbol)
        if snapshot is None:
            return None

        snap = parse_alpaca_option_quote_fields(snapshot)
        try:
            volume = session_volume(parse_alpaca_option_bars(snapshot),
                                    self._option_data_session())
        except (ValueError, TypeError, MarketCalendarUnavailable) as e:
            logger.error(
                f"Option quote for {contract_symbol}: its session volume is unavailable "
                f"({type(e).__name__}: {e}); returning the quote with volume=None.")
            volume = None
        return OptionQuote(
            symbol=contract_symbol,
            bid=snap["bid"],
            ask=snap["ask"],
            last=snap["last"],
            implied_volatility=snap["iv"],
            delta=snap["delta"],
            gamma=snap["gamma"],
            theta=snap["theta"],
            vega=snap["vega"],
            timestamp=snap["quote_time"],
            rho=snap["rho"],
            volume=volume,
        )

    def get_atm_implied_volatility(self, underlying: str) -> Optional[float]:
        """Return the near-ATM implied volatility for the underlying (0-1), picking
        the contract whose strike is nearest the current spot price from a
        near-dated chain. Returns None if no spot or empty chain."""
        spot = self.get_instrument_current_price(underlying, 'mid')
        if spot is None:
            logger.warning(f"get_atm_implied_volatility: no spot price for {underlying}")
            return None

        today = datetime.now(timezone.utc).date()
        expiry_min = today + timedelta(days=20)
        expiry_max = today + timedelta(days=45)

        chain = self.get_option_chain(underlying, expiry_min, expiry_max) or []
        candidates = [c for c in chain
                      if getattr(c, "strike", None) is not None
                      and getattr(c, "implied_volatility", None) is not None]
        if not candidates:
            logger.warning(f"get_atm_implied_volatility: empty/IV-less chain for {underlying}")
            return None

        nearest = min(candidates, key=lambda c: abs(c.strike - spot))
        return nearest.implied_volatility

    # ======================================================================
    # IV rank from DERIVED ATM-IV history (BT/live statistic parity)
    #
    # ``OptionsAccountInterface._iv_series`` / ``get_iv_rank`` read the ~daily 16:30
    # ``option_iv_snapshot`` rows (Alpaca snapshot IV, calls+puts nearest strike), a different
    # statistic from the backtest's and with only days of history. Here the series comes from
    # ``AtmIvHistoryProvider`` (Alpaca daily option bars inverted with the backtest's own
    # Black-Scholes and ATM selection). Overridden HERE, not in the shared interface, so no
    # package changes; see ``modules/dataproviders/options/atm_iv_history.py``.
    # ======================================================================
    #: minimum share of the window's sessions that must carry a value before a rank is served
    IV_RANK_MIN_COVERAGE = 0.80

    def _atm_iv_history(self):
        p = getattr(self, "_atm_iv_history_provider", None)
        if p is None:
            from ..dataproviders.options.atm_iv_history import get_provider_for_credentials
            from ba2_common.core.ohlcv_history import account_history_source
            p = get_provider_for_credentials(self.settings["api_key"], self.settings["api_secret"],
                                             bool(self.settings["paper_account"]),
                                             history_source=account_history_source(self.settings))
            self._atm_iv_history_provider = p
        return p

    def _snapshot_iv_by_session(self, underlying: str, start, end) -> Dict[Any, float]:
        """The 16:30 snapshot rows as {New York session date: atm_iv} (latest row of a day)."""
        from ba2_common.core.models import OptionIVSnapshot
        from zoneinfo import ZoneInfo
        ny = ZoneInfo("America/New_York")
        lo = datetime(start.year, start.month, start.day, tzinfo=timezone.utc) - timedelta(days=1)
        with get_db() as session:
            rows = session.exec(
                select(OptionIVSnapshot).where(
                    OptionIVSnapshot.account_id == self.id,
                    OptionIVSnapshot.underlying == underlying,
                    OptionIVSnapshot.recorded_at >= lo)
                .order_by(OptionIVSnapshot.recorded_at)).all()
            pairs = [(r.recorded_at, r.atm_iv) for r in rows]
        out: Dict[Any, float] = {}
        for ts, iv in pairs:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            d = ts.astimezone(ny).date()
            if start <= d <= end:
                out[d] = iv
        return out

    def _iv_rank_state(self, underlying: str, lookback_days: Optional[int]) -> Dict[str, Any]:
        """Series + current for the rank, from the STORE ONLY: this never calls the API. The
        cache is filled earlier, inside the symbol's analysis task (``atm_iv_task_hook``).

        Keys: ok (series complete), series (values strictly before the last completed session
        L), current (derived IV of L), n/m (coverage of the series), status, provenance, reason."""
        import math as _math
        from ..dataproviders.options.atm_iv_history import STATUS_COMPLETE, merge_snapshots
        if lookback_days is None:
            lookback_days = self.IV_RANK_LOOKBACK_DAYS
        state: Dict[str, Any] = {"ok": False, "series": [], "current": None, "n": 0, "m": 0,
                                 "status": "unavailable", "provenance": {}, "reason": None,
                                 "L": None, "resolved": 0, "need": 0}
        try:
            prov = self._atm_iv_history()
            L = prov.last_completed_session()
            res = prov.peek(underlying, L, lookback_days)
            df = prov.read_store(underlying)
            # a 'no_spot' row means "could not derive" -- a snapshot MAY fill that date; a bar
            # tombstone (thin day) is a derived outcome and may not be back-filled
            stored = ({ts.date() for ts, why in zip(df["session_date"], df["reason"]) if why != "no_spot"}
                      if len(df) else set())
            snaps = (self._snapshot_iv_by_session(underlying, res.window_start, L)
                     if res.window_start is not None else {})
            merged, provenance = merge_snapshots(res, snaps, stored)
            series = {d: v for d, v in merged.items() if d < L}
            tomb = [d for d in res.tombstone_days if d < L and d not in series]
            m = max(res.expected - 1, 0)
            resolved = len(series) + len(tomb)
            state.update(status=res.status, reason=res.reason, series=list(series.values()),
                         current=res.values.get(L), n=len(series), m=m, resolved=resolved,
                         need=_math.ceil(self.IV_RANK_MIN_COVERAGE * m),
                         provenance=provenance, L=L, ok=res.status == STATUS_COMPLETE)
        except Exception as e:  # noqa: BLE001 -- fail closed, loudly (a gate reading None stays shut)
            state["reason"] = f"{type(e).__name__}: {e}"
            logger.warning(f"ATM-IV history unavailable for {underlying}: {state['reason']}")
        return state

    def _iv_series(self, underlying: str, lookback_days: Optional[int] = None):
        """Trailing ATM-IV samples strictly before the last completed session: derived rows
        first, 16:30 snapshots only for dates with no derived row. Empty unless the derived
        series is complete (a filling series must not look like a short real one)."""
        st = self._iv_rank_state(underlying, lookback_days)
        return list(st["series"]) if st["ok"] else []

    def iv_sample_count(self, underlying: str, lookback_days: Optional[int] = None) -> int:
        """Readiness count from the STORE ONLY (the startup report must not start fills or
        spend API calls). 0 unless ``get_iv_rank`` could actually serve a rank now (series
        complete, resolved coverage met, a derived value for the last session), so the report
        never says ARMED for a gate that cannot fire."""
        st = self._iv_rank_state(underlying, lookback_days)
        if not st["ok"] or st["resolved"] < st["need"] or st["current"] is None:
            return 0
        return int(st["n"])

    #: symbol -> reason the latest ``get_iv_rank`` returned None (display only; one source with
    #: the 'IV rank for X unavailable: ...' warning). Class-level dict shared by design: the
    #: condition reads it right after the call on the same account object.
    _iv_rank_reasons: Dict[str, str] = {}

    def iv_rank_unavailable_reason(self, underlying: str) -> Optional[str]:
        return self._iv_rank_reasons.get(underlying)

    def get_iv_rank(self, underlying: str, lookback_days: Optional[int] = None,
                    min_samples: int = 20, current: Optional[float] = None) -> Optional[float]:
        """IV percentile of the LAST COMPLETED SESSION's derived ATM IV against the trailing
        derived series (backtest parity: the BT ranks the as-of bar's IV against the sessions
        before it). ``current`` may be supplied by a caller that holds one; it is NOT fetched
        from the live snapshot any more.

        None (gate false, exactly as 'IV rank unavailable') while the series is filling or
        unavailable, when RESOLVED coverage (values + tombstones) is below 80% of the window's
        sessions, when the last session has no derived value, or when fewer than ``min_samples``
        usable values exist (the backtest's rule). Never a partial number. One warning per
        symbol per day."""
        import math as _m
        from datetime import date as _date
        from ..dataproviders.options.atm_iv_history import _warn_once_per_day
        st = self._iv_rank_state(underlying, lookback_days)
        today = _date.today()

        self._iv_rank_reasons.pop(underlying, None)

        def _none(why: str):
            self._iv_rank_reasons[underlying] = why
            _warn_once_per_day(f"ivrank:{self.id}:{underlying}",
                               f"IV rank for {underlying} unavailable: {why}", today)
            return None

        if not st["ok"]:
            if st["status"] == "filling":
                return _none(f"ATM-IV history filling {st['n']}/{st['m']} (filled by the symbol's analysis task)")
            return _none(f"ATM-IV history {st['status']} ({st['reason']})")
        # RESOLVED coverage (value or tombstone) gates 'complete'; the sample floor is then the
        # backtest's own: ``_iv_rank_from_series(min_samples)`` over the usable values.
        if st["resolved"] < st["need"]:
            return _none(f"resolved coverage {st['resolved']}/{st['m']} below the required {st['need']}")
        cur = current if current is not None else st["current"]
        if cur is None:
            return _none(f"no derived ATM IV for the last completed session {st['L']}")
        rank = self._iv_rank_from_series(st["series"], cur, min_samples)
        if rank is None:
            return _none(f"fewer than {min_samples} usable samples ({st['n']}/{st['m']}) or an "
                         f"implausible current value")
        return rank

    # ======================================================================
    # OptionsAccountInterface — TEMPORARY stubs (replaced in later tasks)
    # ======================================================================
    @staticmethod
    def _parse_occ_symbol(occ: str):
        """Parse an OCC option symbol into (underlying, expiry, right, strike).

        OCC format: <ROOT><YYMMDD><C|P><STRIKE*1000 as 8 digits>. The root is
        variable length (1-6 chars), so parse from the right:
          - last 8 chars  = strike x 1000
          - char at -9    = 'C' (call) / 'P' (put)
          - chars -15:-9  = YYMMDD expiry
          - everything before -15 = root / underlying

        Example: "AAPL260116C00150000" -> ("AAPL", date(2026,1,16), CALL, 150.0)
        """
        from datetime import date
        from ...core.types import OptionRight

        strike = int(occ[-8:]) / 1000.0
        right_char = occ[-9].upper()
        if right_char == "C":
            right = OptionRight.CALL
        elif right_char == "P":
            right = OptionRight.PUT
        else:
            raise ValueError(f"invalid OCC right char {right_char!r} in {occ!r}")
        yymmdd = occ[-15:-9]
        # OCC YY is 2000-based (00-99 -> 2000-2099)
        expiry = date(2000 + int(yymmdd[0:2]), int(yymmdd[2:4]), int(yymmdd[4:6]))
        root = occ[:-15]
        return root, expiry, right, strike

    @staticmethod
    def _to_float_or_none(value):
        """Coerce an optional broker field to float, preserving None."""
        return float(value) if value is not None else None

    @alpaca_api_retry
    def get_option_positions(self) -> Optional[List["OptionPosition"]]:
        """Return all held option positions as broker-agnostic OptionPosition
        objects. Equity (and any non-option) positions are filtered out.

        Malformed OCC symbols are logged and skipped rather than crashing the
        whole call.

        TRI-STATE, mirroring ``get_positions()``: ``[]`` means the broker CONFIRMED an
        empty option book, ``None`` means the fetch FAILED. This used to be
        ``self.client.get_all_positions() or []``, which turned an unreadable book into a
        confirmed-flat one — the same conflation that, on the equity side during the
        2026-07-03 DNS outage, force-closed 8 real open transactions. It acquired teeth
        with OPT-S4: ``reconcile_externally_closed_option_transactions`` now CLOSES
        transactions whose contracts this call does not report, and on a spread it would
        cancel the protective long on the way out.
        """
        from ...core.option_types import OptionPosition
        from ...core.types import OrderDirection

        try:
            raw_positions = self.client.get_all_positions()
        except Exception as e:  # noqa: BLE001 — a failed fetch is UNKNOWN, never "flat"
            logger.error(
                f"[Account {self.id}] get_option_positions: could not fetch broker "
                f"positions ({e}). Reporting None (UNKNOWN) — callers must not read this "
                f"as an empty option book.", exc_info=True)
            return None
        if raw_positions is None:
            logger.error(
                f"[Account {self.id}] get_option_positions: the broker returned no "
                f"position payload at all. Reporting None (UNKNOWN), not an empty book.")
            return None
        positions: List[OptionPosition] = []

        for pos in raw_positions:
            asset_class = str(getattr(pos, "asset_class", "")).lower()
            if "option" not in asset_class:
                continue

            # The ENTIRE per-position mapping (OCC parse + required numeric
            # coercions + optional floats + construction) lives inside ONE
            # try/except so a single malformed broker row is skipped+warned
            # rather than aborting the whole call. avg_entry_price stays STRICT:
            # a missing required entry price skips that row (never defaulted).
            try:
                underlying, expiry, right, strike = self._parse_occ_symbol(pos.symbol)

                qty = float(pos.qty)
                side_str = str(getattr(pos, "side", "")).lower()
                if "short" in side_str or qty < 0:
                    side = OrderDirection.SELL
                else:
                    side = OrderDirection.BUY

                positions.append(OptionPosition(
                    contract_symbol=pos.symbol,
                    underlying=underlying,
                    option_type=right,
                    strike=strike,
                    expiry=expiry,
                    side=side,
                    quantity=abs(qty),
                    avg_entry_price=float(pos.avg_entry_price),
                    current_price=self._to_float_or_none(getattr(pos, "current_price", None)),
                    market_value=self._to_float_or_none(getattr(pos, "market_value", None)),
                    unrealized_pl=self._to_float_or_none(getattr(pos, "unrealized_pl", None)),
                    multiplier=100,
                ))
            except Exception as e:
                logger.warning(f"Skipping option position {getattr(pos, 'symbol', '?')}: {e}")
                continue

        return positions

    def _build_option_order_request(self, trading_order, legs):
        """Build an Alpaca option order request (PURE - no network, no DB).

        single leg -> Market/LimitOrderRequest with symbol=<OCC>, side, qty.
        2-4 legs   -> Market/LimitOrderRequest with order_class=MLEG, legs=[...],
                      qty=<overall>, and NO top-level symbol.

        Options must use TimeInForce.DAY. For MLEG limit orders, a positive
        limit_price is a net debit and a negative one is a net credit.
        """
        def _to_side(direction):
            return OrderSide.BUY if direction == OrderDirection.BUY else OrderSide.SELL

        def _to_intent(intent):
            if not intent:
                return None
            return PositionIntent(str(intent).lower())

        is_market = trading_order.order_type == CoreOrderType.MARKET
        tif = TimeInForce.DAY
        coid = str(trading_order.id)

        if len(legs) == 1:
            leg = legs[0]
            req_kwargs = dict(
                symbol=leg.contract_symbol,
                qty=trading_order.quantity,
                side=_to_side(leg.side),
                time_in_force=tif,
                client_order_id=coid,
            )
            intent = _to_intent(leg.position_intent)
            if intent is not None:
                req_kwargs["position_intent"] = intent
            if is_market:
                return MarketOrderRequest(**req_kwargs)
            return LimitOrderRequest(
                limit_price=self._round_option_limit(trading_order.limit_price,
                                                     up=leg.side == OrderDirection.BUY),
                **req_kwargs)

        # Multi-leg (2-4 legs) -> MLEG
        leg_requests = [
            OptionLegRequest(
                symbol=lg.contract_symbol,
                ratio_qty=lg.ratio_qty,
                side=_to_side(lg.side),
                position_intent=_to_intent(lg.position_intent),
            )
            for lg in legs
        ]
        req_kwargs = dict(
            qty=trading_order.quantity,
            order_class=OrderClass.MLEG,
            legs=leg_requests,
            time_in_force=tif,
            client_order_id=coid,
        )
        if is_market:
            return MarketOrderRequest(**req_kwargs)
        # +debit / -credit: conceding (paying more debit or taking less credit) is always UP.
        return LimitOrderRequest(
            limit_price=self._round_option_limit(trading_order.limit_price, up=True), **req_kwargs)

    @staticmethod
    def _round_option_limit(price, up: bool) -> float:
        """An option limit on the cent grid Alpaca accepts (42210000 rejects 3+ decimals).

        The indicative feed sometimes quotes 3 decimals (16.149), and the builders quote at
        that touch. Rounding is towards the fill (``up`` for a buy or an MLEG net, down for a
        single-leg sell) so the order keeps the touch it was quoted at, at most a cent away.
        Unlike the equity ``_round_price`` there is no sub-penny tier below $1.

        The price is first cut to 8 decimals: limits built by float arithmetic carry binary
        residue (0.1 + 0.2 = 0.30000000000000004) that a ceiling would otherwise push a whole
        cent away (0.31). A non-zero limit that would round to 0.00 (a sub-cent premium or
        credit) is refused: a zero limit is a different order, not a rounding of this one.
        """
        if price is None:
            raise ValueError("Option limit order has no limit price")
        rounding = ROUND_CEILING if up else ROUND_FLOOR
        rounded = float(Decimal(repr(round(price, 8))).quantize(Decimal("0.01"), rounding=rounding))
        if rounded == 0.0 and price != 0.0:
            raise ValueError(f"Option limit {price} is below one cent; refusing a 0.00 limit")
        if rounded != price:
            logger.info(f"Option limit {price} rounded {'up' if up else 'down'} to {rounded}")
        return rounded

    @alpaca_api_retry
    def _submit_option_order_impl(self, trading_order, legs, leg_orders=None):
        """Submit an option order to Alpaca and write the broker response back
        onto the already-persisted parent (and, for multi-leg, the leg children).

        The OptionsAccountInterface.submit_option_order wrapper has already
        persisted the parent TradingOrder (and leg children for multi-leg) and
        created a Transaction, and wraps this call in a try/except that marks
        the parent ERROR on exception. So here we build the request, submit it,
        write the broker ids/status back, persist, and return the parent.
        Genuine errors are allowed to propagate.
        """
        req = self._build_option_order_request(trading_order, legs)
        if getattr(req, "limit_price", None) is not None:
            trading_order.limit_price = float(req.limit_price)   # record the cent-rounded limit sent
        alpaca_order = self.client.submit_order(req)
        logger.info(
            f"Successfully submitted option order to Alpaca: "
            f"broker_order_id={alpaca_order.id}, legs={len(legs)}"
        )

        # PERSIST THE BROKER ID BEFORE ANYTHING ELSE CAN RAISE.
        # The wrapper's except block decides whether to terminalise this order and its leg
        # children by asking whether the broker has it (OPT-S1), and every line below —
        # cache invalidation, response mapping, per-leg matching — can throw. Written here
        # the "accepted but not yet recorded" window is one DB write wide instead of the
        # whole write-back; without it, a live combo could be marked ERROR and vanish from
        # the reserve and assignment gates while its contracts sit at the broker.
        trading_order.broker_order_id = str(alpaca_order.id) if alpaca_order.id else None
        if trading_order.broker_order_id:
            update_instance(trading_order)

        # Invalidate balance cache - a submitted order changes buying power.
        self.invalidate_balance_cache()

        # Reuse the equity path's status mapping so we don't hand-roll a partial map.
        result_order = self.alpaca_order_to_tradingorder(alpaca_order)

        trading_order.broker_order_id = str(alpaca_order.id) if alpaca_order.id else None
        if result_order.status:
            trading_order.status = result_order.status
        if result_order.filled_qty is not None:
            trading_order.filled_qty = result_order.filled_qty

        broker_legs = getattr(alpaca_order, "legs", None)
        if broker_legs:
            trading_order.legs_broker_ids = [str(l.id) for l in broker_legs]

        update_instance(trading_order)
        logger.info(
            f"Updated option order {trading_order.id} in database: "
            f"broker_order_id={trading_order.broker_order_id}, status={trading_order.status}"
        )

        # Multi-leg: match each persisted child to its broker leg and write back.
        if leg_orders and broker_legs:
            remaining = list(broker_legs)
            for idx, child in enumerate(leg_orders):
                matched = None
                # Prefer matching by contract symbol.
                for bl in remaining:
                    if getattr(bl, "symbol", None) == child.contract_symbol:
                        matched = bl
                        break
                # Fall back to positional matching.
                if matched is None and idx < len(remaining):
                    matched = remaining[idx]
                if matched is None:
                    logger.warning(
                        f"Could not match child option leg {child.id} "
                        f"({child.contract_symbol}) to a broker leg"
                    )
                    continue
                remaining.remove(matched)
                child.broker_order_id = str(matched.id) if matched.id else None
                child_result = self.alpaca_order_to_tradingorder(matched)
                if child_result.status:
                    child.status = child_result.status
                if child_result.filled_qty is not None:
                    child.filled_qty = child_result.filled_qty
                update_instance(child)
                logger.debug(
                    f"Updated option leg child {child.id}: "
                    f"broker_order_id={child.broker_order_id}, status={child.status}"
                )

        return trading_order

    def close_option_position(self, position, order_type="limit", limit_price=None,
                              transaction_id=None):
        """Submit a single-leg closing order that RIDES the open position's transaction.

        The ``transaction_id=`` was previously omitted (the call was positional and stopped
        at ``limit_price``), so ``submit_option_order`` minted a BRAND NEW Transaction for
        every exit: the original position never reached CLOSED, so the exit condition that
        decided to close it stayed true and re-submitted on every following pass, and the
        buying-power reserve plus the short-put assignment exposure were never released
        (``open_option_orders_book_wide`` holds an order until its transaction is
        CLOSED/FAILED, and FILLED is not a terminal transaction status).

        The id is resolved HERE rather than demanded from the caller because this method is
        reachable from ``CloseOptionAction``, from operator scripts and from anything added
        later; an explicit ``transaction_id`` from a caller that has one still wins.

        An UNRESOLVED link does not block the exit. Flattening a real position matters more
        than the ledger link, and refusing here would strand a position that can no longer
        be closed — the same argument the cover guard makes for exempting ``"close"``. It is
        logged as an error rather than passed over in silence, because the resulting orphan
        transaction is exactly the state an operator has to repair by hand.
        """
        from ba2_trade_platform.core.option_types import OptionLeg
        from ba2_trade_platform.core.types import OrderDirection
        close_side = OrderDirection.SELL if position.side == OrderDirection.BUY else OrderDirection.BUY
        intent = "sell_to_close" if position.side == OrderDirection.BUY else "buy_to_close"
        leg = OptionLeg(
            contract_symbol=position.contract_symbol, side=close_side, position_intent=intent,
            option_type=position.option_type, strike=position.strike, expiry=position.expiry,
            underlying=position.underlying,
        )
        if transaction_id is None:
            transaction_id = self.open_option_transaction_id_for_contract(
                position.contract_symbol)
        if transaction_id is None:
            logger.error(
                f"Closing {position.contract_symbol} but no OPEN transaction holding it "
                f"could be found — the close will be booked on a NEW transaction and the "
                f"original position (if any) will not reach CLOSED. Submitting anyway: "
                f"flattening the position at the broker takes priority over the ledger link.")
        return self.submit_option_order(
            [leg], int(position.quantity), order_type, limit_price,
            option_strategy="close", transaction_id=transaction_id)

    # ------------------------------------------------------------------
    # Option assignment / exercise / expiry reconciliation (Phase C2)
    # ------------------------------------------------------------------
    @alpaca_api_retry
    def get_option_activities(self, after: "datetime | None" = None,
                              activity_types=("OPASN", "OPEXC", "OPEXP", "OPCSH")) -> List[dict]:
        """Fetch raw broker option lifecycle activities (assignment/exercise/
        expiry/cash-settle) from the Trading API ``/v2/account/activities``.

        The alpaca-py ``TradingClient`` does NOT wrap the multi-type activities
        endpoint, so we use its inherited REST ``get(path, data)`` helper
        directly (same mechanism already used by ``get_dividends`` /
        ``get_balance_history``). Returns a list of raw activity dicts. Network
        failures are logged and an empty list returned (never raises).

        NOT unit-tested against the network; ``reconcile_option_assignments`` is
        the tested core that consumes these dicts.
        """
        if not self._check_authentication():
            return []

        try:
            params: Dict[str, Any] = {
                "activity_types": ",".join(activity_types),
            }
            if after is not None:
                params["after"] = after.isoformat() if hasattr(after, "isoformat") else str(after)

            raw = self.client.get("/account/activities", params)
            if raw is None:
                return []
            if not isinstance(raw, list):
                raw = [raw]
            logger.debug(f"[Account {self.id}] Retrieved {len(raw)} option activities")
            return raw
        except Exception as e:
            logger.error(f"[Account {self.id}] Error fetching option activities: {e}", exc_info=True)
            return []

    def _find_option_order_for_contract(self, occ: str) -> "Optional[TradingOrder]":
        """Most recent filled/open OPTION TradingOrder for this contract on this
        account, used to attribute the activity to its originating expert.

        SYNTHETIC SETTLEMENT ROWS ARE EXCLUDED (``open_type == EXTERNAL``). Those are
        book-keeping this class mints for something the OCC did TO us
        (``_record_option_settlement_order``), never an order that ORIGINATED a
        position — which is the only thing this lookup is for. Including them would
        break the very next activity on the same contract: a partial assignment writes
        a synthetic BUY-to-close, and the second OPASN would read that row's side as
        the position's, decide the leg is LONG and refuse itself as "OPASN on non-short
        option". EXTERNAL is minted nowhere else in the platform.
        """
        from ...core.types import AssetClass
        with get_db() as session:
            stmt = (
                select(TradingOrder)
                .where(TradingOrder.account_id == self.id)
                .where(TradingOrder.asset_class == AssetClass.OPTION)
                .where(TradingOrder.contract_symbol == occ)
                # NULL-safe: a legacy row with no ``open_type`` is not a synthetic
                # settlement row, and a bare ``!=`` would drop it (SQL NULL compares to
                # nothing).
                .where(or_(TradingOrder.open_type.is_(None),
                           TradingOrder.open_type != OrderOpenType.EXTERNAL))
                .order_by(TradingOrder.id.desc())
            )
            return session.exec(stmt).first()

    def reconcile_option_assignments(self, activities: List[dict]) -> List[dict]:
        """Idempotently reconcile broker option lifecycle activities against the
        local Transaction ledger.

        For each activity dict (keys: id, activity_type, symbol [OCC], qty,
        price, ...):

        - IDEMPOTENCY: skip if an ``OptionActivity`` row already exists for
          (account_id, activity_id). Each handled activity records exactly one
          ``OptionActivity`` audit row, so re-running the same batch is a no-op.
        - The originating option ``TradingOrder`` (asset_class OPTION, matching
          contract_symbol on this account) provides attribution to the expert
          via its transaction's ``expert_id``.

        Handled activity types (documented semantics):
        - OPASN on a SHORT PUT  (order side SELL, right PUT): cash-secured put
          assigned -> open an equity LONG Transaction (qty = 100 * contracts,
          open_price = strike, expert-attributed, meta_data.origin=
          "csp_assignment") AND its filled equity entry TradingOrder (see
          ``_record_assignment_equity_order`` — without that row the shares are
          invisible to covered-call sizing and to every exit condition); close
          the short-put option Transaction (close_reason="assigned").
        - OPASN on a SHORT CALL (order side SELL, right CALL): shares called away
          -> record the closing equity SELL order and close the expert's OPENED
          equity long for the underlying (close_reason="called_away",
          close_price=strike), preferring an assignment-origin lot (see
          ``_find_open_equity_long``); close the short-call option Transaction
          (close_reason="assigned"). Shares the held long(s) cannot absorb (no long: a
          NAKED call; too few: a butterfly's second short) are booked as a SHORT equity lot
          (origin "call_assignment") held or liquidated by the SAME policy as a CSP's stock;
          result prefix "called_away_no_long" when there was no long at all.
        - OPEXP (expiry): close the option Transaction (close_reason="expired_otm",
          close_price=0.0).

        Every option ``close_reason`` above is an ``OptionCloseReason`` value -- the SAME
        vocabulary the backtest's expiry settlement writes (BT/live option parity, plan Part
        C3) -- and each settled leg's synthetic closing order carries it as the ``trigger`` of
        its ``exit_record`` (``_record_option_settlement_order``).
        - OPEXC (exercise of a LONG): settle the option leg (close_reason="exercised") AND
          book the shares it delivered (origin "option_exercise", at the strike): a long
          CALL delivers +100/contract, a long PUT delivers 100/contract AWAY -- taken off the
          expert's held long when there is one (like a called-away), else booked as a SHORT
          lot. Exercise stock is ALWAYS flagged for liquidation: the backtest never
          exercises a long (it cash-settles an ITM long at intrinsic), so there is no hold
          policy to honour.
        - Anything else (e.g. OPCSH) or any malformed/unmappable activity:
          recorded with result "unhandled: ..." and skipped (never crashes the
          batch).

        NETTING. One structure's deliveries cancel out: a fully-ITM vertical's exercise
        (+100) and assignment (-100) must leave NO stock and trade nothing. The batch is
        therefore processed in a fixed order (``_order_option_activities``: expiries, then
        deliveries that ADD shares, then deliveries that REMOVE them), a removal takes
        shares off the SAME structure's lot first (``_open_equity_lots``), and an exercise
        covers a short lot of its own structure that an earlier batch booked. A lot that is
        to be liquidated while its structure still has a leg of the same expiry unsettled
        waits for it (``LIQUIDATION_AWAITING_LEGS``), so a structure reported across two
        refreshes nets the same way. The liquidation itself runs AFTER the whole batch, in
        ``process_pending_assignment_liquidations`` (TradeManager calls it after this).

        Returns a list of per-activity result dicts.
        """
        from ...core.models import OptionActivity
        from ...core.types import AssetClass, OptionRight, OrderDirection, TransactionStatus

        results: List[dict] = []

        for activity in self._order_option_activities(activities):
            activity_id = activity.get("id")
            activity_type = activity.get("activity_type")
            symbol = activity.get("symbol")

            # Skip activities without an id - we cannot dedup them safely.
            if not activity_id:
                logger.warning(
                    f"[Account {self.id}] Option activity missing id; skipping: {activity}")
                results.append({"activity_id": None, "result": "skipped_no_id"})
                continue

            try:
                qty = float(activity.get("qty")) if activity.get("qty") is not None else None
            except (TypeError, ValueError):
                qty = None
            try:
                price = float(activity.get("price")) if activity.get("price") is not None else None
            except (TypeError, ValueError):
                price = None

            # IDEMPOTENCY: skip if already processed for this account.
            #
            # "PROCESSED" MEANS AN EFFECT WAS APPLIED, NOT "WE HAVE SEEN THIS ID".
            # An ``unhandled: ...`` row is written by a handler that REFUSED before
            # touching the ledger (missing qty, unparseable OCC symbol, no handler for
            # the type). Treating it as done made it a tombstone: the activity could
            # never be reconciled, however much better the next pass's information.
            # Those rows are retried, and the retry UPDATES the row rather than
            # inserting a second one under the same (account_id, activity_id) key.
            #
            # ``unhandled: exception:`` is deliberately NOT retried. That prefix is
            # written by this loop's own `except` after an arbitrary crash inside
            # _apply_option_activity, so the ledger may be HALF-applied (e.g. the
            # equity Transaction inserted and its entry order not). Replaying it would
            # double the position — a worse failure than the stuck row.
            retry_row_id = None
            try:
                with get_db() as session:
                    existing = session.exec(
                        select(OptionActivity)
                        .where(OptionActivity.account_id == self.id)
                        .where(OptionActivity.activity_id == str(activity_id))
                    ).first()
                    existing_id = existing.id if existing is not None else None
                    existing_result = str(existing.result or "") if existing is not None else ""
                if existing is not None:
                    retryable = (existing_result.startswith("unhandled:")
                                 and not existing_result.startswith("unhandled: exception:"))
                    if not retryable:
                        logger.debug(
                            f"[Account {self.id}] Option activity {activity_id} already "
                            f"processed; skipping (idempotent).")
                        results.append({"activity_id": activity_id, "result": "already_processed"})
                        continue
                    logger.info(
                        f"[Account {self.id}] Option activity {activity_id} was previously "
                        f"recorded as {existing_result!r} — no ledger effect was applied, "
                        f"so retrying it on this pass.")
                    retry_row_id = existing_id
            except Exception as e:
                logger.error(
                    f"[Account {self.id}] Idempotency check failed for {activity_id}: {e}",
                    exc_info=True)
                # Fail closed: do not apply effects we can't dedup.
                results.append({"activity_id": activity_id, "result": f"unhandled: idempotency_check_failed: {e}"})
                continue

            result_str = "unhandled: unknown"
            try:
                result_str = self._apply_option_activity(
                    activity_id=str(activity_id),
                    activity_type=activity_type,
                    symbol=symbol,
                    qty=qty,
                    price=price,
                )
            except Exception as e:
                # Never crash the batch on a single bad activity.
                logger.error(
                    f"[Account {self.id}] Failed to reconcile option activity "
                    f"{activity_id} ({activity_type} {symbol}): {e}", exc_info=True)
                result_str = f"unhandled: exception: {e}"

            # Always record an audit/idempotency row, even for unhandled ones.
            # On a retry, UPDATE the row that made this activity retryable — inserting a
            # second row under the same (account_id, activity_id) would break the
            # idempotency key itself: the next pass's ``.first()`` could pick the stale
            # "unhandled:" one and replay an effect that has already been applied.
            try:
                if retry_row_id is not None:
                    row = get_instance(OptionActivity, retry_row_id)
                if retry_row_id is not None and row is not None:
                    row.activity_type = str(activity_type) if activity_type is not None else ""
                    row.symbol = symbol
                    row.qty = qty
                    row.price = price
                    row.result = result_str
                    row.processed_at = datetime.now(timezone.utc)
                    update_instance(row)
                else:
                    add_instance(OptionActivity(
                        account_id=self.id,
                        activity_id=str(activity_id),
                        activity_type=str(activity_type) if activity_type is not None else "",
                        symbol=symbol,
                        qty=qty,
                        price=price,
                        result=result_str,
                    ))
            except Exception as e:
                logger.error(
                    f"[Account {self.id}] Failed to persist OptionActivity audit row "
                    f"for {activity_id}: {e}", exc_info=True)

            results.append({"activity_id": activity_id, "result": result_str})

        return results

    def _apply_option_activity(self, activity_id: str, activity_type, symbol,
                               qty, price) -> str:
        """Apply the effect of a single (not-yet-processed) option activity to
        the Transaction ledger. Returns a result string. Raises on truly
        unexpected errors (caught by the caller). Returns an "unhandled: ..."
        string for expected-but-unmappable inputs (malformed symbol, etc.)."""
        from ...core.types import (AssetClass, OptionCloseReason, OptionRight, OrderDirection,
                                   TransactionStatus, TXN_ORIGIN_CSP_ASSIGNMENT)

        # NOT ``qty if qty is not None else 0.0``. A missing quantity is not an
        # assignment of nothing — see the OPASN guard below, which refuses BEFORE any
        # ledger write. Leaving it None here means any future branch that reads it
        # without checking raises (caught by the caller) instead of silently ledgering
        # a zero.
        contracts = qty

        # Parse OCC symbol; malformed -> unhandled (no crash).
        if not symbol:
            return "unhandled: missing symbol"
        try:
            underlying, expiry, right, strike = self._parse_occ_symbol(symbol)
        except Exception as e:
            return f"unhandled: bad OCC symbol {symbol!r}: {e}"

        # Locate the originating option order + its transaction (attribution).
        opt_order = self._find_option_order_for_contract(symbol)
        opt_txn = None
        expert_id = None
        order_side = None
        if opt_order is not None:
            order_side = opt_order.side
            if opt_order.transaction_id is not None:
                opt_txn = get_instance(Transaction, opt_order.transaction_id)
                if opt_txn is not None:
                    expert_id = opt_txn.expert_id

        atype = str(activity_type).upper() if activity_type is not None else ""

        # ASSIGNMENT IS SIZED AS 100 * contracts, SO REFUSE AN UNKNOWN SIZE HERE —
        # BEFORE ANY LEDGER WRITE. With ``contracts`` coerced to 0.0 this used to open a
        # PERMANENT 0-share equity Transaction (and close the short option against it),
        # then the (account_id, activity_id) audit row stopped any later pass from ever
        # correcting it. Only OPASN reads the quantity; OPEXP/OPEXC do not, and must
        # still be able to close their option leg without one.
        if atype == "OPASN" and contracts is None:
            logger.error(
                f"[Account {self.id}] Option assignment {activity_id} on {symbol} reports "
                f"NO quantity. Refusing to ledger it — 100 x an unknown number of "
                f"contracts is not zero shares. It will be retried on a later pass.")
            return "unhandled: missing qty"

        # --- OPASN: assignment ---
        if atype == "OPASN":
            # Short option assigned. Determine PUT vs CALL from the contract.
            is_short = (order_side == OrderDirection.SELL)
            if right == OptionRight.PUT and is_short:
                # Cash-secured put assigned -> we BUY 100*contracts shares @ strike.
                share_qty = 100.0 * contracts
                # The delivered stock INHERITS the put's style-member tag (stage-2 E2), read
                # BEFORE any ledger write, so a corrupt stored tag refuses the whole activity
                # as a RETRYABLE ``unhandled:`` result (applied on a later pass once the row is
                # repaired). Same fact, same shared stamp as the backtest's assignment
                # (BacktestAccount._open_assigned_stock_transaction). Untagged -> no data.
                stock_entry_data, refusal = self._member_tag_entry_data(opt_txn, "assigned put")
                if refusal is not None:
                    return refusal
                # WHO KEEPS THE STOCK: the SHARED decision the backtest account makes
                # (assignment_hold), from the owning instance's settings and this put's entry tag.
                # Not held -> the lot is flagged for liquidation IN THE SAME INSERT (a crash can
                # never leave an unflagged lot), and sweep_pending_liquidations sells it.
                hold, hold_note = self._assigned_stock_disposition(
                    opt_txn, expert_id, underlying, symbol, share_qty)
                now = datetime.now(timezone.utc)
                txn_meta = {"origin": TXN_ORIGIN_CSP_ASSIGNMENT,
                            "activity_id": activity_id, "contract": symbol,
                            # Lets a long put of the SAME structure (a put spread) exercised
                            # later in the batch take its shares off THIS lot first.
                            _SOURCE_OPTION_TXN_KEY: getattr(opt_txn, "id", None)}
                equity_txn = Transaction(
                    symbol=underlying,
                    quantity=share_qty,
                    side=OrderDirection.BUY,
                    open_price=strike,
                    status=TransactionStatus.OPENED,
                    open_date=now,
                    expert_id=expert_id,
                    close_reason=None,
                    # Not held -> flagged in the SAME insert. PENDING for a single-leg put; a
                    # put SPREAD whose long put has not been reported yet WAITS for it, since
                    # that exercise takes these very shares away (_liquidation_meta).
                    meta_data=(txn_meta if hold else self._liquidation_meta(
                        txn_meta, opt_txn, expiry, excluding=symbol)),
                )
                equity_txn_id = add_instance(equity_txn)
                # The assignment's ENTRY order row. Without it the shares exist only as a
                # Transaction and are invisible to every order-driven consumer (see
                # _record_assignment_equity_order) -- the wheel's covered-call leg then
                # reports "shares=0.0" forever.
                self._record_assignment_equity_order(
                    transaction_id=equity_txn_id, symbol=underlying,
                    side=OrderDirection.BUY, shares=share_qty, price=strike,
                    contract=symbol, activity_id=activity_id, created_at=now,
                    origin=TXN_ORIGIN_CSP_ASSIGNMENT, data=stock_entry_data)
                leg_note = self._settle_option_leg(
                    opt_txn, contract=symbol, contracts=contracts,
                    close_reason=OptionCloseReason.ASSIGNED.value, activity_id=activity_id,
                    underlying=underlying, right=right, strike=strike, expiry=expiry,
                    closed_note="closed short put txn",
                    open_note="settled the short put LEG; structure still OPEN")
                return (f"csp_assignment: opened equity long {underlying} "
                        f"{share_qty}@{strike}; {leg_note}; {hold_note}")

            if right == OptionRight.CALL and is_short:
                # Short call assigned -> 100 x contracts shares leave. They come off the held
                # equity long(s) first -- the SAME structure's exercise lot before anything
                # else, then wheel stock, then the newest lot -- each SPLIT when bigger than
                # what is taken (see _settle_called_away), never erased. Whatever no long
                # absorbs is SHORT stock at the broker (a naked call, a butterfly's second
                # short) and is booked as a short lot under the CSP's hold policy.
                shares = 100.0 * abs(float(contracts))
                lots = self._open_equity_lots(underlying, expert_id, side=OrderDirection.BUY,
                                              source_option_transaction_id=getattr(
                                                  opt_txn, "id", None))
                # Every read that can refuse happens HERE, before the option leg or any lot
                # is touched, so a corrupt stored tag is a retryable refusal rather than a
                # half-applied split.
                plan, residual, refusal = self._plan_share_offsets(lots, shares,
                                                                   "called-away lot")
                if refusal is not None:
                    return refusal
                residual_entry_data, hold, hold_note = None, True, ""
                if residual > self._SHARE_EPS:
                    residual_entry_data, refusal = self._member_tag_entry_data(
                        opt_txn, "assigned call")
                    if refusal is not None:
                        return refusal
                    hold, hold_note = self._assigned_stock_disposition(
                        opt_txn, expert_id, underlying, symbol, residual,
                        side=OrderDirection.SELL)
                leg_note = self._settle_option_leg(
                    opt_txn, contract=symbol, contracts=contracts,
                    close_reason=OptionCloseReason.ASSIGNED.value, activity_id=activity_id,
                    underlying=underlying, right=right, strike=strike, expiry=expiry,
                    closed_note="closed short call txn",
                    open_note="settled the short call LEG; structure still OPEN")
                notes = [self._settle_called_away(
                    held=lot, underlying=underlying, contracts=take / 100.0,
                    strike=strike, contract=symbol, activity_id=activity_id,
                    leg_note=leg_note, remainder_entry_data=entry_data)
                    for lot, take, entry_data in plan]
                if residual <= self._SHARE_EPS:
                    return notes[0] if len(notes) == 1 else "; ".join(notes)
                logger.warning(
                    f"[Account {self.id}] Short CALL {symbol} assigned: {residual:g} of the "
                    f"{shares:g} delivered shares had no OPENED equity long of expert "
                    f"{expert_id} to come off -- booking SHORT {residual:g} {underlying} @ "
                    f"{strike} ({hold_note}).")
                short_id = self._book_delivered_lot(
                    opt_txn=opt_txn, expert_id=expert_id, underlying=underlying,
                    side=OrderDirection.SELL, shares=residual, strike=strike, contract=symbol,
                    activity_id=activity_id, expiry=expiry, origin=TXN_ORIGIN_CALL_ASSIGNMENT,
                    liquidate=not hold, entry_data=residual_entry_data)
                prefix = "called_away_no_long" if not plan else "; ".join(notes)
                return (f"{prefix}: booked SHORT {underlying} {residual:g}@{strike} as "
                        f"transaction {short_id}; {leg_note}; {hold_note}")

            # Long option assigned is not a normal flow; record + log.
            logger.warning(
                f"[Account {self.id}] OPASN on non-short option {symbol} "
                f"(order_side={order_side}, right={right}); recording without ledger change.")
            return f"unhandled: OPASN on non-short option (side={order_side}, right={right})"

        # --- OPEXP: expiry ---
        if atype == "OPEXP":
            if opt_txn is not None:
                return "expired: " + self._settle_option_leg(
                    opt_txn, contract=symbol, contracts=contracts,
                    close_reason=OptionCloseReason.EXPIRED_OTM.value, close_price=0.0,
                    activity_id=activity_id,
                    underlying=underlying, right=right, strike=strike, expiry=expiry,
                    closed_note="closed option txn",
                    open_note="settled the expiring LEG; structure still OPEN")
            return "unhandled: expiry with no matching option txn"

        # --- OPEXC: exercise ---
        if atype == "OPEXC":
            if opt_txn is None:
                logger.error(
                    f"[Account {self.id}] Option EXERCISE {activity_id} of {symbol}: no "
                    f"option transaction on this account holds that contract, so the "
                    f"{underlying} shares it delivered cannot be attributed or booked -- they "
                    f"are UNMANAGED at the broker until the option ledger is repaired (the "
                    f"activity is retried every refresh).")
                return "unhandled: exercise with no matching option txn"
            return self._apply_exercise(
                opt_txn=opt_txn, expert_id=expert_id, activity_id=activity_id, symbol=symbol,
                contracts=contracts, underlying=underlying, right=right, strike=strike,
                expiry=expiry)

        # --- OPCSH / anything else: no specific handler ---
        return f"unhandled: no handler for activity_type {atype!r}"

    def _apply_exercise(self, *, opt_txn, expert_id, activity_id: str, symbol: str, contracts,
                        underlying: str, right, strike, expiry) -> str:
        """OPEXC: settle the exercised LONG leg and book the shares it delivered.

        THE GAP THIS CLOSES. Exercise used to settle only the option leg ("equity leg not
        reconciled"): the shares Alpaca delivered were never booked and never sold (200 GILD
        from a 2026-11-20 call exercise sat at the broker, unmanaged, for a month). The
        backtest never exercises a long -- an ITM long is cash-settled at intrinsic -- so the
        live twin of "no shares" is: book them and ALWAYS liquidate them at the next open.
        There is no hold policy here (contrast the assignment branches).

        SIZE. OPEXC carries no reliable quantity, so the shares are 100 x the contracts the
        leg actually settles: the broker's count when given, capped at the open leg (the same
        cap ``_settle_option_leg`` applies), the whole open leg otherwise.

        DIRECTION. A long CALL delivers +shares: they first cover a SHORT lot of the SAME
        structure booked by an earlier batch (its short call was assigned before this
        exercise was reported), the rest becomes a BUY lot. A long PUT delivers shares AWAY:
        they come off the expert's held long(s) exactly like a called-away (same structure,
        wheel stock, newest), the rest becomes a SHORT lot. Every refusable read happens
        before the first write.
        """
        from ba2_common.core.utils import OPTION_CONTRACT_EPS, option_contract_net
        from ...core.types import OptionCloseReason, OptionRight

        with get_db() as session:
            orders = session.exec(
                select(TradingOrder).where(TradingOrder.transaction_id == opt_txn.id)).all()
        open_qty = option_contract_net(orders).get(symbol, 0.0)
        settle = dict(contract=symbol, contracts=contracts,
                      close_reason=OptionCloseReason.EXERCISED.value, activity_id=activity_id,
                      underlying=underlying, right=right, strike=strike, expiry=expiry)
        # A REPORTED zero is not "no shares were delivered" -- an exercise of 0 contracts does
        # not exist. Refused BEFORE any write as a RETRYABLE ``unhandled:`` result (the OPASN
        # missing-qty rule), never marked processed with a zero settlement. An ABSENT quantity
        # is different and stays the documented reading: OPEXC carries none, so the whole
        # open leg was exercised.
        if contracts is not None and abs(float(contracts)) <= OPTION_CONTRACT_EPS:
            logger.error(
                f"[Account {self.id}] Option EXERCISE {activity_id} of {symbol} reports "
                f"{contracts!r} contracts. Refusing to ledger it -- an exercise of zero is not a "
                f"settlement. It will be retried on a later pass.")
            return "unhandled: exercise reports zero contracts"
        if open_qty <= OPTION_CONTRACT_EPS:
            # Nothing LONG on this leg in the ledger: an exercise of a short (impossible) or of
            # a leg already recorded flat. Settle the leg as before; book no shares, loudly --
            # the delivered stock is UNMANAGED at the broker, so it goes to the UI too.
            shares_hint = (100.0 * abs(float(contracts)) if contracts is not None else None)
            msg = (f"[Account {self.id}] Option EXERCISE {activity_id} of {symbol}: transaction "
                   f"{opt_txn.id} holds {open_qty:g} contracts of it (not a long), so NO "
                   f"delivered {underlying} shares are booked"
                   + (f" ({shares_hint:g} reported)" if shares_hint is not None else "")
                   + " -- they are UNMANAGED at the broker; check the position by hand.")
            logger.error(msg)
            self._record_failure_activity(
                msg, {"contract": symbol, "underlying": underlying, "shares": shares_hint,
                      "option_transaction_id": opt_txn.id, "activity_id": activity_id},
                expert_id)
            return "exercised: " + self._settle_option_leg(
                opt_txn, **settle, closed_note="closed option txn (no long leg: no shares booked)",
                open_note="settled the exercised LEG; structure still OPEN (no shares booked)")
        n = (min(abs(float(contracts)), open_qty) if contracts is not None else open_qty)
        shares = 100.0 * n
        tx_id = opt_txn.id
        entry_data, refusal = self._member_tag_entry_data(opt_txn, "exercised option")
        if refusal is not None:
            return refusal

        if right == OptionRight.CALL:
            lots = [l for l in self._open_equity_lots(
                underlying, expert_id, side=OrderDirection.SELL,
                source_option_transaction_id=tx_id) if self._lot_source(l) == tx_id]
            close_reason, residual_side = "covered_by_exercise", OrderDirection.BUY
        else:
            lots = self._open_equity_lots(underlying, expert_id, side=OrderDirection.BUY,
                                          source_option_transaction_id=tx_id)
            close_reason, residual_side = "put_exercised", OrderDirection.SELL
        plan, residual, refusal = self._plan_share_offsets(lots, shares, "exercise-offset lot")
        if refusal is not None:
            return refusal

        leg_note = self._settle_option_leg(
            opt_txn, **settle, closed_note="closed option txn",
            open_note="settled the exercised LEG; structure still OPEN")
        notes = [self._settle_called_away(
            held=lot, underlying=underlying, contracts=take / 100.0, strike=strike,
            contract=symbol, activity_id=activity_id, leg_note=leg_note,
            remainder_entry_data=lot_data, close_reason=close_reason)
            for lot, take, lot_data in plan]
        if residual <= self._SHARE_EPS:
            return "exercised: " + "; ".join(notes)
        lot_id = self._book_delivered_lot(
            opt_txn=opt_txn, expert_id=expert_id, underlying=underlying, side=residual_side,
            shares=residual, strike=strike, contract=symbol, activity_id=activity_id,
            expiry=expiry, origin=TXN_ORIGIN_OPTION_EXERCISE, liquidate=True,
            entry_data=entry_data)
        verb = "BUY" if residual_side == OrderDirection.BUY else "SHORT"
        logger.warning(
            f"[Account {self.id}] Option EXERCISE of {symbol} (option txn {tx_id}, expert "
            f"{expert_id}) delivered {residual:g} {underlying} -> booked {verb} lot {lot_id} @ "
            f"{strike}, flagged for liquidation (the backtest never exercises a long).")
        return "; ".join(
            [f"exercised: booked {verb} {underlying} {residual:g}@{strike} as transaction "
             f"{lot_id} (LIQUIDATE)", leg_note] + notes)

    def _order_option_activities(self, activities: List[dict]) -> List[dict]:
        """The batch in the order that makes one structure's deliveries net (stable sort).

        Expiries first (they deliver nothing and settle the sibling legs a waiting lot looks
        at), then deliveries that ADD shares (long call exercised, short put assigned), then
        deliveries that TAKE shares (short call assigned, long put exercised) -- so a fully-ITM
        vertical's assignment finds the exercise lot it cancels. Anything unparseable keeps its
        place after them; the per-activity handlers report it.
        """
        from ...core.types import OptionRight

        def rank(activity) -> int:
            atype = str(activity.get("activity_type") or "").upper()
            if atype == "OPEXP":
                return 0
            try:
                right = self._parse_occ_symbol(activity.get("symbol") or "")[2]
            except (ValueError, TypeError, IndexError):
                return 3
            if (atype, right) in (("OPEXC", OptionRight.CALL), ("OPASN", OptionRight.PUT)):
                return 1
            if (atype, right) in (("OPASN", OptionRight.CALL), ("OPEXC", OptionRight.PUT)):
                return 2
            return 3
        return sorted(activities, key=rank)

    @staticmethod
    def _lot_source(txn) -> "Optional[int]":
        meta = txn.meta_data if isinstance(txn.meta_data, dict) else {}
        return meta.get(_SOURCE_OPTION_TXN_KEY)

    def _plan_share_offsets(self, lots, shares: float, what: str) -> "tuple":
        """``(plan, residual, refusal)``: which ``lots`` (in order) absorb ``shares``.

        ``plan`` = ``[(lot, shares taken, remainder entry data)]``; ``residual`` = what no lot
        absorbs. A lot only partly taken is SPLIT, so its member tag is read HERE (before any
        write) -- a corrupt tag refuses the whole activity retryably (``_member_tag_entry_data``).
        A lot recorded with no size is already broken: it absorbs the rest whole and
        ``_settle_called_away`` reports it (the pre-existing behaviour).
        """
        eps = self._SHARE_EPS
        plan, remaining = [], float(shares)
        for lot in lots:
            if remaining <= eps:
                break
            # A lot with NO recorded size (None, or zero) is broken, not empty: it absorbs
            # the rest whole and _settle_called_away names it.
            broken = lot.quantity is None or abs(float(lot.quantity)) <= eps
            take = remaining if broken else min(abs(float(lot.quantity)), remaining)
            entry_data = None
            if not broken and abs(float(lot.quantity)) - take > eps:
                entry_data, refusal = self._member_tag_entry_data(lot, what)
                if refusal is not None:
                    return [], 0.0, refusal
            plan.append((lot, take, entry_data))
            remaining -= take
        return plan, (remaining if remaining > eps else 0.0), None

    def _book_delivered_lot(self, *, opt_txn, expert_id, underlying: str, side, shares: float,
                            strike, contract: str, activity_id: str, expiry, origin: str,
                            liquidate: bool, entry_data) -> int:
        """Book the equity lot an exercise/assignment delivered: an OPENED Transaction at the
        STRIKE plus its filled EXTERNAL entry order (``_record_assignment_equity_order`` -- share
        counts are read off order rows). A lot to be liquidated is flagged IN THE SAME INSERT
        (``_liquidation_meta``), so a crash can never leave an unflagged one."""
        from ...core.types import AssetClass, TransactionStatus
        now = datetime.now(timezone.utc)
        meta = {"origin": origin, "activity_id": activity_id, "contract": contract,
                _SOURCE_OPTION_TXN_KEY: getattr(opt_txn, "id", None)}
        if liquidate:
            meta = self._liquidation_meta(meta, opt_txn, expiry)
        lot_id = add_instance(Transaction(
            symbol=underlying, quantity=shares, side=side, open_price=strike,
            status=TransactionStatus.OPENED, open_date=now, expert_id=expert_id,
            asset_class=AssetClass.EQUITY, close_reason=None, meta_data=meta))
        event = "exercise" if origin == TXN_ORIGIN_OPTION_EXERCISE else "assignment"
        self._record_assignment_equity_order(
            transaction_id=lot_id, symbol=underlying, side=side, shares=shares, price=strike,
            contract=contract, activity_id=activity_id, created_at=now, origin=origin,
            is_exit=False, data=entry_data,
            comment=(f"{origin}: option {event} of {contract} at strike {strike} (broker "
                     f"activity {activity_id}) — synthetic fill, no broker order exists"))
        return lot_id

    def _liquidation_meta(self, meta: dict, opt_txn, expiry, excluding=None) -> dict:
        """``meta`` flagged for liquidation: ``PENDING_META`` (the next sweep trades it), or
        ``LIQUIDATION_AWAITING_LEGS`` while the structure still has a same-expiry leg open --
        that leg's own exercise/assignment may yet net these shares away. ``excluding``: the
        contract being settled right now, when the caller books before settling its leg."""
        if opt_txn is not None and self._structure_has_open_legs_expiring(
                opt_txn, expiry, excluding=excluding):
            return {**meta, LIQUIDATION_META_KEY: LIQUIDATION_AWAITING_LEGS,
                    _AWAITING_EXPIRY_KEY: expiry.isoformat()}
        return pending_meta(meta)

    def _structure_has_open_legs_expiring(self, opt_txn, expiry, excluding=None) -> bool:
        """Does option transaction ``opt_txn`` still net open on any contract expiring ``expiry``?"""
        from ba2_common.core.utils import OPTION_CONTRACT_EPS, option_contract_net
        with get_db() as session:
            orders = session.exec(
                select(TradingOrder).where(TradingOrder.transaction_id == opt_txn.id)).all()
        for contract, net in option_contract_net(orders).items():
            if abs(net) <= OPTION_CONTRACT_EPS or contract == excluding:
                continue
            try:
                if self._parse_occ_symbol(contract)[1] == expiry:
                    return True
            except (ValueError, TypeError, IndexError):
                # An unreadable contract on the structure: assume it may still deliver.
                return True
        return False

    def _release_awaiting_liquidations(self) -> None:
        """Promote this account's ``LIQUIDATION_AWAITING_LEGS`` lots to ``PENDING_META`` once
        their structure has no same-expiry leg left open (or after ``_AWAITING_LEGS_MAX_DAYS``,
        with an ERROR: a sibling the ledger never settles must not strand the stock)."""
        from datetime import date as _date
        from ...core.types import TransactionStatus
        for lot in self._owned_equity_lots_flagged(LIQUIDATION_AWAITING_LEGS, side=None):
            meta = dict(lot.meta_data)
            src = meta.get(_SOURCE_OPTION_TXN_KEY)
            try:
                expiry = _date.fromisoformat(str(meta.get(_AWAITING_EXPIRY_KEY)))
                opt = get_instance(Transaction, src) if src is not None else None
            except (ValueError, TypeError, InstanceNotFound) as e:
                logger.error(f"[Account {self.id}] lot {lot.id} awaiting its structure's legs "
                             f"has unreadable source/expiry ({e}); releasing it to the sweep.")
                expiry, opt = None, None
            waiting = (opt is not None and expiry is not None
                       and opt.status != TransactionStatus.CLOSED
                       and self._structure_has_open_legs_expiring(opt, expiry))
            opened = lot.open_date
            if opened is not None and opened.tzinfo is None:
                opened = opened.replace(tzinfo=timezone.utc)
            age_days = ((datetime.now(timezone.utc) - opened).total_seconds() / 86400.0
                        if opened is not None else float("inf"))
            if waiting and age_days < _AWAITING_LEGS_MAX_DAYS:
                logger.warning(
                    f"[Account {self.id}] {lot.symbol} lot {lot.id} ({lot.quantity:g}, "
                    f"{lot.side.value}) is NOT liquidated yet: option transaction {src} still "
                    f"has a leg expiring {expiry} unsettled, whose exercise/assignment may net it.")
                continue
            if waiting:
                logger.error(
                    f"[Account {self.id}] {lot.symbol} lot {lot.id} waited {age_days:.1f} days "
                    f"for option transaction {src}'s legs expiring {expiry} to settle; they "
                    f"never did in the ledger -- releasing it to the liquidation sweep anyway.")
            meta.pop(_AWAITING_EXPIRY_KEY, None)
            lot.meta_data = pending_meta(meta)
            update_instance(lot)

    def _owned_equity_lots_flagged(self, flag: str, side) -> List[Transaction]:
        """This account's OPENED/CLOSING equity lots with ``meta_data[LIQUIDATION_META_KEY] ==
        flag`` (``side`` None: both sides). Ownership is read off the lots' order rows, as the
        shared sweep does (``Transaction`` has no account column)."""
        from ...core.types import AssetClass, TransactionStatus
        with get_db() as session:
            stmt = (select(Transaction)
                    .where(Transaction.asset_class == AssetClass.EQUITY)
                    .where(Transaction.status.in_([TransactionStatus.OPENED,
                                                   TransactionStatus.CLOSING])))
            if side is not None:
                stmt = stmt.where(Transaction.side == side)
            rows = [t for t in session.exec(stmt).all()
                    if isinstance(t.meta_data, dict)
                    and t.meta_data.get(LIQUIDATION_META_KEY) == flag]
            owned = []
            for t in rows:
                acct = session.exec(select(TradingOrder.account_id)
                                    .where(TradingOrder.transaction_id == t.id)).first()
                if acct == self.id:
                    owned.append(t)
            return owned

    def _sweep_pending_short_liquidations(self) -> List[dict]:
        """Buy back the SHORT lots flagged ``PENDING_META`` (a naked call's assignment, a long
        put's exercise, a butterfly residual) -- the short-side twin of the shared
        ``sweep_pending_liquidations``, which only sells long lots. Same contract:
        ``close_transaction`` (one MARKET BUY for the open quantity; Alpaca queues it for the
        next open outside the session); a failure is an ERROR + FAILURE activity and the lot
        stays pending for the next sweep. Never raises."""
        from ...core.types import ActivityLogSeverity, ActivityLogType
        results: List[dict] = []
        try:
            pending = self._owned_equity_lots_flagged(PENDING_META, side=OrderDirection.SELL)
        except Exception as e:
            logger.error(f"[Account {self.id}] short-lot liquidation sweep could not list its "
                         f"pending lots: {e}", exc_info=True)
            return results
        for txn in pending:
            try:
                res = self.close_transaction(txn.id)
            except Exception as e:
                res = {"success": False, "message": f"exception: {e}", "close_order_id": None}
                logger.error(f"[Account {self.id}] buy-to-cover of short lot {txn.id} "
                             f"({txn.symbol} x {txn.quantity}) raised: {e}", exc_info=True)
            results.append({"transaction_id": txn.id, **res})
            if res["success"]:
                if res["close_order_id"] is not None:
                    from ...core.utils import log_close_order_activity
                    logger.warning(
                        f"[Account {self.id}] assignment_liquidation: submitted market BUY of "
                        f"{txn.quantity:g} x {txn.symbol} to cover short lot {txn.id} (close "
                        f"order {res['close_order_id']}); fills at the next open if the market "
                        f"is closed.")
                    log_close_order_activity(
                        transaction=txn, account_id=self.id, success=True,
                        close_order_id=res["close_order_id"], quantity=float(txn.quantity),
                        side=OrderDirection.BUY)
                continue
            msg = (f"[Account {self.id}] assignment_liquidation buy-to-cover of "
                   f"{txn.quantity:g} x {txn.symbol} (short lot {txn.id}, expert "
                   f"{txn.expert_id}) FAILED: {res['message']} -- the account is still SHORT "
                   f"at the broker; retried on the next refresh.")
            logger.error(msg)
            try:
                from ...core.db import log_activity
                log_activity(severity=ActivityLogSeverity.FAILURE,
                             activity_type=ActivityLogType.TRANSACTION_CLOSED, description=msg,
                             data={"transaction_id": txn.id, "symbol": txn.symbol,
                                   "error": res["message"], "assignment_liquidation": True},
                             source_account_id=self.id, source_expert_id=txn.expert_id)
            except Exception as e:
                logger.error(f"[Account {self.id}] could not record the short-lot liquidation "
                             f"failure activity: {e}")
        return results

    def _assigned_stock_disposition(self, opt_txn, expert_id, underlying: str, contract: str,
                                    share_qty: float, side=None) -> "tuple[bool, str]":
        """``(hold, note)`` for the stock an assignment delivers (``side``: the delivered lot's
        side; None/BUY = a short put's long stock, SELL = a short call's SHORT stock).

        The SAME decision the backtest makes (``assignment_hold``): policy from the owning
        expert instance's ``hold_assigned_stock`` / ``hold_assigned_stock_tags`` settings, keyed
        on the assigned position's entry tag. A policy that cannot be read or applied (no stored
        setting, no owning instance, untagged position under a member-scoped policy, malformed
        tags) is NEVER guessed: the stock is HELD and the problem is logged as an ERROR plus a
        FAILURE activity naming the instance -- the shares are at the broker either way, and an
        unintended sale is the irreversible mistake. Never raises.

        A HELD SHORT lot (``side == SELL`` under a hold policy) is honoured -- it is the policy --
        but it is an ERROR plus a FAILURE activity, not a warning: a short stock position with
        no cover has unbounded risk, and nothing in the platform manages it.
        """
        from ...core.utils import get_expert_instance_from_id
        is_short = side == OrderDirection.SELL
        from ba2_common.core.assignment_hold import LiveAssignedStockDecision
        where = (f"[Account {self.id}] assignment of {contract} (option txn "
                 f"{getattr(opt_txn, 'id', None)}, expert {expert_id}) delivering "
                 f"{share_qty:g} x {underlying}")
        try:
            settings = None
            if expert_id is not None:
                expert = get_expert_instance_from_id(expert_id)
                settings = expert.settings if expert is not None else None
            decision = decide_live_assigned_stock(
                settings, self._position_entry_tag(opt_txn), where=where)
        except Exception as e:
            decision = LiveAssignedStockDecision(
                True, f"{where}: could not evaluate the policy: {e}")
            logger.error(decision.problem, exc_info=True)
        if decision.problem is not None:
            msg = (f"{decision.problem} -- HOLDING the delivered stock (no sale was attempted). "
                   f"Set hold_assigned_stock / hold_assigned_stock_tags on the instance and "
                   f"liquidate by hand if it should not be held.")
            if is_short:
                msg += " The delivered stock is a SHORT position, no cover."
            logger.error(msg)
            self._record_failure_activity(
                msg, {"contract": contract, "underlying": underlying, "shares": share_qty,
                      "assigned_stock_policy": "unresolved"}, expert_id)
            return True, "assigned stock: HOLD (policy unresolved, see ERROR)"
        if decision.hold and is_short:
            msg = (f"{where}: holding a SHORT stock position, no cover (policy: hold). Nothing "
                   f"in the platform manages it -- buy {share_qty:g} {underlying} back by hand "
                   f"unless the short is intended.")
            logger.error(msg)
            self._record_failure_activity(
                msg, {"contract": contract, "underlying": underlying, "shares": share_qty,
                      "assigned_stock_policy": "hold_short"}, expert_id)
            return True, "assigned stock: HOLD SHORT (no cover, see ERROR)"
        if decision.hold:
            logger.warning(f"{where}: HOLDING the delivered stock (policy: hold).")
            return True, "assigned stock: HOLD"
        trade = "market BUY to cover" if is_short else "market SELL"
        logger.warning(f"{where}: policy is to LIQUIDATE -- a {trade} of exactly the "
                       f"delivered shares is queued for the next refresh sweep.")
        return False, "assigned stock: LIQUIDATE (queued)"

    def _record_failure_activity(self, description: str, data: dict, expert_id) -> None:
        """A FAILURE activity (visible in the UI) for a live-ledger problem; never raises."""
        try:
            from ...core.db import log_activity
            from ...core.types import ActivityLogSeverity, ActivityLogType
            log_activity(severity=ActivityLogSeverity.FAILURE,
                         activity_type=ActivityLogType.TRANSACTION_CREATED,
                         description=description, data=data,
                         source_account_id=self.id, source_expert_id=expert_id)
        except Exception as e:
            logger.error(f"[Account {self.id}] could not record the FAILURE activity "
                         f"({description[:120]}...): {e}")

    def process_pending_assignment_liquidations(self) -> List[dict]:
        """Sell the assignment-delivered lots flagged for liquidation (live twin of
        ``BacktestAccount.process_pending_assignment_liquidations``); see
        ``ba2_common.core.assignment_liquidation``. Called by ``TradeManager`` on every refresh,
        AFTER the option-activity batch is reconciled, so a structure whose deliveries net to
        zero has nothing left to sell.

        Three steps: release the lots that were waiting for their structure's same-expiry legs
        (``_release_awaiting_liquidations``), SELL the pending long lots (the shared sweep), then
        BUY BACK the pending short lots (``_sweep_pending_short_liquidations``; the shared sweep
        selects long lots only)."""
        try:
            self._release_awaiting_liquidations()
        except Exception as e:
            logger.error(f"[Account {self.id}] releasing lots awaiting their structure's legs "
                         f"failed: {e}", exc_info=True)
        results = list(sweep_pending_liquidations(self) or [])
        results.extend(self._sweep_pending_short_liquidations())
        return results

    def _settle_option_leg(self, opt_txn, *, contract: str, contracts, close_reason: str,
                           activity_id: str, underlying: str, right, strike, expiry,
                           closed_note: str, open_note: str, close_price=None) -> str:
        """Record ONE option leg's settlement, and close the transaction only when EVERY
        contract on it is accounted for. Returns ``closed_note`` or ``open_note``.

        OPT-S3, AND THIS IS ITS DOOR. Every one of the four settlement branches above
        used to call ``_close_txn(opt_txn, ...)`` directly, which sets
        ``Transaction.status = CLOSED`` on the row and persists it. On a MULTI-LEG
        structure the OCC settles ONE contract — the assigned put of a strangle, the
        expiring short call of a vertical — and the transaction that got closed was the
        whole structure's. The surviving legs, INCLUDING the protective long of a
        spread, then belong to a CLOSED transaction: ``OptionsAccountInterface``'s
        ledger accessors, the lifecycle pass and every exit rule reach an option
        position only through an OPENED transaction, so nothing could see, manage or
        close them again. Real money, no detection, no way back — the ledger and the
        broker simply disagreed from then on.

        Nothing here needs new linkage. The legs are already joined by
        ``parent_order_id`` (``OptionsAccountInterface.submit_option_order``) and share
        one ``transaction_id``, and the per-contract arithmetic that reads them is
        ``ba2_common.core.utils.option_contract_net`` — the SAME function
        ``refresh_transactions`` uses for the backtest half of this defect. One
        implementation, two doors: a second copy is how the two would come to disagree
        about one structure.

        TWO THINGS HAPPEN, IN THIS ORDER.

        1. THE SETTLED LEG IS RECORDED, as a synthetic FILLED closing OPTION order for
           that contract (see ``_record_option_settlement_order``). Without it the leg
           is still short in the ledger forever: the structure stays OPENED, the next
           pass sees an obligation the broker has already extinguished, and the cover
           arithmetic keeps charging shares to a call that no longer exists. It is the
           exact mirror of why an assignment's EQUITY rows must exist.
        2. THE TRANSACTION CLOSES ONLY IF NOTHING IS LEFT. The leg's settlement is
           applied to the per-contract net; if any contract on the transaction is still
           open — a sibling leg, or the unsettled remainder of a PARTIAL assignment —
           the transaction stays OPENED and only the leg is recorded.

        A SINGLE-LEG option is NOT stranded by this, and that is the case to keep
        checking: its one contract nets to zero the moment it settles, so the
        transaction closes exactly as it always did, with the same ``close_reason`` and
        the same ``close_price``.

        AN UNREADABLE LEDGER CLOSES, and the polarity is deliberate. If no executed
        contract row for this transaction nets open — nothing recorded, or the entry
        order not yet marked FILLED — there is no evidence of a surviving sibling, and
        the fail-safe answer is the pre-existing one. Holding the transaction OPEN on
        that would strand it permanently: the ``OptionActivity(account_id, activity_id)``
        audit row means this activity is already processed and never comes back.
        """
        from ba2_common.core.utils import (OPTION_CONTRACT_EPS,
                                           every_option_contract_is_flat,
                                           option_contract_net)
        if opt_txn is None:
            return closed_note

        with get_db() as session:
            orders = session.exec(
                select(TradingOrder).where(TradingOrder.transaction_id == opt_txn.id)
            ).all()
        contract_net = option_contract_net(orders)
        open_qty = contract_net.get(contract, 0.0)

        if abs(open_qty) > OPTION_CONTRACT_EPS:
            # The broker's count when it gave one (OPASN), the whole open leg when it
            # did not (OPEXP/OPEXC never publish a quantity). Capped at what the leg
            # actually holds: an uncapped settlement would drive the contract net
            # through zero into a phantom position on the other side, which is the same
            # class of damage as the over-assignment `_settle_called_away` refuses.
            reported = abs(float(contracts)) if contracts is not None else abs(open_qty)
            settled = min(reported, abs(open_qty))
            if reported - abs(open_qty) > OPTION_CONTRACT_EPS:
                logger.error(
                    f"[Account {self.id}] Option settlement OVER-SETTLEMENT on {contract}: "
                    f"the broker reports {reported:g} contract(s) but transaction "
                    f"{opt_txn.id} holds only {abs(open_qty):g}. Recording {settled:g}; "
                    f"the excess belongs to no leg this account knows about.")
            # BUY closes a short leg, SELL closes a long one.
            side = OrderDirection.BUY if open_qty < 0 else OrderDirection.SELL
            if settled > 0:
                self._record_option_settlement_order(
                    transaction_id=opt_txn.id, contract=contract, underlying=underlying,
                    side=side, contracts=settled, right=right, strike=strike,
                    expiry=expiry, close_reason=close_reason, activity_id=activity_id)
                # The decision is taken on this in-memory net rather than on a re-read.
                # They agree whenever the row was written, and when it was NOT (the
                # insert is best-effort and logs its own error) re-reading would silently
                # report the leg still open and freeze the transaction on a failed write.
                contract_net[contract] = open_qty + (settled if side == OrderDirection.BUY
                                                     else -settled)

        if every_option_contract_is_flat(contract_net):
            # WHICH settlement names the structure: the most consequential one recorded on it
            # (assigned > exercised > expired_otm, ``settlement_close_reason``) -- the SAME rule
            # the backtest's expiry settlement applies, so the reason does not depend on the
            # order the OCC happens to report the legs in. A single leg closes under its own.
            from ba2_common.core.option_trade_record import (
                SETTLEMENT_CLOSE_PRECEDENCE, settlement_close_reason)
            settled = {r.value for r in SETTLEMENT_CLOSE_PRECEDENCE}
            earlier = [((o.data or {}).get("exit_record") or {}).get("trigger")
                       for o in orders if o.open_type == OrderOpenType.EXTERNAL]
            reason = settlement_close_reason(
                [close_reason] + [t for t in earlier if t in settled])
            self._close_txn(opt_txn, close_reason=reason, close_price=close_price)
            return closed_note

        still_open = sorted(c for c, v in contract_net.items()
                            if abs(v) > OPTION_CONTRACT_EPS)
        logger.info(
            f"[Account {self.id}] {close_reason} on {contract} settled ONE leg of "
            f"transaction {opt_txn.id}; it stays OPENED because "
            f"{len(still_open)} contract(s) are still open: {', '.join(still_open)}.")
        return open_note

    def _record_option_settlement_order(self, *, transaction_id: int, contract: str,
                                        underlying: str, side, contracts: float, right,
                                        strike, expiry, close_reason: str,
                                        activity_id: str) -> "Optional[int]":
        """Persist the synthetic OPTION ``TradingOrder`` that closes a SETTLED leg.

        The option-side mirror of ``_record_assignment_equity_order``, and it exists for
        the same reason: contract counts are read off ORDER rows, so a leg the OCC has
        extinguished with no closing row stays short in the ledger forever. It carries
        the same honesty markers — ``open_type = EXTERNAL`` (the platform placed no
        order), ``broker_order_id = None`` (there is none to point at), ``status =
        FILLED`` with ``filled_qty = quantity`` (a settlement is complete the instant it
        is reported) — plus two specific to options:

          * ``open_price = 0.0`` — a MEASURED zero, not a missing price. Assignment,
            exercise and expiry all extinguish the contract without a premium changing
            hands; whatever value it had moved to the equity leg at the STRIKE, which is
            where the equity rows record it.
          * the full leg identity (``contract_symbol``/``option_type``/``strike``/
            ``expiry``/``multiplier``), because a contract row that cannot say which
            contract it is cannot net against the leg it settles.

        ``depends_on_order`` is the transaction's entry order, so this can never be
        mistaken for an entry by the oldest-first resolution in ``TradeManager`` /
        ``has_pending_closing_order``.

        IDEMPOTENCY is the caller's, exactly as for the equity rows: this runs inside
        ``reconcile_option_assignments``' ``OptionActivity(account_id, activity_id)``
        guard. Returns the new order id, or None if the insert failed (logged, never
        raised — one bad row must not abort the reconcile batch).
        """
        from ...core.interfaces.OptionsAccountInterface import DEFAULT_OPTION_MULTIPLIER
        from ba2_common.core.option_trade_record import (
            OPTION_TRADE_RECORD_VERSION, exit_record as option_exit_record)

        # WHY the leg closed, in the shared record shape (plan Part C3): the OCC event is the
        # trigger; a settlement prices from no quote, so the leg is named, not snapshotted.
        # A reason outside OptionCloseReason is a caller bug: logged and recorded as an error,
        # never allowed to stop the settlement row (the ledger matters more than the label).
        try:
            record = option_exit_record(close_reason, legs_without_quote=[contract])
        except ValueError as e:
            logger.error(f"[Account {self.id}] settlement of {contract}: {e}")
            record = {"version": OPTION_TRADE_RECORD_VERSION, "trigger": None,
                      "error": f"ValueError: {e}"}
        try:
            return add_instance(TradingOrder(
                account_id=self.id,
                symbol=contract,
                underlying_symbol=underlying,
                quantity=abs(float(contracts)),
                filled_qty=abs(float(contracts)),
                side=side,
                order_type=CoreOrderType.MARKET,
                status=OrderStatus.FILLED,
                open_price=0.0,
                transaction_id=transaction_id,
                depends_on_order=self._entry_order_id_for_transaction(transaction_id),
                asset_class=CoreAssetClass.OPTION,
                contract_symbol=contract,
                option_type=right,
                strike=strike,
                expiry=expiry,
                multiplier=DEFAULT_OPTION_MULTIPLIER,
                open_type=OrderOpenType.EXTERNAL,
                broker_order_id=None,
                comment=(f"{close_reason}: option leg {contract} settled by the broker "
                         f"(activity {activity_id}) — synthetic fill, no broker order "
                         f"exists"),
                created_at=datetime.now(timezone.utc),
                data={"exit_record": record},
            ))
        except Exception as e:
            logger.error(
                f"[Account {self.id}] Failed to record the {close_reason} settlement "
                f"order for option leg {contract} on transaction {transaction_id} "
                f"(activity {activity_id}): {e}. The leg still reads as OPEN in the "
                f"ledger.", exc_info=True)
            return None

    # Share quantities are floats (Alpaca trades fractional stock), so lot arithmetic is
    # compared against a tolerance rather than to 0.0 exactly. Well below any tradeable
    # fraction, well above float noise on a 6-figure share count.
    _SHARE_EPS = 1e-9

    def _settle_called_away(self, *, held, underlying: str, contracts: float,
                            strike: float, contract: str, activity_id: str,
                            leg_note: str = "closed short call txn",
                            remainder_entry_data: "Optional[dict]" = None,
                            close_reason: str = "called_away") -> str:
        """Take the called-away shares off ONE equity lot, SPLITTING it when the lot is
        larger than the assignment.

        THE BUG THIS EXISTS TO FIX. A covered call is written against 100 shares, but the
        lot behind it is very often bigger (300 shares, one call). ``_close_txn`` can only
        close a transaction WHOLE, so one assigned contract used to close all 300: 200
        real shares, still sitting at the broker, disappeared from the ledger — invisible
        to covered-call sizing, to every exit condition and to the P&L, while the next
        reconcile cheerfully wrote another call over stock it could no longer see. It was
        reported as a warning and nothing else.

        THE SPLIT:

          * the ORIGINAL transaction becomes the lot that LEFT — ``quantity`` = the called
            shares, ``close_price`` = the STRIKE (an assignment transacts at the strike,
            never at the market), ``close_reason`` = "called_away". Its ``open_price`` is
            untouched, so the realized P&L is that of the shares that actually left
            ($2,000 on 100 shares bought at 140 and called at 160 — not $6,000).
          * a NEW OPENED transaction holds the remainder, carrying the original
            ``open_price`` (cost basis), ``open_date`` (the remaining shares were acquired
            THEN — ``DaysOpenedCondition`` reads it, and re-stamping it with "now" would
            restart every time-based exit on an assignment that had nothing to do with
            those shares), ``expert_id``, and ``meta_data`` — including
            ``origin=csp_assignment``, without which the remainder stops being wheel stock
            for ``has_assigned_shares``. It also gets its own filled entry ORDER, because
            share counts are read off order rows and never off ``Transaction.quantity``
            (``_held_equity_shares``, ``get_current_open_qty``,
            ``AccountInterface.close_transaction``): a remainder with no order row is
            invisible stock that cannot be covered-called and that a later close would
            "sell" zero of.

        OVER-ASSIGNMENT (more shares called away than this lot holds) cannot happen with a
        correctly covered call, so it is an ERROR rather than a split, and it is handled
        rather than assumed away: the whole lot closes, the exit order is CAPPED at what
        the lot actually held, and the excess is named in the log. An uncapped exit order
        would drive the transaction's order-derived quantity NEGATIVE — a phantom short
        that ``close_transaction`` would try to buy back — and a blind ``held - called``
        remainder would be a negative-quantity OPEN position.

        NOT ADDRESSED HERE (pre-existing, and unchanged by the split): any protective
        TP/SL orders still working against the lot are left armed at the broker when the
        transaction closes, and the remainder is deliberately given no TP/SL of its own
        rather than a price with no order behind it. An assignment-origin lot never has
        them (``_record_assignment_equity_order`` mints only the entry), but a lot bought
        outright — which ``_find_open_equity_long`` will fall back to — can.

        ``leg_note`` is the OPTION side's outcome, already decided by
        ``_settle_option_leg`` before this runs (the short call's transaction closes only
        once EVERY contract on it is settled — one leg of a structure being called away
        does not close the structure). It is quoted verbatim so the two halves of one
        assignment can never describe themselves inconsistently.

        BOTH SIDES. The same split takes shares off a SHORT lot (``held.side == SELL``) when an
        exercise delivers stock against it (``close_reason="covered_by_exercise"``): the exit
        row is then a BUY and the remainder stays short. ``close_reason`` also names a long
        put's exercise delivering shares away (``"put_exercised"``).

        Returns the audit string recorded on the ``OptionActivity`` row.
        """
        called_qty = 100.0 * float(contracts)
        held_qty = abs(float(held.quantity or 0.0))
        eps = self._SHARE_EPS

        if held_qty <= eps:
            # A lot with no size is already broken; do not invent one. Close it and record
            # the assignment at its true size.
            logger.error(
                f"[Account {self.id}] Called-away on {underlying}: transaction {held.id} "
                f"is OPENED with quantity {held.quantity!r}; closing it and recording the "
                f"{called_qty:g}-share exit as reported by the broker.")
            exit_qty, remainder_qty = called_qty, 0.0
        elif called_qty - held_qty > eps:
            logger.error(
                f"[Account {self.id}] Called-away OVER-ASSIGNMENT on {underlying}: "
                f"{called_qty:g} shares assigned away but transaction {held.id} holds only "
                f"{held_qty:g}. Closing the whole lot and recording an exit of {held_qty:g}; "
                f"the excess {called_qty - held_qty:g} shares belong to no lot this account "
                f"knows about and are NOT recorded.")
            exit_qty, remainder_qty = held_qty, 0.0
        else:
            exit_qty = called_qty
            remainder_qty = held_qty - called_qty
            if remainder_qty <= eps:
                remainder_qty = 0.0

        remainder_id = None
        if remainder_qty > 0.0:
            remainder_id = self._open_called_away_remainder(
                held=held, underlying=underlying, remainder_qty=remainder_qty,
                exit_qty=exit_qty, contract=contract, activity_id=activity_id,
                entry_data=remainder_entry_data, split_reason=close_reason)
            # The original row now describes ONLY the shares that left. Persisted by the
            # _close_txn below (update_instance writes the whole object).
            held.quantity = exit_qty
            meta = dict(held.meta_data) if isinstance(held.meta_data, dict) else {}
            meta["called_away_split"] = {
                "original_quantity": held_qty,
                "shares_called_away": exit_qty,
                "shares_remaining": remainder_qty,
                "remainder_transaction_id": remainder_id,
                "activity_id": activity_id,
            }
            held.meta_data = meta

        # Mirror of the CSP entry: the shares LEFT the book, so the closing order row must
        # exist too or the transaction is a filled BUY with no matching SELL.
        exit_side = (OrderDirection.BUY if held.side == OrderDirection.SELL
                     else OrderDirection.SELL)
        self._record_assignment_equity_order(
            transaction_id=held.id, symbol=underlying, side=exit_side,
            shares=exit_qty, price=strike, contract=contract, activity_id=activity_id,
            created_at=datetime.now(timezone.utc), origin=close_reason, is_exit=True)
        self._close_txn(held, close_reason=close_reason, close_price=strike)

        if remainder_id is not None:
            return (f"{close_reason}: {exit_qty:g} of {held_qty:g} {underlying} left at "
                    f"{strike} (transaction {held.id} closed); {remainder_qty:g} shares "
                    f"stay open as transaction {remainder_id}; {leg_note}")
        noun = "equity short" if held.side == OrderDirection.SELL else "equity long"
        return (f"{close_reason}: closed {noun} {underlying} @ {strike}; "
                f"{leg_note}")

    def _open_called_away_remainder(self, *, held, underlying: str, remainder_qty: float,
                                    exit_qty: float, contract: str,
                                    activity_id: str,
                                    entry_data: "Optional[dict]" = None,
                                    split_reason: str = "called_away") -> "Optional[int]":
        """Open the transaction that holds the shares a partial called-away LEFT BEHIND.

        It is the same position as before, only smaller: same symbol, side, cost basis,
        open date, expert and provenance (see ``_settle_called_away`` for why each of
        those matters). ``meta_data`` is copied to a NEW dict — mutating the original's in
        place would not mark it dirty for SQLAlchemy, and both rows must keep their own.

        Its entry ORDER is minted the same way an assignment's is (EXTERNAL, no
        ``broker_order_id``, FILLED, priced at the ORIGINAL basis rather than the strike)
        because the shares are only countable through an order row. ``created_at`` is the
        lot's own ``open_date``: this row stands in for the part of the original purchase
        that is still held, so ``DaysOpenedCondition``'s order-level fallback lands on the
        same date as the transaction's ``open_date``.

        ``entry_data``: the lot's style-member tag for the remainder's entry row (stage-2 E2),
        read by the caller BEFORE the split starts (``_member_tag_entry_data``). None -> no data,
        as before.
        """
        from ...core.types import TransactionStatus

        meta = dict(held.meta_data) if isinstance(held.meta_data, dict) else {}
        # The lot's covered-call protection marker is the LOT's: the shares it describes were
        # just called away and the remainder carries no stop/take-profit of its own to re-arm.
        meta.pop(PROTECTION_SUSPENDED_KEY, None)
        meta["split_from_transaction_id"] = held.id
        meta["split_reason"] = split_reason
        meta["split_activity_id"] = activity_id

        remainder_id = add_instance(Transaction(
            symbol=held.symbol,
            quantity=remainder_qty,
            side=held.side,
            open_price=held.open_price,
            status=TransactionStatus.OPENED,
            open_date=held.open_date,
            expert_id=held.expert_id,
            asset_class=held.asset_class,
            multiplier=held.multiplier,
            close_reason=None,
            meta_data=meta,
        ))
        entry_id = self._record_assignment_equity_order(
            transaction_id=remainder_id, symbol=underlying, side=held.side,
            shares=remainder_qty, price=held.open_price, contract=contract,
            activity_id=activity_id,
            created_at=(held.open_date or datetime.now(timezone.utc)),
            origin=f"{split_reason}_remainder", is_exit=False,
            comment=(f"{split_reason}_remainder: {remainder_qty:g} of {held.symbol} kept "
                     f"after {exit_qty:g} were taken by {contract} (broker activity "
                     f"{activity_id}) — the un-called part of transaction {held.id}, "
                     f"synthetic fill, no broker order exists"),
            data=entry_data)
        if entry_id is None:
            # Without the order row the remaining shares exist only as a Transaction, and
            # every share count in the platform reads orders. Say so: the split is still
            # better than erasing them, but the lot is not fully visible.
            logger.error(
                f"[Account {self.id}] Called-away remainder transaction {remainder_id} "
                f"({remainder_qty:g} {held.symbol}) has NO entry order; those shares are "
                f"invisible to covered-call sizing and to close_transaction until it is "
                f"repaired.")
        logger.info(
            f"[Account {self.id}] Called-away split on {held.symbol}: transaction "
            f"{held.id} closes with {exit_qty:g} shares; {remainder_qty:g} shares stay "
            f"open as transaction {remainder_id} (basis {held.open_price}, opened "
            f"{held.open_date}).")
        return remainder_id

    def _record_assignment_equity_order(self, *, transaction_id, symbol: str, side,
                                        shares: float, price, contract: str,
                                        activity_id: str, created_at, origin: str,
                                        comment: "Optional[str]" = None,
                                        data: "Optional[dict]" = None,
                                        is_exit: "Optional[bool]" = None) -> "Optional[int]":
        """Persist the equity ``TradingOrder`` that an option ASSIGNMENT produced.

        WHY THIS ROW MUST EXIST. Almost nothing in the platform reads share counts off
        ``Transaction``; the order rows are the ledger of what actually executed:

          * ``_OptionEntryAction._held_equity_shares`` (TradeActions) sums ``filled_qty``
            over the non-option orders of the expert's OPENED transactions — the ONLY
            input to covered-call / protective-put sizing. Assigned stock with no order
            row sizes to 0 contracts, so the wheel's second leg never gets written.
          * ``TradeManager``'s open-positions pass resolves ``existing_order`` as the
            transaction's first-written root order (``entry_order.oldest_entry_order``,
            shared with the backtest) and hands it to every condition. With no such
            order the pass refuses the symbol (``EntryOrderUnresolved``): evaluated
            against None, ``DaysOpenedCondition`` / ``ProfitLossAmountCondition`` /
            ``ProfitLossPercentCondition`` would all return False unconditionally, and
            ``CloseAction`` would fall through to its legacy broker-position branch,
            whose order is NOT linked to the transaction — so
            ``has_pending_closing_order`` never sees it and a close is re-submitted every
            cycle.

        HONESTY. This is book-keeping for something the OCC did TO us, not a trade we
        placed, and the row says so rather than impersonating a fill:

          * ``open_type = EXTERNAL`` — the platform did not originate this order (every
            order the platform places is AUTOMATIC, every one a human places is MANUAL).
          * ``broker_order_id = None`` — there is no broker order to point at. Minting an
            id would risk colliding with a real one and would make ``refresh_orders``
            try to reconcile a row the broker has never heard of; left None the row is
            simply invisible to broker reconciliation, which is exactly right.
          * ``open_price = price`` — the STRIKE. An assignment transacts stock at the
            strike, never at the market, and the transaction's cost basis must agree
            (``refresh_transactions`` re-derives ``open_price`` from the oldest filled
            entry order, so a wrong value here would silently rewrite the basis).
          * ``filled_qty = quantity = shares`` and ``status = FILLED`` — an assignment is
            complete the instant it is reported; there is no working remainder.
          * ``order_type = MARKET`` — the codebase's value for a plain position-level
            order (as opposed to an OCO/TP/SL leg); the UI's "main orders" counters key
            off it, and the backtest's own synthetic rows use it. No ``limit_price`` is
            set, since no limit was ever placed.
          * ``asset_class = EQUITY`` — set explicitly, not defaulted: the whole point of
            the row is that these are SHARES, and ``_held_equity_shares`` skips OPTION.
          * ``comment`` names the origin, the contract and the broker activity id, so the
            row can be traced back to the activity that created it. A caller may pass its
            own ``comment`` when "option assignment ... at strike" would be a lie — the
            split remainder's entry order is priced at the ORIGINAL BASIS, not a strike
            (see ``_open_called_away_remainder``); everything else about the row, and the
            honesty invariants above, stay identical.

        The closing (called-away) side additionally carries ``depends_on_order`` = the
        transaction's entry order, so it can never be mistaken for the entry by the
        oldest-first resolution in ``TradeManager`` / ``has_pending_closing_order``.

        ``data``: an ENTRY row's facts -- the style-member tag the delivered stock inherits
        (``assignment_hold.assigned_stock_entry_data``, stage-2 E2). None (every untagged
        position, i.e. every row on record) writes no data, exactly as before.

        IDEMPOTENCY is the caller's: this runs inside ``reconcile_option_assignments``'s
        ``OptionActivity(account_id, activity_id)`` guard, so a repeated 7-day-lookback
        batch never reaches here twice for the same activity.

        Returns the new order id, or None if the insert failed (logged, never raised —
        one bad row must not abort the reconcile batch).
        """
        from ...core.types import AssetClass

        # ``is_exit``: does this row take shares OFF the transaction (then it depends on the
        # entry)? None keeps the historical reading "a SELL is the exit" (long lots); a SHORT
        # lot's entry is a SELL and its exit a BUY, so its callers say so explicitly.
        exit_row = (side == OrderDirection.SELL) if is_exit is None else bool(is_exit)
        depends_on = None
        if exit_row and transaction_id is not None:
            depends_on = self._entry_order_id_for_transaction(transaction_id)

        try:
            return add_instance(TradingOrder(
                account_id=self.id,
                symbol=symbol,
                quantity=abs(float(shares)),
                filled_qty=abs(float(shares)),
                side=side,
                order_type=CoreOrderType.MARKET,
                status=OrderStatus.FILLED,
                # A lot whose basis was never recorded keeps a NULL price rather than
                # borrowing the strike: an invented basis is fabricated P&L on every
                # report thereafter, and the shares still need to be countable.
                open_price=(float(price) if price is not None else None),
                transaction_id=transaction_id,
                depends_on_order=depends_on,
                asset_class=AssetClass.EQUITY,
                open_type=OrderOpenType.EXTERNAL,
                broker_order_id=None,
                comment=(comment if comment is not None else
                         f"{origin}: option assignment of {contract} at strike "
                         f"{price} (broker activity {activity_id}) — synthetic fill, "
                         f"no broker order exists"),
                created_at=created_at,
                data=data,
            ))
        except Exception as e:
            logger.error(
                f"[Account {self.id}] Failed to record {origin} equity order for "
                f"{symbol} (activity {activity_id}): {e}", exc_info=True)
            return None

    def _member_tag_entry_data(self, transaction, what: str) -> "tuple":
        """``(entry data, None)`` carrying ``transaction``'s style-member tag for an assignment's
        stock entry row -- or ``(None, refusal)`` when the stored tag is corrupt.

        The refusal is an ``unhandled: ...`` result WITHOUT the ``exception:`` prefix, which
        ``reconcile_option_assignments`` retries on a later pass: the caller returns it before
        any ledger write, so nothing is half-applied and the activity is re-tried once the
        order row is repaired (stage-2 E2 review M1)."""
        try:
            return assigned_stock_entry_data(self._position_entry_tag(transaction)), None
        except ValueError as e:
            logger.error(
                f"[Account {self.id}] {what} (transaction {getattr(transaction, 'id', None)}): "
                f"its entry order carries an unreadable style-member entry_tag ({e}); refusing "
                f"the activity before any ledger write -- it is retried once the row is fixed.")
            return None, f"unhandled: unreadable entry_tag on the {what}: {e}"

    def _position_entry_tag(self, transaction) -> "Optional[int]":
        """The style-member tag of ``transaction``'s position, or None (stage-2 E2).

        Read off the row the live OPEN_POSITIONS pass hands ``EntryTagCondition`` as
        ``existing_order`` (``TradeManager.resolve_entry_order``), so the tag an assignment
        passes on is by construction the one that position's rules were scoped by. A stored
        value no entry could have written raises (``order_entry_tag``) instead of reading as
        untagged.
        """
        if transaction is None:
            return None
        from ...core.TradeManager import resolve_entry_order

        with get_db() as session:
            entry = resolve_entry_order(session, transaction)
            return order_entry_tag(entry) if entry is not None else None

    def _entry_order_id_for_transaction(self, transaction_id: int) -> "Optional[int]":
        """Id of the transaction's oldest entry-level order (``depends_on_order IS NULL``)."""
        with get_db() as session:
            stmt = (
                select(TradingOrder)
                .where(TradingOrder.transaction_id == transaction_id)
                .where(TradingOrder.depends_on_order.is_(None))
                .order_by(TradingOrder.created_at.asc(), TradingOrder.id.asc())
            )
            row = session.exec(stmt).first()
            return row.id if row is not None else None

    def _find_open_equity_long(self, underlying: str, expert_id,
                               source_option_transaction_id=None):
        """Find the OPENED equity LONG (side BUY) Transaction a short call was written on.

        When ``expert_id`` is known (the usual case - the short call was written
        by an expert) the search is RESTRICTED to that expert's transactions:
        ``Transaction`` has no ``account_id`` column, so expert attribution is
        the only scoping that prevents closing another account's/expert's long.
        Only when the option was unattributed (``expert_id`` is None) do we fall
        back to the most recent unattributed open long. Returns None if none.

        Among that expert's candidates an ASSIGNMENT-ORIGIN long
        (``meta_data.origin == "csp_assignment"``) wins over a plain one, newest first.
        On a wheel the called-away shares ARE the ones the assigned put put to us, and
        the same expert can perfectly well hold stock it bought outright in the same
        name; "most recent open BUY" alone would close that unrelated position instead,
        destroying its cost basis and leaving the assigned lot on the books forever.
        Provenance is the only signal available here — quantity does not disambiguate
        (both lots are round hundreds) and there is no lot linkage on the contract.
        See ``_open_equity_lots`` for the full order (a lot delivered by the SAME option
        structure ranks first of all).
        """
        lots = self._open_equity_lots(underlying, expert_id, side=OrderDirection.BUY,
                                      source_option_transaction_id=source_option_transaction_id)
        return lots[0] if lots else None

    def _open_equity_lots(self, underlying: str, expert_id, *, side,
                          source_option_transaction_id=None) -> List[Transaction]:
        """The expert's OPENED equity lots of ``side`` in ``underlying``, in the order a
        delivery takes shares off them (scoping as ``_find_open_equity_long``):

          1. lots delivered by the SAME option structure (``meta_data[source_option_
             transaction_id]``) -- a fully-ITM vertical's assignment must cancel its OWN
             exercise lot, never the expert's unrelated wheel stock;
          2. assignment-origin (wheel) lots;
          3. everything else; newest first within each group.
        """
        from ...core.types import AssetClass, TransactionStatus, TXN_ORIGIN_CSP_ASSIGNMENT
        with get_db() as session:
            stmt = (
                select(Transaction)
                .where(Transaction.symbol == underlying)
                .where(Transaction.side == side)
                .where(Transaction.status == TransactionStatus.OPENED)
                .where(Transaction.asset_class == AssetClass.EQUITY)
                .order_by(Transaction.id.desc())
            )
            if expert_id is not None:
                stmt = stmt.where(Transaction.expert_id == expert_id)
            else:
                stmt = stmt.where(Transaction.expert_id.is_(None))
            candidates = session.exec(stmt).all()

        def rank(txn) -> int:
            if (source_option_transaction_id is not None
                    and self._lot_source(txn) == source_option_transaction_id):
                return 0
            if (isinstance(txn.meta_data, dict)
                    and txn.meta_data.get("origin") == TXN_ORIGIN_CSP_ASSIGNMENT):
                return 1
            return 2
        return sorted(candidates, key=rank)

    def _close_txn(self, txn, close_reason: str, close_price=None) -> None:
        """Close a Transaction (set CLOSED + reason + optional close_price + date)
        and persist. No-op if txn is None."""
        from ...core.types import TransactionStatus
        if txn is None:
            return
        txn.status = TransactionStatus.CLOSED
        txn.close_reason = close_reason
        if close_price is not None:
            txn.close_price = close_price
            # The rule every closing door uses: a credit spread that expires worthless keeps its credit as a PROFIT
            # (its entry net is stored negative while open, so close 0 alone read as a loss).
            from ba2_common.core.trade_store import orders_where
            self._book_closed_fills(txn, orders_where(transaction_id=txn.id))
        if not txn.close_date:
            txn.close_date = datetime.now(timezone.utc)
        update_instance(txn)

