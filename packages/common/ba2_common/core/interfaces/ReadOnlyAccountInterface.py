import math
import time
from abc import abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, NamedTuple, Optional, List, Tuple
from datetime import datetime, timezone, timedelta, date
from ba2_common.core.account_types import (
    MARKET_HOURS_SOURCE_UNAVAILABLE,
    AccountSnapshot,
    CashTransfer,
    MarginInfo,
    MarketHours,
)
from threading import Lock
from ba2_common.logger import logger
from ba2_common.core.ohlcv_history import ACCOUNT_DEFAULT_HISTORY_SOURCE, ACCOUNT_HISTORY_SOURCE_KEY, HISTORY_SOURCES
from ba2_common.core.models import AccountSetting
from ba2_common.core.types import AssetClass, OrderStatus
from ba2_common.core.interfaces.ExtendableSettingsInterface import (
    ExtendableSettingsInterface, coerce_bool)
from ba2_common.core.replay.account_taps import tap_account_methods
from ba2_common.core.replay.observe import observe_provider
from ba2_common.core.replay.schemas import ReplayStatus


#: (account id, transaction id, filled buy, filled sell) of every OVERSOLD transaction
#: ``refresh_transactions`` has already reported in this process. The refresh runs every few
#: minutes; the same ERROR every pass buries it. A change in the fills reports it again.
_OVERSOLD_REPORTED: set = set()


#: A margin_factor below 1.0 would let an account deploy LESS than its balance,
#: which is virtual_equity_pct's job, not this setting's. 1.0 == margin off.
MARGIN_FACTOR_MIN = 1.0


def margin_factor_error(value: Any) -> Optional[str]:
    """Why ``value`` is not an acceptable ``margin_factor``; ``None`` when it is. Pure.

    Used by the account settings dialog at save time (Task 11) and by the account
    itself at read time (Task 4), so the two can never disagree about what is valid.
    """
    # A bool is float()-able (True == 1.0) and would read as a legal "no leverage"
    # factor; the settings table has leaked cross-typed values before (see coerce_bool).
    if isinstance(value, bool):
        return f"margin_factor must be a number, got {value!r}"
    try:
        factor = float(value)
    except (TypeError, ValueError):
        return f"margin_factor must be a number, got {value!r}"
    # NaN compares False against everything, so it would slip past the minimum
    # and become a NaN tradable balance downstream. Infinity is not a ceiling.
    if not math.isfinite(factor):
        return f"margin_factor must be a finite number, got {value!r}"
    if factor < MARGIN_FACTOR_MIN:
        return f"margin_factor must be >= {MARGIN_FACTOR_MIN} (1.0 means no leverage), got {factor}"
    return None


def effective_factor_for(factor: float, multiplier: float) -> float:
    """What one dollar of balance may deploy with margin ON: min(factor, multiplier). Pure.

    ``multiplier <= 1.0`` (a cash account) therefore yields 1.0 -- the broker will not
    lend, so the factor has nothing to scale. ONE expression, so the ceiling
    (``tradable_balance_for``) and the scaling factor an existing figure is multiplied
    by (``ReadOnlyAccountInterface.effective_margin_factor``) can never disagree.
    """
    return min(float(factor), max(float(multiplier), 1.0))


def tradable_balance_for(balance: float, *, margin_enabled: bool, factor: float,
                         multiplier: float) -> float:
    """balance x min(factor, multiplier) with margin on; balance with it off. Pure."""
    if not margin_enabled:
        return float(balance)
    return float(balance) * effective_factor_for(factor, multiplier)


def stock_exposure_headroom(ceiling: float, gross_exposure: float,
                            pending_entries: float) -> float:
    """Dollars of STOCK exposure this account may still ADD. Pure.

    ``ceiling`` is the tradable balance (balance x the effective factor) -- the design's
    "an account deploys at most balance x margin_factor". ``gross_exposure`` is what the
    BROKER says is already deployed (long + |short| market value), and ``pending_entries``
    is what already-working entry orders will add when they fill.

    NEGATIVE when the account is past its ceiling, and deliberately NOT clamped to zero:
    the refusal message quotes the real overshoot, and a clamped 0.0 would read as
    "exactly full" -- indistinguishable from a healthy fully-deployed account.
    """
    terms = (float(ceiling), float(gross_exposure), float(pending_entries))
    headroom = terms[0] - terms[1] - terms[2]
    if not all(math.isfinite(value) for value in (*terms, headroom)):
        raise ValueError(f"Cannot measure stock exposure from non-finite values: {terms!r}")
    return headroom


#: Statuses in which an order is WORKING AT THE BROKER: not yet filled, not terminal, so
#: the exposure it will create is still coming. This IS the set
#: ``AccountInterface._find_opposing_working_order`` uses (it imports this constant rather
#: than rebuilding the expression), so the wash-trade gate and the exposure ceiling cannot
#: drift apart about what a live order is.
#:
#: INCLUDED: NEW, OPEN, ACCEPTED, ACCEPTED_FOR_BIDDING, PENDING_NEW, PENDING, HELD,
#: PENDING_REVIEW, PENDING_CANCEL, PENDING_REPLACE and PARTIALLY_FILLED. The three
#: "pending_*" states are in on purpose: an order being cancelled or replaced is STILL
#: working until the broker confirms, and treating it as gone is the direction that lets
#: exposure through. PENDING is the platform's own pre-send state and would be wrong to
#: count -- it is admitted here only because the ``broker_order_id`` test in
#: ``_pending_stock_entry_notional`` removes any order that was never actually sent, which
#: is the honest discriminator (a row can sit at PENDING after the broker accepted it).
#:
#: Deliberately EXCLUDED, and why:
#:   * FILLED -- already counted, at the broker's mark, in long/short market value. Counting
#:     it here as well would charge every position to the ceiling twice.
#:   * the terminal set (CLOSED / REJECTED / CANCELED / EXPIRED / STOPPED / ERROR /
#:     REPLACED) -- nothing is coming.
#:   * WAITING_TRIGGER and WASHTRADE_LOCKED -- our OWN pre-broker states; the order exists
#:     in the DB only and creates no exposure until it is actually sent (the
#:     ``broker_order_id`` test below excludes them a second time).
#:   * DONE_FOR_DAY, CALCULATED, SUSPENDED -- the broker has stopped working the order for
#:     now; it is not about to fill.
#:   * UNKNOWN -- the platform's own default for a row that has not been through a refresh;
#:     it is not a broker statement about anything.
#: PARTIALLY_FILLED is INCLUDED and contributes only its REMAINING quantity (the filled part
#: is already in the market value, same reason as FILLED).
WORKING_ORDER_STATUSES = frozenset(
    OrderStatus.get_unfilled_statuses() | {OrderStatus.PARTIALLY_FILLED})


class StockCapital(NamedTuple):
    """What ONE broker snapshot says about an account's stock capital.

    A named tuple and not a bare 4-tuple: ``[3]`` at the call site is how a refactor
    silently swaps the balance for the ceiling.
    """
    balance: float               # get_balance(), the account's own equity
    snapshot: AccountSnapshot    # the snapshot every figure here was read from
    effective_factor: float      # min(margin_factor, broker multiplier)
    tradable: float              # balance x effective_factor
    # The two RAW broker figures the factor was derived from, carried rather than
    # re-read: they are what ``describe_capital`` must quote to explain the mapping,
    # and reading them again would either cost a second (different) snapshot or
    # duplicate the validation in ``_stock_multiplier_from`` / ``_buying_power_from``.
    multiplier: float            # snapshot.margin_multiplier, validated
    buying_power: float          # snapshot.buying_power, validated


@dataclass(frozen=True)
class StockExposure:
    """One broker instant's answer to "how much more STOCK may this account hold?".

    Carried as a record rather than a bare number so the refusal can quote every term it
    was derived from -- an operator reading "$1,000 exceeds $0.00" needs to know whether
    the ceiling, the existing book or a queue of unfilled entries consumed the room.
    """
    balance: float           # get_balance(), the account's own equity
    effective_factor: float  # min(margin_factor, broker multiplier)
    ceiling: float           # balance x effective_factor == the tradable balance
    gross: float             # broker long + |short| market value
    pending: float           # notional of this account's working, unfilled stock entries
    headroom: float          # ceiling - gross - pending; negative == past the ceiling
    multiplier: float        # the raw broker multiplier the factor was capped by
    buying_power: float      # the broker's own remaining buying power, for comparison


# --------------------------------------------------------------------------- #
# Replay capture (spec step 2): quote provenance.
#
# "Record provider responses at the return boundary, including memory/disk cache
# hits." A quote served from the TTL memo is a real input to the decision and is
# recorded as such -- it is simply marked ``memo_cache`` rather than ``network``,
# so a replay can tell a fresh broker read from a reused one.
# --------------------------------------------------------------------------- #
def quote_identity(args):
    """The identity of a quote read, for any account class's signature.

    Shared so an OVERRIDE records the same shape as the base method (see
    ``IBKRAccount.get_instrument_current_price``, whose signature takes a single
    ``symbol`` and no ``price_type``). ``price_type`` appears only when the
    method actually has one -- an override that does not take it is not made to
    claim a price type it never asked for.
    """
    account = args["self"]
    symbols = args["symbol_or_symbols"] if "symbol_or_symbols" in args else args["symbol"]
    identity = {
        "account_class": type(account).__name__,
        "account_id": getattr(account, "id", None),
        "symbols": symbols if isinstance(symbols, list) else [symbols],
    }
    if "price_type" in args:
        identity["price_type"] = args["price_type"]
    return identity


def quote_provenance(args, before):
    """``memo_cache`` when every requested symbol was already memoized, else ``network``.

    ``before`` is the set of symbols the TTL memo could already answer, taken
    before the call. An account that keeps no memo (it goes to the broker every
    time) passes ``before=None`` -- there is nothing to be uncertain about, and
    ``network`` is simply what happened.
    """
    if before is None:
        return ReplayStatus.PROVENANCE_UNKNOWN
    requested = args["symbol_or_symbols"] if "symbol_or_symbols" in args else args["symbol"]
    requested = requested if isinstance(requested, list) else [requested]
    # Every requested symbol was already memoized => nothing was fetched.
    if requested and all(symbol in before for symbol in requested):
        return ReplayStatus.PROVENANCE_MEMO_CACHE
    return ReplayStatus.PROVENANCE_NETWORK


