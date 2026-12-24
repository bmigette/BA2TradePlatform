import math
import threading
from abc import abstractmethod
from typing import Any, Dict, Optional, List
from datetime import datetime, timezone
from ba2_common.logger import logger
from ba2_common.core.models import TradingOrder, Transaction, ExpertRecommendation, ExpertInstance
from ba2_common.core.types import (
    AssetClass, OrderOpenType, OrderDirection, OrderType, OrderStatus, TransactionStatus,
    BrokerOrderErrorReason,
)
from ba2_common.core.account_types import OrderImpact
from ba2_common.core.interfaces.ReadOnlyAccountInterface import (
    WORKING_ORDER_STATUSES, ReadOnlyAccountInterface)
from ba2_common.core.db import add_instance, get_db, get_instance, update_instance, InstanceNotFound
from ba2_common.core.failure_modes import absorb_if_benign
from ba2_common.core.washtrade import stamp_complex_submit

#: Marker carried by every refusal to sell shares that are acting as COVER for an open
#: short call — the EXIT half of OPT-L1, produced by exactly one function,
#: ``AccountInterface.cover_refusal_for_equity_sale`` below, which both equity exit seams
#: (``submit_close_order_for_transaction`` and
#: ``TransactionHelper.adjust_quantity_with_tpsl``) consult.
#:
#: DELIBERATELY NOT ``OptionsAccountInterface.COVER_REFUSAL``, whose own docstring scopes
#: it to the SUBMISSION boundary and whose remedy is the opposite of this one. That refusal
#: says "this short call has no cover — buy shares, or write fewer contracts". This one says
#: "these shares ARE the cover — sell fewer of them, or close the short call that holds
#: them". Giving the two one marker would send an operator to buy the very shares a run has
#: just been stopped from selling.
#:
#: It lives here rather than beside the other option markers because the question it
#: answers — "may this EQUITY order go out?" — is this file's, not the options mixin's.
PLEDGED_COVER_REFUSAL = "PLEDGED COVER"


#: LIVE seam: ``(claim, release)`` of the one submitter that sends staged (WAITING_TRIGGER) orders. ``claim(order_id)``
#: waits for a submission of that order already under way and answers whether the caller now holds it. Set by the app
#: (``core.seam_wiring``: ``TradeManager.claim_staged_for_withdrawal``); (None, None) everywhere else, a backtest
#: included, where nothing sends staged orders from another thread.
_STAGED_ORDER_CLAIM: tuple = (None, None)


def set_staged_order_claim(claim, release) -> tuple:
    """Install the live claim functions (None, None to remove them); returns the previous pair."""
    global _STAGED_ORDER_CLAIM
    previous, _STAGED_ORDER_CLAIM = _STAGED_ORDER_CLAIM, (claim, release)
    return previous


