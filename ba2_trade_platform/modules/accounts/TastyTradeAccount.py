import json
import asyncio
import threading
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_DOWN
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import replace

from tastytrade.order import InstrumentType as TTInstrumentType
from tastytrade.order import NewOrder, OrderAction, OrderTimeInForce
from tastytrade.order import OrderStatus as TTOrderStatus
from tastytrade.order import OrderType as TTOrderType
from tastytrade.utils import TastytradeError

from sqlmodel import select

from ba2_common.core.tastytrade_symbols import (
    UnmappableTastytradeSymbol, from_tastytrade_equity_symbol, is_tastytrade_equity_symbol,
    to_tastytrade_equity_symbol,
)

from ...logger import logger
from ...core.db import add_instance, get_db, get_instance, update_instance, InstanceNotFound
from ...core.models import Position, TradingOrder, Transaction
from ...core.pending_cancel import mark_pending_cancel
from ...core.types import BrokerOrderErrorReason, OrderDirection, OrderStatus
from ...core.types import OrderType as CoreOrderType
from ...core.account_types import (
    AccountSnapshot, CashTransfer, MarginInfo, MarketHours, OrderImpact,
    CASH_TRANSFER_DEPOSIT, CASH_TRANSFER_DIVIDEND, CASH_TRANSFER_WITHDRAWAL,
    MARGIN_SOURCE_CACHED, MARGIN_SOURCE_DEFAULT, MARGIN_SOURCE_POSITION,
    MARKET_HOURS_SOURCE_BROKER,
)
from ...core.interfaces import AccountInterface


#: The smallest DOLLAR value TastyTrade will accept for a FRACTIONAL equity order.
#: Verified against the user's real production account on 2026-08-21 by
#: ``POST /accounts/{n}/orders/dry-run``, which rejected BOTH a 0.05 and a 0.05715
#: share order of SCHD (~$34, so ~$1.70 and ~$1.94 of value) with HTTP 422:
#:
#:     below_notional_value_minimum: Fractional equities orders cannot have a
#:     notional value less than $5.
#:
#: DOLLARS, not shares -- it is published on ``MarginInfo.min_fractional_notional``
#: and must never be written to ``MarginInfo.min_order_size``, which is a SHARE
#: count. It binds FRACTIONAL orders only (the broker's own wording), so a
#: whole-share order in a sub-$5 stock is unaffected.
MIN_FRACTIONAL_NOTIONAL_USD = 5.0


# SHARE-CLASS SPELLING. The platform writes ``BRK.B``, TastyTrade ``BRK/B``, and TastyTrade silently leaves a dotted
# symbol out of its replies (``/market-data/by-type``, probed 2026-12-05) -- so every symbol SENT to the broker goes
# through ``to_tastytrade_equity_symbol`` and every equity symbol READ from it through
# ``from_tastytrade_equity_symbol`` (``ba2_common.core.tastytrade_symbols``). A symbol without a defined spelling is
# refused and named, never sent as-is.

def _platform_symbol_of(raw, instrument_type=None):
    """An order / history row's symbol in the PLATFORM's spelling.

    An equity (or the equity underlying of an equity option) in TastyTrade's spelling becomes the platform's
    (``BRK/B`` -> ``BRK.B``). Anything else -- a future ``/ESZ6``, a crypto pair, an OCC string, a row of another
    instrument type -- is not a platform equity and is returned exactly as the broker wrote it, as before: it
    matches no equity transaction either way."""
    if instrument_type is not None and instrument_type not in (TTInstrumentType.EQUITY,
                                                               TTInstrumentType.EQUITY_OPTION):
        return raw
    return from_tastytrade_equity_symbol(raw) if is_tastytrade_equity_symbol(raw) else raw


class EmptyTastytradeError(TastytradeError):
    """A ``TastytradeError`` the SDK raised with NO message, re-raised carrying a diagnostic.

    Subclasses ``TastytradeError`` on purpose: anything already catching the SDK error
    (including the broad ``except Exception`` blocks in this adapter) keeps catching it,
    and ``__cause__`` still points at the original so the traceback is unchanged. The
    distinct TYPE is what lets ``_classify_order_error`` recognise the case after the
    message has been replaced, instead of pattern-matching text we ourselves wrote.
    """


class _ZeroQuantityAfterRounding(Exception):
    """Rounding a quantity onto the broker's grid left nothing to send.

    A SKIP, not a failure: nothing was rejected and nothing is wrong with the account,
    so ``_submit_order_impl`` marks the row CANCELED with the reason and never ERROR --
    the same rule AlpacaAccount applies through ``_record_fractional_adjustment``. It is
    its own type precisely so it can be caught BEFORE the broad
    ``except Exception -> _handle_order_submit_error`` that owns real broker faults.
    """




# ---------------------------------------------------------------------------
# SHARE MOVEMENTS (the Overview heatmap's "My P/L" from the broker's own history)
#
# One RAW row of TastyTrade's ``/accounts/<n>/transactions`` (https://developer.tastytrade.com/reference/transactions/;
# values are strings, ``id`` / ``reverses-id`` numbers) -> a share movement, a refusal, or None (ignored). Parsed from
# the JSON on purpose: tastytrade 12.4.1's ``Transaction`` model rejects documented values (action ``Allocate``,
# instrument ``Event Contract``), which would fail the whole read for one row.
#
# CASH FIRST: a ``Money Movement`` row with no quantity (missing, empty or zero) moves cash only -- a cash dividend,
# interest, a fee, a withholding, a deposit -- and is IGNORED whatever its instrument type, symbol or sub-type (a
# dividend ETF pays every month: refusing these would make every month / year n/a). A ``Money Movement`` WITH a
# non-zero quantity falls through to the rules below.
#
# THE RULE IS THE INSTRUMENT: a tile is an EQUITY position and only an ``Equity`` row can change it.
#   (a) a row of a KNOWN non-Equity instrument (``_NON_EQUITY_INSTRUMENTS``) is IGNORED whatever its transaction type,
#       with two exceptions that can move shares without a provable ``Equity`` row (kind ``tile_only``: they refuse
#       the tile of their symbol / underlying when one is held, and nothing when none is -- never the whole account):
#       an ``Equity Option`` ASSIGNMENT or EXERCISE (sub-type / description containing "assign" or "exercis", or any
#       ``Receive Deliver`` that is not recognisably an expiration, "expir"; one without an underlying symbol is
#       ``other``, which refuses the whole account), and any ``Equity Offering`` or ``Warrant`` row. Option TRADES and
#       EXPIRATIONS stay ignored;
#   (b) an ``Equity`` row is a MOVEMENT when it is a ``Trade`` with a recognised action (Buy / Buy to Open / Buy to
#       Close = +, Sell / Sell to Open / Sell to Close = -) or a reinvested dividend (``Trade`` or ``Receive Deliver``
#       with sub-type ``Dividend``, no action or a buy action = +), with a positive quantity, a positive price, a
#       timezone and no ``reverses-id``;
#   (c) ANY OTHER ``Equity`` row (a Receive Deliver that is not a reinvested dividend, ``Allocate``, no price, zero
#       quantity, a ``reverses-id``, anything unrecognised) is a REFUSAL of its symbol (kind ``other``); a row whose
#       sub-type or description marks a split, symbol change, merger or spin-off refuses the whole account (``split``)
#       -- except a plain SHARE SPLIT of a named symbol (sub-type ``Forward Split`` / ``Reverse Split``, nothing in
#       the row marking another corporate action), which changes that one symbol's share count and refuses only its
#       tile (``tile_only``; seen on the live account: SOXX 3-for-1, 2026-11-05, one row out and one row in);
#   (d) a row with a MISSING or ``Unknown`` instrument is ignored only when it carries no symbol, no underlying symbol
#       and no quantity (plain cash: interest, fees, deposits, cash dividends); otherwise it is a REFUSAL of its symbol /
#       underlying (the heatmap refuses the whole account when that maps to no tile). An instrument type the reference
#       does not list is refused the same way.
# ---------------------------------------------------------------------------

_NON_EQUITY_INSTRUMENTS = frozenset({"Bond", "Cryptocurrency", "Currency Pair", "Event Contract",
                                     "Fixed Income Security", "Future", "Future Option", "Index", "Liquidity Pool"})
#: Instruments whose every row refuses the held tile of its symbol / underlying (rule (a)'s exceptions).
_TILE_REFUSING_INSTRUMENTS = frozenset({"Equity Offering", "Warrant"})
OPTION_DELIVERY_REASON = "an option assignment or exercise in the period: the share delivery cannot be verified"
_SHARE_ACTIONS = {"Buy": 1.0, "Buy to Open": 1.0, "Buy to Close": 1.0,
                  "Sell": -1.0, "Sell to Open": -1.0, "Sell to Close": -1.0}
_CORPORATE_ACTION_WORDS = ("split", "symbol change", "merger", "spin", "reorganization", "name change")
#: Sub-types of a plain share split: the row names the one symbol whose share count changed (rule (c)).
_SHARE_SPLIT_SUB_TYPES = frozenset({"Forward Split", "Reverse Split"})
#: Rows asked per page (the server may answer with fewer: its ``pagination`` block says how many).
SHARE_HISTORY_PER_PAGE = 250
#: Pages read at most; more = an incomplete read (``ShareHistoryPageCap``).
SHARE_HISTORY_MAX_PAGES = 40
#: One page request may take this long (not the adapter's generic 180 s); the event loop is the trading code's.
SHARE_HISTORY_PAGE_TIMEOUT_S = 10.0


class ShareHistoryIncomplete(ValueError):
    """The share-movement read could not PROVE it read every row of the requested range."""
    heatmap_kind = "incomplete"


class ShareHistoryPageCap(ShareHistoryIncomplete):
    """The history did not end within ``SHARE_HISTORY_MAX_PAGES`` pages."""
    heatmap_kind = "page_cap"


class ShareHistoryStopped(TimeoutError):
    """The caller's stop flag ended the read between two pages."""
    heatmap_kind = "stopped"


class ShareHistoryReadFailed(RuntimeError):
    """A page request failed (``heatmap_kind`` ``page_timeout`` when it ran out of time). The message carries no
    account number."""
    heatmap_kind = "failed"