class ReadOnlyAccountInterface(ExtendableSettingsInterface):
    """
    Abstract base class for read-only account interfaces.

    This class provides the read-only portion of the account interface:
    balance/position/order queries, price fetching with caching, and
    refresh operations. It does NOT include any trading (order submission,
    cancellation, modification, TP/SL management).

    Subclass this directly for read-only broker integrations (e.g., TastyTrade).
    For trading-capable accounts, subclass AccountInterface instead (which inherits this).
    """
    SETTING_MODEL = AccountSetting

    def __init_subclass__(cls, **kwargs):
        # Replay capture: every concrete account OVERRIDES the sizing reads and the effect calls, so
        # the taps are applied per subclass (see ba2_common.core.replay.account_taps for the rules).
        super().__init_subclass__(**kwargs)
        tap_account_methods(cls)

    #: True when ``get_account_snapshot()`` is built from the very broker read ``get_account_info()``
    #: makes (the base derives one from the other; AlpacaAccount's snapshot calls ``get_account_info``;
    #: TastyTrade's both call ``get_balances``). An EMPTY snapshot from such an adapter already means
    #: that read failed, so the buying-power clamp does not repeat it through ``get_account_info()``
    #: (``MarketExpertInterface._read_actual_buying_power``): that doubled the REST calls and the adapter
    #: ERROR tracebacks of every outage. An adapter whose two reads are independent sets False (IBKR).
    snapshot_is_derived_from_account_info = True
    SETTING_LOOKUP_FIELD = "account_id"

    # Whether this account supports trading operations
    supports_trading = False

    _builtin_settings: Dict[str, Any] = {}

    @classmethod
    def _ensure_builtin_settings(cls):
        """Ensure builtin settings are initialized for account classes."""
        if not cls._builtin_settings:
            cls._builtin_settings = {
                "minimum_equity_threshold_percent": {
                    "type": "float",
                    "required": False,
                    "default": 5.0,
                    "description": "Minimum equity threshold (%)",
                    "tooltip": "Minimum percentage of account balance that must remain available across all experts before new positions are blocked. This is an account-wide safety net."
                },
                "manual_trading_enabled": {
                    "type": "bool",
                    "required": False,
                    "default": False,
                    "description": "Manually traded account",
                    "tooltip": "Enable the Portfolio Allocation page for this account. Only for accounts you trade by hand -- the page refuses to run when the account has any enabled expert."
                },
                "margin_enabled": {
                    "type": "bool",
                    "required": False,
                    "default": False,
                    "description": "Margin trading enabled",
                    "tooltip": "Let this account's experts deploy more than the account balance, up to balance x margin factor, never more than the broker's own buying power. Off = experts size against the plain balance."
                },
                "margin_factor": {
                    "type": "float",
                    "required": False,
                    "default": 1.8,
                    "description": "Margin factor (max exposure / balance)",
                    "tooltip": "Ceiling on total exposure as a multiple of balance: 1.8 means a $10k account never holds more than $18k of positions. Capped by the broker's multiplier. Ignored when margin trading is off. Minimum 1.0."
                },
                # ONE definition for every account type (plan 2026-10-24-history-source-task11); the default and the
                # valid values come from ohlcv_history, the only place that spells them.
                ACCOUNT_HISTORY_SOURCE_KEY: {
                    "type": "str",
                    "required": False,
                    "default": ACCOUNT_DEFAULT_HISTORY_SOURCE,
                    "description": "Live OHLCV history source",
                    "valid_values": sorted(HISTORY_SOURCES),
                    "tooltip": "fmp = FMP daily / 5-min history (cache topped up from FMP). alpaca = Alpaca-derived, "
                               "split-verified history (the cache backtests use), topped up with raw finished sessions; "
                               "needs Alpaca market-data keys (Alpaca accounts only). Current prices are set by the price "
                               "feed, not this. Expert and ATR history reads follow a change on the next read; the option IV history of an Alpaca account and the daily corporate-actions job follow after /api/reload.",
                },
            }

    # Class-level price cache shared across all instances
    # Structure: {account_id: {symbol: {'price': float, 'timestamp': datetime, 'fetching': bool}}}
    _GLOBAL_PRICE_CACHE: Dict[int, Dict[str, Dict[str, Any]]] = {}
    _CACHE_LOCK = Lock()  # Thread-safe access to cache structure

    # Per-symbol locks to prevent duplicate API calls for the same symbol
    # Structure: {(account_id, symbol): Lock}
    _SYMBOL_LOCKS: Dict[tuple, Lock] = {}
    _SYMBOL_LOCKS_LOCK = Lock()  # Lock for managing the locks dict itself

    def __init__(self, id: int):
        """
        Initialize the account with a unique identifier.

        Args:
            id (int): The unique identifier for the account.
        """
        self._ensure_builtin_settings()
        self.id = id
        # Initialize settings cache to None (will be loaded on first access)
        self._settings_cache = None
        # Ensure this account has an entry in the global cache
        with self._CACHE_LOCK:
            if self.id not in self._GLOBAL_PRICE_CACHE:
                self._GLOBAL_PRICE_CACHE[self.id] = {}

    @abstractmethod
    def get_balance(self) -> Optional[float]:
        """
        Get the current account balance/equity.

        Returns:
            Optional[float]: The current account balance if available, None if error occurred
        """
        pass

    @abstractmethod
    def get_account_info(self) -> Dict[str, Any]:
        """
        Retrieve account information such as balance, equity, buying power, etc.

        Returns:
            Dict[str, Any]: A dictionary containing account information with fields such as:
                - balance: Current account balance
                - equity: Total account value including positions
                - buying_power: Available funds for trading
                - etc.
        """
        pass

    def get_account_snapshot(self) -> AccountSnapshot:
        """Broker-agnostic view of this account's cash / equity / buying power.

        CONCRETE ON PURPOSE: an ``@abstractmethod`` here would break every
        existing subclass's instantiation (IBKRAccount, TastyTradeAccount).

        The base implementation reads ``get_account_info()`` TOLERANTLY, in the
        manner of ``MarketExpertInterface._get_actual_available_balance``
        (MarketExpertInterface.py:815): the return may be a pydantic object
        (Alpaca ``TradeAccount``), a dict (IBKR, TastyTrade) or ``None`` (Alpaca
        auth failure), so every field is probed with a
        ``obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)``
        helper and coerced with ``float()`` (Alpaca ships them as STRINGS).
        Alpaca and TastyTrade override this properly.

        NEVER fabricates a number: a field the broker did not supply is left as
        ``None`` and the caller must raise rather than substitute a default
        (platform rule: no fallback values for prices/balances/quantities).

        Two AccountSnapshot contract rules are enforced HERE so no adapter has to
        remember them (TastyTrade breaks both if left to itself):

          * ``equity`` and ``net_liquidation`` are mirrored when the broker
            publishes only one of them -- the contract says a broker with a
            single number MUST set both;
          * ``short_market_value`` is forced NEGATIVE, because a broker may
            publish a positive magnitude and gross exposure has to be one
            formula for every broker.

        Neither invents a value: both only act on what the broker did publish.

        Returns:
            AccountSnapshot: populated as far as the broker allows. An
            all-``None`` snapshot is a legitimate "the broker told us nothing"
            result, NOT an error -- it is the caller that must refuse to plan.
        """
        try:
            info = self.get_account_info()
        except Exception as e:
            logger.error(f"Account {self.id}: get_account_info() failed: {e}", exc_info=True)
            info = None

        if info is None:
            return AccountSnapshot()

        def _field(obj: Any, name: str) -> Optional[float]:
            val = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
            if val is None:
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        def _first(*names: str) -> Optional[float]:
            """First of these field names the broker actually publishes."""
            for n in names:
                v = _field(info, n)
                if v is not None:
                    return v
            return None

        multiplier = _first("multiplier", "margin_multiplier")

        # AccountSnapshot's contract: a broker that publishes only ONE of
        # equity / net_liquidation MUST have BOTH set to it. The two chains do not
        # cover the same names (a broker publishing only `portfolio_value` matched
        # the equity chain and left net_liquidation None -- and net_liquidation is
        # the headline total value), so mirror whichever one was found. Only a hole
        # is filled: where the broker publishes both they legitimately diverge.
        equity = _first("equity", "net_liquidating_value", "portfolio_value")
        net_liquidation = _first("net_liquidation", "net_liquidating_value", "equity")
        if equity is None:
            equity = net_liquidation
        elif net_liquidation is None:
            net_liquidation = equity

        # short_market_value is NEGATIVE while shorts are held (the Alpaca
        # convention, so gross exposure is one formula everywhere). A broker that
        # publishes a positive MAGNITUDE instead -- TastyTrade's
        # `short-equity-value` -- is normalised here rather than in every adapter.
        short_market_value = _first("short_market_value")
        if short_market_value is not None and short_market_value > 0:
            short_market_value = -short_market_value

        return AccountSnapshot(
            cash=_first("cash", "cash_balance"),
            equity=equity,
            net_liquidation=net_liquidation,
            buying_power=_first("buying_power", "equity_buying_power", "derivative_buying_power"),
            non_marginable_buying_power=_first("non_marginable_buying_power",
                                               "cash_available_to_withdraw"),
            option_buying_power=_first("options_buying_power", "derivative_buying_power"),
            margin_multiplier=multiplier,
            is_margin_account=bool(multiplier is not None and multiplier > 1.0),
            long_market_value=_first("long_market_value"),
            short_market_value=short_market_value,
            pending_transfer_in=_first("pending_transfer_in"),
            supports_fractional=False,
            raw=dict(info) if isinstance(info, dict) else {},
        )

    def true_equity(self) -> Optional[float]:
        """This account's REAL equity: cash plus positions marked to market, UNCAPPED.

        CONCRETE, and for every real broker it is exactly
        ``get_account_snapshot().equity`` -- a broker publishes one equity and there is
        nothing to un-cap. Overriding it is a simulator's job.

        WHY THE SEAM EXISTS (review finding, 2026-09-01). ``BacktestAccount`` may be run
        under a fixed-notional equity cap, and every money accessor it publishes is deliberately
        clamped to ``deployed_equity() = min(cap, cash + mark-to-market)`` so that sizing,
        buying power and margin all spend the capped dollars. That clamp is ONE-SIDED: it
        compresses peaks and never troughs. A drawdown measured on it is therefore not a
        drawdown at all -- a 50k-capped account that goes 100k -> 64k, a true -36%, reads
        50k -> 50k and 0.0%, so a risk breaker built on the capped figure never fires in a
        backtest and fires live. The backtest's equity-cap module states the same rule for the metrics
        ("feeding the capped figure into scoring would report zero P&L for every period
        spent above the cap") and ships ``capped_drawdown_curve`` for exactly that reason.

        TWO QUESTIONS, TWO ANSWERS, and callers must not confuse them:

          * *how many dollars may I deploy?* -> ``get_account_snapshot().equity``, the
            capped seam. Sizing rails (``max_deployment_pct``, ``max_notional_leverage``)
            keep reading it: a sizer must respect the cap.
          * *how much have I actually lost from my peak?* -> this. The drawdown breaker
            reads it, in both runtimes, through one shared function
            (``OptionRiskManagement.update_sleeve_breaker``). The runtime difference lives
            HERE, in the account's honest answer, not in forked breaker logic.

        ``None`` means UNKNOWN and never zero, exactly as on ``AccountSnapshot``: a
        fabricated 0.0 is a measured 100% drawdown.
        """
        return self.get_account_snapshot().equity

    # ------------------------------------------------------------------
    # MARGIN / LEVERAGE.  Design: docs/plans/2026-09-08-margin-trading-design.md
    # ------------------------------------------------------------------
    # The two ``_from(snapshot)`` helpers below exist because the tradable-balance
    # path takes ONE snapshot and derives BOTH figures from it: multiplier and
    # buying power must describe the same broker instant (they are compared against
    # each other), and TastyTrade's snapshot is an UNCACHED REST call, so calling
    # the two public accessors separately would cost three round trips per read.
    #
    # CONSEQUENCE FOR OVERRIDERS: an adapter that answers the PUBLIC accessor with a
    # constant instead of a snapshot field is NOT consulted by the tradable-balance
    # path -- it would RAISE here on the unpublished figure instead. Loudly, not
    # silently; an adapter that needs to be heard here publishes the figure on its
    # snapshot (or overrides these helpers), never the accessor alone. BacktestAccount
    # used to override the accessor and now publishes multiplier 1.0 in
    # get_account_info() for exactly this reason.
    #
    # The OPTION path is the same shape for the same reason: it reads
    # ``snapshot.option_buying_power`` off the snapshot it already took, so an adapter
    # that overrides ``get_option_buying_power()`` without publishing the field is
    # likewise not consulted. (The option MULTIPLIER is the exception: it is a platform
    # constant, not a snapshot field, so ``get_option_margin_multiplier()`` IS called.)
    def _stock_multiplier_from(self, snapshot: AccountSnapshot) -> float:
        """``get_stock_margin_multiplier``'s body, against a snapshot already taken."""
        multiplier = snapshot.margin_multiplier
        value = None if multiplier is None else float(multiplier)
        # 0 or negative is not a leverage figure a broker can mean; treated as
        # unpublished so it raises here instead of sizing every order to zero.
        if value is None or value <= 0:
            raise ValueError(
                f"account {self.id} ({type(self).__name__}) published no usable stock margin "
                f"multiplier ({multiplier!r}); cannot size with margin")
        # 2026-09-09 review, finding 5: NaN loses every comparison, so it survived the
        # test above AND the min/max in effective_factor_for, which handed back the
        # configured factor -- an unpublished multiplier read as permission to lever.
        if not math.isfinite(value):
            raise ValueError(
                f"account {self.id} ({type(self).__name__}) published a non-finite stock "
                f"margin multiplier ({multiplier!r}); cannot size with it")
        return value

    def _buying_power_from(self, snapshot: AccountSnapshot) -> float:
        """``get_buying_power``'s body, against a snapshot already taken."""
        bp = snapshot.buying_power
        if bp is None:
            raise ValueError(
                f"account {self.id} ({type(self).__name__}) published no buying power")
        value = float(bp)
        # 2026-09-09 review, finding 5. A measured 0.0 IS an answer (a fully deployed
        # account); NaN/inf are not, and the over-exposure ``<`` would lose to a NaN
        # silently -- skipping the check without ever saying it skipped.
        if not math.isfinite(value):
            raise ValueError(
                f"account {self.id} ({type(self).__name__}) published a non-finite buying "
                f"power ({bp!r}); cannot size with it")
        return value

    def get_stock_margin_multiplier(self) -> float:
        """The broker's stock leverage: dollars of buying power per dollar of equity.

        Alpaca publishes it as ``TradeAccount.multiplier``; TastyTrade derives 2.0/1.0
        from ``margin_or_cash``; the backtest account publishes 1.0. RAISES when the
        broker published none (IBKR): this number scales position sizes, and a guessed
        multiplier is a guessed order.
        """
        return self._stock_multiplier_from(self.get_account_snapshot())

    def get_option_margin_multiplier(self) -> float:
        """The broker's OPTION leverage. Base default 1.0: long options are cash-settled
        at every supported broker. An adapter overrides only with a real broker figure."""
        return 1.0

    def get_buying_power(self) -> float:
        """The broker's REMAINING stock buying power. RAISES when unpublished.

        Same reason as the multiplier: this caps what may still be deployed, and a
        fabricated cap is a fabricated order.
        """
        return self._buying_power_from(self.get_account_snapshot())

    def get_option_buying_power(self) -> Optional[float]:
        """The broker's remaining OPTION buying power, or ``None`` when unpublished.

        ``None`` is allowed here (unlike ``get_buying_power``) because its only
        consumer is the over-exposure WARNING, which skips itself and says so.
        """
        return self.get_account_snapshot().option_buying_power

    def _margin_enabled(self) -> bool:
        """The per-account leverage switch.

        ``get_setting_with_interface_default`` and NOT ``settings.get(key, default)``:
        the settings property seeds every declared key to None, so a plain ``.get``
        default would never apply. ``coerce_bool`` because a bool setting can come back
        from the table spelled ``"1"`` / ``"true"`` -- the deploy-parity trap that
        silently disabled thirteen live genes.
        """
        return coerce_bool(self.get_setting_with_interface_default(
            "margin_enabled", log_warning=False))

    def _margin_factor(self) -> float:
        """The stored exposure ceiling, validated by the SAME function the settings
        dialog validates with, so reader and writer can never disagree about what is
        a legal factor. RAISES rather than clamping: a bad stored value is a bug to
        surface, not a number to guess at."""
        raw = self.get_setting_with_interface_default("margin_factor", log_warning=False)
        err = margin_factor_error(raw)
        if err:
            raise ValueError(f"account {self.id}: {err}")
        return float(raw)

    def _plain_balance(self) -> float:
        """The sizing balance -- ``get_balance()`` (EQUITY at every live broker), refusing the
        unknown. Margin off, and the margin path's first step, share this: a fabricated balance
        is a fabricated order size. ``BacktestAccount`` overrides it with its deployed equity (its
        ``get_balance()`` is cash), so every reader of this seam -- the classic RM's virtual
        balance, the option buying-power gate, the margin ceiling -- sees the same quantity in a
        backtest as live."""
        balance = self.get_balance()
        if balance is None:
            raise ValueError(
                f"account {self.id} ({type(self).__name__}): balance unavailable")
        value = float(balance)
        # 2026-09-09 review, finding 5: unknown is None OR non-finite, never a number
        # to size with -- with margin off this figure IS the tradable balance.
        if not math.isfinite(value):
            raise ValueError(
                f"account {self.id} ({type(self).__name__}) published a non-finite balance "
                f"({balance!r}); cannot size with it")
        return value

    def _effective_factor(self, *, asset: str, balance: float, multiplier: float,
                          remaining_bp: Optional[float]) -> float:
        """min(margin_factor, broker multiplier) for this asset class, with the
        non-marginable and over-exposure diagnostics. Margin is known to be ON here.

        Takes the broker figures as ARGUMENTS and never reads the snapshot itself: its
        caller has already taken exactly one (see ``_stock_multiplier_from``).
        ``remaining_bp is None`` means the broker published no buying power for this
        asset class -- its only consumer is the over-exposure warning, which then skips
        itself and says so.
        """
        factor = self._margin_factor()
        if multiplier <= 1.0:
            if asset == "stock":
                # An anomaly worth a WARNING: margin was enabled on an account the broker
                # will not lend against (a cash account), so the factor scales nothing.
                #
                # LATCHED to once per account instance, because this is a STANDING
                # misconfiguration, not an event: nothing about it changes between calls,
                # and this path is walked once per order per bar (get_virtual_balance ->
                # get_tradable_balance), so a backtest configured with margin_enabled=True
                # on an unlevered account would emit the identical line tens of thousands
                # of times and bury every other warning in the run. The first occurrence
                # is the one an operator needs; the rest stay at DEBUG so the condition is
                # still observable when someone goes looking for it.
                #
                # getattr with a default rather than an __init__ attribute: the account
                # interfaces are subclassed widely (and instantiated bare with
                # object.__new__ in tests), so an __init__ that every subclass must call
                # is a fragility this diagnostic does not warrant.
                message = (
                    f"[Account {self.id}] margin_enabled but the broker reports a non-marginable "
                    f"{asset} account (multiplier {multiplier:g}); tradable {asset} balance stays at "
                    f"the balance ${balance:,.2f}")
                if getattr(self, "_non_marginable_warned", False):
                    logger.debug(message)
                else:
                    self._non_marginable_warned = True
                    logger.warning(message)
            else:
                # NOT an anomaly: 1.0 is the platform's OWN option default -- long options
                # are cash-settled at every supported broker and no adapter overrides
                # get_option_margin_multiplier -- so this is the normal option path, and a
                # warning here would cry broker anomaly on every single option call.
                logger.debug(
                    f"[Account {self.id}] options are cash-settled here (option multiplier "
                    f"{multiplier:g}); tradable option balance stays at the balance "
                    f"${balance:,.2f}")
            return 1.0
        # NO over-exposure test here any more (2026-09-10 review, finding 4). It compared
        # remaining broker buying power against balance x (multiplier - factor), which
        # assumes BP == balance x multiplier - gross exposure. That does not hold at
        # Alpaca, which publishes DAY-TRADING buying power: on $2,004 of equity it reports
        # multiplier 4, so the threshold was ~$4,409 -- above any buying power the account
        # could ever have -- and the warning fired 1,139 times in one session while the
        # MEASURED gross exposure ($1,703) sat comfortably under the $3,607 ceiling. The
        # warning now lives in ``_stock_exposure_breakdown``, which compares the ceiling
        # against exposure the broker actually marks instead of inferring it from BP.
        #
        # What remains worth saying here is whether the broker's own figure is usable at
        # all (2026-09-09 review, finding 5 follow-up): an ABSENT figure is a published
        # fact and stays DEBUG, a NON-FINITE one is a broker anomaly. The stock path never
        # reaches either branch (``_buying_power_from`` raises first) -- this guards the
        # OPTION path, which reads ``snapshot.option_buying_power`` raw because None is
        # legal there.
        if remaining_bp is None:
            logger.debug(f"[Account {self.id}] no {asset} buying power published")
        elif not math.isfinite(remaining_bp):
            logger.warning(f"[Account {self.id}] non-finite {asset} buying power "
                           f"({remaining_bp!r}); the broker's figure is unusable")
        return effective_factor_for(factor, multiplier)

    def _tradable_balance(self, *, asset: str, balance: float, multiplier: float,
                          remaining_bp: Optional[float]) -> float:
        """The margin-on branch shared by stock and options: balance x the factor."""
        return float(balance) * self._effective_factor(
            asset=asset, balance=balance, multiplier=multiplier, remaining_bp=remaining_bp)

    def effective_margin_factor(self) -> float:
        """tradable STOCK balance / balance: 1.0 with margin off (no snapshot read),
        else min(margin_factor, broker stock multiplier), 1.0 on a cash account.

        For callers that must SCALE a figure they already hold rather than replace it:
        the position-size cap keeps its equity denominator and multiplies by this
        (so a backtest, where balance is spendable cash by design, stays byte-identical
        with margin off), and the live-trades page divides a position's value by it to
        show the capital it actually consumes. Same reads and same diagnostics as
        ``get_tradable_balance``.
        """
        if not self._margin_enabled():
            return 1.0
        return self.effective_margin_factor_from(self.get_account_snapshot())

    def effective_margin_factor_from(self, snapshot: AccountSnapshot) -> float:
        """``effective_margin_factor()`` for a caller that already holds a snapshot, so
        the multiplier and the figure being scaled come from the SAME broker instant and
        TastyTrade (uncached snapshot) pays no second round trip. Margin off -> 1.0
        without reading the snapshot's fields."""
        if not self._margin_enabled():
            return 1.0
        balance = self._plain_balance()
        return self._effective_factor(asset="stock", balance=balance,
                                      multiplier=self._stock_multiplier_from(snapshot),
                                      remaining_bp=self._buying_power_from(snapshot))

    def get_tradable_balance(self) -> float:
        """What this account's experts may deploy in STOCK, in dollars.

        margin off: ``get_balance()``, and the broker snapshot is not read at all.
        margin on: balance x min(margin_factor, broker stock multiplier). Remaining
        broker buying power is NOT subtracted here -- the expert's own
        ``get_available_balance`` subtracts its positions and clamps to broker BP --
        it is only read for the over-exposure WARNING.

        ONE snapshot read per call (multiplier and buying power from the same broker
        instant; TastyTrade's snapshot is an uncached REST call).

        RAISES (never returns a guess) when balance, multiplier or buying power is
        unknown with margin on, or the stored margin_factor is invalid.
        """
        if not self._margin_enabled():
            return self._plain_balance()
        return self._stock_capital_from_snapshot().tradable

    def get_tradable_equity(self) -> float:
        """What this account is WORTH in stock-deployment dollars: equity (cash plus
        positions marked to market) with margin applied exactly as ``get_tradable_balance``
        applies it.

        For a sizer of a TARGET BOOK ("this name is w% of what I own"), which is a different
        question from ``get_tradable_balance``'s "what may I still spend". At every live
        broker the two are the same number (``get_balance()`` is equity there); on the
        backtest account ``get_balance()`` is CASH, but its sizing balance (``_plain_balance``)
        is its deployed equity since finding 6 was fixed (2026-10-07), so they agree there too.
        ``get_account_snapshot().equity`` means cash + marks in BOTH runtimes -- the backtest
        publishes its (equity-cap-clamped) ``deployed_equity()`` there -- which is why this
        reads it.

        RAISES ``ValueError`` when the equity is unpublished or non-finite: unknown is never
        zero and never the cash figure.

        RESILIENCE, compared with ``get_balance`` (review 2026-09-29). Alpaca's ``get_balance``
        retries a failed read once after 10 s and then serves its last cached figure. A failed
        snapshot read publishes no equity (Alpaca returns an all-None snapshot and does not
        cache it), so this gives the broker the SAME second chance -- one re-read after
        ``_EQUITY_RETRY_DELAY_S`` -- but deliberately NOT the stale-cache fallback: this figure
        sizes a whole target book, and a book sized on a number the broker no longer confirms
        is the fabricated value the platform refuses ("no fallbacks for balances"). A read that
        fails twice raises; the rebalance then fails loudly and can be re-run. A NON-FINITE
        equity is not retried: that is a figure the broker did publish, and it is wrong.
        """
        if not self._margin_enabled():
            snapshot = self.get_account_snapshot()
            if self._equity_unpublished(snapshot):
                self._wait_before_equity_retry()
                snapshot = self.get_account_snapshot()
            return self._finite_equity(snapshot)
        # Margin on: a failed read also leaves the multiplier/buying power unpublished, which
        # the capital reader refuses (ValueError) before the equity is even looked at. Either
        # way it is the same failed read and gets the same single retry; the retry's own
        # refusal propagates.
        try:
            capital = self._stock_capital_from_snapshot()
            failed = self._equity_unpublished(capital.snapshot)
        except ValueError as e:
            logger.warning(f"account {self.id} ({type(self).__name__}): stock capital "
                           f"unreadable ({e})")
            failed = True
        if failed:
            self._wait_before_equity_retry()
            capital = self._stock_capital_from_snapshot()
        return self._finite_equity(capital.snapshot) * capital.effective_factor

    #: Seconds ``get_tradable_equity`` waits before re-reading a snapshot that published no
    #: equity -- the same pause ``AlpacaAccount.get_balance`` takes before its one retry.
    _EQUITY_RETRY_DELAY_S = 10.0

    @staticmethod
    def _equity_unpublished(snapshot: AccountSnapshot) -> bool:
        return snapshot is None or snapshot.equity is None

    def _wait_before_equity_retry(self) -> None:
        logger.warning(
            f"account {self.id} ({type(self).__name__}): the account snapshot published no "
            f"equity; re-reading once in {self._EQUITY_RETRY_DELAY_S:.0f}s")
        time.sleep(self._EQUITY_RETRY_DELAY_S)

    def _finite_equity(self, snapshot: AccountSnapshot) -> float:
        equity = None if snapshot is None else snapshot.equity
        if equity is None:
            raise ValueError(f"account {self.id} ({type(self).__name__}) published no equity")
        value = float(equity)
        if not math.isfinite(value):
            raise ValueError(f"account {self.id} ({type(self).__name__}) published a "
                             f"non-finite equity ({equity!r}); cannot size with it")
        return value

    def _stock_capital_from_snapshot(self) -> StockCapital:
        """Balance, snapshot, effective factor and tradable balance, from ONE snapshot.

        Margin is known to be ON here. Shared by ``get_tradable_balance`` and the exposure
        ceiling so that the CEILING and the GROSS EXPOSURE it is measured against come from
        the SAME broker instant: TastyTrade's snapshot is an uncached REST call, so a second
        read is both a round trip and, strictly, a different account.

        The balance is read FIRST: an account that cannot say what it holds must refuse
        without spending a broker round trip to be told a multiplier it cannot use.
        """
        balance = self._plain_balance()
        snapshot = self.get_account_snapshot()
        multiplier = self._stock_multiplier_from(snapshot)
        buying_power = self._buying_power_from(snapshot)
        factor = self._effective_factor(
            asset="stock", balance=balance, multiplier=multiplier,
            remaining_bp=buying_power)
        return StockCapital(balance=balance, snapshot=snapshot, effective_factor=factor,
                            tradable=balance * factor, multiplier=multiplier,
                            buying_power=buying_power)

    def _gross_stock_exposure_from(self, snapshot: AccountSnapshot) -> float:
        """long + |short| market value: TOTAL marked exposure, in dollars.

        DESPITE THE NAME, this is not equity-only. The ceiling is on how much of ONE pot
        of equity the account has deployed, and an option position is marked against that
        same pot: an account can be at its limit with no shares at all. Options size their
        ORDERS from their own sleeve (``get_option_tradable_balance``, with the option
        multiplier), but they consume the same capital, so they belong in the gross.
        Alpaca's ``long_market_value``/``short_market_value`` already include derivatives;
        TastyTrade's adapter sums ``*_equity_value`` and ``*_derivative_value`` to match,
        so the figure means the same thing at every broker.

        ``abs`` and not a subtraction: ``short_market_value`` is NEGATIVE while shorts are
        held (the AccountSnapshot contract; TastyTrade's adapter negates its positive
        magnitude to match). A short is EXPOSURE, so it ADDS to the gross -- netting it off
        would let a hedged book lever without limit.

        RAISES when either figure is unpublished or non-finite: a guessed exposure is a
        guessed ceiling, and this is the number a refusal is decided on. IBKR publishes
        neither market value -- and no margin multiplier either, so with margin on
        ``_stock_multiplier_from`` refuses one step earlier and this is never reached.
        Margin on IBKR is the documented unsupported path, and it fails at the multiplier,
        not here (pinned: test_stock_exposure_gate, the IBKR-shaped snapshot).
        """
        long_mv, short_mv = snapshot.long_market_value, snapshot.short_market_value
        if long_mv is None or short_mv is None:
            raise ValueError(
                f"account {self.id} ({type(self).__name__}) published no long/short market "
                f"value (long={long_mv!r}, short={short_mv!r}); cannot measure exposure")
        long_value, short_value = float(long_mv), float(short_mv)
        if not math.isfinite(long_value) or not math.isfinite(short_value):
            raise ValueError(
                f"account {self.id} ({type(self).__name__}) published a non-finite market "
                f"value (long={long_mv!r}, short={short_mv!r}); cannot measure exposure")
        return long_value + abs(short_value)

    def get_broker_order_remaining_quantity(self, order) -> Optional[float]:
        """The quantity the BROKER still has working on ``order``; ``None`` when unreadable.

        The local orders table is refreshed on a schedule, so between a fill and the next
        ``refresh_orders()`` a row keeps its pre-fill status and a NULL ``filled_qty`` while
        the broker has ALREADY marked the shares into ``long_market_value``. The exposure
        ceiling reads both figures, so those same shares were counted twice -- once in the
        gross, once in the pending total -- and the headroom collapsed. Production,
        2026-09-10: NAVN/TTAN/CHWY (about $955) filled at 15:32:23-30, headroom read $29.02
        at 15:32:34 and two funded entries (SAIL, AVAV) were refused; eight seconds after
        the order refresh the same account reported $942.69 with no pending entries.

        Asking the BROKER what is still working removes the double count at its source.
        This is a single-order read through the adapter's existing ``get_order`` wrapper --
        no second SDK call site -- and it is called only for orders that would otherwise be
        counted, of which a live account has a handful at a time.

        Returns:
            The unfilled quantity the broker reports (0.0 once the order is filled or
            terminal at the broker), or ``None`` when the broker's view cannot be read --
            the order is unknown to it, the fetch failed, or the figures it published are
            not usable. ``None`` is never "nothing is working": the caller falls back to
            the LOCAL remaining quantity, which over- rather than under-states exposure.
        """
        broker_order_id = order.broker_order_id
        if not broker_order_id:
            return None
        broker_order = self.get_order(broker_order_id)
        if broker_order is None:
            # Both live adapters log the broker error themselves and return None.
            return None
        status = getattr(broker_order, "status", None)
        if status in (OrderStatus.FILLED,) or status in OrderStatus.get_terminal_statuses():
            return 0.0
        if status not in WORKING_ORDER_STATUSES:
            # UNKNOWN (an unparseable broker status) lands here. Reading it as "done"
            # would drop real exposure from the total, so it is an unreadable answer.
            return None
        quantity = getattr(broker_order, "quantity", None)
        filled = getattr(broker_order, "filled_qty", None)
        if quantity is None:
            return None
        try:
            # A broker that publishes no fill figure for a working order has told us
            # nothing about it; the whole quantity is still the conservative reading.
            quantity = float(quantity)
            filled = 0.0 if filled is None else float(filled)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(quantity) or not math.isfinite(filled):
            return None
        return max(quantity - filled, 0.0)

    def _pending_stock_entry_notional(self, exclude_order_id: Optional[int] = None) -> float:
        """Notional of this account's BROKER-WORKING stock ENTRY orders, in dollars.

        Exposure the broker has not marked yet but is committed to: an unfilled entry is
        already at the exchange, so a ceiling that ignored it would admit a second entry
        for the same room and be breached the moment both fill.

        An order counts when ALL of these hold:
          * it carries a ``broker_order_id`` -- it was actually sent;
          * its status is in ``WORKING_ORDER_STATUSES`` (see that constant);
          * it has no ``depends_on_order`` -- a protective TP/SL leg REDUCES a position, it
            never opens one;
          * it is not an option order (options size against the option sleeve, which has
            its own multiplier and its own tradable balance);
          * its side equals ``Transaction.side`` -- a same-side order ADDS to the position,
            an opposite-side one reduces it. ``Transaction.side`` and NOT the entry order's
            side, so that this and ``AccountInterface._validate_account_exposure`` decide
            "same side" from ONE field: two sources for one question is how a gate and its
            budget come to disagree about which orders they are counting.
        Only the REMAINING quantity counts: the filled part is already in the market value,
        and "remaining" is asked of the BROKER
        (``get_broker_order_remaining_quantity``) rather than read off the local row --
        see the note at that call for the double count this closes.

        ``exclude_order_id`` drops one row: the order currently being validated. A BRAND-NEW
        entry is not in the table yet (``submit_order`` validates before ``add_instance``),
        so this matters on the RE-SUBMIT path -- a wash-trade-locked or retried order whose
        row already exists and would otherwise be charged against itself.

        Priced at ``limit_price`` when the order has one, else the current quote. A missing
        or non-positive quote RAISES rather than fabricating a notional -- the alternative
        is a silently understated pending total, i.e. a ceiling that fails open.
        """
        from ba2_common.core.trade_store import get_or_none, orders_where
        from ba2_common.core.models import Transaction

        total = 0.0
        # Status and depends_on_order are pushed into the query rather than filtered in
        # Python: live, this runs per sizing decision against an orders table that holds
        # every order the account has EVER placed, and ``status`` is indexed, so the
        # ``IN (...)`` alone removes almost all of that history. ``account_id`` and
        # ``depends_on_order`` are NOT indexed and are applied as a scan of what is left;
        # adding indexes for this would be a migration, not a docstring, and the working
        # set is small enough that it is not warranted. The remaining predicates need the
        # order's transaction, so they stay in Python.
        candidates = orders_where(account_id=self.id, statuses=WORKING_ORDER_STATUSES,
                                  depends_on_order=None)
        for order in candidates:
            if exclude_order_id is not None and order.id == exclude_order_id:
                continue
            if not order.broker_order_id:
                continue
            # Same option discrimination as MarketExpertInterface._calculate_used_balance
            # (a multiplier other than 1), widened by the explicit asset_class the models
            # grew later -- either tell is enough.
            if (order.asset_class == AssetClass.OPTION
                    or (order.multiplier is not None and order.multiplier != 1)):
                continue
            if order.transaction_id is None:
                # Entries always get a Transaction (_handle_transaction_requirements);
                # only an untracked CLOSING order reaches the broker without one, and a
                # closing order adds no exposure.
                logger.debug(
                    f"[Account {self.id}] working order {order.id} ({order.symbol}) has no "
                    f"transaction; not counted as a pending entry (untracked close)")
                continue
            transaction = get_or_none(Transaction, order.transaction_id)
            if transaction is None:
                logger.warning(
                    f"[Account {self.id}] working order {order.id} ({order.symbol}) points at "
                    f"transaction {order.transaction_id}, which does not exist; counting it as "
                    f"a pending ENTRY (the conservative reading -- it can only reduce headroom)")
            elif transaction.side != order.side:
                continue

            filled = 0.0 if order.filled_qty is None else float(order.filled_qty)
            quantity = float(order.quantity)
            if (not math.isfinite(quantity) or not math.isfinite(filled)
                    or quantity < 0 or filled < 0):
                raise ValueError(
                    f"account {self.id}: invalid quantities for working order {order.id} "
                    f"(quantity={quantity!r}, filled={filled!r}); cannot measure pending exposure")
            remaining = quantity - filled
            if remaining <= 0:
                continue

            # RECONCILE against the broker before counting. The local row is only as fresh
            # as the last refresh_orders(), and a market order fills in milliseconds: its
            # shares are in the snapshot's market value (counted in the gross) while this
            # row still says PENDING_NEW with a NULL filled_qty. Counting the local figure
            # then charges the SAME shares twice and the headroom collapses -- the
            # 2026-09-10 double count that refused two funded entries. refresh_orders() is
            # deliberately NOT called here: it has side effects, and this is a read.
            broker_remaining = self.get_broker_order_remaining_quantity(order)
            if broker_remaining is None:
                logger.warning(
                    f"[Account {self.id}] could not read the broker's view of working order "
                    f"{order.id} ({order.symbol}, broker id {order.broker_order_id}); "
                    f"counting the LOCAL remaining {remaining:g} against the exposure "
                    f"ceiling. That over-states exposure if it has since filled, which "
                    f"refuses an entry rather than over-exposing the account.")
            else:
                remaining = broker_remaining
                if remaining <= 0:
                    logger.debug(
                        f"[Account {self.id}] working order {order.id} ({order.symbol}) is "
                        f"already filled or done at the broker; its exposure is in the "
                        f"market value, not the pending total")
                    continue

            price = order.limit_price
            if price is None:
                price = self.get_instrument_current_price(order.symbol)
            if price is None or not math.isfinite(float(price)) or price <= 0:
                raise ValueError(
                    f"account {self.id}: no usable price for working order {order.id} "
                    f"({order.symbol}, got {price!r}); cannot measure pending exposure")
            total += remaining * float(price)
        return total

    def _stock_exposure_breakdown(self, exclude_order_id: Optional[int] = None
                                  ) -> Optional[StockExposure]:
        """Every term of the stock-exposure ceiling, or ``None`` with margin OFF.

        ``None`` -- and no snapshot read, no order query -- is the whole margin-off
        contract: backtests run with ``margin_enabled`` False, so this feature cannot
        reach them and their results are unchanged BY CONSTRUCTION.
        """
        if not self._margin_enabled():
            return None
        # Attribute access, not a 4-tuple unpack: StockCapital grew two fields for
        # describe_capital, and a positional unpack is exactly how that swaps a
        # multiplier in for a ceiling without a single test noticing.
        capital = self._stock_capital_from_snapshot()
        gross = self._gross_stock_exposure_from(capital.snapshot)
        pending = self._pending_stock_entry_notional(exclude_order_id)
        ceiling = capital.tradable
        headroom = stock_exposure_headroom(ceiling, gross, pending)
        self._report_over_exposure(ceiling=ceiling, gross=gross, pending=pending,
                                   headroom=headroom)
        return StockExposure(
            balance=capital.balance, effective_factor=capital.effective_factor,
            ceiling=ceiling, gross=gross, pending=pending, headroom=headroom,
            multiplier=capital.multiplier, buying_power=capital.buying_power)

    def _report_over_exposure(self, *, ceiling: float, gross: float, pending: float,
                              headroom: float) -> None:
        """Say ONCE, per account, that this account has passed its own stock-exposure
        ceiling -- and once again when it comes back under.

        MEASURED, not inferred: ``gross`` is what the BROKER marks and ``pending`` is what
        this account's working entries will add, which is exactly what a refusal is decided
        on. The old warning guessed exposure from remaining buying power and was wrong at
        every broker that publishes intraday BP (2026-09-10 review, finding 4).

        LATCHED because this runs on every sizing read: an account sitting at its ceiling
        would otherwise repeat the identical line hundreds of times a session (1,139
        yesterday) and bury everything else. The state CHANGE is the event -- crossing is a
        WARNING, staying over is DEBUG, and coming back under is an INFO so the recovery is
        visible without going looking for it.

        ``getattr`` with a default rather than an ``__init__`` attribute, matching the
        non-marginable warning above: the account interfaces are subclassed widely and are
        instantiated bare in tests.
        """
        over = headroom < 0                      # i.e. gross + pending > ceiling
        was_over = getattr(self, "_over_exposed", False)
        if over:
            message = (
                f"[Account {self.id}] stock exposure is past the margin ceiling: gross "
                f"${gross:,.2f} + pending ${pending:,.2f} > ceiling ${ceiling:,.2f} "
                f"(balance x the effective margin factor), i.e. ${-headroom:,.2f} over. "
                f"New entries are refused until it comes back under.")
            if was_over:
                logger.debug(message)
            else:
                self._over_exposed = True
                logger.warning(message)
        elif was_over:
            self._over_exposed = False
            logger.info(
                f"[Account {self.id}] stock exposure is back under the margin ceiling: "
                f"gross ${gross:,.2f} + pending ${pending:,.2f} against ceiling "
                f"${ceiling:,.2f}, leaving ${headroom:,.2f} of headroom.")

    def get_stock_exposure_headroom(self, exclude_order_id: Optional[int] = None
                                    ) -> Optional[float]:
        """Dollars of STOCK exposure this account may still add, or ``None`` with margin off.

        ``ceiling - gross - pending``: the tradable balance (balance x effective factor)
        minus what the broker already marks, minus what this account's working entry orders
        will add. Negative when the account is past its ceiling.

        This is the ONLY figure that enforces the design's "at most balance x margin_factor"
        at the ACCOUNT level. Every other budget in the platform is per-expert virtual
        bookkeeping, which by construction cannot see other experts, manual trades or the
        difference between a position's cost and its mark.

        ``None`` means "no ceiling applies" (margin off), never "unknown": an unknown
        exposure RAISES ``ValueError``, and both callers turn that into a refusal.
        """
        breakdown = self._stock_exposure_breakdown(exclude_order_id)
        return None if breakdown is None else breakdown.headroom

    def describe_capital(self) -> Dict[str, Any]:
        """How this account's RAW EQUITY becomes the capital its experts may deploy.

        Every term of ``balance -> tradable balance``, from ONE broker snapshot, so a
        sizing decision can be read back as arithmetic instead of reverse-engineered
        from an order quantity. The mapping an operator needs is
        ``tradable_balance == balance x effective_factor``, with
        ``effective_factor == min(margin_factor, broker_multiplier)`` -- i.e. the
        equivalent UNLEVERED account is one funded with ``tradable_balance``.

        Keys (all dollars unless named otherwise):
          account_id, balance, margin_enabled, margin_factor (the stored setting),
          broker_multiplier (what the broker will actually lend),
          effective_factor, tradable_balance, broker_buying_power,
          gross_exposure, pending_entries, headroom.

        MARGIN OFF returns ``balance``, ``effective_factor 1.0``,
        ``tradable_balance == balance`` and None for every margin-only term, WITHOUT
        reading the snapshot, the ``margin_factor`` setting or the order store. That is
        the whole backtest contract: a description of a margin-off account costs exactly
        one ``get_balance()``, so nothing here can perturb (or slow) a backtest.

        RAISES ``ValueError`` for the same unknowns ``get_tradable_balance`` /
        ``get_stock_exposure_headroom`` raise on (unpublished or non-finite balance,
        multiplier, buying power or market values; an invalid stored factor). A
        DESCRIPTION of capital that guesses a term is worse than no description --
        ``MarketExpertInterface.describe_capital_mapping`` is the caller, and it turns
        the refusal into a logged ``error`` entry rather than a plausible dict.
        """
        if not self._margin_enabled():
            balance = self._plain_balance()
            return {
                "account_id": self.id,
                "balance": balance,
                "margin_enabled": False,
                "margin_factor": None,
                "broker_multiplier": None,
                "effective_factor": 1.0,
                "tradable_balance": balance,
                "broker_buying_power": None,
                "gross_exposure": None,
                "pending_entries": None,
                "headroom": None,
            }
        # ONE snapshot and one order query, shared with the ceiling: the multiplier,
        # the buying power and the market values the factor is judged against must
        # describe the same broker instant.
        exposure = self._stock_exposure_breakdown()
        return {
            "account_id": self.id,
            "balance": exposure.balance,
            "margin_enabled": True,
            "margin_factor": self._margin_factor(),   # a settings read; no round trip
            "broker_multiplier": exposure.multiplier,
            "effective_factor": exposure.effective_factor,
            "tradable_balance": exposure.ceiling,
            "broker_buying_power": exposure.buying_power,
            "gross_exposure": exposure.gross,
            "pending_entries": exposure.pending,
            "headroom": exposure.headroom,
        }

    def get_option_tradable_balance(self) -> float:
        """Same as ``get_tradable_balance`` for OPTIONS, with the option multiplier.

        Three option figures exist and must not be confused: the broker's raw
        ``get_option_buying_power()`` (may be None), THIS (balance x the option
        leverage, the base every option sleeve sizes from), and
        ``OptionsAccountInterface.available_option_buying_power()`` (this minus the
        platform's option reserve pool). Stock and option tradable balances are
        views of ONE pot of equity; the split between stock and option experts is
        governed by their virtual_equity_pct, exactly as before margin existed.

        Option buying power may be unpublished: then the warning is skipped (DEBUG).

        NO SNAPSHOT AT THE 1.0 MULTIPLIER, which is every supported broker today: the
        option factor is then 1.0 whatever the buying power says, and the only consumer
        of ``remaining_bp`` is the over-exposure warning that ``_effective_factor``
        returns before ever reaching. Taking one anyway cost TastyTrade an uncached REST
        round trip per option sizing call to feed a number nothing read.
        """
        if not self._margin_enabled():
            return self._plain_balance()
        balance = self._plain_balance()          # before the snapshot; see get_tradable_balance
        multiplier = self.get_option_margin_multiplier()
        if multiplier <= 1.0:
            return self._tradable_balance(
                asset="option", balance=balance, multiplier=multiplier,
                remaining_bp=None)
        snapshot = self.get_account_snapshot()
        return self._tradable_balance(
            asset="option", balance=balance, multiplier=multiplier,
            remaining_bp=snapshot.option_buying_power)

    def get_cash_transfers(
        self,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[CashTransfer]:
        """Cash movements (deposits, withdrawals, dividends) over a date window.

        CONCRETE, returns ``[]`` by default so no existing broker breaks. Alpaca
        overrides it from the ``CSD``/``CSW`` activity endpoint that
        ``get_balance_history`` already calls inline (AlpacaAccount.py:4376-4382)
        plus the existing ``get_dividends()``; TastyTrade from
        ``get_history(types=["Money Movement"], page_offset=None)``.

        ``CashTransfer.external_id`` MUST be the broker's own activity id: it is
        the ``(account_id, external_id)`` idempotency key of
        ``portfolio_income_event``, so re-syncing the same window upserts rather
        than duplicating -- exactly as ``OptionActivity`` does.

        Args:
            start_date: inclusive lower bound; ``None`` means "broker default".
                A ``datetime`` is accepted (``date`` is its supertype).
            end_date: inclusive upper bound; ``None`` means "up to now".

        Returns:
            List[CashTransfer]: empty when the broker has none OR when the broker
            does not implement this seam. Unlike ``get_positions()``, this seam
            does NOT distinguish failure from emptiness -- an implementation that
            fails must log the error and return ``[]``.
        """
        return []

    def get_symbol_margin_info(self, symbols: List[str]) -> Dict[str, MarginInfo]:
        """Per-symbol margin / fractionability metadata, for buying-power sizing.

        CONCRETE, returns ``{}`` by default. Alpaca derives each entry from
        ``Asset.marginable``, ``Asset.maintenance_margin_requirement``,
        ``Asset.fractionable``, ``Asset.min_order_size`` and
        ``Asset.min_trade_increment`` combined with ``TradeAccount.multiplier``.

        ``bp_factor = initial_margin_rate * account_multiplier`` -- the dollars of
        buying power one dollar of notional consumes. A fully marginable stock in
        a 2:1 account is ``0.5 * 2 = 1.0``; a non-marginable one is ``1.0 * 2 = 2.0``.

        MIND THE UNITS on the three minimums. ``min_order_size`` and
        ``min_trade_increment`` are SHARE quantities; ``min_fractional_notional``
        is DOLLARS and binds FRACTIONAL orders only. An adapter that publishes a
        money floor as a share count mis-sizes by the price of the symbol, in the
        direction of never trading, and nothing raises. Alpaca has only the share
        minimums; TastyTrade has only the money one (its $5 fractional floor).

        Args:
            symbols: symbols to describe, already normalised (.strip().upper()).

        Returns:
            Dict[str, MarginInfo]: keyed by symbol. A symbol the broker cannot
            describe is OMITTED, never defaulted here -- the caller falls back to
            the conservative ``bp_factor = account multiplier`` (assume no
            leverage), which under-deploys rather than over-committing.
        """
        return {}

    #: How long a MEASURED fractionability answer is reused, in seconds. A day, because a
    #: broker changes a symbol's fractional eligibility rarely and never intraday in
    #: practice, and the sizers ask on every entry. Matches Alpaca's own asset-cache TTL.
    _FRACTIONABLE_CACHE_TTL = 24 * 60 * 60

    #: How long an UNKNOWN (``None``) answer is reused. Short, deliberately: an unknown is
    #: usually a transient lookup failure, and pinning it for a day would size a
    #: fractionable symbol in whole shares until tomorrow. Short rather than zero so a
    #: broker that is down is not re-asked on every order of a 50-symbol batch.
    _FRACTIONABLE_UNKNOWN_TTL = 5 * 60

    def get_fractionable(self, symbols: List[str]) -> Dict[str, Optional[bool]]:
        """Whether the broker trades each symbol in fractional quantities. TRI-STATE.

        ``True`` / ``False`` are the broker SAYING yes or no; ``None`` means it did not
        say. Every requested (normalised) symbol is present in the result, and a caller
        must treat ``None`` exactly as the share grid does -- as whole shares. Never read
        it with ``bool()``: a fabricated ``False`` under-fills a fractionable symbol, and a
        fabricated ``True`` sends a fraction the broker refuses.

        CONCRETE and cached here for every broker, so an adapter only has to answer
        ``get_symbol_margin_info`` -- the one cross-broker channel that already carries
        ``MarginInfo.fractionable`` -- and gets the 24-hour cache for free. An adapter
        with a cheaper or more authoritative source overrides ``_fetch_fractionable``
        (the backtest account does: it reads a file on disk and never touches a network).

        The cache is PER ACCOUNT INSTANCE: fractionability is an answer a specific broker
        gives a specific account (the same ticker is fractionable at Alpaca and not at
        IBKR), and account instances are themselves cached, so a live process asks each
        broker about each symbol at most once a day.

        Args:
            symbols: symbols to describe; blanks dropped, case and whitespace normalised.

        Returns:
            Dict[str, Optional[bool]]: keyed by normalised symbol, one entry per symbol.
        """
        wanted = []
        for raw in symbols or []:
            symbol = (raw or '').strip().upper()
            if symbol and symbol not in wanted:
                wanted.append(symbol)
        if not wanted:
            return {}

        # Built lazily and per instance, never as a class attribute: a dict declared on
        # the CLASS would be one shared cache for every account, so Alpaca's answer about
        # a symbol would be served to TastyTrade.
        cache = self.__dict__.setdefault('_fractionable_cache', {})
        now = time.monotonic()
        out: Dict[str, Optional[bool]] = {}
        stale: List[str] = []
        for symbol in wanted:
            entry = cache.get(symbol)
            if entry is not None:
                fetched_at, answer = entry
                ttl = (self._FRACTIONABLE_CACHE_TTL if answer is not None
                       else self._FRACTIONABLE_UNKNOWN_TTL)
                if now - fetched_at < ttl:
                    out[symbol] = answer
                    continue
            stale.append(symbol)

        if stale:
            try:
                fetched = self._fetch_fractionable(stale)
            except Exception as e:  # noqa: BLE001 -- sizing must degrade to whole shares
                logger.warning(f"Fractionability lookup failed for {len(stale)} symbol(s) "
                               f"on account {getattr(self, 'id', '?')}: {e}; sizing them in "
                               f"whole shares")
                fetched = {}
            for symbol in stale:
                answer = fetched.get(symbol)
                # Only a real bool is an answer. Anything else -- None, a missing key, an
                # adapter returning a truthy string -- is recorded as UNKNOWN.
                if answer is not True and answer is not False:
                    answer = None
                cache[symbol] = (now, answer)
                out[symbol] = answer
        return out

    def is_fractionable(self, symbol: str) -> Optional[bool]:
        """Whether the broker trades ``symbol`` in fractional quantities. TRI-STATE.

        The single-symbol form of ``get_fractionable``, sharing its 24-hour cache. Prefer
        the batch form when sizing several symbols: a cold basket is then one broker
        round-trip instead of one per symbol.
        """
        normalised = (symbol or '').strip().upper()
        if not normalised:
            return None
        return self.get_fractionable([normalised]).get(normalised)

    def _fetch_fractionable(self, symbols: List[str]) -> Dict[str, Optional[bool]]:
        """UNCACHED lookup behind ``get_fractionable``. Override for a better source.

        The default reads ``MarginInfo.fractionable`` off ``get_symbol_margin_info``, which
        every adapter already implements for the allocator. A symbol the broker could not
        describe is simply absent, and ``get_fractionable`` records that as unknown.
        """
        info = self.get_symbol_margin_info(list(symbols)) or {}
        return {symbol: getattr(margin, 'fractionable', None)
                for symbol, margin in info.items()}

    #: Upper bound on how stale a cached market-status answer may be, in seconds.
    #: A CLASS attribute so a bare instance built with object.__new__ (the test
    #: idiom) still has it. Short on purpose: this is a page-level de-duplicator --
    #: the wizard asks once per render -- not a day-level cache. The real
    #: invalidation is the session BOUNDARY below.
    _MARKET_HOURS_CACHE_TTL = 60

    #: ``(asked_at, answer)``. Declared on the CLASS so a bare instance has it, but
    #: only ever REBOUND on the instance -- never mutated in place -- so there is no
    #: shared mutable state between accounts (contrast the per-instance dict in
    #: AlpacaAccount._margin_info_cache, which is built in __init__).
    _market_hours_cache: Optional[Tuple[datetime, MarketHours]] = None

    def get_market_hours(self, *, now: Optional[datetime] = None) -> MarketHours:
        """Whether this account's market is trading, and when that next changes.

        CONCRETE and effectively FINAL: it owns argument validation and the cache.
        **DO NOT OVERRIDE THIS.** Override ``_get_market_hours_impl`` instead --
        the same template/impl split as ``submit_order`` / ``_submit_order_impl``
        (overriding the template with a different shape is what disabled
        IBKRAccount; see IBKRAccount.py:27-40). An adapter that overrides this
        method loses the boundary-expiry cache and, if it then calls
        ``super().get_market_hours()`` from its ``_get_market_hours_impl``,
        recurses forever.

        CACHING. An entry is reused only while BOTH hold: it is younger than
        ``_MARKET_HOURS_CACHE_TTL``, and ``now`` has not yet reached the answer's
        own ``next_transition`` -- i.e. it expires at
        ``min(now + TTL, next_transition)``. A plain elapsed-seconds TTL -- the
        shape AlpacaAccount._margin_info_cache uses for asset metadata -- is WRONG
        here: an entry taken at 15:59:30 would still claim the market is open at
        16:00:15. ``clear_market_hours_cache()`` is the explicit path.

        An answer whose ``source`` is ``MARKET_HOURS_SOURCE_UNAVAILABLE`` is
        **never cached**. A failure is not a fact: caching one would keep the
        wizard blocked for a full TTL after the broker recovered, and this seam is
        called once per page render, not in a loop, so there is no storm to fear.
        Broker and fallback answers ARE cached.

        FAILS CLOSED. Any exception out of the implementation is logged and
        becomes ``MarketHours(is_open=False, source=..._UNAVAILABLE, detail=...)``;
        use ``MarketHours.is_known`` to tell "shut" from "we could not find out".
        This method NEVER raises and never propagates.

        Args:
            now: the instant to describe; must be timezone-aware. Defaults to
                ``datetime.now(timezone.utc)``. Passing it explicitly is THE way
                tests freeze time -- preferred over monkeypatching an adapter's
                ``_utcnow``/``_now_eastern`` -- and it also guarantees the age
                check and the boundary check below read ONE clock and so cannot
                disagree.

        Returns:
            MarketHours: never ``None``.

        Raises:
            ValueError: when ``now`` is naive. Read as UTC instead of Eastern, a
                naive instant moves the boundary by four or five hours. This is
                the ONE thing this method raises, and it is a programming error,
                not a runtime condition.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
            raise ValueError(
                "get_market_hours(now=...) requires a timezone-aware datetime; a "
                "naive one would silently shift the 09:30/16:00 ET boundaries")

        entry = self._market_hours_cache
        if entry is not None:
            asked_at, cached = entry
            age = now - asked_at
            transition = cached.next_transition
            if (timedelta(0) <= age < timedelta(seconds=self._MARKET_HOURS_CACHE_TTL)
                    and (transition is None or now < transition)):
                return cached
            self._market_hours_cache = None

        try:
            hours = self._get_market_hours_impl(now)
        except Exception as e:
            logger.error(
                f"[Account {self.id}] Could not determine market hours: {e}", exc_info=True)
            hours = MarketHours(
                is_open=False, source=MARKET_HOURS_SOURCE_UNAVAILABLE, as_of=now,
                detail=f"Market hours could not be determined: {e}")

        # A failure is retried on the very next call; a real answer is cached until
        # the earlier of the TTL and the session boundary.
        self._market_hours_cache = (now, hours) if hours.is_known else None
        return hours

    def _get_market_hours_impl(self, now: datetime) -> MarketHours:
        """Broker-specific market status. THIS IS THE OVERRIDE POINT.

        The default is the offline, holiday- and half-day-aware NYSE
        REGULAR-session calendar (``ba2_common.core.market_calendar``), so a
        broker that implements nothing still gets a correct answer for a US
        equities account. It reports closed during extended hours. If the calendar
        package itself is unusable this degrades to
        ``MARKET_HOURS_SOURCE_UNAVAILABLE`` -- NOT to an ``is_open=False``
        fallback, because fetch-failed is not the same as closed.

        RULES FOR AN OVERRIDE:
          * override THIS method and nothing else. Never override
            ``get_market_hours`` or ``is_market_open``.
          * USE the ``now`` you are given. Do not read the wall clock, ``_utcnow()``
            or ``self._now_eastern()`` inside here -- ``now=`` is the clock-freeze
            seam every test depends on.
          * do NOT cache. ``get_market_hours`` already does, with the boundary
            invariant. Do not add a TTL, a ``_market_hours_cache`` or a
            session-boundary helper to an adapter.
          * to fall back to the calendar, call
            ``dataclasses.replace(super()._get_market_hours_impl(now), detail=reason)``.
            **Never ``super().get_market_hours()``** -- that is the method that
            calls this one, so it recurses until the stack dies. And do not force
            ``source=FALLBACK`` on the result: if the calendar is dead too, the
            honest answer is UNAVAILABLE.
          * you MAY raise. ``get_market_hours`` logs it and fails closed.

        Alpaca overrides it from ``TradingClient.get_clock()`` ->
        ``Clock(timestamp, is_open, next_open, next_close)``
        (alpaca/trading/models.py:348), leaving ``open_at`` ``None`` while the
        session is live because ``Clock`` does not publish the current session's
        start, and stamping ``source=MARKET_HOURS_SOURCE_BROKER``. TastyTrade
        overrides it from the async ``get_market_sessions(session, exchanges)`` ->
        ``MarketSession(status, open_at, close_at, next_session, ...)``
        (tastytrade/market_sessions.py), bridged with ``_run_async``, carrying the
        raw broker word in ``status``.

        Args:
            now: the tz-aware instant to describe. A broker that only reports
                "right now" still stamps it into ``as_of``.

        Returns:
            MarketHours: with ``source`` set.
        """
        # Imported lazily: pandas_market_calendars parses the whole NYSE ruleset on
        # first use, and merely importing this interface must not pay for that.
        from ba2_common.core.market_calendar import (
            MarketCalendarUnavailable, nyse_market_hours)
        try:
            return nyse_market_hours(now)
        except MarketCalendarUnavailable as e:
            logger.error(
                f"[Account {self.id}] No offline NYSE calendar, so market hours are "
                f"UNKNOWN rather than closed: {e}", exc_info=True)
            return MarketHours(
                is_open=False, source=MARKET_HOURS_SOURCE_UNAVAILABLE, as_of=now,
                detail=f"No market-hours source available: {e}")

    def is_market_open(self, *, now: Optional[datetime] = None) -> bool:
        """Shorthand for ``get_market_hours(now=now).is_open``.

        CONCRETE. **DO NOT OVERRIDE** -- an adapter that overrides this can
        disagree with the banner, which reads ``get_market_hours()``.

        REGULAR session under the default implementation -- False during extended
        hours. The Portfolio Allocation wizard only SUBMITS while this is True.

        A failed lookup returns False (fail closed); call ``get_market_hours()``
        and read ``is_known`` when the caller needs to tell that apart from a
        genuine closure.
        """
        return self.get_market_hours(now=now).is_open

    def clear_market_hours_cache(self) -> None:
        """Drop the cached market-status answer so the next call refetches.

        The entry expires on its own at the earlier of the TTL and the next
        session boundary; this is the EXPLICIT path, for a user who hits Refresh
        -- the counterpart of ``AlpacaAccount.clear_margin_info_cache()``. It lives
        HERE, on the interface, so no adapter needs one of its own.
        """
        self._market_hours_cache = None
        logger.debug(f"[Account {self.id}] Cleared cached market hours")

    @abstractmethod
    def get_positions(self) -> Any:
        """
        Retrieve all current open positions in the account.

        TRI-STATE CONTRACT -- ``None`` IS NOT ``[]``. This is the ONE seam in this
        interface where a failure is reported as a distinct sentinel rather than
        an empty result, and it is load-bearing:

          * a non-empty list -- the positions the broker actually holds;
          * ``[]``           -- the fetch SUCCEEDED and the account is genuinely FLAT;
          * ``None``         -- the FETCH ITSELF FAILED (network/DNS/auth/API error).

        IMPLEMENTERS: catch your broker's errors and ``return None``. Returning
        ``[]`` on an exception is a CONTRACT VIOLATION -- it tells every caller
        "the broker holds nothing", which is the input that auto-close logic acts
        on. On 2026-07-03 a transient local DNS outage did exactly that and
        force-closed 8 real open transactions in the DB while the broker held them
        the entire time (see ``AlpacaAccount.get_positions``).

        CALLERS: never write ``for pos in (positions or [])`` in code that decides
        to CLOSE, CANCEL or SIZE something -- that idiom silently re-conflates the
        two states and reintroduces the incident. Test ``is None`` FIRST and abort
        the decision (``reconcile_externally_closed_transactions`` returns 0;
        ``close_transaction`` falls through to a retry). ``or []`` is only
        acceptable in read-only display code that must not crash.

        Returns:
            Any: A list or collection of position objects containing information such as:
                - symbol: The asset symbol
                - quantity: Position size
                - average_price: Average entry price
                - current_price: Current market price
                - unrealized_pl: Unrealized profit/loss
            or ``None`` if the fetch failed.
        """
        pass

    def get_broker_floating_pl(self) -> Optional[float]:
        """The BROKER's own open P/L for this account, or ``None`` if it publishes none.

        Optional hook, default ``None`` -- most brokers publish a usable per-position
        ``unrealized_pl`` and callers should keep summing that. Override only where the
        broker's account-level valuation is better than anything the caller can rebuild
        from per-position quotes.

        TastyTrade is why this exists (measured 2026-09-17 on the live account). Its API
        publishes NO open-P/L field at all -- not on a position, not on the balances -- so
        the platform derived it as ``(mark_price - average_open_price) x qty``. On a book of
        thin ETFs that is not the broker's number and cannot be: ``mark_price`` is the
        bid/ask MIDPOINT, and for a name quoted 22.55/37.99 that never traded that day the
        midpoint sits ~20% away from where the broker marks it. One such position (CAS)
        moved the account total by $19 on its own, and the account's 75 positions summed
        $66.91 away from the broker's screen -- while the COST BASIS agreed to the cent
        ($7,635.40 both), which is what proves the gap is valuation and not bookkeeping.

        An implementation answers with the broker's own valuation minus the cost basis, and
        answers ``None`` -- never a guess -- when it cannot.

        Returns:
            Optional[float]: open P/L in account currency, or ``None`` when unavailable.
        """
        return None

    def get_available_position_quantity(self, symbol: str) -> float:
        """Broker-side AVAILABLE (not held-for-orders) quantity for ``symbol``.

        Used by ``TradeManager.replacement_blocked_by_qty`` to confirm a prior
        order has actually RELEASED its held quantity before a cancel-and-replace
        order (a trailing-stop raise / OCO swap) is submitted. Submitting too
        early is rejected by the broker -- Alpaca 40310000 "insufficient qty
        available" -- and the rejected order hard-ERRORs, silently leaving the
        position with NO protective stop.

        CONCRETE ON PURPOSE, and DERIVED from ``get_positions()`` -- the mandatory
        seam every broker already implements -- exactly as ``get_account_snapshot()``
        is derived from ``get_account_info()``. This method previously existed only
        on ``AlpacaAccount``, so the caller's ``except AttributeError`` branch set
        the qty to ``None`` on every other broker and the gate was a PERMANENT
        NO-OP there. A broker with a cheaper direct endpoint should override it
        (AlpacaAccount uses ``get_open_position(symbol).qty_available``, one
        targeted call instead of the whole book).

        NEVER RETURNS ``None``. ``None`` is the caller's "unknown -> do NOT block"
        value, and "we could not find out" is precisely the case that must NOT
        submit blind: an unverifiable answer is returned as ``0.0``, which DEFERS
        the replacement (it stays WAITING_TRIGGER and the next account refresh
        retries), so the degraded path is self-healing rather than a hard ERROR.

        The full table:

          * position found, broker publishes ``qty_available`` -> ``abs()`` of it
            (``abs`` because a short reports a negative quantity and the
            buy-to-cover replacement needs the magnitude);
          * position found, broker publishes NO ``qty_available`` (IBKR builds
            ``Position`` without it) -> ``abs(qty)``, the total held. The broker
            CONFIRMS it holds the shares; only the transient encumbrance is
            unknown. Reporting 0.0 here would block such a broker FOREVER, turning
            a seconds-long race into a permanent, silent absence of protection --
            strictly worse than the rejection this gate exists to avoid, which at
            least surfaces as ERROR. The gate still bites where it matters: a
            stale leg asking for more than the position's total size is deferred
            instead of submitted into a certain rejection;
          * symbol NOT in the book -> ``0.0``. A protective stop for shares the
            broker does not hold is a guaranteed rejection; deferring is right,
            and it is not a permanent hang (a position that never comes back gets
            its transaction reconciled closed, which cancels the staged leg);
          * ``get_positions()`` returned ``None`` (FETCH FAILED) or raised ->
            ``0.0``. The tri-state contract again: an unverified book is not an
            empty book and must not be acted on. Compare the 2026-07-03 incident.

        Args:
            symbol: the instrument to look up; matched case- and
                whitespace-insensitively against the broker's book.

        Returns:
            float: available quantity, always >= 0, never ``None``.
        """
        wanted = (symbol or '').strip().upper()
        try:
            positions = self.get_positions()
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"[Account {self.id}] get_available_position_quantity({symbol}): "
                f"position fetch raised ({e}); reporting 0 available (defer, retry next refresh)"
            )
            return 0.0
        if positions is None:
            logger.warning(
                f"[Account {self.id}] get_available_position_quantity({symbol}): "
                f"get_positions() returned None (FETCH FAILURE, not a flat account); "
                f"reporting 0 available (defer, retry next refresh)"
            )
            return 0.0

        for pos in positions:
            if self._position_symbol(pos) != wanted:
                continue
            for field in ('qty_available', 'qty'):
                raw = self._position_field_value(pos, field)
                if raw is None:
                    continue
                try:
                    return abs(float(raw))
                except (TypeError, ValueError):
                    logger.warning(
                        f"[Account {self.id}] position {wanted}.{field}={raw!r} is not numeric"
                    )
            logger.warning(
                f"[Account {self.id}] position {wanted} publishes no usable quantity; "
                f"reporting 0 available (defer, retry next refresh)"
            )
            return 0.0

        # Broker holds nothing in this symbol. Logged rather than silent: this
        # DEFERS the replacement every refresh, and while that is self-limiting
        # (a position that never returns has its transaction reconciled closed,
        # which cancels the staged leg) a repeating line is what makes a genuine
        # hang visible instead of a stop that quietly never appears.
        logger.warning(
            f"[Account {self.id}] get_available_position_quantity({symbol}): broker's book "
            f"holds no position for this symbol; reporting 0 available (defer, retry next refresh)"
        )
        return 0.0

    @staticmethod
    def _position_symbol(pos: Any) -> str:
        """The symbol of one position row, normalised for comparison.

        ONE reader for both position-quantity methods below: adapters hand back dicts
        (Alpaca raw, TastyTrade) or objects (Alpaca SDK, IBKR), and a second copy of the
        shape test is how one of them comes to see a flat account where the other sees a
        holding.
        """
        raw = pos.get('symbol') if isinstance(pos, dict) else getattr(pos, 'symbol', None)
        return (raw or '').strip().upper()

    @staticmethod
    def _position_field_value(pos: Any, field: str) -> Any:
        """One raw field off a position row, whichever shape the adapter hands back."""
        return pos.get(field) if isinstance(pos, dict) else getattr(pos, field, None)

    def get_signed_position_quantity(self, symbol: str) -> Optional[float]:
        """The broker's SIGNED holding in ``symbol``: >0 long, <0 short, 0.0 flat.

        TRI-STATE, and the sign is the point. ``get_available_position_quantity`` above
        answers a different question (may I place a protective leg for this many shares?)
        and deliberately collapses every unknown into ``0.0``, which DEFERS -- the right
        answer there, the wrong one here. This method's caller
        (``AccountInterface._validate_account_exposure``) has to decide whether a
        transaction-less order OPENS exposure or REDUCES it, and reading "I could not find
        out" as "flat" would gate a close that is trying to bring the account back under
        its ceiling. So:

          * a number -- the broker's book, signed (a short is negative);
          * ``0.0``  -- the fetch SUCCEEDED and the symbol is genuinely not held;
          * ``None`` -- the position book could NOT be read (``get_positions()`` returned
            ``None`` or raised), or the row exists but publishes no usable quantity.
            Callers must refuse, never assume flat.

        Only ``qty`` is read, never ``qty_available``: the encumbered part of a holding is
        still exposure, and it is exposure this answer is about.
        """
        wanted = (symbol or '').strip().upper()
        try:
            positions = self.get_positions()
        except Exception as e:  # noqa: BLE001 -- reported as "unreadable", not as flat
            logger.error(
                f"[Account {self.id}] get_signed_position_quantity({symbol}): position "
                f"fetch raised ({e}); reporting UNREADABLE (None), not a flat position",
                exc_info=True,
            )
            return None
        if positions is None:
            logger.error(
                f"[Account {self.id}] get_signed_position_quantity({symbol}): "
                f"get_positions() returned None (FETCH FAILURE, not a flat account); "
                f"reporting UNREADABLE (None)"
            )
            return None

        for pos in positions:
            if self._position_symbol(pos) != wanted:
                continue
            raw = self._position_field_value(pos, 'qty')
            if raw is None:
                logger.error(
                    f"[Account {self.id}] position {wanted} publishes no quantity; "
                    f"reporting UNREADABLE (None) -- a position that exists but cannot be "
                    f"measured is not a flat one"
                )
                return None
            try:
                return float(raw)
            except (TypeError, ValueError):
                logger.error(
                    f"[Account {self.id}] position {wanted}.qty={raw!r} is not numeric; "
                    f"reporting UNREADABLE (None)"
                )
                return None

        # The fetch succeeded and the symbol is not in the book: a MEASURED zero.
        return 0.0

    @abstractmethod
    def get_orders(self, status: Optional[str] = None) -> Any:
        """
        Retrieve orders, optionally filtered by status.

        Args:
            status (Optional[str]): The status to filter orders by (e.g., 'open', 'closed', 'canceled').
                                  If None, returns all orders.

        Returns:
            Any: A list or collection of order objects containing information such as:
                - id: Order identifier
                - symbol: The asset symbol
                - quantity: Order size
                - side: Buy/Sell
                - type: Market/Limit/Stop
                - status: Current order status
                - filled_quantity: Amount filled
                - created_at: Order creation timestamp
        """
        pass

    @abstractmethod
    def get_order(self, order_id: str) -> Any:
        """
        Retrieve a specific order by order ID.

        Args:
            order_id (str): The unique identifier of the order to retrieve

        Returns:
            Any: The order object if found, None or raises exception if not found
                Order object typically contains:
                - id: Order identifier
                - symbol: The asset symbol
                - quantity: Order size
                - status: Current order status
                - filled_quantity: Amount filled
                - created_at: Order creation timestamp
        """
        pass

    @abstractmethod
    def symbols_exist(self, symbols: List[str]) -> Dict[str, bool]:
        """
        Check if multiple symbols exist and are tradeable on this account's broker.

        Args:
            symbols (List[str]): List of stock symbols to check (e.g., ['AAPL', 'MSFT', 'BRK.B'])

        Returns:
            Dict[str, bool]: Dictionary mapping each symbol to True if it exists and is tradeable,
                           False otherwise. Example: {'AAPL': True, 'BRK.B': False, 'MSFT': True}
        """
        pass

    def filter_supported_symbols(self, symbols: List[str], log_prefix: str = "") -> List[str]:
        """
        Filter a list of symbols to only include those supported by the broker.

        Convenience method that uses symbols_exist() to check which symbols are tradeable
        and returns only the supported ones. Logs a warning for any unsupported symbols.

        Args:
            symbols (List[str]): List of stock symbols to filter
            log_prefix (str): Optional prefix for log messages (e.g., expert name)

        Returns:
            List[str]: List of symbols that are supported/tradeable on this broker
        """
        if not symbols:
            return []

        # Check all symbols at once
        existence_map = self.symbols_exist(symbols)

        # Separate supported and unsupported
        supported = [s for s in symbols if existence_map.get(s, False)]
        unsupported = [s for s in symbols if not existence_map.get(s, False)]

        # Log warning for unsupported symbols
        if unsupported:
            prefix = f"[{log_prefix}] " if log_prefix else ""
            logger.warning(f"{prefix}Filtered out {len(unsupported)} unsupported symbols: {unsupported}")

        if supported:
            logger.debug(f"Keeping {len(supported)} supported symbols: {supported}")

        return supported

    @abstractmethod
    def _get_instrument_current_price_impl(self, symbol_or_symbols, price_type='bid'):
        """
        Internal implementation of price fetching. This method should be implemented by child classes.
        This is called by get_instrument_current_price() when cache is stale or missing.

        Args:
            symbol_or_symbols (Union[str, List[str]]): Single symbol or list of symbols to fetch prices for
            price_type (str): Type of price to fetch - 'bid', 'ask', or 'mid' (default: 'bid')

        Returns:
            Union[Optional[float], Dict[str, Optional[float]]]:
                - If symbol_or_symbols is str: Returns Optional[float] (single price or None)
                - If symbol_or_symbols is List[str]: Returns Dict[str, Optional[float]] (symbol -> price mapping)
        """
        pass

    def _get_symbol_lock(self, symbol: str) -> Lock:
        """
        Get or create a lock for a specific symbol to prevent duplicate API calls.

        Args:
            symbol (str): The asset symbol

        Returns:
            Lock: A lock specific to this account and symbol combination
        """
        lock_key = (self.id, symbol)

        with self._SYMBOL_LOCKS_LOCK:
            if lock_key not in self._SYMBOL_LOCKS:
                self._SYMBOL_LOCKS[lock_key] = Lock()
            return self._SYMBOL_LOCKS[lock_key]

    def _cached_price_symbols(self, symbol_or_symbols, price_type):
        """Which of these symbols are ALREADY memo-cached and unexpired (capture only).

        Read-only and lock-held, exactly like the fast path below: it answers
        "would this call have to fetch?" without fetching anything itself. Used by
        the replay tap to record provenance, never by the price logic.
        """
        from ba2_common import config

        symbols = (symbol_or_symbols if isinstance(symbol_or_symbols, list)
                   else [symbol_or_symbols])
        now = datetime.now(timezone.utc)
        fresh = set()
        with self._CACHE_LOCK:
            account_cache = self._GLOBAL_PRICE_CACHE.get(self.id, {})
            for symbol in symbols:
                cached = account_cache.get(f"{symbol}:{price_type}")
                if cached is None:
                    continue
                if (now - cached['timestamp']).total_seconds() < config.PRICE_CACHE_TIME:
                    fresh.add(symbol)
        return fresh

    @observe_provider(
        "broker", "get_instrument_current_price",
        identity=quote_identity,
        before=lambda a: a["self"]._cached_price_symbols(
            a["symbol_or_symbols"], a["price_type"]),
        provenance=lambda a, result, before: quote_provenance(a, before),
    )
    def get_instrument_current_price(self, symbol_or_symbols, price_type='bid'):
        """
        Get the current market price for instrument(s) with caching. Supports both single and bulk fetching.

        This method implements a thread-safe global cache with configurable TTL (PRICE_CACHE_TIME in config.py).
        The cache is shared across all instances of the same account and persists between instance creations.

        **Price Type Support:**
        Cache keys include price_type to prevent mixing bid/ask/mid prices.

        **Duplicate API Call Prevention:**
        Uses per-symbol locks to ensure only ONE thread fetches a price when multiple threads
        request the same uncached symbol simultaneously. Other threads wait for the first fetch
        to complete and then use the cached value.

        **Bulk Fetching:**
        When a list of symbols is provided, this method:
        1. Checks cache for all symbols and identifies which need fetching
        2. Fetches all uncached symbols in a SINGLE API call (if broker supports it)
        3. Updates cache for all newly fetched prices
        4. Returns a dictionary mapping symbols to prices

        Args:
            symbol_or_symbols (Union[str, List[str]]): Single symbol or list of symbols to get prices for
            price_type (str): Price type to fetch - 'bid', 'ask', or 'mid' (default: 'bid')

        Returns:
            Union[Optional[float], Dict[str, Optional[float]]]:
                - If single symbol (str): Returns Optional[float] (price or None)
                - If list of symbols: Returns Dict[str, Optional[float]] (symbol -> price mapping)
        """
        from ba2_common import config

        # Handle backward compatibility - single symbol case
        if isinstance(symbol_or_symbols, str):
            symbol = symbol_or_symbols
            # Create cache key that includes price type to avoid mixing bid/ask/mid
            cache_key = f"{symbol}:{price_type}"

            # Quick cache check (no symbol lock needed for cache hits)
            with self._CACHE_LOCK:
                account_cache = self._GLOBAL_PRICE_CACHE.get(self.id, {})

                if cache_key in account_cache:
                    cached_data = account_cache[cache_key]
                    cached_time = cached_data['timestamp']
                    current_time = datetime.now(timezone.utc)
                    time_diff = (current_time - cached_time).total_seconds()

                    # If cache is still valid, return immediately
                    if time_diff < config.PRICE_CACHE_TIME:
                        return cached_data['price']

            # Cache miss or expired - need to fetch
            # Use per-symbol lock to prevent duplicate API calls (lock on cache_key to include price_type)
            symbol_lock = self._get_symbol_lock(cache_key)

            with symbol_lock:
                # Double-check cache after acquiring lock (another thread may have just fetched it)
                with self._CACHE_LOCK:
                    account_cache = self._GLOBAL_PRICE_CACHE.get(self.id, {})

                    if cache_key in account_cache:
                        cached_data = account_cache[cache_key]
                        cached_time = cached_data['timestamp']
                        current_time = datetime.now(timezone.utc)
                        time_diff = (current_time - cached_time).total_seconds()

                        if time_diff < config.PRICE_CACHE_TIME:
                            logger.debug(f"[Account {self.id}] Another thread cached {cache_key} while waiting: ${cached_data['price']} (age: {time_diff:.1f}s)")
                            return cached_data['price']

                # Still need to fetch - we hold the symbol lock, so only this thread will fetch
                logger.debug(f"[Account {self.id}] Fetching fresh {price_type} price for {symbol} (holding symbol lock)")
                price = self._get_instrument_current_price_impl(symbol, price_type=price_type)

                # Update cache if we got a valid price
                if price is not None:
                    with self._CACHE_LOCK:
                        if self.id not in self._GLOBAL_PRICE_CACHE:
                            self._GLOBAL_PRICE_CACHE[self.id] = {}
                        self._GLOBAL_PRICE_CACHE[self.id][cache_key] = {
                            'price': price,
                            'timestamp': datetime.now(timezone.utc)
                        }
                        logger.debug(f"[Account {self.id}] Cached new price for {symbol}: ${price}")
                else:
                    logger.warning(f"[Account {self.id}] Failed to fetch price for {symbol}")

                return price

        # Handle list of symbols - bulk fetching
        elif isinstance(symbol_or_symbols, list):
            symbols = symbol_or_symbols
            current_time = datetime.now(timezone.utc)
            result = {}
            symbols_to_fetch = []

            # Check cache for all symbols (with price_type in cache key)
            with self._CACHE_LOCK:
                account_cache = self._GLOBAL_PRICE_CACHE.get(self.id, {})

                for symbol in symbols:
                    cache_key = f"{symbol}:{price_type}"
                    if cache_key in account_cache:
                        cached_data = account_cache[cache_key]
                        cached_time = cached_data['timestamp']
                        time_diff = (current_time - cached_time).total_seconds()

                        if time_diff < config.PRICE_CACHE_TIME:
                            # Use cached price
                            result[symbol] = cached_data['price']
                        else:
                            # Cache expired
                            symbols_to_fetch.append(symbol)
                    else:
                        # Not in cache
                        symbols_to_fetch.append(symbol)

            # Fetch uncached symbols in bulk if any
            if symbols_to_fetch:
                logger.debug(f"[Account {self.id}] Fetching {len(symbols_to_fetch)} symbols in bulk: {symbols_to_fetch}")

                # Call implementation with list of symbols (broker-specific bulk fetch)
                fetched_prices = self._get_instrument_current_price_impl(symbols_to_fetch, price_type=price_type)

                # Update cache and result with fetched prices
                if fetched_prices:
                    with self._CACHE_LOCK:
                        if self.id not in self._GLOBAL_PRICE_CACHE:
                            self._GLOBAL_PRICE_CACHE[self.id] = {}

                        for symbol, price in fetched_prices.items():
                            cache_key = f"{symbol}:{price_type}"
                            if price is not None:
                                self._GLOBAL_PRICE_CACHE[self.id][cache_key] = {
                                    'price': price,
                                    'timestamp': current_time
                                }
                                result[symbol] = price
                                logger.debug(f"[Account {self.id}] Cached bulk-fetched {price_type} price for {symbol}: ${price}")
                            else:
                                result[symbol] = None
                                logger.warning(f"[Account {self.id}] Failed to fetch {price_type} price for {symbol} in bulk")
                else:
                    # Bulk fetch failed, set all to None
                    for symbol in symbols_to_fetch:
                        result[symbol] = None
                        logger.warning(f"[Account {self.id}] Bulk fetch failed for {symbol}")

            return result

        else:
            raise TypeError(f"symbol_or_symbols must be str or List[str], got {type(symbol_or_symbols)}")

    @abstractmethod
    def refresh_positions(self) -> bool:
        """
        Refresh/synchronize account positions from the broker.
        This method should update any cached position data with fresh data from the broker.

        Returns:
            bool: True if refresh was successful, False otherwise
        """
        pass

    @abstractmethod
    def refresh_orders(self) -> bool:
        """
        Refresh/synchronize account orders from the broker.
        This method should update any cached order data and sync database records
        with the current state of orders at the broker.

        Returns:
            bool: True if refresh was successful, False otherwise
        """
        pass

    @staticmethod
    def _restamp_declared_multi_expiry_max_loss(transaction, orders) -> Optional[float]:
        """Re-derive a DECLARED two-expiry structure's ``max_loss_per_contract`` from its
        EXECUTED fills, and write it onto the entry order. Returns the value, or ``None``.

        Called from ``refresh_transactions``' per-transaction loop (see the comment at the
        call site for why that is the seam), and a no-op for everything else: the strategy
        must be a member of ``option_expiry.MULTI_EXPIRY_OPTION_STRATEGIES``, which is opt-in,
        so a single-expiry structure's stamp is written once at submit and never touched
        again -- byte-identical to before this existed.

        THE ROW IT WRITES is the ENTRY order: the oldest parentless option order of the
        transaction, which is where ``_submit_option_order`` stamped the entry measurement and
        where ``LossPctOfMaxLossCondition`` reads its denominator. "Oldest" is by id and is
        load-bearing: after a roll the transaction has TWO parentless option orders, and the
        roll's is not the row the stamps live on.

        Unmeasurable leaves the existing stamp ALONE (see ``max_loss_from_fills``), and a
        value equal to what is already there writes nothing -- so a per-bar refresh over a
        settled position costs one comparison, not a row update.
        """
        from ba2_common.core.db import update_instance
        from ba2_common.core.option_expiry import is_multi_expiry_strategy
        from ba2_common.core.types import AssetClass

        if not is_multi_expiry_strategy(getattr(transaction, "option_strategy", None)):
            return None
        parents = [o for o in orders
                   if getattr(o, "asset_class", None) == AssetClass.OPTION
                   and getattr(o, "parent_order_id", None) is None
                   and not getattr(o, "contract_symbol", None)]
        if not parents:
            return None
        entry = min(parents, key=lambda o: (o.id is None, o.id or 0))

        from ba2_common.core.OptionRiskManagement import max_loss_from_fills

        structures = entry.filled_qty or entry.quantity
        derived = max_loss_from_fills(orders, structures,
                                      int(getattr(entry, "multiplier", None) or 100))
        if derived is None:
            return None
        data = dict(getattr(entry, "data", None) or {})
        if data.get("max_loss_per_contract") == derived:
            return derived
        data["max_loss_per_contract"] = derived
        entry.data = data
        update_instance(entry)
        return derived

    @staticmethod
    def _restamp_rolled_short_put_max_loss(transaction, orders) -> Optional[float]:
        """Re-derive a ROLLED cash-secured put's ``max_loss_per_contract`` from its EXECUTED
        fills and write it onto the entry order (design 2026-12-15 csp-roll §6). Returns the
        value, or ``None``.

        The PMCC restamp's discipline (``_restamp_declared_multi_expiry_max_loss``): measured
        from fills, so an unfilled roll ticket moves nothing and a hundred refreshes give one
        answer. A no-op -- not one row touched -- unless the transaction carries an EXECUTED
        ``csp_roll`` ticket, so every un-rolled CSP keeps the stamp its entry wrote.

        Per held contract: ``(K_held + signed_cash / contracts) x 100``, clamped at 0, where
        ``signed_cash`` is the BUY-positive premium over every executed leg (the original
        credit, each buy-back, each re-sale): the strike that would be paid on assignment less
        every credit banked. Anything unreadable leaves the stamp ALONE.
        """
        from ba2_common.core.db import update_instance
        from ba2_common.core.option_lifecycle import (
            CSP_ROLL_STRATEGY, intrinsic_floor_per_contract,
        )
        from ba2_common.core.types import AssetClass, OptionRight, OrderDirection, OrderStatus

        executed = OrderStatus.get_executed_statuses()
        if not any(getattr(o, "parent_order_id", None) is None
                   and getattr(o, "option_strategy", None) == CSP_ROLL_STRATEGY
                   and o.status in executed for o in orders):
            return None
        roots = [o for o in orders
                 if getattr(o, "asset_class", None) == AssetClass.OPTION
                 and getattr(o, "parent_order_id", None) is None
                 and getattr(o, "depends_on_order", None) is None]
        if not roots:
            return None
        entry = min(roots, key=lambda o: (o.id is None, o.id or 0))
        net: Dict[str, float] = {}
        rows: Dict[str, Any] = {}
        signed_cash = 0.0
        for o in orders:
            if getattr(o, "asset_class", None) != AssetClass.OPTION \
                    or not getattr(o, "contract_symbol", None) or o.status not in executed:
                continue
            raw_qty = o.filled_qty if o.filled_qty else o.quantity
            if raw_qty is None:
                return None            # an executed row of unknown size: leave the stamp alone
            qty = float(raw_qty)
            if qty <= 0:
                continue
            if o.open_price is None:
                return None
            sign = 1.0 if o.side == OrderDirection.BUY else -1.0
            net[o.contract_symbol] = net.get(o.contract_symbol, 0.0) + sign * qty
            rows[o.contract_symbol] = o
            signed_cash += sign * float(o.open_price) * qty
        held = [(c, q) for c, q in net.items() if abs(q) > 1e-9]
        if len(held) != 1 or held[0][1] >= 0:
            return None
        row = rows[held[0][0]]
        if getattr(row, "option_type", None) != OptionRight.PUT or row.strike is None:
            return None
        contracts = abs(held[0][1])
        multiplier = int(getattr(entry, "multiplier", None) or 100)
        derived = intrinsic_floor_per_contract(float(row.strike) + signed_cash / contracts,
                                               multiplier)
        if derived is None:
            return None
        data = dict(getattr(entry, "data", None) or {})
        if data.get("max_loss_per_contract") == derived:
            return derived
        data["max_loss_per_contract"] = derived
        entry.data = data
        update_instance(entry)
        return derived

    def refresh_transactions(self) -> bool:
        """
        Refresh/synchronize transaction states based on linked order and position states.

        This method ensures transaction states are in sync with their linked orders:
        - If any market entry order (order without depends_on_order) is FILLED, transaction should be OPENED
        - If a closing order is FILLED, transaction should be CLOSED with close_price set
        - If all orders are canceled/rejected before execution, transaction should be CLOSED
        - Updates open_price and close_price based on filled orders

        Returns:
            bool: True if refresh was successful, False otherwise
        """
        try:
            from contextlib import nullcontext
            from sqlmodel import select, Session
            from ba2_common.core.db import get_db
            from ba2_common.core.models import TradingOrder, Transaction
            from ba2_common.core.types import OrderStatus, OrderDirection, OrderType, TransactionStatus, AssetClass
            from ba2_common.core.db import update_instance, delete_instance
            from ba2_common.core import trade_store as _ts

            # Get terminal and executed order states from OrderStatus
            terminal_statuses = OrderStatus.get_terminal_statuses()
            executed_statuses = OrderStatus.get_executed_statuses()

            updated_count = 0

            # BT sql-less "dict trades" (flag-on): read/write TradingOrder+Transaction through the
            # in-memory store; no SQLite session for them. LIVE (flag-off) keeps the exact session +
            # join + batched-commit path below, byte-for-byte unchanged.
            inmem = _ts.inmem_trades_active()
            session_cm = nullcontext(None) if inmem else Session(get_db().bind)
            with session_cm as session:
                # Get all NON-terminal transactions for this account. A CLOSED transaction is
                # terminal — all its orders are already terminal and its status/prices never
                # change again — so re-deriving its state every refresh is pure waste. Skipping
                # CLOSED ones is behaviour-preserving (no CLOSED->other transition exists) and,
                # in a backtest that refreshes every bar with hundreds of accumulated closed
                # transactions, removes the dominant per-bar O(transactions) re-query cost.
                if inmem:
                    transactions = _ts.transactions_with_orders(
                        lambda o: o.account_id == self.id,
                        lambda t: t.status != TransactionStatus.CLOSED)
                else:
                    statement = select(Transaction).join(TradingOrder).where(
                        TradingOrder.account_id == self.id,
                        Transaction.status != TransactionStatus.CLOSED,
                    ).distinct()
                    transactions = session.exec(statement).all()

                for transaction in transactions:
                    original_status = transaction.status
                    has_changes = False

                    # Get all orders for this transaction
                    orders = _ts.orders_where(
                        account_id=self.id, transaction_id=transaction.id, session=session)

                    if not orders:
                        continue

                    # THE INTRINSIC-FLOOR RESTAMP, for the ONE kind of structure whose risk
                    # basis moves after entry: a declared two-expiry position (PMCC today,
                    # calendars in phase 2), whose max loss is the long's debit less every
                    # credit its rolling overlay has banked (design 2026-08-31 §3).
                    #
                    # THIS IS THE SEAM BECAUSE IT IS THE ONE PLACE BOTH RUNTIMES OBSERVE A
                    # FILL. There is exactly one implementation of this method: the backtest
                    # account overrides it only to re-stamp wall-clock dates onto the
                    # simulated clock and delegates the lifecycle itself to ``super()``, and
                    # no live account overrides it at all -- the broker-specific work is
                    # ``refresh_orders``, which lands the fills this loop then rolls into the
                    # transaction. So the derived stamp is written by one function for the
                    # synchronous backtest fill and the asynchronous live one alike.
                    #
                    # EQUITY DOES ZERO WORK, structurally rather than by hope: an equity
                    # transaction's ``option_strategy`` is None, so this is one attribute read
                    # and one ``is None`` test -- the derivation is never called, and neither
                    # is its import. Pinned by
                    # ``test_an_equity_transaction_never_reaches_the_option_restamp``.
                    strategy = getattr(transaction, "option_strategy", None)
                    if strategy is not None:
                        self._restamp_declared_multi_expiry_max_loss(transaction, orders)
                        if strategy == "cash_secured_put":
                            self._restamp_rolled_short_put_max_loss(transaction, orders)

                    # Separate orders into market entry orders and TP/SL orders
                    market_entry_orders = [o for o in orders if not o.depends_on_order]
                    dependent_orders = [o for o in orders if o.depends_on_order]

                    # Check if any market entry order is filled (to open transaction). An entry
                    # CANCELED after a PARTIAL fill counts: those shares traded. 2026-10-29 RAPP
                    # (dev account 1): entry 1438 filled 34 of 35, was cancelled, and transaction
                    # 432 was never opened, then closed as all_orders_terminal with 34 held.
                    def _entry_filled(order):
                        return order.status in executed_statuses or (order.filled_qty or 0) > 0
                    has_filled_entry_order = any(_entry_filled(order) for order in market_entry_orders)

                    # Check if all MARKET ENTRY orders are in terminal state
                    all_entry_orders_terminal = (
                        len(market_entry_orders) > 0 and
                        all(order.status in terminal_statuses for order in market_entry_orders)
                    )

                    # Check if ALL orders are in terminal states
                    terminal_statuses = OrderStatus.get_terminal_statuses()
                    all_orders_terminal = (
                        len(orders) > 0 and
                        all(order.status in terminal_statuses for order in orders)
                    )

                    # Check if we have a filled closing order (dependent order that closes position)
                    filled_closing_orders = [o for o in dependent_orders if o.status == OrderStatus.FILLED]

                    # Sum ALL filled buy and sell orders to determine position quantity.
                    # A cancel-and-replace (TP/SL rebase) can race a live fill: the broker
                    # executes part of the order before honoring the cancel, leaving it
                    # CANCELED with filled_qty > 0. Those shares really traded, so count
                    # them even though CANCELED isn't in executed_statuses - otherwise this
                    # recalculation re-inflates the transaction back to the pre-fill
                    # quantity on every refresh, overwriting reconcile_canceled_partial_fill
                    # (and any manual correction) every cycle.
                    # A multi-leg option combo (e.g. call_butterfly) represents ONE
                    # "structures" quantity on BOTH its PARENT order (asset_class OPTION,
                    # no contract_symbol) and each of its CHILD legs (each leg's own
                    # quantity/filled_qty independently encodes that same structures count,
                    # scaled by that leg's ratio - e.g. 1x/2x/1x for a butterfly's
                    # wing/body/wing). Summing every order unconditionally counts a single
                    # combo fill event (1 parent + N legs) times instead of once, which
                    # compounds every bar as the resulting bogus quantity inflates
                    # mark-to-market equity -> next trade's position size -> quantity
                    # further. Only the parent's filled_qty is the transaction-level
                    # position size; its legs are execution mechanics and must be excluded.
                    multi_leg_parent_ids = {
                        o.id for o in orders
                        if getattr(o, "asset_class", None) == AssetClass.OPTION
                        and not getattr(o, "contract_symbol", None)
                        and getattr(o, "parent_order_id", None) is None
                    }

                    total_filled_buy = 0.0
                    total_filled_sell = 0.0
                    for order in orders:
                        if getattr(order, "parent_order_id", None) in multi_leg_parent_ids:
                            continue
                        filled_qty = order.filled_qty or 0
                        if order.status in executed_statuses or filled_qty > 0:
                            qty = filled_qty if filled_qty else order.quantity
                            if qty:
                                if order.side == OrderDirection.BUY:
                                    total_filled_buy += float(qty)
                                elif order.side == OrderDirection.SELL:
                                    total_filled_sell += float(qty)

                    # Calculate remaining quantity based on transaction side
                    if transaction.side == OrderDirection.SELL:
                        calculated_quantity = total_filled_sell - total_filled_buy
                    else:  # BUY (LONG)
                        calculated_quantity = total_filled_buy - total_filled_sell

                    # If buy and sell orders match, position is closed
                    position_balanced = abs(total_filled_buy - total_filled_sell) < 0.0001

                    # MULTI-LEG OPTION STRUCTURE: the transaction's real position is the
                    # PER-CONTRACT net over every executed option order on it (entry legs,
                    # MLEG-close legs, standalone single-leg closes, synthetic expiry
                    # closes) — NOT the parent-vs-closes quantity comparison above, which
                    # mixes units (structures vs contracts) and marked the transaction
                    # CLOSED as soon as ANY ONE leg was closed individually (e.g. a
                    # margin-liquidation buy-back of one strangle leg): the surviving legs
                    # then became invisible to get_option_positions / _apply_option_expiry /
                    # exit management and were recorded open_at_end instead of expiring
                    # (the B10 orphan-leg defect, run 760's BABA/C/MRVL puts). The
                    # structure-quantity rewrite is likewise skipped (mixed-unit garbage);
                    # the parent + the engine's own sync own the structures count.
                    #
                    # The arithmetic itself lives in ``ba2_common.core.utils`` because the
                    # LIVE settlement door (``AlpacaAccount._apply_option_activity``) has
                    # to answer the same question about the same rows, and two copies of
                    # it are how the two doors would come to disagree about one structure.
                    # Computed for EVERY transaction (it is empty for an equity one) so
                    # the closing arm below can read it too.
                    from ba2_common.core.utils import (
                        every_option_contract_is_flat, option_contract_net,
                        option_structure_is_flat)
                    option_net = option_contract_net(orders)

                    # HOW MUCH IS STILL HELD — captured HERE, read by the closing arm below.
                    #
                    # The ``tp_sl_filled`` arm fired on "SOME dependent order is FILLED",
                    # with no quantity anywhere in the test, so a PARTIAL closing fill
                    # closed the WHOLE row. Measured: a 100-share closing fill on a
                    # 300-share transaction marked all 300 CLOSED, leaving 200 shares as an
                    # untracked position — the ledger flat, the broker still holding them.
                    # The concrete producer is a partial assignment: a covered call written
                    # against part of a larger multi-lot holding.
                    #
                    # NOT the defect the option guard below covers. That one is a multi-LEG
                    # OPTION structure closed by ONE leg settling, and it keys on option
                    # CONTRACT nets — which are empty, and therefore inert, for an equity
                    # transaction. Same branch, different axis.
                    #
                    # ``<= eps``, not ``abs(...) < eps``: a delivery LARGER than the ledger
                    # recorded is a mismatch, not a reason to stay open — holding that row
                    # OPEN would strand one that is certainly flat (or short) at the broker.
                    # Read off ``calculated_quantity`` because that is already side-aware
                    # (a SHORT partially covered is still short), and taken NOW because the
                    # block below abs()es a negative in place and the option branch
                    # overwrites it with 0.0.
                    equity_position_is_flat = calculated_quantity <= 0.0001

                    if multi_leg_parent_ids:
                        # A MULTI-LEG STRUCTURE IS MEASURED PER CONTRACT, NEVER BY THIS
                        # NUMBER. ``calculated_quantity`` mixes units here — the parent
                        # counts STRUCTURES and the legs count CONTRACTS — which is the
                        # mixed-unit garbage described above and the reason
                        # ``position_balanced`` is overwritten on the next line. The option
                        # axis has its own guard (``option_contracts_still_open``), so the
                        # equity one steps aside rather than gating on a number with no
                        # meaning for this shape.
                        #
                        # HONEST SCOPE: this line changes no behaviour today. On every
                        # structure currently buildable the mixed number comes out <= 0 and
                        # the equity test passes anyway — but by an accident of sign, not by
                        # a property, and no fixture distinguishes the two. It is a scoping
                        # statement so a future shape cannot come to depend on that accident.
                        # It is NOT a rail: no test fails if it is removed, and it was not
                        # counted as one.
                        equity_position_is_flat = True
                        position_balanced = option_structure_is_flat(option_net)
                        calculated_quantity = 0.0

                    # Update transaction quantity if different
                    if calculated_quantity < 0:
                        # OVERSOLD (or, for a short, over-covered): this transaction's exits
                        # traded MORE than its entry. That is not a position this row holds; the
                        # excess came out of ANOTHER position on the account (dev 8080 NVDA
                        # transaction 468, 2026-11-09: bought 4, sold 5). This used to log
                        # "Using abs() as safety measure" on EVERY refresh and write
                        # quantity = abs(-1) = 1, inventing a 1-share position on the
                        # transaction's own side that anything sizing off ``quantity`` would act
                        # on. The quantity is now left as it was, and the oversell is reported
                        # loudly ONCE per process (per fills) with what an operator must do.
                        report_key = (self.id, transaction.id, total_filled_buy, total_filled_sell)
                        if report_key not in _OVERSOLD_REPORTED:
                            _OVERSOLD_REPORTED.add(report_key)
                            side_value = getattr(transaction.side, "value", transaction.side)
                            entry_word, exit_word = (("bought", "sold")
                                                     if transaction.side == OrderDirection.BUY
                                                     else ("sold", "bought"))
                            entered = (total_filled_buy if transaction.side == OrderDirection.BUY
                                       else total_filled_sell)
                            exited = (total_filled_sell if transaction.side == OrderDirection.BUY
                                      else total_filled_buy)
                            logger.error(
                                f"OVERSOLD transaction {transaction.id} ({transaction.symbol} "
                                f"{side_value}, account {self.id}, status "
                                f"{getattr(transaction.status, 'value', transaction.status)}): "
                                f"{entry_word} {entered:g} but {exit_word} {exited:g} -- "
                                f"{-calculated_quantity:g} share(s) beyond its own position, taken "
                                f"from another {transaction.symbol} position on this account. The "
                                f"broker book is now {-calculated_quantity:g} short of the "
                                f"platform's other open {transaction.symbol} transactions. "
                                f"Quantity left at {transaction.quantity} (not rewritten). ACTION: "
                                f"reconcile {transaction.symbol} by hand (re-buy the excess or "
                                f"reduce the other transactions), then close this transaction. "
                                f"Reported once per process.")
                    elif calculated_quantity != 0 and transaction.quantity != calculated_quantity:
                        transaction.quantity = calculated_quantity
                        has_changes = True
                        logger.debug(f"Transaction {transaction.id} quantity updated to {calculated_quantity}")

                    # NEVER-OPENED CLEANUP: If all orders are terminal AND nothing ever
                    # filled (no entry executed, no quantity, no open_date), the transaction
                    # is a stub from a rejected/canceled order chain. Delete it (cascading
                    # to its orders) instead of leaving a zero-qty CLOSED row that clutters
                    # the Live Trades view. Example causes: "asset not found" at broker,
                    # opposite-position block on conflicting side, insufficient buying power.
                    never_opened = (
                        all_orders_terminal
                        and not has_filled_entry_order
                        and transaction.open_date is None
                        and total_filled_buy == 0
                        and total_filled_sell == 0
                        and transaction.status != TransactionStatus.CLOSED
                    )
                    if never_opened:
                        from ba2_common.core.db import log_activity
                        from ba2_common.core.types import ActivityLogSeverity, ActivityLogType
                        order_errors = [
                            (o.id, o.symbol, o.side.value if o.side else None,
                             o.status.value if o.status else None, o.comment)
                            for o in orders
                        ]
                        log_activity(
                            severity=ActivityLogSeverity.INFO,
                            activity_type=ActivityLogType.TRANSACTION_CLOSED,
                            description=(
                                f"Deleted never-opened transaction {transaction.id} "
                                f"({transaction.symbol} {transaction.side.value if transaction.side else '?'}) "
                                f"- all orders terminal without execution"
                            ),
                            data={
                                "transaction_id": transaction.id,
                                "symbol": transaction.symbol,
                                "side": transaction.side.value if transaction.side else None,
                                "expert_id": transaction.expert_id,
                                "orders": order_errors,
                                "reason": "never_opened_cleanup",
                            },
                            source_account_id=self.id,
                        )
                        logger.info(
                            f"Deleting never-opened transaction {transaction.id} "
                            f"({transaction.symbol}): {len(orders)} terminal order(s), no fills"
                        )
                        if inmem:
                            delete_instance(transaction)
                        else:
                            session.delete(transaction)
                        updated_count += 1
                        continue

                    # Update transaction status based on order states
                    new_status = None

                    # Update open_price from the oldest filled market entry order
                    filled_entry_orders = [
                        order for order in market_entry_orders
                        if _entry_filled(order) and order.open_price
                    ]
                    if filled_entry_orders:
                        oldest_order = min(filled_entry_orders, key=lambda o: o.created_at or datetime.min.replace(tzinfo=timezone.utc))
                        if transaction.open_price != oldest_order.open_price:
                            transaction.open_price = oldest_order.open_price
                            has_changes = True
                            logger.debug(f"Transaction {transaction.id} open_price updated to {oldest_order.open_price} from oldest filled order {oldest_order.id}")

                    # WAITING -> OPENED: If any market entry order is FILLED
                    if has_filled_entry_order and transaction.status == TransactionStatus.WAITING:
                        new_status = TransactionStatus.OPENED
                        if not transaction.open_date:
                            transaction.open_date = datetime.now(timezone.utc)
                            has_changes = True

                        logger.debug(f"Transaction {transaction.id} has filled market entry order, marking as OPENED")
                        has_changes = True

                    # Update close_price from filled closing orders
                    if filled_closing_orders:
                        closing_order = filled_closing_orders[0]
                        if closing_order.open_price and transaction.close_price != closing_order.open_price:
                            transaction.close_price = closing_order.open_price
                            has_changes = True
                            logger.debug(f"Transaction {transaction.id} close_price updated to {closing_order.open_price} from filled closing order {closing_order.id}")

                    # OPENED -> CLOSED: If at least one OCO leg is filled
                    oco_leg_filled = False
                    for dep_order in dependent_orders:
                        if (dep_order.status == OrderStatus.FILLED and
                            ("OCO-" in (dep_order.comment or "") or dep_order.order_type == OrderType.OCO)):
                            oco_leg_filled = True
                            logger.debug(f"Transaction {transaction.id} has filled OCO leg: {dep_order.id} ({dep_order.comment})")
                            break

                    # ONE LEG SETTLING IS NOT THE STRUCTURE CLOSING. THIS ARM FIXES
                    # OPT-S8, THE BACKTEST DEFECT. It is NOT the OPT-S3 live fix, and the
                    # commit that introduced it (de4f0f0f) claimed both. Read the next
                    # paragraph before relying on this guard for anything live.
                    #
                    # WHERE THE LIVE DOOR ACTUALLY IS. A live assignment / exercise /
                    # expiry arrives as a broker ACTIVITY and is applied by
                    # ``AlpacaAccount._apply_option_activity``, which calls ``_close_txn``
                    # — and ``_close_txn`` sets ``Transaction.status = CLOSED`` on the row
                    # and persists it directly. It never passes through
                    # ``refresh_transactions``, so nothing on this line can see it, let
                    # alone hold it back. de4f0f0f does not touch ``AlpacaAccount.py`` at
                    # all. OPT-S3 is fixed at that door, in ``_apply_option_activity``,
                    # by refusing to close a structure while any of its contracts is
                    # still open.
                    #
                    # WHAT THIS ARM IS, THEN. The BACKTEST fix — and, since the OPT-S3
                    # fix landed, a LIVE arm that really does fire. In the backtest engine
                    # the settlement arrives as a FILLED dependent OPTION order
                    # (``_record_option_expiry_close`` links its synthetic close to the
                    # entry via ``depends_on_order``, which is what makes it dependent),
                    # so this branch is the one that fired and this guard is the fix.
                    # NO LIVE PATH PRODUCED THAT SHAPE UNTIL OPT-S3: recording a settled
                    # leg (``AlpacaAccount._record_option_settlement_order``) writes
                    # exactly such a row onto a still-OPENED structure, so from the next
                    # refresh pass onward this guard is the only thing stopping the live
                    # structure being re-orphaned through THIS door instead. The two
                    # readings share one ``option_contract_net`` so they cannot drift;
                    # ``tests/test_option_multileg_settlement.py::
                    # test_the_REFRESH_pass_does_not_undo_it`` pins them together.
                    #
                    # THE BRANCH AS IT STOOD. ``filled_closing_orders`` is "some DEPENDENT
                    # order on this transaction is FILLED", and on a multi-leg option
                    # structure exactly one leg can produce that on its own: an expiry
                    # settlement as above, or a ONE-LEG MARGIN LIQUIDATION. The branch
                    # below then closed the WHOLE transaction as "tp_sl_filled",
                    # pre-empting the per-contract ``position_balanced`` computed above,
                    # which is the only thing here that actually knows whether the
                    # STRUCTURE is flat.
                    #
                    # What that cost: the surviving legs — INCLUDING the protective long of
                    # a spread — disappear from ``get_option_positions`` and
                    # ``_option_transaction_for_contract``, both of which filter
                    # ``TransactionStatus.OPENED``, so nothing can see, manage, expire or
                    # close them again; in the backtest their ``_OptionLot`` stays in the
                    # ledger and keeps being charged maintenance margin. It is the same
                    # orphaning as the B10 defect, reached through the other door: B10 came
                    # in through the mixed-unit balance sums (fixed by the per-contract
                    # ``contract_net`` above), this one walks straight past that fix.
                    #
                    # NO NEW LINKAGE IS NEEDED to tell the cases apart, and the test is ONE
                    # condition, not two: does any OPTION CONTRACT on this transaction
                    # still net open? That is a fact about the rows themselves, so it needs
                    # no parent, no strategy tag and no leg count.
                    #
                    # A SINGLE-LEG option is NOT held back when it settles in FULL: its one
                    # contract nets to zero and it closes on its own closing fill exactly
                    # as before. It IS held back while a contract remains — a 1-of-2
                    # partial assignment — because a short contract belonging to a CLOSED
                    # transaction is the same orphan as a stranded spread leg, only
                    # smaller; the live door
                    # (``AlpacaAccount._settle_option_leg``) leaves it OPENED for exactly
                    # that reason, and this arm would otherwise close it one pass later.
                    #
                    # An EQUITY transaction has no OPTION contract rows at all, so its net
                    # is empty, ``every_option_contract_is_flat`` reads that as "nothing
                    # open" and the everyday TP/SL close is untouched — including the
                    # partial-sale case, whose pre-existing behaviour this must not change.
                    option_contracts_still_open = not every_option_contract_is_flat(option_net)

                    # A PARTIALLY FILLED OCO LEG DOES NOT CLOSE THE TRANSACTION.
                    #
                    # ``oco_leg_filled`` is a MEMBERSHIP test — "some dependent order
                    # carrying an OCO marker is FILLED" — with no quantity anywhere in it,
                    # exactly the hole the ``tp_sl_filled`` arm below was given
                    # ``equity_position_is_flat`` to plug ("a 100-share closing fill on a
                    # 300-share transaction marked all 300 CLOSED"). This arm had the same
                    # hole and ran FIRST, so anything wearing an ``OCO-`` comment walked
                    # straight past that guard.
                    #
                    # WHAT IT COST, measured. The backtest's pledged-cover lock CLAMPS a
                    # stop-loss to the shares that are not collateralising a written call
                    # (297 held, 200 pledged -> sell 97). The clamped leg still carries the
                    # ``OCO-SL-`` comment, so this arm closed the WHOLE transaction on it:
                    # status CLOSED, ``quantity`` rewritten to the 196 that never sold, and
                    # a fabricated P&L logged on them. Those 196 shares then had no OPENED
                    # transaction — no TP/SL, invisible to every exit pass, and absent from
                    # the round-trip trade list while the equity curve still marked them —
                    # so trade-level metrics (win_rate / profit_factor / expectancy) stopped
                    # reconciling with the curve the GA scores. A partial fill is a REDUCED
                    # position, not a closed one; leaving the row OPENED is what lets the
                    # exit re-arm on the next bar and finish the job.
                    #
                    # ONLY the equity axis is added here, deliberately. The option axis has
                    # its own long-standing guard on the arm below
                    # (``option_contracts_still_open``), and wiring it in here as well would
                    # change which structures close through THIS door — a different question
                    # from the quantity hole, with its own evidence, and not this fix.
                    # ``equity_position_is_flat`` is inert for a multi-leg structure (forced
                    # True above, where the mixed-unit quantity has no meaning) and for any
                    # transaction whose fills balance, so every full close still fires here
                    # exactly as before.
                    if (oco_leg_filled and transaction.status == TransactionStatus.OPENED
                            and equity_position_is_flat):
                        filled_oco_legs = [
                            o for o in dependent_orders
                            if (o.status == OrderStatus.FILLED and
                                ("OCO-" in (o.comment or "") or o.order_type == OrderType.OCO) and
                                o.open_price)
                        ]
                        if filled_oco_legs:
                            oco_leg = filled_oco_legs[0]
                            if transaction.close_price != oco_leg.open_price:
                                transaction.close_price = oco_leg.open_price
                                has_changes = True
                                logger.debug(f"Transaction {transaction.id} close_price updated to {oco_leg.open_price} from filled OCO leg {oco_leg.id}")

                        from ba2_common.core.utils import close_transaction_with_logging
                        close_transaction_with_logging(
                            transaction=transaction,
                            account_id=self.id,
                            close_reason="oco_leg_filled",
                            session=session
                        )
                        new_status = TransactionStatus.CLOSED
                        has_changes = True

                    # OPENED -> CLOSED: a filled closing order (TP/SL) that leaves NOTHING
                    # open — on EITHER axis.
                    #
                    #   * ``option_contracts_still_open``: no option contract on this
                    #     transaction still nets open (one leg settling is not the structure
                    #     closing);
                    #   * ``equity_position_is_flat``: the shares actually balance. Without
                    #     it the arm closed a 300-share row on a 100-share fill, because
                    #     ``filled_closing_orders`` is a membership test with no quantity in
                    #     it. The option guard cannot cover this — an equity transaction has
                    #     no contract rows, so its net is empty and reads as "nothing open".
                    #
                    # A FULL close still fires here, so the everyday TP/SL path — and a
                    # structure whose every contract is flat — is untouched.
                    elif (filled_closing_orders
                          and transaction.status == TransactionStatus.OPENED
                          and not option_contracts_still_open
                          and equity_position_is_flat):
                        from ba2_common.core.utils import close_transaction_with_logging
                        close_transaction_with_logging(
                            transaction=transaction,
                            account_id=self.id,
                            close_reason="tp_sl_filled",
                            session=session
                        )
                        new_status = TransactionStatus.CLOSED
                        has_changes = True

                    # ANY STATUS -> CLOSED: If all orders are in terminal state AND nothing is
                    # still held. A transaction whose orders are all done but whose fills do not
                    # balance still owns those shares; closing it leaves them untracked (the
                    # RAPP 34 above). It stays OPENED so exit management and the breached-stop
                    # sweep keep covering it.
                    elif (all_orders_terminal and transaction.status != TransactionStatus.CLOSED
                          and equity_position_is_flat):
                        from ba2_common.core.utils import close_transaction_with_logging
                        close_transaction_with_logging(
                            transaction=transaction,
                            account_id=self.id,
                            close_reason="all_orders_terminal",
                            session=session
                        )
                        new_status = TransactionStatus.CLOSED
                        has_changes = True

                    # OPENED -> CLOSED: If filled buy and sell orders sum to match quantity
                    elif position_balanced and transaction.status != TransactionStatus.CLOSED and (total_filled_buy > 0 or total_filled_sell > 0):
                        filled_orders = [o for o in orders if o.status in executed_statuses and o.open_price]
                        if filled_orders:
                            filled_orders.sort(key=lambda x: x.created_at if x.created_at else datetime.min)
                            last_order = filled_orders[-1]
                            if transaction.close_price != last_order.open_price:
                                transaction.close_price = last_order.open_price
                                has_changes = True
                                logger.debug(f"Transaction {transaction.id} close_price updated to {last_order.open_price} from last filled order {last_order.id}")

                        from ba2_common.core.utils import close_transaction_with_logging
                        close_transaction_with_logging(
                            transaction=transaction,
                            account_id=self.id,
                            close_reason="position_balanced",
                            session=session,
                            additional_data={
                                "total_filled_buy": total_filled_buy,
                                "total_filled_sell": total_filled_sell
                            }
                        )
                        new_status = TransactionStatus.CLOSED
                        has_changes = True

                    # WAITING -> CLOSED: If all market entry orders are in terminal state without execution
                    elif all_entry_orders_terminal and transaction.status == TransactionStatus.WAITING and not has_filled_entry_order:
                        from ba2_common.core.utils import close_transaction_with_logging
                        close_transaction_with_logging(
                            transaction=transaction,
                            account_id=self.id,
                            close_reason="entry_orders_terminal_no_execution",
                            session=session
                        )
                        new_status = TransactionStatus.CLOSED
                        has_changes = True

                    # OPENED -> CLOSED: If all market entry orders are in terminal state after opening
                    elif all_entry_orders_terminal and transaction.status == TransactionStatus.OPENED and not filled_closing_orders:
                        active_dependent_orders = [o for o in dependent_orders if o.status not in terminal_statuses]
                        if not active_dependent_orders:
                            from ba2_common.core.utils import close_transaction_with_logging
                            close_transaction_with_logging(
                                transaction=transaction,
                                account_id=self.id,
                                close_reason="entry_orders_terminal_after_opening",
                                session=session
                            )
                            new_status = TransactionStatus.CLOSED
                            has_changes = True

                    # Update transaction status if changed
                    if new_status and new_status != original_status:
                        transaction.status = new_status
                        if inmem:
                            update_instance(transaction)
                        else:
                            session.add(transaction)
                        updated_count += 1
                        logger.info(f"Updated transaction {transaction.id} status: {original_status.value} -> {new_status.value}")
                    elif has_changes:
                        if inmem:
                            update_instance(transaction)
                        else:
                            session.add(transaction)
                        updated_count += 1

                if not inmem:
                    session.commit()

            logger.info(f"Successfully refreshed transactions for account {self.id}: {updated_count} transactions updated")
            return True

        except Exception as e:
            logger.error(f"Error refreshing transactions for account {self.id}: {e}", exc_info=True)
            return False

    def has_pending_closing_order(self, transaction_id: int) -> bool:
        """True if a closing order for this transaction is already WORKING (submitted, not
        yet terminal).

        Read from the transaction's root orders (``depends_on_order IS NULL``) through
        ``TransactionHelper.pending_closing_orders``: leaving out the position's own resting
        protection (OCO/TP/SL legs, brackets and standalone TP/SL orders), the oldest root
        order is the entry, and any LATER one still non-terminal is a close that hasn't
        resolved yet - a submitted close/reduce, or the net-only parent of a multi-leg close.

        Resting protection is NOT a pending close. Live Alpaca writes an OCO's stop leg as a
        HELD root row (``parent_order_id`` -> the OCO, no ``depends_on_order``), and a TP/SL
        re-placed on a filled entry as a root OCO/stop/limit. Counting those made every
        protected live position read "close pending" for as long as its bracket rested, so
        the open-positions pass silently skipped its exit rules (2026-09-26: 13 of 23 prod
        expert positions). The backtest never writes such rows, so live diverged from it.

        Callers managing open positions (deciding whether to re-evaluate exit rules / submit a
        new closing order for a transaction) MUST check this first. Without it, a transaction
        stays visible as "still open, needs managing" for every cycle a submitted close takes to
        fill - and each cycle submits ANOTHER closing order for the same position, each one
        crediting cash/reducing exposure for contracts that may already be gone. This is a
        shared standard on the interface (not a backtest- or live-only concern) because both
        sides re-evaluate open positions from ``Transaction.status`` alone and neither
        previously guarded against a close already in flight (found investigating the
        2026-07-21 options-grid trillion-scale equity runaway, where the backtest engine's
        limit-order multi-leg closes take a full bar to fill).
        """
        from ba2_common.core.trade_store import orders_where
        from ba2_common.core.TransactionHelper import TransactionHelper

        orders = orders_where(account_id=self.id, transaction_id=transaction_id, depends_on_order=None)
        return bool(TransactionHelper.pending_closing_orders(orders))

    def reconcile_externally_closed_transactions(self, grace_period_minutes: int = 5) -> int:
        """Close OPENED (or stuck-CLOSING) transactions whose symbol no longer has a position
        at the broker.

        ``refresh_transactions`` is order-driven: it closes a transaction only when the
        platform's OWN orders fill/balance/terminate. A position closed DIRECTLY at the
        broker (outside the platform) leaves the entry order FILLED (which is NOT a
        terminal status) and the protective SELL/OCO orders CANCELED, with no filled
        sell — so the order-driven logic can never close it and the trade shows "alive"
        forever. This reconciles against the broker's ACTUAL positions: if the broker
        holds no position for a symbol that still has OPENED transaction(s), close them
        as ``position_not_at_broker`` and cancel any still-resting orders.

        Safeguards:
          - If broker positions can't be fetched, do NOTHING (never close on an API error
            — an empty/failed fetch must not mass-close the book).
          - Only close when the broker has ZERO position for the symbol. A non-zero but
            smaller position (partial manual close) is a quantity mismatch handled by the
            Overview "Adjust Quantities" flow, not here.
          - Skip transactions opened within ``grace_period_minutes`` — a just-filled entry
            may not have settled into a reported broker position yet.

        Returns the number of transactions closed.
        """
        from sqlmodel import select, Session
        from ba2_common.core.db import get_db, update_instance
        from ba2_common.core.models import TradingOrder, Transaction
        from ba2_common.core.types import OrderStatus, TransactionStatus, AssetClass
        from ba2_common.core.utils import close_transaction_with_logging

        # 1) Fetch the broker's real positions. NEVER reconcile on a failure — that would
        #    risk closing the entire book if the broker API hiccups.
        try:
            positions = self.get_positions()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[Account {self.id}] reconcile: could not fetch broker positions ({e}); skipping")
            return 0
        if positions is None:
            return 0

        broker_symbols = set()
        for pos in positions:
            pos_dict = pos if isinstance(pos, dict) else dict(pos)
            sym = pos_dict.get('symbol')
            # SENTINEL, not 0. ``pos_dict.get('qty', 0)`` defaulted a MISSING key to a
            # measured zero, which is the same "unknown reads as zero" the block below
            # exists to stop.
            qty = pos_dict.get('qty', None)
            # AN UNREADABLE QUANTITY IS NOT A FLAT POSITION.
            #
            # This was ``abs(float(qty or 0)) > 1e-6``. The ``or 0`` converted None into a
            # measured zero BEFORE the except clause below -- written for exactly this
            # case -- could ever fire, so the guard was dead code. The symbol then never
            # entered ``broker_symbols``, reconcile concluded the position was gone, and
            # FORCE-CLOSED the transaction, cancelling its protective stops on the way
            # out. A broker that reports a position but not its size is telling us the
            # position EXISTS; only a quantity we actually read as ~0 is a close signal.
            try:
                if qty is None:
                    raise TypeError("no quantity reported")
                has_qty = abs(float(qty)) > 1e-6
            except (TypeError, ValueError):
                logger.error(
                    f"[Account {self.id}] reconcile: broker position for {sym!r} reports an "
                    f"UNREADABLE quantity ({qty!r}). Treating the position as STILL HELD — "
                    f"an unmeasurable size must never be read as 'flat' and force-close the "
                    f"transaction."
                )
                has_qty = True
            if sym and has_qty:
                broker_symbols.add(sym)

        cutoff = datetime.now(timezone.utc) - timedelta(minutes=grace_period_minutes)
        terminal_statuses = OrderStatus.get_terminal_statuses()
        closed_count = 0

        with Session(get_db().bind) as session:
            # OPENED (and CLOSING) transactions belonging to THIS account (transactions link
            # to an account only through their orders), mirroring refresh_transactions' join.
            # CLOSING is included because a transaction can get stuck there indefinitely: the
            # platform's own close attempt fails/cancels repeatedly (flipping status to CLOSING)
            # while the position gets closed DIRECTLY at the broker in the meantime (manually,
            # outside the platform) -- that external fill never resolves the CLOSING state since
            # order-driven refresh_transactions only reacts to the platform's OWN order fills.
            # An OPENED-only filter here left such a transaction silently unreconciled forever
            # (see the 2026-07-14 ASC incident: stuck CLOSING since 2026-07-09, only surfaced via
            # a stale bracket-retry erroring 5 days later).
            statement = select(Transaction).join(TradingOrder).where(
                TradingOrder.account_id == self.id,
                Transaction.status.in_([TransactionStatus.OPENED, TransactionStatus.CLOSING]),
            ).distinct()
            open_txns = session.exec(statement).all()

            for txn in open_txns:
                if not txn.symbol or txn.symbol in broker_symbols:
                    continue
                # Grace period: skip a freshly-opened entry that may not have settled.
                open_date = txn.open_date
                if open_date is not None:
                    if open_date.tzinfo is None:
                        open_date = open_date.replace(tzinfo=timezone.utc)
                    if open_date > cutoff:
                        continue

                txn_orders = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.transaction_id == txn.id,
                        TradingOrder.account_id == self.id,
                    )
                ).all()

                # OPTIONS GUARD: get_positions() reports EQUITY positions only, so an
                # option transaction's symbol would never match and we'd wrongly close it.
                # Option lifecycle (assignment/exercise/expiry) is reconciled separately
                # (see TradeManager._reconcile_account_option_activities). Skip options here.
                if any(o.asset_class == AssetClass.OPTION for o in txn_orders):
                    continue

                # THE CLOSE PRICE IS THE FILL THAT CLOSED THE POSITION. This used to stamp the
                # market price AT RECONCILE TIME, which is a guess. A broker-side TP fill at 24.13
                # was recorded as 23.49 (EVER tx 202, 2026-09-11), and positions sold by hand at
                # 18:16 got that day's 20:15 price (2026-06-29, 11 rows). Unknown stays unknown:
                # no fill found means no close price, logged at ERROR, never a substitute.
                fill = self._external_close_fill(txn, txn_orders)
                if fill is None:
                    logger.error(
                        f"[Account {self.id}] reconcile: no fill found that closed transaction "
                        f"{txn.id} ({txn.symbol}); closing it WITHOUT a close price, so its "
                        f"realised P/L is unknown until it is repaired by hand")
                else:
                    txn.close_price, fill_time, source = fill
                    if fill_time is not None:
                        txn.close_date = fill_time
                    logger.info(f"[Account {self.id}] reconcile: transaction {txn.id} "
                                f"({txn.symbol}) close price {txn.close_price} from {source}")

                # Cancel any still-resting orders for this transaction (the broker has
                # already released the position, so these can never fill correctly).
                for o in txn_orders:
                    if o.status not in terminal_statuses:
                        o.status = OrderStatus.CANCELED
                        session.add(o)

                logger.info(
                    f"[Account {self.id}] reconcile: {txn.symbol} no longer held at broker — "
                    f"closing OPENED transaction {txn.id} (external close)"
                )
                close_transaction_with_logging(
                    transaction=txn,
                    account_id=self.id,
                    close_reason="position_not_at_broker",
                    session=session,
                )
                session.add(txn)
                closed_count += 1

            if closed_count:
                session.commit()

        return closed_count

    def _external_close_fill(self, txn, txn_orders) -> Optional[Tuple[float, Optional[datetime], str]]:
        """``(price, fill time or None, source)`` of the fill that closed ``txn``, or None.

        Asked when the broker no longer holds the position. In order:

        1. the transaction's OWN filled closing orders (a broker-side TP/SL/OCO fill the
           order-driven refresh had not turned into a close yet). Used only when they cover the
           whole quantity; the price is their quantity-weighted average fill price
           (``TradingOrder.open_price``);
        2. the BROKER's fill history (``get_closing_fill``), for a position closed outside
           the platform.

        None when neither knows. Callers record no price then: the market price at the time of
        the check is not what the position was sold at.
        """
        from ba2_common.core.types import OrderDirection
        closing_side = OrderDirection.SELL if txn.side == OrderDirection.BUY else OrderDirection.BUY
        want = abs(float(txn.quantity or 0))
        qty = value = 0.0
        for o in txn_orders:
            if o.side != closing_side or o.status != OrderStatus.FILLED:
                continue
            px = o.open_price                 # TradingOrder's fill price ("opened at")
            q = float(o.filled_qty or o.quantity or 0)
            if px is None or q <= 0:
                continue
            qty += q
            value += q * float(px)
        if want > 0 and qty >= want - 1e-9:
            return value / qty, None, "its own filled closing order(s)"

        since = txn.open_date
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        broker = self.get_closing_fill(txn.symbol, closing_side, want, since)
        if broker is None:
            return None
        price, when = broker
        return float(price), when, "the broker's fill history"

    def get_closing_fill(self, symbol: str, side, quantity: float,
                         since: Optional[datetime]) -> Optional[Tuple[float, datetime]]:
        """``(quantity-weighted average price, time of the last fill)`` of the broker fills on
        ``side`` that closed ``quantity`` of ``symbol`` after ``since``, or None.

        The base has no fill history and answers None. Accounts that can read their broker's
        executions override it (``AlpacaAccount``)."""
        return None

    @abstractmethod
    def get_dividends(self, symbol: Optional[str] = None, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None) -> List[Dict]:
        """
        Get dividend history for this account.

        Args:
            symbol: Optional symbol to filter by. If None, returns dividends for all symbols.
            start_date: Optional start date filter.
            end_date: Optional end date filter.

        Returns:
            List[Dict]: List of dividend records, each containing:
                - symbol (str): The stock symbol
                - amount (float): NET dividend (gross - tax) in account currency. This is the
                  income actually kept and the value consumers (income/charts) should use.
                - gross_amount (float): Gross dividend before tax withholding.
                - tax_withheld (float): Tax withheld on the dividend (positive number, e.g., 0.12). Defaults to 0.0.
                - date (datetime): Date the dividend was received
                - drip_quantity (float | None): Number of shares reinvested via DRIP, if applicable
                  (None for non-reinvested / cash dividends)
                - drip_price (float | None): Price per share for DRIP reinvestment, if applicable
        """
        pass

    @abstractmethod
    def get_filled_trades(self, symbol: Optional[str] = None, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None) -> List[Dict]:
        """
        Get filled trade history for this account.

        Args:
            symbol: Optional symbol to filter by. If None, returns trades for all symbols.
            start_date: Optional start date filter.
            end_date: Optional end date filter.

        Returns:
            List[Dict]: Each containing:
                - symbol (str): The stock symbol
                - qty (float): Filled quantity (always positive)
                - side (str): 'BUY' or 'SELL'
                - date (datetime): Date the trade was filled
                - price (float): Fill price per share
        """
        pass

    @abstractmethod
    def get_balance_history(self, start_date: Optional[datetime] = None, end_date: Optional[datetime] = None) -> List[Dict]:
        """
        Get historical balance/equity data for the account.

        Args:
            start_date: Optional start date filter.
            end_date: Optional end date filter.

        Returns:
            List[Dict]: List of balance snapshots, each containing:
                - date (datetime): Snapshot date
                - net_liquidating_value (float): Total account value
                - cash_balance (float): Cash portion
                - equity_value (float): Equity/positions portion
        """
        pass


# The concrete sizing helpers defined ON this interface are tapped here; __init_subclass__ only
# runs for subclasses (AccountInterface and every broker).
tap_account_methods(ReadOnlyAccountInterface)