class AccountInterface(ReadOnlyAccountInterface):
    """
    Abstract base class for trading account interfaces.

    Extends ReadOnlyAccountInterface with trading capabilities: order submission,
    cancellation, modification, and TP/SL management.

    Subclasses must implement all abstract methods to support order management,
    position tracking, and broker synchronization. All trading account plugins
    should inherit from this class.

    For read-only broker integrations, inherit from ReadOnlyAccountInterface instead.
    """

    # Trading accounts support trading operations
    supports_trading = True

    #: Whether this broker can attach a protective TP/SL leg to a position at all,
    #: i.e. whether ``adjust_tp`` / ``adjust_sl`` / ``adjust_tp_sl`` really work.
    #:
    #: Set it False on a broker whose adjust_* methods raise NotImplementedError.
    #: ``submit_order`` then REFUSES a request that carries a tp_price/sl_price
    #: instead of opening the position and merely logging that the stop could not be
    #: placed -- which is what it used to do, handing the caller a live, UNPROTECTED
    #: position as the success value. Once the entry is filled there is no honest
    #: answer left (returning the order claims protection that does not exist;
    #: returning None strands a real broker position the caller thinks never opened),
    #: so the only safe place to fail is BEFORE the broker call.
    supports_protective_legs = True

    #: True on a broker whose spendable-room figure (``get_account_snapshot().buying_power``) MUST exist
    #: for an expert to size an order. The shared expert clamp
    #: (``MarketExpertInterface._get_actual_available_balance``) normally falls back, when that figure is
    #: missing, to the account's ``cash`` and then to ``get_balance()`` (net liquidation): fine where those
    #: are the same order of magnitude as the buying power, an over-sizing on a margin account whose
    #: ``AvailableFunds`` is far below net liquidation. When this is True a missing / non-finite
    #: buying power REFUSES sizing loudly instead. Default False: Alpaca, TastyTrade and every fake keep
    #: the existing fallback chain byte for byte.
    buying_power_is_mandatory = False

    #: One RLock per ACCOUNT ID, serialising ``submit_order`` from validation through the
    #: broker call. The account-wide exposure ceiling is a read-decide-act sequence against
    #: shared broker state: two threads that read the same pre-trade snapshot both see the
    #: same headroom and both pass, so a $12,000 ceiling admits two $10,000 entries. The
    #: lock makes the second thread read the state the first one created.
    #:
    #: THE ONE PIECE OF THIS FEATURE THAT IS REACHABLE WITH MARGIN OFF. Everything else
    #: (the headroom read, the expert clamp, the exposure gate) returns before touching the
    #: broker when ``margin_enabled`` is False; the lock is taken unconditionally because it
    #: also covers the pre-existing read-decide-act sequences in this method (the wash-trade
    #: gate, transaction auto-creation). That is safe for backtests: a lock changes the
    #: ORDER of work, never its result, and each trial has its own in-memory store.
    #:
    #: Class-level, keyed by id, and reached through ``_submit_lock()`` rather than an
    #: ``__init__`` attribute: the account interfaces are subclassed widely and instantiated
    #: bare (``object.__new__``) in tests, so an ``__init__`` every subclass must call is a
    #: fragility this does not warrant -- the same reasoning as ``_non_marginable_warned``
    #: in ReadOnlyAccountInterface. Keyed by id and not by instance so two live objects for
    #: the same broker account (the instance cache can be dropped and rebuilt by /api/reload)
    #: still share one lock.
    #:
    #: The key is the BARE account id, not (class, id): a backtest account 1 and a live
    #: account 1 in the same process would share a lock they need not share. Harmless --
    #: the cost is serialisation, never a wrong answer -- and the alternative keys a
    #: process-wide dict on something a subclass could get wrong.
    #:
    #: RLock, not Lock: ``_submit_order_impl`` re-enters ``submit_order`` on the SAME thread
    #: to place protective legs, and a plain Lock would deadlock the entry that owns it.
    #:
    #: Parallel GA trials run as THREADS in one process (trade_store's flag and store are
    #: thread-local for exactly that reason) and seed the same backtest account id, so they
    #: share one lock. That costs them nothing measurable: a backtest submission is pure
    #: Python against an in-memory store, which the GIL already serialises, and no trial's
    #: RESULT can change -- each has its own store, and the lock only orders the work.
    #: It cannot deadlock across accounts either: submit_order never submits on another one.
    _submit_locks: Dict[int, "threading.RLock"] = {}
    _submit_locks_guard = threading.Lock()

    def _submit_lock(self) -> "threading.RLock":
        """This account id's submit lock, created on first use."""
        with AccountInterface._submit_locks_guard:
            lock = AccountInterface._submit_locks.get(self.id)
            if lock is None:
                lock = threading.RLock()
                AccountInterface._submit_locks[self.id] = lock
            return lock

    @abstractmethod
    def _submit_order_impl(self, trading_order, tp_price: Optional[float] = None, sl_price: Optional[float] = None, is_closing_order: bool = False, use_complex_order: bool = False) -> Any:
        """
        Internal implementation of order submission. This method should be implemented by child classes.
        The public submit_order method will call this after validation.

        Args:
            trading_order: A validated TradingOrder object containing all order details.
            tp_price: Optional take profit price for bracket orders (broker-specific support).
            sl_price: Optional stop loss price for bracket orders (broker-specific support).
            is_closing_order: If True, this order closes an existing position (skip the opposite-position entry check).
            use_complex_order: If True, submit as a native complex order (bracket/OTO) with the
                given tp_price/sl_price as attached legs, instead of a plain order plus separate
                protective legs. Set by ``submit_order`` when an opposing order is working at the
                broker, because complex orders are exempt from the wash-trade check. Brokers that
                do not support complex orders may ignore it; at least one of tp_price/sl_price is
                guaranteed non-None when it is True.

        Returns:
            Any: The created order object if successful. Returns None or raises an exception if failed.
        """
        pass

    def preview_order_impact(self, trading_order: TradingOrder,
                             is_closing_order: bool = False) -> Optional[OrderImpact]:
        """Broker-side dry-run of ONE order: what it would cost in buying power.

        CONCRETE, returns ``None`` by default. ``None`` means "this broker has no
        precheck", NOT "the order is free" -- a caller that treats ``None`` as a
        zero impact will over-commit. Alpaca has no order-preview endpoint and
        keeps the base ``None``, so it relies on ``get_symbol_margin_info()``.
        TastyTrade implements it with
        ``Account.place_order(session, order, dry_run=True)``.

        MUST NOT send a live order.
        ``tastytrade.account.Account.place_order``'s ``dry_run`` parameter
        DEFAULTS TO ``True`` (site-packages/tastytrade/account.py:877-879) --
        pass it explicitly here anyway, and never rely on that default at a real
        submission call site.

        Args:
            trading_order: a candidate TradingOrder (saved or unsaved) describing
                the order. This method must NOT mutate or persist it, and must
                not set ``broker_order_id``.
            is_closing_order: True when the order would CLOSE an existing position.
                It must be forwarded exactly as ``submit_order`` forwards it to
                ``_submit_order_impl``, because on brokers that encode open/close in
                the order itself (TastyTrade's SELL_TO_CLOSE vs SELL_TO_OPEN) the two
                price completely differently: a close FREES buying power, while a
                short open CONSUMES margin and needs short approval. Dropping it made
                every closing preview come back rejected on a cash account, so the
                allocation engine skipped legitimate sells -- while this docstring
                claimed the preview prices exactly what would be sent.

        Returns:
            Optional[OrderImpact]: ``None`` when the broker does not support
            prechecks OR when the preview call itself failed -- log the failure
            (``logger.error(..., exc_info=True)`` inside the except block); do not
            fabricate a zero impact.
        """
        return None

    def _classify_order_error(self, exc: Exception) -> BrokerOrderErrorReason:
        """Map this broker's NATIVE submission error onto the shared, broker-agnostic
        ``BrokerOrderErrorReason`` taxonomy. Default: UNKNOWN (the broker's raw message is
        still preserved verbatim in the order comment). Override in a broker subclass to
        recognize its own error codes/messages — a single numeric/string code is often
        AMBIGUOUS on its own (e.g. Alpaca's 42210000 covers both "stop price must be less
        than current price" and "invalid underlying symbols"), so classification must
        inspect the full error, not just a code.
        """
        return BrokerOrderErrorReason.UNKNOWN

    # Stop-type orders where a STOP_THROUGH_MARKET rejection can be safely resubmitted as an
    # equivalent MARKET order (same side/qty) — the stop had already been breached by the time
    # the broker processed it, so a market order fulfills the same intent immediately.
    _STOP_ORDER_TYPES = {
        OrderType.BUY_STOP, OrderType.SELL_STOP,
        OrderType.BUY_STOP_LIMIT, OrderType.SELL_STOP_LIMIT,
    }

    def _handle_order_submit_error(self, trading_order: TradingOrder, exc: Exception) -> Optional[TradingOrder]:
        """Broker-agnostic order-submission failure handling: classify the error via
        ``_classify_order_error``, retry ONCE as a MARKET order when a stop was already
        breached (STOP_THROUGH_MARKET), and otherwise mark the order ERROR with the typed
        reason + broker message recorded in ``comment`` (so it's visible in the Pending
        Orders UI, not just the log).

        Every ``_submit_order_impl`` should call this from its except block instead of each
        broker duplicating this bookkeeping — that's what makes the stop-breach retry and the
        comment reason work identically for Alpaca, IBKR, or any future broker.

        Returns the resubmitted order on a successful retry, else None (matching
        ``_submit_order_impl``'s existing "None on failure" contract).
        """
        reason = self._classify_order_error(exc)
        fresh_order = get_instance(TradingOrder, trading_order.id)
        if not fresh_order:
            logger.error(f"Could not find order {trading_order.id} to record submit error")
            return None

        error_msg = f"[{reason.value}] {str(exc)[:180]}"

        to_market = reason == BrokerOrderErrorReason.STOP_THROUGH_MARKET and fresh_order.order_type in self._STOP_ORDER_TYPES
        if to_market and fresh_order.transaction_id:
            from ba2_common.core.stock_splits import market_exit_barred
            if market_exit_barred(get_instance(Transaction, fresh_order.transaction_id), datetime.now(timezone.utc)):
                logger.error(f"Order {fresh_order.id} ({fresh_order.symbol}): the broker calls its stop through the market before the "
                             f"first session after a stock split. NOT sent as a market order; the stop is tried again")
                to_market = False
        if to_market:
            logger.warning(
                f"Order {fresh_order.id} ({fresh_order.symbol}) stop already through market; "
                f"resubmitting as MARKET order"
            )
            fresh_order.order_type = OrderType.MARKET
            fresh_order.stop_price = None
            fresh_order.limit_price = None
            note = f"{error_msg} — auto-converted to MARKET (stop already breached)"
            fresh_order.comment = f"{fresh_order.comment} | {note}" if fresh_order.comment else note
            fresh_order.comment = fresh_order.comment[:500]
            update_instance(fresh_order)
            try:
                # The converted order is a reducing/closing action for the stop's own
                # position, not a new entry — exempt it from position-size validation.
                return self._submit_order_impl(fresh_order, is_closing_order=True)
            except Exception as retry_exc:  # noqa: BLE001 — fall through to ERROR below
                logger.error(
                    f"Market-order retry failed for order {fresh_order.id}: {retry_exc}", exc_info=True
                )
                error_msg = f"{error_msg} | market retry also failed: {str(retry_exc)[:150]}"
                fresh_order = get_instance(TradingOrder, trading_order.id) or fresh_order

        fresh_order.status = OrderStatus.ERROR
        fresh_order.comment = (
            f"{fresh_order.comment} | {error_msg}" if fresh_order.comment else error_msg
        )[:500]
        update_instance(fresh_order)
        logger.info(f"Marked order {fresh_order.id} as ERROR in database ({reason.value})")
        return None

    def _generate_tracking_comment(self, trading_order: TradingOrder) -> str:
        """
        Preserve the original comment without modification.
        No longer needs to generate unique tracking prefixes since we use order ID as client_order_id.
        
        Args:
            trading_order: The TradingOrder object
            
        Returns:
            str: The original comment as-is (no length limit, no epoch prepending)
        """
        # Simply return the original comment, or empty string if None
        return trading_order.comment or ""

    def submit_order(self, trading_order: TradingOrder, tp_price: Optional[float] = None, sl_price: Optional[float] = None, is_closing_order: bool = False) -> Any:
        """
        Submit a new order to the account with validation and transaction handling.

        For market orders without transaction_id: automatically creates a new Transaction
        For all other order types: requires existing transaction_id or raises exception

        Args:
            trading_order: A TradingOrder object containing all order details.
            tp_price: Optional take profit price. If provided, TP order will be set after successful submission.
            sl_price: Optional stop loss price. If provided, SL order will be set after successful submission.
            is_closing_order: If True, skip position size validation (for closing existing positions).

        Returns:
            Any: The created order object if successful. Returns None or raises an exception if failed.

        Raises:
            ValueError: when a tp_price/sl_price is requested from a broker that cannot
                place protective legs (``supports_protective_legs`` is False). NOTHING is
                submitted in that case -- see the guard below.
        """
        # PROTECTIVE-LEG CAPABILITY GATE -- runs before ANY database write or broker call.
        #
        # The TP/SL block further down submits the entry FIRST and only then calls
        # adjust_tp/adjust_sl, catching NotImplementedError with a mere logger.warning.
        # The entry order is still returned as the success value, so all four sl_price=
        # call sites (TradeManager x2, FactorRanker.portfolio, SmartRiskManagerToolkit)
        # book a filled position and believe it is protected. That is a NAKED POSITION
        # REPORTED AS SUCCESS, and no caller can tell it apart from a protected one.
        #
        # There is no honest recovery after the fill, so the request is refused before
        # anything is opened: either the stop exists, or nothing was opened.
        if (tp_price is not None or sl_price is not None) and not self.supports_protective_legs:
            raise ValueError(
                f"Broker {self.__class__.__name__} cannot place protective TP/SL legs "
                f"(supports_protective_legs=False), so the requested protection for "
                f"{trading_order.symbol} (tp={tp_price}, sl={sl_price}) cannot be honoured. "
                f"Refusing to submit the entry: opening an unprotected position and "
                f"reporting it as success is not an acceptable outcome."
            )

        # A STOCK SPLIT NOBODY HAS SETTLED: an order sized on the old share count is not sent (live only: the hook is None in a
        # backtest). Here because every equity order of every expert, rule and sweep passes this line, before any write.
        from ba2_common.core.stock_splits import order_refusal
        refused = order_refusal(self.id, trading_order)
        if refused:
            logger.error(f"Order NOT sent: {trading_order.side.value} {trading_order.quantity:g} {trading_order.symbol} "
                         f"(order {trading_order.id}, transaction {trading_order.transaction_id}): {refused}")
            if trading_order.id is not None:
                row = get_instance(TradingOrder, trading_order.id)
                row.status = OrderStatus.ERROR
                row.comment = f"{row.comment or ''} | not sent: {refused}"[:500]
                update_instance(row)
            return None

        # ONE ORDER AT A TIME PER ACCOUNT, from the risk checks through the broker call.
        #
        # The account-wide exposure ceiling (_validate_account_exposure) is a
        # read-decide-act sequence over shared broker state: without this lock two threads
        # read the SAME pre-trade snapshot, both find room for their order, and a $12,000
        # headroom admits two $10,000 entries. TradeManager, the JobManager workers and the
        # Smart RM toolkit all submit concurrently, so that is the ordinary case, not a race
        # to be reasoned away. Holding it across _submit_order_impl (and not merely across
        # validation) is the point: the second thread must read the state the first one
        # created at the broker, which only exists once the order has been sent.
        #
        # The span ENDS at _submit_order_impl. What follows -- attaching TP/SL legs and
        # recalculating the transaction quantity -- re-enters submit_order for the legs and
        # is bookkeeping about an order the broker has already accepted, so it does not need
        # the entry's exclusivity. (It would be correct inside the lock too: the lock is
        # re-entrant. It is left outside so a slow leg submission cannot stall every other
        # entry on the account.)
        with self._submit_lock():
            # Margin submissions may wait behind another worker holding a detached
            # copy of this same order. Read broker acceptance inside the lock, before
            # charging the existing reservation or letting the stale copy send again.
            if self._margin_enabled() and trading_order.id is not None:
                from ba2_common.core.trade_store import get_or_none
                persisted = get_or_none(TradingOrder, trading_order.id)
                if persisted is not None and persisted.broker_order_id:
                    if persisted.account_id != self.id or trading_order.account_id != self.id:
                        raise ValueError("Order account_id does not match this account")
                    logger.info(
                        f"Order {persisted.id} already accepted as {persisted.broker_order_id}; "
                        f"returning persisted order without resubmission")
                    return persisted
            # Validate the trading order before submission
            validation_result = self._validate_trading_order(trading_order, is_closing_order=is_closing_order)
            if not validation_result['is_valid']:
                error_msg = f"Order validation failed: {', '.join(validation_result['errors'])}"
                logger.error(f"Order validation failed for order: {error_msg}")
                raise ValueError(error_msg)
        
            # Track if this order is being added to an existing transaction (for quantity recalculation)
            was_existing_transaction = (hasattr(trading_order, 'transaction_id') and 
                                        trading_order.transaction_id is not None)
        
            # Handle transaction requirements based on order type
            # A CLOSING order with nothing to attach to skips this entirely. It never opens a
            # position, so there is no transaction to create and none to validate -- and the
            # auto-creation below would otherwise record a reducing SELL as OPENING A SHORT.
            #
            # DECIDED HERE rather than inside _handle_transaction_requirements, which subclasses
            # override: adding a parameter to an overridable method breaks every override that
            # does not know about it, at the call, with a TypeError. This keeps that method's
            # signature exactly as it was, so no subclass can be broken by the change.
            if is_closing_order and getattr(trading_order, 'transaction_id', None) is None:
                logger.debug(
                    f"Closing order for {trading_order.symbol} carries no transaction_id and will "
                    f"not be given one: it reduces a broker position this platform does not track "
                    f"through a transaction (a Transaction links quantity to an expert)")
            else:
                self._handle_transaction_requirements(trading_order)
        
            # Sync quantity with the parent order for dependent TP/SL legs.
            #
            # A protective leg must cover the position its parent creates, so it inherits the parent's
            # quantity. The one case where it must NOT is a PARTIAL CLOSE: closing 4 of 5 shares creates
            # a MARKET sell, and the new TP/SL for the remaining 1 share must keep its own quantity
            # rather than be resized to 4.
            #
            # THIS IS A REGRESSION, not an original defect. Until 1077e2c (2025-12-25, a commit titled
            # "Refactor UI: LazyTable component, async rendering fixes, modern dark theme") the sync was
            # unconditional -- `if parent_order and parent_order.quantity:` -- and entry-attached TPs
            # worked. That commit added `and parent_order.order_type != OrderType.MARKET` to stop a
            # partial close from resizing the leg for the REMAINING shares. The intent was right; the
            # test was not, because an ENTRY is a MARKET order too, so it silently took out every
            # entry-attached TP as collateral. Neither version was correct on its own:
            #
            #   pre-1077e2c : entry TP synced (correct)   | partial close wrongly resized (bug)
            #   1077e2c..   : entry TP left at 0 (bug)    | partial close keeps own qty (correct)
            #   this        : both correct, discriminated by SIDE
            #
            # Measured on prod 2026-08-08: every FMPEarningsDrift
            # take-profit (WKC/GNTX/CSTL) was created as a SELL_LIMIT with a real price but quantity 0,
            # hit this branch because its parent was the MARKET entry, kept the 0, and was cancelled by
            # the broker. Three live positions ran with a stop and NO upside exit, silently -- no error,
            # just a cancelled order. Dev has 12 more of the same rows; it only looked healthy there
            # because its other positions use OCO, which carries both legs in one correctly-sized order.
            #
            # The real discriminator is SIDE, not order type:
            #   * entry BUY  -> protective SELL leg : OPPOSITE sides -> the parent is the entry, SYNC.
            #   * close SELL -> new protective SELL : SAME side      -> partial close, KEEP own qty.
            # That is exactly the case the original comment describes, expressed in terms of what
            # actually distinguishes the two.
            if (trading_order.depends_on_order is not None and
                trading_order.order_type in [OrderType.SELL_LIMIT, OrderType.BUY_LIMIT, OrderType.SELL_STOP, OrderType.BUY_STOP]):
                try:
                    parent_order = get_instance(TradingOrder, trading_order.depends_on_order)
                    # SAME SIDE = never the entry. Besides the partial close above, this is a
                    # REPLACEMENT staged on the cancel of the protection it supersedes (dev
                    # 2026-11-10 NVDA txn 95: the position fell 3 -> 2, the 2-share replacement
                    # inherited the cancelled 3-share stop's size and the broker refused it for
                    # insufficient qty, leaving the position with no stop). Its builder sized it
                    # on the position; it keeps that size.
                    is_partial_close_parent = (
                        parent_order is not None
                        and parent_order.side == trading_order.side
                    )
                    if parent_order and parent_order.quantity and not is_partial_close_parent:
                        if trading_order.quantity != parent_order.quantity:
                            old_qty = trading_order.quantity
                            trading_order.quantity = parent_order.quantity
                            logger.info(
                                f"Synced TP/SL order quantity with parent entry order: "
                                f"order {trading_order.id or 'new'} qty {old_qty} → {parent_order.quantity} "
                                f"(parent order {parent_order.id}, type {parent_order.order_type})"
                            )
                    elif is_partial_close_parent:
                        logger.debug(
                            f"TP/SL order {trading_order.id or 'new'} parent {parent_order.id} is a same-side "
                            f"{parent_order.order_type} (close or superseded protection) - keeping "
                            f"independent quantity {trading_order.quantity}"
                        )
                    else:
                        logger.warning(
                            f"Parent order {trading_order.depends_on_order} not found or has no quantity "
                            f"for TP/SL order {trading_order.id or 'new'}"
                        )
                except Exception as e:
                    logger.error(f"Error syncing TP/SL quantity with parent order: {e}", exc_info=True)

                # A protective leg with no quantity protects nothing. Submitting it anyway is what made
                # the prod TP loss invisible: the broker cancels it and the position looks "covered" in
                # the order list. Refuse loudly instead of sending a doomed order.
                if not trading_order.quantity or float(trading_order.quantity) <= 0:
                    raise ValueError(
                        f"Refusing to submit protective {trading_order.order_type} leg for "
                        f"{trading_order.symbol} with quantity {trading_order.quantity!r}: a zero-quantity "
                        f"TP/SL is cancelled by the broker and leaves the position unprotected. "
                        f"(parent order {trading_order.depends_on_order})"
                    )

            # Set account_id BEFORE saving to DB
            trading_order.account_id = self.id
        
            # Capture values for logging BEFORE saving (to avoid detached instance errors)
            symbol = trading_order.symbol
            side = trading_order.side
            quantity = trading_order.quantity
            order_type = trading_order.order_type
        
            # CRITICAL: Save order to database BEFORE broker submission
            # This ensures the order has an ID for error tracking
            # Use expunge_after_flush=True to allow normal attribute access after save
            if not trading_order.id:
                # Save to database - object will be expunged and can be used like a normal Pydantic object
                order_id = add_instance(trading_order, expunge_after_flush=True)
                logger.debug(f"Created order {order_id} in database before broker submission")
            else:
                # Order already exists - update it to persist transaction_id and other changes
                update_instance(trading_order)
                logger.debug(f"Updated existing order {trading_order.id} in database with transaction_id={trading_order.transaction_id}")
        
            # Log successful validation (using captured values to avoid any potential issues)
            logger.info(f"Order validation passed for {symbol} - {side.value} {quantity} @ {order_type.value}")

            # Wash-trade gate (broker-agnostic): an opposite-side order already working at the
            # broker for this symbol makes most brokers (e.g. Alpaca, code 40310000) reject a
            # plain market/stop/limit order as a wash trade.
            #
            # Brokers exempt COMPLEX orders (bracket/OTO/OCO) from that check — Alpaca's own
            # rejection says "use complex orders", and this was verified against the live paper
            # API on 2026-08-05 (see docs/WASHTRADE-LOCK.md for the probe table). So when a
            # blocker exists and we have at least one protective price to attach, submit the
            # order as a complex order and let it through rather than locking it.
            #
            # Locking is the fallback for orders that cannot form a complex order (no TP and no
            # SL). It is only safe as a fallback: a lock waits for the blocker to clear, and a
            # protective stop guarding an open position never does. TradeManager expires locks
            # that outlive their signal.
            use_complex_order = False
            if self._is_washtrade_lock_candidate(trading_order):
                # A dependent leg's own parent is a genuine bracket pair the broker accepts, so it
                # must not lock its own leg; any OTHER opposing order still does.
                blocker = self._find_opposing_working_order(
                    symbol, side,
                    exclude_order_id=getattr(trading_order, 'depends_on_order', None),
                )
                if blocker is not None:
                    blocker_status = blocker.status.value if hasattr(blocker.status, 'value') else blocker.status
                    if tp_price or sl_price:
                        use_complex_order = True
                        # STAMP WHAT WE ARE ABOUT TO DO. The exemption is the broker's
                        # documented behaviour, not a guarantee: measured 2026-09-22, four
                        # contended BRACKET entries were accepted and then CANCELED by
                        # Alpaca within ~100 ms, unfilled, with the blocker being another
                        # expert's resting protective stop (see docs/WASHTRADE-LOCK.md).
                        # Without this stamp that outcome is an ordinary zero-fill cancel
                        # in the database and the wash-trade cause is unrecoverable.
                        stamp_complex_submit(trading_order, blocker)
                        update_instance(trading_order)
                        logger.info(
                            f"Order {trading_order.id} ({symbol} {side.value}) is blocked by "
                            f"opposite-side order {blocker.id} ({blocker.side.value}, {blocker_status}) "
                            f"— submitting as a complex order (tp={tp_price}, sl={sl_price}) instead "
                            f"of locking; complex orders are exempt from the wash-trade check"
                        )
                    else:
                        trading_order.status = OrderStatus.WASHTRADE_LOCKED
                        update_instance(trading_order)
                        logger.info(
                            f"Order {trading_order.id} ({symbol} {side.value}) set WASHTRADE_LOCKED: "
                            f"opposite-side order {blocker.id} ({blocker.side.value}, {blocker_status}) "
                            f"is working at the broker and no TP/SL is available to form a complex "
                            f"order; will retry on next refresh"
                        )
                        return trading_order

            # Call the child class implementation (this will update the order with broker_order_id)
            # Pass tp_price and sl_price for brokers that support bracket orders
            # The trading_order object is now detached but all attributes are accessible
            result = self._submit_order_impl(trading_order, tp_price=tp_price, sl_price=sl_price,
                                             is_closing_order=is_closing_order,
                                             use_complex_order=use_complex_order)
        
        # Set TP and/or SL if provided and order was successfully submitted
        # Use adjust methods which create OCO/OTO orders (avoids code duplication)
        # The skip logic in adjust_tp_sl will prevent redundant calls if caller calls again
        #
        # Skipped entirely for a complex submission: the broker built the protective legs as
        # part of the order itself, so calling adjust_* here would place a SECOND, duplicate
        # set of legs against the same position.
        if use_complex_order:
            logger.debug(
                f"Order {trading_order.id}: protective legs came from the complex order itself "
                f"— skipping the adjust_tp/adjust_sl bracket block"
            )
        elif result and result.transaction_id:
            transaction = get_instance(Transaction, result.transaction_id)
            if transaction:
                if tp_price and sl_price:
                    # Both TP and SL provided - use adjust_tp_sl for OCO order
                    logger.debug(f"Creating TP/SL orders for transaction {transaction.id} via adjust_tp_sl")
                    try:
                        self.adjust_tp_sl(transaction, tp_price, sl_price, source="initial_setup")
                    except NotImplementedError:
                        logger.warning(f"Broker {self.__class__.__name__} does not implement adjust_tp_sl - TP/SL not set")
                elif tp_price:
                    # Only TP provided - use adjust_tp for OTO order
                    logger.debug(f"Creating TP order for transaction {transaction.id} via adjust_tp")
                    try:
                        self.adjust_tp(transaction, tp_price, source="initial_setup")
                    except NotImplementedError:
                        logger.warning(f"Broker {self.__class__.__name__} does not implement adjust_tp - TP not set")
                elif sl_price:
                    # Only SL provided - use adjust_sl for OTO order
                    logger.debug(f"Creating SL order for transaction {transaction.id} via adjust_sl")
                    try:
                        self.adjust_sl(transaction, sl_price, source="initial_setup")
                    except NotImplementedError:
                        logger.warning(f"Broker {self.__class__.__name__} does not implement adjust_sl - SL not set")
        
        # Recalculate transaction quantity if order was added to existing transaction
        # This ensures transaction.quantity reflects sum of ALL market entry orders
        if result and result.transaction_id and was_existing_transaction:
            # Only recalculate for market entry orders (not TP/SL dependent orders)
            if not trading_order.depends_on_order:
                self._recalculate_transaction_quantity(result.transaction_id)
        
        return result
    
    # Order types that open or close a primary position (vs dependent TP/SL legs).
    _PRIMARY_ORDER_TYPES = {
        OrderType.MARKET, OrderType.BUY_LIMIT, OrderType.SELL_LIMIT,
        OrderType.BUY_STOP, OrderType.SELL_STOP,
        OrderType.BUY_STOP_LIMIT, OrderType.SELL_STOP_LIMIT,
    }

    # Order types that actually trigger a broker wash-trade rejection on the
    # opposite side. Alpaca (code 40310000) rejects only against opposing
    # MARKET/STOP orders — LIMIT and STOP_LIMIT orders (e.g. protective TP/SL
    # legs working at the broker) do NOT cause a wash trade, so they must not
    # lock a new order.
    _WASHTRADE_BLOCKING_ORDER_TYPES = {
        OrderType.MARKET, OrderType.BUY_STOP, OrderType.SELL_STOP,
    }

    def _is_washtrade_lock_candidate(self, trading_order: TradingOrder) -> bool:
        """Primary open/close orders AND dependent protective legs are subject to the lock.

        A dependent leg (TP/SL) used to be exempt outright, on the reasoning that it is
        "inherently opposite-side and brokers accept it as a complex order". That holds only
        against its OWN parent — Alpaca does accept that bracket pair. It does NOT hold when an
        UNRELATED order is working on the same symbol, which happens constantly here because
        several experts hold the same ticker in separate transactions while the broker nets them
        into one position.

        Measured 2026-08-03: 8 protective SELL_STOP legs were rejected 40310000
        ("opposite side market/stop order exists") by a DIFFERENT transaction's BUY. Because the
        exemption skipped the lock, they went straight to the broker and were marked ERROR —
        terminal, never retried. Order 587 died that way and left tx 273 (UBER, 21 shares) with
        NO stop at the broker at all. 7 of the 8 survived only by timing luck.

        Locking them instead is safe: a working order blocks only until it FILLS (the blocking
        BUY was a MARKET order, filled seconds later), not until its position closes — so the
        retry in ``_check_all_washtrade_locked_orders`` clears it promptly rather than parking a
        naked position indefinitely.
        """
        return trading_order.order_type in self._PRIMARY_ORDER_TYPES

    def _find_opposing_working_order(self, symbol: str, side: OrderDirection,
                                     exclude_order_id: Optional[int] = None) -> Optional[TradingOrder]:
        """Return the first order on this account for ``symbol`` on the side opposite
        to ``side`` that is working at the broker (unfilled or partially filled).

        Orders that are not live at the broker — WASHTRADE_LOCKED, WAITING_TRIGGER,
        terminal — do not count, so two opposing locked orders cannot deadlock.

        ``exclude_order_id`` skips one specific order: a dependent leg's OWN parent. That pair is
        a genuine bracket, which the broker accepts as a complex order, so the parent must not
        lock its own protective leg (that would deadlock every TP/SL behind an unfilled entry).
        Any OTHER opposing order still blocks.
        """
        from sqlmodel import select
        # THE SHARED CONSTANT, not a rebuilt expression: the exposure ceiling counts a
        # working order's notional against the account with exactly this set, and two
        # copies of one definition are two definitions.
        working = WORKING_ORDER_STATUSES
        with get_db() as session:
            statement = select(TradingOrder).where(
                TradingOrder.account_id == self.id,
                TradingOrder.symbol == symbol,
                TradingOrder.side != side,
                TradingOrder.status.in_(working),
                TradingOrder.order_type.in_(self._WASHTRADE_BLOCKING_ORDER_TYPES),
            )
            if exclude_order_id is not None:
                statement = statement.where(TradingOrder.id != exclude_order_id)
            return session.exec(statement).first()

    def _handle_transaction_requirements(self, trading_order: TradingOrder) -> None:
        """
        Handle transaction creation/validation requirements based on order type.
        
        Args:
            trading_order: The TradingOrder object to process
            
        Raises:
            ValueError: If order requirements are not met
        """
        # Entry order types that can auto-create a transaction (opening a new position)
        entry_order_types = {OrderType.MARKET, OrderType.BUY_LIMIT, OrderType.SELL_LIMIT,
                             OrderType.BUY_STOP, OrderType.SELL_STOP,
                             OrderType.BUY_STOP_LIMIT, OrderType.SELL_STOP_LIMIT}
        is_entry_order = (hasattr(trading_order, 'order_type') and
                          trading_order.order_type in entry_order_types)

        # Check if transaction_id is provided
        has_transaction = (hasattr(trading_order, 'transaction_id') and
                          trading_order.transaction_id is not None)

        if is_entry_order and not has_transaction:
            # Automatically create Transaction for entry orders without transaction_id
            self._create_transaction_for_order(trading_order)
            logger.info(f"Automatically created transaction {trading_order.transaction_id} for {trading_order.order_type.value} order")

        elif not is_entry_order and not has_transaction:
            # Still a hard error: a protective leg (TP/SL) genuinely has nothing to attach
            # to without one. Only an explicitly CLOSING order is exempt, above.
            raise ValueError(f"Non-entry orders ({trading_order.order_type.value if trading_order.order_type else 'unknown'}) must be attached to an existing transaction. No transaction_id provided.")
        
        elif has_transaction:
            # Validate that the transaction exists
            transaction = get_instance(Transaction, trading_order.transaction_id)
            if not transaction:
                raise ValueError(f"Transaction {trading_order.transaction_id} not found")
            logger.debug(f"Order linked to existing transaction {trading_order.transaction_id}")
    
    def _estimate_transaction_open_price(self, trading_order: TradingOrder) -> Optional[float]:
        """Best-effort entry-price ESTIMATE for a just-created Transaction (superseded by the
        order's own real fill data for anything that reads the ORDER directly, e.g. round-trip
        trade reporting -- this is only what gets stamped on the Transaction row itself).

        For an OPTION order, ``trading_order.symbol`` is the UNDERLYING ticker (see
        ``OptionsAccountInterface.submit_option_order``: ``symbol=(first.underlying or
        first.contract_symbol)``), so ``get_instrument_current_price(symbol)`` would return
        the underlying's STOCK price -- wrong by roughly the option's leverage ratio. Confirmed
        live: a real backtest transaction showed ``open_price=$497.37`` for a META call whose
        actual premium was a few dollars -- that corrupted value then fed
        ``MarketExpertInterface._calculate_used_balance`` (``open_price * quantity``, no
        multiplier), overstating that ONE position's "used" capital by ~100x and tripping the
        entry equity-gate into rejecting nearly every other candidate for the rest of the run.

        Priced instead off the option's own premium: single-leg via ``get_option_quote``
        (mid of bid/ask, else last, else whichever side is available); a multi-leg parent (no
        ``contract_symbol``) via its own ``limit_price`` -- the net debit/credit
        ``submit_option_order`` already computed for the combo. Equity orders are unaffected
        (unchanged ``get_instrument_current_price`` call)."""
        from ba2_common.core.types import AssetClass
        if getattr(trading_order, "asset_class", None) != AssetClass.OPTION:
            return self.get_instrument_current_price(trading_order.symbol)

        if trading_order.contract_symbol and hasattr(self, "get_option_quote"):
            try:
                quote = self.get_option_quote(trading_order.contract_symbol)
            except Exception as e:
                logger.debug(f"_estimate_transaction_open_price: quote lookup failed for "
                             f"{trading_order.contract_symbol}: {e}")
                quote = None
            if quote is not None:
                if quote.bid is not None and quote.ask is not None:
                    return (quote.bid + quote.ask) / 2.0
                for px in (quote.last, quote.bid, quote.ask):
                    if px is not None:
                        return px
        # Multi-leg parent (no single contract to quote) or quote unavailable: fall back to
        # the order's own limit_price, the net premium already computed at submission time.
        return abs(trading_order.limit_price) if trading_order.limit_price else None

    def _create_transaction_for_order(self, trading_order: TradingOrder) -> None:
        """
        Create a new Transaction for the given trading order.

        Args:
            trading_order: The TradingOrder object to create a transaction for
        """
        try:
            # Get current price for the symbol (this will be the open_price estimate)
            current_price = self._estimate_transaction_open_price(trading_order)

            # Get expert_id from the expert_recommendation if available
            expert_id = None
            if trading_order.expert_recommendation_id:
                from ba2_common.core.models import ExpertRecommendation
                recommendation = get_instance(ExpertRecommendation, trading_order.expert_recommendation_id)
                if recommendation:
                    expert_id = recommendation.instance_id
                    logger.debug(f"Found expert_id {expert_id} from recommendation {trading_order.expert_recommendation_id}")
                else:
                    logger.warning(f"Expert recommendation {trading_order.expert_recommendation_id} not found for order")
            else:
                logger.debug("Order has no expert_recommendation_id, transaction will have no expert_id")
            
            # Create new transaction
            transaction = Transaction(
                symbol=trading_order.symbol,
                quantity=trading_order.quantity,  # Always positive
                side=trading_order.side,  # BUY for LONG, SELL for SHORT
                open_price=current_price,  # Estimated open price
                status=TransactionStatus.WAITING,
                created_at=datetime.now(timezone.utc),
                expert_id=expert_id,  # Link to expert instance
                # Carry the contract multiplier (100 for options) so P&L/value math
                # scales the per-share premium correctly; null for equity.
                multiplier=getattr(trading_order, "multiplier", None),
            )
            
            # Save transaction to database
            transaction_id = add_instance(transaction)
            trading_order.transaction_id = transaction_id
            
            logger.info(f"Created transaction {transaction_id} for order: {trading_order.symbol} {trading_order.side.value} {trading_order.quantity} (expert_id={expert_id})")
            
            # Log activity using centralized helper
            from ba2_common.core.utils import log_transaction_created_activity
            log_transaction_created_activity(
                trading_order=trading_order,
                account_id=self.id,
                transaction_id=transaction_id,
                expert_id=expert_id,
                current_price=current_price,
                success=True
            )
            
        except Exception as e:
            logger.error(f"Error creating transaction for order: {e}", exc_info=True)
            
            # Log activity for transaction creation failure using centralized helper
            from ba2_common.core.utils import log_transaction_created_activity
            log_transaction_created_activity(
                trading_order=trading_order,
                account_id=self.id,
                expert_id=expert_id if 'expert_id' in locals() else None,
                success=False,
                error_message=str(e)
            )
            
            raise ValueError(f"Failed to create transaction for order: {e}")
    
    def _recalculate_transaction_quantity(self, transaction_id: int) -> None:
        """
        Recalculate and update transaction quantity from all its market entry orders.
        
        This is called after adding orders to existing transactions to ensure
        transaction.quantity reflects the sum of all linked market entry orders.
        
        For BUY transactions: sum only BUY orders (not canceled/rejected/expired)
        For SELL transactions: sum only SELL orders (not canceled/rejected/expired)
        
        Args:
            transaction_id: The ID of the transaction to recalculate
        """
        try:
            from sqlmodel import select
            from ba2_common.core.models import Transaction
            
            transaction = get_instance(Transaction, transaction_id)
            if not transaction:
                logger.warning(f"Transaction {transaction_id} not found for quantity recalculation")
                return
            
            # Get transaction side from side field
            # BUY = LONG transaction, SELL = SHORT transaction
            target_side = transaction.side
            
            # Statuses to exclude from quantity calculation
            excluded_statuses = [
                OrderStatus.CANCELED,
                OrderStatus.REJECTED,
                OrderStatus.EXPIRED,
                OrderStatus.ERROR
            ]
            
            # orders_where is the dual-path equivalent of the raw select() this replaced
            # (review 2026-07-18, M2): a raw select(TradingOrder) silently finds nothing
            # when the backtest in-mem store is active (TradingOrder is an in-mem model,
            # see trade_store.IN_MEM_MODELS). orders_where has no `side` filter, so that
            # check is applied in Python after the routed fetch.
            from ba2_common.core.trade_store import orders_where
            candidate_orders = orders_where(
                transaction_id=transaction_id, account_id=self.id, depends_on_order=None,
            )
            market_entry_orders = [o for o in candidate_orders if o.side == target_side]
            # A reverse split takes shares away through a row on the exit side: not a sale, it belongs to the entries.
            from ba2_common.core.stock_splits import is_split_row
            removed_by_split = sum(float(o.quantity) for o in candidate_orders
                                   if o.side != target_side and is_split_row(o))

            if not market_entry_orders:
                logger.debug(f"No market entry orders found for transaction {transaction_id}")
                return

            # Calculate total quantity from non-canceled market entry orders
            total_quantity = 0.0
            valid_count = 0
            for order in market_entry_orders:
                # Skip orders with excluded statuses
                if order.status in excluded_statuses:
                    continue
                qty = float(order.quantity) if order.quantity else 0.0
                total_quantity += qty
                valid_count += 1
            total_quantity -= removed_by_split

            # Quantity is always positive - direction field indicates LONG/SHORT
            # No need to negate for SELL transactions

            # Only update if quantity has changed
            if transaction.quantity != total_quantity:
                old_qty = transaction.quantity
                transaction.quantity = total_quantity
                from ba2_common.core.trade_store import inmem_trades_active
                if inmem_trades_active():
                    # Backtest in-mem store: `transaction` IS the stored object (same
                    # identity), so this mutation is already reflected -- update_instance
                    # is a safe, tested no-op persist here (see db.update_instance's
                    # _inmem_route branch).
                    update_instance(transaction)
                else:
                    # LIVE (SQLite): do NOT call update_instance(transaction) here. That
                    # helper copies EVERY attribute from this in-memory `transaction` object
                    # onto the DB row, so if some OTHER field (e.g. take_profit/stop_loss)
                    # was set by a different session after THIS object was fetched -- which
                    # is exactly what happens here: this runs right after the entry order is
                    # submitted, moments after the ruleset's TP/SL adjustment committed in
                    # its own session -- that write gets silently reverted (found 2026-07-22:
                    # a live goal6 TP was set by the ruleset, then wiped back to None by this
                    # exact call). Fetch fresh and set only `.quantity` so the commit only
                    # ever touches that one column.
                    with get_db() as session:
                        db_txn = session.get(Transaction, transaction_id)
                        if db_txn:
                            db_txn.quantity = total_quantity
                            session.commit()
                logger.info(
                    f"Transaction {transaction_id} quantity recalculated: {old_qty} -> {total_quantity} "
                    f"(from {valid_count} valid market entry orders)"
                )
            else:
                logger.debug(f"Transaction {transaction_id} quantity unchanged: {total_quantity}")
                    
        except Exception as e:
            logger.error(f"Error recalculating transaction quantity for {transaction_id}: {e}", exc_info=True)
    
    def _ensure_tp_sl_percent_stored(self, tp_or_sl_order: TradingOrder, parent_order: TradingOrder) -> None:
        """
        Ensure that TP/SL percent is stored in the order.data field.
        If not already stored, calculate it from the limit_price/stop_price and parent's open_price.
        This provides a fallback mechanism if the percent wasn't stored during action evaluation.
        
        Args:
            tp_or_sl_order: The WAITING_TRIGGER TP or SL order
            parent_order: The parent order to calculate percent from
        """
        try:
            from ba2_common.core.stock_splits import fill_price
            from ba2_common.core.types import OrderType
            parent_price = fill_price(parent_order)

            # Skip if no data field or already has tp_percent/sl_percent
            if not tp_or_sl_order.data:
                tp_or_sl_order.data = {}
            
            # Ensure "TP_SL" key exists for TP/SL data
            if "TP_SL" not in tp_or_sl_order.data:
                tp_or_sl_order.data["TP_SL"] = {}
            
            # Check if this is a TP order (BUY_LIMIT or SELL_LIMIT)
            if tp_or_sl_order.order_type in [OrderType.BUY_LIMIT, OrderType.SELL_LIMIT]:
                if "tp_percent" not in tp_or_sl_order.data["TP_SL"] or tp_or_sl_order.data["TP_SL"].get("tp_percent") is None:
                    # Calculate TP percent from current limit_price and parent's open_price
                    if parent_price and parent_price > 0 and tp_or_sl_order.limit_price:
                        tp_percent = ((tp_or_sl_order.limit_price - parent_price) / parent_price) * 100
                        tp_or_sl_order.data["TP_SL"]["tp_percent"] = round(tp_percent, 2)
                        tp_or_sl_order.data["TP_SL"]["parent_filled_price"] = parent_price
                        tp_or_sl_order.data["TP_SL"]["type"] = "tp"
                        update_instance(tp_or_sl_order)
                        logger.info(
                            f"Calculated and stored TP percent for order {tp_or_sl_order.id}: "
                            f"{tp_percent:.2f}% (parent filled ${parent_price:.2f} → TP target ${tp_or_sl_order.limit_price:.2f}) - FALLBACK calculation"
                        )
                    else:
                        logger.warning(
                            f"Cannot calculate TP percent for order {tp_or_sl_order.id}: "
                            f"parent open_price=${parent_price}, tp limit_price=${tp_or_sl_order.limit_price}"
                        )
            
            # Check if this is an SL order (BUY_STOP or SELL_STOP)
            elif tp_or_sl_order.order_type in [OrderType.BUY_STOP, OrderType.SELL_STOP]:
                if "sl_percent" not in tp_or_sl_order.data["TP_SL"] or tp_or_sl_order.data["TP_SL"].get("sl_percent") is None:
                    # Calculate SL percent from current stop_price and parent's open_price
                    if parent_price and parent_price > 0 and tp_or_sl_order.stop_price:
                        sl_percent = ((tp_or_sl_order.stop_price - parent_price) / parent_price) * 100
                        tp_or_sl_order.data["TP_SL"]["sl_percent"] = round(sl_percent, 2)
                        tp_or_sl_order.data["TP_SL"]["parent_filled_price"] = parent_price
                        tp_or_sl_order.data["TP_SL"]["type"] = "sl"
                        update_instance(tp_or_sl_order)
                        logger.info(
                            f"Calculated and stored SL percent for order {tp_or_sl_order.id}: "
                            f"{sl_percent:.2f}% (parent filled ${parent_price:.2f} → SL target ${tp_or_sl_order.stop_price:.2f}) - FALLBACK calculation"
                        )
                    else:
                        logger.warning(
                            f"Cannot calculate SL percent for order {tp_or_sl_order.id}: "
                            f"parent open_price=${parent_price}, sl stop_price=${tp_or_sl_order.stop_price}"
                        )
        
        except Exception as e:
            logger.warning(f"Error ensuring TP/SL percent stored for order {tp_or_sl_order.id}: {e}")
    
    def _validate_trading_order(self, trading_order: TradingOrder, is_closing_order: bool = False) -> Dict[str, Any]:
        """
        Validate a trading order before submission.
        
        Args:
            trading_order: The TradingOrder object to validate
            is_closing_order: If True, skip position size validation
            
        Returns:
            Dict[str, Any]: Validation result with 'is_valid' (bool) and 'errors' (list) keys
        """
        errors = []
        
        # Check if trading_order exists
        if trading_order is None:
            errors.append("trading_order cannot be None")
            return {'is_valid': False, 'errors': errors}
        
        # Validate required fields
        if not hasattr(trading_order, 'symbol') or not trading_order.symbol:
            errors.append("symbol is required and cannot be empty")
        elif not isinstance(trading_order.symbol, str):
            errors.append("symbol must be a string")
        elif len(trading_order.symbol.strip()) == 0:
            errors.append("symbol cannot be empty or whitespace only")
            
        if not hasattr(trading_order, 'quantity') or trading_order.quantity is None:
            errors.append("quantity is required")
        elif not isinstance(trading_order.quantity, (int, float)):
            errors.append("quantity must be a number")
        elif trading_order.quantity <= 0:
            errors.append("quantity must be greater than 0")
            
        if not hasattr(trading_order, 'side') or trading_order.side is None:
            errors.append("side is required")
        elif not isinstance(trading_order.side, OrderDirection):
            errors.append(f"side must be an OrderDirection enum, got {type(trading_order.side)}")
            
        if not hasattr(trading_order, 'order_type') or trading_order.order_type is None:
            errors.append("order_type is required")
        elif not isinstance(trading_order.order_type, OrderType):
            errors.append(f"order_type must be an OrderType enum, got {type(trading_order.order_type)}")
            
        if not hasattr(trading_order, 'account_id') or trading_order.account_id is None:
            errors.append("account_id is required")
        elif not isinstance(trading_order.account_id, int):
            errors.append("account_id must be an integer")
        elif trading_order.account_id != self.id:
            errors.append(f"order account_id ({trading_order.account_id}) does not match this account ({self.id})")
            
        # Validate limit orders have limit_price
        if (hasattr(trading_order, 'order_type') and 
            trading_order.order_type in [OrderType.BUY_LIMIT, OrderType.SELL_LIMIT]):
            if not hasattr(trading_order, 'limit_price') or trading_order.limit_price is None:
                errors.append(f"limit_price is required for {trading_order.order_type.value} orders")
            elif not isinstance(trading_order.limit_price, (int, float)):
                errors.append("limit_price must be a number")
            elif trading_order.limit_price <= 0:
                errors.append("limit_price must be greater than 0")
                
        # Validate stop orders have stop_price
        if (hasattr(trading_order, 'order_type') and 
            trading_order.order_type in [OrderType.BUY_STOP, OrderType.SELL_STOP]):
            if not hasattr(trading_order, 'stop_price') or trading_order.stop_price is None:
                errors.append(f"stop_price is required for {trading_order.order_type.value} orders")
            elif not isinstance(trading_order.stop_price, (int, float)):
                errors.append("stop_price must be a number")
            elif trading_order.stop_price <= 0:
                errors.append("stop_price must be greater than 0")
                
        # Validate status if present
        if hasattr(trading_order, 'status') and trading_order.status is not None:
            if not isinstance(trading_order.status, OrderStatus):
                errors.append(f"status must be an OrderStatus enum, got {type(trading_order.status)}")
                
        # Validate open_type if present
        if hasattr(trading_order, 'open_type') and trading_order.open_type is not None:
            if not isinstance(trading_order.open_type, OrderOpenType):
                errors.append(f"open_type must be an OrderOpenType enum, got {type(trading_order.open_type)}")
                
        # Validate dependency fields
        if (hasattr(trading_order, 'depends_on_order') and trading_order.depends_on_order is not None):
            if not isinstance(trading_order.depends_on_order, int):
                errors.append("depends_on_order must be an integer")
            elif trading_order.depends_on_order <= 0:
                errors.append("depends_on_order must be a positive integer")
                
            # If depends_on_order is set, depends_order_status_trigger should also be set
            if (not hasattr(trading_order, 'depends_order_status_trigger') or 
                trading_order.depends_order_status_trigger is None):
                errors.append("depends_order_status_trigger is required when depends_on_order is set")
            elif not isinstance(trading_order.depends_order_status_trigger, OrderStatus):
                errors.append("depends_order_status_trigger must be an OrderStatus enum")
                
        # Validate string fields for length and content
        if hasattr(trading_order, 'comment') and trading_order.comment is not None:
            if not isinstance(trading_order.comment, str):
                errors.append("comment must be a string")
            elif len(trading_order.comment) > 1000:  # Reasonable limit
                errors.append("comment is too long (max 1000 characters)")
                
        if hasattr(trading_order, 'good_for') and trading_order.good_for is not None:
            if not isinstance(trading_order.good_for, str):
                errors.append("good_for must be a string")
            elif trading_order.good_for.lower() not in ['gtc', 'day', 'ioc', 'fok']:
                errors.append("good_for must be one of: 'gtc', 'day', 'ioc', 'fok'")
        
        # Validate position size limits for market orders with expert_id
        # This provides defense-in-depth validation at the account interface level
        # Skip validation for closing orders (exiting existing positions)
        if (not is_closing_order and
            hasattr(trading_order, 'order_type') and 
            trading_order.order_type == OrderType.MARKET and
            hasattr(trading_order, 'transaction_id') and trading_order.transaction_id):
            
            position_size_errors = self._validate_position_size_limits(trading_order)
            if position_size_errors:
                errors.extend(position_size_errors)

        # ACCOUNT-WIDE stock exposure ceiling (2026-09-09 review, findings 2 and 3).
        #
        # Runs LAST and only on an otherwise-valid order: every term below is priced off
        # quantity and side, so an order that has already failed the checks above (a missing
        # quantity, a wrong account_id) would only produce a second, derived complaint about
        # an order that is refused anyway.
        #
        # Skipped for closing orders: reducing exposure can never breach an exposure ceiling.
        if not errors and not is_closing_order:
            errors.extend(self._validate_account_exposure(trading_order))

        return {
            'is_valid': len(errors) == 0,
            'errors': errors
        }

    def _validate_account_exposure(self, trading_order: TradingOrder) -> List[str]:
        """Refuse an order that would take the ACCOUNT past ``balance x margin_factor``.

        The last gate before the broker, and the only one that measures the WHOLE account.
        Every other budget here is per-expert virtual bookkeeping, which cannot see other
        experts on the same account, manual trades, or the difference between a position's
        cost and its mark -- the two holes the review demonstrated (an empty expert sizing
        into a fully-deployed account; a winner charged at cost overstating room by its own
        unrealised gain).

        ONLY REACHABLE WITH MARGIN ON, and that test is the FIRST statement in the body,
        before the order shape is inspected and before any store read: with
        ``margin_enabled`` off this method costs one settings read and returns, so
        backtests -- which always run with it off -- do not execute a line of it and are
        unchanged by construction, not by luck. (It used to read the order's
        ``Transaction`` row first and only then discover there was no ceiling.)

        Applies to orders that OPEN or ADD to a stock position, and to nothing else:
          * a protective TP/SL leg (``depends_on_order``) reduces a position;
          * an order whose side is opposite to its transaction's reduces it too;
          * an order with NO transaction that sells into a long (or buys back a short)
            the BROKER holds -- the untracked-close path (see below);
          * an option order sizes against the option sleeve, which has its own multiplier
            and its own tradable balance.

        An unreadable exposure is a REFUSAL, never a skip -- same rule as the equity branch
        of ``_validate_position_size_limits``: an unrun risk check reported as "no problems"
        is how a ceiling silently stops existing.
        """
        errors: List[str] = []

        # MARGIN OFF -> NO CEILING, and nothing below runs. First statement on purpose:
        # see the docstring.
        if not self._margin_enabled():
            return errors

        # --- is this an order that ADDS stock exposure? ------------------------------
        if trading_order.order_type not in self._PRIMARY_ORDER_TYPES:
            return errors
        if getattr(trading_order, 'depends_on_order', None) is not None:
            return errors
        if (getattr(trading_order, 'asset_class', None) == AssetClass.OPTION
                or (getattr(trading_order, 'multiplier', None) not in (None, 1))):
            return errors
        transaction_id = getattr(trading_order, 'transaction_id', None)
        if transaction_id is not None:
            # ``Transaction.side`` says which way the position points (BUY == long), so an
            # opposite-side order is reducing it. Transaction.side and NOT the entry order's
            # side -- which is what _validate_expert_available_balance reads -- because
            # ReadOnlyAccountInterface._pending_stock_entry_notional decides the same
            # question about the same orders, and a gate that classified an order one way
            # while the pending sum classified it the other would double-count or miss it.
            # One field, one answer.
            #
            # (The gate keys on ``Transaction.side``, not on "does a transaction exist":
            # a TradeManager-created entry DOES carry one before validation runs, and it
            # is same-sided, so it falls through as an open. Transaction-LESS orders are
            # the untracked case handled below.)
            # get_or_none and not get_instance: the same never-raising, dual-path read the
            # pending sum uses, so a missing transaction row falls through as an OPEN (the
            # conservative reading) instead of throwing out of the whole validator.
            from ba2_common.core.trade_store import get_or_none
            transaction = get_or_none(Transaction, transaction_id)
            if transaction is not None and transaction.side != trading_order.side:
                return errors
        else:
            # NO TRANSACTION: the untracked-close path, and the one shape that reaches
            # this gate while trying to REDUCE exposure.
            #
            # ``portfolio_allocation_service._sell_untracked_symbol`` sells a broker
            # holding the platform has no transaction for; it passes is_closing_order=True
            # on the first submit, but the wash-trade retry in TradeManager and every UI
            # manual re-submit derive "is closing" from the transaction -- of which there
            # is none -- so the order arrives here indistinguishable from a naked short.
            # Gating it stranded the row PENDING with no broker_order_id on exactly the
            # accounts that are over their ceiling.
            #
            # The BROKER's book is the only evidence available, so it is what decides:
            # an order on the opposite side of a holding at least as large as itself can
            # only shrink it. Anything larger opens the remainder as a new position on the
            # other side and is gated as the open it partly is.
            held = self.get_signed_position_quantity(trading_order.symbol)
            if held is None:
                # UNREADABLE IS NOT FLAT. Assuming flat would gate a genuine reduction;
                # assuming a holding would wave through a genuine open. Refuse, loudly.
                logger.error(
                    f"ACCOUNT EXPOSURE VALIDATION CANNOT RUN for {trading_order.symbol} on "
                    f"account {self.id}: the broker's position book could not be read, so "
                    f"an order with no transaction cannot be told apart from a new "
                    f"position. Rejecting the order rather than treating an unrun risk "
                    f"check as passed.")
                errors.append(
                    f"Cannot validate account exposure for {trading_order.symbol}: the "
                    f"broker's position book is unreadable. Refusing the order rather "
                    f"than skipping the check.")
                return errors
            reduces = ((trading_order.side == OrderDirection.SELL and held > 0)
                       or (trading_order.side == OrderDirection.BUY and held < 0))
            if reduces and abs(held) >= float(trading_order.quantity):
                logger.debug(
                    f"Account exposure gate skipped for order {trading_order.id} "
                    f"({trading_order.symbol} {trading_order.side} "
                    f"{trading_order.quantity}): no transaction, and the broker holds "
                    f"{held:g} on the opposite side, so this order REDUCES the account's "
                    f"exposure (untracked close).")
                return errors

        try:
            breakdown = self._stock_exposure_breakdown(exclude_order_id=trading_order.id)
        except ValueError as e:
            logger.error(
                f"ACCOUNT EXPOSURE VALIDATION CANNOT RUN for {trading_order.symbol} on "
                f"account {self.id}: {e}. Rejecting the order rather than treating an unrun "
                f"risk check as passed.", exc_info=True)
            errors.append(
                f"Cannot validate account exposure for {trading_order.symbol}: {e}. "
                f"Refusing the order rather than skipping the check.")
            return errors

        if breakdown is None:
            return errors            # margin off: no account-wide ceiling applies

        price = trading_order.limit_price
        if price is None:
            price = self.get_instrument_current_price(trading_order.symbol)
        if price is None or not math.isfinite(float(price)) or price <= 0:
            logger.error(
                f"ACCOUNT EXPOSURE VALIDATION CANNOT RUN for {trading_order.symbol} on "
                f"account {self.id}: no usable price ({price!r}), so the order's notional "
                f"cannot be measured against the ceiling. Rejecting the order rather than "
                f"treating an unrun risk check as passed.")
            errors.append(
                f"Cannot validate account exposure for {trading_order.symbol}: no usable "
                f"price (got {price!r}). Refusing the order rather than skipping the check.")
            return errors

        notional = float(trading_order.quantity) * float(price)
        if not math.isfinite(notional) or notional <= 0:
            errors.append(
                f"Cannot validate account exposure for {trading_order.symbol}: "
                f"invalid order notional {notional!r}. Refusing the order.")
            return errors
        if notional > breakdown.headroom:
            message = (
                f"Account {self.id} stock exposure ceiling: order ${notional:,.2f} exceeds "
                f"remaining headroom ${breakdown.headroom:,.2f} "
                f"(ceiling ${breakdown.ceiling:,.2f} = balance ${breakdown.balance:,.2f} x "
                f"factor {breakdown.effective_factor:g}; gross ${breakdown.gross:,.2f}; "
                f"pending ${breakdown.pending:,.2f}). "
                f"Reduce exposure or raise margin_factor.")
            errors.append(message)
            logger.error(message)

        return errors

    def _get_transaction_entry_order(self, transaction_id) -> Optional[TradingOrder]:
        """Return the first (entry) order for a transaction, loaded within a session.

        Avoids lazy-loading ``transaction.trading_orders`` on a detached Transaction
        (which raises 'not bound to a Session' and silently skips validation).
        """
        if transaction_id is None:
            return None
        # orders_where is the dual-path equivalent of the raw select() this replaced
        # (review 2026-07-18, M2): a raw select(TradingOrder) silently finds nothing when
        # the backtest in-mem store is active. No ORDER BY/LIMIT support on the routed
        # helper, so take the lowest-id order in Python instead (small per-transaction set).
        from ba2_common.core.trade_store import orders_where
        candidates = orders_where(transaction_id=transaction_id)
        if not candidates:
            return None
        return min(candidates, key=lambda o: o.id)

    def _validate_single_position_size(self, trading_order: TradingOrder, transaction, expert_instance,
                                       current_price: float, max_position_pct: float,
                                       virtual_equity: float, expert=None) -> List[str]:
        """
        Validate that position size doesn't exceed expert's per-instrument limit.

        THE CAP IS THE RISK MANAGER'S CAP. ``per_instrument_cap`` is the one function both the
        classic RM's sizing and this check compute it with, regime overlay included: in a stressed
        bar ``regime_risk_scale`` shrinks or grows the cap the RM funded the order against, and an
        unscaled cap here refused every order the RM sized above it (2026-11-17: 44-46 refusals in
        one 4-year backtest at scale 1.5). ``expert`` is the resolved expert whose overlay settings
        apply; None (a caller with no expert) means no overlay -- the unscaled cap.

        Args:
            trading_order: The order to validate
            transaction: The transaction associated with the order
            expert_instance: The expert instance
            current_price: Current market price
            max_position_pct: Maximum position percentage setting
            virtual_equity: Expert's virtual equity
            expert: The resolved expert (its regime overlay settings scale the cap)

        Returns:
            List[str]: List of error messages (empty if valid)
        """
        from ba2_common.core.per_instrument_cap import per_instrument_cap

        errors = []
        cap = per_instrument_cap(expert, virtual_equity, max_position_pct)
        max_position_value = cap.value
        regime_note = (f", x regime_risk_scale {cap.regime_scale:g} (stressed market)"
                       if cap.regime_scale != 1.0 else "")

        # SIZE THE EXISTING HOLDING OFF WHAT WE MEASURED, AND NOTHING ELSE.
        #
        # This was ``abs(transaction.quantity or 0)`` -- the quantity the transaction
        # was ORDERED for. After a partial fill, a partial exit, an external close or
        # an assignment that number no longer describes anything the account holds,
        # and the per-instrument cap is then wrong in whichever direction reality
        # drifted: a partially CLOSED position is counted at its full original size so
        # the cap blocks a legitimate top-up, and a position GROWN past its opening
        # order is counted at the smaller original size so the cap ADMITS a top-up
        # that takes the real holding over it. The second direction is the one that
        # loses money. Same staleness, one gate over, as the close bug fixed in
        # submit_close_order_for_transaction.
        #
        # get_current_open_qty() is the measured net -- the same source the close path
        # now uses. It returns a float, deliberately not Optional[float] (that would
        # push None into arithmetic at ~10 call sites); when a fill is UNMEASURABLE it
        # excludes that order and logs at error, and that log reaches the operator
        # from here too (test: an unmeasurable fill is still reported loudly).
        #
        # The ``or 0`` is not carried over: ``Transaction.quantity`` is NOT NULL, so it
        # could only ever have fired on a real, measured zero.
        current_position_qty = abs(transaction.get_current_open_qty())
        current_position_value = current_position_qty * current_price
        
        # Check if this is adding to an existing position
        is_adding_to_position = False
        entry_order = self._get_transaction_entry_order(transaction.id)
        if entry_order and entry_order.side == trading_order.side:
            is_adding_to_position = True

        if is_adding_to_position:
            # Calculate the new total position value after this order
            new_total_qty = current_position_qty + trading_order.quantity
            new_total_value = new_total_qty * current_price
            
            if new_total_value > max_position_value:
                max_additional_value = max_position_value - current_position_value
                max_additional_qty = int(max_additional_value / current_price) if max_additional_value > 0 else 0
                
                errors.append(
                    f"Adding {trading_order.quantity} shares would bring total position to ${new_total_value:.2f}, "
                    f"exceeding expert's max allowed ${max_position_value:.2f} "
                    f"({max_position_pct:.1f}% of virtual equity ${virtual_equity:.2f}{regime_note}). "
                    f"Current position: {current_position_qty} shares (${current_position_value:.2f}). "
                    f"Can add up to {max_additional_qty} more shares."
                )
                logger.error(
                    f"POSITION SIZE LIMIT EXCEEDED: Adding {trading_order.quantity} shares of {trading_order.symbol} "
                    f"to existing {current_position_qty} shares (new total ${new_total_value:.2f}) "
                    f"exceeds expert {expert_instance.id} limit of ${max_position_value:.2f}"
                )
        else:
            # This is a new position - validate the order quantity directly
            position_value = current_price * trading_order.quantity
            
            if position_value > max_position_value:
                errors.append(
                    f"Position size ${position_value:.2f} exceeds expert's max allowed ${max_position_value:.2f} "
                    f"({max_position_pct:.1f}% of virtual equity ${virtual_equity:.2f}{regime_note}). "
                    f"Reduce quantity to {int(max_position_value / current_price)} or less."
                )
                logger.error(
                    f"POSITION SIZE LIMIT EXCEEDED: Order for {trading_order.quantity} shares of {trading_order.symbol} "
                    f"(${position_value:.2f}) exceeds expert {expert_instance.id} limit of ${max_position_value:.2f}"
                )
        
        return errors
    
    def _validate_expert_available_balance(self, trading_order: TradingOrder, transaction,
                                           expert_instance, current_price: float) -> List[str]:
        """
        Validate that order doesn't exceed expert's available virtual balance (defense-in-depth).

        A REDUCTION IS NEVER CHARGED TO THE AVAILABLE BALANCE. An order whose side is
        opposite to its transaction's is shrinking the position, so it FREES capital; the
        two branches below both ask "does this cost more than the expert has left?", which
        is a question about spending. Asking it of a trim always had the wrong shape -- a
        fully invested expert reports ~0 available, and the new-position branch refuses any
        order priced above that -- and the 2026-09-09 exposure clamp made it certain: with
        margin on the available balance is clamped to the account's stock headroom, which
        goes NEGATIVE once the account is past ``balance x margin_factor``, so EVERY
        quantity exceeds it. The paths that reach here as reductions are exactly the ones
        that fix that state: ``TransactionHelper``'s partial-close trim (comment "Partial
        close order (triggered by TP/SL cancel)"), a re-submitted wash-trade-locked close,
        and any dependent close order. Refusing them is refusing to de-risk.

        Args:
            trading_order: The order to validate
            transaction: The transaction associated with the order
            expert_instance: The expert instance
            current_price: Current market price

        Returns:
            List[str]: List of error messages (empty if valid)
        """
        errors = []

        # ``Transaction.side`` is the direction the POSITION points (BUY == long), the same
        # field ``_validate_account_exposure`` and ``_pending_stock_entry_notional`` read,
        # so all three agree about which orders reduce and which add.
        if transaction is not None and transaction.side != trading_order.side:
            logger.debug(
                f"Expert available-balance check skipped for order {trading_order.id} "
                f"({trading_order.symbol}): order side {trading_order.side} is opposite to "
                f"transaction {transaction.id} side {transaction.side}, so this order "
                f"REDUCES the position and spends no available balance."
            )
            return errors

        try:
            from ba2_common.core.instance_resolver import get_instance_resolver

            expert_interface = get_instance_resolver().get_expert_instance(transaction.expert_id)
            if not expert_interface:
                return errors
            
            # Check if adding to existing position
            is_adding_to_position = False
            entry_order = self._get_transaction_entry_order(transaction.id)
            if entry_order and entry_order.side == trading_order.side:
                is_adding_to_position = True

            if not is_adding_to_position:
                # New position - exclude this order's own WAITING transaction from used
                # balance, since it was already persisted before validation runs and
                # would otherwise be double-counted against itself.
                available_balance = expert_interface.get_available_balance(exclude_transaction_id=transaction.id)
                if available_balance is None:
                    # AN UNREADABLE BALANCE IS NOT A PASS. This used to ``return errors``
                    # with the list still empty, which every caller reads as "validated,
                    # no problems". ``TastyTradeAccount.get_balance()`` returns None on ANY
                    # exception, so one broker hiccup silently opened the gate. Same rule
                    # as the equity branch in _validate_position_size_limits below.
                    logger.error(
                        f"EXPERT BALANCE VALIDATION CANNOT RUN for {trading_order.symbol}: "
                        f"expert {expert_instance.id} published no available balance "
                        f"(get_available_balance() returned None). Rejecting the order "
                        f"rather than treating an unrun risk check as passed."
                    )
                    errors.append(
                        f"Cannot validate the expert's available balance: it is unavailable "
                        f"for expert {expert_instance.id}. Refusing the order rather than "
                        f"skipping the check."
                    )
                    return errors

                # New position - check if order value exceeds available balance
                order_value = current_price * trading_order.quantity
                if order_value > available_balance:
                    errors.append(
                        f"Order value ${order_value:.2f} exceeds expert's available balance ${available_balance:.2f}. "
                        f"Close existing positions or increase virtual equity percentage to allow this trade."
                    )
                    logger.error(
                        f"EXPERT BALANCE EXCEEDED: Order for {trading_order.quantity} shares of {trading_order.symbol} "
                        f"(${order_value:.2f}) exceeds expert {expert_instance.id} available balance ${available_balance:.2f}"
                    )
            else:
                # Adding to position - check if additional value exceeds available balance
                available_balance = expert_interface.get_available_balance()
                if available_balance is None:
                    # Same rule as the new-position branch above: the add-to-position path
                    # has its own balance read and its own bare ``return errors``, so
                    # fixing only one of them leaves the gate open for every top-up.
                    logger.error(
                        f"EXPERT BALANCE VALIDATION CANNOT RUN for {trading_order.symbol} "
                        f"(adding to an existing position): expert {expert_instance.id} "
                        f"published no available balance. Rejecting the order rather than "
                        f"treating an unrun risk check as passed."
                    )
                    errors.append(
                        f"Cannot validate the expert's available balance before adding to "
                        f"the {trading_order.symbol} position: it is unavailable for expert "
                        f"{expert_instance.id}. Refusing the order rather than skipping "
                        f"the check."
                    )
                    return errors

                additional_value = trading_order.quantity * current_price
                if additional_value > available_balance:
                    errors.append(
                        f"Adding ${additional_value:.2f} exceeds expert's available balance ${available_balance:.2f}. "
                        f"Close existing positions or increase virtual equity percentage."
                    )
                    logger.error(
                        f"EXPERT BALANCE EXCEEDED: Adding {trading_order.quantity} shares of {trading_order.symbol} "
                        f"(${additional_value:.2f}) exceeds expert {expert_instance.id} available balance ${available_balance:.2f}"
                    )
        except Exception as balance_error:
            # Same rule as _validate_position_size_limits: an exception inside a risk
            # control must not be reported to the caller as "validation passed".
            logger.error(
                f"EXPERT BALANCE VALIDATION FAILED TO RUN for {trading_order.symbol} "
                f"on account {self.id}: {balance_error}",
                exc_info=True,
            )
            errors.append(
                f"Expert available-balance validation could not be completed "
                f"({type(balance_error).__name__}: {balance_error}). Refusing the order "
                f"rather than treating an unrun risk check as passed."
            )

        return errors

    def _validate_position_size_limits(self, trading_order: TradingOrder) -> List[str]:
        """
        Validate that the order respects expert position size limits (defense-in-depth).
        
        This provides a safety check at the account interface level to prevent any code path
        from bypassing position size limits set in expert settings.
        
        Args:
            trading_order: The TradingOrder object to validate
            
        Returns:
            List[str]: List of validation error messages (empty if valid)
        """
        errors = []
        
        try:
            # Get the transaction to find the expert_id
            from ba2_common.core.db import get_instance
            from ba2_common.core.models import Transaction, ExpertInstance
            
            transaction = get_instance(Transaction, trading_order.transaction_id)
            if not transaction or not transaction.expert_id:
                # No expert associated - skip expert-specific validation
                return errors
            
            # Get the expert instance
            expert_instance = get_instance(ExpertInstance, transaction.expert_id)
            if not expert_instance:
                logger.warning(f"Expert instance {transaction.expert_id} not found for transaction {transaction.id}")
                return errors
            
            # Get the position-size cap the SAME way the classic risk manager does
            # (TradeRiskManagement.py): resolve the LIVE expert instance through the injected
            # InstanceResolver (the seam every other cross-package reader of this setting uses —
            # see _validate_expert_available_balance below), then read the setting through
            # get_setting_with_interface_default so a stored value wins but an UNSTORED one
            # falls back to the expert class's DECLARED default instead of skipping the check.
            #
            # BUG THIS REPLACES (found 2026-09-29): the old code loaded ONLY the raw DB rows via
            # ``_get_expert_settings_for_validation`` and did ``settings.get(key)`` with no
            # fallback, so an expert instance with no stored row for this key skipped this
            # defense-in-depth gate entirely while the classic RM (which always reads through
            # get_setting_with_interface_default) applied the declared 10% -- a gate that was a
            # silent no-op for exactly the experts most likely to rely on it (bypass experts,
            # e.g. FactorRanker, which have no risk manager of their own).
            from ba2_common.core.instance_resolver import get_instance_resolver

            expert = get_instance_resolver().get_expert_instance(expert_instance.id)
            if not expert:
                # UNRESOLVABLE EXPERT TYPE IS NOT A PASS, same rule as every other "cannot
                # validate" branch in this method: report it loudly and refuse the order rather
                # than silently skipping the cap.
                logger.error(
                    f"POSITION SIZE VALIDATION CANNOT RUN for {trading_order.symbol}: expert "
                    f"instance {expert_instance.id} (type {expert_instance.expert!r}) could not "
                    f"be resolved to a live expert via the InstanceResolver. Rejecting the order "
                    f"rather than treating an unrun risk check as passed."
                )
                errors.append(
                    f"Cannot validate position size limits: expert type "
                    f"{expert_instance.expert!r} (instance {expert_instance.id}) could not be "
                    f"resolved. Refusing the order rather than skipping the check."
                )
                return errors

            max_position_pct = expert.get_setting_with_interface_default(
                "max_virtual_equity_per_instrument_percent", log_warning=False)
            if max_position_pct is None:
                # Setting not defined - skip validation
                return errors
            
            # Calculate expert's virtual equity.
            #
            # READ EQUITY THROUGH THE TYPED SEAM, never off get_account_info(). That
            # return value is BROKER-SHAPED: a pydantic TradeAccount on Alpaca, a plain
            # dict on IBKR/TastyTrade, {} on auth failure. `float(account_info.equity)`
            # therefore raised AttributeError for every dict-shaped broker, the broad
            # `except Exception` below swallowed it, and BOTH guards -- the
            # per-instrument cap AND the expert virtual-balance check below -- silently
            # returned "no problems". get_account_snapshot() is the broker-agnostic
            # seam that exists for exactly this (same fix as TradeActions.py Task 34).
            snapshot = self.get_account_snapshot()
            account_equity = snapshot.equity
            if account_equity is None:
                # REFUSE TO VALIDATE, do not pass. `None` means the broker published no
                # equity at all -- there is no denominator, so the cap cannot be
                # checked. Reporting that as success is what made this bug invisible.
                logger.error(
                    f"POSITION SIZE VALIDATION CANNOT RUN for {trading_order.symbol}: "
                    f"account {self.id} published no equity "
                    f"({self.__class__.__name__}.get_account_snapshot().equity is None). "
                    f"Rejecting the order rather than treating an unrun risk check as passed."
                )
                errors.append(
                    f"Cannot validate position size limits: account equity is unavailable "
                    f"from {self.__class__.__name__}. Refusing the order rather than "
                    f"skipping the check."
                )
                return errors

            account_equity = float(account_equity)

            # The cap is a percent of the TRADABLE balance (margin design 2026-09-08):
            # equity x the account's effective factor. Scaled, not replaced, on purpose --
            # the backtest account's get_balance() is spendable cash by design while its
            # snapshot equity is deployed equity, so swapping the denominator would change
            # every backtest. With margin off this multiplies by 1.0 and reads nothing.
            # The factor comes from the snapshot ALREADY taken above: multiplier and
            # equity are then the same broker instant, and TastyTrade (whose snapshot is
            # an uncached REST call) pays for one round trip here, not two.
            try:
                account_equity *= self.effective_margin_factor_from(snapshot)
            except Exception as e:
                logger.error(
                    f"POSITION SIZE VALIDATION CANNOT RUN for {trading_order.symbol}: "
                    f"account {self.id} margin factor unavailable ({e}). Rejecting the "
                    f"order rather than treating an unrun risk check as passed.", exc_info=True)
                errors.append(
                    f"Cannot validate position size limits: margin factor is unavailable "
                    f"from {self.__class__.__name__} ({e}). Refusing the order rather than "
                    f"skipping the check.")
                return errors

            virtual_equity_pct = expert_instance.virtual_equity_pct
            virtual_equity = account_equity * (virtual_equity_pct / 100.0)
            
            # Get current price
            current_price = self.get_instrument_current_price(trading_order.symbol)
            if current_price is None or current_price <= 0:
                # NO PRICE MEANS NEITHER GATE RAN. Both the per-instrument cap and the
                # expert available-balance check below are priced off this quote, so a
                # bare ``return errors`` here skipped BOTH of them and reported the order
                # as validated -- on a MARKET order that already carries a transaction_id,
                # i.e. one that is about to be sent. Same rule as the equity branch above.
                #
                # ``is None`` ALONE WAS TOO NARROW. A quote of exactly 0.0 is not a
                # price; it is a broker or feed that answered with nothing usable, and
                # ReadOnlyAccountInterface.get_instrument_current_price passes it
                # straight through (it only rejects ``None`` before caching). Every
                # number downstream is then zero -- ``position_value`` AND
                # ``order_value`` are ``current_price * quantity`` -- so ``0.0 > cap``
                # and ``0.0 > available_balance`` are both False and BOTH gates pass an
                # order of any size. A negative quote is worse still: the comparison is
                # then satisfied *more* the larger the order gets.
                #
                # The guard is on the PRICE and on nothing else. A zero quantity, a
                # zero position value, a zero cap and a measured $0 equity are all
                # legitimate answers and must keep flowing through to the ordinary
                # "exceeds" message (tests: TestAZeroQuoteIsNotAPrice inverses).
                logger.error(
                    f"POSITION SIZE VALIDATION CANNOT RUN for {trading_order.symbol} on "
                    f"account {self.id}: no usable current price is available "
                    f"({self.__class__.__name__}.get_instrument_current_price returned "
                    f"{current_price!r}), "
                    f"so neither the per-instrument cap nor the expert balance check could be "
                    f"priced. Rejecting the order rather than treating an unrun risk check "
                    f"as passed."
                )
                errors.append(
                    f"position-size validation could not run: no price for "
                    f"{trading_order.symbol} that can be used for sizing "
                    f"(got {current_price!r}). Refusing the order rather than skipping "
                    f"the check."
                )
                return errors

            # Validate position size limits -- against the cap the risk manager sized with
            # (regime overlay included: ``expert`` carries its settings).
            position_size_errors = self._validate_single_position_size(
                trading_order, transaction, expert_instance,
                current_price, max_position_pct, virtual_equity, expert=expert
            )
            errors.extend(position_size_errors)

            # Validate expert available balance (defense-in-depth) -- but NOT for a
            # ``bypasses_classic_rm`` expert (e.g. FactorRanker). That guard models the
            # CLASSIC RM's world: one order at a time, each spending down a REMAINING
            # cash-like balance (``get_available_balance``, itself CASH-based -- see
            # get_virtual_balance's "finding 6" docstring). A bypass expert instead submits
            # a whole basket in one rebalance, every order sized off the SAME equity
            # snapshot taken up front (get_virtual_equity) -- so the very first buy in that
            # basket already "spends" the cash-based balance toward zero (or negative) for
            # every order after it, on a metric the bypass sizer never consulted in the
            # first place. Discovered 2026-09-29 when fixing the per-instrument cap default
            # (below) stopped an unset cap from ALSO silently skipping this unrelated guard
            # for every FactorRanker instance -- exposing that FactorRanker's own rebalance
            # ADDs were being refused by a check built for a different execution model. The
            # per-instrument cap above still runs unconditionally: it is a stateless,
            # single-order check and stays meaningful. This mirrors
            # ``get_expert_properties()['uses_risk_manager']`` / the daily engine's routing
            # of bypass experts around TradeRiskManagement and TradeActionEvaluator entirely.
            if getattr(expert, "bypasses_classic_rm", False):
                logger.debug(
                    f"Expert available-balance check skipped for order {trading_order.id} "
                    f"({trading_order.symbol}): expert {expert_instance.id} "
                    f"({expert_instance.expert}) bypasses the classic RM and sizes its own "
                    f"basket off one equity snapshot, not a sequentially-spent balance."
                )
            else:
                balance_errors = self._validate_expert_available_balance(
                    trading_order, transaction, expert_instance, current_price
                )
                errors.extend(balance_errors)
                
        except Exception as e:
            # A CRASH IN A RISK CONTROL IS NOT A PASS. This used to log a warning and
            # return an empty list, which every caller reads as "no problems found" --
            # so an AttributeError here was indistinguishable from a clean validation
            # and disabled the position-size cap for a whole broker without a single
            # failing test. An unrun check is reported as a failure to validate.
            logger.error(
                f"POSITION SIZE VALIDATION FAILED TO RUN for {trading_order.symbol} "
                f"on account {self.id}: {e}",
                exc_info=True,
            )
            errors.append(
                f"Position size validation could not be completed "
                f"({type(e).__name__}: {e}). Refusing the order rather than treating "
                f"an unrun risk check as passed."
            )

        return errors

    @abstractmethod
    def cancel_order(self, order_id: str) -> Any:
        """
        Cancel an existing order by order ID.
        
        Args:
            order_id (str): The unique identifier of the order to cancel
        
        Returns:
            Any: True if cancellation was successful, False or raises exception if failed
        """
        pass
    
    @abstractmethod
    def modify_order(self, order_id: str) -> Any:
        """
        Modify an existing order by order ID.
        
        Args:
            order_id (str): The unique identifier of the order to cancel
        
        Returns:
            Any: True if modification was successful, False or raises exception if failed
        """
        pass


    def _update_broker_tp_order(self, tp_order: TradingOrder, new_tp_price: float) -> Any:
        """
        Update an already-submitted broker TP order with a new price.
        
        Called when a TP order is already OPEN at the broker (has broker_order_id) and 
        needs to be updated to a new price. Override to implement broker-specific logic
        like cancel+replace or direct order modification.
        
        Default implementation raises NotImplementedError - brokers must override if they
        support updating live orders.
        
        Args:
            tp_order: The TP order TradingOrder object (with broker_order_id set)
            new_tp_price: The new take profit price
            
        Returns:
            Any: Any broker-specific result (optional)
            
        Raises:
            NotImplementedError: If broker doesn't support updating live orders
        """
        raise NotImplementedError(
            f"Broker {self.__class__.__name__} does not support updating live TP orders. "
            f"Must implement _update_broker_tp_order() to support manual TP/SL updates."
        )

    def _update_broker_sl_order(self, sl_order: TradingOrder, new_sl_price: float) -> Any:
        """
        Update an already-submitted broker SL order with a new price.
        
        Called when a SL order is already OPEN at the broker (has broker_order_id) and 
        needs to be updated to a new price. Override to implement broker-specific logic
        like cancel+replace or direct order modification.
        
        Default implementation raises NotImplementedError - brokers must override if they
        support updating live orders.
        
        Args:
            sl_order: The SL order TradingOrder object (with broker_order_id set)
            new_sl_price: The new stop loss price
            
        Returns:
            Any: Any broker-specific result (optional)
            
        Raises:
            NotImplementedError: If broker doesn't support updating live orders
        """
        raise NotImplementedError(
            f"Broker {self.__class__.__name__} does not support updating live SL orders. "
            f"Must implement _update_broker_sl_order() to support manual TP/SL updates."
        )
    
    @abstractmethod
    def adjust_tp(self, transaction: Transaction, new_tp_price: float, source: str = "") -> bool:
        """Adjust take profit for a transaction. Must be implemented by each broker."""
        pass
    
    @abstractmethod
    def adjust_sl(self, transaction: Transaction, new_sl_price: float, source: str = "") -> bool:
        """Adjust stop loss for a transaction. Must be implemented by each broker."""
        pass
    
    @abstractmethod
    def adjust_tp_sl(self, transaction: Transaction, new_tp_price: float | None = None, new_sl_price: float | None = None, source: str = "") -> bool:
        """Adjust take profit and/or stop loss for a transaction. Must be implemented by each broker."""
        pass

    def _replace_order_with_stop_limit(self, existing_order: TradingOrder, tp_price: float, sl_price: float) -> TradingOrder:
        """
        Replace an existing TP or SL order with a STOP_LIMIT order containing both TP and SL.
        
        This is the critical method for Alpaca's constraint of allowing only one opposite-direction order.
        When setting both TP and SL together, or when adding TP to existing SL (or vice versa),
        we need to replace the single existing order with a STOP_LIMIT that has both prices.
        
        Args:
            existing_order: The existing TP or SL order to replace
            tp_price: The take profit (limit) price
            sl_price: The stop loss (trigger) price
            
        Returns:
            The new STOP_LIMIT order with both TP and SL
        """
        logger.warning(f"Broker {self.__class__.__name__} does not implement _replace_order_with_stop_limit, using cancel and recreate")
        
        # Fallback: cancel old order and create new one
        try:
            if existing_order.broker_order_id:
                self.cancel_order(existing_order.broker_order_id)
        except Exception as e:
            logger.error(f"Error canceling old order {existing_order.id}: {e}")
        
        # Create new STOP_LIMIT order
        from ba2_common.core.db import get_instance
        transaction = get_instance(Transaction, existing_order.transaction_id)
        entry_order = get_instance(TradingOrder, transaction.entry_order_id)
        
        # Validate entry order has valid quantity
        if not entry_order or not entry_order.quantity or entry_order.quantity <= 0:
            raise ValueError(f"Cannot create STOP_LIMIT order: entry order has invalid quantity {entry_order.quantity if entry_order else 'None'}")
        
        # Determine correct side and type
        if entry_order.side == OrderDirection.BUY:
            order_type = OrderType.SELL_STOP_LIMIT
            side = OrderDirection.SELL
        else:
            order_type = OrderType.BUY_STOP_LIMIT
            side = OrderDirection.BUY
        
        # Create new order
        stop_limit_order = TradingOrder(
            account_id=self.id,
            symbol=entry_order.symbol,
            quantity=entry_order.quantity,
            side=side,
            order_type=order_type,
            stop_price=sl_price,
            limit_price=tp_price,
            transaction_id=transaction.id,
            status=OrderStatus.PENDING,
            depends_on_order=entry_order.id,
            depends_order_status_trigger=OrderStatus.FILLED,
            expert_recommendation_id=entry_order.expert_recommendation_id,
            open_type=OrderOpenType.AUTOMATIC,
            comment=f"TP/SL replacement for order {entry_order.id}",
            created_at=datetime.now(timezone.utc)
        )
        
        add_instance(stop_limit_order)
        self.submit_order(stop_limit_order)
        
        return stop_limit_order


    # refresh_positions, refresh_orders, and refresh_transactions are inherited from ReadOnlyAccountInterface

    async def close_transaction_async(self, transaction_id: int) -> dict:
        """
        Close a transaction asynchronously by:
        1. For unfilled orders: Cancel them at broker and delete WAITING_TRIGGER orders from DB
        2. For filled positions: Check if there's already a pending close order
           - If the close order is dead (terminal and never filled: ERROR, REJECTED,
             CANCELED, EXPIRED, ...): Retry submitting a fresh one
           - If the close order is live or filled: Do nothing (log it)
           - If no close order exists: Create and submit a new closing order
        3. Refresh orders from broker
        4. Refresh transactions to update status
        
        This method handles both initial close and retry close operations.
        This async version prevents UI blocking during broker operations.
        
        Args:
            transaction_id: The transaction ID to close
            
        Returns:
            dict: Result containing:
                - success: bool
                - message: str (user-friendly message)
                - canceled_count: int (orders canceled)
                - deleted_count: int (orders deleted)
                - close_order_id: int (closing order ID if created/retried)
        """
        import asyncio
        
        # Get transaction details for logging
        transaction = get_instance(Transaction, transaction_id)
        if transaction:
            open_date_str = transaction.open_date.strftime('%Y-%m-%d %H:%M:%S') if transaction.open_date else 'N/A'
            logger.info(f"Closing transaction {transaction_id} - Account: {self.id}, Symbol: {transaction.symbol}, Opened: {open_date_str}")
        else:
            logger.warning(f"Closing transaction {transaction_id} - Account: {self.id}, transaction not found in database")
        
        # Run the synchronous close_transaction in a thread pool to avoid blocking
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, self.close_transaction, transaction_id)
        
        # After closing, refresh orders from broker to get latest status
        if result['success']:
            logger.info(f"Refreshing orders from broker after close transaction {transaction_id}")
            await loop.run_in_executor(None, self.refresh_orders)
            
            # Then refresh transactions to update transaction status
            logger.info(f"Refreshing transactions after close transaction {transaction_id}")
            await loop.run_in_executor(None, self.refresh_transactions)
        
        return result
    
    def _can_hold_options(self) -> bool:
        """Whether this account can hold options at all.

        ``isinstance(account, OptionsAccountInterface)`` is the capability test the mixin's
        own docstring prescribes, given the concrete brokers combine the two
        (``AlpacaAccount(AccountInterface, OptionsAccountInterface)``) and the equity-only
        ones do not (``IBKRAccount``, ``TastyTradeAccount``).

        Wrapped in a named method for two reasons: the import must be function-local (a
        module-level one between two mixins that concrete classes combine is a cycle waiting
        to happen), and the cover guard below reads better asking a question than performing
        an isinstance.
        """
        from ba2_common.core.interfaces.OptionsAccountInterface import (
            OptionsAccountInterface,
        )
        return isinstance(self, OptionsAccountInterface)

    def cover_refusal_for_equity_sale(
        self, symbol: str, quantity: float, *, action: str,
        except_transaction_id: Optional[int] = None,
        order_noun: str = "close order",
    ) -> Optional[str]:
        """Why selling ``quantity`` shares of ``symbol`` must not happen — or ``None``.

        SEAM 1 / OPT-L1, THE EXIT HALF, and the single place that decides it. Seam 1
        stopped the wrong-INSTRUMENT order: an OPTION transaction can no longer be closed
        or adjusted through the equity path, and options no longer enter the allocation
        plan. It did NOT stop this. A "set AAPL to 0%" allocation run walks the EQUITY
        transactions for AAPL and closes each one; every one of those is a perfectly valid
        equity close, so nothing else refuses it — and the shares collateralising an open
        short call are sold, leaving that call NAKED with the option's own legs untouched
        and every guard reporting success. A "set AAPL to 50%" run reaches the same damage
        through ``TransactionHelper.adjust_quantity_with_tpsl``.

        ONE FUNCTION FOR BOTH SEAMS. The close path and the trim path ask an identical
        question about identical state, and two copies of this comparison would drift —
        which is how the trim path came to be the unguarded one in the first place. The
        callers differ only in the words: ``action`` names what is being attempted
        ("closing transaction 42") and ``order_noun`` what will not now be written.

        THE ARITHMETIC, and the netting that was missing. ``held`` is what the broker
        reports RIGHT NOW; ``working`` is what this account has already committed to sell
        and not yet sold; ``pledged`` is what open short calls can call away:

            held − working − quantity  <  pledged   ->  REFUSE

        Without ``working``, each leg of a multi-lot close compared its own size against
        the same untouched ``held``: 200 shares held as two 100-share lots with 100
        pledged admitted BOTH closes, and on the DEFERRED branch (a cancelled TP/SL, so
        the close is written PENDING and nothing reaches the broker) that is deterministic
        rather than a race — ``get_positions()`` cannot decrement between iterations.
        Netting it in at the SEAM rather than tallying it through the loop is what makes
        the answer right for every caller rather than for one: the UI close button,
        TradeManager, Smart-RM and a second allocation runner all see the same committed
        sells, and so does a close left PENDING by an EARLIER run, which no per-run tally
        could know about. A tally would also have to be threaded through ``_close_symbol``
        and ``_adjust_symbol`` and kept in step between them — the same duplication this
        function exists to remove.

        ``except_transaction_id`` IS FOR THE CLOSE SEAM ONLY, and the TRIM SEAM MUST NOT
        PASS IT. A CLOSE disposes of the transaction's WHOLE net open quantity, so a sale
        already staged on it and the sale being proposed are two readings of the SAME
        inventory: the second is a RETRY, not an addition, and counting the first would
        make a re-issued close refuse itself for as long as the earlier row stayed
        unfilled, with no action an operator could take to clear it. ``close_transaction``
        also cancels that transaction's own legs on the way (that is what
        ``last_broker_canceled_order_id`` is for).

        None of that holds for ``TransactionHelper.adjust_quantity_with_tpsl``. Every trim
        stages an ADDITIONAL partial sale and writes ``transaction.quantity`` DOWN, so the
        next trim sizes itself against the reduced figure and its own earlier slices are
        the very rows the netting needs to see; and the trim's cancel step touches
        ``get_active_tpsl_orders`` — TP/SL/OCO legs — not a partial-close MARKET row it
        submitted with no leg to trigger off. Excluding there let two −50 trims of a
        150-share holding with 100 pledged BOTH through (the second saw working = 0
        instead of 50) and committed 100 shares to be sold, leaving 50 against a 100-share
        pledge: NAKED, by the guard meant to prevent it. The trim therefore passes
        ``except_transaction_id=None``.

        See :meth:`OptionsAccountInterface.equity_shares_working_to_sell` for what counts,
        what does not (a resting protective leg — a recorded gap, with its reason), and
        why nothing else is excluded.

        THREE TRI-STATE INPUTS, AND EVERY ``None`` IS A REFUSAL. An unreadable option book
        is not an empty one; ``get_positions()`` returning ``None`` is a FETCH FAILURE and
        not a flat account (the conflation that force-closed 8 real transactions on
        2026-07-03); an order row that will not say how many shares it will sell is not a
        row selling none. Each unknown names a DIFFERENT system to repair — the OPTION
        BOOK, the POSITION FEED, the WORKING ORDER BOOK — because sending an operator to
        the wrong one costs an afternoon.

        A RESULT STRING, NOT A RAISE. Both callers report operational outcomes as data
        (``close_transaction`` copies ``success``/``message`` straight through; the trim
        path's whole body sits inside a ``try`` whose handler would flatten a raise into
        ``Error: ...`` and lose the reason), so the refusal is returned and each caller
        wraps it in its own convention.

        Asked ONLY of an account that CAN hold options — one that cannot has nothing
        pledged by construction and must not pay for a book read to be told so — and only
        for a positive quantity. The position feed and the working-order book are touched
        ONLY once a pledge is known to exist: on a live broker each is a round trip, and
        an account with no short calls must not pay for them on every equity close.
        """
        if quantity is None or quantity <= 0 or not self._can_hold_options():
            return None

        pledged = self.shares_pledged_to_short_calls(symbol)
        if pledged is None:
            return (
                f"{PLEDGED_COVER_REFUSAL}: how many {symbol} shares are pledged as cover "
                f"for open short calls could not be measured — "
                f"shares_pledged_to_short_calls() returned UNKNOWN, i.e. the OPTION BOOK "
                f"did not answer (the logged error above names the unreadable row). "
                f"Selling the {quantity:g} {symbol} share(s) that {action} would sell "
                f"could therefore strip an open short call of its cover, and an "
                f"unmeasurable pledge must not be read as 'nothing is pledged'. "
                f"No {order_noun} was created. Repair the option order book and retry — "
                f"this is NOT a shortfall and closing a position will not clear it.")
        if pledged <= 0:
            return None
        # AS-TRADED shares (contracts x 100) -> this account's equity-book unit, which is
        # what ``held``/``working``/``quantity`` below count in (identity live; a
        # split-adjusted backtest book, see OptionsAccountInterface.equity_shares_per_option_share;
        # a call written before a split counts in ITS basis: pledged_shares_in_equity_units).
        pledged = self.pledged_shares_in_equity_units(symbol, pledged)

        held = self.held_shares_for_cover(symbol)
        if held is None:
            return (
                f"{PLEDGED_COVER_REFUSAL}: {pledged} {symbol} share(s) are pledged as "
                f"cover for open short calls, but how many this account actually holds "
                f"could not be measured — held_shares_for_cover() returned UNKNOWN, i.e. "
                f"the POSITION FEED did not answer (the logged error above names the "
                f"fetch or the row that failed). Whether {action}, which would sell "
                f"{quantity:g} share(s), would leave those calls naked is therefore "
                f"unknown. No {order_noun} was created. Repair the position feed and "
                f"retry.")

        working = self.equity_shares_working_to_sell(
            symbol, except_transaction_id=except_transaction_id)
        if working is None:
            return (
                f"{PLEDGED_COVER_REFUSAL}: {pledged} {symbol} share(s) are pledged as "
                f"cover for open short calls, but how many are ALREADY committed to be "
                f"sold could not be measured — equity_shares_working_to_sell() returned "
                f"UNKNOWN, i.e. a working {symbol} SELL row does not report a usable size "
                f"(the logged error above names it). Whether {action}, which "
                f"would sell {quantity:g} more share(s), would leave those calls naked is "
                f"therefore unknown. No {order_noun} was created. Repair that order row "
                f"and retry.")

        remaining = held - working - quantity
        if remaining >= pledged:
            return None

        already = ("" if working <= 0 else
                   f" (another {working:g} share(s) are already committed to be sold by "
                   f"orders working now, and they leave too)")
        free = max(0, held - working - pledged)
        remedy = (f"Buy back (or let expire) the short call to release its cover, "
                  f"or sell only the {free:g} unpledged share(s)." if working <= 0 else
                  f"Buy back (or let expire) the short call to release its cover, cancel "
                  f"the {working:g} share(s) already working, or sell only the {free:g} "
                  f"share(s) that are neither pledged nor already committed.")
        return (
            f"{PLEDGED_COVER_REFUSAL}: {action} would sell {quantity:g} {symbol} "
            f"share(s), leaving {remaining:g} of the {held} this account holds"
            f"{already} — but {pledged} are pledged as cover for open short calls, so "
            f"that is short by {pledged - remaining:g} share(s) and would leave a written "
            f"call NAKED. No {order_noun} was created. {remedy}")

    def submit_close_order_for_transaction(
        self,
        transaction: "Transaction",
        last_broker_canceled_order_id: Optional[int] = None,
    ) -> dict:
        """
        Create and submit (or defer) a market close order for a transaction.

        If ``last_broker_canceled_order_id`` is provided, the close order is
        created as PENDING with a dependency on that order reaching CANCELED
        status.  This prevents "insufficient qty" errors that occur when Alpaca
        still holds shares against a just-canceled TP/SL OCO order.

        If no dependency is needed the order is submitted to the broker
        immediately (``is_closing_order=True`` bypasses the opposite-position entry check).

        TWO REFUSALS LIVE HERE, and they answer to different conventions — see each
        one's comment for why. An OPTION transaction RAISES (a caller error: wrong
        instrument, wrong API). A SELL that would take an equity position below the
        shares pledged as cover for an open short call comes back as
        ``{"success": False, ...}`` carrying ``PLEDGED_COVER_REFUSAL`` (an operational
        outcome, like "already flat"). Both refuse BEFORE any order row is written.

        Returns a dict with keys: success, message, close_order_id.
        """
        # SEAM 1 / OPT-L3 — an OPTION transaction must never be closed through the EQUITY path.
        #
        # An option Transaction's `symbol` is deliberately the UNDERLYING ticker
        # (OptionsAccountInterface._record_option_intent_on_transaction), and
        # get_current_open_qty() returns a CONTRACT count. Building a TradingOrder from
        # those two fields with asset_class at its EQUITY default therefore submits N
        # SHARES of the underlying for N CONTRACTS -- a different instrument, off by the
        # contract multiplier, and it never flattens the option leg.
        #
        # We REFUSE rather than route to close_option_position: routing would make the
        # generic equity path quietly become an option path, hiding the asset class one
        # layer further up, which is the defect being fixed.
        if transaction.asset_class == AssetClass.OPTION:
            raise ValueError(
                f"Transaction {transaction.id} is an OPTION position (underlying "
                f"{transaction.symbol}). submit_close_order_for_transaction builds an "
                f"EQUITY order from transaction.symbol and a CONTRACT count, which would "
                f"submit shares of {transaction.symbol} and leave the option open. "
                f"No close order was created. "
                f"Use close_option_position() / the close_option action instead."
            )

        from ba2_common.core.db import add_instance
        from ba2_common.core.types import OrderDirection, OrderType

        close_side = OrderDirection.SELL if transaction.side == OrderDirection.BUY else OrderDirection.BUY

        # SIZE THE CLOSE OFF WHAT WE MEASURED, AND NOTHING ELSE.
        #
        # This was ``abs(get_current_open_qty()) or transaction.quantity``. A net of zero
        # is a MEASURED answer -- "the book is flat" -- but ``or`` cannot tell that from
        # "unknown", so it fell through to ``transaction.quantity``: the quantity that was
        # ORDERED, which after a partial exit / external close / assignment no longer
        # describes anything the account holds. The close then acted on a number it never
        # measured. On a long-only cash account Alpaca rejects it (40310000) instead of
        # opening a short, which is luck, not a safeguard.
        net = abs(transaction.get_current_open_qty())
        if net <= 0:
            logger.info(
                f"submit_close_order_for_transaction: transaction {transaction.id} "
                f"({transaction.symbol}) has a net open quantity of {net}; already flat, "
                f"nothing to close. NOT falling back to the ordered quantity "
                f"({transaction.quantity})."
            )
            return {
                "success": True,
                "message": (
                    f"{transaction.symbol} transaction {transaction.id} is already flat "
                    f"(net open quantity 0) — nothing to close"
                ),
                "close_order_id": None,
            }
        current_qty = net

        # SEAM 1 / OPT-L1, THE EXIT HALF — never sell shares that are already COVER.
        #
        # The decision itself, its arithmetic and the reasoning behind every branch live in
        # ``cover_refusal_for_equity_sale``, which the partial-TRIM seam
        # (``TransactionHelper.adjust_quantity_with_tpsl``) consults with the same call:
        # the two paths sell the same shares out from under the same short calls, and two
        # copies of the comparison would drift.
        #
        # Asked only on a SELL. Closing a SHORT equity position BUYS shares back, which can
        # only ADD cover; refusing that would strand a short nobody can flatten, which is
        # strictly worse than the naked call it does not prevent.
        #
        # WHY A RESULT DICT AND NOT A ``raise``, given the asset-class guard above raises.
        # That one is a CALLER ERROR: no argument and no account state could make
        # "close an option through the equity path" the right call, there is a named
        # alternative (``close_option_position``), and raising is the only way to stop a
        # caller that ignores the result. This is an operational OUTCOME about the account's
        # state — the caller used the right API on the right instrument and the answer is
        # "not these shares, not right now" — which is the shape of the two dict returns this
        # method already has: the "already flat" return just above and the "Failed to submit
        # closing order" return below. ``close_transaction`` copies ``success``/``message``
        # straight through, so the reason reaches the operator verbatim, whereas a raise there
        # is re-wrapped by its outer handler as ``Error: <str>`` with a stack trace — a
        # routine, expected, self-clearing refusal dressed as a crash. The allocation runner
        # (``portfolio_allocation_service._close_one_transaction``) treats a raise and a
        # falsy ``success`` identically, so nothing is lost in safety either way.
        if close_side == OrderDirection.SELL:
            refusal = self.cover_refusal_for_equity_sale(
                transaction.symbol, current_qty,
                action=f"closing transaction {transaction.id}",
                except_transaction_id=transaction.id,
                order_noun="close order")
            if refusal:
                logger.error(f"submit_close_order_for_transaction: {refusal}")
                return {"success": False, "message": refusal, "close_order_id": None}

        close_order = TradingOrder(
            account_id=self.id,
            symbol=transaction.symbol,
            quantity=current_qty,
            side=close_side,
            order_type=OrderType.MARKET,
            transaction_id=transaction.id,
            comment=f'Closing position for transaction {transaction.id}',
        )

        if last_broker_canceled_order_id:
            # WAITING_TRIGGER, NOT PENDING. This close is a DEPENDENT order -- it must not reach
            # the broker until the resting stop it is chained on is confirmed CANCELED, or the
            # account would hold a resting stop and a market sell on the same shares (the
            # 40310000 wash-trade rejection). Every other dependent leg in this codebase is
            # written WAITING_TRIGGER (TransactionHelper: ``WAITING_TRIGGER if trigger_order_id
            # else PENDING``), and the ONLY thing that ever promotes a dependent order is
            # TradeManager's scanner, which selects ``status == WAITING_TRIGGER``. Written
            # PENDING, this order was invisible to it: found live 2026-09-06 after a batch
            # close left four "Closing position for transaction N" orders PENDING with
            # broker_order_id NULL, their transactions stuck CLOSING, and no path that would
            # ever submit them. classify_waiting_trigger checks the trigger match first, so
            # parent CANCELED with trigger CANCELED resolves to "submit" as soon as the row is
            # the status the scanner looks for.
            close_order.status = OrderStatus.WAITING_TRIGGER
            close_order.depends_on_order = last_broker_canceled_order_id
            close_order.depends_order_status_trigger = OrderStatus.CANCELED
            order_id = add_instance(close_order, expunge_after_flush=True)
            logger.info(
                f"submit_close_order_for_transaction: created deferred close order {order_id} "
                f"for {transaction.symbol} — depends on order {last_broker_canceled_order_id} "
                f"reaching CANCELED"
            )
            from ba2_common.core.utils import log_close_order_activity
            log_close_order_activity(
                transaction=transaction,
                account_id=self.id,
                success=True,
                close_order_id=order_id,
                quantity=current_qty,
                side=close_side,
            )
            return {
                "success": True,
                "message": (
                    f"Close order queued for {transaction.symbol} — "
                    f"will submit once TP/SL cancellation is confirmed"
                ),
                "close_order_id": order_id,
            }
        else:
            submitted = self.submit_order(close_order, is_closing_order=True)
            if submitted:
                close_order_id = submitted.id if hasattr(submitted, 'id') else None
                logger.info(
                    f"submit_close_order_for_transaction: submitted close order {close_order_id} "
                    f"for {transaction.symbol}"
                )
                from ba2_common.core.utils import log_close_order_activity
                log_close_order_activity(
                    transaction=transaction,
                    account_id=self.id,
                    success=True,
                    close_order_id=close_order_id,
                    quantity=current_qty,
                    side=close_side,
                )
                return {"success": True, "message": f"Closing order submitted for {transaction.symbol}", "close_order_id": close_order_id}
            else:
                logger.error(f"submit_close_order_for_transaction: submission failed for {transaction.symbol}")
                from ba2_common.core.utils import log_close_order_activity
                log_close_order_activity(
                    transaction=transaction,
                    account_id=self.id,
                    success=False,
                    error_message="Order submission returned None",
                )
                return {"success": False, "message": "Failed to submit closing order", "close_order_id": None}

    def reduce_transaction(self, transaction_id: int, quantity: float) -> dict:
        """PARTIALLY close a transaction: buy back / sell ``quantity`` of its FILLED position.

        The partial twin of :meth:`close_transaction`, for ``sell``/``buy`` rules that close a
        percentage of a position. ``quantity`` must be > 0 and strictly LESS than the
        transaction's measured net open quantity; a full close is ``close_transaction``'s job.

        LIVE (this default) delegates to ``TransactionHelper.adjust_quantity_with_tpsl``, the
        existing partial-close facility (Smart RM, portfolio allocation): a broker holds the
        shares under a resting TP/SL (Alpaca's ``held_for_orders``), so the protective legs are
        cancelled, the close is triggered off that cancel, and TP/SL legs for the remainder are
        re-armed. The backtest account overrides this: its brackets are lean (read off the net
        filled quantity each bar, no resting leg rows), so a direct closing order is the whole
        mechanism there.

        Returns ``{"success", "message", "close_order_ids"}``; never raises for an operational
        refusal (an OPTION transaction, a quantity out of range, a pledged-cover lock)."""
        from ba2_common.core.TransactionHelper import TransactionHelper

        transaction = get_instance(Transaction, transaction_id)
        refusal = self._reduce_transaction_refusal(transaction, quantity)
        if refusal:
            logger.error(f"reduce_transaction({transaction_id}, {quantity}): {refusal}")
            return {"success": False, "message": refusal, "close_order_ids": []}
        result = TransactionHelper.adjust_quantity_with_tpsl(
            self, transaction, -float(quantity), expert_id=transaction.expert_id)
        return {"success": bool(result.get("success")), "message": result.get("message", ""),
                "close_order_ids": list(result.get("orders_created") or [])}

    @staticmethod
    def _reduce_transaction_refusal(transaction, quantity) -> Optional[str]:
        """Why ``reduce_transaction`` must not run, or None. Shared by every implementation."""
        if transaction.asset_class == AssetClass.OPTION:
            return (f"transaction {transaction.id} is an OPTION position; a partial equity close "
                    f"cannot resize it (close it with the close_option action)")
        net = abs(transaction.get_current_open_qty())
        if not quantity or quantity <= 0:
            return f"a partial close needs a positive quantity, got {quantity!r}"
        if quantity >= net:
            return (f"a partial close of {quantity:g} is not below the {net:g} held on transaction "
                    f"{transaction.id}; a full close is close_transaction's job")
        if abs(net - abs(float(transaction.quantity))) > 1e-9:
            # The live trim (TransactionHelper.adjust_quantity_with_tpsl) sizes the remainder
            # from the ORDERED quantity; on a partly filled entry that is the wrong number.
            return (f"transaction {transaction.id} is only partly filled ({net:g} filled of "
                    f"{abs(float(transaction.quantity)):g} ordered); a partial close cannot "
                    f"be sized safely - close it in full")
        return None

    @staticmethod
    def _is_dead_close_order(order) -> bool:
        """A close order that ended WITHOUT executing: terminal and not filled.

        Derived from the OrderStatus enum (not a hand list) so the rule follows it. A
        REJECTED/CANCELED/EXPIRED close order leaves the position open, so it must be
        re-submitted, never reported as "already exists".
        """
        return (order.status in OrderStatus.get_terminal_statuses()
                and order.status not in OrderStatus.get_executed_statuses())

    @classmethod
    def _pick_governing_close_order(cls, closing_orders):
        """The closing order that decides what close_transaction does.

        ``closing_orders`` is oldest-first. A live or filled closing order always governs
        (newest such), so an older dead one can never trigger a duplicate close while a
        newer live one works, and a dead newer one never hides a live older one. With
        none live, the newest dead one governs (and is retried).
        """
        if not closing_orders:
            return None
        non_dead = [o for o in closing_orders if not cls._is_dead_close_order(o)]
        return non_dead[-1] if non_dead else closing_orders[-1]

    @staticmethod
    def _retire_dead_close_order(order) -> None:
        """Mark a dead close order as superseded. ERROR is not a broker status, so it
        becomes CANCELED as before; REJECTED/EXPIRED/CANCELED keep the broker's status so
        the audit trail stays true. The fresh order, being newer, governs the next scan."""
        if order.status == OrderStatus.ERROR:
            order.status = OrderStatus.CANCELED

    @staticmethod
    def _is_closing_order(order) -> bool:
        """The transaction's own market close: ``close_transaction`` keeps or retries it, never withdraws it."""
        return bool(order.order_type == OrderType.MARKET and order.comment
                    and 'closing' in order.comment.lower())

    @staticmethod
    def _claim_staged_orders(claim, orders, session, claimed: list) -> None:
        """Take the submitter's claim on every staged order about to be withdrawn (appended to ``claimed``) and
        re-read its row: it may have gone live while we waited, and is then cancelled at the broker like any
        other. A staged CLOSE is left alone by the caller, so it is not claimed. A claim that cannot be had is
        logged and skipped: it never stops a close."""
        for order in orders:
            if (order.status != OrderStatus.WAITING_TRIGGER or order.broker_order_id
                    or AccountInterface._is_closing_order(order)):
                continue
            order_id = order.id
            try:
                if not claim(order_id):
                    logger.error(f"close: staged order {order_id} is still being submitted; closing anyway. If it "
                                 f"goes live it holds the shares until the stuck-close retry cancels it")
                    continue
                claimed.append(order_id)
                session.refresh(order)
            except Exception as e:  # noqa: BLE001 -- the close must go on whatever the claim does
                logger.error(f"close: claiming staged order {order_id} failed: {e}; closing anyway", exc_info=True)

    def close_transaction(self, transaction_id: int) -> dict:
        """
        Close a transaction by:
        1. For unfilled orders: Cancel them at broker and delete WAITING_TRIGGER orders from DB
        2. For filled positions: Check if there's already a pending close order
           - If the close order is dead (terminal and never filled: ERROR, REJECTED,
             CANCELED, EXPIRED, ...): Retry submitting a fresh one
           - If the close order is live or filled: Do nothing (log it)
           - If no close order exists: Create and submit a new closing order
        
        This method handles both initial close and retry close operations.
        For async version with automatic refresh, use close_transaction_async().
        
        Args:
            transaction_id: The transaction ID to close
            
        Returns:
            dict: Result containing:
                - success: bool
                - message: str (user-friendly message)
                - canceled_count: int (orders canceled)
                - deleted_count: int (orders deleted)
                - close_order_id: int (closing order ID if created/retried)
        """
        # SEAM 1 / OPT-L3 — refuse an OPTION transaction before ANYTHING is canceled or deleted.
        #
        # See submit_close_order_for_transaction for the full reasoning (an option
        # Transaction's `symbol` is the UNDERLYING and its quantity is a CONTRACT count).
        # The guard has to live HERE too, not only in that helper: by the time
        # close_transaction reaches it, this method has already flipped the transaction to
        # CLOSING and worked through cancelling/closing every other order on it. Refusing
        # only at the bottom would leave an option position stripped of its working orders.
        #
        # This returns a dict rather than raising because close_transaction's contract is a
        # result dict and its callers branch on ["success"]; raising here would change that
        # contract. That is also why the lookup is wrapped: get_instance RAISES
        # InstanceNotFound for a missing row (it never returns None), so an unresolvable
        # transaction_id read HERE -- outside the method's try/except -- would escape as an
        # exception where it used to come back as a result dict. Absorb THAT and fall
        # through: the body below re-reads the transaction inside its own try/except and
        # reports the missing row exactly as it did before this guard existed.
        #
        # ONLY that. A bare `except Exception: _txn = None` would reinstate the very bug this
        # guard exists to prevent: a transient OperationalError ("database is locked") would
        # read as "not an option, carry on", the re-read below would then succeed and hand the
        # equity path the OPTION transaction anyway -- status flipped to CLOSING, protective
        # legs cancelled at the broker. A DB hiccup must not be able to unlock the equity path
        # on an option, so anything that is not InstanceNotFound propagates, per the house
        # `absorb_if_benign` discipline (and matching the sibling seam in
        # OptionsAccountInterface._record_option_intent_on_transaction).
        try:
            _txn = get_instance(Transaction, transaction_id)
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            _txn = None
        if _txn is not None and _txn.asset_class == AssetClass.OPTION:
            # NOT "would submit shares": since the submit_close_order_for_transaction guard
            # landed, that path raises before anything is sent. THIS guard's hazard is the
            # damage close_transaction does on the WAY there, which is what the operator
            # needs told.
            msg = (
                f"Transaction {transaction_id} is an OPTION position (underlying "
                f"{_txn.symbol}) and cannot be closed through the equity path — that "
                f"would cancel the position's protective TP/SL legs at the broker and leave "
                f"the transaction stuck in CLOSING with the option still open and now "
                f"unprotected. Nothing was canceled. "
                f"Use close_option_position() / the close_option action instead."
            )
            logger.error(f"close_transaction: {msg}")
            return {
                'success': False,
                'message': msg,
                'canceled_count': 0,
                'deleted_count': 0,
                'close_order_id': None,
            }

        from contextlib import nullcontext
        from datetime import datetime, timezone
        from sqlmodel import select, Session
        from ba2_common.core.db import get_db, delete_instance, update_instance
        from ba2_common.core.types import OrderDirection, OrderType, TransactionStatus, OrderStatus
        from ba2_common.core import trade_store as _ts

        # BT sql-less store (flag-on): read/persist orders+txn through the in-memory store, no SQLite
        # session for them. LIVE (flag-off) keeps the exact session + query + batched-commit path.
        inmem = _ts.inmem_trades_active()
        claim_staged, release_staged = (None, None) if inmem else _STAGED_ORDER_CLAIM
        claimed: list = []

        result = {
            'success': False,
            'message': '',
            'canceled_count': 0,
            'deleted_count': 0,
            'close_order_id': None
        }
        
        try:
            # Get transaction
            transaction = get_instance(Transaction, transaction_id)
            if not transaction:
                result['message'] = 'Transaction not found'
                return result
            
            # Check if transaction is already being closed
            if transaction.status == TransactionStatus.CLOSING:
                logger.info(f"Transaction {transaction_id} is already in CLOSING status")
                # Continue anyway - this could be a retry

            # SEAM 2 / OPT-L1 — the PLEDGED-COVER refusal has to be asked HERE too, before
            # ANYTHING is mutated, for exactly the reason the OPTION guard at the top of
            # this method is duplicated from submit_close_order_for_transaction: by the
            # time control reaches that helper this method has already flipped the row to
            # CLOSING and cancelled the position's working orders.
            #
            # WHAT THE BOTTOM-ONLY REFUSAL COST, measured. A covered-call arm whose equity
            # exit is refused because the shares collateralise a live short call left the
            # transaction in CLOSING with NO closing order ever written — and CLOSING is a
            # dead end: the exit passes that would retry it (and the backtest's bracket
            # TP/SL sweep) scan OPENED rows only, so the retry never came. The position
            # rode to the end of the run unmanaged, still holding the shares, even after
            # the short call it was waiting on had been bought back and the cover released
            # (measured on O_CC/BAC: refused 2023-03-13, cover released 2023-05-10, still
            # CLOSING at run end). The refusal is SELF-CLEARING by nature — buy the call
            # back, or let it expire — so it must leave the transaction exactly as it found
            # it, OPENED and re-armable, not park it in a state nothing revisits.
            #
            # The decision itself lives in ``cover_refusal_for_equity_sale`` (one copy, so
            # this seam and the helper's cannot drift) and is asked with the same arguments
            # the helper uses, so a close that gets past here is not refused a second time
            # for a different reason. ``except_transaction_id`` is this transaction: its own
            # working rows are the ones being replaced.
            #
            # Asked only when closing a LONG (a close that SELLS). Closing a short BUYS the
            # shares back, which can only ADD cover. Asked only when something is actually
            # open: a net of zero is the helper's "already flat, nothing to close" path,
            # which must stay a success and must not consult the option book to say so.
            if transaction.side == OrderDirection.BUY:
                net_open = abs(transaction.get_current_open_qty())
                if net_open > 0:
                    refusal = self.cover_refusal_for_equity_sale(
                        transaction.symbol, net_open,
                        action=f"closing transaction {transaction.id}",
                        except_transaction_id=transaction.id,
                        order_noun="close order")
                    if refusal:
                        logger.error(f"close_transaction: {refusal}")
                        result['message'] = refusal
                        return result

            # Set transaction status to CLOSING to prevent duplicate close attempts
            if transaction.status != TransactionStatus.CLOSING:
                transaction.status = TransactionStatus.CLOSING
                update_instance(transaction)
                logger.info(f"Set transaction {transaction_id} status to CLOSING")
            
            # Query for ALL orders associated with this transaction
            session_cm = nullcontext(None) if inmem else Session(get_db().bind)
            with session_cm as session:
                all_orders = _ts.orders_where(
                    account_id=self.id, transaction_id=transaction_id, session=session)
                all_orders = sorted(
                    all_orders,
                    key=lambda o: (o.created_at or datetime.min.replace(tzinfo=timezone.utc),
                                   o.id or 0))

                if not all_orders:
                    result['message'] = 'No orders found for this transaction'
                    return result

                # Before ANY row of this session is touched: waiting with a pending write would hold SQLite's
                # write lock against the very submitter we wait for.
                if claim_staged is not None:
                    self._claim_staged_orders(claim_staged, all_orders, session, claimed)
                
                # Process orders
                unfilled_statuses = OrderStatus.get_unfilled_statuses()
                executed_statuses = OrderStatus.get_executed_statuses()
                unsent_statuses = OrderStatus.get_unsent_statuses()
                has_filled = False
                closing_orders = []
                last_broker_canceled_order_id = None  # Track for deferred close trigger

                for order in all_orders:
                    # Check if this is a filled entry order
                    if order.status in executed_statuses and not order.depends_on_order:
                        has_filled = True

                    # Check if this is a closing order (market order to close position)
                    # Closing orders are typically MARKET orders with opposite side to position
                    # and have a comment indicating they're closing orders
                    is_closing_order = self._is_closing_order(order)

                    if is_closing_order:
                        closing_orders.append(order)
                        logger.info(f"Found existing closing order {order.id} with status {order.status}")
                        continue

                    # Handle unsent orders (PENDING, WAITING_TRIGGER) - just mark as CLOSED
                    if order.status in unsent_statuses:
                        try:
                            order.status = OrderStatus.CLOSED
                            if inmem:
                                update_instance(order)
                            else:
                                session.add(order)  # Use the existing session
                            result['deleted_count'] += 1
                            logger.info(f"Marked unsent order {order.id} as CLOSED for transaction {transaction_id}")
                        except Exception as e:
                            logger.error(f"Error marking unsent order {order.id} as CLOSED: {e}")
                        continue

                    # Cancel unfilled orders at broker (only if they were sent to broker). A PARTLY FILLED exit counts
                    # as executed, yet its rest still holds the shares: a close sent beside it is refused (Alpaca 40310000,
                    # eight times on dev, 2026-11-24..12-14), or sells shares the exit is about to sell itself.
                    partly_filled_exit = (order.status == OrderStatus.PARTIALLY_FILLED
                                          and order.side != transaction.side)
                    if order.status in unfilled_statuses or partly_filled_exit:
                        try:
                            if hasattr(self, 'cancel_order') and order.broker_order_id:
                                self.cancel_order(order.broker_order_id)
                                result['canceled_count'] += 1
                                last_broker_canceled_order_id = order.id
                                logger.info(f"Canceled unfilled order {order.id} (broker: {order.broker_order_id})")
                        except Exception as e:
                            logger.error(f"Error canceling order {order.id}: {e}")
                
                existing_close_order = self._pick_governing_close_order(closing_orders)

                # Handle filled positions
                if has_filled:
                    # Check if there's an existing close order
                    if existing_close_order:
                        if self._is_dead_close_order(existing_close_order):
                            # Before retrying, check if position still exists at broker
                            # If position is gone, just mark transaction as CLOSED (it was already closed externally)
                            logger.info(
                                f"Retrying close order {existing_close_order.id}: it is dead "
                                f"(status {existing_close_order.status.value}) and never filled")
                            try:
                                # Check if position still exists at broker
                                broker_positions = None
                                try:
                                    broker_positions = self.get_positions()
                                    # get_positions() is TRI-STATE: a list on success, [] when the
                                    # account is genuinely flat, and None when the FETCH ITSELF
                                    # FAILED (network/DNS/auth). Collapsing None into [] via
                                    # `broker_positions or []` made a transient broker outage read
                                    # as "the position is gone" and FORCE-CLOSE a real, still-open
                                    # transaction as position_not_at_broker (the 2026-07-03 DNS
                                    # incident, in the shape AlpacaAccount.get_positions' docstring
                                    # warns about). An unverified book is NOT an empty book: abort
                                    # the close decision and fall through to the retry, exactly as
                                    # the `except` branch below does for an exception and as
                                    # ReadOnlyAccountInterface.reconcile_externally_closed_transactions
                                    # does with `if positions is None: return 0`.
                                    if broker_positions is None:
                                        logger.error(
                                            f"Cannot verify whether position {transaction.symbol} still exists "
                                            f"at broker for transaction {transaction_id}: "
                                            f"{self.__class__.__name__}.get_positions() returned None "
                                            f"(FETCH FAILURE, not a flat account). Refusing to conclude the "
                                            f"position is gone; proceeding with close order retry."
                                        )
                                    else:
                                        position_exists = any(
                                            pos.get('symbol') == transaction.symbol if isinstance(pos, dict)
                                            else getattr(pos, 'symbol', None) == transaction.symbol
                                            for pos in broker_positions
                                        )

                                        if not position_exists:
                                            logger.info(
                                                f"Position {transaction.symbol} no longer exists at broker - "
                                                f"marking transaction {transaction_id} as CLOSED without retry"
                                            )
                                            self._retire_dead_close_order(existing_close_order)
                                            # Mark transaction as CLOSED with logging
                                            from ba2_common.core.utils import close_transaction_with_logging
                                            close_transaction_with_logging(
                                                transaction=transaction,
                                                account_id=self.id,
                                                close_reason="position_not_at_broker",
                                                session=session
                                            )
                                            if inmem:
                                                update_instance(existing_close_order)
                                                update_instance(transaction)
                                            else:
                                                session.add(existing_close_order)
                                                session.add(transaction)
                                                session.commit()

                                            result['success'] = True
                                            result['message'] = f'Transaction closed (position no longer at broker)'
                                            logger.info(f"Transaction {transaction_id} marked as CLOSED - position already closed externally")

                                            # Skip the retry - position is already closed
                                            if result['canceled_count'] > 0 or result['deleted_count'] > 0:
                                                result['message'] += f' ({result["canceled_count"]} orders canceled, {result["deleted_count"]} waiting orders deleted)'

                                            # Continue to next transaction (don't retry order)
                                            return result

                                except Exception as pos_check_err:
                                    logger.warning(
                                        f"Could not verify if position {transaction.symbol} exists at broker: {pos_check_err}. "
                                        f"Proceeding with close order retry."
                                    )
                                    # If we can't check, proceed with retry (safer than assuming position is gone)
                                
                                # Retire the dead order and create a fresh one via the
                                # helper (which handles TP/SL deferred submission)
                                self._retire_dead_close_order(existing_close_order)
                                if inmem:
                                    update_instance(existing_close_order)
                                else:
                                    session.add(existing_close_order)
                                    session.commit()

                                close_result = self.submit_close_order_for_transaction(
                                    transaction, last_broker_canceled_order_id
                                )
                                result['success'] = close_result['success']
                                result['close_order_id'] = close_result['close_order_id']
                                result['message'] = close_result['message']
                                if result['canceled_count'] > 0:
                                    result['message'] += f' ({result["canceled_count"]} orders canceled)'
                                if result['deleted_count'] > 0:
                                    result['message'] += f' ({result["deleted_count"]} waiting orders deleted)'
                            except Exception as e:
                                logger.error(f"Error retrying close order: {e}", exc_info=True)
                                result['message'] = f'Error retrying close order: {str(e)}'
                                from ba2_common.core.utils import log_close_order_activity
                                log_close_order_activity(
                                    transaction=transaction,
                                    account_id=self.id,
                                    success=False,
                                    error_message=str(e),
                                    canceled_count=result['canceled_count'],
                                    deleted_count=result['deleted_count'],
                                    is_retry=True
                                )
                        else:
                            # Close order exists but not in error - do nothing
                            logger.info(f"Close order {existing_close_order.id} exists with status {existing_close_order.status}, no action needed")
                            result['success'] = True
                            result['message'] = f'Close order already exists with status {existing_close_order.status.value}'
                            if result['canceled_count'] > 0:
                                result['message'] += f' ({result["canceled_count"]} orders canceled)'
                            if result['deleted_count'] > 0:
                                result['message'] += f' ({result["deleted_count"]} waiting orders deleted)'
                    else:
                        # No existing close order - create a new one (deferred if TP/SL were canceled)
                        logger.info(f"Creating new closing order for transaction {transaction_id}")
                        close_result = self.submit_close_order_for_transaction(
                            transaction, last_broker_canceled_order_id
                        )
                        result['success'] = close_result['success']
                        result['close_order_id'] = close_result['close_order_id']
                        result['message'] = close_result['message']
                        if result['canceled_count'] > 0:
                            result['message'] += f' ({result["canceled_count"]} orders canceled)'
                        if result['deleted_count'] > 0:
                            result['message'] += f' ({result["deleted_count"]} waiting orders deleted)'
                else:
                    # No filled position, just report cleanup
                    result['success'] = True
                    result['message'] = 'Transaction cleanup completed'
                    if result['canceled_count'] > 0:
                        result['message'] += f': {result["canceled_count"]} orders canceled'
                    if result['deleted_count'] > 0:
                        result['message'] += f', {result["deleted_count"]} waiting orders deleted'
                
                # Check if all orders are now in terminal statuses and close transaction if so
                terminal_statuses = OrderStatus.get_terminal_statuses()
                all_orders_terminal = all(order.status in terminal_statuses for order in all_orders)
                
                if all_orders_terminal and transaction.status != TransactionStatus.CLOSED:
                    self._book_closed_fills(transaction, all_orders)
                    from ba2_common.core.utils import close_transaction_with_logging
                    close_transaction_with_logging(
                        transaction=transaction,
                        account_id=self.id,
                        close_reason="manual_close",
                        session=session,
                        additional_data={
                            "open_date": transaction.open_date.isoformat() if transaction.open_date else None,
                            "close_date": transaction.close_date.isoformat() if transaction.close_date else None
                        }
                    )
                    if inmem:
                        update_instance(transaction)
                    else:
                        session.add(transaction)
                    result['message'] += ' (transaction closed)'

                if not inmem:
                    session.commit()

            return result
            
        except Exception as e:
            logger.error(f"Error closing transaction {transaction_id}: {e}", exc_info=True)
            result['message'] = f'Error: {str(e)}'
            
            # Log activity for transaction close failure
            try:
                from ba2_common.core.db import log_activity
                from ba2_common.core.types import ActivityLogSeverity, ActivityLogType
                
                transaction = get_instance(Transaction, transaction_id)
                
                log_activity(
                    severity=ActivityLogSeverity.FAILURE,
                    activity_type=ActivityLogType.TRANSACTION_CLOSED,
                    description=f"Failed to close transaction #{transaction_id}" + 
                               (f" ({transaction.symbol})" if transaction else "") + 
                               f": {str(e)}",
                    data={
                        "transaction_id": transaction_id,
                        "symbol": transaction.symbol if transaction else None,
                        "error": str(e)
                    },
                    source_expert_id=transaction.expert_id if transaction else None,
                    source_account_id=self.id
                )
            except Exception as log_error:
                logger.warning(f"Failed to log transaction close failure activity: {log_error}")
            
            return result
        finally:
            for order_id in claimed:
                release_staged(order_id)