def _text(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _number(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _instant(value) -> Optional[datetime]:
    """A tz-aware UTC instant from the API's ISO string, or None (missing, unparsable, no timezone)."""
    from datetime import timezone as _tz
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(_tz.utc) if moment.tzinfo is not None and moment.utcoffset() is not None else None


def classify_transaction(item: Dict) -> Optional[Dict]:
    """``None`` for an ignored row, else ``{id, symbol, underlying, quantity (signed | None), price | None,
    executed_at (UTC | None), kind (trade | split | other | tile_only), detail, transaction_type, sub_type,
    instrument_type,
    action, reverses_id}`` -- the rule is in the block comment above."""
    instrument = _text(item.get("instrument-type"))
    if instrument in _NON_EQUITY_INSTRUMENTS:
        return None
    ttype, sub = _text(item.get("transaction-type")), _text(item.get("transaction-sub-type"))
    action, description = _text(item.get("action")), _text(item.get("description")) or ""
    symbol, underlying = _text(item.get("symbol")), _text(item.get("underlying-symbol"))
    qty, price = _number(item.get("quantity")), _number(item.get("price"))
    rid, reverses = item.get("id"), item.get("reverses-id")
    executed = _instant(item.get("executed-at"))
    if ttype == "Money Movement" and not qty:
        return None                                       # cash only (see CASH FIRST above)
    if instrument in (None, "Unknown") and not symbol and not underlying and not qty:
        return None                                       # plain cash: interest, fees, deposits, cash dividends
    detail = f"{ttype or '?'} / {sub or '?'}"
    out = {"id": rid if isinstance(rid, int) and not isinstance(rid, bool) else None, "symbol": symbol,
           "underlying": underlying, "quantity": qty, "price": price if price and price > 0 else None,
           "executed_at": executed, "kind": "other", "detail": f"unrecognised transaction row ({detail})",
           "transaction_type": ttype, "sub_type": sub, "instrument_type": instrument, "action": action,
           "reverses_id": reverses if isinstance(reverses, int) and not isinstance(reverses, bool) else None}
    marks = f"{sub or ''} {description}".lower()
    if instrument == "Equity Option":
        delivery = ("assign" in marks or "exercis" in marks
                    or (ttype == "Receive Deliver" and "expir" not in marks))
        if not delivery:
            return None                                    # an option trade or an expiration
        if not underlying:
            return dict(out, detail=f"an option assignment or exercise without an underlying symbol ({detail})")
        return dict(out, kind="tile_only", price=None, detail=OPTION_DELIVERY_REASON)
    if instrument in _TILE_REFUSING_INSTRUMENTS:
        return dict(out, kind="tile_only", price=None,
                    detail=f"an {instrument} row in the period ({detail}): its effect on the shares cannot be verified")
    if (instrument == "Equity" and symbol and sub in _SHARE_SPLIT_SUB_TYPES
            and not any(word in marks for word in _CORPORATE_ACTION_WORDS if word != "split")):
        return dict(out, kind="tile_only", price=None,
                    detail=f"a share split of this symbol ({detail}): the broker's history cannot price it")
    if any(word in marks for word in _CORPORATE_ACTION_WORDS):
        return dict(out, kind="split", price=None, detail=f"a corporate action ({detail})")
    if instrument != "Equity":
        return out                                         # (d) and instrument types the reference does not list
    clean = (executed is not None and qty is not None and qty > 0 and out["price"] is not None
             and out["reverses_id"] is None)
    if clean and ttype == "Trade" and sub != "Dividend" and action in _SHARE_ACTIONS:
        return dict(out, quantity=_SHARE_ACTIONS[action] * qty, kind="trade", detail=detail)
    if clean and ttype in ("Trade", "Receive Deliver") and sub == "Dividend" and (
            action is None or _SHARE_ACTIONS.get(action) == 1.0):
        return dict(out, quantity=qty, kind="trade", detail=f"{detail} (reinvested dividend)")
    return out


class TastyTradeAccount(AccountInterface):
    """
    Trading account interface for TastyTrade brokerage.

    Uses the tastytrade Python SDK 12.x (async) driven from a persistent
    background event loop, so the httpx client's connections are never invalidated
    by a closed loop.

    ``supports_trading`` is deliberately NOT pinned here -- it is inherited as True
    from AccountInterface. It is read from the CLASS at ui/pages/settings.py:1435 and
    from the INSTANCE at core/TradeManager.py:921 and :1223; a local pin is exactly
    what made those reads disagree.

    Supported: equity market/limit/stop/stop-limit submission, cancellation, order and
    position refresh, order preview (dry run), account snapshot, cash transfers and
    per-symbol margin metadata.

    Out of scope (explicitly unsupported below, never silently half-working):
    ``modify_order``, TP/SL adjustment, complex orders and OptionsAccountInterface.

    TWO SDK TRAPS:
      * ``Account.place_order``'s ``dry_run`` DEFAULTS TO True (account.py:877) --
        every real submission passes ``dry_run=False`` explicitly.
      * ``NewOrder.price_effect`` is a computed field derived from the SIGN of
        ``price`` (order.py:264-276) -- never set it by hand.
    """

    #: TastyTrade protective-leg management is out of scope here, so the adjust_*
    #: methods raise NotImplementedError. Declaring it makes
    #: ``AccountInterface.submit_order`` refuse a ``tp_price``/``sl_price`` request
    #: BEFORE it opens anything, instead of filling the entry and then logging that
    #: the stop could not be placed -- which handed the caller a live, unprotected
    #: position as the success value.
    supports_protective_legs = False

    def __init__(self, id: int):
        super().__init__(id)
        self._session = None
        self._account = None
        self._authentication_error = None
        # Persistent event loop for this account instance so the httpx
        # async client's connections are never invalidated by a closed loop.
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._loop_thread.start()

        try:
            required_settings = ["client_secret", "refresh_token", "account_id"]
            missing = [k for k in required_settings if k not in self.settings or self.settings[k] is None]
            if missing:
                error_msg = f"Missing required settings: {', '.join(missing)}"
                self._authentication_error = error_msg
                logger.error(f"TastyTradeAccount {id}: {error_msg}")
                raise ValueError(error_msg)

            self._connect()
            logger.info(f"TastyTrade session initialized for account {id}.")
        except Exception as e:
            self._authentication_error = self._describe_broker_error(e, "session initialisation")
            logger.error(
                f"Failed to initialize TastyTrade session for account {id}: "
                f"{self._authentication_error}", exc_info=True)
            raise

    #: Wall-clock budget for ONE SDK call. The old hardcoded 30s was routinely
    #: exceeded by paginated calls (a full order history, a year of transactions),
    #: and because every caller wraps _run_async in `except Exception: return []`,
    #: a timeout surfaced as "the broker has no data" instead of as a failure.
    _ASYNC_TIMEOUT_SECONDS = 180

    def _run_async(self, coro, timeout: Optional[float] = None):
        """Run an async coroutine on this account's persistent event loop.

        Args:
            coro: the coroutine to drive.
            timeout: seconds to wait; ``None`` uses ``_ASYNC_TIMEOUT_SECONDS``.

        Raises:
            TimeoutError: naming the account and the budget, so the caller's
                ``logger.error`` says WHY it produced nothing. The pending future is
                cancelled first so the loop does not keep the request alive.
        """
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        limit = self._ASYNC_TIMEOUT_SECONDS if timeout is None else timeout
        try:
            return future.result(timeout=limit)
        except FutureTimeoutError as e:
            future.cancel()
            raise TimeoutError(
                f"[Account {self.id}] TastyTrade call timed out after {limit}s"
            ) from e

    def _is_sandbox(self) -> bool:
        """Whether this account targets TastyTrade's sandbox (certification) API.

        Read through ``get_setting_with_interface_default`` rather than
        ``self.settings.get('is_test', False)``. The settings property seeds every
        DECLARED key to ``None``, so ``.get(key, default)`` never returns the default
        for a never-saved key; and a legacy row holding the literal string ``"None"``
        (the str(None) write bug) coerces to ``True`` under ``bool()``, which would
        silently point a PRODUCTION account at the sandbox.
        ``get_setting_with_interface_default`` treats ``"None"`` as unset.
        """
        return bool(self.get_setting_with_interface_default("is_test", log_warning=False))

    def _connect(self):
        """Establish connection to TastyTrade API."""
        from tastytrade.account import Account as TastyAccount

        is_test = self._is_sandbox()

        # Create session on the persistent loop so httpx client binds to it
        self._session = self._run_async(self._create_session_async(
            provider_secret=self.settings["client_secret"],
            refresh_token=self.settings["refresh_token"],
            is_test=is_test,
        ))

        # Fetch the specific account by account number
        target_id = self.settings["account_id"]
        self._account = self._run_async(TastyAccount.get(self._session, account_number=target_id))

        if self._account is None:
            raise ValueError(f"Account {target_id} not found on TastyTrade.")

    @staticmethod
    async def _create_session_async(provider_secret, refresh_token, is_test):
        """Create TastyTrade session on the async loop so httpx client binds correctly."""
        from tastytrade.session import Session as TastySession
        return TastySession(
            provider_secret=provider_secret,
            refresh_token=refresh_token,
            is_test=is_test,
        )

    def _check_authentication(self) -> bool:
        if self._session is None or self._account is None:
            logger.error(f"TastyTradeAccount {self.id}: Not authenticated - {self._authentication_error}")
            return False
        return True

    def _require_session(self) -> None:
        if not self._check_authentication():
            raise ConnectionError(f"TastyTradeAccount {self.id}: not authenticated with the broker")

    # ------------------------------------------------------------------
    # EMPTY BROKER ERRORS
    #
    # `tastytrade.utils.validate_response` (venv .../tastytrade/utils.py:240-258)
    # builds its exception message ONLY from error objects that carry BOTH a `code`
    # and a `message` (or a `domain` + a `reason`):
    #
    #     errors = content.get("errors") or [content]
    #     message = ""
    #     for error in errors:
    #         if "code" in error and "message" in error: message += ...
    #         elif "domain" in error and "reason" in error: message += ...
    #         else: logger.debug(f"Unknown error type: {error}")
    #     raise TastytradeError(message)
    #
    # An error carrying a `message` and NO `code` therefore appends nothing and the
    # reason is thrown away: `TastytradeError("")`, args == ("",).
    #
    # That is not hypothetical. Probing the live account on 2026-08-21, EVERY write
    # endpoint -- place_order with dry_run=True included -- answered
    #     HTTP 403 {"error":{"message":"Token has insufficient scopes for this request"}}
    # and the adapter caught `TastytradeError('')`. Submission recorded a
    # `TradingOrder.comment` of exactly "[unknown] ": a failed order with, literally,
    # no explanation for the user.
    #
    # The vendor file lives in venv/ and is wiped by the next
    # `pip install -r requirements.txt`, so the substitution is made HERE.
    # ------------------------------------------------------------------

    #: Appended to an empty error. FRONT-LOADED ON PURPOSE:
    #: `AccountInterface._handle_order_submit_error` truncates the message at 180 chars
    #: for `TradingOrder.comment`, and that comment is the whole of what the Pending
    #: Orders UI shows. The operation, the diagnosis and the broker's own 403 wording
    #: therefore all sit inside the first 180 characters; the SDK forensics and the
    #: next action come after, where truncation costs nothing. Do not reorder this.
    _EMPTY_BROKER_ERROR_HINT = (
        "most likely the OAuth token lacks the scope this endpoint needs "
        "(HTTP 403 'Token has insufficient scopes for this request'). "
        "The SDK builds its message only from errors that carry a 'code', so that 403 "
        "-- which carries none -- reaches us as TastytradeError('') with the reason "
        "discarded (tastytrade/utils.py:240-258). Check the token's scopes first: a "
        "read-only token 403s every write endpoint."
    )

    #: TastyTrade's refusal code for an opening MARKET order outside session hours.
    #: It applies to a DRY RUN too -- the SDK routes preview_order_impact through
    #: place_order(dry_run=True), so an out-of-hours preview raises exactly as a
    #: submission would. That is expected, not a fault: it is why a capital
    #: requirement cannot be measured out of hours.
    #:
    #: Matched as a SUBSTRING of the broker's own message, which is returned verbatim
    #: by _describe_broker_error.
    _CLOSED_MARKET_PREVIEW_CODE = "tif_no_after_hours_opening_market_orders"

    #: TastyTrade's refusal codes that are the broker's VERDICT on the order itself: it will not
    #: take this order however it is priced or sized, and it answers a DRY RUN in exactly the
    #: words it answers the submission in. A preview that raises one of them is therefore a
    #: refusal (``OrderImpact.accepted=False``), not a preview that could not be made.
    #:
    #: ``closing_only`` -- "<SYM> is currently set to closing only. Only closing trades may be
    #: submitted at this time." Prod, 2026-11-23: 27 of an allocation's 58 previews, returned as
    #: "no precheck", so all 27 buys were sent and refused again.
    #:
    #: ONLY codes observed live, one by one. Any other reply stays "no precheck" and is logged
    #: at ERROR: a code nobody has characterised may be transient, and a row dropped from a plan
    #: on a guess is a buy the user never sees refused.
    #:
    #: Matched at the START of a line of the broker's message, which is where the SDK puts the
    #: code ("{code}: {message}\n" per error, tastytrade/utils.py ``validate_response``).
    _ORDER_REFUSAL_PREVIEW_CODES = ("closing_only",)

    @classmethod
    def _order_refusal_in(cls, described: str) -> bool:
        """Whether the broker's message carries one of ``_ORDER_REFUSAL_PREVIEW_CODES``."""
        return any(line.strip().startswith(f"{code}:")
                   for line in described.splitlines()
                   for code in cls._ORDER_REFUSAL_PREVIEW_CODES)

    @classmethod
    def _describe_broker_error(cls, exc: Exception, operation: str) -> str:
        """A human-actionable rendering of a broker exception, for logs and comments.

        A NON-EMPTY broker message is returned VERBATIM -- the broker knows more about
        its own rejection than this adapter does, and overwriting real detail with a
        guess would be a worse bug than the one being fixed here.

        Only an empty (or whitespace-only) message is substituted, and the substitute
        names the OPERATION plus the cause an empty TastyTrade error actually had in
        production. Whitespace counts as empty because the SDK's loop appends
        "{code}: {message}\\n" per error, so a partially unparsed response yields a
        bare newline.

        Args:
            exc: the exception caught from an SDK call.
            operation: what was being attempted, as a noun phrase ("order submission",
                "order cancellation", ...). It is what tells the reader WHICH call
                lost its reason -- a comment saying only "empty error" is barely
                better than the empty string.
        """
        message = str(exc).strip()
        if message:
            return message
        if isinstance(exc, TastytradeError):
            return (f"empty TastytradeError during {operation} -- "
                    f"{cls._EMPTY_BROKER_ERROR_HINT}")
        # Not a broker error at all (an SDK-internal failure, say). The scope hint
        # would be a fabricated diagnosis, so only the type and the operation are
        # reported -- still strictly more than the empty string.
        return (f"{type(exc).__name__} raised with NO message during {operation}; "
                f"the failure carried no reason at all")

    def _explain_broker_error(self, exc: Exception, operation: str) -> Exception:
        """The exception to hand to code that renders ``str(exc)`` for a HUMAN.

        Returns ``exc`` unchanged whenever it already says something. An empty one is
        re-wrapped in ``EmptyTastytradeError`` carrying ``_describe_broker_error``'s
        diagnostic, with ``__cause__`` set to the original.

        This exists because ``AccountInterface._handle_order_submit_error`` writes
        ``f"[{reason.value}] {str(exc)[:180]}"`` into ``TradingOrder.comment``:
        classifying the failure is not enough on its own, the MESSAGE has to carry the
        explanation too, and that is the only thing the Pending Orders UI shows.
        """
        if str(exc).strip():
            return exc
        explained = EmptyTastytradeError(self._describe_broker_error(exc, operation))
        explained.__cause__ = exc
        return explained

    #: Substrings marking a rejection as an AUTH/PERMISSION failure rather than an
    #: order problem. Matched against the LOWERCASED message. Deliberately narrow:
    #: every one of these is unambiguously about the credential, so none can swallow a
    #: genuine order rejection into the auth bucket.
    _AUTH_ERROR_MARKERS = (
        "insufficient scope",   # covers "insufficient scopes" too
        "unauthorized",
        "not authorized",
        "forbidden",
        "invalid_grant",
        "invalid token",
        "token expired",
        "expired token",
    )

    def _classify_order_error(self, exc: Exception) -> BrokerOrderErrorReason:
        """Map a TastyTrade submission failure onto the shared taxonomy.

        Recognises exactly ONE class of failure today -- the auth/scope rejection that
        was observed live -- and leaves everything else UNKNOWN. Guessing at
        INSUFFICIENT_FUNDS / WASH_TRADE from message text this broker has never
        actually been seen to emit would be inventing a mapping; UNKNOWN already keeps
        the broker's own words in the comment, which is the honest answer for a
        rejection nobody has characterised yet.

        UNAUTHORIZED (not UNKNOWN) matters because the two are acted on differently by
        a human: UNKNOWN says "read the broker's message", UNAUTHORIZED says "the
        credential is refused, nothing about the order will help". It is NEVER
        STOP_THROUGH_MARKET, which is the only reason
        ``AccountInterface._handle_order_submit_error`` resubmits on -- a 403 is
        permanent until the token is re-authorized, so a retry can only loop.
        """
        message = str(exc).strip().lower()
        # An empty TastytradeError IS the scope rejection in every case observed so
        # far; matched on TYPE so it still classifies after _explain_broker_error has
        # replaced the message.
        if isinstance(exc, EmptyTastytradeError):
            return BrokerOrderErrorReason.UNAUTHORIZED
        if isinstance(exc, TastytradeError) and not message:
            return BrokerOrderErrorReason.UNAUTHORIZED
        if any(marker in message for marker in self._AUTH_ERROR_MARKERS):
            return BrokerOrderErrorReason.UNAUTHORIZED
        return BrokerOrderErrorReason.UNKNOWN

    @staticmethod
    def get_settings_definitions() -> Dict[str, Any]:
        return {
            "client_secret": {
                "type": "str",
                "required": True,
                "secret": True,
                "description": "OAuth provider secret (mapped to provider_secret in SDK)"
            },
            "refresh_token": {
                "type": "str",
                "required": True,
                "secret": True,
                "description": "OAuth refresh token"
            },
            "account_id": {
                "type": "str",
                "required": True,
                "description": "TastyTrade account number"
            },
            "is_test": {
                "type": "bool",
                "required": False,
                "default": False,
                "description": "Use sandbox/test environment"
            }
        }

    def get_balance(self) -> Optional[float]:
        if not self._check_authentication():
            return None
        try:
            balances = self._run_async(self._account.get_balances(self._session))
            return float(balances.net_liquidating_value)
        except Exception as e:
            logger.error(f"[Account {self.id}] Error getting balance: "
                f"{self._describe_broker_error(e, 'the balance fetch')}", exc_info=True)
            return None

    def get_account_info(self) -> Dict[str, Any]:
        if not self._check_authentication():
            return {}
        try:
            balances = self._run_async(self._account.get_balances(self._session))
            return {
                "account_number": self._account.account_number,
                "account_type": self._account.account_type_name,
                # `buying_power` MUST be present and MUST come first among the
                # spendable-balance keys: MarketExpertInterface._get_actual_available_balance
                # probes buying_power -> cash -> cash_balance -> equity_buying_power and
                # takes the FIRST hit. Without it the probe fell through to cash_balance
                # and margin buying power was silently ignored.
                "buying_power": float(balances.equity_buying_power),
                "net_liquidating_value": float(balances.net_liquidating_value),
                "cash_balance": float(balances.cash_balance),
                "equity_buying_power": float(balances.equity_buying_power),
                "derivative_buying_power": float(balances.derivative_buying_power),
                "long_equity_value": float(balances.long_equity_value),
                "short_equity_value": float(balances.short_equity_value),
                "margin_equity": float(balances.margin_equity),
                "maintenance_requirement": float(balances.maintenance_requirement),
                "pending_cash": float(balances.pending_cash),
                "cash_available_to_withdraw": float(balances.cash_available_to_withdraw),
                "supports_trading": self.supports_trading,
            }
        except Exception as e:
            logger.error(f"[Account {self.id}] Error getting account info: "
                f"{self._describe_broker_error(e, 'the account-info fetch')}", exc_info=True)
            return {}

    #: Wall-clock budget for the Overview widget's balances read: a person is waiting.
    _BROKER_BALANCES_TIMEOUT_SECONDS = 30

    def get_broker_balances(self):
        """TastyTrade's own balance fields, raw names and values, for the Overview widget.

        Reads the RAW ``GET /accounts/{n}/balances/USD`` payload, not the SDK's typed
        ``AccountBalance``: that model (tastytrade 12.4.1) declares no
        ``cash-settle-balance``, ``total-settle-balance`` or
        ``intraday-equities-cash-amount``, and pydantic drops undeclared keys -- yet those
        are exactly the figures that separate settled cash from the margin debit. The
        request goes through ``Session._get`` (the SDK's own call inside ``get_balances``);
        ``tests/test_broker_balances.py`` pins that it still exists. Effect-signed fields
        are signed as the SDK signs them (``broker_balances.TASTYTRADE_EFFECT_SIGNED``).

        Read-only. Raises ``BrokerBalancesError`` (redacted: no account number, no token).
        """
        from .broker_balances import (
            BrokerBalancesError, raise_redacted, redact_error_text, sensitive_values, tastytrade_rows,
        )
        account_number = getattr(self._account, 'account_number', None)
        values = sensitive_values(self.settings, extra=(account_number,))
        if not self._check_authentication():
            raise BrokerBalancesError(redact_error_text(
                f'not authenticated with TastyTrade: {self._authentication_error}', values))
        try:
            payload = self._run_async(
                self._session._get(f'/accounts/{account_number}/balances/USD'),
                timeout=self._BROKER_BALANCES_TIMEOUT_SECONDS)
        except Exception as e:
            raise_redacted(self.id, e, self._describe_broker_error(e, 'the broker-balances fetch'), values)
        if not isinstance(payload, dict):
            raise BrokerBalancesError(
                f'TastyTrade balances reply is a {type(payload).__name__}, not an object')
        return tastytrade_rows(payload)

    def _is_margin_account(self) -> bool:
        """Whether this is a Reg-T margin account (``Account.margin_or_cash``)."""
        return str(getattr(self._account, "margin_or_cash", "") or "").strip().lower() == "margin"

    def get_account_snapshot(self) -> AccountSnapshot:
        """Broker-agnostic cash / equity / buying-power view of this account.

        Overrides the base tolerant probe: TastyTrade returns a typed AccountBalance,
        so every field is read directly.

        Never fabricates a number -- a field TastyTrade did not supply stays ``None``,
        and a failed fetch returns an ALL-NONE snapshot, which is a legitimate "the
        broker told us nothing" result the caller must refuse to plan on. Zeros would
        be indistinguishable from a real flat account.

        ``margin_multiplier`` is the Reg-T leverage the allocation engine uses as its
        conservative ``default_bp_factor``: 2.0 for a margin account, 1.0 for cash.
        """
        if not self._check_authentication():
            return AccountSnapshot()
        try:
            balances = self._run_async(self._account.get_balances(self._session))
        except Exception as e:
            logger.error(f"[Account {self.id}] Error getting account snapshot: "
                f"{self._describe_broker_error(e, 'the account-snapshot fetch')}", exc_info=True)
            return AccountSnapshot()

        def _num(name):
            value = getattr(balances, name, None)
            if value is None:
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        def _marked_total(equity_field, derivative_field):
            """One side's TOTAL marked value: equities PLUS derivatives.

            ``long_market_value``/``short_market_value`` mean TOTAL marked exposure of the
            one pot of equity (see ReadOnlyAccountInterface._gross_stock_exposure_from) --
            Alpaca's own figures already include option positions. Reporting only
            ``*_equity_value`` here would make an account holding nothing but options read
            as flat, and the account-wide margin ceiling would let it lever without limit.

            ``None`` when EITHER component is missing: the sum of a known and an unknown is
            unknown, and a partial total silently UNDERSTATES exposure, which is the
            direction that admits orders. (Both fields are required on tastytrade's
            AccountBalance, so in practice this is the failed-fetch case.)
            """
            equity_part, derivative_part = _num(equity_field), _num(derivative_field)
            if equity_part is None or derivative_part is None:
                return None
            return equity_part + derivative_part

        is_margin = self._is_margin_account()
        net_liquidation = _num("net_liquidating_value")
        short_marked = _marked_total("short_equity_value", "short_derivative_value")
        return AccountSnapshot(
            cash=_num("cash_balance"),
            equity=net_liquidation,
            net_liquidation=net_liquidation,
            buying_power=_num("equity_buying_power"),
            non_marginable_buying_power=_num("cash_available_to_withdraw"),
            option_buying_power=_num("derivative_buying_power"),
            margin_multiplier=2.0 if is_margin else 1.0,
            is_margin_account=is_margin,
            long_market_value=_marked_total("long_equity_value", "long_derivative_value"),
            # NEGATED ON PURPOSE. AccountSnapshot pins short_market_value as NEGATIVE
            # while shorts are held (the Alpaca convention), but TastyTrade's
            # short-*-value fields are POSITIVE MAGNITUDES. Passing them through unchanged
            # makes gross exposure broker-dependent: long + abs(short) and long - short
            # disagree, and no fixture with a zero short can tell the difference.
            short_market_value=(-short_marked if short_marked is not None else None),
            # TastyTrade's pending_cash is SIGNED (positive = incoming); it is reported
            # as-is rather than clamped, so the caller sees what the broker said.
            pending_transfer_in=_num("pending_cash"),
            supports_fractional=True,
            raw={
                "margin_equity": _num("margin_equity"),
                "maintenance_requirement": _num("maintenance_requirement"),
                "derivative_buying_power": _num("derivative_buying_power"),
                "margin_or_cash": getattr(self._account, "margin_or_cash", None),
            },
        )

    def get_positions(self) -> Optional[List[Position]]:
        """Current EQUITY positions.

        Returns:
            Optional[List[Position]]: the equity book, ``[]`` when the account is
            genuinely flat, and ``None`` when the FETCH ITSELF FAILED. That
            distinction is load-bearing: ``reconcile_externally_closed_transactions``
            and the overview position comparison treat an empty list as "the broker
            confirmed it holds nothing", and a transient outage swallowed to ``[]``
            once mass-closed 8 real open transactions (2026-07-03).

        EQUITY_OPTION rows are excluded: their market value is multiplier-scaled
        (x100), so including them would fold option notionals into equity weights.
        Option exposure is read through OptionsAccountInterface, not here.
        """
        if not self._check_authentication():
            return None
        try:
            tt_positions = self._run_async(
                self._account.get_positions(self._session, include_marks=True))
        except Exception as e:
            logger.error(f"[Account {self.id}] Error getting positions: "
                f"{self._describe_broker_error(e, 'the position fetch')}", exc_info=True)
            return None

        # THE PRICE is the broker's QUOTE mark, read once for the whole book. The positions endpoint's own
        # ``mark_price`` is a raw bid/ask MIDPOINT: with a wide or stale quote (thin ETFs, any closed market)
        # it is not a price anyone can trade at -- live account, 2026-11-26: HUMN bid 23.00 / ask 36.62 gave
        # 29.81 against a quote mark and last trade of 24.71, and every open-P/L view showed +20% on a flat day.
        #
        # THE PLATFORM SPELLING (``BRK/B`` -> ``BRK.B``), decided once per held equity before anything is priced: the
        # positions, their quotes and every caller (transactions, the allocator, reconciliation) speak ``BRK.B``. An
        # equity the platform cannot spell keeps its RAW broker symbol (what every row got before the mapping) and
        # is named at ERROR. Never a guessed spelling, and never the whole book made unreadable for one row: that
        # would blind the refresh, the allocator, floating P/L and the protective sweeps while it is held. The
        # quote read refuses an unmapped symbol, so such a row is valued at the positions endpoint's own mark
        # (the existing "no quote mark" fallback, logged below).
        platform_symbol = {}
        for pos in tt_positions:
            if pos.instrument_type != TTInstrumentType.EQUITY or float(pos.quantity) == 0:
                continue
            try:
                platform_symbol[pos.symbol] = from_tastytrade_equity_symbol(pos.symbol)
            except UnmappableTastytradeSymbol as e:
                logger.error(f"[Account {self.id}] equity position with quantity {pos.quantity}: {e}; reported "
                             f"under its raw broker symbol {pos.symbol!r}, which no platform symbol matches")
                platform_symbol[pos.symbol] = pos.symbol
        quote_marks = self._held_quote_marks(list(platform_symbol.values()))
        unquoted = []

        positions = []
        skipped_non_equity = 0
        for pos in tt_positions:
            if pos.instrument_type != TTInstrumentType.EQUITY:
                skipped_non_equity += 1
                continue

            qty = float(pos.quantity)
            if qty == 0:
                continue
            symbol = platform_symbol[pos.symbol]

            multiplier = int(pos.multiplier) if pos.multiplier else 1
            avg_price = float(pos.average_open_price)
            close_price = float(pos.close_price) if pos.close_price is not None else None
            # The quote mark; without one (the quote read failed or left the symbol out) the position's own
            # per-share mark, then the previous close, then the entry price. Never a fabricated constant.
            quoted = quote_marks.get(symbol)
            if quoted is not None:
                current = quoted
            else:
                unquoted.append(symbol)
                if pos.mark_price is not None:
                    current = float(pos.mark_price)
                elif close_price is not None:
                    current = close_price
                else:
                    current = avg_price

            # DIRECTION. TastyTrade publishes ``quantity`` as an ABSOLUTE number and the direction in
            # ``quantity_direction`` ("Long" / "Short"). The platform's Position contract (Alpaca's, and
            # what ``get_signed_position_quantity``, the exposure gate and the breach sweep read) is
            # SIGNED: a short has a NEGATIVE qty, cost basis and market value, and an unrealized P/L that
            # is positive when the price FALLS. Reading the absolute figures as they came made a short
            # look like a long of the same size. An unknown direction on a held row is an unreadable
            # book, never a guess.
            direction = str(getattr(pos, "quantity_direction", None) or "").strip().lower()
            if direction == "long":
                sign = 1.0
            elif direction == "short":
                sign = -1.0
            else:
                logger.error(
                    f"[Account {self.id}] position {pos.symbol} has quantity {pos.quantity} but "
                    f"quantity_direction={getattr(pos, 'quantity_direction', None)!r} (expected "
                    f"'Long' or 'Short'); reporting the whole book as UNREADABLE (None) rather than "
                    f"guessing a direction")
                return None

            abs_qty = abs(qty)
            signed_qty = sign * abs_qty
            cost_basis = sign * avg_price * abs_qty * multiplier
            market_val = sign * current * abs_qty * multiplier
            # signed market value - signed cost basis: a short that fell is a gain.
            unrealized_pl = market_val - cost_basis
            unrealized_plpc = (unrealized_pl / abs(cost_basis)) if cost_basis else 0.0

            # The INSTRUMENT's day: its move since the previous close.
            lastday_price = close_price if close_price is not None else current
            change_today = ((current - lastday_price) / lastday_price) if lastday_price else 0.0
            # The POSITION's day (P/L Day), on the position still OPEN, measured from its day basis:
            # ``average_daily_market_close_price`` is the previous close for shares held overnight and the
            # fill price for shares opened today (so a buy at 152 after a 150 close is not credited the 2).
            # Absent / non-positive -> the previous close, as before. (`realized_day_gain` is CLOSED-out
            # P&L for the day -- a different number, and never added here.)
            raw_day_basis = getattr(pos, "average_daily_market_close_price", None)
            day_basis = float(raw_day_basis) if raw_day_basis is not None else None
            if day_basis is None or not day_basis > 0:
                day_basis = lastday_price
            intraday_pl = (current - day_basis) * signed_qty * multiplier
            day_basis_value = day_basis * abs_qty * multiplier
            intraday_plpc = (intraday_pl / day_basis_value) if day_basis_value else 0.0

            side = OrderDirection.BUY if sign > 0 else OrderDirection.SELL

            positions.append(Position(
                asset_class="Equity",
                avg_entry_price=avg_price,
                avg_entry_swap_rate=None,
                change_today=change_today,
                cost_basis=cost_basis,
                current_price=current,
                exchange="",
                lastday_price=lastday_price,
                market_value=market_val,
                qty=signed_qty,
                qty_available=signed_qty,
                side=side,
                swap_rate=None,
                symbol=symbol,
                unrealized_intraday_pl=intraday_pl,
                unrealized_intraday_plpc=intraday_plpc,
                unrealized_pl=unrealized_pl,
                unrealized_plpc=unrealized_plpc,
            ))

        if unquoted:
            logger.warning(
                f"[Account {self.id}] {len(unquoted)} of {len(positions)} position(s) have no quote mark and "
                f"are priced from the positions endpoint's bid/ask midpoint (or their close): "
                f"{', '.join(unquoted[:8])}{' ...' if len(unquoted) > 8 else ''}")
        logger.debug(
            f"[Account {self.id}] Retrieved {len(positions)} equity positions from "
            f"TastyTrade ({skipped_non_equity} non-equity rows skipped)")
        return positions

    def _held_quote_marks(self, symbols: List[str]) -> Dict[str, float]:
        """``{symbol: quote mark}`` for the held equities, from ONE bulk quote read per 100 symbols (the same
        read and ladder as ``get_instrument_current_price(..., 'mark')``: mark, then last trade, then close;
        never cached, so a polling view sees each read). A symbol with no usable quote is left out; a failed
        read returns what it got (possibly nothing) and never fails the positions read."""
        wanted = list(dict.fromkeys(symbols))
        if not wanted:
            return {}
        try:
            got = self._get_instrument_current_price_impl(wanted, 'mark') or {}
        except Exception as e:  # noqa: BLE001 -- deliberate: the book stays readable on the positions' own marks
            logger.warning(f"[Account {self.id}] quote read for {len(wanted)} held position(s) failed: "
                           f"{self._describe_broker_error(e, 'the position quote fetch')}")
            return {}
        return {symbol: price for symbol, price in got.items() if price is not None and price > 0}

    def get_broker_floating_pl(self) -> Optional[float]:
        """TastyTrade's OWN open P/L on the equity book: its equity value minus cost basis.

        TastyTrade publishes no open-P/L field anywhere (see the base method), so this is
        assembled from the two things it DOES publish and does mark itself:

            balances.long_equity_value  -  sum(average_open_price x |qty| x multiplier)

        The right-hand side is the broker's own cost basis, which the platform already
        reproduces exactly -- $7,635.40 against the broker screen's own total, to the cent,
        on 2026-09-17. The left-hand side is the part the platform must NOT rebuild: summing
        ``mark_price x qty`` gave $7,546.76 where TastyTrade's own balances said $7,515.69,
        so the broker's marks are not its own ``mark_price`` field and a mid-quote sum can
        never converge on its screen.

        SHORTS ARE REFUSED, not guessed. ``short_equity_value``'s sign convention is
        unverified here (the live account has held no short equity to measure it against),
        and a sign error would not look wrong -- it would look like a P/L. ``None`` sends the
        caller back to the per-position sum, which is a documented fallback rather than a
        fabricated number.

        Returns:
            Optional[float]: open P/L on equity positions, or ``None`` when it cannot be
            measured (not authenticated, fetch failed, short equity held, or the broker
            published no equity value).
        """
        if not self._check_authentication():
            return None
        try:
            balances = self._run_async(self._account.get_balances(self._session))
            tt_positions = self._run_async(
                self._account.get_positions(self._session, include_marks=True))
        except Exception as e:
            logger.error(f"[Account {self.id}] Could not read the broker's floating P/L: "
                         f"{self._describe_broker_error(e, 'the balance/position fetch')}",
                         exc_info=True)
            return None

        short_equity = balances.short_equity_value
        if short_equity:
            logger.info(f"[Account {self.id}] short_equity_value={short_equity} -- this "
                        f"account holds short equity, whose sign convention in the balances "
                        f"payload is unverified; deferring to the per-position sum")
            return None

        long_equity = balances.long_equity_value
        if long_equity is None:
            logger.error(f"[Account {self.id}] balances published no long_equity_value; the "
                         f"broker's floating P/L is unknown, not zero")
            return None

        cost_basis = 0.0
        for pos in tt_positions:
            # EQUITY only, to match the value being differenced against: options are
            # carried in long/short_derivative_value, not long_equity_value.
            if pos.instrument_type != TTInstrumentType.EQUITY:
                continue
            qty = float(pos.quantity)
            if qty == 0:
                continue
            multiplier = int(pos.multiplier) if pos.multiplier else 1
            cost_basis += float(pos.average_open_price) * abs(qty) * multiplier

        floating = float(long_equity) - cost_basis
        logger.debug(f"[Account {self.id}] broker floating P/L: long_equity_value "
                     f"${float(long_equity):.2f} - cost basis ${cost_basis:.2f} = "
                     f"${floating:.2f}")
        return floating

    #: TastyTrade order status -> platform OrderStatus. TastyTrade's enum lives in
    #: tastytrade.order (imported here as TTOrderStatus); the platform's is
    #: ba2_common.core.types.OrderStatus. Keep this the ONE place they meet.
    _TT_STATUS_MAP = {
        TTOrderStatus.RECEIVED: OrderStatus.NEW,
        TTOrderStatus.ROUTED: OrderStatus.NEW,
        TTOrderStatus.IN_FLIGHT: OrderStatus.PENDING_NEW,
        TTOrderStatus.LIVE: OrderStatus.ACCEPTED,
        TTOrderStatus.CONTINGENT: OrderStatus.WAITING_TRIGGER,
        TTOrderStatus.FILLED: OrderStatus.FILLED,
        TTOrderStatus.CANCELLED: OrderStatus.CANCELED,
        TTOrderStatus.CANCEL_REQUESTED: OrderStatus.PENDING_CANCEL,
        TTOrderStatus.REPLACE_REQUESTED: OrderStatus.PENDING_REPLACE,
        TTOrderStatus.EXPIRED: OrderStatus.EXPIRED,
        TTOrderStatus.REJECTED: OrderStatus.REJECTED,
        TTOrderStatus.REMOVED: OrderStatus.CANCELED,
        TTOrderStatus.PARTIALLY_REMOVED: OrderStatus.CANCELED,
    }

    #: TastyTrade statuses that mean "still working at the broker".
    #: CANCEL_REQUESTED and REPLACE_REQUESTED belong here: the broker has ACCEPTED the
    #: request but the order is still live and its quantity is not yet released, so a
    #: "what is still working?" query that omitted them missed exactly the orders a
    #: dependent replacement is waiting on.
    _TT_OPEN_STATUSES = (TTOrderStatus.RECEIVED, TTOrderStatus.ROUTED,
                         TTOrderStatus.IN_FLIGHT, TTOrderStatus.LIVE,
                         TTOrderStatus.CONTINGENT, TTOrderStatus.CANCEL_REQUESTED,
                         TTOrderStatus.REPLACE_REQUESTED)

    #: TastyTrade statuses that mean "done, one way or another".
    #: PARTIALLY_REMOVED is terminal (it maps to CANCELED, like REMOVED).
    _TT_CLOSED_STATUSES = (TTOrderStatus.FILLED, TTOrderStatus.CANCELLED,
                           TTOrderStatus.EXPIRED, TTOrderStatus.REJECTED,
                           TTOrderStatus.REMOVED, TTOrderStatus.PARTIALLY_REMOVED)

    @classmethod
    def _tt_statuses_for(cls, status) -> Optional[List["TTOrderStatus"]]:
        """Translate a platform status filter into the SDK's ``statuses=[...]`` list.

        Returns ``None`` for "no filter" -- i.e. ``status`` is ``None`` or
        ``OrderStatus.ALL``. The SDK filters server-side via the ``status[]`` query
        param, so the argument must never be silently dropped (which is what
        ``get_orders`` used to do, returning every order ever placed).

        Raises:
            ValueError: when ``status`` has no TastyTrade equivalent. Returning the
                "no filter" ``None`` for an unmapped status was strictly worse than
                failing: combined with ``page_offset=None`` it walked EVERY order ever
                placed and handed the caller the lot as though it were the filtered
                answer. A filter this adapter cannot express is a caller bug.
        """
        if status is None or status == OrderStatus.ALL:
            return None
        if status == OrderStatus.OPEN:
            return list(cls._TT_OPEN_STATUSES)
        if status == OrderStatus.CLOSED:
            return list(cls._TT_CLOSED_STATUSES)
        matches = [tt for tt, core in cls._TT_STATUS_MAP.items() if core == status]
        if not matches:
            raise ValueError(
                f"No TastyTrade order status maps to {status.value!r}; refusing to "
                f"fetch unfiltered (that would return every order ever placed)")
        return matches

    #: Raw statuses ``_map_order_status`` already warned about (once per process per value:
    #: ``refresh_orders`` maps the WHOLE history every cycle and names the affected order itself).
    _UNMAPPED_STATUSES_SEEN: set = set()

    @classmethod
    def _map_order_status(cls, tt_status) -> OrderStatus:
        """TastyTrade order status -> platform OrderStatus. UNKNOWN for anything unmapped."""
        if tt_status is None:
            return OrderStatus.UNKNOWN
        try:
            return cls._TT_STATUS_MAP[TTOrderStatus(tt_status)]
        except (ValueError, KeyError):
            if repr(tt_status) not in cls._UNMAPPED_STATUSES_SEEN:
                cls._UNMAPPED_STATUSES_SEEN.add(repr(tt_status))
                logger.warning(f"Unmapped TastyTrade order status {tt_status!r}; reported as UNKNOWN")
            return OrderStatus.UNKNOWN

    @staticmethod
    def _map_order_type(tt_type, side: OrderDirection) -> CoreOrderType:
        """Map a TastyTrade order type onto our DIRECTIONAL OrderType.

        TastyTrade's ``order_type`` is non-directional (Market / Limit / Stop /
        Stop Limit / Marketable Limit / Notional Market); ours is directional for the
        limit and stop variants, so it must be combined with the side. Unknown types
        fall back to MARKET, exactly as ``AlpacaAccount._map_order_type`` does.
        """
        if tt_type is None:
            return CoreOrderType.MARKET
        value = str(getattr(tt_type, "value", tt_type))
        is_buy = side == OrderDirection.BUY
        if value in ("Market", "Notional Market"):
            return CoreOrderType.MARKET
        if value in ("Limit", "Marketable Limit"):
            return CoreOrderType.BUY_LIMIT if is_buy else CoreOrderType.SELL_LIMIT
        if value == "Stop":
            return CoreOrderType.BUY_STOP if is_buy else CoreOrderType.SELL_STOP
        if value == "Stop Limit":
            return CoreOrderType.BUY_STOP_LIMIT if is_buy else CoreOrderType.SELL_STOP_LIMIT
        logger.warning(f"Unmapped TastyTrade order type {value!r}; recording MARKET")
        return CoreOrderType.MARKET

    @staticmethod
    def _side_from_legs(legs) -> Optional[OrderDirection]:
        """Derive the order side from its legs.

        A ``PlacedOrder`` has NO top-level side: it lives on each leg's
        ``OrderAction`` ('Buy to Open', 'Sell to Close', ...). Equity orders here are
        always single-leg, so the first leg decides. Returns ``None`` when no leg
        yields a side -- the caller must skip the order rather than guess, because a
        fabricated side puts the row on the wrong side of the book.
        """
        for leg in legs or []:
            raw = getattr(leg, "action", None)
            action = str(getattr(raw, "value", raw) or "")
            if action.startswith("Buy"):
                return OrderDirection.BUY
            if action.startswith("Sell"):
                return OrderDirection.SELL
        return None

    @staticmethod
    def _fills_summary(legs):
        """(total filled quantity, quantity-weighted average fill price) across legs.

        Returns ``(0.0, None)`` when nothing has filled -- never a fabricated price.
        """
        total_qty = 0.0
        total_notional = 0.0
        for leg in legs or []:
            for fill in (getattr(leg, "fills", None) or []):
                quantity = float(fill.quantity)
                total_qty += quantity
                total_notional += quantity * float(fill.fill_price)
        if total_qty <= 0:
            return 0.0, None
        return total_qty, total_notional / total_qty

    def tastytrade_order_to_tradingorder(self, order) -> Optional[TradingOrder]:
        """Convert a tastytrade ``PlacedOrder`` into an UNSAVED TradingOrder.

        Returns ``None`` when the side cannot be determined from the legs.
        ``PlacedOrder.price`` is SIGNED (negative = debit) but ``limit_price`` is a
        plain price, so it is stored as an absolute value. A dry-run order has
        ``id == -1``, which is not a broker id and is stored as ``None``.
        """
        side = self._side_from_legs(getattr(order, "legs", None))
        if side is None:
            logger.error(
                f"[Account {self.id}] Cannot determine side for TastyTrade order "
                f"{getattr(order, 'id', None)} -- skipping")
            return None

        filled_qty, avg_fill_price = self._fills_summary(getattr(order, "legs", None))
        raw_id = getattr(order, "id", None)
        size = getattr(order, "size", None)
        price = getattr(order, "price", None)
        stop_trigger = getattr(order, "stop_trigger", None)
        tif = getattr(order, "time_in_force", None)

        return TradingOrder(
            broker_order_id=str(raw_id) if raw_id not in (None, -1) else None,
            symbol=_platform_symbol_of(getattr(order, "underlying_symbol", None),
                                       getattr(order, "underlying_instrument_type", None)),
            quantity=float(size) if size is not None else filled_qty,
            side=side,
            order_type=self._map_order_type(getattr(order, "order_type", None), side),
            good_for=(str(getattr(tif, "value", tif)) if tif is not None else None),
            limit_price=abs(float(price)) if price is not None else None,
            stop_price=float(stop_trigger) if stop_trigger is not None else None,
            status=self._map_order_status(getattr(order, "status", None)),
            filled_qty=filled_qty,
            open_price=avg_fill_price,
            comment=None,
            created_at=getattr(order, "received_at", None) or getattr(order, "updated_at", None),
        )

    def get_orders(self, status=None) -> Any:
        """All orders for this account, optionally filtered by platform OrderStatus.

        Args:
            status: a ``ba2_common.core.types.OrderStatus``. ``None`` and ``ALL``
                mean unfiltered; ``OPEN``/``CLOSED`` expand to the matching
                TastyTrade statuses.
        """
        # OUTSIDE the try: an unexpressible filter is a caller bug, and swallowing the
        # ValueError into the `return []` below would report "no such orders".
        statuses = self._tt_statuses_for(status)
        if not self._check_authentication():
            return []
        try:
            # page_offset=None is the SDK's "walk every page" sentinel
            # (session.py:389-419). Without it only the first 50 rows come back.
            kwargs = {"page_offset": None}
            if statuses:
                kwargs["statuses"] = statuses
            raw_orders = self._run_async(
                self._account.get_order_history(self._session, **kwargs))
            orders = [o for o in (self.tastytrade_order_to_tradingorder(r) for r in raw_orders)
                      if o is not None]
            logger.debug(f"[Account {self.id}] Retrieved {len(orders)} orders from TastyTrade")
            return orders
        except Exception as e:
            logger.error(f"[Account {self.id}] Error getting orders: "
                f"{self._describe_broker_error(e, 'the order-history fetch')}", exc_info=True)
            return []

    def get_order(self, order_id: str) -> Any:
        """Fetch one order by its BROKER id.

        TastyTrade order ids are integers. A non-numeric id -- an Alpaca UUID left on
        a migrated row, or a caller handing over something else entirely -- is
        rejected up front and logged as such, instead of raising ValueError out of a
        bare ``int()`` and being reported as a broker failure.
        """
        if not self._check_authentication():
            return None
        try:
            broker_id = int(str(order_id).strip())
        except (TypeError, ValueError):
            logger.error(
                f"[Account {self.id}] '{order_id}' is not a TastyTrade order id "
                f"(broker ids are numeric)")
            return None
        try:
            raw = self._run_async(self._account.get_order(self._session, broker_id))
            return self.tastytrade_order_to_tradingorder(raw)
        except Exception as e:
            logger.error(f"[Account {self.id}] Error getting order {order_id}: "
                f"{self._describe_broker_error(e, 'the single-order fetch')}", exc_info=True)
            return None

    def _tt_symbols(self, symbols, purpose: str) -> Dict[str, str]:
        """``{caller symbol: TastyTrade symbol}`` (``BRK.B`` -> ``BRK/B``) for every symbol with a TastyTrade spelling.
        One without is named at ERROR and LEFT OUT: the caller reports it unknown / unpriced / undescribed, exactly
        what it would have got from the broker, but loudly and without a round trip."""
        out: Dict[str, str] = {}
        for symbol in symbols:
            try:
                out[symbol] = to_tastytrade_equity_symbol(symbol)
            except UnmappableTastytradeSymbol as e:
                logger.error(f"[Account {self.id}] {purpose}: {e}; not sent to TastyTrade")
        return out

    def symbols_exist(self, symbols: List[str]) -> Dict[str, bool]:
        if not self._check_authentication():
            return {s: False for s in symbols}
        try:
            from tastytrade.instruments import Equity
            result = {}
            tt_of = self._tt_symbols(symbols, "symbol lookup")
            found_symbols = set()
            if tt_of:
                try:
                    # page_offset=None -> all pages; the default of 0 caps the lookup at 250.
                    equities = self._run_async(
                        Equity.get(self._session, list(dict.fromkeys(tt_of.values())), page_offset=None))
                    if isinstance(equities, list):
                        found_symbols = {e.symbol for e in equities}
                    else:
                        found_symbols = {equities.symbol}
                except Exception as e:
                    logger.warning(
                        f"[Account {self.id}] Symbol lookup failed: "
                        f"{self._describe_broker_error(e, 'the symbol lookup')}")

            for s in symbols:
                result[s] = s in tt_of and tt_of[s] in found_symbols
            return result
        except Exception as e:
            logger.error(f"[Account {self.id}] Error checking symbols: "
                f"{self._describe_broker_error(e, 'the symbol-existence check')}", exc_info=True)
            return {s: False for s in symbols}

    #: get_market_data_by_type's COMBINED limit across ALL instrument types is 100 per
    #: call (tastytrade/market_data.py:132), so symbol lists are chunked.
    _MARKET_DATA_CHUNK = 100

    #: Fallback ladder, applied AFTER the requested price type, best first.
    #:
    #: ``mark`` leads it because it is the only price field ``MarketData`` declares
    #: REQUIRED (tastytrade/market_data.py) -- the broker's own consolidated live price,
    #: present when bid/ask/mid are not, which is exactly the thin or after-hours case
    #: the ladder exists for. It used to be missing entirely, so an ``ask`` request with
    #: no ask fell through to ``last`` and then to ``close`` and could silently return
    #: YESTERDAY'S CLOSE while a live mark sat unused.
    _PRICE_FALLBACKS = ('mark', 'last', 'close')

    #: price types a caller may ask for (ReadOnlyAccountInterface documents bid/ask/mid;
    #: 'mark' is TastyTrade's own consolidated price). Anything else is a typo, and a
    #: typo must not silently resolve to whatever the ladder happens to hit first.
    _PRICE_TYPES = ('bid', 'ask', 'mid', 'mark')

    @classmethod
    def _pick_price(cls, data, price_type: str) -> Optional[float]:
        """Resolve one MarketData row to a price: the requested type, then the ladder.

        A zero is treated as NO quote (nobody can trade at 0.00), not as a price.

        Returns ``None`` when the row carries no usable price -- never a fabricated
        number (platform rule: no fallback values for live data). ``None`` propagates
        to the caller as "unpriced", which every caller must refuse to size on; a
        fabricated 0.0 reads as a real price.
        """
        if price_type not in cls._PRICE_TYPES:
            logger.warning(
                f"Unknown price type {price_type!r}; falling back to "
                f"{cls._PRICE_FALLBACKS[0]}")
        ladder = [price_type] + [f for f in cls._PRICE_FALLBACKS if f != price_type]
        for field_name in ladder:
            value = getattr(data, field_name, None)
            if value:
                return float(value)
        return None

    def _get_instrument_current_price_impl(self, symbol_or_symbols, price_type='bid'):
        """Fetch a single price or a bulk price map.

        The list branch uses ``get_market_data_by_type``, which returns a whole batch
        in ONE round trip -- chunked at ``_MARKET_DATA_CHUNK`` because the SDK's
        combined limit is 100 symbols per call. A failing chunk leaves its symbols at
        ``None`` rather than aborting the whole fetch.
        """
        if not self._check_authentication():
            if isinstance(symbol_or_symbols, list):
                return {s: None for s in symbol_or_symbols}
            return None

        from tastytrade.market_data import get_market_data, get_market_data_by_type

        if isinstance(symbol_or_symbols, str):
            try:
                tt_symbol = to_tastytrade_equity_symbol(symbol_or_symbols)
            except UnmappableTastytradeSymbol as e:
                logger.error(f"[Account {self.id}] quote fetch: {e}; not sent to TastyTrade")
                return None
            try:
                data = self._run_async(
                    get_market_data(self._session, tt_symbol, TTInstrumentType.EQUITY))
                return self._pick_price(data, price_type)
            except Exception as e:
                logger.error(
                    f"[Account {self.id}] Error getting price for {symbol_or_symbols}: "
                    f"{self._describe_broker_error(e, 'the quote fetch')}",
                    exc_info=True)
                return None

        symbols = list(symbol_or_symbols)
        result = {s: None for s in symbols}
        # Asked in TastyTrade's spelling, answered in the caller's: {TastyTrade symbol: [caller spellings]}.
        callers_of: Dict[str, List[str]] = {}
        for caller, tt_symbol in self._tt_symbols(symbols, "bulk quote fetch").items():
            callers_of.setdefault(tt_symbol, []).append(caller)
        tt_symbols = list(callers_of)
        for start in range(0, len(tt_symbols), self._MARKET_DATA_CHUNK):
            chunk = tt_symbols[start:start + self._MARKET_DATA_CHUNK]
            try:
                rows = self._run_async(
                    get_market_data_by_type(self._session, equities=chunk))
            except Exception as e:
                logger.warning(
                    f"[Account {self.id}] Bulk quote fetch failed for {len(chunk)} symbols "
                    f"starting at {chunk[0]}: {self._describe_broker_error(e, 'the bulk quote fetch')}")
                continue
            for row in rows:
                for caller in callers_of.get(row.symbol, ()):
                    result[caller] = self._pick_price(row, price_type)
        return result

    #: platform TradingOrder.good_for -> TastyTrade TIF, keyed by the NORMALISED
    #: spelling (see ``_tt_time_in_force``). Both our own snake_case spelling and the
    #: broker's own display value must resolve, because ``good_for`` is written from
    #: BOTH sides: our submission path stores "day"/"gtc", while
    #: ``tastytrade_order_to_tradingorder`` stores the SDK enum's value -- "GTC Ext",
    #: which normalises to "gtc_ext". Looking that up as a bare ``.lower()`` missed,
    #: and the round trip silently resubmitted a GTC-Ext order as plain GTC: a
    #: different expiry, and no extended-session trading.
    _TT_TIF_MAP = {
        "day": OrderTimeInForce.DAY,
        "gtc": OrderTimeInForce.GTC,
        "gtd": OrderTimeInForce.GTD,
        "ext": OrderTimeInForce.EXT,
        "gtc_ext": OrderTimeInForce.GTC_EXT,
        # THE OVERNIGHT PAIR. The map was written against tastytrade 12.0.2's six-member enum;
        # the version actually installed (12.4.1, in both venvs including the live one) ships
        # eight. Without these two, a broker-originated overnight order pulled into the platform
        # and re-submitted was downgraded to plain GTC -- a different expiry AND no overnight
        # session, which is the exact defect the GTC_EXT row above records. Warned rather than
        # silent, and the platform's own writers only emit day/gtc, so this reached broker-
        # originated orders only.
        "ext_overnight": OrderTimeInForce.OVERNIGHT,
        "gtc_ext_overnight": OrderTimeInForce.GTC_OVERNIGHT,
        "ioc": OrderTimeInForce.IOC,
    }

    #: The fallback when ``good_for`` is absent or unrecognised, matching
    #: AlpacaAccount._submit_order_impl's tif_map default.
    _TT_DEFAULT_TIF = OrderTimeInForce.GTC

    @classmethod
    def _tt_time_in_force(cls, good_for: Optional[str]) -> OrderTimeInForce:
        """Resolve a ``TradingOrder.good_for`` to a TastyTrade time in force.

        Normalises case and the space/underscore difference between our spelling
        ("gtc_ext") and the broker's ("GTC Ext"), so a broker order round-trips
        unchanged. An unrecognised value is LOGGED before falling back -- silently
        downgrading a TIF changes when an order dies.
        """
        key = str(good_for or "").strip().lower().replace(" ", "_").replace("-", "_")
        if not key:
            return cls._TT_DEFAULT_TIF
        tif = cls._TT_TIF_MAP.get(key)
        if tif is None:
            logger.warning(
                f"Unrecognised time in force {good_for!r}; sending "
                f"{cls._TT_DEFAULT_TIF.value} instead")
            return cls._TT_DEFAULT_TIF
        return tif

    #: The only times in force TastyTrade accepts on a MARKET order. Anything that rests
    #: past the session is refused with HTTP 422 ``tif_market_orders_not_supported: GTC
    #: Market orders are not supported`` -- live 2026-10-02, when 42 add-to-position and
    #: close orders of one allocation run were all rejected. Those two writers
    #: (``TransactionHelper`` add/partial-close, ``submit_close_order_for_transaction``)
    #: leave ``good_for`` unset, which resolved to the GTC default above.
    _TT_MARKET_TIFS = frozenset({OrderTimeInForce.DAY, OrderTimeInForce.IOC})

    @classmethod
    def _tt_market_time_in_force(cls, good_for: Optional[str]) -> OrderTimeInForce:
        """The time in force for a MARKET order: DAY unless ``good_for`` names one the
        broker accepts on a market order.

        A market order fills at once or not at all, so a resting TIF carries no meaning
        on it and DAY is the same order. An EXPLICIT resting TIF is still logged when it
        is replaced -- the order row said one thing and the broker is sent another.
        """
        tif = cls._tt_time_in_force(good_for)
        if tif in cls._TT_MARKET_TIFS:
            return tif
        if str(good_for or "").strip():
            logger.warning(
                f"TastyTrade does not accept {tif.value} on a market order "
                f"(tif_market_orders_not_supported); sending {OrderTimeInForce.DAY.value} "
                f"instead of good_for={good_for!r}")
        return OrderTimeInForce.DAY

    @staticmethod
    def _tt_action(side: OrderDirection, is_closing_order: bool) -> OrderAction:
        """The equity ``OrderAction`` for a side plus an open/close intent."""
        if side == OrderDirection.BUY:
            return OrderAction.BUY_TO_CLOSE if is_closing_order else OrderAction.BUY_TO_OPEN
        return OrderAction.SELL_TO_CLOSE if is_closing_order else OrderAction.SELL_TO_OPEN

    @staticmethod
    def _signed_price(price: float, side: OrderDirection) -> Decimal:
        """TastyTrade encodes the direction of cash flow in the SIGN of ``NewOrder.price``.

        Negative = debit (you pay: a BUY), positive = credit (a SELL). The
        ``price_effect`` field is COMPUTED from this sign (order.py:264-276) with
        ``abs()`` applied on serialisation, so it must never be set by hand.
        """
        magnitude = abs(Decimal(str(price)))
        return -magnitude if side == OrderDirection.BUY else magnitude

    #: Every equity order type here that carries a price. TastyTrade accepts a
    #: FRACTIONAL quantity on NONE of them -- see ``_refuse_fractional_priced_order``.
    _TT_PRICED_ORDER_TYPES = frozenset({
        CoreOrderType.BUY_LIMIT, CoreOrderType.SELL_LIMIT,
        CoreOrderType.BUY_STOP, CoreOrderType.SELL_STOP,
        CoreOrderType.BUY_STOP_LIMIT, CoreOrderType.SELL_STOP_LIMIT,
    })

    def _refuse_fractional_priced_order(self, trading_order: TradingOrder) -> None:
        """Raise if this order pairs a FRACTIONAL quantity with a priced order type.

        The broker's rule, HTTP 422 from ``POST /accounts/{n}/orders/dry-run``
        against the user's live account on 2026-08-21::

            fractional_market_orders_only: Fractional equity orders can only be
            market or notional market orders

        We used to build the order and let the broker say no. Refusing here is
        better on two counts: it costs no round trip (the ``Equity.get`` lookup
        below is a network call), and the sentence survives the SDK occasionally
        raising a ``TastytradeError`` with no message at all, which is what
        ``EmptyTastytradeError`` exists to paper over.

        The quantity is converted with the SAME ``Decimal(str(...))`` the leg uses,
        so the number tested is exactly the number that would be sent. A whole
        share arriving as the float ``12.0`` is NOT fractional.

        Raises:
            ValueError: on a fractional limit / stop / stop-limit.
        """
        if trading_order.order_type not in self._TT_PRICED_ORDER_TYPES:
            return
        quantity = Decimal(str(trading_order.quantity))
        if quantity % 1 == 0:
            return
        raise ValueError(
            f"[Account {self.id}] TastyTrade will not accept the fractional "
            f"quantity {trading_order.quantity} of {trading_order.symbol} on a "
            f"{trading_order.order_type.value} order. The broker's own rule is "
            f"fractional_market_orders_only: 'Fractional equity orders can only be "
            f"market or notional market orders'. Send it as a market order, or "
            f"round the quantity to whole shares."
        )

    def _build_new_order(self, trading_order: TradingOrder,
                         is_closing_order: bool = False) -> NewOrder:
        """Build the SDK ``NewOrder`` for a TradingOrder.

        Shared by the live submit and by ``preview_order_impact``'s dry run, so a
        preview always prices exactly the order that would be sent.

        ``external_identifier`` carries our own row id -- TastyTrade's equivalent of
        Alpaca's ``client_order_id`` -- which is how ``refresh_orders`` matches broker
        orders back to database rows.

        Raises:
            ValueError: when a required price is missing, when the order type is not one
                TastyTrade equity submission supports here (OCO/OTO are out of scope),
                or when a fractional quantity is paired with a priced order type.
        """
        from tastytrade.instruments import Equity

        # BEFORE the Equity lookup: this refusal must not cost a broker round trip.
        self._refuse_fractional_priced_order(trading_order)

        # ``BRK.B`` -> ``BRK/B``; a symbol without a TastyTrade spelling raises here (named, nothing sent).
        equity = self._run_async(Equity.get(self._session, to_tastytrade_equity_symbol(trading_order.symbol)))
        action = self._tt_action(trading_order.side, is_closing_order)
        leg = equity.build_leg(self._tradable_quantity(equity, trading_order.quantity), action)

        kwargs = {
            "time_in_force": self._tt_time_in_force(trading_order.good_for),
            "legs": [leg],
            "external_identifier": str(trading_order.id) if trading_order.id else None,
        }

        core_type = trading_order.order_type
        if core_type == CoreOrderType.MARKET:
            kwargs["order_type"] = TTOrderType.MARKET
            kwargs["time_in_force"] = self._tt_market_time_in_force(trading_order.good_for)
        elif core_type in (CoreOrderType.BUY_LIMIT, CoreOrderType.SELL_LIMIT):
            if trading_order.limit_price is None:
                raise ValueError(f"Limit price is required for {core_type.value} orders")
            kwargs["order_type"] = TTOrderType.LIMIT
            kwargs["price"] = self._signed_price(trading_order.limit_price, trading_order.side)
        elif core_type in (CoreOrderType.BUY_STOP, CoreOrderType.SELL_STOP):
            if trading_order.stop_price is None:
                raise ValueError(f"Stop price is required for {core_type.value} orders")
            kwargs["order_type"] = TTOrderType.STOP
            kwargs["stop_trigger"] = Decimal(str(trading_order.stop_price))
        elif core_type in (CoreOrderType.BUY_STOP_LIMIT, CoreOrderType.SELL_STOP_LIMIT):
            if trading_order.stop_price is None or trading_order.limit_price is None:
                raise ValueError("Stop and limit prices are both required for stop-limit orders")
            kwargs["order_type"] = TTOrderType.STOP_LIMIT
            kwargs["stop_trigger"] = Decimal(str(trading_order.stop_price))
            kwargs["price"] = self._signed_price(trading_order.limit_price, trading_order.side)
        else:
            raise ValueError(
                f"TastyTrade equity submission does not support order type {core_type}")

        return NewOrder(**kwargs)

    def _submit_order_impl(self, trading_order: TradingOrder, tp_price: Optional[float] = None,
                           sl_price: Optional[float] = None, is_closing_order: bool = False,
                           use_complex_order: bool = False) -> Optional[TradingOrder]:
        """Send ONE equity order to TastyTrade.

        NEVER override ``submit_order``: the template method on AccountInterface owns
        validation, transaction creation, the wash-trade gate and protective legs.
        Overriding it is exactly what disabled IBKRAccount (IBKRAccount.py:27-40).

        ``tp_price`` / ``sl_price`` / ``use_complex_order`` are accepted for interface
        compatibility but CANNOT be honoured: TastyTrade complex orders are out of scope
        here, and protective-leg management is unimplemented
        (``supports_protective_legs = False``). They used to be swallowed with a
        ``logger.warning``, which sent a bare entry to the broker and left the caller
        holding an unprotected position it believed was covered:

          * ``use_complex_order=True`` is set by ``submit_order``'s wash-trade gate when
            it has a TP/SL to attach. Ignoring it produced NEITHER complex legs (this
            method sent a plain order) NOR separate legs (``submit_order`` skips the
            adjust block entirely for a complex submission).
          * a bare ``tp_price``/``sl_price`` reaching here means the capability gate in
            ``submit_order`` was bypassed.

        Both are broken invariants, so both raise. ``submit_order`` refuses such
        requests up front, so neither should ever be reachable through it.

        Raises:
            NotImplementedError: when a protective price or a complex order is requested.

        Returns:
            Optional[TradingOrder]: the refreshed database row on success, ``None`` on
            failure.
        """
        # Raised BEFORE the auth check and before any DB write: nothing may be sent.
        if use_complex_order:
            raise NotImplementedError(
                f"[Account {self.id}] TastyTrade does not support native complex "
                f"(bracket/OTO) orders here, but submit_order requested one for "
                f"{trading_order.symbol} (tp={tp_price}, sl={sl_price}). Silently sending "
                f"a plain order would leave the position with no protective legs at all."
            )
        if tp_price is not None or sl_price is not None:
            raise NotImplementedError(
                f"[Account {self.id}] TastyTrade cannot attach TP/SL legs "
                f"(tp={tp_price}, sl={sl_price}) for {trading_order.symbol}, and cannot "
                f"place them separately either (supports_protective_legs=False). "
                f"Submitting the bare entry would open an UNPROTECTED position."
            )

        if not self._check_authentication():
            return None

        # Idempotency guard: an order that already carries a broker_order_id was
        # already sent. Never re-submit it.
        if trading_order.broker_order_id:
            logger.warning(
                f"Order {trading_order.id} already has broker_order_id "
                f"{trading_order.broker_order_id} -- skipping re-submission")
            return trading_order

        try:
            if trading_order.id is None:
                trading_order.status = OrderStatus.PENDING
                trading_order.id = add_instance(trading_order, expunge_after_flush=True)
                logger.info(
                    f"Created new order {trading_order.id} in database with status PENDING")

            # F7: resting PROTECTIVE orders (the allocator's TP/SL layer) reserve the shares a sale
            # needs, and every platform sale on this account (expert exits, Live Trades manual
            # close, Smart Risk Manager, the breached-stop force close, the allocator's own sells)
            # passes THIS method. Cancel them first, broker-confirmed; if that cannot be confirmed the
            # sale is REFUSED here (never sent blind). Re-placement is owed (pending_replace) and
            # completed by the account refresh once no order is in flight. The allocator's own sells
            # find nothing resting (its prepare step already cancelled) and pass untouched.
            if trading_order.side == OrderDirection.SELL:
                from ...core import allocator_protection_service as _protect
                blocked = _protect.before_sale(self, trading_order.symbol, trading_order.quantity)
                if blocked is not None:
                    raise RuntimeError(f"sale of {trading_order.symbol} refused: {blocked}")

            try:
                new_order = self._build_new_order(
                    trading_order, is_closing_order=is_closing_order)
            except _ZeroQuantityAfterRounding as e:
                # A SKIP, not a failure -- CANCELED with the reason, never ERROR
                # (AlpacaAccount._record_fractional_adjustment makes the same call).
                logger.warning(
                    f"Order {trading_order.id} ({trading_order.symbol}) skipped: {e}")
                self._record_fractional_adjustment(trading_order, f"skipped: {e}")
                return None

            # dry_run DEFAULTS TO True in the SDK (tastytrade/account.py:877-879).
            # Pass it explicitly so a signature change can never turn a live order
            # into a silent no-op.
            response = self._run_async(
                self._account.place_order(self._session, new_order, dry_run=False))

            fresh_order = get_instance(TradingOrder, trading_order.id)
            fresh_order.broker_order_id = str(response.order.id)
            fresh_order.status = self._map_order_status(response.order.status)
            update_instance(fresh_order)
            logger.info(
                f"Submitted TastyTrade order {fresh_order.id}: "
                f"broker_order_id={fresh_order.broker_order_id}, status={fresh_order.status}")
            return fresh_order
        except Exception as e:
            # Replace the EXCEPTION, not just the log line: _handle_order_submit_error
            # renders `str(exc)[:180]` into TradingOrder.comment, and that comment is
            # the only explanation the Pending Orders UI ever shows the user.
            explained = self._explain_broker_error(e, "order submission")
            logger.error(
                f"Error submitting order {trading_order.id} to TastyTrade: {explained}",
                exc_info=True)
            # Broker-agnostic failure handling: classify the error, retry ONCE as a
            # MARKET order when a stop was already through the market, and otherwise
            # mark the row ERROR with the typed reason + broker message in `comment`
            # (so it is visible in the Pending Orders UI, not just the log). Returns
            # the resubmitted order on a successful retry, else None.
            if trading_order.id:
                return self._handle_order_submit_error(trading_order, explained)
            logger.warning("Cannot mark order as ERROR - order has no ID")
            return None

    def cancel_order(self, order_id: str) -> bool:
        """Cancel an order. ``order_id`` may be our DATABASE id or the BROKER id.

        AlpacaAccount.cancel_order tells the two apart by looking for a '-' (its broker
        ids are UUIDs). TastyTrade broker ids are integers, exactly like our database
        ids, so resolution is by LOOKUP instead: our own row first (scoped to this
        account), then by ``broker_order_id``.

        Returns:
            bool: True when the cancel was accepted by the broker.
        """
        if not self._check_authentication():
            return False

        db_order = None
        try:
            candidate = get_instance(TradingOrder, int(str(order_id).strip()))
            if candidate.account_id == self.id:
                db_order = candidate
        except (InstanceNotFound, TypeError, ValueError):
            db_order = None

        if db_order is None:
            with get_db() as session:
                found = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.broker_order_id == str(order_id),
                        TradingOrder.account_id == self.id,
                    )
                ).first()
                found_id = found.id if found else None
            db_order = get_instance(TradingOrder, found_id) if found_id else None

        if db_order is None:
            logger.error(f"[Account {self.id}] Order {order_id} not found in database")
            return False
        if not db_order.broker_order_id:
            logger.error(
                f"[Account {self.id}] Order {db_order.id} has no broker_order_id "
                f"-- it was never sent to TastyTrade")
            return False

        try:
            self._run_async(
                self._account.delete_order(self._session, int(db_order.broker_order_id)))
        except Exception as e:
            logger.error(
                f"[Account {self.id}] Error cancelling TastyTrade order {order_id}: "
                f"{self._describe_broker_error(e, 'order cancellation')}",
                exc_info=True)
            return False

        # PENDING_CANCEL, not CANCELED: the cancel has only been REQUESTED.
        # refresh_orders promotes it once the broker confirms and the qty is actually
        # released -- same rule as AlpacaAccount.cancel_order.
        fresh_order = get_instance(TradingOrder, db_order.id)
        mark_pending_cancel(fresh_order)
        update_instance(fresh_order)
        logger.info(
            f"[Account {self.id}] Requested cancel of TastyTrade order "
            f"broker_order_id={db_order.broker_order_id} (db id={db_order.id})")
        return True

    def preview_order_impact(self, trading_order: TradingOrder,
                             is_closing_order: bool = False) -> Optional[OrderImpact]:
        """Broker-side dry run of ONE order: what it would cost in buying power.

        MUST NOT send a live order. ``place_order``'s ``dry_run`` parameter DEFAULTS
        TO True (tastytrade/account.py:877-879) -- it is passed explicitly here anyway,
        and must always be passed explicitly at real submission sites.

        The order is built with the SAME ``_build_new_order`` the live submit uses, so
        a preview prices exactly what would be sent. ``trading_order`` is neither
        mutated nor persisted, and no ``broker_order_id`` is written.

        ``is_closing_order`` MUST be forwarded, exactly as the live submit at
        ``_submit_order_impl`` forwards it. TastyTrade encodes open/close in the LEG
        ACTION, so the flag is the difference between SELL_TO_CLOSE and SELL_TO_OPEN --
        i.e. between freeing buying power and opening a SHORT that consumes margin and
        needs short approval. It used to default here while the live submit passed the
        caller's value, so every closing preview priced a short: on a cash or
        short-unapproved account the dry run returned errors, ``accepted=False``, and
        the allocation engine skipped a legitimate sell.

        Returns:
            Optional[OrderImpact]: ``None`` when the preview call failed. ``None``
            means "no precheck", NOT "the order is free" -- a zero impact is never
            fabricated. A reply that REFUSES the order itself
            (``_ORDER_REFUSAL_PREVIEW_CODES``) is not a failed call: it comes back as an
            impact with ``accepted=False`` and the broker's words in ``errors``.
        """
        if not self._check_authentication():
            return None
        try:
            new_order = self._build_new_order(trading_order,
                                              is_closing_order=is_closing_order)
            response = self._run_async(
                self._account.place_order(self._session, new_order, dry_run=True))
        except Exception as e:
            described = self._describe_broker_error(e, 'the order preview (dry run)')
            # NOT AN ERROR, and it must not read like one. The broker declines to price
            # an opening market order while the market is closed -- including the dry
            # run -- so every out-of-hours allocation preview raised here once per
            # symbol, at ERROR, with a stack trace naming ``place_order``. 940 such
            # lines in one prod log read as "the platform is trying to submit orders
            # with the market shut", which is the opposite of what happened: nothing
            # was ever sent. One INFO line, no traceback, and it says what it means.
            if self._CLOSED_MARKET_PREVIEW_CODE in described:
                logger.info(
                    f"[Account {self.id}] No preview for {trading_order.symbol}: the "
                    f"market is closed and the broker will not price an opening market "
                    f"order out of hours. Nothing was submitted; the row simply has no "
                    f"broker-measured buying power or margin requirement.")
                return None
            if self._order_refusal_in(described):
                # THE BROKER'S ANSWER, not a failure to get one. Returned as None it read
                # as "no precheck": the plan kept the buy, Submit sent it, and the broker
                # refused it again in the same words. No traceback: nothing went wrong here.
                logger.warning(
                    f"[Account {self.id}] The broker refuses {trading_order.symbol} in the "
                    f"dry run: {described} Nothing was submitted; the plan carries no order "
                    f"for it.")
                return OrderImpact(
                    symbol=trading_order.symbol,
                    # A refused order moves no buying power. Not a measurement: the
                    # consumer zeroes a refused row before it reads any figure.
                    change_in_buying_power=0.0,
                    accepted=False,
                    errors=[described],
                )
            logger.error(
                f"[Account {self.id}] Order preview failed for {trading_order.symbol}: "
                f"{described}", exc_info=True)
            return None

        effect = response.buying_power_effect
        fees = getattr(response, "fee_calculation", None)
        warnings = [str(w) for w in (response.warnings or [])]
        errors = [str(err) for err in (response.errors or [])]
        return OrderImpact(
            symbol=trading_order.symbol,
            # SIGNED: negative for a buy. Consume OrderImpact.bp_cost, never this.
            change_in_buying_power=float(effect.change_in_buying_power),
            # abs() ON BOTH -- LOAD-BEARING, NOT DEFENSIVE.
            #
            # `isolated_order_margin_requirement` and `total_fees` are both run through
            # `tastytrade.utils.set_sign_for` by a `model_validator(mode="before")`
            # (order.py:381-393 and :407-419). That helper does not NORMALISE a sign, it
            # CREATES a negative one: `if data["<key>-effect"] == DEBIT:
            # data[key] = -abs(...)`. A margin requirement and a fee are both debits, so
            # in production these arrive as -1500 and -0.03.
            #
            # Unlike change_in_buying_power, neither has a re-signing property on
            # OrderImpact: `margin_requirement` is a REQUIREMENT (capital tied up) and
            # `estimated_fees` is a COST, and both are consumed directly. A negative
            # requirement understates committed capital; a negative fee reads as a
            # rebate. Take the magnitude.
            margin_requirement=abs(float(effect.isolated_order_margin_requirement)),
            estimated_fees=abs(float(fees.total_fees)) if fees is not None else None,
            accepted=not errors,
            warnings=warnings,
            errors=errors,
            raw={
                "current_buying_power": float(effect.current_buying_power),
                "new_buying_power": float(effect.new_buying_power),
                "change_in_margin_requirement": float(effect.change_in_margin_requirement),
            },
        )

    # ------------------------------------------------------------------
    # Out of scope for TastyTrade (see class docstring). These are declared
    # @abstractmethod on AccountInterface, so they must exist for the class to be
    # instantiable -- but they fail LOUDLY rather than half-working.
    # ------------------------------------------------------------------

    def modify_order(self, order_id: str, trading_order: Optional[TradingOrder] = None):
        """NOT SUPPORTED on TastyTrade.

        The SDK exposes ``Account.replace_order``, but using it would need the whole
        cancel/replace + dependent-order bookkeeping AlpacaAccount carries. Cancel the
        order and submit a new one instead.
        """
        logger.error(
            f"[Account {self.id}] modify_order is not supported for TastyTrade "
            f"(order {order_id}); cancel and resubmit instead")
        return None

    # NotImplementedError, NOT `return False`. `False` means "I tried and the broker
    # refused"; NotImplementedError means "this broker cannot do this at all", and it is
    # the signal AccountInterface.submit_order documents and catches
    # (AccountInterface.py, the adjust_* bracket block). Returning False made that guard
    # DEAD CODE: submit_order swallowed the False, returned the successful entry order,
    # and the caller that asked for a protective stop got a live NAKED position reported
    # as success. Callers that want a boolean must catch it explicitly.

    def adjust_tp(self, transaction: Transaction, new_tp_price: float, source: str = "") -> bool:
        """NOT SUPPORTED: TastyTrade protective-leg management is out of scope."""
        raise NotImplementedError(
            f"[Account {self.id}] adjust_tp is not supported for TastyTrade "
            f"(transaction {transaction.id}, requested {new_tp_price}): this broker "
            f"cannot place a protective take-profit leg.")

    def adjust_sl(self, transaction: Transaction, new_sl_price: float, source: str = "") -> bool:
        """NOT SUPPORTED: TastyTrade protective-leg management is out of scope."""
        raise NotImplementedError(
            f"[Account {self.id}] adjust_sl is not supported for TastyTrade "
            f"(transaction {transaction.id}, requested {new_sl_price}): this broker "
            f"cannot place a protective stop leg.")

    def adjust_tp_sl(self, transaction: Transaction, new_tp_price: Optional[float] = None,
                     new_sl_price: Optional[float] = None, source: str = "") -> bool:
        """NOT SUPPORTED: TastyTrade protective-leg management is out of scope."""
        raise NotImplementedError(
            f"[Account {self.id}] adjust_tp_sl is not supported for TastyTrade "
            f"(transaction {transaction.id}, tp={new_tp_price}, sl={new_sl_price}): this "
            f"broker cannot place protective legs.")

    # ------------------------------------------------------------------
    # ALLOCATOR PROTECTION LAYER (per-symbol TP/SL as OCO complex orders)
    #
    # A SEPARATE, allocator-owned layer. The EXPERT paths above (adjust_tp / adjust_sl /
    # adjust_tp_sl / modify_order, ``supports_protective_legs = False``) stay refused on
    # purpose: those would have to keep a Transaction's protective legs in step, which this
    # adapter does not do. The methods below place, read and cancel plain OCO complex orders
    # for the allocator's own bookkeeping (``core/allocator_protection_service.py``) and have
    # explicit names so nothing can mistake them for the refused ones.
    #
    # Design and the list of what is NOT verified without a broker:
    # docs/plans/2026-10-04-allocator-tp-sl-design.md
    # ------------------------------------------------------------------

    #: Read by the allocator page / service: only an account that sets this True is offered
    #: the Set TP/SL control. Compared with ``is True`` by callers (a MagicMock is truthy).
    supports_allocator_protection = True

    #: Cancel confirmation polling: ask again every 2s for up to 30s.
    _PROTECTION_CANCEL_POLL_SECONDS = 2.0
    _PROTECTION_CANCEL_TIMEOUT_SECONDS = 30.0

    def _sleep(self, seconds: float) -> None:
        """Seam for tests: the cancel-confirmation poll waits through this."""
        import time
        time.sleep(seconds)

    def equity_tick_sizes(self, symbol: str):
        """The broker's tick table for ``symbol`` (``Equity.tick_sizes``), ``None`` if absent.

        Used only to snap protective prices onto the grid; a missing table falls back to the
        documented US-equity rule in ``allocator_protection.default_tick``, and the dry run
        rejects an off-tick price loudly either way.
        """
        from tastytrade.instruments import Equity
        if not self._check_authentication():
            return None
        equity = self._run_async(Equity.get(self._session, to_tastytrade_equity_symbol(symbol)))
        return getattr(equity, "tick_sizes", None)

    def dry_run_protective(self, symbol: str, quantity: int, sl_price: float,
                           tp_price: Optional[float] = None) -> "ProtectiveDryRun":
        """The broker's verdict on ONE protective order, by DRY RUN only: nothing is placed.

        ``tp_price`` None checks a plain stop; a price checks an OCO (limit OR stop). The verdict carries the
        signed buying-power change and, when the broker refuses, its own words (``margin_check_failed`` marks
        the reservation of a stop far below the market, A11). A refusal raised by the SDK and one returned in
        ``errors`` are both a ``not ok`` verdict, never an exception.
        """
        from tastytrade.instruments import Equity
        from tastytrade.order import ComplexOrderType, NewComplexOrder

        from ...core.allocator_protection import ProtectiveDryRun, is_margin_refusal

        if not self._check_authentication():
            return ProtectiveDryRun(False, None, f"not authenticated with TastyTrade: {self._authentication_error}")
        qty = Decimal(str(quantity)).quantize(Decimal(1))
        if qty <= 0 or not sl_price > 0:
            return ProtectiveDryRun(False, None, f"quantity {quantity} and stop {sl_price} must be positive")
        try:
            equity = self._run_async(Equity.get(self._session, to_tastytrade_equity_symbol(symbol)))
            tag = "ba2prot:dryrun"
            stop_order = NewOrder(
                time_in_force=OrderTimeInForce.GTC, order_type=TTOrderType.STOP,
                legs=[equity.build_leg(qty, OrderAction.SELL_TO_CLOSE)],
                stop_trigger=Decimal(str(sl_price)), external_identifier=tag)
            if tp_price is None:
                response = self._run_async(self._account.place_order(self._session, stop_order, dry_run=True))
            else:
                tp_order = NewOrder(
                    time_in_force=OrderTimeInForce.GTC, order_type=TTOrderType.LIMIT,
                    legs=[equity.build_leg(qty, OrderAction.SELL_TO_CLOSE)],
                    price=self._signed_price(tp_price, OrderDirection.SELL), external_identifier=tag)
                check_oco = NewComplexOrder(orders=[tp_order, stop_order], type=ComplexOrderType.OCO)
                response = self._run_async(self._account.place_complex_order(self._session, check_oco, dry_run=True))
        except Exception as e:  # noqa: BLE001 -- a refusal is a verdict, whatever raised it
            text = self._describe_broker_error(e, "the protective dry run")
            return ProtectiveDryRun(False, None, text, is_margin_refusal(text))
        errors = [getattr(e, "message", str(e)) for e in (getattr(response, "errors", None) or [])]
        effect = getattr(response, "buying_power_effect", None)
        change = None if effect is None else float(effect.change_in_buying_power)
        if errors:
            text = "; ".join(errors)
            return ProtectiveDryRun(False, change, text, is_margin_refusal(text))
        return ProtectiveDryRun(True, change, "")

    def _check_protective_vs_market(self, symbol: str, sl_price: float, tp_price=None) -> None:
        """Last line of defence: a stop at or above the market SELLS at once, a target at or below it fills at
        once. Reads the price straight from the broker through ``_get_instrument_current_price_impl``: the
        public ``get_instrument_current_price`` sits behind a 60 s cache that validation already used, so it
        could not catch a move since. 'mark' is the broker's consolidated live price (the one net liquidation
        is struck at); outside regular hours it is the broker's last mark and may lag the true quote, which
        cannot be verified offline. An unreadable price refuses (never assumed)."""
        from ...core.allocator_protection import ProtectionRefused
        try:
            fetched = self._get_instrument_current_price_impl([symbol], "mark")
            last = fetched.get(symbol) if isinstance(fetched, dict) else fetched
        except Exception as e:  # noqa: BLE001 -- refused, with the reason
            raise ProtectionRefused(f"[Account {self.id}] {symbol}: the current price could not be read ({e}); "
                                    f"protective orders are not placed blind") from e
        if last is None or float(last) <= 0:
            raise ProtectionRefused(f"[Account {self.id}] {symbol}: no current price; protective orders are "
                                    f"not placed blind")
        if float(sl_price) >= float(last):
            raise ProtectionRefused(f"[Account {self.id}] {symbol}: the stop {sl_price:g} is at or above the "
                                    f"market ({float(last):g}) and would sell at once")
        if tp_price is not None and float(tp_price) <= float(last):
            raise ProtectionRefused(f"[Account {self.id}] {symbol}: the take-profit {tp_price:g} is at or below "
                                    f"the market ({float(last):g}) and would fill at once")

    def place_protective_oco(self, symbol: str, quantity: int, tp_price: float,
                             sl_price: float, tag: str) -> "ProtectiveOcoResult":
        """Place ONE GTC OCO: sell ``quantity`` whole shares at a limit ``tp_price`` OR as a
        plain stop at ``sl_price``, whichever comes first.

        Real money. The sequence is: refuse bad input -> dry run (any ``errors`` refuse) ->
        place with ``dry_run=False`` (explicit: the SDK default is True) -> read the placed
        order back and require it to be live. Anything else raises ``ProtectionRefused``; a
        refusal is never swallowed and never leaves a half-placed order behind (an order that
        exists but cannot be shown live is cancelled before the raise).

        Both legs are SELL_TO_CLOSE of the same whole quantity, TIF GTC (a GTC is valid on
        priced orders; the DAY-for-MARKET rule in ``_tt_market_time_in_force`` does not apply),
        tagged with ``external_identifier=tag`` (non-numeric, so ``refresh_orders`` ignores the
        members: they match no TradingOrder row).

        The STOP is a plain stop (market once triggered), not a stop-limit: a stop-limit can be
        jumped by a gap and never fill.

        Raises:
            ProtectionRefused: for every refusal, with the broker's own words when it gave any.
        """
        from tastytrade.instruments import Equity
        from tastytrade.order import ComplexOrderType, NewComplexOrder

        from ...core.allocator_protection import (
            PlacementOutcomeUnknown, ProtectionRefused, ProtectiveOcoResult, classify_complex_order)
        from ...core.allocator_protection_models import SLICE_LIVE

        if not self._check_authentication():
            raise ProtectionRefused(
                f"[Account {self.id}] not authenticated with TastyTrade: {self._authentication_error}")
        qty = Decimal(str(quantity))
        if qty <= 0 or qty % 1 != 0:
            raise ProtectionRefused(
                f"[Account {self.id}] {symbol}: protective quantity {quantity} must be a positive "
                f"WHOLE number of shares (fractional quantities are refused on priced orders)")
        if not (sl_price > 0 and tp_price > sl_price):
            raise ProtectionRefused(
                f"[Account {self.id}] {symbol}: need 0 < stop ({sl_price}) < take-profit ({tp_price})")
        qty = qty.quantize(Decimal(1))
        self._check_protective_vs_market(symbol, sl_price, tp_price)

        try:
            equity = self._run_async(Equity.get(self._session, to_tastytrade_equity_symbol(symbol)))
            tp_order = NewOrder(
                time_in_force=OrderTimeInForce.GTC, order_type=TTOrderType.LIMIT,
                legs=[equity.build_leg(qty, OrderAction.SELL_TO_CLOSE)],
                price=self._signed_price(tp_price, OrderDirection.SELL),
                external_identifier=tag)
            sl_order = NewOrder(
                time_in_force=OrderTimeInForce.GTC, order_type=TTOrderType.STOP,
                legs=[equity.build_leg(qty, OrderAction.SELL_TO_CLOSE)],
                stop_trigger=Decimal(str(sl_price)), external_identifier=tag)
            complex_order = NewComplexOrder(orders=[tp_order, sl_order], type=ComplexOrderType.OCO)

            # DRY RUN FIRST (dry_run=True is the SDK default, written out on both calls).
            dry = self._run_async(
                self._account.place_complex_order(self._session, complex_order, dry_run=True))
            dry_errors = [getattr(e, "message", str(e)) for e in (getattr(dry, "errors", None) or [])]
            if dry_errors:
                raise ProtectionRefused(
                    f"[Account {self.id}] TastyTrade rejected the protective OCO for {symbol} in "
                    f"the dry run: {'; '.join(dry_errors)}")

        except ProtectionRefused:
            raise
        except Exception as e:
            raise ProtectionRefused(
                f"[Account {self.id}] preparing the protective OCO for {symbol} failed: "
                f"{self._describe_broker_error(e, 'protective OCO preparation')}") from e

        # THE LIVE CALL. Only a broker ANSWER (a TastytradeError: the SDK parsed a rejection) is a
        # refusal. Anything else -- a timeout, a dropped connection -- may have happened AFTER the
        # order reached the broker, so the outcome is UNKNOWN, never "refused": the service records
        # the tag and resolves it by finding the order at the broker.
        try:
            response = self._run_async(
                self._account.place_complex_order(self._session, complex_order, dry_run=False))
        except TastytradeError as e:
            raise ProtectionRefused(
                f"[Account {self.id}] placing the protective OCO for {symbol} failed: "
                f"{self._describe_broker_error(e, 'protective OCO placement')}") from e
        except Exception as e:
            raise PlacementOutcomeUnknown(
                f"[Account {self.id}] the protective OCO for {symbol} (tag {tag}) was sent but the call "
                f"raised {type(e).__name__}: {e}. It MAY be resting at the broker.",
                tag=tag, kind="OCO") from e

        placed = response.complex_order
        complex_id = getattr(placed, "id", None)
        errors = [getattr(e, "message", str(e)) for e in (getattr(response, "errors", None) or [])]
        if complex_id in (None, -1):
            raise ProtectionRefused(
                f"[Account {self.id}] TastyTrade returned no complex-order id for the protective "
                f"OCO on {symbol}" + (f": {'; '.join(errors)}" if errors else ""))

        # Read it back: the placement response is not evidence that it is RESTING.
        try:
            placed = self._run_async(self._account.get_complex_order(self._session, complex_id))
        except Exception as e:
            # The id is KNOWN and the order exists: never drop it. The service stores it on an
            # UNKNOWN slice and resolves (adopts or cancels) it; a cancel here would be unconfirmed.
            raise PlacementOutcomeUnknown(
                f"[Account {self.id}] placed protective OCO {complex_id} for {symbol} but could "
                f"not read it back ({self._describe_broker_error(e, 'the read-back')})",
                tag=tag, kind="OCO", broker_id=int(complex_id)) from e
        observation = classify_complex_order(placed, slice_quantity=float(qty),
                                             we_requested_cancel=False)
        if errors or observation.state != SLICE_LIVE:
            if observation.state not in ("LOST_REJECTED", "LOST_EXPIRED", "LOST_CANCELLED",
                                         "CANCELLED_BY_US"):
                if not self._cancel_after_failed_placement(symbol, complex_id):
                    raise PlacementOutcomeUnknown(
                        f"[Account {self.id}] the protective OCO {complex_id} for {symbol} is not live "
                        f"({observation.state}) and its cleanup cancel was not confirmed",
                        tag=tag, kind="OCO", broker_id=int(complex_id))
            raise ProtectionRefused(
                f"[Account {self.id}] the protective OCO {complex_id} for {symbol} is not live "
                f"({observation.state}: {observation.detail})"
                + (f"; broker said: {'; '.join(errors)}" if errors else ""))

        logger.info(
            f"[Account {self.id}] placed protective OCO {complex_id} for {symbol}: sell {qty} "
            f"@ {tp_price} limit OR stop {sl_price} (GTC, gtc_date={observation.gtc_date})")
        return ProtectiveOcoResult(
            complex_order_id=int(complex_id), tp_order_id=observation.tp_order_id,
            sl_order_id=observation.sl_order_id, status=observation.state,
            gtc_date=observation.gtc_date, tp_price=float(tp_price), sl_price=float(sl_price),
            quantity=int(qty))

    def _cancel_after_failed_placement(self, symbol: str, complex_id: int) -> bool:
        """Cancel of an OCO that was accepted but cannot be shown live. Returns whether the cancel was
        CONFIRMED (False: an order may still rest, and the caller must record it, never drop it)."""
        try:
            outcome = self.cancel_complex_order(complex_id)
            if not outcome.confirmed:
                logger.error(
                    f"[Account {self.id}] UNCONFIRMED protective OCO {complex_id} for {symbol}: the "
                    f"cleanup cancel was not confirmed. Check it on the TastyTrade site.")
            return bool(outcome.confirmed)
        except Exception as e:  # noqa: BLE001
            logger.error(
                f"[Account {self.id}] UNTRACKED protective OCO {complex_id} for {symbol}: cleanup "
                f"cancel failed: {self._describe_broker_error(e, 'the cleanup cancel')}. "
                f"Check it on the TastyTrade site.", exc_info=True)
            return False

    def get_complex_order_state(self, complex_order_id: int):
        """The broker's ``PlacedComplexOrder`` for one id (reads work for any past day).

        Raises whatever the SDK raises: the caller owns the decision that a failed read is a
        FAILED READ (reported), never "the order is gone".
        """
        if not self._check_authentication():
            raise RuntimeError(f"[Account {self.id}] not authenticated with TastyTrade")
        return self._run_async(
            self._account.get_complex_order(self._session, int(complex_order_id)))

    def list_live_complex_orders(self):
        """Complex orders the broker lists as live TODAY.

        Diagnostic only: ``get_live_complex_orders`` is documented as "placed today" in the SDK,
        so a GTC order placed last week may not appear. The protection reconcile therefore reads
        each placed id with ``get_complex_order_state`` instead.
        """
        if not self._check_authentication():
            raise RuntimeError(f"[Account {self.id}] not authenticated with TastyTrade")
        return self._run_async(self._account.get_live_complex_orders(self._session))

    def cancel_complex_order(self, complex_order_id: int) -> "CancelOutcome":
        """Cancel one complex order and CONFIRM it: the delete is only a request.

        ``delete_complex_order`` returns nothing and the orders may sit in Cancel Requested for
        a while (or fill in the meantime), so this polls ``get_complex_order`` every
        ``_PROTECTION_CANCEL_POLL_SECONDS`` up to ``_PROTECTION_CANCEL_TIMEOUT_SECONDS`` until
        every member is terminal. A delete that errors because the order is already finished is
        not a failure by itself -- the state read decides.

        Returns:
            CancelOutcome: ``confirmed`` True only when every member is final. ``filled`` True
            when a member filled (before or during the cancel).
        """
        import time
        from ...core.allocator_protection import (
            CancelOutcome, _member_fills, is_complex_order_terminal)

        if not self._check_authentication():
            return CancelOutcome(confirmed=False, filled=False,
                                 detail="not authenticated with TastyTrade")
        delete_error = None
        try:
            self._run_async(self._account.delete_complex_order(self._session, int(complex_order_id)))
        except Exception as e:  # noqa: BLE001 -- decided by the state read below
            delete_error = self._describe_broker_error(e, "complex-order cancellation")
            logger.warning(
                f"[Account {self.id}] delete of complex order {complex_order_id} raised: "
                f"{delete_error}; reading its state to decide")

        deadline = time.monotonic() + self._PROTECTION_CANCEL_TIMEOUT_SECONDS
        final = None
        while True:
            try:
                final = self._run_async(
                    self._account.get_complex_order(self._session, int(complex_order_id)))
            except Exception as e:  # noqa: BLE001
                detail = (f"could not read complex order {complex_order_id} after the cancel: "
                          f"{self._describe_broker_error(e, 'the cancel confirmation read')}")
                logger.error(f"[Account {self.id}] {detail}")
                return CancelOutcome(confirmed=False, filled=False, detail=detail)
            if is_complex_order_terminal(final):
                break
            if time.monotonic() >= deadline:
                detail = (f"complex order {complex_order_id} was not confirmed cancelled within "
                          f"{self._PROTECTION_CANCEL_TIMEOUT_SECONDS:g}s"
                          + (f" (delete said: {delete_error})" if delete_error else ""))
                logger.error(f"[Account {self.id}] {detail}")
                return CancelOutcome(confirmed=False, filled=False, final=final, detail=detail)
            self._sleep(self._PROTECTION_CANCEL_POLL_SECONDS)
        filled = any(_member_fills(o)[0] > 0 for o in (getattr(final, "orders", None) or []))
        return CancelOutcome(confirmed=True, filled=filled, final=final,
                             detail=delete_error or "")

    def place_protective_stop(self, symbol: str, quantity: int, sl_price: float,
                              tag: str) -> "ProtectiveStopResult":
        """Place ONE plain GTC stop-only SELL (not a complex order): the stop for the part of a
        position no take-profit covers (the "runner").

        Same discipline as ``place_protective_oco``: refuse bad input, DRY RUN first (any
        ``errors`` refuse), then ``dry_run=False`` (explicit: the SDK default is True), then read
        the order back and require it to be live; an accepted order that cannot be shown live is
        cancelled before the raise. A plain STOP (market once triggered), SELL_TO_CLOSE, TIF GTC,
        tagged with ``external_identifier=tag`` so ``refresh_orders`` ignores it.

        Raises:
            ProtectionRefused: for every refusal, with the broker's own words when it gave any.
        """
        from tastytrade.instruments import Equity

        from ...core.allocator_protection import (
            PlacementOutcomeUnknown, ProtectionRefused, ProtectiveStopResult, classify_complex_order)
        from ...core.allocator_protection_models import SLICE_LIVE

        if not self._check_authentication():
            raise ProtectionRefused(
                f"[Account {self.id}] not authenticated with TastyTrade: {self._authentication_error}")
        qty = Decimal(str(quantity))
        if qty <= 0 or qty % 1 != 0:
            raise ProtectionRefused(
                f"[Account {self.id}] {symbol}: protective quantity {quantity} must be a positive "
                f"WHOLE number of shares (fractional quantities are refused on priced orders)")
        if not sl_price > 0:
            raise ProtectionRefused(f"[Account {self.id}] {symbol}: the stop ({sl_price}) must be > 0")
        qty = qty.quantize(Decimal(1))
        self._check_protective_vs_market(symbol, sl_price)

        try:
            equity = self._run_async(Equity.get(self._session, to_tastytrade_equity_symbol(symbol)))
            order = NewOrder(
                time_in_force=OrderTimeInForce.GTC, order_type=TTOrderType.STOP,
                legs=[equity.build_leg(qty, OrderAction.SELL_TO_CLOSE)],
                stop_trigger=Decimal(str(sl_price)), external_identifier=tag)
            dry = self._run_async(self._account.place_order(self._session, order, dry_run=True))
            dry_errors = [getattr(e, "message", str(e)) for e in (getattr(dry, "errors", None) or [])]
            if dry_errors:
                raise ProtectionRefused(
                    f"[Account {self.id}] TastyTrade rejected the protective stop for {symbol} in "
                    f"the dry run: {'; '.join(dry_errors)}")
        except ProtectionRefused:
            raise
        except Exception as e:
            raise ProtectionRefused(
                f"[Account {self.id}] preparing the protective stop for {symbol} failed: "
                f"{self._describe_broker_error(e, 'protective stop preparation')}") from e
        # THE LIVE CALL: only a broker ANSWER is a refusal; a timeout may follow acceptance (UNKNOWN).
        try:
            response = self._run_async(self._account.place_order(self._session, order, dry_run=False))
        except TastytradeError as e:
            raise ProtectionRefused(
                f"[Account {self.id}] placing the protective stop for {symbol} failed: "
                f"{self._describe_broker_error(e, 'protective stop placement')}") from e
        except Exception as e:
            raise PlacementOutcomeUnknown(
                f"[Account {self.id}] the protective stop for {symbol} (tag {tag}) was sent but the call "
                f"raised {type(e).__name__}: {e}. It MAY be resting at the broker.",
                tag=tag, kind="STOP") from e

        order_id = getattr(response.order, "id", None)
        errors = [getattr(e, "message", str(e)) for e in (getattr(response, "errors", None) or [])]
        if order_id in (None, -1):
            raise ProtectionRefused(
                f"[Account {self.id}] TastyTrade returned no order id for the protective stop on "
                f"{symbol}" + (f": {'; '.join(errors)}" if errors else ""))
        try:
            state = self.get_protective_order_state(order_id)
        except Exception as e:
            raise PlacementOutcomeUnknown(
                f"[Account {self.id}] placed protective stop {order_id} for {symbol} but could not "
                f"read it back ({self._describe_broker_error(e, 'the read-back')})",
                tag=tag, kind="STOP", broker_id=int(order_id)) from e
        observation = classify_complex_order(state, slice_quantity=float(qty),
                                             we_requested_cancel=False)
        if errors or observation.state != SLICE_LIVE:
            if observation.state not in ("LOST_REJECTED", "LOST_EXPIRED", "LOST_CANCELLED",
                                         "CANCELLED_BY_US"):
                if not self._cancel_stop_after_failed_placement(symbol, order_id):
                    raise PlacementOutcomeUnknown(
                        f"[Account {self.id}] the protective stop {order_id} for {symbol} is not live "
                        f"({observation.state}) and its cleanup cancel was not confirmed",
                        tag=tag, kind="STOP", broker_id=int(order_id))
            raise ProtectionRefused(
                f"[Account {self.id}] the protective stop {order_id} for {symbol} is not live "
                f"({observation.state}: {observation.detail})"
                + (f"; broker said: {'; '.join(errors)}" if errors else ""))
        logger.info(f"[Account {self.id}] placed protective stop {order_id} for {symbol}: sell "
                    f"{qty} on a stop at {sl_price} (GTC, gtc_date={observation.gtc_date})")
        return ProtectiveStopResult(order_id=int(order_id), status=observation.state,
                                    gtc_date=observation.gtc_date, sl_price=float(sl_price),
                                    quantity=int(qty))

    def _cancel_stop_after_failed_placement(self, symbol: str, order_id: int) -> bool:
        try:
            outcome = self.cancel_protective_stop(order_id)
            if not outcome.confirmed:
                logger.error(
                    f"[Account {self.id}] UNCONFIRMED protective stop {order_id} for {symbol}: the "
                    f"cleanup cancel was not confirmed. Check it on the TastyTrade site.")
            return bool(outcome.confirmed)
        except Exception as e:  # noqa: BLE001
            logger.error(
                f"[Account {self.id}] UNTRACKED protective stop {order_id} for {symbol}: cleanup "
                f"cancel failed: {self._describe_broker_error(e, 'the cleanup cancel')}. "
                f"Check it on the TastyTrade site.", exc_info=True)
            return False

    #: History is read newest-first, ``_TAG_SEARCH_PAGE`` orders per page, at most this many pages.
    _TAG_SEARCH_PAGE = 50
    _TAG_SEARCH_MAX_PAGES = 6      # bounded: the search runs inside the account's protection lock

    def find_protective_orders_by_tag(self, tag: str, since=None, kind=None):
        """Find resting/recent protective orders carrying ``external_identifier == tag``.

        The resolver of an UNKNOWN placement (the live call raised and we do not know whether the
        order reached the broker). Returns ``[(kind, broker_id, wrapper)]`` where ``kind`` is ``"OCO"`` or
        ``"STOP"`` and ``wrapper`` reads like a complex order (``.orders``). Raises on a failed read OR an
        unverifiable history: "nothing found" must mean nothing was there, never that we could not look.

        Only the PLAIN order endpoints are searched (today's live orders and the plain history asked ``sort='Desc', start_at=since``): an OCO's legs appear there
        with their ``complex_order_id`` and the complex order is then read by id. The complex-order
        history is never read (it has no filter or sort and covers the account's whole life). ``kind``
        ``"STOP"`` skips every complex endpoint. The server's ordering is not trusted: an ascending page
        raises (and so does a full page that never reaches ``since`` within the page cap); the caller
        then concludes nothing.
        """
        from datetime import timezone
        from types import SimpleNamespace
        if not self._check_authentication():
            raise RuntimeError(f"[Account {self.id}] not authenticated with TastyTrade")
        want_oco = kind in (None, "OCO")
        want_stop = kind in (None, "STOP")
        found, seen = [], set()

        def order_time(item):
            stamp = getattr(item, "received_at", None) or getattr(item, "updated_at", None)
            if stamp is None:
                return None
            return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)

        def history():
            out = []
            for page in range(self._TAG_SEARCH_MAX_PAGES):
                rows = list(self._run_async(self._account.get_order_history(
                    self._session, per_page=self._TAG_SEARCH_PAGE, page_offset=page, sort="Desc",
                    start_at=since.isoformat() if since is not None else None)))
                out.extend(rows)
                if since is None or len(rows) < self._TAG_SEARCH_PAGE:
                    return out
                stamps = [t for t in (order_time(r) for r in rows) if t is not None]
                if len(stamps) > 1 and stamps[0] < stamps[-1]:
                    raise RuntimeError("the order history came back oldest-first although it was asked "
                                       "newest-first; the search cannot be trusted")
                if len(stamps) > 1 and stamps[0] > stamps[-1] and min(stamps) < since:
                    return out
            raise RuntimeError(f"the order history was read {self._TAG_SEARCH_MAX_PAGES} pages deep and "
                               f"still is not complete back to {since}; the search is incomplete")

        def tagged(order):
            return getattr(order, "external_identifier", None) == tag

        for order in list(self._run_async(self._account.get_live_orders(self._session))) + history():
            if not tagged(order):
                continue
            complex_id = getattr(order, "complex_order_id", None)
            if complex_id not in (None, 0):
                if want_oco and ("OCO", complex_id) not in seen:
                    seen.add(("OCO", complex_id))
                    found.append(("OCO", int(complex_id), self.get_complex_order_state(int(complex_id))))
            elif want_stop and ("STOP", order.id) not in seen:
                seen.add(("STOP", order.id))
                found.append(("STOP", int(order.id), SimpleNamespace(id=int(order.id), orders=[order])))
        return found

    def cancel_protective_batch(self, items):
        """Cancel several protective orders with ONE shared confirmation poll.

        ``items`` is ``[("OCO", complex_id) | ("STOP", order_id)]``. Every delete is sent first, then
        all states are polled together every ``_PROTECTION_CANCEL_POLL_SECONDS`` up to
        ``_PROTECTION_CANCEL_TIMEOUT_SECONDS`` in TOTAL, so cancelling many orders does not take
        ``n x 30s`` (the window in which the position is unprotected). Returns
        ``{(kind, id): CancelOutcome}``; ``confirmed`` only when every member is final.
        """
        import time
        from ...core.allocator_protection import (
            CancelOutcome, _member_fills, is_complex_order_terminal)

        outcomes = {}
        if not self._check_authentication():
            return {item: CancelOutcome(confirmed=False, filled=False,
                                        detail="not authenticated with TastyTrade") for item in items}
        delete_errors = {}
        for kind, oid in items:
            try:
                if kind == "STOP":
                    self._run_async(self._account.delete_order(self._session, int(oid)))
                else:
                    self._run_async(self._account.delete_complex_order(self._session, int(oid)))
            except Exception as e:  # noqa: BLE001 -- decided by the state read below
                delete_errors[(kind, oid)] = self._describe_broker_error(e, "protective-order cancellation")
        pending = list(items)
        deadline = time.monotonic() + self._PROTECTION_CANCEL_TIMEOUT_SECONDS
        last = {}
        while pending:
            still = []
            for item in pending:
                kind, oid = item
                try:
                    final = (self.get_protective_order_state(oid) if kind == "STOP"
                             else self._run_async(self._account.get_complex_order(self._session, int(oid))))
                except Exception as e:  # noqa: BLE001
                    outcomes[item] = CancelOutcome(
                        confirmed=False, filled=False,
                        detail=f"could not read {kind} {oid} after the cancel: "
                               f"{self._describe_broker_error(e, 'the cancel confirmation read')}")
                    continue
                last[item] = final
                if is_complex_order_terminal(final):
                    filled = any(_member_fills(o)[0] > 0 for o in (getattr(final, "orders", None) or []))
                    outcomes[item] = CancelOutcome(confirmed=True, filled=filled, final=final,
                                                   detail=delete_errors.get(item, ""))
                else:
                    still.append(item)
            pending = still
            if not pending:
                break
            if time.monotonic() >= deadline:
                for item in pending:
                    outcomes[item] = CancelOutcome(
                        confirmed=False, filled=False, final=last.get(item),
                        detail=f"{item[0]} {item[1]} was not confirmed cancelled within "
                               f"{self._PROTECTION_CANCEL_TIMEOUT_SECONDS:g}s"
                               + (f" (delete said: {delete_errors[item]})" if item in delete_errors else ""))
                break
            self._sleep(self._PROTECTION_CANCEL_POLL_SECONDS)
        for item, outcome in outcomes.items():
            if not outcome.confirmed:
                logger.error(f"[Account {self.id}] {outcome.detail}")
        return outcomes

    def get_protective_order_state(self, order_id: int):
        """The broker's state of ONE plain order, wrapped as ``SimpleNamespace(id, orders=[order])``
        so it reads exactly like a complex order to ``classify_complex_order`` (a stop-only
        slice is classified by the same rules as an OCO with a single member).

        Raises whatever the SDK raises: a failed read is a FAILED READ, never "the order is gone".
        """
        from types import SimpleNamespace
        if not self._check_authentication():
            raise RuntimeError(f"[Account {self.id}] not authenticated with TastyTrade")
        placed = self._run_async(self._account.get_order(self._session, int(order_id)))
        return SimpleNamespace(id=int(order_id), orders=[placed])

    def cancel_protective_stop(self, order_id: int) -> "CancelOutcome":
        """Cancel one stop-only order and CONFIRM it (``delete_order`` is only a request; polls
        ``get_order`` like ``cancel_complex_order``). ``confirmed`` True only when final."""
        import time
        from ...core.allocator_protection import (
            CancelOutcome, _member_fills, is_complex_order_terminal)

        if not self._check_authentication():
            return CancelOutcome(confirmed=False, filled=False,
                                 detail="not authenticated with TastyTrade")
        delete_error = None
        try:
            self._run_async(self._account.delete_order(self._session, int(order_id)))
        except Exception as e:  # noqa: BLE001 -- decided by the state read below
            delete_error = self._describe_broker_error(e, "order cancellation")
            logger.warning(f"[Account {self.id}] delete of order {order_id} raised: "
                           f"{delete_error}; reading its state to decide")
        deadline = time.monotonic() + self._PROTECTION_CANCEL_TIMEOUT_SECONDS
        while True:
            try:
                final = self.get_protective_order_state(order_id)
            except Exception as e:  # noqa: BLE001
                detail = (f"could not read order {order_id} after the cancel: "
                          f"{self._describe_broker_error(e, 'the cancel confirmation read')}")
                logger.error(f"[Account {self.id}] {detail}")
                return CancelOutcome(confirmed=False, filled=False, detail=detail)
            if is_complex_order_terminal(final):
                break
            if time.monotonic() >= deadline:
                detail = (f"order {order_id} was not confirmed cancelled within "
                          f"{self._PROTECTION_CANCEL_TIMEOUT_SECONDS:g}s"
                          + (f" (delete said: {delete_error})" if delete_error else ""))
                logger.error(f"[Account {self.id}] {detail}")
                return CancelOutcome(confirmed=False, filled=False, final=final, detail=detail)
            self._sleep(self._PROTECTION_CANCEL_POLL_SECONDS)
        filled = any(_member_fills(o)[0] > 0 for o in final.orders)
        return CancelOutcome(confirmed=True, filled=filled, final=final, detail=delete_error or "")

    def refresh_positions(self) -> bool:
        """Confirm the broker's equity book is readable.

        TastyTrade positions are always fetched live, so there is no cache to refresh
        -- but the return value is a real signal that the broker answered. ``None``
        from ``get_positions`` means the FETCH FAILED (not a flat account), so it maps
        to False here, exactly as AlpacaAccount.refresh_positions does.
        """
        positions = self.get_positions()
        if positions is None:
            logger.error(f"[Account {self.id}] Error refreshing positions from TastyTrade: fetch failed")
            return False
        logger.info(
            f"[Account {self.id}] Successfully refreshed {len(positions)} positions from TastyTrade")
        return True

    def refresh_orders(self, **kwargs) -> bool:
        """Sync our TradingOrder rows with TastyTrade's order book.

        Without this, ``refresh_transactions``
        (ReadOnlyAccountInterface.refresh_transactions) has nothing to derive from and
        every transaction stays WAITING forever.

        Matching is on ``external_identifier`` first (we set it to our own row id at
        submission -- TastyTrade's equivalent of Alpaca's ``client_order_id``), then on
        ``broker_order_id``. SQLite recycles row ids and the whole history is walked, so an
        external_identifier match is applied only when the row stores THAT broker id; a row
        with no broker id yet adopts only an order received no earlier than the row (see
        ``_may_adopt_broker_order``), one per row (``_choose_adoption_candidate``). An unmapped
        broker status is never written over the row's status. Unlike AlpacaAccount.refresh_orders this does NOT cancel
        rows that are missing from the response: TastyTrade's order history is
        paginated and date-windowed, so absence is not evidence of cancellation.

        Args:
            **kwargs: absorbs the Alpaca-specific ``heuristic_mapping`` / ``fetch_all``
                that ui/pages/overview.py and core/TradeManager.py pass by name.

        Returns:
            bool: False only when the broker fetch itself failed.
        """
        if not self._check_authentication():
            return False
        try:
            raw_orders = self._run_async(
                self._account.get_order_history(self._session, page_offset=None))
        except Exception as e:
            logger.error(
                f"[Account {self.id}] Error refreshing orders from TastyTrade: "
                f"{self._describe_broker_error(e, 'the order refresh')}",
                exc_info=True)
            return False

        updated_count = 0
        mapped_count = 0
        # Pass 1: resolve each broker order to (at most) one row. A row matched by its
        # external_identifier is applied only when it stores THIS broker id; a row without a
        # broker id collects adoption candidates, decided in pass 2 independently of the
        # history's iteration order.
        matched = []        # (db_order, raw, broker_order_id, broker_state)
        candidates = {}     # row id -> [(raw, broker_order_id, broker_state)]
        for raw in raw_orders:
            raw_id = getattr(raw, "id", None)
            if raw_id in (None, -1):
                continue
            broker_order_id = str(raw_id)

            broker_state = self.tastytrade_order_to_tradingorder(raw)
            if broker_state is None:
                continue

            db_order = None
            external_identifier = getattr(raw, "external_identifier", None)
            if external_identifier:
                try:
                    candidate = get_instance(TradingOrder, int(external_identifier))
                except (InstanceNotFound, TypeError, ValueError):
                    candidate = None
                if candidate is not None and candidate.account_id == self.id:
                    if candidate.broker_order_id:
                        if candidate.broker_order_id == broker_order_id:
                            db_order = candidate
                        else:
                            # tradingorder ids are recycled by SQLite: this is another
                            # (earlier) order that carried the same row id.
                            self._log_unapplied_broker_order(
                                raw, candidate,
                                f"the row tracks broker order {candidate.broker_order_id}")
                    elif self._may_adopt_broker_order(raw, candidate):
                        candidates.setdefault(candidate.id, []).append(
                            (raw, broker_order_id, broker_state))
                        continue

            if db_order is None:
                with get_db() as session:
                    found = session.exec(
                        select(TradingOrder).where(
                            TradingOrder.broker_order_id == broker_order_id,
                            TradingOrder.account_id == self.id,
                        )
                    ).first()
                    found_id = found.id if found else None
                db_order = get_instance(TradingOrder, found_id) if found_id else None
            if db_order is None:
                continue
            matched.append((db_order, raw, broker_order_id, broker_state))

        # Pass 2: one broker order per row without a broker id, chosen deterministically.
        for row_id, row_candidates in candidates.items():
            chosen = self._choose_adoption_candidate(row_id, row_candidates)
            matched.append((get_instance(TradingOrder, row_id), *chosen))

        for db_order, raw, broker_order_id, broker_state in matched:
            if broker_state.status == OrderStatus.UNKNOWN:
                # Never write UNKNOWN over a status we know; the order is left as it is.
                self._warn_unmapped_status_once(raw, db_order, broker_order_id)
                continue

            has_changes = False

            # PENDING_CANCEL only advances once the broker reaches a FINAL state --
            # a dependent replacement must not fire before the qty is released.
            if db_order.status == OrderStatus.PENDING_CANCEL:
                resolved = OrderStatus.resolve_pending_cancel(broker_state.status)
                if resolved is not None and resolved != db_order.status:
                    logger.info(
                        f"Order {db_order.id} PENDING_CANCEL -> {resolved.value} "
                        f"(broker reported {broker_state.status})")
                    db_order.status = resolved
                    has_changes = True
            elif db_order.status != broker_state.status:
                logger.debug(
                    f"Order {db_order.id} status changed: {db_order.status} -> {broker_state.status}")
                db_order.status = broker_state.status
                has_changes = True

            if float(db_order.filled_qty or 0.0) != float(broker_state.filled_qty or 0.0):
                db_order.filled_qty = broker_state.filled_qty
                has_changes = True

            if broker_state.open_price is not None and db_order.open_price != broker_state.open_price:
                db_order.open_price = broker_state.open_price
                has_changes = True

            if not db_order.broker_order_id:
                db_order.broker_order_id = broker_order_id
                mapped_count += 1
                has_changes = True

            if has_changes:
                update_instance(db_order)
                updated_count += 1

        logger.info(
            f"[Account {self.id}] Refreshed TastyTrade orders: {updated_count} updated, "
            f"{mapped_count} mapped via external_identifier")
        return True

    #: How much EARLIER than its row a broker order may have been received and still be
    #: adopted by a row without a broker id: local-vs-broker clock skew only. The row is
    #: written before ``place_order`` is called, so a genuine order is never older than it.
    _ADOPTION_CLOCK_TOLERANCE = timedelta(seconds=60)

    #: ``(account id, broker order id, raw status)`` already warned about by refresh_orders.
    _UNMAPPED_STATUS_WARNED: set = set()

    @staticmethod
    def _as_utc(stamp):
        """A datetime as aware UTC; SQLite hands back naive datetimes that ARE UTC."""
        from datetime import timezone
        if stamp.tzinfo is None:
            return stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)

    def _log_unapplied_broker_order(self, raw, row, reason: str) -> None:
        """A broker order carrying a row's identifier that is NOT applied to the row. DEBUG
        for history; WARNING while it is still working, since nobody tracks that order."""
        status = getattr(raw, "status", None)
        message = (f"[Account {self.id}] TastyTrade order {getattr(raw, 'id', None)} "
                   f"(status {getattr(status, 'value', status)}) carries external_identifier "
                   f"{getattr(raw, 'external_identifier', None)!r} but is not applied to row "
                   f"{row.id}: {reason}")
        if status in self._TT_OPEN_STATUSES:
            logger.warning(f"{message}; this WORKING order is not tracked by any row")
        else:
            logger.debug(message)

    def _may_adopt_broker_order(self, raw, row) -> bool:
        """Whether a row WITHOUT a broker id may adopt this broker order: only one received
        no earlier than the row's creation (minus clock-skew tolerance). An order from before
        the row existed belongs to an earlier row with the same recycled id."""
        received = getattr(raw, "received_at", None)
        if received is None:
            self._log_unapplied_broker_order(raw, row, "the broker order has no receipt time")
            return False
        if row.created_at is None:
            self._log_unapplied_broker_order(raw, row, "the row has no creation time")
            return False
        if self._as_utc(received) < self._as_utc(row.created_at) - self._ADOPTION_CLOCK_TOLERANCE:
            self._log_unapplied_broker_order(
                raw, row, f"it was received at {received}, before the row was created "
                          f"({row.created_at}); a recycled row id?")
            return False
        return True

    def _choose_adoption_candidate(self, row_id: int, row_candidates):
        """The ONE broker order a row without a broker id adopts, independent of the order
        the history was walked in: a working order first, then one with fills, then the most
        recently received, then the highest broker id."""
        def rank(item):
            raw, broker_order_id, broker_state = item
            return (getattr(raw, "status", None) in self._TT_OPEN_STATUSES,
                    broker_state.filled_qty is not None and float(broker_state.filled_qty) > 0,
                    self._as_utc(raw.received_at),
                    int(broker_order_id))

        chosen = max(row_candidates, key=rank)
        if len(row_candidates) > 1:
            listed = ", ".join(
                f"{bid} ({getattr(getattr(r, 'status', None), 'value', getattr(r, 'status', None))})"
                for r, bid, _s in sorted(row_candidates, key=rank, reverse=True))
            logger.warning(
                f"[Account {self.id}] Row {row_id} has no broker id and {len(row_candidates)} "
                f"TastyTrade orders carry its identifier: {listed}; adopting {chosen[1]}")
        return chosen

    def _warn_unmapped_status_once(self, raw, row, broker_order_id: str) -> None:
        """Name an unmapped broker status ONCE per order (refresh walks the whole history)."""
        raw_status = getattr(raw, "status", None)
        key = (self.id, broker_order_id, repr(raw_status))
        if key in self._UNMAPPED_STATUS_WARNED:
            return
        self._UNMAPPED_STATUS_WARNED.add(key)
        logger.warning(
            f"[Account {self.id}] TastyTrade order {broker_order_id} reports unmapped status "
            f"{raw_status!r}; row {row.id} left unchanged at {row.status}")

    @staticmethod
    def _net_dividend(gross_total: float, tax_total: float) -> float:
        """The NET dividend kept for ONE ``(symbol, transaction_date)``.

        THE single definition of a net dividend for this adapter: both
        ``get_dividends`` and ``get_cash_transfers`` derive from it, so the two seams
        can never disagree about the same broker history (they did: a multi-leg
        dividend came out of the ledger seam short by the whole withholding).

        FLOORED AT ZERO. ``CashTransfer.amount`` is documented POSITIVE for a dividend
        and ``is_income`` gates the ledger on ``amount > 0``; withholding larger than
        the gross it belongs to is a CORRECTION, not negative income.
        """
        gross = round(float(gross_total), 2)
        tax = round(abs(float(tax_total)), 2)
        if tax > gross:
            logger.warning(
                f"Dividend withholding {tax:.2f} exceeds the {gross:.2f} gross it "
                f"belongs to; reporting 0.00 income rather than a negative dividend")
        net = round(gross - tax, 2)
        return net if net > 0 else 0.0

    @classmethod
    def _net_dividend_legs(cls, gross_values, tax_total) -> List[float]:
        """Split ONE ``(symbol, date)``'s net dividend back across its GROSS legs.

        TastyTrade posts a dividend as one or MORE positive ``Money Movement`` /
        ``Dividend`` legs (a regular dividend, a special dividend, a correction) plus
        at most one negative withholding leg, all sharing ``(symbol,
        transaction_date)``.

        The tax is allocated PRO RATA across that key's gross legs. The two
        alternatives were both worse:
          * subtracting the key's whole tax from EVERY gross leg -- what this used to
            do -- charged the tax once per leg (1.00 + 0.57 with 0.24 tax posted 1.09
            instead of 1.33) and could drive a small leg NEGATIVE; and
          * collapsing the key to a single row would drop the other legs' broker ids,
            and ``(account_id, external_id)`` is the ``portfolio_income_event``
            idempotency key -- a previously synced leg would be stranded at its old,
            wrong amount forever instead of being upserted.

        Returns:
            List[float]: one net amount per gross leg, in the given order, each
            rounded to cents, each ``>= 0``, summing EXACTLY to
            ``_net_dividend(sum(gross), tax)``.
        """
        gross = [round(float(g), 2) for g in gross_values]
        if not gross:
            return []
        total_gross = round(sum(gross), 2)
        target = cls._net_dividend(total_gross, tax_total)
        if total_gross <= 0 or target <= 0:
            return [0.0] * len(gross)
        nets = [round(g * target / total_gross, 2) for g in gross]
        # Largest-remainder: park the rounding residual on the BIGGEST leg so the
        # allocation sums to the key's net to the cent.
        residual = round(target - round(sum(nets), 2), 2)
        if residual:
            biggest = max(range(len(gross)), key=lambda i: gross[i])
            nets[biggest] = round(nets[biggest] + residual, 2)
        return [n if n > 0 else 0.0 for n in nets]

    def get_dividend_metadata(self, symbols) -> Dict[str, Dict]:
        """The broker's own dividend metadata for ``symbols`` (read-only, ONE market-metrics
        request for the whole list), as plain dicts keyed by UPPERCASE symbol::

            {'rate': float|None, 'ex_date': date|None, 'next_date': date|None,
             'pay_date': date|None, 'yield': float|None}

        Fields relied on (``tastytrade.metrics.MarketMetricInfo``): ``dividend_rate_per_share``,
        ``dividend_ex_date``, ``dividend_next_date``, ``dividend_pay_date``, ``dividend_yield``.
        Any failure -> ``{}`` (logged once) so the caller falls back to its next source. Never
        call this from the UI loop: it blocks on the broker (use a worker thread).
        """
        syms = sorted({str(s).strip().upper() for s in (symbols or []) if s})
        tt_syms = list(self._tt_symbols(syms, "dividend metadata").values())
        if not tt_syms or not self._check_authentication():
            return {}
        try:
            from tastytrade.metrics import get_market_metrics
            items = self._run_async(get_market_metrics(self._session, tt_syms))
        except Exception as e:
            logger.warning(f"[Account {self.id}] dividend metadata unavailable: "
                           f"{self._describe_broker_error(e, 'the market-metrics request')}")
            return {}

        def num(v):
            return float(v) if v is not None else None
        out: Dict[str, Dict] = {}
        for m in items or []:
            sym = str(getattr(m, 'symbol', '') or '').upper()
            if not is_tastytrade_equity_symbol(sym):
                continue
            out[from_tastytrade_equity_symbol(sym)] = {'rate': num(getattr(m, 'dividend_rate_per_share', None)),
                        'ex_date': getattr(m, 'dividend_ex_date', None),
                        'next_date': getattr(m, 'dividend_next_date', None),
                        'pay_date': getattr(m, 'dividend_pay_date', None),
                        'yield': num(getattr(m, 'dividend_yield', None))}
        return out

    def _dividends_impl(self, symbol, start_date, end_date, strict: bool):
        # Asked in TastyTrade's spelling (raises for a symbol it has none for); rows answered in the platform's.
        tt_symbol = to_tastytrade_equity_symbol(symbol) if symbol else None

        def _range(p):
            if start_date:
                p["start_date"] = start_date.date() if isinstance(start_date, datetime) else start_date
            if end_date:
                p["end_date"] = end_date.date() if isinstance(end_date, datetime) else end_date
            if tt_symbol:
                p["symbol"] = tt_symbol
            return p

        # DRIP share-receipt legs (enrichment only): Receive Deliver / Dividend.
        drip_map = {}  # (symbol, date) -> (qty, price)
        try:
            rd_txns = self._run_async(self._account.get_history(
                self._session, **_range({"types": ["Receive Deliver"],
                                         "sub_types": ["Dividend"], "sort": "Asc",
                                         "page_offset": None})))
            for txn in rd_txns:
                sym = _platform_symbol_of(getattr(txn, 'underlying_symbol', None) or getattr(txn, 'symbol', None),
                                          getattr(txn, 'instrument_type', None))
                d = getattr(txn, 'transaction_date', None)
                qty = float(getattr(txn, 'quantity', 0) or 0)
                if sym and d and qty > 0:
                    drip_map[(sym, d)] = (qty, float(getattr(txn, 'price', 0) or 0))
        except Exception as e:
            if strict:        # a missing DRIP leg would book a reinvested dividend as cash
                raise
            logger.warning(
                f"[Account {self.id}] DRIP share-receipt fetch failed: "
                f"{self._describe_broker_error(e, 'the DRIP share-receipt fetch')}")

        # Cash dividends + tax: Money Movement transactions, sub_type "Dividend"
        # only (excludes the "Withdrawal" reinvest leg, ACH deposits, fee
        # adjustments, etc.). Positive net = gross, negative net = tax.
        gross_map = {}  # (symbol, date) -> gross dividend
        tax_map = {}    # (symbol, date) -> tax withheld (positive)
        mm_txns = self._run_async(self._account.get_history(
            self._session, **_range({"types": ["Money Movement"], "sort": "Asc",
                                     "page_offset": None})))
        for mm in mm_txns:
            if getattr(mm, 'transaction_sub_type', None) != 'Dividend':
                continue
            sym = _platform_symbol_of(getattr(mm, 'underlying_symbol', None) or getattr(mm, 'symbol', None),
                                      getattr(mm, 'instrument_type', None))
            d = getattr(mm, 'transaction_date', None)
            if not sym or not d:
                continue
            net_val = float(getattr(mm, 'net_value', 0) or 0)
            key = (sym, d)
            if net_val > 0:
                gross_map[key] = gross_map.get(key, 0.0) + net_val
            elif net_val < 0:
                tax_map[key] = tax_map.get(key, 0.0) + abs(net_val)

        # Anchor on the GROSS dividend keys (one positive cash dividend per
        # symbol+date). Tax is linked back by the SAME (symbol, date) key, so
        # withholding only ever reduces its own symbol's dividend -- an
        # unrelated/orphan tax line (no matching gross) is never emitted as a
        # phantom negative dividend.
        dividends = []
        for key in sorted(gross_map, key=lambda k: (str(k[1]), str(k[0]))):
            sym, d = key
            gross = round(gross_map.get(key, 0.0), 2)
            tax = round(tax_map.get(key, 0.0), 2)
            drip_qty, drip_price = drip_map.get(key, (None, None))
            dividends.append({
                'symbol': sym,
                # NET dividend (income kept). Same helper get_cash_transfers uses,
                # so the two seams cannot disagree about the same history.
                'amount': self._net_dividend(gross, tax),
                'gross_amount': gross,
                'tax_withheld': tax,
                'date': d,
                'drip_quantity': drip_qty,
                'drip_price': drip_price,
            })

        logger.debug(f"[Account {self.id}] Retrieved {len(dividends)} dividend records")
        return dividends

    def get_dividends_strict(self, symbol=None, start_date=None, end_date=None) -> List[Dict]:
        """``get_dividends`` that RAISES instead of answering ``[]`` when the broker cannot be read (also when the
        DRIP enrichment fails: without it a reinvested dividend would read as cash). [] means no dividends."""
        self._require_session()
        return self._dividends_impl(symbol, start_date, end_date, True)

    def get_dividends(self, symbol=None, start_date=None, end_date=None) -> List[Dict]:
        """Return one record per dividend the account received.

        Dividends are driven by the CASH event, not the reinvestment. TastyTrade
        posts each dividend as a group of ``Money Movement`` transactions with
        ``transaction_sub_type == "Dividend"`` per (symbol, date):
            +1.57  "TIDAL TRUST II"   gross dividend (positive)
            -0.24  "TIDAL TRUST II"   tax withheld   (negative)
        When DRIP is enabled there is additionally:
            - a ``Money Movement`` / ``Withdrawal`` "Cash dividend reinvested
              into X" leg (the net cash spent buying shares), and
            - a ``Receive Deliver`` / ``Dividend`` leg crediting the shares.
        We anchor on the ``Money Movement`` / ``Dividend`` cash so a dividend
        shows up whether or not it was reinvested (with DRIP off there is no
        ``Receive Deliver`` leg at all), and we ENRICH with the share-receipt
        leg only when present.

        ``amount`` is the NET dividend (gross - tax) — the income actually kept.
        ``gross_amount`` / ``tax_withheld`` carry the breakdown.
        ``drip_quantity`` / ``drip_price`` are None for non-reinvested (cash)
        dividends.
        """
        if not self._check_authentication():
            return []
        try:
            return self._dividends_impl(symbol, start_date, end_date, False)
        except Exception as e:
            logger.error(f"[Account {self.id}] Error fetching dividends: "
                f"{self._describe_broker_error(e, 'the dividend fetch')}", exc_info=True)
            return []

    #: Money Movement sub-types that ADD cash to the account.
    _TT_DEPOSIT_SUB_TYPES = ("Deposit", "Transfer")
    #: Money Movement sub-types that REMOVE cash from the account.
    _TT_WITHDRAWAL_SUB_TYPES = ("Withdrawal", "Transfer")

    def get_cash_transfers(self, start_date=None, end_date=None) -> List[CashTransfer]:
        """Deposits, withdrawals and dividends over a date window.

        ``page_offset=None`` is the SDK "all pages" sentinel. ``external_id`` is the
        broker transaction id -- the ``(account_id, external_id)`` idempotency key of
        ``portfolio_income_event`` -- so re-syncing a window upserts instead of
        duplicating.

        A dividend arrives as one or MORE positive gross legs plus (optionally) a
        NEGATIVE tax leg, all sharing the same ``(symbol, transaction_date)``. ONE
        CashTransfer is emitted per GROSS leg, keeping that leg's own id, and the key's
        withholding is netted ONCE -- allocated pro rata across its legs by
        ``_net_dividend_legs`` -- so the ledger records the income actually KEPT and the
        id stays 1:1. A DIVIDEND amount is never negative.

        Returns:
            List[CashTransfer]: ``[]`` on failure as well as on genuine emptiness (this
            seam does not distinguish the two); the failure is logged.
        """
        return self._cash_transfers_impl(start_date, end_date, strict=False)

    def get_cash_transfers_strict(self, start_date=None, end_date=None) -> List[CashTransfer]:
        """``get_cash_transfers`` that RAISES when the broker cannot be read: [] means there were none."""
        return self._cash_transfers_impl(start_date, end_date, strict=True)

    def _cash_transfers_impl(self, start_date, end_date, strict: bool) -> List[CashTransfer]:
        if not self._check_authentication():
            if strict:
                raise ConnectionError(f"TastyTradeAccount {self.id}: not authenticated with the broker")
            return []

        params = {"types": ["Money Movement"], "sort": "Asc", "page_offset": None}
        if start_date is not None:
            params["start_date"] = start_date.date() if isinstance(start_date, datetime) else start_date
        if end_date is not None:
            params["end_date"] = end_date.date() if isinstance(end_date, datetime) else end_date

        try:
            transactions = self._run_async(self._account.get_history(self._session, **params))
        except Exception as e:
            if strict:
                raise
            logger.error(f"[Account {self.id}] Error fetching cash transfers: "
                f"{self._describe_broker_error(e, 'the cash-transfer fetch')}", exc_info=True)
            return []

        # Pass 1: GROUP the dividend legs by (symbol, date). Withholding belongs to the
        # whole key, so it must be netted ONCE across that key's gross legs -- taking
        # the key's whole tax off EVERY gross leg charged it once per leg.
        gross_legs = {}   # (symbol, date) -> [(row index, gross amount), ...]
        tax_by_key = {}   # (symbol, date) -> withholding, as a positive magnitude
        for index, txn in enumerate(transactions):
            if getattr(txn, "transaction_sub_type", None) != "Dividend":
                continue
            net_value = float(getattr(txn, "net_value", 0) or 0)
            key = (_platform_symbol_of(getattr(txn, "underlying_symbol", None) or getattr(txn, "symbol", None),
                                       getattr(txn, "instrument_type", None)),
                   getattr(txn, "transaction_date", None))
            if net_value > 0:
                gross_legs.setdefault(key, []).append((index, net_value))
            elif net_value < 0:
                tax_by_key[key] = tax_by_key.get(key, 0.0) + abs(net_value)

        # Pass 2: allocate each key's tax across its OWN gross legs, pro rata. An
        # orphan tax line (no matching gross) is simply never emitted -- it is not a
        # phantom negative dividend.
        net_by_index = {}
        for key, legs in gross_legs.items():
            nets = self._net_dividend_legs([gross for _, gross in legs],
                                           tax_by_key.get(key, 0.0))
            for (index, _), net in zip(legs, nets):
                net_by_index[index] = net

        transfers = []
        for index, txn in enumerate(transactions):
            external_id = str(getattr(txn, "id", "") or "")
            event_date = getattr(txn, "transaction_date", None)
            if not external_id or event_date is None:
                continue
            sub_type = getattr(txn, "transaction_sub_type", None)
            net_value = float(getattr(txn, "net_value", 0) or 0)
            description = getattr(txn, "description", None)

            if sub_type == "Dividend":
                if net_value <= 0:
                    continue  # a tax leg -- already netted across its key's gross rows
                symbol = _platform_symbol_of(getattr(txn, "underlying_symbol", None) or getattr(txn, "symbol", None),
                                             getattr(txn, "instrument_type", None))
                amount = net_by_index[index]
                transfers.append(CashTransfer(
                    external_id=external_id, event_date=event_date,
                    event_type=CASH_TRANSFER_DIVIDEND, amount=amount,
                    symbol=symbol, description=description))
            elif sub_type in self._TT_DEPOSIT_SUB_TYPES and net_value > 0:
                transfers.append(CashTransfer(
                    external_id=external_id, event_date=event_date,
                    event_type=CASH_TRANSFER_DEPOSIT, amount=net_value,
                    description=description))
            elif sub_type in self._TT_WITHDRAWAL_SUB_TYPES and net_value < 0:
                # A DRIP leg is a "Withdrawal" that never left the account: it bought
                # shares with the dividend already recorded above. Emitting it would
                # double-count the cash going out.
                if "reinvest" in (description or "").lower():
                    continue
                transfers.append(CashTransfer(
                    external_id=external_id, event_date=event_date,
                    event_type=CASH_TRANSFER_WITHDRAWAL, amount=net_value,
                    description=description))

        logger.debug(f"[Account {self.id}] Retrieved {len(transfers)} cash transfers")
        return transfers

    #: One fetch of /instruments/quantity-decimal-precisions serves every symbol and
    #: changes about as often as a listing does. A CLASS attribute so a bare instance
    #: built with object.__new__ (the test idiom) still has it; only ever REBOUND on
    #: the instance, never mutated in place, so two accounts cannot share one table.
    _QUANTITY_PRECISION_TTL = 24 * 60 * 60
    _quantity_precision_cache = None   # (fetched_at, {symbol_or_None: precision})

    def _equity_quantity_precisions(self) -> Dict[Optional[str], int]:
        """The QUANTITY decimal precision per EQUITY symbol, plus the generic row.

        ``get_quantity_decimal_precisions`` is a MODULE-LEVEL coroutine, not a method,
        and returns a flat list of every published precision: one generic row per
        instrument type carrying ``symbol=None``, plus per-symbol rows that OVERRIDE
        it. A symbol with no row of its own simply is not in the list -- there is no
        server error path and no server default, because the endpoint cannot be asked
        about a single symbol.

        READS ``value``, NOT ``minimum_increment_precision``. They are different
        quantities and they DISAGREE for equities: the live generic equity row is
        ``value=5, minimum_increment_precision=0`` (probed 2026-08-21), so reading the
        latter gives ``10 ** -0 == 1.0`` -- "fractionable, but whole shares only" --
        which silently switches fractional trading off for the whole broker. The
        broker's own rejection names the right one:
        ``fractional_equity_invalid_fractional_precision: "Quantity decimal precision 6
        exceeds maximum decimal precision of 5 for SCHD"``.

        Callers must read ``precisions.get(symbol, precisions.get(None))`` and treat a
        miss on BOTH as "the broker did not say" -- never as a guessed precision.

        Returns:
            Dict[Optional[str], int]: keyed by upper-cased symbol, with ``None`` holding
            the generic equity row. ``{}`` when the fetch FAILED -- and that ``{}`` is
            NOT cached, so the next caller retries rather than inheriting an outage. A
            successful empty response is cached like any other answer.
        """
        import time
        from tastytrade.instruments import get_quantity_decimal_precisions

        now = time.time()
        cached = self._quantity_precision_cache
        if cached is not None and (now - cached[0]) < self._QUANTITY_PRECISION_TTL:
            return cached[1]

        try:
            rows = self._run_async(get_quantity_decimal_precisions(self._session))
        except Exception as e:
            logger.warning(
                f"[Account {self.id}] Quantity precision fetch failed: "
                f"{self._describe_broker_error(e, 'the quantity-precision fetch')}")
            return {}

        precisions: Dict[Optional[str], int] = {}
        for row in rows:
            if row.instrument_type != TTInstrumentType.EQUITY:
                continue
            key = row.symbol.strip().upper() if row.symbol else None
            precisions[key] = int(row.value)
        self._quantity_precision_cache = (now, precisions)
        return precisions

    def clear_quantity_precision_cache(self) -> None:
        """Drop the cached quantity-precision table so the next lookup refetches.

        The EXPLICIT companion to ``_QUANTITY_PRECISION_TTL``: every TTL cache in this
        codebase ships one (``AlpacaAccount.clear_margin_info_cache`` is the model). A
        24-hour TTL is not soon enough for a user who hits Refresh because they know
        TastyTrade just published a step for a name, and this account object lives for
        the whole process.
        """
        cached = self._quantity_precision_cache
        count = len(cached[1]) if cached else 0
        self._quantity_precision_cache = None
        logger.debug(
            f"[Account {self.id}] Cleared {count} cached equity quantity precision(s)")

    def _tradable_quantity(self, equity, quantity: float) -> Decimal:
        """The quantity TastyTrade will actually accept for this equity.

        Fractional here means a fractional ``Leg.quantity`` on an ORDINARY order --
        order.py:140 types it ``Decimal | int | None`` and it serialises as
        ``"quantity":"0.4321"``. TastyTrade needs no notional order type for fractional
        and none is emitted anywhere in this class.

        Two broker rules, both enforced by rounding DOWN. Never up: rounding up spends
        buying power the allocation plan did not budget.

          * A symbol whose ``is_fractional_quantity_eligible`` is not exactly ``True``
            is floored to whole shares. The field is ``bool | None``
            (instruments.py:262) and ``None`` means the broker did not say, which is
            not permission.
          * An eligible symbol is quantised onto the published decimal grid. A symbol
            absent from the precision table inherits the generic equity row; absent
            from BOTH, it is floored to whole shares rather than sized on a guessed
            grid -- which is exactly what ``get_symbol_margin_info`` reports for that
            case (``fractionable=None, min_trade_increment=1.0``), so the plan and the
            execution cannot diverge.

        This is submission-time ENFORCEMENT only, i.e. defence in depth. The allocation
        engine already sized off these same two facts, published through
        ``get_symbol_margin_info``, and it resolves a floor-to-zero itself -- bumping to
        one whole share when one share is within the bounded multiple of the target
        notional, and skipping the symbol with its unmet notional reported when it is
        not. This path exists for a manual order, or for a plan built while the metadata
        fetch was failing.

        NOT enforced here: the $5 ``MIN_FRACTIONAL_NOTIONAL_USD`` floor. It is a
        NOTIONAL rule and this method is handed no price, so it cannot evaluate it --
        the engine suppresses those rows instead, from the ``min_fractional_notional``
        this adapter publishes.

        Raises:
            _ZeroQuantityAfterRounding: when rounding leaves nothing to send.
        """
        symbol = (getattr(equity, "symbol", "") or "").strip().upper() or "?"
        eligibility = getattr(equity, "is_fractional_quantity_eligible", None)
        requested = Decimal(str(quantity))
        if requested <= 0:
            raise _ZeroQuantityAfterRounding(
                f"quantity {quantity} for {symbol} is not positive - nothing to submit")

        precision = None
        if eligibility is True:
            precisions = self._equity_quantity_precisions()
            precision = precisions.get(symbol, precisions.get(None))

        if precision is None:
            allowed = requested.quantize(Decimal("1"), rounding=ROUND_DOWN)
        else:
            allowed = requested.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_DOWN)

        if allowed <= 0:
            raise _ZeroQuantityAfterRounding(
                f"qty {quantity} for {symbol} floors to 0 on the broker's grid "
                f"(fractional_eligible={eligibility!r}, precision={precision}) "
                f"- nothing submitted")

        if allowed != requested:
            logger.warning(
                f"[Account {self.id}] {symbol}: requested qty {requested} is not tradable "
                f"(fractional_eligible={eligibility!r}, precision={precision}); "
                f"submitting {allowed} instead")

        # Keep a whole number whole on the wire. Decimal('100.00000') serialises as
        # "100.00000", and Decimal.normalize() would render it "1E+2" -- not a quantity
        # any broker should be shown. normalize() is only reached for a NON-integral
        # value, where it can never produce exponent notation.
        integral = allowed.to_integral_value()
        return integral if allowed == integral else allowed.normalize()

    def _record_fractional_adjustment(self, trading_order: TradingOrder, reason: str) -> None:
        """Mark a row CANCELED with WHY, so the Pending Orders UI shows it.

        The TastyTrade twin of ``AlpacaAccount._record_fractional_adjustment``, and
        deliberately the SAME NAME: same status, same comment-append, same 500-char cap.
        Kept per-broker rather than lifted onto AccountInterface because only these two
        brokers have a quantity grid -- the shared name is what makes the ~10-line
        duplicate trivially liftable the day a third one arrives.

        Alpaca's version also takes a replacement quantity; this one does not, because
        TastyTrade's only caller is the SKIP path -- a floored (but non-zero) quantity
        never reaches the database here, it is computed inside ``_build_new_order``.
        """
        fresh_order = get_instance(TradingOrder, trading_order.id)
        if not fresh_order:
            logger.error(
                f"Could not find order {trading_order.id} to record fractional "
                f"adjustment: {reason}")
            return
        fresh_order.status = OrderStatus.CANCELED
        fresh_order.comment = (
            f"{fresh_order.comment} | {reason}" if fresh_order.comment else reason)[:500]
        update_instance(fresh_order)

    def get_symbol_margin_info(self, symbols: List[str]) -> Dict[str, MarginInfo]:
        """Per-symbol margin / fractionability metadata, for buying-power sizing.

        Three SDK inputs are combined:
          * ``Account.get_margin_requirements()`` -> per-underlying
            ``initial_requirement``. Divided by the position's own notional (from
            ``get_positions``) that is the REAL initial margin rate for a HELD symbol
            -- the data behind TastyTrade's Cap Req screen.
          * ``Equity.is_fractional_quantity_eligible`` -> ``fractionable``.
          * ``get_quantity_decimal_precisions()`` -> the equity trade increment.

        A symbol with NO Equity record is OMITTED, never defaulted here -- the caller
        must know it fell back. A symbol that has an Equity record but is not held gets
        ``bp_factor = account multiplier``, which is EXACTLY the caller's own
        conservative fallback (assume no leverage), so reporting it over-commits
        nothing while still supplying real fractionability data.

        Args:
            symbols: symbols to describe; normalised here to ``.strip().upper()``.

        Returns:
            Dict[str, MarginInfo]: keyed by the normalised symbol.
        """
        from tastytrade.instruments import Equity

        wanted = [s.strip().upper() for s in (symbols or []) if s and s.strip()]
        if not wanted or not self._check_authentication():
            return {}

        is_margin = self._is_margin_account()
        multiplier = 2.0 if is_margin else 1.0

        # Asked in TastyTrade's spelling (``BRK/B``), keyed by the platform's (``BRK.B``); a symbol without a
        # TastyTrade spelling is named and omitted (the documented "you must fall back").
        tt_of = self._tt_symbols(wanted, "margin metadata")
        equities = {}
        try:
            if tt_of:
                found = self._run_async(Equity.get(self._session, list(dict.fromkeys(tt_of.values())),
                                                   page_offset=None))
                for equity in found:
                    try:
                        equities[from_tastytrade_equity_symbol(equity.symbol)] = equity
                    except UnmappableTastytradeSymbol as bad:
                        # ONE odd row of the reply is skipped and named; the rest of the batch stays described.
                        logger.error(f"[Account {self.id}] equity metadata: {bad}; that row is skipped")
        except Exception as e:
            logger.warning(
                f"[Account {self.id}] Equity metadata fetch failed: "
                f"{self._describe_broker_error(e, 'the equity metadata fetch')}")

        # ONE fetch, cached, per-symbol rows honoured, and it reads
        # QuantityDecimalPrecision.value -- see _equity_quantity_precisions for why
        # `minimum_increment_precision` is the wrong field and what reading it broke.
        precisions = self._equity_quantity_precisions()

        # get_positions() returns None when the FETCH FAILED and [] when the account is
        # genuinely flat -- the distinction this file documents at get_positions. `or []`
        # collapsed the two: with the fetch failing, a HELD symbol carrying a real
        # initial_requirement was reported bp_factor=multiplier / initial_margin_rate=None
        # / source='default', byte-identical to an UNHELD one. Conservative in direction,
        # but it silently discards the only real per-symbol margin data TastyTrade
        # publishes and leaves the caller no way to know it fell back. Report NOTHING
        # instead: an omitted symbol is this method's documented "you must fall back".
        held = self.get_positions()
        if held is None:
            logger.error(
                f"[Account {self.id}] position fetch failed; cannot derive per-symbol "
                f"margin rates, returning no margin info for {len(wanted)} symbol(s) "
                f"rather than reporting them as unheld")
            return {}

        notional = {}
        for position in held:
            if position.market_value:
                notional[position.symbol.strip().upper()] = abs(float(position.market_value))

        requirement = {}
        try:
            report = self._run_async(self._account.get_margin_requirements(self._session))
            for group in (getattr(report, "groups", None) or []):
                # `groups` is list[MarginReportEntry | EmptyDict]; the EmptyDict
                # placeholders carry no attributes, hence getattr with defaults.
                symbol = getattr(group, "underlying_symbol", None)
                initial = getattr(group, "initial_requirement", None)
                if symbol and initial is not None:
                    requirement[_platform_symbol_of(symbol.strip().upper())] = abs(float(initial))
        except Exception as e:
            logger.warning(
                f"[Account {self.id}] Margin requirement fetch failed: "
                f"{self._describe_broker_error(e, 'the margin-requirement fetch')}")

        cached_rates = self._load_margin_rate_cache()
        learned: Dict[str, float] = {}

        result = {}
        for symbol in wanted:
            equity = equities.get(symbol)
            if equity is None:
                continue
            rate = None
            source = MARGIN_SOURCE_DEFAULT
            if symbol in requirement and notional.get(symbol):
                rate = min(1.0, requirement[symbol] / notional[symbol])
                source = MARGIN_SOURCE_POSITION
                learned[symbol] = rate
            elif symbol in cached_rates:
                # MEASURED EARLIER, on a day this symbol was held or the broker
                # answered. TastyTrade publishes a per-symbol requirement only for a
                # symbol the account HOLDS, so a first-time buy is unmeasurable BY
                # DEFINITION -- and out of hours even the order preview refuses
                # ("Opening market orders not allowed when market closed"), which is
                # when a dry run needs the number most. A rate this account has seen
                # for this very symbol beats assuming one.
                rate = float(cached_rates[symbol])
                source = MARGIN_SOURCE_CACHED
            # TRI-STATE. `is_fractional_quantity_eligible` is `bool | None`
            # (instruments.py:262) and `MarginInfo.fractionable` is Optional[bool] for
            # exactly that reason: None is NOT False. Never coerce, and never report
            # False for a symbol the broker did not describe -- that invents a broker
            # fact, which is the failure mode this whole feature exists to kill.
            #
            #   False              -> False / 1.0   (a real broker "no")
            #   None               -> None  / 1.0   (the broker did not say)
            #   True + a precision -> True  / 10**-p
            #   True, no precision -> None  / 1.0   (eligible, step unpublished)
            #
            # The last line is the subtle one. The step is unknown, so
            # `_tradable_quantity` will submit WHOLE SHARES for this symbol; the plan
            # must therefore say whole shares too, or the dry run promises 2.5 shares
            # that the adapter floors to 2. Reporting True with increment None would
            # instead push the engine onto DEFAULT_FRACTIONAL_DECIMALS' made-up 1e-4
            # grid, and reporting False would claim the broker refused a symbol it
            # actually approved.
            eligibility = getattr(equity, "is_fractional_quantity_eligible", None)
            # The precision table is keyed in the BROKER's spelling (``BRK/B``), like ``_tradable_quantity`` reads it.
            precision = precisions.get(tt_of[symbol], precisions.get(None))
            if eligibility is False:
                # Whole shares BY DEFINITION -- a fact about the symbol, not a reading,
                # so it survives the precision table being unreachable.
                fractionable = False
                increment = 1.0
            elif eligibility is True and precision is not None:
                fractionable = True
                increment = float(10 ** -precision)
            else:
                if eligibility is True:
                    logger.warning(
                        f"[Account {self.id}] {symbol} is fractional-eligible but the broker "
                        f"published no quantity precision; reporting the step as whole shares "
                        f"and the eligibility as UNKNOWN (not as 'not fractionable')")
                fractionable = None
                increment = 1.0
            result[symbol] = MarginInfo(
                symbol=symbol,
                # NEUTRAL, not penalised, when nothing is known.
                #
                # This used to emit ``multiplier`` (2.0 on a margin account), which by
                # the engine's own table means "non-marginable" -- a buying-power
                # PENALTY of double the notional. Every symbol the account does not
                # already hold got it, so a first-time buy of an ordinary ETF was
                # charged twice its cost and the whole plan scaled down to fit. On the
                # live account the two measurable symbols (GRID, URA) both came back at
                # 0.5 x 2 = 1.0, so 2.0 was contradicted by every observation we had.
                #
                # 1.0 is the neutral point on every account shape -- an ordinary
                # marginable stock at Reg-T (0.5 x 2) and a cash account (1.0 x 1) both
                # land there -- and it keeps the invariant that a buy never consumes
                # MORE buying power than its notional. A genuinely non-marginable name
                # still reports whatever the broker measures once it is held or
                # prechecked; what is gone is inventing the penalty for a symbol nobody
                # has measured.
                bp_factor=(rate * multiplier) if rate is not None else 1.0,
                # TastyTrade publishes no PER-SYMBOL marginability flag, so this
                # reports whether the ACCOUNT is a margin account.
                marginable=is_margin,
                fractionable=fractionable,
                # SHARES, and TastyTrade publishes no per-symbol share minimum at
                # all -- so this stays None ("the broker did not say"). The $5
                # floor below is MONEY and belongs in its own field: parked here it
                # would read as "5 shares" and suppress every SCHD order under $170.
                min_order_size=None,
                # DOLLARS. Only a FRACTIONAL order can breach it, which is why an
                # unsplittable symbol reports None rather than a floor it can never
                # hit -- see MIN_FRACTIONAL_NOTIONAL_USD for the broker's own words.
                # `is True`, not truthiness: an UNKNOWN eligibility is sized as whole
                # shares above, so it never places a fractional order either, and
                # publishing the floor for it would refuse a legal 1-share buy of a
                # sub-$5 stock.
                min_fractional_notional=(MIN_FRACTIONAL_NOTIONAL_USD
                                         if fractionable is True else None),
                # Already resolved above: 1.0, or a real published step. This adapter
                # therefore happens never to emit None -- BY CONSTRUCTION, not by
                # contract. account_types.py keeps None legal and meaningful ("the
                # broker published no step") and Alpaca still emits it, so no caller
                # may assume otherwise.
                min_trade_increment=increment,
                initial_margin_rate=rate,
                maintenance_margin_rate=None,
                source=source,
            )
        self._store_margin_rate_cache(learned)
        return result

    #: Where the measured per-symbol initial-margin rates live between runs. An
    #: account SETTING rather than a new table: it is a handful of floats, it is
    #: per-account by construction, and it needs no migration to exist.
    MARGIN_RATE_CACHE_SETTING = "_margin_rate_cache"

    def _load_margin_rate_cache(self) -> Dict[str, float]:
        """Per-symbol initial-margin rates this account has MEASURED before.

        Read defensively: a corrupt or hand-edited value must degrade to "no cache"
        rather than take the account's sizing down with it.
        """
        try:
            raw = self.settings.get(self.MARGIN_RATE_CACHE_SETTING)
            if isinstance(raw, str):
                raw = json.loads(raw)
            if not isinstance(raw, dict):
                return {}
            out = {}
            for symbol, value in raw.items():
                try:
                    rate = float(value)
                except (TypeError, ValueError):
                    continue
                # A rate outside (0, 1] is not a margin rate. Dropping it is safer than
                # sizing on it, and it cannot be repaired from here.
                if 0.0 < rate <= 1.0:
                    out[str(symbol).strip().upper()] = rate
            return out
        except Exception as e:  # noqa: BLE001 - a cache must never break the fetch
            logger.warning(f"[Account {self.id}] margin-rate cache unreadable ({e}); "
                           f"continuing without it")
            return {}

    def _store_margin_rate_cache(self, learned: Dict[str, float]) -> None:
        """Merge newly MEASURED rates into the cache. Only writes when something changed.

        Measured rates only -- never a fallback or a cached value read back, or the
        cache would slowly fill with its own assumptions and look like evidence.
        """
        if not learned:
            return
        try:
            current = self._load_margin_rate_cache()
            merged = dict(current)
            changed = False
            for symbol, rate in learned.items():
                symbol = symbol.strip().upper()
                if abs(current.get(symbol, -1.0) - float(rate)) > 1e-6:
                    merged[symbol] = float(rate)
                    changed = True
            if not changed:
                return
            self.save_settings({self.MARGIN_RATE_CACHE_SETTING: (json.dumps(merged), "str")})
            logger.info(f"[Account {self.id}] margin-rate cache updated for "
                        f"{len(learned)} symbol(s); {len(merged)} cached in total")
        except Exception as e:  # noqa: BLE001 - never fail a fetch over a cache write
            logger.warning(f"[Account {self.id}] could not persist the margin-rate cache: {e}")

    # ------------------------------------------------------------------
    # Market hours
    # ------------------------------------------------------------------

    #: The TastyTrade equity statuses that count as "the REGULAR session is running".
    #: Pinned as the raw wire value rather than the enum so this module needs no
    #: market_sessions import at module scope; tests assert it equals
    #: MarketStatus.OPEN.value so a renamed member cannot slip through.
    #:
    #: 'Pre-market' and 'Extended' are DELIBERATELY absent (market_sessions.py:22-30) --
    #: user decision D4, regular session only. Verified live on 2026-08-21: an opening
    #: MARKET order outside the regular session comes back HTTP 422
    #: `tif_no_after_hours_opening_market_orders: "Opening market orders not allowed
    #: when market closed."`, and a FRACTIONAL order can only ever be a market order
    #: (`fractional_market_orders_only`). That rule lives nowhere in the SDK and the
    #: rejection surfaces only as an opaque Message(code, message) on
    #: PlacedOrderResponse.errors (order.py:172-183). Calling Extended "open" would let
    #: the allocation wizard submit a whole basket into a guaranteed rejection.
    #:
    #: NAME. Not ``_TT_OPEN_STATUSES`` -- that name is TAKEN, 1300 lines up, by the
    #: tuple of ORDER statuses that mean "still working" which ``_tt_statuses_for``
    #: turns into the server-side ``status[]`` filter for ``get_orders``. Defining
    #: this one under that name later in the same class body silently REPLACES it,
    #: and the replacement is a market word the order endpoint has never heard of --
    #: so every "what is still working?" query comes back empty and ``refresh_orders``
    #: sees no open orders at all. Nothing raises. ``MarketStatus`` and
    #: ``order.OrderStatus`` are two unrelated TastyTrade enums that both spell
    #: liveness as "open"; keep the two constants' names apart.
    _TT_OPEN_SESSION_STATUSES = frozenset({"Open"})

    def _now_eastern(self) -> datetime:
        """Current time in the New York timezone, tz-aware.

        A METHOD, not an inline call, so it can be frozen or inspected. Note that
        ``_get_market_hours_impl`` does NOT read it as its clock -- it uses the ``now``
        the interface injects, which is the canonical clock-freeze seam. What this
        supplies there is the TIMEZONE for normalising a naive broker datetime.
        """
        from tastytrade.utils import now_in_new_york
        return now_in_new_york()

    def _fallback_market_hours(self, now: datetime, reason: str) -> MarketHours:
        """The shared offline answer, tagged with WHY we are on it.

        Delegates to ``super()._get_market_hours_impl(now)`` -- the IMPL hook, never the
        public template method that wraps it. The template is what calls
        ``_get_market_hours_impl``, i.e. this class's override, so reaching it from in
        here is infinite recursion; and because the template catches Exception, and
        RecursionError is one, the several-hundred re-entries collapse silently into a
        permanent "unavailable" that blocks the wizard forever without crashing.

        ``source`` is deliberately NOT forced to MARKET_HOURS_SOURCE_FALLBACK. When the
        offline NYSE calendar is dead too, super returns
        MARKET_HOURS_SOURCE_UNAVAILABLE and that honest "we could not determine it" must
        survive to the UI, which then says "unknown" rather than "closed" (the submit
        gate still fails closed because ``is_open`` is False). Only ``detail`` is
        overwritten.

        Nothing is cached here. ReadOnlyAccountInterface owns the one cache, expires it
        at the session boundary and never caches an UNAVAILABLE answer; a second cache
        in an adapter could disagree with the banner the user is reading.
        """
        return replace(super()._get_market_hours_impl(now), detail=reason)

    def _get_market_hours_impl(self, now: datetime) -> MarketHours:
        """Whether the REGULAR equity session is running, per TastyTrade itself.

        THE OVERRIDE POINT, and the only one. The two public market-hours methods on
        ReadOnlyAccountInterface are concrete, cached and effectively final, and are NOT
        overridden here; the interface also wraps this method in try/except so it can
        never raise out of a page render. Caching, session-boundary expiry and the
        explicit cache-clear companion are all provided there.

        ``now`` is injected and tz-aware, and this method MUST use it rather than
        reading a clock of its own.

        REGULAR SESSION ONLY -- see ``_TT_OPEN_SESSION_STATUSES``. ``close_at_ext`` (the
        extended-hours close) is read off the wire and discarded: reporting it as
        ``next_close`` would tell the wizard it has four more hours to submit market
        orders that the broker will reject. ``status`` carries TastyTrade's own raw word
        ("Open" / "Closed" / "Pre-market" / "Extended") so the banner can explain a
        block; nothing ever branches on it.

        ``next_open`` / ``next_close`` come straight off ``MarketSession`` and
        ``MarketSession.next_session`` (market_sessions.py:44-57). There is no offline
        calendar in this file: ``ba2_common.core.market_calendar`` is the only NYSE
        session-time source in the codebase, and no adapter hardcodes the session times.
        ``next_session`` is Optional, so both may legitimately be None -- which means
        "unknown", never "now" and never a synthesised guess.

        Returns:
            MarketHours: ``source`` is ``MARKET_HOURS_SOURCE_BROKER`` when TastyTrade
            answered. When it did not, this returns ``_fallback_market_hours(...)``,
            whose source is whatever the shared offline calendar could manage --
            FALLBACK if it answered, UNAVAILABLE if it could not -- with ``detail``
            saying why.
        """
        if not self._check_authentication():
            return self._fallback_market_hours(now, "TastyTrade account is not authenticated")

        from tastytrade.market_sessions import ExchangeType, get_market_sessions

        try:
            sessions = self._run_async(
                get_market_sessions(self._session, [ExchangeType.NYSE]))
        except Exception as e:
            described = self._describe_broker_error(e, "the market-session fetch")
            logger.error(
                f"[Account {self.id}] TastyTrade market-session fetch failed: {described}",
                exc_info=True)
            return self._fallback_market_hours(now, f"market-session fetch failed: {described}")

        # ExchangeType.NYSE serialises as the instrument collection "Equity". There is
        # no ExchangeType.EQUITY -- verified against the SDK enum on 2026-08-21.
        wanted = ExchangeType.NYSE.value
        session = next((s for s in (sessions or [])
                        if s.instrument_collection == wanted), None)
        if session is None:
            logger.error(
                f"[Account {self.id}] TastyTrade returned no '{wanted}' market session "
                f"(got {[getattr(s, 'instrument_collection', '?') for s in (sessions or [])]}); "
                f"falling back to the shared offline NYSE calendar")
            return self._fallback_market_hours(now, f"broker returned no '{wanted}' session")

        def _aware(value: Optional[datetime]) -> Optional[datetime]:
            """The tz-awareness boundary.

            TastyTrade publishes ISO timestamps WITH an offset, so this is normally a
            passthrough. A naive one is read as NEW YORK -- the timezone
            ``_now_eastern()`` already speaks, derived from
            tastytrade.utils.now_in_new_york -- and never as UTC or as this machine's
            local time. MarketHours.__post_init__ raises ValueError on any naive
            datetime, so an unnormalised value would collapse a perfectly good broker
            answer into UNAVAILABLE.
            """
            if value is None or value.tzinfo is not None:
                return value
            return value.replace(tzinfo=self._now_eastern().tzinfo)

        current_open = _aware(session.open_at)
        current_close = _aware(session.close_at)
        snapshot = session.next_session
        snapshot_open = _aware(getattr(snapshot, "open_at", None))
        snapshot_close = _aware(getattr(snapshot, "close_at", None))

        # next_open / next_close are STRICTLY FUTURE. The CURRENT session's own bounds
        # are used while they are still ahead of `now` -- at 08:00 today's open has not
        # happened yet -- and once they are behind, the next-session snapshot is the
        # only future answer TastyTrade publishes. Both stay None when it publishes
        # neither: None means unknown, never "now".
        next_open = None
        for candidate in (current_open, snapshot_open):
            if candidate is not None and candidate > now:
                next_open = candidate
                break
        next_close = None
        for candidate in (current_close, snapshot_close):
            if candidate is not None and candidate > now:
                next_close = candidate
                break

        status = getattr(session.status, "value", None) or str(session.status)
        is_open = status in self._TT_OPEN_SESSION_STATUSES

        # OPEN -> the bounds describe the CURRENT session; CLOSED -> the NEXT one, where
        # open_at == next_open and close_at == next_close.
        if is_open:
            open_at, close_at = current_open, current_close
        else:
            open_at, close_at = next_open, next_close

        detail = f"TastyTrade equity session status {status!r}"
        if not is_open:
            detail += (" - regular session only; pre-market and extended hours do not "
                       "count as open because TastyTrade rejects an equity market order "
                       "outside the regular session")
        return MarketHours(
            is_open=is_open,
            open_at=open_at,
            close_at=close_at,
            next_open=next_open,
            next_close=next_close,
            source=MARKET_HOURS_SOURCE_BROKER,
            status=status,
            detail=detail,
            as_of=now,
        )

    def _balance_history_impl(self, start_date, end_date, strict: bool):
        # TastyTrade requires start_date to return daily snapshots;
        # without it, only a few snapshots are returned.
        if start_date:
            sd = start_date.date() if isinstance(start_date, datetime) else start_date
        else:
            sd = date.today() - timedelta(days=365)

        params = {"start_date": sd}
        if end_date:
            params["end_date"] = end_date.date() if isinstance(end_date, datetime) else end_date

        snapshots = self._run_async(self._account.get_balance_snapshots(
            self._session,
            page_offset=None,  # Get all pages
            **params
        ))

        result = []
        for snap in snapshots:
            # In the SDK both are REQUIRED Decimal fields (AccountBalanceSnapshot): a margin or an empty account reports
            # Decimal('0'), never None, so None means a malformed snapshot -- refused, not skipped.
            if strict and (snap.cash_balance is None or snap.net_liquidating_value is None):
                raise ValueError(f"balance snapshot {getattr(snap, 'snapshot_date', None)} has no cash / NLV")
            cash = float(snap.cash_balance) if snap.cash_balance else 0.0
            nlv = float(snap.net_liquidating_value) if snap.net_liquidating_value else 0.0
            equity = nlv - cash

            result.append({
                'date': snap.snapshot_date if hasattr(snap, 'snapshot_date') else None,
                'net_liquidating_value': nlv,
                'cash_balance': cash,
                'equity_value': equity,
            })

        logger.debug(f"[Account {self.id}] Retrieved {len(result)} balance history snapshots")
        return result

    def get_balance_history_strict(self, start_date=None, end_date=None) -> List[Dict]:
        """``get_balance_history`` that RAISES when the broker cannot be read and refuses a snapshot with no cash / NLV
        (the lenient one reads it as 0)."""
        self._require_session()
        return self._balance_history_impl(start_date, end_date, True)

    def get_balance_history(self, start_date=None, end_date=None) -> List[Dict]:
        if not self._check_authentication():
            return []
        try:
            return self._balance_history_impl(start_date, end_date, False)
        except Exception as e:
            logger.error(f"[Account {self.id}] Error fetching balance history: "
                f"{self._describe_broker_error(e, 'the balance-history fetch')}", exc_info=True)
            return []

    async def _transactions_page(self, params: Dict) -> Tuple[List, Any]:
        """ONE page of ``/accounts/<n>/transactions`` through the session's OWN authenticated client and base URL --
        what the SDK's ``Session._paginate`` does (``tastytrade/session.py:403``), minus the model parsing and minus
        throwing the server's ``pagination`` block away. Returns the RAW items."""
        from tastytrade.utils import validate_response
        await self._session.refresh()
        response = await self._session._client.get(f"/accounts/{self._account.account_number}/transactions",
                                                   params=params)
        validate_response(response)
        body = response.json()
        return body["data"]["items"], body.get("pagination")

    def _masked(self, text: str) -> str:
        number = _text(getattr(self._account, "account_number", None))
        return text.replace(number, "***") if number else text

    def read_share_movements(self, start_date: date, *, stop: Optional[threading.Event] = None,
                             per_page: int = SHARE_HISTORY_PER_PAGE,
                             max_pages: int = SHARE_HISTORY_MAX_PAGES) -> Dict:
        """Every share movement / refusal row (``classify_transaction``) the server holds from ``start_date`` on,
        oldest first, with COMPLETENESS PROVEN by the server's own ``pagination`` block (keys ``page-offset``,
        ``total-pages``, ``total-items``, ``current-item-count``): every page reports the page-offset asked for and
        its own item count, total-pages / total-items never change during the read, the last page read is the one
        where page-offset + 1 >= total-pages, and the rows read equal total-items (an empty history only when
        total-items is 0). A repeated or missing transaction id, or rows not in time order, also mean an incomplete
        read. Raises ``ShareHistoryIncomplete`` (``ShareHistoryPageCap`` past ``max_pages``), ``ShareHistoryStopped``
        when ``stop`` is set before a page, ``ShareHistoryReadFailed`` for a failed request (its message masked).

        Requests are SEQUENTIAL (one page at a time, on the account's own event loop, which the trading code shares)
        and each is bounded by ``SHARE_HISTORY_PAGE_TIMEOUT_S``: after a stop at most the one page already sent can
        still complete. A SEPARATE read on purpose: ``get_filled_trades`` keeps its own behaviour for its callers.

        Returns ``{"rows": [...], "pages": n, "total_items": n, "requested_from": start_date}``."""
        self._require_session()
        rows: List[Dict] = []
        seen: set = set()
        last_time = None
        totals = None
        read = 0
        page = 0
        while True:
            if stop is not None and stop.is_set():
                raise ShareHistoryStopped(f"[Account {self.id}] the share-movement read was stopped after {page} "
                                          f"pages")
            if page >= max_pages:
                raise ShareHistoryPageCap(f"[Account {self.id}] the transaction history did not end within "
                                          f"{max_pages} pages")
            params = {"per-page": per_page, "page-offset": page, "sort": "Asc", "start-date": start_date.isoformat()}
            try:
                items, pagination = self._run_async(self._transactions_page(params),
                                                    timeout=SHARE_HISTORY_PAGE_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001 -- re-raised without the account number
                failure = ShareHistoryReadFailed(self._masked(f"page {page}: {type(e).__name__}: {e}"))
                if isinstance(e, TimeoutError):
                    failure.heatmap_kind = "page_timeout"
                raise failure from None
            if not isinstance(pagination, dict) or not isinstance(items, list):
                raise ShareHistoryIncomplete(f"[Account {self.id}] page {page} came without a pagination block")
            got = tuple(pagination.get(k) for k in ("page-offset", "total-pages", "total-items"))
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in got):
                raise ShareHistoryIncomplete(f"[Account {self.id}] page {page}: unusable pagination block {got}")
            offset, total_pages, total_items = got
            count = pagination.get("current-item-count")
            if offset != page or (count is not None and count != len(items)):
                raise ShareHistoryIncomplete(f"[Account {self.id}] asked for page {page}, the server answered page "
                                             f"{offset} with {count} of {len(items)} items")
            if totals is None:
                totals = (total_pages, total_items)
            elif totals != (total_pages, total_items):
                raise ShareHistoryIncomplete(f"[Account {self.id}] the history changed while it was read")
            for raw in items:
                rid = raw.get("id") if isinstance(raw, dict) else None
                if not isinstance(rid, int) or isinstance(rid, bool) or rid in seen:
                    raise ShareHistoryIncomplete(f"[Account {self.id}] a transaction id is missing or repeated")
                seen.add(rid)
                when = _instant(raw.get("executed-at"))
                if when is not None:
                    if last_time is not None and when < last_time:
                        raise ShareHistoryIncomplete(f"[Account {self.id}] the rows are not in time order")
                    last_time = when
                moved = classify_transaction(raw)
                if moved is not None:
                    rows.append(moved)
            read += len(items)
            if page + 1 >= total_pages:
                break
            page += 1
        if read != totals[1]:
            raise ShareHistoryIncomplete(f"[Account {self.id}] read {read} rows, the server holds {totals[1]}")
        return {"rows": rows, "pages": page + 1, "total_items": totals[1], "requested_from": start_date}

    def _filled_trades_impl(self, symbol, start_date, end_date):
        params = {
            "types": ["Trade"],
            "sort": "Asc",
            # page_offset=None -> all pages; the default of 0 caps history at 250 rows.
            "page_offset": None,
        }
        if symbol:
            # TastyTrade's spelling (``BRK/B``); raises for a symbol it has none for.
            params["symbol"] = to_tastytrade_equity_symbol(symbol)
        if start_date:
            params["start_date"] = start_date.date() if isinstance(start_date, datetime) else start_date
        if end_date:
            params["end_date"] = end_date.date() if isinstance(end_date, datetime) else end_date

        transactions = self._run_async(self._account.get_history(self._session, **params))

        trades = []
        for txn in transactions:
            txn_symbol = _platform_symbol_of(getattr(txn, 'underlying_symbol', None) or getattr(txn, 'symbol', None),
                                             getattr(txn, 'instrument_type', None))
            txn_qty = float(getattr(txn, 'quantity', 0) or 0)
            if txn_qty <= 0:
                continue

            txn_date = getattr(txn, 'transaction_date', None) or getattr(txn, 'executed_at', None)
            txn_price = float(getattr(txn, 'price', 0) or 0)

            # Determine side from action field
            action = str(getattr(txn, 'action', '') or '').lower()
            if 'buy' in action:
                side = 'BUY'
            elif 'sell' in action:
                side = 'SELL'
            else:
                continue

            trades.append({
                'symbol': txn_symbol,
                'qty': txn_qty,
                'side': side,
                'date': txn_date,
                'price': txn_price,
            })

        logger.debug(f"[Account {self.id}] Retrieved {len(trades)} filled trades")
        return trades

    def get_filled_trades_strict(self, symbol=None, start_date=None, end_date=None) -> List[Dict]:
        """``get_filled_trades`` that RAISES instead of answering ``[]`` when the broker cannot be read."""
        self._require_session()
        return self._filled_trades_impl(symbol, start_date, end_date)

    def get_filled_trades(self, symbol=None, start_date=None, end_date=None) -> List[Dict]:
        """Get filled trade history from TastyTrade transaction history."""
        if not self._check_authentication():
            return []

        try:
            return self._filled_trades_impl(symbol, start_date, end_date)
        except Exception as e:
            logger.error(f"[Account {self.id}] Error fetching filled trades: "
                f"{self._describe_broker_error(e, 'the filled-trade fetch')}", exc_info=True)
            return []
