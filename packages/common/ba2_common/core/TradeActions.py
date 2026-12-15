"""
TradeActions - Core component for executing trading actions

This module provides base classes and implementations for executing various trading actions
based on expert recommendations and market conditions.
"""

import math
from abc import ABC, abstractmethod
from typing import Callable, Optional, Dict, Any, List, Tuple
from datetime import datetime, timezone, date, timedelta

from ba2_common.core.knowability import require_decision_price
from ba2_common.core.interfaces import AccountInterface
from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
from ba2_common.core.models import TradingOrder, ExpertRecommendation, TradeActionResult
from ba2_common.core.types import (
    OrderRecommendation, ExpertActionType, OrderDirection, OrderStatus,
    OptionRight, AssetClass, TransactionStatus, OptionCloseReason, CAPITAL_HOLDING_TRANSACTION_STATUSES,
)
from ba2_common.core.db import get_db, add_instance, update_instance, get_instance
from ba2_common.core.option_economics import (
    ARC_FLOOR_REFUSAL, admits_credit_structure, annualized_return_on_collateral,
)
from ba2_common.core.option_entry_quote import (
    ENTRY_CROSS_FULL, ENTRY_CROSS_NEUTRAL, entry_limit_with_concession,
    quote_concession,
)
from ba2_common.core.option_payoff import (
    MEASURED as _PAYOFF_MEASURED,
    UNBOUNDED as _PAYOFF_UNBOUNDED,
    sizing_risk as _sizing_risk,
    PayoffLeg,
    max_loss as _payoff_max_loss,
    _numeric as _payoff_numeric,
)
from ba2_common.core.option_payoff_chart import (
    ChartLeg, PayoffUnavailable, build_payoff_chart,
)
from ba2_common.core.option_trade_record import (OPTION_TRADE_RECORD_VERSION, contract_from_quote,
    entry_record as _entry_record, exit_record as _exit_record, exit_record_error as _exit_record_error,
    exit_record_lean as _exit_record_lean, snapshot_legs, structure_snapshot, usable_spot,
)
from ba2_common.core.market_calendar import decision_data_session
from ba2_common.core.interfaces.OptionsAccountInterface import DEFAULT_OPTION_MULTIPLIER
from ba2_common.core.OptionRiskManagement import (
    admit_option_entry, option_risk_manager_enabled, record_submitted,
)
from ba2_common.core.earnings_stamp import ORDER_EVENT_DATE_KEY, stamped_event_date
from ba2_common.core.entry_tag import ORDER_ENTRY_TAG_KEY, coerce_entry_tag, coerce_share_cap_pct
from ba2_common.core.option_request import ResolvedStructure
from ba2_common.core.option_types import OptionContract, OptionLeg, OptionPosition
from ba2_common.core.option_selection_policy import SelectionPolicy, validate_wired_weights
from ba2_common.core.option_selector import (
    select_single, select_vertical_spread, select_wing, passes_liquidity,
    check_liquidity_data_available, OptionDteWindowError, OptionSelectionConfigError,
    OptionLiquidityDataMissingToday, describe_pick_failure)
from ba2_common.logger import logger
from ba2_common.core.failure_modes import absorb_if_benign, is_never_absorbed
from ba2_common.core.db import InstanceNotFound
from ba2_common.core.instance_resolver import InstanceResolverNotConfigured


class TradeAction(ABC):
    """
    Base class for all trading actions.
    
    Provides common functionality for executing trading actions based on:
    - Account interface
    - Instrument information
    - Trade recommendations
    - Existing orders
    """
    
    def __init__(self, instrument_name: str, account: AccountInterface, 
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None):
        """
        Initialize the trade action.
        
        Args:
            instrument_name: Name of the instrument to trade
            account: Account interface for executing trades
            order_recommendation: The recommendation that triggered this action
            existing_order: Optional existing order related to this action
            expert_recommendation: Optional expert recommendation object for linking
        """
        self.instrument_name = instrument_name
        self.account = account
        self.order_recommendation = order_recommendation
        self.existing_order = existing_order
        self.expert_recommendation = expert_recommendation
        # Flag indicating whether orders should be submitted to broker (True) or created as PENDING (False)
        self.submit_to_broker = True
        # Percent (1..100) of the position a CLOSING buy/sell trades; None = 100 (a full close).
        # Only BuyAction/SellAction take it (the rule's action_value); unused elsewhere. NOT
        # ``percent``: the TP/SL actions use that name for their price offset.
        self.close_percent = None
        
    @abstractmethod
    def execute(self) -> "TradeActionResult":
        """
        Execute the trading action.
        
        Returns:
            TradeActionResult object containing execution results including:
            - success: bool indicating if action was successful
            - message: str with status message
            - data: dict with additional data (order ID, etc.)
            - action_type: str indicating the type of action executed
            - timestamps and relationships
        """
        pass
    
    @abstractmethod
    def get_description(self) -> str:
        """
        Get a human-readable description of what this action does.
        
        Returns:
            str: Description of the action
        """
        pass
    
    def get_current_price(self) -> Optional[float]:
        """
        Get current market price for the instrument.
        
        Returns:
            Current price or None if unavailable
        """
        try:
            price = self.account.get_instrument_current_price(self.instrument_name)
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error getting current price for {self.instrument_name}: {e}", exc_info=True)
            return None
        # every TP/SL/reference level and share count a TradeAction builds anchors on THIS price:
        # on an intraday clock it must be the decision price (guard outside the try: it must raise)
        if price is not None:
            require_decision_price(price, what="TradeAction anchor", symbol=self.instrument_name)
        return price

    def get_current_position(self) -> Optional[float]:
        """
        Get current position quantity for the instrument.

        Same tri-state contract as ``TradeConditions.TradeCondition.get_current_position``
        (see there for the full rationale and the 2026-07-03 incident): ``None`` means
        ONLY "the fetch succeeded and this instrument is not held". An unverified book
        raises instead, because the two must not share a value.

        The consumers here (``SellAction``, ``CloseAction``) already fail CLOSED on
        ``None``, so the old swallow was misleading rather than money-losing: an outage
        produced "No long position to sell for AAPL", a confident claim about a book
        nobody managed to read.

        Returns:
            Position quantity (positive long / negative short), or ``None`` when the
            fetch SUCCEEDED and this instrument is not held.

        Raises:
            PositionFetchFailed: the position book is UNVERIFIED.
        """
        from ba2_common.core.portfolio_allocation import PositionFetchFailed

        try:
            positions = self.account.get_positions()
        except Exception as e:
            # See TradeConditions: a transport failure is a genuine runtime condition at
            # this site; a defect still propagates under BA2_ERROR_MODE=enforce.
            absorb_if_benign(e, InstanceNotFound, OSError)
            logger.error(
                f"Position fetch RAISED for {self.instrument_name}: {e} — the account's "
                f"position book is unverified", exc_info=True)
            raise PositionFetchFailed(
                f"get_positions() raised while checking {self.instrument_name}: {e}") from e

        if positions is None:
            logger.error(
                f"Position fetch FAILED for {self.instrument_name}: "
                f"{type(self.account).__name__}.get_positions() returned None "
                f"(fetch failure, NOT a flat account)")
            raise PositionFetchFailed(
                f"get_positions() returned None while checking {self.instrument_name}")

        for position in positions:
            # Dict-shaped books were silently skipped by the old `hasattr(position,
            # 'symbol')` test, which then answered "no position".
            if isinstance(position, dict):
                symbol, qty = position.get('symbol'), position.get('qty')
            else:
                symbol, qty = getattr(position, 'symbol', None), getattr(position, 'qty', None)
            if symbol == self.instrument_name:
                return qty
        return None

    def get_expert_position(self) -> Optional[float]:
        """
        Get the expert's own position quantity for the instrument from transactions.

        Unlike get_current_position() which returns the total broker position
        (shared across all experts), this returns only the quantity belonging
        to the expert that owns this action.

        EQUITY transactions only (``_own_equity_transactions``): an option Transaction's
        ``symbol`` is the UNDERLYING and its quantity a CONTRACT count, so the old sum over
        every transaction read a covered call's short contract as a short share, and a pure
        option position as a share position.

        Same tri-state contract as ``get_current_position``: a FAILED read is not a flat
        position. It used to return None here too, and IncreaseInstrumentShareAction read that
        None as 0.0 -- so a store hiccup while 100 shares were held bought the full target
        AGAIN on top of them.

        Returns:
            Signed quantity (positive for long, negative for short), 0 if no
            open transactions, or None ONLY when the action has no owning expert.

        Raises:
            PositionFetchFailed: the transaction-store read failed (an absorbed error); a
                non-benign error still propagates as itself, as before.
        """
        from ba2_common.core.portfolio_allocation import PositionFetchFailed

        try:
            # transactions_where (inside _own_equity_transactions) is the dual-path equivalent of
            # the raw select() this once used (review 2026-07-18, M2): a raw select(Transaction)
            # silently finds nothing when the backtest in-mem store is active.
            transactions = self._own_equity_transactions()
            if transactions is None:
                return None
            return self._signed_quantity(transactions)
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Expert position read FAILED for {self.instrument_name}: {e} -- the "
                         f"expert's position is unverified", exc_info=True)
            raise PositionFetchFailed(
                f"expert position read failed for {self.instrument_name}: {e}") from e

    # --- Netting: an opposite order only reduces or closes this expert's own position ----------

    def _own_equity_transactions(self) -> Optional[List[Any]]:
        """This expert's WAITING/OPENED EQUITY transactions in this symbol, or None when the
        action has no expert (a manual action: nothing is owned, so nothing can be netted).

        EQUITY only (``get_expert_position`` reads its share position from this list too): an
        option Transaction's ``symbol`` is the UNDERLYING and its quantity is a contract count,
        so counting it as shares would make a covered call read as a short. A read failure
        propagates -- the netting callers decide an order's direction on this and must not guess
        (``get_expert_position`` turns an absorbed one into ``PositionFetchFailed``).

        The expert is found the same way ``resolve_expert`` finds it (``_owning_expert_id``)."""
        expert_id = self._owning_expert_id()
        if not expert_id:
            return None
        from ba2_common.core.trade_store import transactions_where
        return [t for t in transactions_where(
                    symbol=self.instrument_name, expert_id=expert_id,
                    statuses=[TransactionStatus.WAITING, TransactionStatus.OPENED])
                if getattr(t, "asset_class", AssetClass.EQUITY) in (None, AssetClass.EQUITY)]

    @staticmethod
    def _signed_quantity(transactions) -> float:
        """Signed share quantity of ``transactions``: long positive, short negative."""
        return sum(abs(float(t.quantity)) * (1.0 if t.side == OrderDirection.BUY else -1.0)
                   for t in transactions)

    @staticmethod
    def _open_filled_quantity(transactions) -> float:
        """Unsigned FILLED share quantity of the OPENED ``transactions``: what their closes will
        actually sell or buy back at the broker.

        ``get_current_open_qty()`` -- the measured net of the executed orders -- is the SAME
        quantity ``close_transaction`` trades (``submit_close_order_for_transaction``), not the
        ORDERED ``Transaction.quantity``: an entry for 100 filled for 60 closes 60. A WAITING
        entry has not reached the book, and ``close_transaction`` cancels it rather than trading
        against it."""
        return sum(abs(float(t.get_current_open_qty())) for t in transactions
                   if t.status == TransactionStatus.OPENED)

    @staticmethod
    def _split_by_side(transactions):
        """``(longs, shorts)``: the BUY-side and SELL-side transactions.

        The netting decisions classify by SIDE, not by the signed sum of quantities: any open
        BUY transaction means this expert is long, any SELL means short, whatever its quantity
        (a WAITING entry at quantity 0 still counts by its side). Both at once is a legacy
        hedge, which the callers refuse."""
        longs = [t for t in transactions if t.side == OrderDirection.BUY]
        shorts = [t for t in transactions if t.side == OrderDirection.SELL]
        return longs, shorts

    def _owning_expert_id(self) -> Optional[int]:
        """The id of the expert this action acts for: the recommendation's instance, else the
        existing order's (``get_expert_id``). None when neither names one. Lookup errors
        propagate; ``resolve_expert`` wraps this for its callers that must degrade instead."""
        expert_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
        if expert_id is None and self.existing_order is not None:
            # getattr, not a direct call: an option/stub order object need not implement the
            # full TradingOrder surface, and a missing linkage must read as "no expert".
            getter = getattr(self.existing_order, "get_expert_id", None)
            expert_id = getter() if callable(getter) else None
        return expert_id or None

    def resolve_expert(self):
        """The expert instance whose settings govern this action, or None.

        Read by the regime overlay (the regime_* scales), by ``ruleset_stop_policy``
        (allow_ruleset_sl_loosen) and by ``SellAction`` (enable_sell).

        TP/SL actions are usually constructed WITHOUT an expert_recommendation (the ruleset
        adjusts an order that already exists -- see _create_order's "copy from existing_order"
        branch), so the recommendation is only the first of two paths; ``get_expert_id()`` is the
        canonical fallback and already handles both the transaction and recommendation linkage
        under the backtest in-mem store.

        Returns None -> neutral scale / setting off. A missing expert must degrade to today's
        behaviour, never to a guessed multiplier or permission.
        """
        try:
            expert_id = self._owning_expert_id()
            if not expert_id:
                return None
            from ba2_common.core.instance_resolver import get_instance_resolver
            return get_instance_resolver().get_expert_instance(expert_id)
        except Exception as e:  # a lookup failure must never break order placement
            absorb_if_benign(e, InstanceNotFound, InstanceResolverNotConfigured)
            logger.debug(f"{getattr(self, '_label', type(self).__name__)}: no expert resolved ({e})")
            return None

    def selling_enabled(self) -> bool:
        """The expert's ``enable_sell``: may it OPEN a short (sell from flat), and so COVER one?

        No expert, or the setting absent -> False. Read through ``trading_permission`` -- the SAME
        reader the risk manager's permission filter uses -- so a spelling ``coerce_bool`` cannot
        mean raises: a garbled permission is a bug to surface, not a value to guess."""
        from ba2_common.core.interfaces.ExtendableSettingsInterface import trading_permission
        return trading_permission(self.resolve_expert(), 'enable_sell')

    def buying_enabled(self) -> bool:
        """The expert's ``enable_buy``: may it OPEN a long, and so CLOSE one (a sell against it)?

        Same reader as :meth:`selling_enabled`. Closing is gated by the permission that OPENED
        the position (operator decision 2026-09-25): a sell reducing a long needs enable_buy, a
        buy covering a short needs enable_sell."""
        from ba2_common.core.interfaces.ExtendableSettingsInterface import trading_permission
        return trading_permission(self.resolve_expert(), 'enable_buy')

    def _refused(self, action_type: str, message: str, **data) -> "TradeActionResult":
        """A refused action, logged and recorded (success False, nothing sent). It carries an
        EMPTY ``closed_transaction_ids``: the evaluator reads a missing key on a closing-type
        action as "unknown what it closed" and then adjusts nothing this pass."""
        logger.info(f"{type(self).__name__} refused for {self.instrument_name}: {message}")
        data.setdefault("closed_transaction_ids", [])
        return self.create_and_save_action_result(
            action_type=action_type, success=False, message=message, data=data)

    def _close_own_position(self, transactions, broker_position: Optional[float],
                            action_type: str, what: str) -> "TradeActionResult":
        """Close ``self.close_percent`` (1..100, default 100) of this expert's own position.

        ``transactions`` are ONE side of this expert's position (all BUY, or all SELL). The
        ``filled x percent / 100`` of what is FILLED (``_open_filled_quantity``). Fractional
        positions preserve that fractional quantity; whole-share positions retain the legacy
        whole-share close rule for backward compatibility. 100% closes every transaction
        through ``close_transaction`` (a WAITING entry is cancelled), anything less is taken
        FIFO from the oldest OPENED transactions -- a transaction the slice exhausts is closed,
        the one it cuts into is reduced through ``account.reduce_transaction``. The broker must
        hold at least what is traded, so the order can never pass through zero and flip the
        position."""
        if self.close_percent is None:
            pct = 100.0
        else:
            try:
                pct = float(self.close_percent)
            except (TypeError, ValueError):
                return self._refused(action_type, (
                    f"{what} for {self.instrument_name}: the close percent must be a number "
                    f"1..100, got {self.close_percent!r}"), percent=repr(self.close_percent))
        if not (math.isfinite(pct) and 1.0 <= pct <= 100.0):
            return self._refused(action_type, (
                f"{what} for {self.instrument_name}: the close percent must be 1..100, got "
                f"{self.close_percent!r}"), percent=self.close_percent)
        is_long = transactions[0].side == OrderDirection.BUY
        # None is the confirmed "not held" of get_current_position's tri-state contract (a failed
        # fetch raised before this point), so it is a real zero, not an unknown.
        broker_qty = 0.0 if broker_position is None else float(broker_position)
        held_at_broker = broker_qty if is_long else -broker_qty
        filled = self._open_filled_quantity(transactions)
        full = pct >= 100.0
        fractional_position = abs(filled - round(filled)) > 1e-9
        if full:
            quantity = filled
        elif fractional_position:
            # A fractional-enabled account must be able to close the same fractional position
            # that was opened. The broker adapter owns symbol-specific precision/minimum checks.
            quantity = float(filled * pct / 100.0)
        else:
            # Preserve the pre-fractional behaviour for whole-share positions: percentage
            # closes are floored to whole shares and a sub-share result is refused.
            quantity = float(math.floor(round(filled * pct / 100.0, 9)))
        if not full and quantity <= 0:
            reason = (f"{what} for {self.instrument_name}: {pct:g}% of the {filled:g} held "
                      f"rounds to 0 whole shares - nothing to close")
            if fractional_position:
                reason = (f"{what} for {self.instrument_name}: {pct:g}% of the {filled:g} "
                          f"held produces no positive quantity - nothing to close")
            return self._refused(action_type, reason, percent=pct, held=filled)
        if held_at_broker < quantity:
            return self._refused(action_type, (
                f"Refusing to close {quantity:g} of {self.instrument_name}: this expert holds "
                f"{filled:g} {'long' if is_long else 'short'} but the broker shows "
                f"{broker_qty:g}; closing would flip the position"),
                own_position=filled, broker_position=broker_qty)
        if full:
            return self._close_own_transactions(transactions, action_type, what)

        # PARTIAL close: plan the FIFO legs before anything is sent. The close and reduction
        # facilities preserve the selected quantity, including fractional quantities.
        opened = sorted((t for t in transactions if t.status == TransactionStatus.OPENED),
                        key=lambda t: t.id)
        lots = [(t, abs(float(t.get_current_open_qty()))) for t in opened]
        lots = [(t, net) for t, net in lots if net > 0]

        partly_filled = [t.id for t, net in lots if abs(net - abs(float(t.quantity))) > 1e-9]
        if partly_filled:
            # The live trim (TransactionHelper.adjust_quantity_with_tpsl) sizes from the ORDERED
            # quantity; on a partly filled entry that trims the wrong amount. Not changed there
            # (Smart RM shares it): a partial close on such a lot is refused instead.
            return self._refused(action_type, (
                f"{what} for {self.instrument_name}: transaction(s) {partly_filled} are only "
                f"partly filled (filled quantity differs from the ordered one); a partial close "
                f"cannot be sized safely on them - close in full instead"),
                percent=pct, partly_filled_transaction_ids=partly_filled)

        plan = []
        remaining = quantity
        for t, net in lots:
            if remaining <= 0:
                break
            take = min(net, remaining)
            plan.append((t, net, take))
            remaining -= take

        ids = [t.id for t, _, _ in plan]
        if not self.submit_to_broker:
            logger.info(f"{type(self).__name__}: automated trade modification disabled - "
                        f"not closing {quantity:g} of {self.instrument_name}")
            return self.create_and_save_action_result(
                action_type=action_type, success=True,
                message=f"{what} deferred for {self.instrument_name} (awaiting manual review)",
                data={"closing": True, "transaction_ids": ids, "closed_transaction_ids": ids,
                      "quantity": quantity, "percent": pct, "status": "PENDING"})
        legs = []
        for t, net, take in plan:
            if take >= net or math.isclose(take, net, rel_tol=0.0, abs_tol=1e-9):
                logger.info(f"{type(self).__name__}: {what.lower()} - closing transaction {t.id} "
                            f"({net:g} {self.instrument_name}) via close_transaction")
                result = self.account.close_transaction(t.id)
                order_ids = [result.get("close_order_id")]
            else:
                logger.info(f"{type(self).__name__}: {what.lower()} - reducing transaction {t.id} "
                            f"by {take:g} of {net:g} {self.instrument_name} via reduce_transaction")
                result = self.account.reduce_transaction(t.id, take)
                order_ids = list(result.get("close_order_ids") or [])
            legs.append({"transaction_id": t.id, "quantity": take,
                         "success": bool(result.get("success", False)),
                         "message": str(result.get("message", "")), "close_order_ids": order_ids})
            if not legs[-1]["success"]:
                # Stop at the first failed leg: the later ones were planned against a slice that
                # did not happen. What was already sent is recorded below.
                logger.error(f"{type(self).__name__}: {what.lower()} - leg on transaction {t.id} "
                             f"failed ({legs[-1]['message']}); not sending the remaining legs")
                break
        success = len(legs) == len(plan) and all(leg["success"] for leg in legs)
        sent = [leg["transaction_id"] for leg in legs]
        return self.create_and_save_action_result(
            action_type=action_type, success=success,
            message=(f"{what} for {self.instrument_name} ({pct:g}% = {quantity:g} shares): "
                     + "; ".join(leg["message"] for leg in legs)
                     + ("" if success else f" [stopped after {len(legs)} of {len(plan)} legs]")),
            data={"closing": True, "percent": pct, "quantity": quantity,
                  "transaction_ids": sent, "closed_transaction_ids": sent, "legs": legs,
                  "close_order_ids": [oid for leg in legs for oid in leg["close_order_ids"]]})

    def _close_own_transactions(self, transactions, action_type: str, what: str) -> Dict[str, Any]:
        """Close ``transactions`` (this expert's own position) through ``close_transaction``.

        The netting rule's reducing half: a SELL while this expert is long, or a BUY while it is
        short, closes the position instead of staging a new ENTRY order. ``close_transaction`` is
        the shared, live-and-backtest close path: it closes exactly the transaction's quantity
        (capped at what is held, so the order can never flip the position), submits it with
        ``is_closing_order=True`` against the SAME transaction (no new Transaction, no RM sizing,
        no safeguard stop) and cancels the position's protective legs.

        Deferred like ``CloseAction`` when ``submit_to_broker`` is False (manual review). The
        result carries no ``order_id`` on purpose: the evaluator would otherwise treat the close
        order as a new ENTRY and hang a TP/SL bracket on it."""
        ids = [t.id for t in transactions]
        if not self.submit_to_broker:
            logger.info(f"{type(self).__name__}: automated trade modification disabled - "
                        f"not closing transactions {ids} for {self.instrument_name}")
            return self.create_and_save_action_result(
                action_type=action_type, success=True,
                message=f"{what} deferred for {self.instrument_name} (awaiting manual review)",
                data={"closing": True, "transaction_ids": ids, "closed_transaction_ids": ids,
                      "status": "PENDING"})
        results = []
        for t in transactions:
            logger.info(f"{type(self).__name__}: {what.lower()} - closing transaction {t.id} "
                        f"({t.side.value} {t.quantity} {self.instrument_name}) via close_transaction")
            results.append(self.account.close_transaction(t.id))
        success = all(r.get("success", False) for r in results)
        return self.create_and_save_action_result(
            action_type=action_type, success=success,
            message=(f"{what} for {self.instrument_name}: "
                     + "; ".join(str(r.get("message", "")) for r in results)),
            data={"closing": True, "transaction_ids": ids, "closed_transaction_ids": ids,
                  "close_order_ids": [r.get("close_order_id") for r in results]})

    def _build_order_data(self, expert_recommendation_id: Optional[int]) -> Optional[Dict[str, Any]]:
        """
        Build order data field by copying expert recommendation data.
        
        If expert recommendation has data, copy it to order.data with expert name as key.
        Never override existing values - store each expert's data separately using expert name as key.
        
        Args:
            expert_recommendation_id: ID of expert recommendation (if any)
            
        Returns:
            Dictionary with structure {"ExpertName": {...expert data...}}, or None if no data
        """
        if not expert_recommendation_id:
            return None
        
        try:
            from ba2_common.core.db import get_instance
            from ba2_common.core.models import ExpertRecommendation
            
            expert_rec = get_instance(ExpertRecommendation, expert_recommendation_id)
            if not expert_rec or not expert_rec.data:
                return None
            
            # Expert recommendation should have data with structure like {"SenateCopy": {...}}
            # Return as-is since it's already keyed by expert name
            return expert_rec.data
            
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.debug(f"Could not copy data from expert recommendation {expert_recommendation_id}: {e}")
            return None
    
    def create_order_record(self, side: str, quantity: float, order_type: str = "market",
                          limit_price: Optional[float] = None, stop_price: Optional[float] = None,
                          linked_order_id: Optional[int] = None,
                          extra_data: Optional[Dict[str, Any]] = None) -> Optional[int]:
        """
        Create (and PERSIST) a TradingOrder database record.

        Args:
            side: Order side ("buy" or "sell", case-insensitive)
            quantity: Order quantity
            order_type: Order type ("market", "limit", "stop", etc.)
            limit_price: Limit price for limit orders
            stop_price: Stop price for stop orders
            linked_order_id: ID of linked order (for TP/SL orders)
            extra_data: Optional keys merged into order.data (e.g. {"lot_size": 100}
                so the risk manager sizes the order in round lots)

        Returns:
            The integer id of the saved TradingOrder, or None if creation failed.

            An INT, not the object: the row is already committed and a detached
            instance would raise DetachedInstanceError on attribute access (see the
            add_instance call at the end of this method). This was annotated
            ``Optional[TradingOrder]`` while returning an int, and both share
            actions read the annotation, fed the int back into ``add_instance()``
            and died with "Class 'builtins.int' is not mapped" on every single
            invocation. Callers want ``order_id = self.create_order_record(...)``.
        """
        try:
            # Convert side to uppercase to match OrderDirection enum values (BUY, SELL)
            side_upper = side.upper()
            
            # Build comment string with ACC/TR/REC format
            # [ACC:1/TR:3/REC:5] where ACC=account_id, TR=expert_instance_id, REC=expert_recommendation_id
            comment_parts = [f"ACC:{self.account.id}"]
            expert_instance_id = None
            expert_recommendation_id = None
            
            # First try to get expert recommendation from self.expert_recommendation (for BUY/SELL/CLOSE actions)
            if self.expert_recommendation:
                expert_instance_id = self.expert_recommendation.instance_id
                expert_recommendation_id = self.expert_recommendation.id
                comment_parts.append(f"TR:{expert_instance_id}")
                comment_parts.append(f"REC:{expert_recommendation_id}")
            # For TP/SL orders, copy from existing_order if no expert_recommendation
            elif self.existing_order and self.existing_order.expert_recommendation_id:
                expert_recommendation_id = self.existing_order.expert_recommendation_id
                # Get expert instance ID from the recommendation
                from ba2_common.core.db import get_instance
                from ba2_common.core.models import ExpertRecommendation
                expert_rec = get_instance(ExpertRecommendation, expert_recommendation_id)
                if expert_rec:
                    expert_instance_id = expert_rec.instance_id
                    comment_parts.append(f"TR:{expert_instance_id}")
                    comment_parts.append(f"REC:{expert_recommendation_id}")
            
            comment = f"[{'/'.join(comment_parts)}]"
            
            # Determine open_type: AUTOMATIC for TP/SL orders, otherwise from expert_recommendation presence
            from ba2_common.core.types import OrderOpenType
            if linked_order_id is not None:
                # This is a TP/SL order (has a linked parent order)
                open_type = OrderOpenType.AUTOMATIC
            elif expert_recommendation_id is not None:
                # Order created from expert recommendation
                open_type = OrderOpenType.AUTOMATIC
            else:
                # Manual order
                open_type = OrderOpenType.MANUAL
            
            order_data = self._build_order_data(expert_recommendation_id)  # Copy expert recommendation data
            if extra_data:
                order_data = {**(order_data or {}), **extra_data}

            order = TradingOrder(
                account_id=self.account.id,
                symbol=self.instrument_name,
                side=side_upper,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                status=OrderStatus.PENDING.value,
                # parent_order_id is the model's field for "parent OCO order if
                # this is a leg"; linked_order_id does not exist and was dropped,
                # so a TP/SL order's link to its parent was silently lost.
                parent_order_id=linked_order_id,
                expert_recommendation_id=expert_recommendation_id,
                open_type=open_type,
                comment=comment,
                created_at=datetime.now(timezone.utc),
                data=order_data
            )
            
            order_id = add_instance(order)
            if order_id:
                # Return the order_id directly instead of the detached order object
                # This prevents DetachedInstanceError when accessing the id later
                return order_id
            else:
                logger.error("Failed to create order record in database")
                return None
                
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error creating order record: {e}", exc_info=True)
            return None
    
    def create_and_save_action_result(self, action_type: str, success: bool, message: str,
                                       data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Create and save a TradeActionResult, returning a dictionary of attributes.
        
        This method creates a result, saves it to the database, and returns a dict
        to avoid DetachedInstanceError when accessing attributes.
        
        Args:
            action_type: Type of action (buy, sell, close, etc.)
            success: Whether the action was successful
            message: Human-readable message about the result
            data: Additional data dictionary
            
        Returns:
            Dictionary with result attributes (id, action_type, success, message, data)
        """
        if data is None:
            data = {}
        
        # Get expert_recommendation_id from self.expert_recommendation if available
        expert_recommendation_id = None
        if self.expert_recommendation:
            expert_recommendation_id = self.expert_recommendation.id
        
        # If this action has evaluation_details attached (from live execution), include them
        if hasattr(self, 'evaluation_details') and self.evaluation_details:
            data['evaluation_details'] = self.evaluation_details
            logger.debug(f"Storing evaluation details in TradeActionResult for {action_type}")
        
        # Add calculation preview for TP/SL actions if available
        if hasattr(self, 'get_calculation_preview'):
            try:
                calc_preview = self.get_calculation_preview()
                data['calculation_preview'] = calc_preview
                logger.debug(f"Storing calculation preview in TradeActionResult for {action_type}")
            except Exception as e:
                absorb_if_benign(e, InstanceNotFound)
                logger.debug(f"Could not get calculation preview: {e}")
        
        # Create the result object (only if we have expert_recommendation_id)
        if not expert_recommendation_id:
            logger.warning(f"Creating TradeActionResult without expert_recommendation_id for {action_type}")
            # For backward compatibility during migration, allow creation without it
            # TODO: Make expert_recommendation_id required after migration
        
        result = TradeActionResult(
            action_type=action_type,
            success=success,
            message=message,
            data=data,
            expert_recommendation_id=expert_recommendation_id
        )
        
        # Save to database (this closes the session, detaching the object)
        result_id = add_instance(result)
        
        # Return a dictionary instead of the detached object to avoid DetachedInstanceError
        return {
            'id': result_id,
            'action_type': action_type,
            'success': success,
            'message': message,
            'data': data,
            'expert_recommendation_id': expert_recommendation_id
        }


class SellAction(TradeAction):
    """A SELL, as at the broker: it reduces a long, or opens a short from flat.

    Decided by the expert's own EQUITY position (classified by side) and the permission that
    governs each case (operator decision 2026-09-25):

    * this expert LONG  -> CLOSE ``percent`` (1..100, default 100) of the long through
      ``close_transaction`` / ``reduce_transaction``: exact shares, including fractional
      shares, capped at what is held, never flips, never sized as an entry. Needs ``enable_buy``
      (the permission that opened the long), whatever ``enable_sell`` says. A PERCENT RULE
      RE-TRIMS EVERY TIME IT MATCHES:
      50% on 100 shares sells 50, the next matching pass sells 25 of the 50 left, then 12... --
      the rule's own conditions must gate it (e.g. a one-shot profit level), nothing else does.
      A partial close is refused only when a partly filled lot cannot be safely resized (close
      that lot in full);
    * this expert SHORT -> refused (a sell would add to the short);
    * long AND short (a legacy hedge) -> refused;
    * this expert flat but the BROKER long (another expert's position) -> refused: the sell
      would reduce that position rather than open a short;
    * flat -> OPEN a short: a PENDING entry sell the risk manager sizes like a buy entry (safeguard
      stop ABOVE the price, a SELL-side Transaction). Needs ``enable_sell`` and a
      SELL/UNDERWEIGHT recommendation.
    * A position-fetch failure refuses in every case.
    """

    #: The flat-book refusal when shorting is not permitted for the expert.
    SELLING_DISABLED_MESSAGE = ("No position to sell and selling is disabled for this expert "
                                "(enable_sell is off)")

    def __init__(self, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 percent: Optional[float] = None):
        super().__init__(instrument_name, account, order_recommendation, existing_order, expert_recommendation)
        self.close_percent = percent

    def execute(self) -> "TradeActionResult":
        """Close (part of) this expert's long, or stage a short entry for risk-management
        review; see the class docstring for which.

        Returns:
            TradeActionResult object containing execution results
        """
        from ba2_common.core.portfolio_allocation import PositionFetchFailed

        try:
            try:
                current_position = self.get_current_position()
            except PositionFetchFailed as e:
                # Refuse, exactly as for a confirmed-flat book — but SAY which one it was.
                # "No long position to sell" would be a claim about a book nobody read.
                logger.error(f"SellAction refusing {self.instrument_name}: {e}")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.SELL.value,
                    success=False,
                    message=(f"Position book unverified for {self.instrument_name} "
                             f"(broker position fetch failed) - refusing to sell"),
                    data={"position_fetch_failed": True, "closed_transaction_ids": []}
                )
            return self._decide(current_position)

        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error creating sell order for {self.instrument_name}: {e}", exc_info=True)
            return self.create_and_save_action_result(
                action_type=ExpertActionType.SELL.value,
                success=False,
                message=f"Error creating sell order: {str(e)}",
                # It may have sent part of a close before raising: the evaluator adjusts nothing.
                data={"close_uncertain": True}
            )

    def _refuse(self, message: str, **data) -> "TradeActionResult":
        return self._refused(ExpertActionType.SELL.value, message, **data)

    def _decide(self, broker_position: Optional[float]) -> "TradeActionResult":
        """The netting rule: reduce this expert's long, else open a short from a flat book, else
        refuse. Never flips a position."""
        own = self._own_equity_transactions()
        if own is None:
            return self._refuse(f"Cannot sell {self.instrument_name}: the action has no expert, "
                                f"so it owns no position to reduce and may not open a short")
        longs, shorts = self._split_by_side(own)
        # None is the confirmed "not held" of get_current_position's tri-state contract (a
        # failed fetch raised before this point), so it is a real zero, not an unknown.
        broker_qty = 0.0 if broker_position is None else float(broker_position)

        if longs and shorts:
            logger.error(f"SellAction: expert holds BOTH long {[t.id for t in longs]} and short "
                         f"{[t.id for t in shorts]} transactions in {self.instrument_name} (a "
                         f"legacy hedge); refusing to guess which one a sell means")
            return self._refuse(
                f"Refusing to sell {self.instrument_name}: this expert holds both a long and a "
                f"short (a legacy hedge); a sell cannot tell which to reduce",
                long_transaction_ids=[t.id for t in longs],
                short_transaction_ids=[t.id for t in shorts])
        if longs:
            # CLOSING sell, gated by the permission that opened the long.
            if not self.buying_enabled():
                return self._refuse(
                    f"Refusing to sell {self.instrument_name}: closing a long needs enable_buy, "
                    f"which is off for this expert", missing_setting="enable_buy")
            return self._close_own_position(longs, broker_position, ExpertActionType.SELL.value,
                                            "Sell closes the long")
        if shorts:
            return self._refuse(
                f"Refusing to sell {self.instrument_name}: this expert is already short "
                f"(transactions {[t.id for t in shorts]}); a sell would add to the short, and a "
                f"new position opens only from flat",
                short_transaction_ids=[t.id for t in shorts])
        if broker_qty > 0:
            return self._refuse(
                f"Refusing to sell {self.instrument_name}: the broker holds a long of "
                f"{broker_qty:g} that this expert does not own; a sell would reduce that "
                f"position instead of opening a short", broker_position=broker_qty)
        if not self.selling_enabled():
            return self._refuse(self.SELLING_DISABLED_MESSAGE, missing_setting="enable_sell")

        # ENTRY sell (open a short). The enter pass sizes it on a candidate whose side comes
        # from the RECOMMENDATION (trade_cycle.entry_side_for). A short entry on any other
        # recommendation would be sized, and protected, as a LONG (a safeguard stop below the
        # price of a short).
        from ba2_common.core.trade_cycle import entry_side_for
        if (self.expert_recommendation is None
                or entry_side_for(self.expert_recommendation) != OrderDirection.SELL):
            return self._refuse(
                f"Refusing to open a short in {self.instrument_name}: a short entry needs a "
                f"SELL/UNDERWEIGHT recommendation (got {self.order_recommendation}); the risk "
                f"manager would otherwise size and protect it as a long")
        return self._stage_pending_sell(opens_short=True)

    def _stage_pending_sell(self, opens_short: bool = False) -> "TradeActionResult":
        """Create the PENDING sell (quantity 0) the risk manager sizes and submits."""
        order_id = self.create_order_record(
            side="sell",
            quantity=0.0,  # 0 indicates pending review by risk management
            order_type="market"
        )

        if not order_id:
            return self.create_and_save_action_result(
                action_type=ExpertActionType.SELL.value,
                success=False,
                message="Failed to create order record",
                data={"closed_transaction_ids": []}
            )

        # Order stays in PENDING status for risk management review
        # RiskManager will call account.submit_order() after setting quantity
        logger.info(f"Created PENDING sell order {order_id} for {self.instrument_name} - awaiting risk management review"
                    + (" (opens a short from flat)" if opens_short else ""))

        data = {"order_id": order_id, "status": "PENDING"}
        if opens_short:
            data["opens_short"] = True
        return self.create_and_save_action_result(
            action_type=ExpertActionType.SELL.value,
            success=True,
            message=f"Sell order created for {self.instrument_name} (pending risk management review)",
            data=data
        )

    def get_description(self) -> str:
        """Get description of sell action."""
        return f"Create pending sell order for {self.instrument_name} (awaiting risk management review)"


class BuyAction(TradeAction):
    """A BUY, as at the broker: it covers this expert's short, or stages a long entry.

    * this expert SHORT -> COVER ``percent`` (1..100, default 100) of the short, exactly as a
      sell closes a long (``TradeAction._close_own_position``). Needs ``enable_sell`` (the
      permission that opened the short), whatever ``enable_buy`` says. Like the sell, a
      percent rule re-trims every time it matches (100 -> 50 -> 25): gate it by its conditions;
    * long AND short (a legacy hedge) -> refused;
    * flat or long -> unchanged: a PENDING buy the risk manager sizes (and gates on enable_buy).
      ``percent`` does not apply to an entry.
    """

    def __init__(self, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 lot_size: Optional[int] = None, percent: Optional[float] = None,
                 entry_tag: Any = None, share_cap_pct: Any = None):
        super().__init__(instrument_name, account, order_recommendation, existing_order, expert_recommendation)
        self.close_percent = percent
        # Optional round-lot constraint: the risk manager sizes the order in
        # multiples of lot_size and rejects it when not even one lot is fundable.
        # Used by option-overlay strategies (covered call / protective put) that
        # need 100-share equity blocks per contract.
        self.lot_size = lot_size
        # The style-group MEMBER TAG of an equity-entry member (O_CC / O_PP; plan 2026-09-25
        # option-stage2-build, E1), written into the entry order's data at creation -- the row
        # that member's tag-scoped exits read. None on every existing rule: nothing written.
        # Stamped ONLY on the entry path (flat or long: a new long or an add to it). A buy that
        # COVERS this expert's short is an exit of the position the short's own entry opened: its
        # close order is not an entry row, so it carries no member tag (the tag names who OPENED
        # a position, and EntryTagCondition reads it off the entry row only).
        self.entry_tag = coerce_entry_tag(entry_tag)
        # The member's structure_share CAP (percent of the sleeve), copied by the evaluator off the
        # rule's own ``structure_share`` leaf. It is NOT written to the order row: it rides the sizing
        # candidate (``trade_cycle.build_entry_candidate``) into ``TradeRiskManagement``, which keeps
        # the member within it where the stock is sized. None on every rule without that leaf.
        self.share_cap_pct = None if share_cap_pct is None else coerce_share_cap_pct(share_cap_pct)
        if self.share_cap_pct is not None and self.entry_tag is None:
            raise ValueError("BuyAction: a share cap needs an entry_tag (the member whose share it caps)")

    def _equity_lot_size(self) -> int:
        """The round lot IN THE EQUITY BOOK'S UNIT.

        ``lot_size`` is only ever set by the option-OVERLAY strategies (O_CC / O_PP: the
        launcher's ``_with_round_lot_entry``), and it means "the shares one contract
        delivers" -- 100 AS-TRADED shares. On a split-adjusted backtest book that is
        ``100 x k`` adjusted shares (NFLX 2024: 1,000), via the same account seam the
        cover check uses (``OptionsAccountInterface.option_shares_in_equity_units``). Live,
        and on any account that cannot hold options, it is the configured int unchanged."""
        lot = int(self.lot_size)
        if not isinstance(self.account, OptionsAccountInterface):
            return lot
        return int(self.account.option_shares_in_equity_units(self.instrument_name, lot))

    def execute(self, quantity: Optional[float] = None) -> "TradeActionResult":
        """
        Create a pending buy order for the instrument.
        The RiskManager will review, set quantity, and submit the order.
        
        Args:
            quantity: Optional quantity to buy. If not provided, will be set to 0 (pending review)
            
        Returns:
            TradeActionResult object containing execution results
        """
        try:
            # NETTING: a BUY while this expert is SHORT covers the short and never flips it.
            # Without this the buy became a fresh ENTRY: the risk manager sized it as a new long
            # (not capped at the short), submit_order opened a second, BUY-side Transaction with
            # a safeguard SELL stop under it, and at the backtest account the fill first bought
            # the short back and then went long with the rest. Unreachable without a short, so
            # flat and long books (every long-only run) take the path below exactly as before.
            own = self._own_equity_transactions()
            if own:
                longs, shorts = self._split_by_side(own)
                if shorts and longs:
                    message = (f"Refusing to buy {self.instrument_name}: this expert holds both a "
                               f"long and a short (a legacy hedge); a buy cannot tell whether to "
                               f"cover the short or add to the long")
                    logger.error(f"BuyAction: {message} (long {[t.id for t in longs]}, short "
                                 f"{[t.id for t in shorts]})")
                    return self.create_and_save_action_result(
                        action_type=ExpertActionType.BUY.value, success=False, message=message,
                        data={"long_transaction_ids": [t.id for t in longs],
                              "short_transaction_ids": [t.id for t in shorts],
                              "closed_transaction_ids": []})
                if shorts:
                    return self._cover_own_short(shorts)

            # Create PENDING order with quantity=0 (to be determined by risk management)
            # Risk management will calculate quantity based on:
            # - Available buying power
            # - Risk management rules
            # - Position sizing strategies
            if quantity is None:
                quantity = 0.0  # 0 indicates pending review by risk management
            
            current_price = self.get_current_price()
            if current_price is None:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.BUY.value,
                    success=False,
                    message=f"Cannot get current price for {self.instrument_name}",
                    data={"closed_transaction_ids": []}
                )
            
            # Create PENDING order record (not submitted to broker yet)
            extra_data = {"lot_size": self._equity_lot_size()} if self.lot_size else {}
            if self.entry_tag is not None:
                extra_data[ORDER_ENTRY_TAG_KEY] = self.entry_tag
            order_id = self.create_order_record(
                side="buy",
                quantity=quantity,
                order_type="market",
                extra_data=extra_data or None
            )
            
            if not order_id:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.BUY.value,
                    success=False,
                    message="Failed to create order record",
                    data={"closed_transaction_ids": []}
                )
            
            # Order stays in PENDING status for risk management review
            # RiskManager will call account.submit_order() after setting quantity
            logger.info(f"Created PENDING buy order {order_id} for {self.instrument_name} - awaiting risk management review")
            
            return self.create_and_save_action_result(
                action_type=ExpertActionType.BUY.value,
                success=True,
                message=f"Buy order created for {self.instrument_name} (pending risk management review)",
                data={"order_id": order_id, "status": "PENDING"}
            )
                
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error creating buy order for {self.instrument_name}: {e}", exc_info=True)
            return self.create_and_save_action_result(
                action_type=ExpertActionType.BUY.value,
                success=False,
                message=f"Error creating buy order: {str(e)}",
                # It may have been covering a short when it raised: the evaluator adjusts nothing.
                data={"close_uncertain": True}
            )
    
    def _cover_own_short(self, shorts) -> "TradeActionResult":
        """Buy back (``percent`` of) this expert's short; gated on enable_sell, the permission
        that opened it. A fetch failure refuses, as for a sell."""
        from ba2_common.core.portfolio_allocation import PositionFetchFailed

        if not self.selling_enabled():
            return self._refused(ExpertActionType.BUY.value, (
                f"Refusing to buy {self.instrument_name}: covering a short needs enable_sell, "
                f"which is off for this expert"), missing_setting="enable_sell")
        try:
            broker_position = self.get_current_position()
        except PositionFetchFailed as e:
            logger.error(f"BuyAction refusing to cover {self.instrument_name}: {e}")
            return self.create_and_save_action_result(
                action_type=ExpertActionType.BUY.value, success=False,
                message=(f"Position book unverified for {self.instrument_name} "
                         f"(broker position fetch failed) - refusing to cover the short"),
                data={"position_fetch_failed": True, "closed_transaction_ids": []})
        return self._close_own_position(shorts, broker_position, ExpertActionType.BUY.value,
                                        "Buy covers the short")

    def get_description(self) -> str:
        """Get description of buy action."""
        return f"Create pending buy order for {self.instrument_name} (awaiting risk management review)"


class CloseAction(TradeAction):
    """Close existing position (buy to cover short or sell long position)."""

    def execute(self) -> "TradeActionResult":
        """
        Close the existing position for the instrument.

        When an existing_order with a transaction_id is available (open_positions
        use case), delegates to AccountInterface.close_transaction() which:
        - Uses transaction.quantity (correct per-expert qty, not broker total)
        - Passes is_closing_order=True to bypass the opposite-position (netting) entry check
        - Handles existing close orders, ERROR retries, WAITING_TRIGGER cleanup

        Returns:
            TradeActionResult object containing execution results
        """
        try:
            # Preferred path: delegate to close_transaction() when we have a transaction
            if self.existing_order and self.existing_order.transaction_id:
                transaction_id = self.existing_order.transaction_id

                if not self.submit_to_broker:
                    logger.info(
                        f"CloseAction: automated trade modification disabled — "
                        f"skipping close_transaction({transaction_id}) for {self.instrument_name}"
                    )
                    return self.create_and_save_action_result(
                        action_type=ExpertActionType.CLOSE.value,
                        success=True,
                        message=f"Close action deferred for {self.instrument_name} (awaiting manual review)",
                        data={"transaction_id": transaction_id, "status": "PENDING",
                              "closed_transaction_ids": [transaction_id]}
                    )

                logger.info(
                    f"CloseAction: delegating to close_transaction({transaction_id}) "
                    f"for {self.instrument_name}"
                )
                result = self.account.close_transaction(transaction_id)

                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=result.get("success", False),
                    message=result.get("message", "Unknown result"),
                    data={
                        "transaction_id": transaction_id,
                        "closed_transaction_ids": [transaction_id],
                        "close_order_id": result.get("close_order_id"),
                        "canceled_count": result.get("canceled_count", 0),
                        "deleted_count": result.get("deleted_count", 0),
                    }
                )

            # Fallback: no transaction context — use broker position (legacy path)
            from ba2_common.core.portfolio_allocation import PositionFetchFailed
            try:
                current_position = self.get_current_position()
            except PositionFetchFailed as e:
                # Refuse, as for a confirmed-flat book — but do not claim the book is empty.
                logger.error(f"CloseAction refusing {self.instrument_name}: {e}")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=False,
                    message=(f"Position book unverified for {self.instrument_name} "
                             f"(broker position fetch failed) - refusing to close"),
                    data={"position_fetch_failed": True}
                )
            if current_position is None or current_position == 0:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=False,
                    message=f"No position to close for {self.instrument_name}",
                    data={}
                )
            side = "sell" if current_position > 0 else "buy"
            quantity = abs(current_position)

            order_id = self.create_order_record(
                side=side,
                quantity=quantity,
                order_type="market"
            )
            if not order_id:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=False,
                    message="Failed to create order record",
                    data={}
                )

            order_record = get_instance(TradingOrder, order_id)
            if not order_record:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=False,
                    message="Failed to retrieve order record",
                    data={}
                )

            if not self.submit_to_broker:
                logger.info(f"Automated trade modification disabled - leaving order {order_id} in PENDING state for manual review")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=True,
                    message=f"Close order created in PENDING state for {self.instrument_name} (awaiting manual review)",
                    data={"order_id": order_id, "status": "PENDING"}
                )

            submit_result = self.account.submit_order(order_record, is_closing_order=True)

            if submit_result is not None:
                if hasattr(submit_result, 'account_order_id') and submit_result.account_order_id:
                    new_broker_id = str(submit_result.account_order_id)
                    if order_record.broker_order_id and order_record.broker_order_id != new_broker_id:
                        logger.warning(
                            f"Order {order_record.id} already has broker_order_id={order_record.broker_order_id}, "
                            f"not overwriting with: {new_broker_id}"
                        )
                    else:
                        order_record.broker_order_id = new_broker_id
                    order_record.status = OrderStatus.OPEN.value
                    update_instance(order_record)

                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=True,
                    message=f"Close order submitted for {self.instrument_name}",
                    data={"order_id": order_id, "broker_order_id": getattr(submit_result, 'account_order_id', None)}
                )
            else:
                order_record.status = OrderStatus.CANCELED.value
                update_instance(order_record)
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE.value,
                    success=False,
                    message=f"Failed to submit close order",
                    data={}
                )

        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error executing close action for {self.instrument_name}: {e}", exc_info=True)
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE.value,
                success=False,
                message=f"Error executing close action: {str(e)}",
                data={}
            )
    
    def get_description(self) -> str:
        """Get description of close action."""
        return f"Close existing position for {self.instrument_name} (sell long or buy to cover short)"


def resolve_min_take_profit_pct(expert_recommendation_id: Optional[int]) -> float:
    """Look up min_take_profit_percent from an ExpertRecommendation id, defaulting to 2.0 when
    unset, the recommendation can't be found, or the lookup itself fails (get_instance raises
    on a missing row rather than returning None) -- this is a best-effort default resolver, so a
    dangling/deleted recommendation id must never propagate as an exception. Standalone
    (ID-only) counterpart to AdjustTakeProfitAction._resolve_min_take_profit_pct, for callers
    with no in-memory ExpertRecommendation object -- e.g. TradeManager re-checking the floor
    post-fill, where only the parent order's expert_recommendation_id is available."""
    if not expert_recommendation_id:
        return 2.0
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import ExpertRecommendation
    try:
        rec = get_instance(ExpertRecommendation, expert_recommendation_id)
    except Exception:
        return 2.0
    return float(getattr(rec, "min_take_profit_percent", None) or 2.0) if rec else 2.0


# compute_tp_floor_price now lives in tpsl_fill_rebase (pure; shared with the fill-time re-base).
from ba2_common.core.tpsl_fill_rebase import compute_tp_floor_price  # noqa: E402,F401


class _AdjustPriceLevelAction(TradeAction):
    """
    Base class for TP and SL adjustment actions.

    Subclasses provide the handful of properties and hooks that differ between
    take-profit and stop-loss adjustments; all shared calculation, broker
    interaction, and persistence logic lives here.
    """

    # --- Subclass-provided class attributes ---
    _action_type: str          # e.g. ExpertActionType.ADJUST_TAKE_PROFIT.value
    _label: str                # Short label for log messages ("TP" / "SL")
    _long_label: str           # Human label ("Take profit" / "Stop loss")
    _price_key_prefix: str     # Key prefix for order.data ("tp" / "sl")
    _result_price_key: str     # Key in result data ("new_tp_price" / "new_sl_price")

    def __init__(self, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 target_price: Optional[float] = None,
                 reference_value: Optional[str] = None, percent: Optional[float] = None):
        super().__init__(instrument_name, account, order_recommendation, existing_order, expert_recommendation)
        self.target_price = target_price
        self.reference_value = reference_value
        self.percent = percent

    # --- Regime overlay -------------------------------------------------------------------
    # Lives on the SHARED base, not on a mixin, because there are TWO percent->price sites and
    # both must scale: execute() (single TP-or-SL adjustment) and compute_price() (the merged
    # TP+SL path TradeActionEvaluator uses for entry brackets -- the common case in backtests).
    # A mixin on the subclasses only would have covered execute(), leaving the dominant path
    # unscaled: the ATR failure mode this feature exists to avoid repeating.

    _regime_scale_setting: str = ""      # subclass names its gene; "" -> never scaled

    def _regime_scaled_percent(self) -> float:
        """``self.percent`` after the regime multiplier, or unchanged when it does not apply."""
        if not self._regime_scale_setting or self.percent is None:
            return self.percent
        from ba2_common.core.regime_overlay import get_stressed, regime_scale, scale_percent

        # Cheap gate FIRST. Resolving the expert costs a DB-backed get_expert_id() and this runs
        # per order per bar, so short-circuit on the process-global flag before touching it: on an
        # unstressed bar (and on every run with no regime published at all) nothing can scale, so
        # the lookup would be pure waste.
        stressed = get_stressed()
        if stressed is not True:
            return self.percent

        expert = self.resolve_expert()
        scale = regime_scale(expert, self._regime_scale_setting, stressed)
        if scale == 1.0:
            return self.percent          # exact no-op: do not even log
        scaled = scale_percent(self.percent, scale)
        logger.info(
            f"{self._label} regime overlay: stressed market -> {self._regime_scale_setting}"
            f"={scale:g}, offset {self.percent:+.2f}% -> {scaled:+.2f}%")
        return scaled

    # resolve_expert() is inherited from TradeAction (shared with SellAction's enable_sell read).

    def _position_is_long(self, order=None) -> Tuple[Optional[bool], str]:
        """``(is_long, source)``: the direction of the POSITION this TP/SL protects.

        THE SIDE OF THE POSITION, NOT THE RECOMMENDATION. This used to read the bar's
        recommendation FIRST and the order side only on a HOLD, so a LONG held through a
        SELL/UNDERWEIGHT bar was priced as a short: the stop-only path tightened it to the
        min-distance floor under the market, the TP-only path dropped the target to the minimum
        profit, and the merged path put the stop ABOVE the market and the target BELOW it (and the
        mirror for a short on a BUY bar). A recommendation says where the expert thinks the price
        goes; which side of it a protective level sits on is fixed by the position.

        Order of evidence: the order being adjusted (the position's entry order, or the entry just
        created), then its transaction, then -- only when neither exists -- the recommendation.
        ``is_long`` is None when nothing says."""
        order = order if order is not None else self.existing_order
        if order is not None:
            side = getattr(order, "side", None)
            side_str = str(side.value if hasattr(side, "value") else side or "").upper()
            if side_str in ("BUY", "SELL"):
                return side_str == "BUY", f"order {getattr(order, 'id', None)} side {side_str}"
            txn_id = getattr(order, "transaction_id", None)
            if txn_id:
                from ba2_common.core.models import Transaction
                try:
                    txn = get_instance(Transaction, txn_id)
                except InstanceNotFound:
                    # get_instance RAISES on a missing row (it never returns None): fall through
                    # to the recommendation rather than failing the adjustment.
                    txn = None
                if txn is not None:
                    return stop_is_long_position(txn), f"transaction {txn_id} side"
        if self.order_recommendation in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
            return True, f"recommendation {self.order_recommendation.value} (no order)"
        if self.order_recommendation in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
            return False, f"recommendation {self.order_recommendation.value} (no order)"
        return None, "nothing"

    def _regime_expert(self):
        """Former name of :meth:`resolve_expert`, kept as an alias."""
        return self.resolve_expert()

    # --- Hooks that subclasses override ---

    def _call_broker(self, transaction) -> bool:
        """Call the appropriate account method (adjust_tp or adjust_sl)."""
        raise NotImplementedError

    def _post_broker_hook(self, transaction) -> None:
        """Optional post-broker work (e.g. TP stores current_target_price metadata)."""
        pass

    def _enforce_minimum_distance(self) -> None:
        """Optional enforcement of minimum distance from open price (SL only)."""
        pass

    # --- Shared implementation ---

    def execute(self) -> "TradeActionResult":
        """Adjust the price level for existing order using account's adjust method."""
        try:
            if not self.existing_order:
                return self.create_and_save_action_result(
                    action_type=self._action_type,
                    success=False,
                    message=f"No existing order provided for {self._long_label.lower()} adjustment",
                    data={}
                )

            # The price the level is computed from (stamped below, before it reaches the account).
            # None = a literal target price of unknown origin.
            anchor_price = None
            # Calculate price if not directly provided
            if self.target_price is None:
                if self.reference_value is None or self.percent is None:
                    logger.error(f"No {self._long_label.lower()} price, reference_value, or percent provided for {self.instrument_name}")
                    return self.create_and_save_action_result(
                        action_type=self._action_type,
                        success=False,
                        message=f"Missing required parameters: {self._long_label.lower()} price or (reference_value + percent)",
                        data={}
                    )

                logger.info(f"{self._label} Calculation START for {self.instrument_name} - Order ID: {self.existing_order.id}, Side: {self.existing_order.side.upper()}, reference_value: {self.reference_value}, percent: {self.percent:+.2f}%")

                # Get reference price based on reference_value type
                from ba2_common.core.types import ReferenceValue
                reference_price = None

                if self.reference_value == ReferenceValue.ORDER_OPEN_PRICE.value:
                    reference_price = self.existing_order.limit_price

                    if reference_price is None:
                        reference_price = self.existing_order.open_price
                        if reference_price:
                            logger.info(f"{self._label} Reference: ORDER_OPEN_PRICE = ${reference_price:.2f} (from order.open_price - filled order)")
                        else:
                            logger.warning(f"Order {self.existing_order.id} is a market order with no filled price yet, falling back to current market price")
                            reference_price = self.get_current_price()
                            if reference_price:
                                logger.info(f"{self._label} Reference: ORDER_OPEN_PRICE -> CURRENT_PRICE = ${reference_price:.2f} (market order fallback)")
                            else:
                                logger.error(f"Cannot get current price for {self.instrument_name}")
                                return self.create_and_save_action_result(
                                    action_type=self._action_type,
                                    success=False,
                                    message=f"Cannot determine reference price for market order - no filled price or current market price available",
                                    data={}
                                )
                    else:
                        logger.info(f"{self._label} Reference: ORDER_OPEN_PRICE = ${reference_price:.2f} (from order.limit_price)")

                elif self.reference_value == ReferenceValue.CURRENT_PRICE.value:
                    reference_price = self.get_current_price()
                    if reference_price is None:
                        logger.error(f"Cannot get current price for {self.instrument_name}")
                        return self.create_and_save_action_result(
                            action_type=self._action_type,
                            success=False,
                            message=f"Cannot get current market price for {self.instrument_name}",
                            data={}
                        )
                    logger.info(f"{self._label} Reference: CURRENT_PRICE = ${reference_price:.2f} (from market data)")

                elif self.reference_value == ReferenceValue.EXPERT_TARGET_PRICE.value:
                    if self.existing_order and self.existing_order.expert_recommendation_id:
                        from ba2_common.core.db import get_instance
                        from ba2_common.core.models import ExpertRecommendation
                        expert_rec = get_instance(ExpertRecommendation, self.existing_order.expert_recommendation_id)
                        if expert_rec and hasattr(expert_rec, 'price_at_date') and hasattr(expert_rec, 'expected_profit_percent'):
                            base_price = expert_rec.price_at_date
                            expected_profit = expert_rec.expected_profit_percent
                            anchor_price = base_price

                            logger.info(f"{self._label} Reference: EXPERT_TARGET_PRICE - base_price: ${base_price:.2f}, expected_profit: {expected_profit:.1f}%, action: {expert_rec.recommended_action}")

                            if expert_rec.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                                reference_price = base_price * (1 + expected_profit / 100)
                                logger.info(f"{self._label} Target (BUY): ${base_price:.2f} * (1 + {expected_profit:.1f}/100) = ${reference_price:.2f}")
                            elif expert_rec.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                                reference_price = base_price * (1 - expected_profit / 100)
                                logger.info(f"{self._label} Target (SELL): ${base_price:.2f} * (1 - {expected_profit:.1f}/100) = ${reference_price:.2f}")
                            else:
                                logger.error(f"Invalid recommendation action: {expert_rec.recommended_action}")
                                return self.create_and_save_action_result(
                                    action_type=self._action_type,
                                    success=False,
                                    message=f"Invalid recommendation action: {expert_rec.recommended_action}",
                                    data={}
                                )
                        else:
                            logger.error(f"Cannot get expert target price for order {self.existing_order.id} - missing price_at_date or expected_profit_percent")
                            return self.create_and_save_action_result(
                                action_type=self._action_type,
                                success=False,
                                message="Cannot get expert target price from recommendation",
                                data={}
                            )
                    else:
                        logger.error(f"No expert recommendation linked to order {self.existing_order.id}")
                        return self.create_and_save_action_result(
                            action_type=self._action_type,
                            success=False,
                            message="No expert recommendation available for target price",
                            data={}
                        )
                else:
                    logger.error(f"Unknown reference_value: {self.reference_value}")
                    return self.create_and_save_action_result(
                        action_type=self._action_type,
                        success=False,
                        message=f"Unknown reference_value: {self.reference_value}",
                        data={}
                    )

                if anchor_price is None:
                    anchor_price = reference_price
                # Determine position direction: the POSITION's side (see _position_is_long)
                is_long_position, direction_source = self._position_is_long()
                if is_long_position is not None:
                    logger.info(f"{self._label} Direction: {direction_source} -> "
                                f"{'LONG' if is_long_position else 'SHORT'} position")
                else:
                    logger.error(f"Cannot determine order direction for {self._label} calculation")
                    return self.create_and_save_action_result(
                        action_type=self._action_type,
                        success=False,
                        message=f"Cannot determine order direction for {self._label} calculation",
                        data={}
                    )

                # REGIME OVERLAY: scale the percent OFFSET (not the price) while the benchmark is
                # stressed. This is the single point where a configured percent becomes a price,
                # for BOTH take-profit and stop-loss, so the multiplier lands here once instead of
                # in each action subclass. Neutral (1.0) unless the genome enabled the overlay AND
                # the bar is stressed, so every persisted ruleset is bit-for-bit unchanged.
                eff_percent = self._regime_scaled_percent()

                # Apply price calculation based on position direction
                if is_long_position:
                    self.target_price = reference_price * (1 + eff_percent / 100)
                    logger.info(f"{self._label} Final (LONG/BUY): ${reference_price:.2f} * (1 + {eff_percent:+.2f}/100) = ${self.target_price:.2f}")
                else:
                    self.target_price = reference_price * (1 - eff_percent / 100)
                    logger.info(f"{self._label} Final (SHORT/SELL): ${reference_price:.2f} * (1 - {eff_percent:+.2f}/100) = ${self.target_price:.2f}")

                logger.info(f"{self._label} Calculation COMPLETE for {self.instrument_name} - Final {self._label} Price: ${self.target_price:.2f}")

            # Subclass hook: enforce minimum distance (SL overrides this)
            self._enforce_minimum_distance()

            # Call broker to adjust the price level
            try:
                if not self.existing_order.transaction_id:
                    logger.error(f"Order {self.existing_order.id} has no linked transaction")
                    return self.create_and_save_action_result(
                        action_type=self._action_type,
                        success=False,
                        message=f"Order {self.existing_order.id} has no linked transaction",
                        data={}
                    )

                from ba2_common.core.models import Transaction
                from ba2_common.core.db import get_instance
                transaction = get_instance(Transaction, self.existing_order.transaction_id)
                if not transaction:
                    logger.error(f"Transaction {self.existing_order.transaction_id} not found")
                    return self.create_and_save_action_result(
                        action_type=self._action_type,
                        success=False,
                        message=f"Transaction {self.existing_order.transaction_id} not found",
                        data={}
                    )

                # Stamp the anchor BEFORE the account builds anything from the level.
                from ba2_common.core.trade_cycle import record_level_anchor
                record_level_anchor(transaction.id, **{self._anchor_level: anchor_price})
                # Re-read: the account persists the object it is handed, and the copy loaded before
                # the stamp would write the stamp's meta_data back out (stale-copy overwrite).
                transaction = get_instance(Transaction, transaction.id) or transaction

                logger.debug(f"Calling {self._label.lower()} adjustment for transaction {transaction.id} with price ${self.target_price:.2f}")
                success = self._call_broker(transaction)

                if success:
                    logger.info(f"Successfully adjusted {self._long_label.lower()} for {self.instrument_name}: OCO/OTO order created/updated")

                    # Subclass hook: post-broker work (TP stores metadata)
                    self._post_broker_hook(transaction)
                else:
                    logger.warning(f"Failed to adjust {self._long_label.lower()} for {self.instrument_name}")
                    return self.create_and_save_action_result(
                        action_type=self._action_type,
                        success=False,
                        message=f"Failed to adjust {self._long_label.lower()} for {self.instrument_name}",
                        data={"order_id": self.existing_order.id}
                    )

                # Store percent target in order.data if reference is ORDER_OPEN_PRICE
                if self.reference_value and self.percent is not None and self.existing_order:
                    from ba2_common.core.types import ReferenceValue
                    if self.reference_value == ReferenceValue.ORDER_OPEN_PRICE.value:
                        if not self.existing_order.data:
                            self.existing_order.data = {}

                        self.existing_order.data[f'{self._price_key_prefix}_percent_target'] = round(self.percent, 2)
                        self.existing_order.data[f'{self._price_key_prefix}_reference_type'] = self.reference_value
                        self.existing_order.data[f'{self._price_key_prefix}_reference_price'] = round(self.existing_order.open_price, 2) if self.existing_order.open_price else None

                        update_instance(self.existing_order)
                        logger.info(f"Stored {self._label} percent target: {self.percent:.2f}% (reference: {self.reference_value}) in order {self.existing_order.id}")

                return self.create_and_save_action_result(
                    action_type=self._action_type,
                    success=True,
                    message=f"{self._long_label} adjusted for {self.instrument_name} to ${self.target_price:.2f}",
                    data={
                        "order_id": self.existing_order.id,
                        "transaction_id": transaction.id,
                        self._result_price_key: self.target_price
                    }
                )
            except Exception as set_error:
                logger.error(f"Failed to set {self._long_label.lower()} for order {self.existing_order.id}: {set_error}", exc_info=True)
                raise

        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error adjusting {self._long_label.lower()} for {self.instrument_name}: {e}", exc_info=True)
            return self.create_and_save_action_result(
                action_type=self._action_type,
                success=False,
                message=f"Error adjusting {self._long_label.lower()}: {str(e)}",
                data={"order_id": self.existing_order.id if self.existing_order else None}
            )

    #: "stop" / "tp": which ``tpsl_anchor`` slot this action's level lives in.
    @property
    def _anchor_level(self) -> str:
        return "stop" if self._price_key_prefix == "sl" else "tp"

    #: The price the last ``compute_price`` result was computed from (None = literal target).
    last_anchor_price: Optional[float] = None

    def compute_price(self, order: "TradingOrder") -> Optional[float]:
        """Calculate the price for the given order without submitting to broker."""
        self.last_anchor_price = None
        if self.target_price is not None:
            return self.target_price

        if self.reference_value is None or self.percent is None:
            return None

        from ba2_common.core.types import ReferenceValue
        reference_price = None

        if self.reference_value == ReferenceValue.ORDER_OPEN_PRICE.value:
            reference_price = order.limit_price or order.open_price
            if reference_price is None:
                reference_price = self.get_current_price()
        elif self.reference_value == ReferenceValue.CURRENT_PRICE.value:
            reference_price = self.get_current_price()
        elif self.reference_value == ReferenceValue.EXPERT_TARGET_PRICE.value:
            if order and order.expert_recommendation_id:
                from ba2_common.core.db import get_instance
                from ba2_common.core.models import ExpertRecommendation
                expert_rec = get_instance(ExpertRecommendation, order.expert_recommendation_id)
                if expert_rec and hasattr(expert_rec, 'price_at_date') and hasattr(expert_rec, 'expected_profit_percent'):
                    base_price = expert_rec.price_at_date
                    expected_profit = expert_rec.expected_profit_percent
                    self.last_anchor_price = base_price
                    if expert_rec.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                        reference_price = base_price * (1 + expected_profit / 100)
                    elif expert_rec.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                        reference_price = base_price * (1 - expected_profit / 100)

        if reference_price is None:
            return None
        if self.last_anchor_price is None:
            self.last_anchor_price = reference_price

        is_long, _source = self._position_is_long(order)
        if is_long is None:
            return None

        eff_percent = self._regime_scaled_percent()
        if is_long:
            return reference_price * (1 + eff_percent / 100)
        else:
            return reference_price * (1 - eff_percent / 100)

    def get_description(self) -> str:
        """Get description of the action."""
        price_desc = f" at ${self.target_price}" if self.target_price else " (auto-calculated)"
        return f"Set or adjust {self._long_label.lower()} order for {self.instrument_name}{price_desc}"

    def get_calculation_preview(self) -> Dict[str, Any]:
        """
        Get a preview of the calculation without executing.

        Returns:
            Dictionary with reference_price, percent, calculated_price, reference_type
        """
        preview = {
            "reference_type": self.reference_value,
            "percent": self.percent,
            "reference_price": None,
            "calculated_price": self.target_price
        }

        # If price already set, return it
        if self.target_price is not None:
            return preview

        # Try to calculate reference price
        if self.reference_value:
            from ba2_common.core.types import ReferenceValue, OrderRecommendation

            try:
                if self.reference_value == ReferenceValue.ORDER_OPEN_PRICE.value:
                    if self.existing_order:
                        preview["reference_price"] = self.existing_order.limit_price
                elif self.reference_value == ReferenceValue.CURRENT_PRICE.value:
                    preview["reference_price"] = self.get_current_price()
                elif self.reference_value == ReferenceValue.EXPERT_TARGET_PRICE.value:
                    expert_rec = self.expert_recommendation
                    if not expert_rec and self.existing_order and self.existing_order.expert_recommendation_id:
                        from ba2_common.core.db import get_instance
                        from ba2_common.core.models import ExpertRecommendation
                        expert_rec = get_instance(ExpertRecommendation, self.existing_order.expert_recommendation_id)

                    if expert_rec and hasattr(expert_rec, 'price_at_date') and hasattr(expert_rec, 'expected_profit_percent'):
                        base_price = expert_rec.price_at_date
                        expected_profit = expert_rec.expected_profit_percent

                        if expert_rec.recommended_action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
                            preview["reference_price"] = base_price * (1 + expected_profit / 100)
                        elif expert_rec.recommended_action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
                            preview["reference_price"] = base_price * (1 - expected_profit / 100)

                # Calculate final price
                if preview["reference_price"] and self.percent is not None:
                    is_long, _source = self._position_is_long()

                    if is_long:
                        preview["calculated_price"] = preview["reference_price"] * (1 + self.percent / 100)
                    else:
                        preview["calculated_price"] = preview["reference_price"] * (1 - self.percent / 100)

            except Exception as e:
                absorb_if_benign(e, InstanceNotFound)
                logger.debug(f"Error calculating {self._label} preview: {e}")

        return preview


class AdjustTakeProfitAction(_AdjustPriceLevelAction):
    """Adjust take profit level for an existing order."""

    _action_type = ExpertActionType.ADJUST_TAKE_PROFIT.value
    _label = "TP"
    _long_label = "Take profit"
    _price_key_prefix = "tp"
    _regime_scale_setting = "regime_tp_scale"
    _result_price_key = "new_tp_price"

    def __init__(self, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 take_profit_price: Optional[float] = None,
                 reference_value: Optional[str] = None, percent: Optional[float] = None):
        super().__init__(instrument_name, account, order_recommendation, existing_order,
                         expert_recommendation, target_price=take_profit_price,
                         reference_value=reference_value, percent=percent)
        self.take_profit_price = self.target_price  # backward-compat alias

    def _call_broker(self, transaction) -> bool:
        return self.account.adjust_tp(transaction, self.target_price, source="ruleset")

    def _post_broker_hook(self, transaction) -> None:
        """Store the current target price in the transaction's meta_data for TradeConditions.

        RE-READS the transaction instead of writing back the object ``execute`` loaded
        BEFORE the broker call. ``_call_broker`` above is ``account.adjust_tp``, and the
        live adapters persist the new take-profit through their OWN session
        (``AlpacaAccount.adjust_tp_sl`` re-fetches the row and commits it), so by the time
        this hook runs every column on the caller's copy is stale -- ``take_profit`` in
        particular is still the PRE-broker value, i.e. None on a fresh entry.
        ``db.update_instance`` copies every loaded column onto the row, so saving that
        stale copy overwrote the TP the broker had just written with NULL; the later
        ``initial_setup`` stop attachment then read that NULL, rebuilt the exit as
        stop-only and cancelled the TP leg (2026-09-10 production review, finding 1:
        transactions 203/204/205 lost their take-profits exactly this way).

        Only the freshly read object is mutated and saved, so this hook can never carry a
        pre-broker value back into the database.

        BACKTEST: the sql-less trade store returns the SAME object by identity, so
        ``fresh is transaction`` there and the re-read is a no-op -- no backtest decision,
        order or result changes.
        """
        from ba2_common.core.db import get_instance, update_instance
        from ba2_common.core.models import Transaction
        fresh = get_instance(Transaction, transaction.id)
        if not fresh.meta_data:
            fresh.meta_data = {}
        if "TradeConditionsData" not in fresh.meta_data:
            fresh.meta_data["TradeConditionsData"] = {}
        fresh.meta_data["TradeConditionsData"]["current_target_price"] = round(self.target_price, 2)
        update_instance(fresh)
        logger.info(f"Stored current_target_price=${self.target_price:.2f} in transaction {fresh.id} metadata for TradeConditions")

    def _resolve_min_take_profit_pct(self) -> float:
        """min_take_profit_percent snapshotted on the triggering ExpertRecommendation at
        signal time (mirrors expected_profit_percent's plumbing) -- defaults to 2.0 for rows
        created before this field existed, or when no recommendation is linked. Snapshotted
        rather than read live off an expert instance because TradeActions.py is shared by both
        the live engine and the backtest engine, and only a live expert-instance lookup would
        work in the live path."""
        rec = self.expert_recommendation
        if rec is not None:
            return float(getattr(rec, "min_take_profit_percent", None) or 2.0)
        if self.existing_order and self.existing_order.expert_recommendation_id:
            return resolve_min_take_profit_pct(self.existing_order.expert_recommendation_id)
        return 2.0

    def _enforce_minimum_distance(self) -> None:
        """Floor the TP so it's never closer than min_take_profit_pct%% to the REAL entry FILL
        price (order.limit_price -> order.open_price -> current-price fallback -- the SAME
        chain ORDER_OPEN_PRICE uses) regardless of which reference_value computed
        self.target_price. This is what actually catches an EXPERT_TARGET_PRICE-anchored TP
        that resolves too tight after real slippage on entry: that reference is computed from
        the recommendation's price_at_date, a stale signal-time price that never re-syncs to
        the real fill, so without this floor a slipped entry can silently erode the TP margin
        below the configured minimum.

        NOTE: for a fresh MARKET-order entry this runs in Phase 2, before the order is even
        submitted to the broker, so `limit_price`/`open_price` are both still None and this
        falls back to get_current_price() -- a live quote, not the actual fill. TradeManager
        re-checks this same floor (via compute_tp_floor_price) once the real fill is known,
        in _check_all_waiting_trigger_orders."""
        if not self.existing_order or self.target_price is None:
            return
        entry_price = self.existing_order.limit_price
        if entry_price is None:
            entry_price = self.existing_order.open_price
        if entry_price is None:
            entry_price = self.get_current_price()
        if not entry_price:
            return
        min_pct = self._resolve_min_take_profit_pct()
        side_str = str(self.existing_order.side.value if hasattr(self.existing_order.side, "value")
                       else self.existing_order.side).upper()
        is_long = side_str == "BUY"
        enforced_tp = compute_tp_floor_price(self.target_price, entry_price, min_pct, is_long)
        if enforced_tp is not None:
            actual_pct = (((self.target_price - entry_price) / entry_price) * 100 if is_long
                          else ((entry_price - self.target_price) / entry_price) * 100)
            logger.warning(
                f"TP enforcement: distance from entry {actual_pct:.2f}% below minimum "
                f"{min_pct}%. Adjusting TP from ${self.target_price:.2f} to "
                f"${enforced_tp:.2f} (entry: ${entry_price:.2f})"
            )
            self.target_price = enforced_tp
            self.take_profit_price = self.target_price

    def compute_price(self, order: "TradingOrder") -> Optional[float]:
        """Calculate the take-profit price, enforcing the same real-entry-relative minimum
        distance as _enforce_minimum_distance (see its docstring) -- used by the backtest
        engine's entry_action seeding, which calls compute_price directly rather than
        execute()."""
        price = super().compute_price(order)
        if price is None:
            return None

        entry_price = order.limit_price
        if entry_price is None:
            entry_price = order.open_price
        if entry_price is None:
            entry_price = self.get_current_price()
        if not entry_price:
            return price

        min_pct = self._resolve_min_take_profit_pct()
        is_long, _source = self._position_is_long(order)
        if is_long is None:
            return price

        enforced_price = compute_tp_floor_price(price, entry_price, min_pct, is_long)
        return enforced_price if enforced_price is not None else price


#: The expert setting that lets a RULESET move a stop further away, down to the trade's
#: max-loss stop. Declared on MarketExpertInterface (default False).
RULESET_SL_LOOSEN_SETTING = "allow_ruleset_sl_loosen"

#: ``ruleset_stop_policy`` reasons meaning "the existing stop stands; send nothing". Every other
#: reason means "apply the returned price". A request EQUAL to the existing stop is NOT in here:
#: it is applied, exactly as before the policy existed (the account treats it as unchanged).
RULESET_STOP_KEPT_REASONS = frozenset((
    "ratchet",                  # setting off: a looser request is refused (today's behaviour)
    "floor_would_loosen",       # setting on, the rule tightened; only the min-distance floor loosened
    "floor_exceeds_rule",       # setting on, the floor pushed a loosen past the rule's own price
    "no_max_loss_stop",         # setting on, but no bound was recorded: never loosen blind
    "existing_beyond_bound",    # setting on, existing already at/looser than the bound
    "bound_too_close",          # setting on, the clamped stop would break the min distance
    "bound_unverifiable",       # setting on, clamped, but no current price to check it against
))


def _stop_price_pair(a: float, b: float) -> Tuple[str, str]:
    """``$a``/``$b`` at 2 dp, or at 4 dp when they round to the same cents -- otherwise a log
    line reads "keeping $97.00 ... asked for $97.00, which would LOOSEN" and looks like a bug."""
    digits = 4 if round(a, 2) == round(b, 2) else 2
    return f"${a:.{digits}f}", f"${b:.{digits}f}"


def stop_is_long_position(transaction, fallback_order=None) -> bool:
    """The position direction a stop protects: the transaction's side, else the order's.

    Raises ValueError when neither names BUY or SELL. Reading an unknown side as SHORT (the
    old behaviour) inverts which way "looser" points, so the ratchet would let a long's stop
    fall. ``Transaction.side`` is a required column, so every real caller has one."""
    side = getattr(transaction, "side", None) or (
        fallback_order.side if fallback_order is not None else None)
    side_str = str(side.value if hasattr(side, "value") else side or "").upper()
    if side_str == "BUY":
        return True
    if side_str == "SELL":
        return False
    raise ValueError(
        f"cannot tell which way a stop protects transaction {getattr(transaction, 'id', None)}: "
        f"side {side!r} is neither BUY nor SELL")


def ruleset_sl_loosen_allowed(expert) -> bool:
    """``allow_ruleset_sl_loosen`` on ``expert``. No expert, or the setting absent -> False.

    Read through ``coerce_bool``: the GA writes bool genes as integers and older rows hold the
    JSON string "1", which must read True. A spelling ``coerce_bool`` cannot mean raises -- a
    garbled bool setting is a bug to surface, not a value to guess."""
    if expert is None:
        return False
    raw = expert.get_setting_with_interface_default(RULESET_SL_LOOSEN_SETTING, log_warning=False)
    if raw is None:
        return False
    from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
    return coerce_bool(raw)


def ruleset_stop_policy(transaction, requested: float, is_long: bool,
                        expert_getter: Callable[[], Any],
                        *, price_getter: Optional[Callable[[], Optional[float]]] = None,
                        rule_price: Optional[float] = None) -> Tuple[float, str]:
    """The stop a RULESET may set. Returns ``(price_to_apply, reason)``.

    THE ONE PLACE a ruleset stop-loss is decided, whatever kind of condition fired it and
    whichever evaluator branch carries it (the SL-only ``AdjustStopLossAction`` and the merged
    TP+SL ``adjust_tp_sl`` call both come through here).

    - no existing stop, or a TIGHTER (or equal) request -> ``requested``
    - LOOSER request, expert setting ``allow_ruleset_sl_loosen`` False (default) -> existing
      (the ratchet, exactly the behaviour before this policy existed)
    - LOOSER request, setting True, but the RULE's own price (``rule_price``, before the SL
      min-distance floor) was TIGHTER than or equal to the existing stop -> existing
      (``floor_would_loosen``). The floor pushes a stop that sits too close to the market
      further away; applied to a tighten or a trailing request it would turn it into a loosen,
      and a profit lock would unwind bar by bar down to the bound as the market falls. The
      loosen setting permits a RULE to loosen, not the floor.
    - LOOSER request, setting True, and the floor pushed it LOOSER than the rule's own price
      (``rule_price``) -> existing (``floor_exceeds_rule``). A loosen never goes past what the
      rule asked for: the rule's price sat too close to the market, and the floor's answer to
      that is not a licence to loosen further.
    - LOOSER request, setting True -> clamped at ``max_loss_stop_of(transaction)``: long
      ``max(requested, bound)``, short ``min(requested, bound)``, so the result is never looser
      than the bound and never looser than requested. Then:
        * bound ABSENT -> existing (never loosen without a recorded bound);
        * existing ALREADY at or looser than the bound -> existing. Clamping would move the stop
          CLOSER to the market -- a tightening nobody asked for, performed as a side effect of a
          request to loosen. The stop stays where it is instead;
        * the clamp moved the price (bound used instead of ``requested``) -> the bound must
          still pass the SL min-distance rule against the current price, which the caller
          applied to ``requested`` but which nobody applied to the bound. A bound that fails it
          (or sits through the market), or that cannot be checked for want of a price, is
          refused and the existing stop stands. It is never pushed further away to pass: that
          would break the max-loss bound.

    Every non-trivial outcome is logged at INFO naming existing / requested / bound / applied.
    The ratchet line keeps its historical text ("SL ratchet: keeping existing stop ...");
    operators grep for it.

    ``expert_getter`` and ``price_getter`` are zero-arg callables, called only on a loosening
    request, so the common tighten path does no expert lookup and no price fetch. A missing
    ``price_getter`` reads as "no current price". ``rule_price`` is the stop the rule itself
    computed, before the min-distance floor; None when the caller has no separate pre-floor
    price (then ``requested`` is taken to be the rule's price).

    Reasons listed in ``RULESET_STOP_KEPT_REASONS`` mean "the existing stop stands, send
    nothing"; the returned price is then the existing stop.
    """
    existing = getattr(transaction, "stop_loss", None)
    txn_id = getattr(transaction, "id", None)
    if not (existing and existing > 0) or not requested:
        return requested, "no_existing_stop"
    loosens = (requested < existing) if is_long else (requested > existing)
    if not loosens:
        return requested, "tighter_or_equal"

    direction = "long" if is_long else "short"
    ex_s, req_s = _stop_price_pair(existing, requested)
    if not ruleset_sl_loosen_allowed(expert_getter()):
        logger.info(
            f"SL ratchet: keeping existing stop {ex_s} for transaction {txn_id} "
            f"— ruleset asked for {req_s}, which would LOOSEN the {direction} stop"
        )
        return existing, "ratchet"

    # Checked AFTER the ratchet so the default-off log stays the historical "SL ratchet" line.
    if rule_price is not None and ((rule_price >= existing) if is_long else (rule_price <= existing)):
        rule_s, _ = _stop_price_pair(rule_price, existing)
        logger.info(
            f"SL floor would loosen: keeping existing stop {ex_s} for transaction {txn_id} — the "
            f"rule asked for {rule_s} (not looser than the {direction} stop), and only the SL "
            f"min-distance floor moved it to {req_s}; the floor may not loosen a stop "
            f"(applied={ex_s})"
        )
        return existing, "floor_would_loosen"

    if rule_price is not None and ((requested < rule_price) if is_long else (requested > rule_price)):
        rule_s, _ = _stop_price_pair(rule_price, requested)
        logger.info(
            f"SL floor exceeds rule: keeping existing stop {ex_s} for transaction {txn_id} — the "
            f"rule asked to loosen the {direction} stop to {rule_s}, which is too close to the "
            f"market; the SL min-distance floor moved it to {req_s}, past the rule's own price, "
            f"and a loosen never goes past what the rule asked for (applied={ex_s})"
        )
        return existing, "floor_exceeds_rule"

    from ba2_common.core.position_sizing import max_loss_stop_of
    bound = max_loss_stop_of(transaction)
    if bound is None:
        logger.info(
            f"SL loosen refused: keeping existing stop {ex_s} for transaction {txn_id} — ruleset "
            f"asked for {req_s} ({direction}), {RULESET_SL_LOOSEN_SETTING} is on but no max-loss "
            f"stop is recorded, so there is no bound to loosen to (bound=None, applied={ex_s})"
        )
        return existing, "no_max_loss_stop"

    beyond = (existing <= bound) if is_long else (existing >= bound)
    if beyond:
        logger.info(
            f"SL loosen: keeping existing stop {ex_s} for transaction {txn_id} — it is already at "
            f"or beyond the max-loss stop ${bound:.4f} ({direction}); ruleset asked for {req_s}. "
            f"Clamping would TIGHTEN it, which a loosen request must not do (applied={ex_s})"
        )
        return existing, "existing_beyond_bound"

    applied = max(requested, bound) if is_long else min(requested, bound)
    if applied == requested:
        logger.info(
            f"SL loosen: transaction {txn_id} {direction} stop {ex_s} -> {req_s} as the ruleset "
            f"asked; within the max-loss stop ${bound:.4f} (applied={req_s})"
        )
        return requested, "loosen_within_bound"

    # Clamped to the bound: the caller's min-distance check covered `requested`, not this.
    price = price_getter() if price_getter is not None else None
    if not price:
        logger.info(
            f"SL loosen refused: keeping existing stop {ex_s} for transaction {txn_id} — ruleset "
            f"asked for {req_s} ({direction}), clamped to the max-loss stop ${bound:.4f}, but no "
            f"current price is available to check its distance from the market (applied={ex_s})"
        )
        return existing, "bound_unverifiable"
    from ba2_common.config import get_min_tp_sl_percent
    min_pct = get_min_tp_sl_percent()
    distance_pct = ((price - bound) / price * 100) if is_long else ((bound - price) / price * 100)
    if distance_pct < min_pct:
        logger.info(
            f"SL loosen refused: keeping existing stop {ex_s} for transaction {txn_id} — ruleset "
            f"asked for {req_s} ({direction}), clamped to the max-loss stop ${bound:.4f}, which is "
            f"{distance_pct:.2f}% from the current price ${price:.2f}, below the {min_pct}% minimum "
            f"(applied={ex_s})"
        )
        return existing, "bound_too_close"
    logger.info(
        f"SL loosen clamped: transaction {txn_id} {direction} stop {ex_s} -> ${bound:.4f} — "
        f"ruleset asked for {req_s}, past the max-loss stop ${bound:.4f} (applied=${bound:.4f})"
    )
    return bound, "loosen_clamped"


class AdjustStopLossAction(_AdjustPriceLevelAction):
    """Adjust stop loss level for an existing order."""

    _action_type = ExpertActionType.ADJUST_STOP_LOSS.value
    _label = "SL"
    _long_label = "Stop loss"
    _price_key_prefix = "sl"
    _regime_scale_setting = "regime_stop_scale"
    _result_price_key = "new_sl_price"

    def __init__(self, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 stop_loss_price: Optional[float] = None,
                 reference_value: Optional[str] = None, percent: Optional[float] = None):
        super().__init__(instrument_name, account, order_recommendation, existing_order,
                         expert_recommendation, target_price=stop_loss_price,
                         reference_value=reference_value, percent=percent)
        self.stop_loss_price = self.target_price  # backward-compat alias
        #: The stop the RULE computed, before the SL min-distance floor moved it. Recorded by
        #: _enforce_minimum_distance (SL-only path) and compute_price (merged TP+SL path) and
        #: handed to ruleset_stop_policy, so the floor can never turn a tighten into a loosen.
        self.rule_price: Optional[float] = None

    def _call_broker(self, transaction) -> bool:
        # RATCHET BY DEFAULT: a ruleset-driven stop-loss may only TIGHTEN, never loosen. Without
        # this, an always-true SL rule (e.g. condition `has_position`) re-fires every management
        # run and (a) REPLACES the risk manager's safeguard stop with a looser one — the position
        # was SIZED off the safeguard distance, so the realized loss at stop exceeds
        # risk_per_trade_pct — and (b) UN-TRAILS profit-lock tiers: when price falls back under a
        # tier threshold the tier rule stops firing but the base SL rule still does, dropping the
        # stop back below the locked level. The expert setting allow_ruleset_sl_loosen opts into
        # loosening down to the trade's max-loss stop (the stop it was sized on) and no further.
        # The decision lives in ruleset_stop_policy, shared with the merged TP+SL branch of
        # TradeActionEvaluator. Scope is the ruleset path only — manual UI edits and the SmartRM
        # call account.adjust_sl directly with their own source and stay free to loosen.
        applied, reason = ruleset_stop_policy(
            transaction, self.target_price, stop_is_long_position(transaction, self.existing_order),
            self.resolve_expert, price_getter=self.get_current_price, rule_price=self.rule_price)
        self.target_price = applied  # result/data reflect the stop that stands
        self.stop_loss_price = applied
        if reason in RULESET_STOP_KEPT_REASONS:
            return True  # no-op success: the existing stop stands
        return self.account.adjust_sl(transaction, self.target_price, source="ruleset")

    def _post_broker_hook(self, transaction) -> None:
        # SL stores no metadata, so there is nothing to persist and -- unlike the TP hook
        # above -- no opportunity to write the pre-broker copy of the transaction back over
        # what ``account.adjust_sl`` just committed through its own session. If this ever
        # grows a write, it must re-read the transaction first for the reason documented on
        # AdjustTakeProfitAction._post_broker_hook.
        pass

    def _enforce_minimum_distance(self) -> None:
        """Enforce a minimum SL distance from CURRENT price, not open/entry price.

        Distance-from-current is direction-aware by construction: a proposed stop that's
        already comfortably far below current price (long) needs no adjustment, whether it's
        a fresh loss-limiting floor set at entry (current ~= open there) or a profit-locking
        tier/trailing stop that's since drifted far below a price that rallied hard. The
        floor only kicks in when the proposed stop sits too close to -- or on the wrong side
        of -- CURRENT price, which is the actual premature-stopout/whipsaw risk this guard
        exists to prevent. (The previous open-price-relative version couldn't distinguish
        "stop too tight" from "stop is a legitimate profit-lock above entry": a trailing stop
        is defined as current_price * (1 - pct/100), i.e. its distance FROM OPEN keeps
        shrinking as price rallies even though its distance from CURRENT price never changes
        -- so it kept getting clobbered back down to a guaranteed loss the moment it moved
        above entry.)"""
        self.rule_price = self.target_price    # before the floor: see ruleset_stop_policy
        if self.existing_order and self.target_price:
            current_price = self.get_current_price()
            if not current_price:
                return
            from ba2_common.config import get_min_tp_sl_percent
            min_tp_percent = get_min_tp_sl_percent()
            is_long = (self.existing_order.side.upper() == "BUY")

            if is_long:
                actual_percent = ((current_price - self.target_price) / current_price) * 100
                if actual_percent < min_tp_percent:
                    enforced_sl = current_price * (1 - min_tp_percent / 100)
                    logger.warning(
                        f"SL enforcement: distance from current price {actual_percent:.2f}% below minimum {min_tp_percent}%. "
                        f"Adjusting SL from ${self.target_price:.2f} to ${enforced_sl:.2f} (current: ${current_price:.2f})"
                    )
                    self.target_price = enforced_sl
                    self.stop_loss_price = self.target_price
            else:
                actual_percent = ((self.target_price - current_price) / current_price) * 100
                if actual_percent < min_tp_percent:
                    enforced_sl = current_price * (1 + min_tp_percent / 100)
                    logger.warning(
                        f"SL enforcement: distance from current price {actual_percent:.2f}% below minimum {min_tp_percent}%. "
                        f"Adjusting SL from ${self.target_price:.2f} to ${enforced_sl:.2f} (current: ${current_price:.2f})"
                    )
                    self.target_price = enforced_sl
                    self.stop_loss_price = self.target_price

    def compute_price(self, order: "TradingOrder") -> Optional[float]:
        """Calculate the stop loss price, enforcing minimum distance from CURRENT price.

        Same current-price-relative guard as _enforce_minimum_distance above (see its
        docstring for why open-price-relative was wrong for profit-locking stops)."""
        price = super().compute_price(order)
        self.rule_price = price    # before the floor: the merged branch hands it to the policy

        # Enforce minimum SL distance from current price
        if price is not None:
            current_price = self.get_current_price()
            if current_price:
                from ba2_common.config import get_min_tp_sl_percent
                min_pct = get_min_tp_sl_percent()

                is_long, _source = self._position_is_long(order)

                if is_long:
                    actual_pct = ((current_price - price) / current_price) * 100
                    if actual_pct < min_pct:
                        price = current_price * (1 - min_pct / 100)
                else:
                    actual_pct = ((price - current_price) / current_price) * 100
                    if actual_pct < min_pct:
                        price = current_price * (1 + min_pct / 100)

        return price


class IncreaseInstrumentShareAction(TradeAction):
    """Increase position size for an instrument to reach target allocation percentage."""
    
    def __init__(self, instrument_name: str, account: AccountInterface, 
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 target_percent: Optional[float] = None):
        """
        Initialize increase instrument share action.
        
        Args:
            instrument_name: Instrument name
            account: Account interface
            order_recommendation: Trade recommendation
            existing_order: Existing order (optional)
            expert_recommendation: Expert recommendation for linking
            target_percent: Target percentage of virtual equity (e.g., 15.0 for 15%)
        """
        super().__init__(instrument_name, account, order_recommendation, existing_order, expert_recommendation)
        self.target_percent = target_percent
    
    def execute(self) -> "TradeActionResult":
        """
        Increase position to reach target percentage of virtual equity.
        
        Returns:
            TradeActionResult object containing execution results
        """
        try:
            if self.target_percent is None or self.target_percent <= 0:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="Invalid target_percent provided",
                    data={}
                )
            
            # Get expert instance and virtual equity
            expert_instance_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
            if not expert_instance_id:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="No expert instance ID available",
                    data={}
                )
            
            from ba2_common.core.instance_resolver import get_instance_resolver
            expert = get_instance_resolver().get_expert_instance(expert_instance_id)
            if not expert:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=f"Expert instance {expert_instance_id} not found",
                    data={}
                )
            
            # Get total virtual equity from the tradable balance (allocated
            # capital, not just free cash)
            virtual_equity = expert.get_virtual_balance()
            if virtual_equity is None or virtual_equity <= 0:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="Cannot get virtual equity for expert",
                    data={}
                )
            
            # Max allowed per instrument, resolved the way TradeRiskManagement sizes with it:
            # the stored value, else the expert's DECLARED interface default. No hidden 10.0
            # here (CLAUDE.md): None means neither exists, and that is a refusal.
            max_percent_per_instrument = expert.get_setting_with_interface_default(
                'max_virtual_equity_per_instrument_percent', log_warning=False)
            if max_percent_per_instrument is None:
                message = (f"Expert {expert_instance_id} has no "
                           f"max_virtual_equity_per_instrument_percent setting and no declared "
                           f"default; refusing to size an increase of {self.instrument_name}")
                logger.error(message)
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=message,
                    data={}
                )
            # THE per-instrument cap -- the one the classic RM sizes against and the account's
            # pre-submit validation enforces (per_instrument_cap; regime overlay included). An
            # increase sized past it would be refused at submit in a stressed bar at a scale < 1.
            from ba2_common.core.per_instrument_cap import per_instrument_cap
            cap = per_instrument_cap(expert, virtual_equity, max_percent_per_instrument)
            max_allowed_percent = max_percent_per_instrument * cap.regime_scale
            if self.target_percent > max_allowed_percent:
                logger.warning(f"Target percent {self.target_percent}% exceeds max allowed {max_allowed_percent}%. Using max.")
                self.target_percent = max_allowed_percent

            # Calculate target position value (never above the cap itself: the percent above is
            # the same ceiling, but its product can differ from the cap's in the last bit)
            target_value = min(virtual_equity * (self.target_percent / 100.0), cap.value)

            # Get expert's own position (not broker total which includes other experts).
            # A FAILED read refuses: read as 0.0 it re-bought the full target on top of
            # the shares already held.
            from ba2_common.core.portfolio_allocation import PositionFetchFailed
            try:
                current_position_qty = self.get_expert_position()
            except PositionFetchFailed as e:
                message = (f"Expert position for {self.instrument_name} could not be read; "
                           f"refusing to size an increase ({e})")
                logger.error(message)
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=message,
                    data={}
                )
            if current_position_qty is None:
                # None now means only "no owning expert", which the instance-id check above
                # already excludes; kept as before (flat) rather than changing that path.
                current_position_qty = 0.0

            current_price = self.get_current_price()
            if current_price is None:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=f"Cannot get current price for {self.instrument_name}",
                    data={}
                )

            current_value = abs(current_position_qty) * current_price

            # Calculate additional value needed
            additional_value = target_value - current_value

            if additional_value <= 0:
                logger.info(f"Current position value ${current_value:.2f} already at or above target ${target_value:.2f}")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=f"Position already at target (current: {(current_value/virtual_equity*100):.1f}%, target: {self.target_percent}%)",
                    data={"current_value": current_value, "target_value": target_value}
                )

            # Check available balance. get_account_info() is a pydantic TradeAccount on
            # Alpaca (no .get()), a dict on IBKR/TastyTrade and None on auth failure, so
            # read it through the broker-agnostic snapshot seam instead. buying_power is
            # None when the broker did not publish one -- refuse to size rather than
            # substituting a number (platform rule: no fallback values for balances).
            snapshot = self.account.get_account_snapshot()
            account_balance = snapshot.buying_power
            if account_balance is None:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=f"Buying power unavailable for account {self.account.id}",
                    data={},
                )
            clamped_to_buying_power = additional_value > account_balance
            if clamped_to_buying_power:
                logger.warning(f"Additional value ${additional_value:.2f} exceeds available balance ${account_balance:.2f}")
                additional_value = account_balance

            # FLOOR, never round, and never `max(1.0, ...)`. The clamp above is the only
            # thing standing between this action and an order the account cannot pay for,
            # and `max(1.0, round(x))` defeated it outright: 0 buying power still emitted
            # a BUY 1, and $150 of buying power at $100 a share emitted a BUY 2. The
            # downstream catch is SmartRiskManagerQueue's own broken pydantic .get(), so
            # nothing reliably rejects an oversized order on Alpaca today -- the number
            # has to be right here.
            additional_qty = float(math.floor(additional_value / current_price))

            if additional_qty <= 0:
                # Emitting a doomed order is worse than declining: it fails at the broker,
                # leaves an ERROR row and tells the user nothing. Name the binding
                # constraint instead.
                message = (
                    f"Insufficient buying power for one share of {self.instrument_name} "
                    f"(${account_balance:.2f} available, ${current_price:.2f} per share)"
                    if clamped_to_buying_power else
                    f"Increase of ${additional_value:.2f} is less than one share of "
                    f"{self.instrument_name} at ${current_price:.2f}"
                )
                logger.info(f"Not increasing {self.instrument_name}: {message}")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=message,
                    data={"current_value": current_value, "target_value": target_value,
                          "buying_power": account_balance},
                )

            logger.info(f"Increasing {self.instrument_name}: expert_qty={current_position_qty}, additional={additional_qty}, "
                       f"target_value=${target_value:.2f} ({self.target_percent}% of ${virtual_equity:.2f})")

            # Determine side based on current position or recommendation
            if current_position_qty >= 0:
                side = "BUY"
            else:
                side = "SELL"  # Short position - sell more
            
            # Create market order. create_order_record() ALREADY persists the row and
            # returns its integer id (see SellAction, which uses it correctly) -- the old
            # code fed that int back into add_instance(), raising UnmappedInstanceError
            # ("Class 'builtins.int' is not mapped") on every single invocation.
            order_id = self.create_order_record(
                side=side,
                quantity=additional_qty,
                order_type="market"
            )

            if not order_id:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="Failed to create order record",
                    data={}
                )

            logger.info(f"Created increase share order {order_id}: {side} {additional_qty} {self.instrument_name}")
            
            return self.create_and_save_action_result(
                action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                success=True,
                message=f"Created order to increase {self.instrument_name} to {self.target_percent}% of portfolio",
                data={
                    "order_id": order_id,
                    "quantity": additional_qty,
                    "side": side,
                    "current_percent": (current_value / virtual_equity * 100),
                    "target_percent": self.target_percent
                }
            )
            
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error executing increase instrument share action for {self.instrument_name}: {e}", exc_info=True)
            return self.create_and_save_action_result(
                action_type=ExpertActionType.INCREASE_INSTRUMENT_SHARE.value,
                success=False,
                message=f"Error: {str(e)}",
                data={}
            )
    
    def get_description(self) -> str:
        """Get description of increase instrument share action."""
        return f"Increase {self.instrument_name} position to {self.target_percent}% of virtual equity"


class DecreaseInstrumentShareAction(TradeAction):
    """Decrease position size for an instrument to reach target allocation percentage."""
    
    def __init__(self, instrument_name: str, account: AccountInterface, 
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 target_percent: Optional[float] = None):
        """
        Initialize decrease instrument share action.
        
        Args:
            instrument_name: Instrument name
            account: Account interface
            order_recommendation: Trade recommendation
            existing_order: Existing order (optional)
            expert_recommendation: Expert recommendation for linking
            target_percent: Target percentage of virtual equity (e.g., 5.0 for 5%)
        """
        super().__init__(instrument_name, account, order_recommendation, existing_order, expert_recommendation)
        self.target_percent = target_percent
    
    def execute(self) -> "TradeActionResult":
        """
        Decrease position to reach target percentage of virtual equity.
        Maintains minimum of 1 share if not fully closing.
        
        Returns:
            TradeActionResult object containing execution results
        """
        try:
            if self.target_percent is None or self.target_percent < 0:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="Invalid target_percent provided",
                    data={}
                )
            
            # Get expert instance and virtual equity
            expert_instance_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
            if not expert_instance_id:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="No expert instance ID available",
                    data={}
                )
            
            from ba2_common.core.instance_resolver import get_instance_resolver
            expert = get_instance_resolver().get_expert_instance(expert_instance_id)
            if not expert:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=f"Expert instance {expert_instance_id} not found",
                    data={}
                )
            
            # Get total virtual equity from the tradable balance (allocated
            # capital, not just free cash)
            virtual_equity = expert.get_virtual_balance()
            if virtual_equity is None or virtual_equity <= 0:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="Cannot get virtual equity for expert",
                    data={}
                )
            
            # Calculate target position value
            target_value = virtual_equity * (self.target_percent / 100.0)

            # Get expert's own position (not broker total which includes other experts).
            # A FAILED read refuses as such, not as "No position to decrease".
            from ba2_common.core.portfolio_allocation import PositionFetchFailed
            try:
                current_position_qty = self.get_expert_position()
            except PositionFetchFailed as e:
                message = (f"Expert position for {self.instrument_name} could not be read; "
                           f"refusing to size a decrease ({e})")
                logger.error(message)
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=message,
                    data={}
                )
            if current_position_qty is None or current_position_qty == 0:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="No position to decrease",
                    data={}
                )

            current_price = self.get_current_price()
            if current_price is None:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=f"Cannot get current price for {self.instrument_name}",
                    data={}
                )

            current_value = abs(current_position_qty) * current_price

            # Calculate reduction needed
            reduction_value = current_value - target_value

            if reduction_value <= 0:
                logger.info(f"Current position value ${current_value:.2f} already at or below target ${target_value:.2f}")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=f"Position already at target (current: {(current_value/virtual_equity*100):.1f}%, target: {self.target_percent}%)",
                    data={"current_value": current_value, "target_value": target_value}
                )

            # Calculate quantity to sell. FLOOR, and cap at what is actually held:
            # `round()` rounds UP, and the "keep at least 1 share" clamp below is gated
            # on `target_percent > 0`, so a 0% target on a 2.6-share holding produced a
            # SELL 3 -- an oversell straight into a 0.4-share SHORT. get_expert_position()
            # returns this EXPERT's slice while the broker nets every expert into one
            # position, so that oversell can even SUCCEED, by taking shares off another
            # expert. Flooring under-trims instead, which is recoverable.
            reduction_qty = min(math.floor(reduction_value / current_price),
                                abs(current_position_qty))

            if reduction_qty <= 0:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message=(f"Reduction of ${reduction_value:.2f} is less than one share "
                             f"of {self.instrument_name} at ${current_price:.2f}"),
                    data={"current_value": current_value, "target_value": target_value},
                )

            # Ensure we keep at least 1 share if not closing completely
            remaining_qty = abs(current_position_qty) - reduction_qty
            if self.target_percent > 0 and remaining_qty < 1:
                # Adjust to keep minimum 1 share
                reduction_qty = abs(current_position_qty) - 1
                if reduction_qty < 1:
                    return self.create_and_save_action_result(
                        action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                        success=False,
                        message="Cannot reduce position while maintaining minimum 1 share",
                        data={}
                    )

            logger.info(f"Decreasing {self.instrument_name}: expert_qty={current_position_qty}, reduction={reduction_qty}, "
                       f"target_value=${target_value:.2f} ({self.target_percent}% of ${virtual_equity:.2f})")

            # Determine side (opposite of current position)
            if current_position_qty > 0:
                side = "SELL"  # Close long position
            else:
                side = "BUY"   # Cover short position
            
            # Create market order. create_order_record() ALREADY persists the row and
            # returns its integer id (see SellAction, which uses it correctly) -- the old
            # code fed that int back into add_instance(), raising UnmappedInstanceError
            # ("Class 'builtins.int' is not mapped") on every single invocation. Same
            # defect as IncreaseInstrumentShareAction, but this path needs no
            # buying-power read to reach it, so it was broken on EVERY broker.
            order_id = self.create_order_record(
                side=side,
                quantity=reduction_qty,
                order_type="market"
            )

            if not order_id:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                    success=False,
                    message="Failed to create order record",
                    data={}
                )

            logger.info(f"Created decrease share order {order_id}: {side} {reduction_qty} {self.instrument_name}")
            
            return self.create_and_save_action_result(
                action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                success=True,
                message=f"Created order to decrease {self.instrument_name} to {self.target_percent}% of portfolio",
                data={
                    "order_id": order_id,
                    "quantity": reduction_qty,
                    "side": side,
                    "current_percent": (current_value / virtual_equity * 100),
                    "target_percent": self.target_percent,
                    "remaining_qty": remaining_qty
                }
            )
            
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error executing decrease instrument share action for {self.instrument_name}: {e}", exc_info=True)
            return self.create_and_save_action_result(
                action_type=ExpertActionType.DECREASE_INSTRUMENT_SHARE.value,
                success=False,
                message=f"Error: {str(e)}",
                data={}
            )
    
    def get_description(self) -> str:
        """Get description of decrease instrument share action."""
        return f"Decrease {self.instrument_name} position to {self.target_percent}% of virtual equity"


class EntryRecordSpotUnavailable(ValueError):
    """The option entry record needs the underlying's spot and none is usable (None, zero,
    non-finite). ``_submit_option_order`` turns it into a REFUSED entry -- logged at ERROR and
    returned as a failed action result -- before anything reaches the broker."""


class OptionGreeksSourceUndeclared(RuntimeError):
    """An options account that declares no ``OPTION_GREEKS_SOURCE`` tried to build an entry
    record: a defect on the account class. Logged at ERROR and stored as the record's
    ``error`` (the entry itself proceeds; see ``_entry_record_or_refusal``)."""


def _entry_payoff_legs(legs: List[OptionLeg], limit_price) -> Optional[List[PayoffLeg]]:
    """``PayoffLeg``s equivalent to ONE contract of an entry order, or None when underivable.

    Per-leg premiums are gone by the time the order is assembled -- builders price the
    structure as ONE net limit -- but the payoff at expiry depends on the individual
    premiums only through that net: every premium term in ``payoff_at`` is a
    spot-independent cash flow. So the net is carried on ONE carrier leg (a BUY leg for a
    net debit, a SELL leg for a net credit, divided by that leg's ratio) and every other
    leg is priced at zero; the payoff CURVE -- and therefore ``max_loss`` -- is identical
    to the true structure's.

    Sign conventions are the submit path's own: a MULTI-leg limit is the signed net
    (positive debit, negative credit -- the Alpaca MLEG convention every multi-leg
    builder follows), while a SINGLE-leg limit is the positive premium with the
    direction on the leg's side.

    None -- no derivation, NEVER a guess -- when any leg is missing its right or strike,
    the limit is not a finite number (or a negative single-leg premium, which the
    convention cannot mean), or no leg points the way the net does. The caller stamps
    nothing in that case; absence must never become a fabricated number downstream.
    """
    net = _payoff_numeric(limit_price)
    if net is None or not legs:
        return None
    if len(legs) == 1:
        if net < 0:
            return None                     # single-leg limits are positive by convention
        if legs[0].side == OrderDirection.SELL:
            net = -net                      # a sold single leg is a credit
    carrier = None
    if net != 0.0:
        want = OrderDirection.BUY if net > 0 else OrderDirection.SELL
        for i, leg in enumerate(legs):
            if leg.side == want:
                carrier = i
                break
        if carrier is None:
            return None                     # a net no leg's direction can express
    out: List[PayoffLeg] = []
    for i, leg in enumerate(legs):
        strike = _payoff_numeric(leg.strike)
        if leg.option_type not in (OptionRight.CALL, OptionRight.PUT) or strike is None:
            return None                     # cannot price a leg with no right or strike
        ratio = int(leg.ratio_qty or 1)
        out.append(PayoffLeg(
            kind="call" if leg.option_type == OptionRight.CALL else "put",
            side=leg.side,
            premium=(abs(net) / ratio) if i == carrier else 0.0,
            strike=strike, ratio=ratio))
    return out


#: Greppable marker on every refusal ``_backspread_shape_refusal`` emits, so the ratio
#: invariant can be told apart in a log from a thin chain or an exhausted budget. Same
#: discipline as ``option_economics.ARC_FLOOR_REFUSAL`` and
#: ``OptionsAccountInterface.ASSIGNMENT_CAPACITY_REFUSAL``.
BACKSPREAD_SHAPE_REFUSAL = "not a covered 1x2 backspread"

#: The 1x2 ratio, as two named numbers rather than two literals sprinkled through the two
#: builders. ONE short against TWO longs is the whole structure: it is what makes the short
#: covered, what makes the upside slope positive on the call version, and what puts the
#: worst case at the LONG strike instead of at infinity. Changing either number without
#: changing ``_backspread_shape_refusal`` is the mutation the shape guard exists to catch.
BACKSPREAD_SHORT_RATIO = 1
BACKSPREAD_LONG_RATIO = 2


def _backspread_shape_refusal(legs: List[OptionLeg], *, option_type: OptionRight
                              ) -> Optional[str]:
    """Why ``legs`` is NOT a covered 1x2 backspread -- or ``None`` when it is.

    THE INVERTED RATIO IS THE FAILURE THIS EXISTS FOR. Swap the two ratios and a call
    backspread becomes 2 SHORT calls against 1 long: a net-uncovered short call, whose loss
    at expiry grows without limit as the underlying rises. That structure must never reach
    the broker, and "must never" has to be a check on the LEGS rather than a promise in a
    docstring -- the legs are the only artefact the submit path actually sends.

    Structural, and deliberately not a payoff question. ``option_payoff.max_loss`` also
    refuses the flipped CALL shape (its ``upside_slope`` guard reports UNBOUNDED), but it
    cannot refuse the flipped PUT shape: 2 short puts against 1 long put is bounded below --
    UNBOUNDED is a fact about short calls, not about naked-ness -- so it would come back
    MEASURED and submit as a structure whose short leg nobody covers. That shape already has
    a builder of its own (``OpenPutRatioSpreadAction``, the FRONTspread), which reserves the
    full short-strike notional for exactly that reason; arriving at it through this builder
    would reserve the wing width instead. So the ratio is checked here, and the payoff gate
    runs as well, and neither is redundant with the other.

    Every clause is an admission requirement, not a preference:

    * exactly two legs, same right, same expiry -- the payoff derivation and the reserve
      both price a single-expiry two-strike structure;
    * exactly one SELL leg at ratio 1 and one BUY leg at ratio 2 (``BACKSPREAD_*_RATIO``);
    * the LONG leg further OTM than the short (calls: higher strike; puts: lower), which is
      what puts the trough between the strikes and makes the structure long convexity.
    """
    if len(legs) != 2:
        return (f"{BACKSPREAD_SHAPE_REFUSAL}: {len(legs)} legs (a 1x2 backspread has "
                f"exactly 2)")
    for leg in legs:
        if leg.option_type != option_type:
            return (f"{BACKSPREAD_SHAPE_REFUSAL}: leg {leg.contract_symbol} is "
                    f"{leg.option_type}, not {option_type}")
        if leg.strike is None or leg.expiry is None:
            return (f"{BACKSPREAD_SHAPE_REFUSAL}: leg {leg.contract_symbol} carries no "
                    f"strike/expiry, so the ratio cannot be verified")
    if legs[0].expiry != legs[1].expiry:
        return (f"{BACKSPREAD_SHAPE_REFUSAL}: legs expire on different dates "
                f"({legs[0].expiry} vs {legs[1].expiry})")
    shorts = [l for l in legs if l.side == OrderDirection.SELL]
    longs = [l for l in legs if l.side == OrderDirection.BUY]
    if len(shorts) != 1 or len(longs) != 1:
        return (f"{BACKSPREAD_SHAPE_REFUSAL}: {len(shorts)} short and {len(longs)} long "
                f"legs (a 1x2 backspread has one of each)")
    short, long_ = shorts[0], longs[0]
    n_short = int(short.ratio_qty or 1)
    n_long = int(long_.ratio_qty or 1)
    if n_long <= n_short:
        # The inverted ratio, named for what it IS rather than for the arithmetic: on calls
        # this is an uncovered short call and the loss is unbounded above; on puts it is an
        # uncovered short put priced as if it were a spread.
        return (f"{BACKSPREAD_SHAPE_REFUSAL}: {n_short} short x {n_long} long is a "
                f"net-UNCOVERED short {option_type.value} -- the loss is UNBOUNDED above "
                f"on calls and reserved at the wrong basis on puts; refusing to submit it")
    if n_short != BACKSPREAD_SHORT_RATIO or n_long != BACKSPREAD_LONG_RATIO:
        return (f"{BACKSPREAD_SHAPE_REFUSAL}: ratio is {n_short}x{n_long}, not "
                f"{BACKSPREAD_SHORT_RATIO}x{BACKSPREAD_LONG_RATIO}")
    further_out = (long_.strike > short.strike if option_type == OptionRight.CALL
                   else long_.strike < short.strike)
    if not further_out:
        return (f"{BACKSPREAD_SHAPE_REFUSAL}: the long {option_type.value} strike "
                f"{long_.strike} is not further OTM than the short's {short.strike}")
    return None


def _measured_max_loss_per_contract(legs: List[OptionLeg], limit_price,
                                    stock_cover_price=None) -> Optional[float]:
    """Dollars ONE contract of this order can lose -- ONLY when that is a measurement.

    ``option_payoff.max_loss`` is tri-state and only ``MEASURED`` yields a number.
    UNBOUNDED (a short call with no cover among the order's own legs or supplied
    beside them) and UNMEASURABLE (an underivable leg set, a broken quote) both return
    None here and the submit path stamps NOTHING: absence of
    ``data["max_loss_per_contract"]`` is the "contracts that support it" gate for the
    ``loss_pct_of_max_loss`` exit condition, enforced by data rather than by a runtime
    special case at evaluation time.

    THE CORRECTED S6 RULE (2026-08-30): the predicate is the MEASURED payoff, never
    "is this structure a naked short". A naked short PUT is bounded below -- strike
    minus credit, at an underlying of zero -- so it IS measured and IS stamped; only
    short calls (and short stock) are genuinely unbounded.

    THE STOCK COVER (2026-08-31, operator decision; SCOPED by review finding M3,
    2026-09-01): a covered call's cover is held stock OUTSIDE the order's legs, so from
    the legs alone its short call reads UNBOUNDED. A caller that has VERIFIED the
    account actually holds (or simultaneously acquires) the covering shares may pass
    ``stock_cover_price`` -- the per-share price of the one 100-share lot backing each
    contract -- and the evaluator (which already supports stock legs; see ``PayoffLeg``)
    then measures the true structure: (cover price - credit) x 100. An unmeasurable
    cover price refuses to measure (None), never fabricates. The seam NEVER infers cover
    from the strategy name -- a bare short call submitted under the ``covered_call`` tag
    with no cover supplied still reads UNBOUNDED.

    WHO ASKS WITH A COVER, AND WHO DOES NOT. Only the RISK MANAGER's denominator
    (``_submit_option_order`` -> ``admit_option_entry``): the rails ask how much of the
    sleeve the whole position commits, and the stock is part of that position. The ORDER
    STAMP (``data["max_loss_per_contract"]``) asks the cover-free question and gets the
    cover-free answer, because it is ``loss_pct_of_max_loss``'s denominator against a
    numerator that is the OPTION legs' P&L alone -- see the comment at the stamp.
    """
    payoff_legs = _entry_payoff_legs(legs, limit_price)
    if payoff_legs is None:
        return None
    if stock_cover_price is not None:
        cover = _payoff_numeric(stock_cover_price)
        if cover is None or cover <= 0:
            return None                     # an unmeasurable cover cannot measure the structure
        payoff_legs = payoff_legs + [PayoffLeg(kind="stock", side=OrderDirection.BUY,
                                               premium=cover)]
    result = _payoff_max_loss(payoff_legs)
    if result.state != _PAYOFF_MEASURED:
        return None
    return result.amount


# Factory function to create actions based on action type
class _OptionEntryAction(TradeAction):
    """Shared base for option-entry actions (BuyCall / BullCallSpread / CoveredCall).

    Provides capability guard, chain fetch, contract selection, pct_equity
    sizing, and the submit_to_broker gate.

    TWO SUBCLASS CONTRACTS COEXIST, and that is a migration state, not a design.
    The 2026-08-27 resolve split (phase 2a) moved the seven PREMIUM-SIZED builders
    onto `_resolve()`, which selects contract(s), builds legs, computes the limit
    premium (buy@ask / sell@bid) and returns a `ResolvedStructure` carrying
    everything EXCEPT quantity -- the shared `_size_and_submit()` tail then sizes
    and submits it. The remaining ten (8 reserve-sized, 2 held-shares overlays)
    still implement `_build_and_submit()` and reach the broker themselves; the base
    `_resolve()` bridges them so `execute()` has one entry point for both.

    A refusal from either shape is the same thing: the `self._result(False, ...)`
    dict, NOT a typed `StructureRefusal`. `_result` persists a `TradeActionResult`
    row that the UI reads, so returning a pure value object would silently stop
    writing it.

    Phases 2b and 2c convert the other ten; when the last `_build_and_submit`
    definition is gone, the bridge in the base `_resolve()` should become a raise.
    """

    OPTION_TYPE: OptionRight = OptionRight.CALL

    #: The 1-contract sizing floor (plan 2026-09-24 Task 8), OFF unless a rule turns it on.
    #: Class-level so an action built without the ctor (the sizing tests use ``__new__``)
    #: reads it as off -- exactly like every config written before the flag existed.
    min_one_contract: bool = False
    #: Why the floor was considered and NOT applied on the latest sizing, appended to the
    #: budget refusal by ``_budget_refusal``; None whenever the floor played no part.
    _min_one_contract_note: Optional[str] = None
    #: True when the latest sizing's quantity came from the floor (recorded on the result).
    _min_one_contract_applied: bool = False
    #: The style-group MEMBER TAG (plan 2026-09-25 option-stage2-build, Task 1), None unless a
    #: rule carries one. Class-level for the same reason as ``min_one_contract``: an action
    #: built without the ctor reads it as absent, like every config written before it existed.
    entry_tag: Optional[int] = None

    def __init__(self, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation,
                 existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 strike_method: Optional[str] = None,
                 strike_param: Any = None,
                 dte_min: Optional[int] = None,
                 dte_max: Optional[int] = None,
                 sizing: Optional[float] = None,
                 min_open_interest: Optional[int] = None,
                 max_spread_pct: Optional[float] = None,
                 min_volume: Optional[int] = None,
                 wing_width_pct: Optional[float] = None,
                 min_arc: Optional[float] = None,
                 entry_cross: Optional[float] = None,
                 w_premium: Optional[float] = None,
                 w_iv: Optional[float] = None,
                 w_rvol: Optional[float] = None,
                 min_one_contract: Any = None,
                 entry_tag: Any = None,
                 **kwargs):
        super().__init__(instrument_name, account, order_recommendation,
                         existing_order, expert_recommendation)
        self.strike_method = strike_method
        self.strike_param = strike_param
        self.dte_min = dte_min
        self.dte_max = dte_max
        self.sizing = sizing
        self.min_open_interest = min_open_interest
        self.max_spread_pct = max_spread_pct
        # Minimum DAILY TRADED VOLUME for a contract to be selectable. Opt-in (None = off).
        # See option_selector.passes_liquidity: the cache has no open_interest, so volume is
        # the usable liquidity signal, and the fill engine's participation cap means a
        # too-thin contract yields an order that can never fill.
        self.min_volume = min_volume
        self.wing_width_pct = wing_width_pct
        # PREMIUM-RICHNESS floor: the minimum per-contract annualised return on collateral a
        # CREDIT structure must offer to be opened, as a FRACTION (0.15 == 15 %/yr). Opt-in
        # (None = no floor = today's "any positive net credit will do"). Read only by the
        # credit builders, via _refuse_if_arc_below_floor -- a debit structure posts no
        # collateral, so its return ON collateral is undefined rather than zero, and gating
        # it here would refuse every long option ever opened. See core.option_economics.
        self.min_arc = min_arc
        # ENTRY-QUOTE CONCESSION: the fraction of the contract's own MODELLED bid-ask spread
        # this entry gives up when it quotes (0 = the mid, 1 = the far touch). None/0.0 is the
        # pre-F3 quote exactly. Only a simulator that models a spread can answer it, so in
        # live it is inert by construction -- see core.option_entry_quote.
        self.entry_cross = entry_cross
        # SELECTION-POLICY WEIGHTS (the GA-wired genes, design 2026-08-29 §7). Built HERE,
        # EXPLICITLY, because this ctor ends in **kwargs: a weight forwarded under a name this
        # block does not store would be swallowed silently, and the gene would look wired at
        # every upstream layer while every pick ran the default policy. None/0.0 across the
        # board yields policy None -- the selector's legacy 27us path, byte-identical picks.
        # w_profit/w_rr are deliberately NOT accepted yet: no builder supplies the
        # structure_fn they need, so accepting them would create exactly the silently-inert
        # knob this comment warns about (see the launcher's weight-band table).
        weights = {"w_premium": w_premium, "w_iv": w_iv, "w_rvol": w_rvol}
        present = {k: float(v) for k, v in weights.items() if v is not None}
        # THE HARD RAIL, and it is here rather than in the editor because the editor is not the
        # only producer: a GA genome arrives through rule_builders, a deploy through
        # rules_convert, and a hand-edited EventAction row through neither. Every one of them
        # lands on this ctor, so this is the one place that can refuse a weight the search
        # could never have emitted. The editor validates too, ahead of this, only so the user
        # gets a message instead of a rule that saves and then builds no action.
        validate_wired_weights(present)
        # Stored as passed, so the three params are readable back off the action exactly like
        # every other forwarded selection param. WITHOUT this the keys would reach the ctor and
        # vanish into the signature, and an audit walking the action would report the rule as
        # carrying no weights while the policy below quietly ranked on them.
        self.w_premium = w_premium
        self.w_iv = w_iv
        self.w_rvol = w_rvol
        self.selection_policy = SelectionPolicy(**present) if any(present.values()) else None
        # 1-CONTRACT SIZING FLOOR (plan 2026-09-24 Task 8): see ``_size_by_cost``. Absent/None
        # is OFF, which is what every rule written before this flag carries. Read through
        # coerce_bool because the GA and the deploy path deliver bools as 1 / "1" as often as
        # True -- the "1" that once read back False is exactly how a gene the optimizer turned
        # ON ran OFF live. A spelling nothing can mean raises instead of being guessed at.
        # (Imported here, not at module top, so no line of this long file shifts: the
        # no-zero-coercion audit pins allowlisted sites by file:line.)
        from ba2_common.core.interfaces.ExtendableSettingsInterface import coerce_bool
        self.min_one_contract = False if min_one_contract is None else coerce_bool(min_one_contract)
        # STYLE-GROUP MEMBER TAG (plan 2026-09-25 option-stage2-build, Task 1): which member of
        # a composed option expert this entry belongs to. Stamped onto the PARENT order row at
        # submit (see ``_submit_option_order``) and read back by ``EntryTagCondition`` to scope
        # that member's exits. None (absent) on every rule not emitted by a style expert, and
        # then nothing is stamped -- byte-identical. Anything but a positive integer is REFUSED
        # here: the tag decides which exits may close the position, so it is never guessed at.
        self.entry_tag = coerce_entry_tag(entry_tag)

    # --- helpers ----------------------------------------------------------
    def _action_type_value(self) -> str:
        raise NotImplementedError

    def _supports_options(self) -> bool:
        return isinstance(self.account, OptionsAccountInterface)

    #: This action's decision label, read once (see ``_today``). A class default so an action
    #: built without ``__init__`` (test doubles) still starts unread.
    _decision_label = None

    def _today(self) -> date:
        """The 'now' date for DTE/expiry windows: the account's DECISION SESSION LABEL.

        ``OptionsAccountInterface.decision_label`` -- the session this decision's orders
        execute in -- on BOTH paths (BT/live option parity): live, the New York date of the
        (replay-aware) decision instant; backtest, N(D) for bar D, since bar D fills on the
        next bar. Before, the backtest anchored on D and live on the machine's
        ``date.today()``, one session (and a timezone) apart. DTE is calendar days from it.

        Read ONCE per action and reused by every ``_today`` site in it: one decision has one
        label. It is NOT the only read of the account's clock: each chain/quote fetch derives
        its volume data session from its own ``account.decision_label()`` call (once per
        fetch). Live, inside an enter-market decision pass, every one of those returns the
        pass's frozen instant and takes no clock read at all; outside a pass each is a
        separate ``replay_now`` read (recorded, in call order, under capture), so a decision
        straddling New York midnight could label its DTE and its chain volume differently.
        No fallback: an account that cannot say its label is not an options account, and a
        guessed date would move every expiry window."""
        label = self._decision_label
        if label is None:
            label = self.account.decision_label()
            self._decision_label = label
        return label

    #: The last spot ``_spot`` read (None until one is read): the value the builder selected
    #: strikes against, reused by the entry record so the record never re-reads a different
    #: price. A class default so an action built without ``__init__`` starts unread.
    _last_spot = None

    def _spot(self) -> Optional[float]:
        """Underlying mid price IN THE OPTION BASIS; fall back to the default price type.

        Read through ``OptionsAccountInterface.get_option_underlying_price`` -- the one option
        spot read (BT/live option parity, plan Part E2). Live it IS
        ``get_instrument_current_price`` (same arguments, same answer); a backtest converts
        the split-adjusted close into the as-traded basis the chain's strikes are quoted in,
        so a 5%-OTM pick on NFLX in 2024 lands near $580, not $58."""
        try:
            price = self.account.get_option_underlying_price(self.instrument_name, 'mid')
            if price is not None:
                self._last_spot = price
                return price
        except TypeError:
            # Mock/account without price_type support
            pass
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.debug(f"_spot mid lookup failed for {self.instrument_name}: {e}")
        try:
            price = self.account.get_option_underlying_price(self.instrument_name)
            if price is not None:
                self._last_spot = price
            return price
        except Exception as e:
            # The same handling ``get_current_price`` gives the default-type read.
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error getting current price for {self.instrument_name}: {e}", exc_info=True)
            return None

    def _contracts_coverable_by(self, held_equity_shares: float) -> int:
        """Whole contracts ``held_equity_shares`` (the equity book's unit) can back.

        ``floor(held / k / 100)`` with ``k = account.equity_shares_per_option_share`` -- a
        contract delivers 100 AS-TRADED shares (plan Part E3). ``k`` is 1 live, so this is the
        old ``floor(held / 100)`` there to the bit."""
        if not held_equity_shares or held_equity_shares <= 0:
            return 0
        k = self.account.equity_shares_per_option_share(self.instrument_name)
        if k == 1.0:
            return int(math.floor(held_equity_shares / 100.0))
        # round() first: 1000 adjusted shares / 10.000000000000002 must still be 100 shares.
        return int(math.floor(round(held_equity_shares / float(k), 6) / 100.0))

    def _expiry_window(self, today: date) -> Tuple[date, date]:
        """The [expiry_min, expiry_max] fetch window, or a LOUD config error.

        ``dte_max`` used to default to ``today`` when unset, so a rule with dte_min=30 and no
        dte_max asked the provider for the INVERTED window [today+30, today] — which of
        course returns nothing, and was then reported as "Empty option chain", i.e. as a data
        problem when it is a configuration problem. Same for dte_min > dte_max. A DTE window
        that cannot contain any expiry is never what the user meant, so say so."""
        if self.dte_max is None:
            raise OptionDteWindowError(
                f"Option DTE window for {self.instrument_name} is unusable: dte_max is not "
                f"set (dte_min={self.dte_min}), which asks for the empty/inverted expiry "
                f"window [today+{self.dte_min or 0}, today]. Set dte_max.")
        if self.dte_min is not None and self.dte_min > self.dte_max:
            raise OptionDteWindowError(
                f"Option DTE window for {self.instrument_name} is inverted: "
                f"dte_min={self.dte_min} > dte_max={self.dte_max}; no expiry can fall in it.")
        expiry_min = today + timedelta(days=self.dte_min) if self.dte_min is not None else today
        return expiry_min, today + timedelta(days=self.dte_max)

    def _chain(self, option_type: OptionRight) -> List[OptionContract]:
        today = self._today()
        expiry_min, expiry_max = self._expiry_window(today)
        return self.account.get_option_chain(
            self.instrument_name, expiry_min, expiry_max, option_type)

    def _select_call_put_pair_one_expiry(self, call_chain, put_chain, *, param, spot, liq,
                                         label, method="percent_otm", role="short"):
        """Pick a call and a put (two-leg or two-short structures) on ONE expiry.

        The call is chosen first; the put is then chosen from the put chain restricted to
        the call's expiry (the OpenShortStrangleAction rule). Two independent
        ``select_single`` calls can land on different expiries, which the account layer
        rejects with an uncaught "single expiry" ValueError. No put on that expiry means a
        refusal, never a different expiry. ``role`` ("short"/"long") only words the refusal.
        Returns ``(call, put, refusal)``; ``refusal`` is a result dict or ``None``.
        """
        sc = select_single(call_chain, method=method, strike_param=param, spot=spot,
                           option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
                           today=self._today(), policy=self.selection_policy, **liq)
        if sc is None:
            return None, None, self._result(
                False, f"No liquid {role} legs for {label} on {self.instrument_name}")
        sp = select_single([c for c in put_chain if c.expiry == sc.expiry],
                           method=method, strike_param=param, spot=spot,
                           option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
                           today=self._today(), policy=self.selection_policy, **liq)
        if sp is None:
            return None, None, self._result(
                False, f"No liquid {role} put on the call's expiry ({sc.expiry}); "
                       f"{label} legs must share one expiry on {self.instrument_name}")
        return sc, sp, None

    def _liq(self, *chains: List[OptionContract]) -> Dict[str, Any]:
        """The liquidity gates EVERY leg of this structure must be selected under.

        Two jobs. (1) It validates the configured gates against the fetched chain(s) once —
        see option_selector.OptionLiquidityDataUnavailable for why a gate nobody can answer
        must be an error rather than a 100% rejection. Validating HERE (on the whole chain,
        once per action) and not inside the selectors is deliberate: several structures call
        a selector with an already-narrowed candidate list (the straddle's same-strike puts,
        the short strangle's expiry re-pin), where a lone missing value says something about
        that contract, not about the data source. (2) It is the SINGLE place the three gate
        values are spelled out, so a leg physically cannot be selected under different gates
        than its siblings — which is how ``min_volume`` came to be applied to the protective
        wings of the iron condor / jade lizard / butterfly / ratio spread but NOT to their
        risk-bearing short legs.

        EACH CHAIN IS CHECKED ON ITS OWN (2026-08-23). This used to flatten every argument
        into one ``universe`` list, which quietly undid job (1) for two-sided structures: the
        call chain and the put chain are separate fetches, so a source that answers one and
        not the other left a single publishing call vouching for a put chain that published
        nothing — the availability probe passed, every put was then fail-closed out, and the
        result read "No liquid ATM put", i.e. a thin market. Which is precisely the silent
        100% rejection the probe was added to abolish. The check has to be meaningful for the
        chain each leg is actually selected from, so it runs once per chain."""
        gates = {"min_open_interest": self.min_open_interest,
                 "max_spread_pct": self.max_spread_pct,
                 "min_volume": self.min_volume}
        # Which source is being asked, so a field it has never published (a structural gap,
        # worth an ERROR and a config change) is not confused with one missing from today's
        # fetch (transient, WARNING, nothing to change). See OptionLiquidityDataMissingToday.
        source = type(self.account).__name__
        for chain in chains:
            check_liquidity_data_available(chain, underlying=self.instrument_name,
                                           source=source, **gates)
        return gates

    def _pick_refusal_message(self, chain: List[OptionContract], *, option_type: OptionRight,
                              liq: Dict[str, Any], generic_message: str) -> str:
        """The text for a ``select_single``/``select_vertical_spread`` refusal (``None`` pick).

        ``generic_message`` is each call site's OWN, already-worded "No liquid <structure>"
        string -- passed in, not reconstructed here -- so every existing method's refusal stays
        BYTE-IDENTICAL: this only ever substitutes a more specific cause, never rephrases the
        fallback. See ``option_selector.describe_pick_failure`` for the one cause it currently
        names (the ``delta`` method's chain-wide missing-delta case) and why every other cause
        still reads as ``generic_message``. One seam for all nine ``strike_method``-honouring
        builders, instead of nine hand-written cause checks that could each drift from it.

        NOT GATED ON ``self.selection_policy`` (corrected 2026-09-01, caught in review): this
        is called from the SAME ``if contract/pair is None`` branch whether that ``None`` came
        from the legacy ``_pick_by`` call or from an ACTIVE, non-default ``SelectionPolicy``
        routed through ``_policy_pick`` -- ``select_single``'s internal branch on
        ``policy.is_default`` is invisible from here, and ``describe_pick_failure`` answers the
        same missing-delta question either way. See
        ``test_option_delta_strike_method.test_buy_call_names_delta_under_an_active_selection_policy``."""
        reason = describe_pick_failure(
            chain, method=self.strike_method, option_type=option_type,
            dte_min=self.dte_min, dte_max=self.dte_max, today=self._today(), **liq)
        if reason:
            return f"{reason} for {self.instrument_name}"
        return generic_message

    def _spread_params(self) -> Tuple[Any, Any]:
        """Split strike_param into (long, short) params for the two legs.

        PROMOTED to the base 2026-09-01 (it was four byte-identical copies on the four
        vertical builders, and the backspread pair would have made six). Nothing else
        changed -- the four inherit the same body they used to define -- so every structure
        that selects TWO legs by method expresses a per-leg target the same way:
        ``{"long": .., "short": ..}`` or a 2-element sequence, one value for both legs
        otherwise (``select_vertical_spread`` excludes the first pick before making the
        second, so a single value still yields two DIFFERENT strikes).
        """
        sp = self.strike_param
        if isinstance(sp, dict):
            return sp.get("long"), sp.get("short")
        if isinstance(sp, (list, tuple)) and len(sp) == 2:
            return sp[0], sp[1]
        # Single value: use the same param for both legs (selector dedups by strike).
        return sp, sp

    def _virtual_equity(self) -> Optional[float]:
        """The account's EQUITY (``option_capital_equity``) * virtual_equity_pct/100 -- the SAME
        base the option capital limit is measured against, and the same in backtest and live
        (``get_balance()`` is cash in a backtest and equity live, so a budget taken from it
        differed after capital was deployed). Option leverage is 1.0 at every supported broker, so
        no margin factor applies. None when the account cannot answer, never a guess."""
        try:
            balance = self.account.option_capital_equity()
        except Exception as e:  # noqa: BLE001 — narrowed by absorb_if_benign
            # WHY ONLY ValueError: that is the NAMED "unknown balance / bad margin factor"
            # signal the tradable-balance path raises. Anything else is a defect, and
            # absorbing it here would size every option entry off a silent None.
            absorb_if_benign(e, ValueError)
            logger.error(f"_virtual_equity: option tradable balance unavailable for "
                         f"account {self.account.id}: {e}", exc_info=True)
            return None
        if balance is None:
            return None
        pct = 100.0
        instance_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
        if instance_id:
            try:
                from ba2_common.core.models import ExpertInstance
                ei = get_instance(ExpertInstance, instance_id)
                if ei is not None and ei.virtual_equity_pct is not None:
                    pct = ei.virtual_equity_pct
            except Exception as e:
                absorb_if_benign(e, InstanceNotFound)
                logger.debug(f"_virtual_equity: could not load ExpertInstance {instance_id}: {e}")
        return balance * (pct / 100.0)

    def _max_equity_per_instrument_cap(self, equity: float) -> Optional[float]:
        """Dollar ceiling from max_virtual_equity_per_instrument_percent -- the SAME
        per-instrument cap the classic equity RM path enforces (TradeRiskManagement.py's
        EARLY SKIP / available_for_instrument), reused here so a single option position
        (one lumpy/expensive contract, or a whole spread) can't consume more of the account
        than that already-GA-optimized cap allows -- independent of option_sizing's own
        (usually smaller, structure-specific) budget, which otherwise has no ceiling at all.

        Best-effort: returns None (no cap applied) if the expert instance or its setting
        can't be resolved. This is a SUPPLEMENTARY safety net layered on top of
        option_sizing, not a hard requirement to trade -- a resolution hiccup must not
        block an otherwise-valid entry option_sizing already approved."""
        pct, _why = self._per_instrument_cap_pct()
        return None if pct is None else equity * (pct / 100.0)

    def _per_instrument_cap_pct(self) -> Tuple[Optional[float], Optional[str]]:
        """``(max_virtual_equity_per_instrument_percent, None)`` or ``(None, why it is absent)``.

        Split out of ``_max_equity_per_instrument_cap`` (whose None-means-no-cap contract is
        unchanged) so the 1-contract floor -- for which the cap is REQUIRED -- can say WHICH
        absence refused it: an unset setting is a configuration to fix, a resolver failure is
        an incident. They used to collapse into one indistinguishable None."""
        instance_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
        if not instance_id:
            return None, "the recommendation carries no expert instance"
        try:
            from ba2_common.core.instance_resolver import get_instance_resolver
            expert = get_instance_resolver().get_expert_instance(instance_id)
            if not expert:
                return None, f"expert instance {instance_id} could not be resolved"
            pct = expert.settings.get('max_virtual_equity_per_instrument_percent')
            if pct is None:
                return None, (f"expert instance {instance_id}'s "
                              f"max_virtual_equity_per_instrument_percent setting is unset")
            return float(pct), None
        except Exception as e:
            # DELIBERATELY broad: the resolver is INJECTED, so it can fail in ways this module
            # cannot enumerate, and this cap is an optional refinement -- per the docstring it
            # must never block an entry option_sizing already approved. Naming Exception states
            # that choice in code instead of leaving it implicit.
            absorb_if_benign(e, Exception)
            logger.debug(f"_max_equity_per_instrument_cap: could not resolve expert {instance_id}: {e}")
            return None, f"expert instance {instance_id} could not be resolved ({e})"

    def _size_by_cost(self, cost_per_contract: Optional[float],
                      sizing_pct: Optional[float]) -> int:
        """floor(virtual_equity * sizing% / cost_per_contract), capped as before.

        The single sizer ``_size`` and ``_size_by_reserve`` both reduce to. They remain on the
        class (tests and the classic-RM path reference them) and now delegate here, so there is
        one definition of the cap interaction rather than two copies that can drift.

        THE 1-CONTRACT FLOOR (``min_one_contract``, plan 2026-09-24 Task 8; off by default).
        With the flag on, a size that rounds to 0 becomes 1 when one contract fits under the
        per-instrument cap and the virtual equity -- see ``_one_contract_floor``. Every
        later guard (buying power, assignment capacity, the option RM) runs on the quantity
        this returns, so the floor passes THROUGH them. Each call resets the floor's state,
        so a note from an earlier sizing can never reach a later refusal.
        """
        self._min_one_contract_note = None
        self._min_one_contract_applied = False
        if not cost_per_contract or cost_per_contract <= 0:
            return 0
        # No budget at all (sizing off / unset) is not what the floor is for: it exists for a
        # budget too SMALL for one contract, so it is never consulted before this point.
        if not sizing_pct or sizing_pct <= 0:
            return 0
        equity = self._virtual_equity()
        if equity is None or equity <= 0:
            return 0
        budget = equity * (sizing_pct / 100.0)
        cap = self._max_equity_per_instrument_cap(equity)
        if cap is not None:
            budget = min(budget, cap)
        quantity = int(math.floor(budget / cost_per_contract))
        if quantity >= 1 or not self.min_one_contract:
            return quantity
        return self._one_contract_floor(cost_per_contract, budget=budget, equity=equity,
                                        cap=cap)

    def _one_contract_floor(self, cost_per_contract: float, *, budget: float, equity: float,
                            cap: Optional[float]) -> int:
        """1 if ONE contract fits in the REMAINING per-instrument room and the virtual equity,
        else 0 with ``_min_one_contract_note`` saying why (appended to the refusal).

        THE CAP IS REQUIRED, NOT BEST-EFFORT, HERE. ``_max_equity_per_instrument_cap`` is a
        supplementary ceiling elsewhere (None -> no cap, because ``option_sizing`` is already
        bounding the size). The floor deliberately overrides ``option_sizing``, so the cap is
        the ONLY thing left bounding a floored contract: sizing one without it would let a
        single lumpy premium take whatever the account holds. Absent therefore refuses.

        REMAINING room, not the whole cap (review 2026-09-25): against ``equity x pct`` every
        floored ticket on one name would get the full cap again, so repeated floored entries
        could stack to any multiple of it. ``_committed_to_underlying`` measures what this
        expert already has on the name, the way the classic equity RM's per-instrument
        allocation does; an unmeasurable commitment refuses (unknown is not zero).

        The virtual-equity check is separate because the cap is a percent that can exceed 100.
        """
        cost = float(cost_per_contract)
        if cap is None:
            _pct, why = self._per_instrument_cap_pct()
            self._min_one_contract_note = (
                f"min_one_contract floor not applied: no per-instrument cap "
                f"({why or 'max_virtual_equity_per_instrument_percent unavailable'}), and it is "
                f"the only ceiling a floored contract may be sized under "
                f"(one contract costs {cost:.2f}, option_sizing budget {budget:.2f})")
            return 0
        committed, unmeasurable = self._committed_to_underlying()
        if committed is None:
            self._min_one_contract_note = (
                f"min_one_contract floor not applied: what this expert already has committed "
                f"to {self.instrument_name} cannot be measured ({unmeasurable}), so the "
                f"remaining per-instrument room is unknown")
            return 0
        room = cap - committed
        if cost > room:
            self._min_one_contract_note = (
                f"min_one_contract floor not applied: one contract costs {cost:.2f}, above the "
                f"remaining per-instrument room {room:.2f} (per-instrument cap {cap:.2f} "
                f"[max_virtual_equity_per_instrument_percent] less {committed:.2f} already "
                f"committed to {self.instrument_name} by this expert)")
            return 0
        if cost > equity:
            self._min_one_contract_note = (
                f"min_one_contract floor not applied: one contract costs {cost:.2f}, above the "
                f"virtual equity {equity:.2f}")
            return 0
        self._min_one_contract_applied = True
        logger.info(
            f"{self._action_type_value()} for {self.instrument_name}: option_sizing budget "
            f"{budget:.2f} < one contract {cost:.2f}; sized 1 contract by the min_one_contract "
            f"floor (remaining per-instrument room {room:.2f} = cap {cap:.2f} - committed "
            f"{committed:.2f})")
        return 1

    def _committed_to_underlying(self) -> Tuple[Optional[float], Optional[str]]:
        """``(dollars this expert already has committed to self.instrument_name, None)``, or
        ``(None, why)`` when any part of it cannot be measured.

        WHAT IS COUNTED -- every WAITING, OPENED or CLOSING transaction of this expert on the symbol
        (the same set the classic equity RM's ``_get_existing_allocations`` reads, through the
        same dual-path ``transactions_where``, so a backtest reads its in-memory store):

        * EQUITY rows (shares): ``estimate_transaction_allocation(quantity, open_price,
          fallback)`` with the first priced order's limit/open/stop as the fallback -- the
          classic RM's own figure, so the two caps agree on shares.
        * OPTION rows, on the SAME basis the sizer measured their ticket (the dollars one
          contract took from the budget, times the contracts):
            - a structure whose orders carry ``data['option_reserve']`` (every reserving
              builder stamps the TOTAL collateral at submit) counts that reserve -- and, for
              a NON-reserving debit structure that stamped one anyway (a call butterfly whose
              worst loss exceeds its debit: the stamp is only the EXCESS), the debit too;
            - a RESERVING strategy WITHOUT one is unmeasurable (the reserve pool's rule:
              unknown must never read as the zero that frees room);
            - anything else counts ``|net premium per share| x multiplier x contracts`` --
              the premium x 100 the debit builders size by -- from ``open_price``, else the
              first priced order (a WAITING row has no fill yet); no price is unmeasurable.
              A non-reserving CREDIT (the covered call) is therefore counted at its credit,
              which only ever over-states the commitment (a refusal, never a freed dollar).

        The whole reserve stands even on a partially-filled terminal order, for the same
        reason: over-counting refuses, under-counting frees money already committed.
        """
        instance_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
        if not instance_id:
            return None, "the recommendation carries no expert instance"
        from ba2_common.core.trade_store import orders_where, transactions_where
        from ba2_common.core.TradeRiskManagement import estimate_transaction_allocation

        total = 0.0
        for txn in transactions_where(
                expert_id=instance_id, symbol=self.instrument_name,
                statuses=list(CAPITAL_HOLDING_TRANSACTION_STATUSES)):
            orders = orders_where(transaction_id=txn.id)
            fallback = next((p for o in orders
                             for p in (o.limit_price, o.open_price, o.stop_price) if p), None)
            if txn.asset_class != AssetClass.OPTION:
                total += estimate_transaction_allocation(txn.quantity, txn.open_price, fallback)
                continue
            reserves = [float(o.data["option_reserve"]) for o in orders
                        if isinstance(o.data, dict)
                        and isinstance(o.data.get("option_reserve"), (int, float))
                        and not isinstance(o.data.get("option_reserve"), bool)
                        and float(o.data["option_reserve"]) > 0]
            if reserves:
                total += sum(reserves)
                if txn.option_strategy in OptionsAccountInterface.RESERVING_STRATEGIES:
                    continue
                # A NON-reserving strategy that recorded a reserve is a DEBIT structure whose
                # worst loss exceeds its debit (a call butterfly with a wider upper wing): the
                # recorded reserve is only the EXCESS over the debit (see ``_size_and_submit``;
                # the reserve pool counts it the same way), so the debit still counts below.
                # Counting the excess alone would under-state the commitment by the whole debit.
            elif txn.option_strategy in OptionsAccountInterface.RESERVING_STRATEGIES:
                return None, (f"transaction {txn.id} ({txn.option_strategy}) must reserve "
                              f"capital but no order carries a readable option_reserve")
            price = txn.open_price if txn.open_price is not None else fallback
            if price is None or txn.quantity is None:
                return None, (f"transaction {txn.id} ({txn.option_strategy}) has no "
                              f"{'price' if price is None else 'quantity'}")
            # The multiplier default is build_structure's own (an option row written before
            # the column existed is a standard 100-share contract).
            total += (abs(float(price)) * float(txn.multiplier or DEFAULT_OPTION_MULTIPLIER)
                      * abs(float(txn.quantity)))
        return total, None

    def _budget_refusal(self, message: str) -> Dict[str, Any]:
        """The "Insufficient budget to size ..." refusal, with the floor's reason appended when
        ``min_one_contract`` was considered and did not apply. With the flag off (or when the
        floor played no part) the note is None and the message is the builder's own,
        byte-identical -- those strings are persisted and shown in the UI as the reason an
        entry did not fire."""
        note = self._min_one_contract_note
        return self._result(False, message if note is None else f"{message}; {note}")

    def _size(self, premium: float, sizing_pct: Optional[float]) -> int:
        """floor(virtual_equity * sizing% / (premium * 100)); 0 if not sizeable.

        The sizing budget is additionally capped by max_virtual_equity_per_instrument_percent
        (see _max_equity_per_instrument_cap) -- whichever of the two budgets is tighter wins.

        Now a thin adapter over ``_size_by_cost``: a premium is a per-SHARE price, so one
        contract costs ``premium * 100``.

        NO PRODUCTION CALLER REMAINS as of phase 2a -- the seven premium-sized builders go
        through ``_size_and_submit`` now, and ``grep -rn "._size("`` finds only tests. An
        earlier version of this line claimed "tests and the equity-side RM reference it", which
        was half wrong: the equity RM has its own sizer and never called this. It is kept for
        ``test_option_entry_sizing_cap.py``, which asserts the premium-side per-instrument cap
        through this signature. Delete it only together with re-pointing that test at
        ``_size_by_cost(premium * 100.0, pct)``."""
        if premium is None or premium <= 0:
            return 0
        return self._size_by_cost(premium * 100.0, sizing_pct)

    def _size_by_reserve(self, reserve_per_contract: float,
                         sizing_pct: Optional[float]) -> int:
        """floor(virtual_equity * sizing% / reserve_per_contract). For credit/naked
        structures where net premium is negative (can't size off premium). Same
        max_virtual_equity_per_instrument_percent cap as _size() applies here too.

        Adapter over ``_size_by_cost``: the collateral IS the per-contract cost."""
        return self._size_by_cost(reserve_per_contract, sizing_pct)

    def _held_equity_shares(self) -> Optional[float]:
        """Net filled equity shares across this expert's OPENED transactions for the symbol.

        TRI-STATE. A float (INCLUDING ``0.0``) is a MEASUREMENT; ``None`` means the count
        is UNMEASURABLE and the caller must refuse. This is what SIZES a covered call and a
        protective put (``floor(held / 100)``), so a wrong number here is contracts, and on
        the short side it is NAKED contracts.

        A CANCEL DOES NOT UN-TRADE A SHARE. The loop used to skip anything not in
        ``get_executed_statuses()``, and ``CANCELED`` is not in it — but a cancel-and-replace
        that races a fill leaves the SELL ``CANCELED`` with ``filled_qty=100``, and those
        100 shares are genuinely gone. ``reconcile_canceled_partial_fill`` repairs
        ``Transaction.quantity`` and writes no compensating order row, so this loop counted
        the full 200 and wrote 2 contracts against 100 held. The codebase already applies
        exactly this compensation in ``ReadOnlyAccountInterface``'s transaction
        recalculation (``if order.status in executed_statuses or filled_qty > 0``); the
        sizer was the one place that did not. It applies on BOTH sides: a cancelled BUY that
        filled 100 really does hold 100.

        AN UNKNOWN FILL IS NOT A ZERO FILL. ``if not qty: continue`` folded ``None`` — the
        broker said it executed and never said how much — into ``0.0``, a measurement. On a
        SELL that reads as "sold nothing", so shares that may already be gone keep counting
        as cover: an asymmetric fail-OPEN with a concrete live write path. ``Transaction.
        get_current_open_qty`` refuses to make that collapse and logs it; this does the
        same, and because a share count cannot carry a tri-state in a float, the refusal is
        the ``None`` return.

        Note ``0.0`` for a missing expert instance and for no open transactions stays a
        MEASUREMENT, not an unknown: there is genuinely nothing held under that scope.
        """
        instance_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
        if not instance_id:
            return 0.0
        # transactions_where/orders_where are the dual-path equivalents of the raw
        # select() calls this replaced (review 2026-07-18, M2): those silently found
        # nothing when the backtest in-mem store is active (Transaction/TradingOrder are
        # in-mem models, see trade_store.IN_MEM_MODELS).
        from ba2_common.core.trade_store import transactions_where, orders_where
        total = 0.0
        txns = transactions_where(symbol=self.instrument_name, expert_id=instance_id,
                                  status=TransactionStatus.OPENED)
        txn_ids = [t.id for t in txns]
        if not txn_ids:
            return 0.0
        orders = orders_where(transaction_ids=txn_ids)
        executed = OrderStatus.get_executed_statuses()
        for o in orders:
            if o.asset_class == AssetClass.OPTION:
                continue
            filled = o.filled_qty
            traded = (filled is not None and filled > 0)
            if o.status not in executed and not traded:
                continue
            if filled is None:
                logger.error(
                    f"_held_equity_shares({self.instrument_name}): order {o.id} "
                    f"({o.symbol} {o.side}) is {o.status} but carries NO filled_qty — how "
                    f"many shares traded is UNMEASURABLE, not zero. Reporting the share "
                    f"count as unknown so the covered call / protective put refuses rather "
                    f"than sizing off a number that may already be wrong.")
                return None
            if o.side == OrderDirection.BUY:
                total += abs(float(filled))
            else:
                total -= abs(float(filled))
        return total

    def _consensus_target(self) -> Optional[float]:
        """Resolve a target price for consensus_target strike selection."""
        rec = self.expert_recommendation
        if rec is None:
            return None
        data = rec.data or {}
        fmp = data.get("FMPRating") if isinstance(data, dict) else None
        if isinstance(fmp, dict) and fmp.get("target_consensus") is not None:
            return fmp["target_consensus"]
        price = rec.price_at_date
        epp = rec.expected_profit_percent
        if price is None or epp is None:
            return None
        action = rec.recommended_action
        if action in (OrderRecommendation.BUY, OrderRecommendation.OVERWEIGHT):
            return price * (1 + epp / 100.0)
        if action in (OrderRecommendation.SELL, OrderRecommendation.UNDERWEIGHT):
            return price * (1 - epp / 100.0)
        return None

    def _result(self, success: bool, message: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.create_and_save_action_result(
            action_type=self._action_type_value(), success=success, message=message, data=data or {})

    def _downsize_to_delivery_capacity(self, option_strategy: str, *,
                                       strike: Optional[float],
                                       quantity: Optional[int],
                                       contracts_per_unit: int = 1,
                                       long_puts_per_unit: "Tuple[Tuple[float, int], ...]" = (),
                                       ) -> "Tuple[Optional[int], Optional[Dict[str, Any]]]":
        """ENFORCING assignment-capacity gate. Returns ``(admitted_quantity, refusal)``.

        Only structures carrying a SHORT PUT reach here, and they pass their short put
        LEG (its strike, the order quantity in UNITS, and how many short-put contracts
        one unit carries — 2 for the 1x2 put ratio spread) rather than a dollar figure —
        the pricing lives in one place, ``option_lifecycle.put_assignment_cost``,
        reached via ``check_short_put_assignment_capacity``.

        WHY THIS IS NOT THE BUYING-POWER GATE AGAIN. The reserve pool asks "can I set
        aside what this ONE structure needs?", priced the way a broker prices it —
        Reg-T naked margin (~20% of notional) for a short strangle, the wing width for
        an iron condor. This asks "if EVERY open short put were assigned tonight, could
        we pay for the shares?", which is one number for all of them: the strike. A book
        of short straddles can pass the first gate five times over and still owe more
        delivery than the account holds — measured, five 100-strike puts reserving
        $2,000 each against $45,000 of cash and a $50,000 bill.

        DOWNSIZE, NOT REFUSE-ALL (review 2026-08-30 F6, operator-approved for the
        SHARED live+backtest path). Refusing the whole entry made the gate the binding
        constraint at small accounts: a $20k account's 6-unit iron condor was refused
        outright when 2 units fit, so most of the sizing gene band was a zero-trade
        region and stage-1 verdicts measured the gate, not the market. When the full
        size does not fit but the shortfall is pure ARITHMETIC (held bill, candidate
        cost and cash all measured), the quantity is clamped to
        ``floor(remaining_capacity / per-unit delivery cost)`` — in UNITS, so a ratio
        structure keeps its even short-put count — and the entry proceeds at that size.
        The refusal remains for: even 1 unit does not fit (the existing message,
        extended to say the downsize was attempted), and every UNMEASURABLE verdict
        (no room figure exists to clamp to; unknown is still not 'fine').

        ``long_puts_per_unit`` are the structure's own long put legs of the same expiry,
        ``(strike, contracts per unit)``: they net the short down to the wing width
        (operator decision 2026-10-15), so a condor or put vertical owes its width here,
        the same figure the backtest settles it at and the held-book view charges it.

        Placed AFTER ``check_option_buying_power`` deliberately: an entry that the
        pre-existing gate already refuses keeps the message it has always had, so no
        decline already on record is re-labelled. A downsized entry needs LESS buying
        power than the full size that already passed, so the earlier BP verdict holds a
        fortiori (callers re-derive the reserve for the clamped size).
        """
        def _longs(units):
            return tuple((k, n * units) for k, n in long_puts_per_unit)

        total = None
        if quantity is not None and contracts_per_unit:
            total = contracts_per_unit * quantity
        verdict = self.account.check_short_put_assignment_capacity(
            strike=strike, contracts=total,
            long_puts=_longs(quantity) if quantity is not None else ())
        if verdict.ok:
            return quantity, None
        downsize_attempted = False
        if (verdict.held_cost is not None and verdict.cash is not None
                and verdict.candidate_cost is not None
                and quantity is not None and quantity >= 1):
            from ba2_common.core.option_lifecycle import netted_put_assignment_cost

            per_unit = netted_put_assignment_cost(
                [(strike, contracts_per_unit)], _longs(1), 100)
            if per_unit is not None and per_unit > 0:
                downsize_attempted = True
                room = verdict.cash - verdict.held_cost
                max_units = int(room // per_unit)
                # Belt and braces: re-verify the clamped size through the SAME gate
                # (the two must agree by construction; this keeps them honest). If the
                # floor division landed ON the boundary and float rounding makes the
                # re-verify disagree by a hair, step DOWN one unit and re-verify once —
                # so the refusal's "not even one unit fits" is only said when true.
                for units in (max_units, max_units - 1):
                    if units < 1:
                        break
                    clamped = self.account.check_short_put_assignment_capacity(
                        strike=strike, contracts=contracts_per_unit * units,
                        long_puts=_longs(units))
                    if clamped.ok:
                        logger.warning(
                            f"{self._action_type_value()} for {self.instrument_name}: "
                            f"{option_strategy} DOWNSIZED {quantity} -> {units} "
                            f"unit(s) to fit assignment capacity "
                            f"(room {room:,.2f} / {per_unit:,.2f} per unit; "
                            f"held {verdict.held_cost:,.2f}, cash {verdict.cash:,.2f}).")
                        return units, None
        message = f"{verdict.reason}"
        if downsize_attempted:
            message += (" Downsizing was attempted, but not even one unit of this "
                        "structure fits the remaining capacity.")
        message += f" Refusing {option_strategy} on {self.instrument_name}."
        logger.warning(f"{self._action_type_value()} for {self.instrument_name}: "
                       f"{option_strategy} REFUSED — {verdict.reason}")
        return quantity, self._result(
            False, message,
            {"option_strategy": option_strategy,
             "assignment_held_cost": verdict.held_cost,
             "assignment_candidate_cost": verdict.candidate_cost,
             "assignment_cash": verdict.cash})

    def _refuse_if_arc_below_floor(self, option_strategy: str, *,
                                   net_credit: Optional[float],
                                   expiry: Optional[date],
                                   **reserve_kwargs) -> Optional[Dict[str, Any]]:
        """ENFORCING premium-richness gate. Returns a refusal, or None to proceed.

        THE CRITERION THAT DID NOT EXIST (OPT-C1). Every credit builder admitted its
        structure on ``net_credit > 0`` alone: no minimum credit, no credit-as-a-fraction
        of width, no return floor. Selling far-OTM options for a nickel expires worthless
        roughly 97 % of the time, so on any win-rate- or Sharpe-flavoured fitness a search
        is ACTIVELY REWARDED for doing it. ``option_economics`` prices the alternative --
        annualised return on collateral, PER CONTRACT, so the ratio is invariant to size --
        and this is the one call that makes it bite.

        A VERDICT, NOT A RAISE. This is an operational refusal (the structure on offer is
        not rich enough today), the same category as buying power and assignment capacity,
        so it comes back as a failed ``TradeActionResult`` the caller can record. Raising
        is reserved for caller errors -- five legs, two expiries, an inverted DTE window.

        Placed beside each builder's ``net_credit <= 0`` check, as soon as the collateral
        inputs are known and always BEFORE sizing/submission: an entry the pre-existing
        checks already decline keeps the message it has always had, and this refusal only
        ever appears where something genuinely new is being caught.

        ``reserve_kwargs`` are the sizing inputs that structure's reserve branch prices
        with (``strike`` / ``spread_width`` / ``spot`` / ``option_type``) -- the same ones
        the builder passes to ``option_reserve_required`` two lines later, so collateral is
        never derived twice.

        No floor configured (the default) short-circuits to None: the gate is off, exactly
        as it was, and no ARC is computed. A floor that is configured but UNMEASURABLE
        against refuses -- an unmeasurable entry criterion is not a satisfied one.
        """
        if self.min_arc is None:
            return None
        dte = (expiry - self._today()).days if expiry is not None else None
        arc = annualized_return_on_collateral(
            strategy=option_strategy, net_credit=net_credit, days_to_expiry=dte,
            **reserve_kwargs)
        if admits_credit_structure(arc, self.min_arc):
            return None
        measured = "unmeasurable" if arc is None else f"{arc * 100:.2f}%/yr"
        logger.warning(f"{self._action_type_value()} for {self.instrument_name}: "
                       f"{option_strategy} REFUSED — {ARC_FLOOR_REFUSAL} "
                       f"({measured} vs {self.min_arc})")
        return self._result(
            False,
            f"{option_strategy} on {self.instrument_name}: {ARC_FLOOR_REFUSAL} "
            f"(measured {measured}, floor {self.min_arc}). Refusing the entry.",
            {"option_strategy": option_strategy, "arc": arc, "min_arc": self.min_arc,
             "net_credit": net_credit, "days_to_expiry": dte})

    def _refuse_if_cover_is_short(self, legs: List[OptionLeg], quantity: int,
                                  option_strategy: str) -> Optional[Dict[str, Any]]:
        """ENFORCING share-cover gate. Returns a refusal, or None to proceed.

        THE THIRD RAIL, DELIVERED THE SAME WAY AS THE OTHER TWO. Buying power,
        assignment capacity and share cover all refuse the same entry path with three
        different remedies, and the first two arrive here as a returned verdict that
        becomes a failed ``TradeActionResult``. Cover was decided at the broker seam and
        RAISED, which is the channel the structural validations use (five legs, two
        expiries) — malformed calls, not outcomes. Raised from here it propagates out of
        ``execute()`` and out of ``TradeActionEvaluator``, so every action queued behind
        it on this instrument is skipped with no result row written for any of them, and
        an ordinary condition — a feed outage, a second call on the same lot, shares not
        yet visible on the broker's side — logs a stack trace at ERROR.

        The seam's raise STAYS as the backstop for direct ``submit_option_order``
        callers, which have nowhere to put a verdict (historically
        ``PremiumSeller.rebalance`` — deleted 2026-08-31 — and any future direct
        caller); this is the ask-first path for the caller that does. The verdict's
        ``reason`` is the seam's own sentence verbatim, so both channels say one thing.

        Placed AFTER sizing, like ``_downsize_to_delivery_capacity`` is placed after the
        buying-power gate: an entry the pre-existing "held equity below one contract lot"
        check already declines keeps the message it has always had.
        """
        verdict = self.account.check_cover_for_covered_call(legs, quantity, option_strategy)
        if verdict.ok:
            return None
        logger.warning(f"{self._action_type_value()} for {self.instrument_name}: "
                       f"{option_strategy} REFUSED — {verdict.reason}")
        return self._result(
            False, f"{verdict.reason} Refusing {option_strategy} on {self.instrument_name}.",
            {"option_strategy": option_strategy,
             "cover_underlying": verdict.underlying,
             "cover_required": verdict.required,
             "cover_held": verdict.held,
             "cover_pledged": verdict.pledged})

    def _modelled_half_spreads(self, legs: List[OptionLeg]) -> Optional[List[float]]:
        """One modelled half-spread per leg, or None when this account models no spread.

        Duck-typed on purpose (``TradeConditions``' ``_as_of_date`` idiom): the hook
        exists only on the BACKTEST account, because only a simulator has a MODELLED spread to
        concede. A live account has real quotes and its builders already quote at the real
        touch, so the absence of the hook is what keeps live byte-identical.

        Returns None -- meaning "no concession" -- if ANY leg cannot be priced by the model.
        A partial concession would be measured against a spread the fill engine will charge in
        full on the missing leg, so falling back to the historical quote is the honest answer.
        """
        hook = getattr(self.account, "option_modelled_half_spread", None)
        if not callable(hook):
            return None
        out: List[float] = []
        for leg in legs:
            half = hook(leg.contract_symbol)
            if half is None:
                logger.debug(f"{self._action_type_value()} for {self.instrument_name}: no "
                             f"modelled spread for {leg.contract_symbol}; quoting the entry "
                             f"unchanged")
                return None
            out.append(float(half))
        return out

    def _quote_with_concession(self, legs: List[OptionLeg], limit_price: float) -> float:
        """``limit_price`` after giving up ``self.entry_cross`` of the modelled spread.

        Three ways to get the untouched quote back, all of them today's behaviour: the gene is
        unset or 0.0, the account models no spread (every live account), or a leg's spread is
        unmodellable. See ``core.option_entry_quote`` for the direction rules and the floors.
        """
        fraction = self.entry_cross
        if fraction is None or float(fraction) == ENTRY_CROSS_NEUTRAL:
            return limit_price
        if limit_price is None:
            return limit_price
        halves = self._modelled_half_spreads(legs)
        if halves is None:
            return limit_price
        quoted = entry_limit_with_concession(float(limit_price), legs, halves, fraction)
        if quoted != limit_price:
            logger.debug(
                f"{self._action_type_value()} for {self.instrument_name}: entry_cross="
                f"{float(fraction):.2f} moved the limit {limit_price:+.4f} -> {quoted:+.4f} "
                f"(modelled concession {quote_concession(legs, halves, fraction):.4f}/share)")
        return quoted

    def _record_submitted_kwargs(self) -> Dict[str, Any]:
        """Extra `record_submitted` keywords: the member tag only when this entry has one, so
        an untagged entry calls it exactly as before the structure_share feature."""
        return {} if self.entry_tag is None else {"entry_tag": self.entry_tag}

    def _option_risk_manager(self):
        """(expert, expert_instance_id) when this expert runs the option risk manager.

        ``(None, None)`` otherwise, and that is the overwhelmingly common answer: an action
        with no recommendation, no instance, or an expert in ``classic``/``smart`` mode
        never touches ``OptionRiskManagement`` at all. THAT is what makes design SS11's
        "nothing existing changes until an expert is switched over" a property of the code
        rather than a hope, and ``test_a_default_expert_never_reaches_the_option_risk_manager``
        pins it.

        The one place this cannot fail closed is a resolver that raises: the mode lives in
        the expert's settings, so an expert we cannot resolve is an expert whose mode we do
        not know, and refusing on that would refuse every legacy CLASSIC option entry too.
        It is logged at ERROR naming the instance -- for a ``classic_options`` expert that
        log line is the signal that its rails did not run.

        The MODE READ obeys the same rule (review finding H2, 2026-09-01): a string that is
        not an admitted mode answers "not engaged" and logs a WARNING once per instance,
        instead of raising out of this method. It raised here until 2026-09-01, OUTSIDE the
        guarded path, so a single expert whose ``risk_manager_mode`` held the literal
        ``"None"`` aborted the remaining actions of the whole Phase-1 pass under
        ``BA2_ERROR_MODE=enforce``. Fail-closed lives INSIDE the option path -- an expert
        that really did select ``classic_options`` and cannot produce its rails still has
        its entry refused by ``admit_option_entry``.
        """
        instance_id = (self.expert_recommendation.instance_id
                       if self.expert_recommendation else None)
        if not instance_id:
            return None, None
        from ba2_common.core.instance_resolver import (
            InstanceResolverNotConfigured, get_instance_resolver,
        )
        try:
            expert = get_instance_resolver().get_expert_instance(instance_id)
        except InstanceResolverNotConfigured:
            # No host has injected a resolver: a unit-test process, never a trading one.
            # Both live startup and the backtest seam wiring inject one, so this branch
            # cannot be reached by an expert that could have been configured at all.
            return None, None
        except Exception as e:  # noqa: BLE001 -- the resolver is INJECTED; it can fail in
            # ways this module cannot enumerate. See the docstring: this is the one branch
            # that cannot fail closed without refusing every classic-mode option entry.
            absorb_if_benign(e, Exception)
            logger.error(f"_option_risk_manager: could not resolve expert {instance_id} "
                         f"({e}) -- if that expert runs risk_manager_mode='classic_options' "
                         f"its sleeve rails did NOT run for {self.instrument_name}",
                         exc_info=True)
            return None, None
        if expert is None:
            return None, None
        if not option_risk_manager_enabled(getattr(expert, "settings", None),
                                           expert_instance_id=instance_id):
            return None, None
        return expert, instance_id

    def _submit_option_order(self, legs: List[OptionLeg], quantity: int,
                             limit_price: float, option_strategy: str,
                             option_reserve: Optional[float] = None,
                             stock_cover_price: Optional[float] = None,
                             extra_entry_facts: Optional[Dict[str, Any]] = None,
                             sizing_note: Optional[str] = None) -> Dict[str, Any]:
        """Submit (or defer) the assembled option order, honoring submit_to_broker.

        ``extra_entry_facts`` is a builder-specific fact set that must ride the ORDER ROW,
        not merely the ``TradeActionResult``. It is merged into ``data`` AND into the
        persisted ``entry_facts`` unconditionally, which is the point: the whitelist below is
        a documented trap (a key written into ``data`` and missing from the tuple reaches
        every log and every UI row and never reaches the order, so a later exit reads
        nothing), and an explicit argument is how a builder closes it instead of tripping
        over it. ``OpenPMCCAction`` uses it for the overlay spec its roll action re-selects
        from; callers that pass nothing are byte-identical to before.

        When `option_reserve` is provided (short-premium strategies: CSP / credit
        spread), it is persisted on the parent order's `data["option_reserve"]` so
        `OptionsAccountInterface.reserved_option_buying_power()` can account for it.

        `stock_cover_price` is the held-stock cover seam (2026-08-31, operator
        decision): the covered-call builder passes the underlying's CURRENT SPOT here
        after verifying the shares are actually held, so the max-loss measurement and
        the option RM see the true covered structure instead of a naked short call.
        See the comment at the stamp below for the ratified valuation choice. Callers
        that supply no cover are byte-identical to before.

        THE ENTRY-QUOTE CONCESSION IS APPLIED HERE (F3), the one choke point all nineteen
        builders reach, so no builder can be forgotten and none needs to know about it.
        ``entry_cross`` = the fraction of each leg's own modelled spread this entry gives up;
        at the default 0.0 (or on any account with no spread model, i.e. every live one) the
        limit is returned untouched and this method is byte-identical to before.

        AFTER SIZING, DELIBERATELY. ``_size_and_submit`` has already divided the budget by the
        UNCONCEDED cost, and ``option_reserve`` was computed from the unconceded credit. Both
        stay that way: the concession is bounded by one modelled half-spread per leg (2.5 % of
        premium at the grid's ``--option-spread-pct 5.0``), while folding it into the sizing
        would turn a quote gene into a size gene and make ``option_sizing``'s own band mean
        something different at each level of it.
        """
        # THE SIZE SEAM, FIRST (plan 2026-09-24 Task 11). ``option_order_quantity_limit`` is
        # the identity on every live account; a simulated account running
        # ``option_size_within_fill_volume`` may cut the order to what its fill engine can fill.
        # It must be asked HERE, before anything is derived from the quantity: the reserve
        # stamped on the row (read back by ``reserved_option_buying_power_detail`` for the
        # position's whole life), the RM admission and its ``record_submitted`` charge, the
        # entry record and ``data["quantity"]``. Asked only inside ``submit_option_order`` (still
        # the backstop there, idempotent: an already-capped quantity comes back unchanged), a
        # cut order kept the UNCAPPED reserve and charge -- an 8 -> 3 cut over-reserved ~2.7x and
        # throttled every later entry. ``option_reserve_required`` is ``per-contract x quantity``
        # on every branch, so the reserve rescales exactly. The builder's own buying-power check
        # ran on the uncapped reserve before this point, which only errs conservative.
        limit_fn = getattr(self.account, "option_order_quantity_limit", None)
        if callable(limit_fn):
            capped = limit_fn(legs, quantity, option_strategy)
            # Only a NUMBER is an answer (a test double's auto-attribute is not one).
            if isinstance(capped, (int, float)) and not isinstance(capped, bool) \
                    and capped != quantity:
                if capped <= 0:
                    return self._result(
                        False,
                        f"{option_strategy} for {self.instrument_name} NOT PLACED: the fill-volume "
                        f"cap (option_size_within_fill_volume) lets no {quantity}-lot of these legs "
                        f"fill on the decision bar",
                        {"option_strategy": option_strategy, "quantity": quantity,
                         "volume_capped_to": 0})
                if option_reserve is not None:
                    option_reserve = option_reserve * capped / quantity
                quantity = capped
        quoted = self._quote_with_concession(legs, limit_price)
        expert_rec_id = self.expert_recommendation.id if self.expert_recommendation else None
        data = {
            "option_strategy": option_strategy,
            "quantity": quantity,
            "limit_price": quoted,
            "legs": [{"contract_symbol": leg.contract_symbol, "side": leg.side.value,
                      "position_intent": leg.position_intent, "strike": leg.strike}
                     for leg in legs],
        }
        # Only when the concession actually moved the quote, so a default run persists the
        # SAME TradeActionResult data dict it always has.
        if quoted != limit_price:
            data["entry_cross"] = float(self.entry_cross)
            data["entry_quote_concession"] = quoted - limit_price   # signed: shows the direction
        limit_price = quoted
        if option_reserve is not None:
            data["option_reserve"] = option_reserve
        # Only when the quantity CAME from the 1-contract floor, so every other entry's result
        # data is byte-identical to before; lets a run report count the entries that exist
        # only because of the floor (the O_LP diagnosis this flag answers).
        if self._min_one_contract_applied:
            data["min_one_contract_floor"] = True
        if extra_entry_facts:
            data.update(extra_entry_facts)
        # WHY THE SIZE IS WHAT IT IS, when the capital headroom cut it: on the result message,
        # the result data and (below) the order comment, like every other sizing reason.
        if sizing_note:
            data["capital_headroom_cut"] = sizing_note
        # Design 2026-08-29 S8.2: persist the structure's measured max loss beside
        # option_reserve so the loss_pct_of_max_loss exit can read it BACK -- no leg
        # reconstruction, no OCC parsing at evaluation time. Stamped ONLY when MEASURED
        # (absence is the "contracts that support it" gate); computed from the
        # concession-adjusted limit because that is the order actually submitted.
        #
        # THE STAMP IS MEASURED FROM THE ORDER'S OWN LEGS ONLY (review finding M3,
        # 2026-09-01). A covered call therefore stamps NOTHING: its short call is unbounded
        # among the legs the order actually carries, and `opt_sl_ml` self-disarms on it.
        # That is the coherent answer, and the 2026-08-31 decision to stamp
        # (spot - credit) x 100 here is reversed. The stamp is `loss_pct_of_max_loss`'s
        # DENOMINATOR, and the condition's NUMERATOR is the option position's own P&L: on a
        # covered call the two measure different books. The short call's loss is bounded
        # only by the stock's gain, so a ratio of option-leg loss over a stock-inclusive
        # max loss could only reach its threshold when the underlying moved FAVOURABLY for
        # the position as a whole -- a stop that fires on good news and never on bad.
        #
        # MEASURED FROM THE CONCEDED LIMIT, WHICH IS NOT ALWAYS THE NUMBER A BUILDER SIZED
        # AND RESERVED AGAINST (stated exactly, 2026-09-01 review finding D). A builder that
        # measures its own max loss to size by it -- the two 1x2 backspreads do -- measures
        # BEFORE the concession, because `_quote_with_concession` is applied here, after
        # sizing, deliberately (see the note at the top of this method). So on a trial with
        # `entry_cross > 0` the STAMP is the more conservative of the two: the concession
        # moves the limit against the entry by at most the ratio-weighted sum of the legs'
        # modelled half-spreads, which for a debit RAISES the measured max loss and for a
        # credit lowers the credit and so raises it too. The gap is exactly the conceded
        # amount x 100 per contract -- `quote_concession`'s ratio-weighted sum of modelled
        # half-spreads, i.e. at most one half-spread per leg (2.5% of premium at the grid's
        # --option-spread-pct 5.0). It is zero at the 0.0 default and on every live account
        # (none models a spread), and it errs against the strategy in both directions. What
        # it is NOT is "one measurement shared by sizing, reserve and stop": those three
        # agree exactly only when the concession is inert.
        max_loss_per_contract = _measured_max_loss_per_contract(legs, limit_price)
        if max_loss_per_contract is not None:
            data["max_loss_per_contract"] = max_loss_per_contract
        # THE EVENT-CLOCK CARRY-FORWARD (design 2026-08-31 leaps-grid S9, the TIMING SPLIT).
        # Same seam and same discipline as the max-loss stamp above: the EXIT needs the date
        # of the event this ENTRY was taken for, and by exit time the recommendation in hand
        # is a DIFFERENT, later one (next quarter's print, or another expert entirely). The
        # order row is the only thing that travels with the position, so the date rides it and
        # ``days_after_event`` reads it BACK -- no re-fetch of the earnings calendar, no second
        # timing source that could disagree with the one the entry was timed on.
        #
        # STAMPED ONLY WHEN THE RECOMMENDATION CARRIES ONE. Absence of the key is the gate:
        # every order not opened off an earnings-event recommendation has no key, and
        # ``days_after_event`` is then UNEVALUABLE for that position rather than reading the
        # event as "today" and flattening it on sight. ISO string, not a ``date``: ``data`` is
        # a JSON column.
        event_day = stamped_event_date(self.expert_recommendation)
        if event_day is not None:
            data[ORDER_EVENT_DATE_KEY] = event_day.isoformat()
        # THE RM'S DENOMINATOR IS A DIFFERENT QUESTION and keeps the cover (2026-08-31,
        # OPERATOR-RATIFIED VALUATION). The rails ask "how much of the sleeve does this
        # structure commit", which IS the whole position -- stock included -- so a verified
        # covered call is measurable there: (spot - credit) x 100 per contract, the cover
        # priced at CURRENT SPOT at decision time and never at the shares' historical cost
        # basis (folding unrealized stock P&L into a forward-looking risk number would make
        # the same short call charge differently for reasons that have nothing to do with
        # its risk). This is what keeps the covered call and the wheel's CC phase ADMISSIBLE
        # to the rails, charged to the deployment cap as COVERED risk
        # (candidate_from_entry), never to the naked/uncovered sub-cap.
        rm_max_loss_per_contract = (
            max_loss_per_contract if stock_cover_price is None
            else _measured_max_loss_per_contract(legs, limit_price,
                                                 stock_cover_price=stock_cover_price))
        # THE OPTION TRADE RECORD (BT/live option parity, plan Part C2). Built HERE, the one
        # choke point both runtimes reach, so live and backtest write the same keys by the same
        # arithmetic from their own source values. BEFORE the broker call. Only a missing or
        # unusable spot REFUSES the entry (logged ERROR, failed result, nothing submitted); any
        # other failure to build the record is logged at ERROR, stored as {"version", "error"}
        # and the entry proceeds -- the record is analysis data, never an input to the decision.
        record, refusal = self._entry_record_or_refusal(
            legs, quantity=quantity, limit_price=limit_price, option_strategy=option_strategy,
            max_loss_per_contract=max_loss_per_contract)
        if refusal is not None:
            data["entry_record_refusal"] = refusal
            return self._result(False, f"{option_strategy} for {self.instrument_name} "
                                       f"REFUSED before the broker: {refusal}", data)
        if record is not None:
            data["entry_record"] = record
        if not self.submit_to_broker:
            logger.info(f"_OptionEntryAction: submit disabled for {self.instrument_name} "
                        f"{option_strategy} - recording informational result")
            return self._result(True,
                                 f"{option_strategy} for {self.instrument_name} (manual review, not submitted)",
                                 data)
        # THE OPTION RISK MANAGER (design 2026-08-27 SS4, review finding F5). This is the one
        # choke point all nineteen builders reach, and it is reached identically by the live
        # pass (TradeManager -> TradeActionEvaluator) and by the backtest engine
        # (daily_engine -> TradeActionEvaluator), so ONE call arms both runtimes -- which is
        # the whole content of SS4's operator decision.
        #
        # BEHIND the submit_to_broker branch, deliberately (it was ahead of it until
        # 2026-09-01). The gate is not a read: it JOURNALS its verdict and, on an admission,
        # the caller CHARGES the sleeve for what is now in flight. Run on a preview, it wrote
        # "admitted" into the run record for a structure that was never sent, and the run
        # report then showed entries the operator's book never took. A preview is not an
        # entry, so it does not consume the sleeve's headroom and does not appear in the
        # entry journal.
        #
        # The max loss is HANDED to the RM, never re-derived there: no leg reconstruction, no
        # OCC parsing. It equals the stamped value on every structure except a verified
        # covered call, where the stamp is absent (see above) and the RM is given the
        # cover-inclusive measurement instead.
        rm_expert, rm_instance_id = self._option_risk_manager()
        rm_candidate = None
        if rm_expert is not None:
            verdict = admit_option_entry(
                expert=rm_expert, account=self.account, expert_instance_id=rm_instance_id,
                underlying=self.instrument_name, option_strategy=option_strategy,
                legs=legs, quantity=quantity,
                max_loss_per_contract=rm_max_loss_per_contract,
                stock_cover_price=stock_cover_price)
            if not verdict.allowed:
                data["option_rm_rail"] = verdict.reason
                return self._result(False, verdict.message, data)
            rm_candidate = verdict.candidate
        note_submit("submit_option_order", legs=legs, quantity=quantity, order_type="limit",
                    limit_price=limit_price, option_strategy=option_strategy,
                    expert_recommendation_id=expert_rec_id, transaction_id=None)
        order = self.account.submit_option_order(
            legs=legs, quantity=quantity, order_type="limit", limit_price=limit_price,
            option_strategy=option_strategy, expert_recommendation_id=expert_rec_id)
        if order is None:
            return self._result(False, f"Failed to submit {option_strategy} for {self.instrument_name}", data)
        order_id = getattr(order, "id", None)
        data["order_id"] = order_id
        if rm_candidate is not None:
            # Charge the sleeve for what is now on the wire. Its transaction is WAITING with
            # no executed leg, so book_totals cannot see it until it fills, and without this
            # every later candidate in the same cycle would measure the book as if this
            # structure did not exist -- the concentrated book F5 says the rails exist to
            # stop. The charge is dropped again the moment the transaction becomes visible.
            record_submitted(rm_instance_id, getattr(order, "transaction_id", None),
                             rm_candidate, **self._record_submitted_kwargs())
        # Persist the entry facts on the order row. FIVE of them, from four lineages:
        #   - option_reserve       -- the short-premium reserve, so available BP reflects it;
        #   - max_loss_per_contract -- the measured max loss, so the loss_pct_of_max_loss exit
        #     can read its denominator back off the row (design 2026-08-29 S8.2);
        #   - earnings_event_date  -- the stamped event this entry was timed on, so the
        #     days_after_event exit can read it back (design 2026-08-31 leaps-grid S9);
        #   - entry_cross          -- the entry-quote concession fraction, so a later
        #     DISCRETIONARY close can concede the SAME fraction this entry did (review
        #     2026-08-30 F7; see CloseOptionAction._close_cross_fraction);
        #   - entry_record         -- the option trade record (BT/live parity Part C2), what a
        #     live-vs-backtest comparison reads back; added by NAME below, not via the tuple.
        # entry_cross is persisted whenever the gene is set (not only when it moved this
        # particular quote) and is absent for the 0.0 default, so a default run's order row
        # is byte-identical to before.
        #
        # THIS TUPLE IS A WHITELIST, AND THAT IS THE TRAP. A key written into ``data`` above
        # but missing HERE reaches the TradeActionResult (so every log and every UI row shows
        # it) and never reaches the ORDER, which is where the exit conditions read. The stamp
        # would look configured and be inert -- the ``days_after_event`` gene would be a dead
        # gene the GA tuned for a whole campaign. Named by constant, not spelled again.
        #   (and ``min_one_contract_floor``, only when the 1-contract floor sized the entry, so
        #   a run report can count floored entries off the rows and a live row says it too.)
        entry_facts = {k: data[k] for k in ("option_reserve", "max_loss_per_contract",
                                            ORDER_EVENT_DATE_KEY, "min_one_contract_floor")
                       if k in data}
        # The caller-STATED facts, which is what makes them immune to the whitelist trap
        # above: the builder that needs a fact on the row names it at the call site instead
        # of hoping somebody remembered to extend a tuple three hundred lines away.
        if extra_entry_facts:
            entry_facts.update(extra_entry_facts)
        # The trade record rides the row by NAME, like the caller-stated facts: it is what a
        # later live-vs-backtest comparison reads back, so it must never be whitelisted away.
        if "entry_record" in data:                  # absent on a GA fitness trial
            entry_facts["entry_record"] = data["entry_record"]
        if self.entry_cross is not None and float(self.entry_cross) != ENTRY_CROSS_NEUTRAL:
            entry_facts["entry_cross"] = float(self.entry_cross)
        # The style-group MEMBER TAG rides the row by NAME too (never via the whitelist tuple
        # above -- the trap that comment describes): EntryTagCondition reads it back off this
        # row to scope the member's exits. Only when the rule carried one, so every untagged
        # entry's row -- every existing run and every live rule -- is byte-identical.
        if self.entry_tag is not None:
            entry_facts[ORDER_ENTRY_TAG_KEY] = self.entry_tag
        # A TAGGED entry whose tag cannot reach its row is NOT a success: the order is on the
        # wire, but the member's tag-scoped exits read only the row, so they could never close
        # it. Every path that would otherwise skip or swallow the write (no order id, no row,
        # InstanceNotFound or any absorbed error) raises this instead. Untagged entries keep
        # today's log-and-continue behaviour exactly.
        tag_lost = None
        if (entry_facts or sizing_note) and order_id is not None:
            try:
                stored = get_instance(TradingOrder, order_id)
                if stored is not None:
                    stored.data = {**(stored.data or {}), **entry_facts}
                    if sizing_note:
                        stored.comment = (f"{stored.comment}; {sizing_note}" if stored.comment
                                          else sizing_note)
                    update_instance(stored)
                elif self.entry_tag is not None:
                    tag_lost = f"order row {order_id} does not exist"
            except Exception as e:
                absorb_if_benign(e, InstanceNotFound)
                logger.error(f"Failed to persist entry facts {sorted(entry_facts)} on "
                             f"order {order_id}: {e}", exc_info=True)
                if self.entry_tag is not None:
                    tag_lost = f"{type(e).__name__}: {e}"
        elif self.entry_tag is not None:
            tag_lost = "the broker returned no order id"
        if tag_lost is not None:
            raise RuntimeError(
                f"ENTRY_TAG_NOT_STAMPED: {option_strategy} for {self.instrument_name} was "
                f"submitted (order {order_id}) but entry_tag={self.entry_tag} could not be "
                f"written to its order row ({tag_lost}); the member's tag-scoped exits can "
                f"never close this position")
        message = f"Submitted {option_strategy} for {self.instrument_name}"
        if sizing_note:
            message += f"; {sizing_note}"
        return self._result(True, message, data)

    def _entry_record_or_refusal(self, legs: List[OptionLeg], *, quantity: int,
                                 limit_price: float, option_strategy: str,
                                 max_loss_per_contract: Optional[float]
                                 ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """``(record, None)``, or ``(None, reason)`` when the entry must be REFUSED.

        THE RECORD IS ANALYSIS DATA; THE ENTRY DECISION DOES NOT DEPEND ON IT (controller
        decision, 2026-09-23). Two branches, and only two:

        * NO USABLE SPOT for a leg with a chosen contract -> REFUSED (logged ERROR with the
          symbol; the caller returns a failed action result). The one intended refusal: the
          missing spot that would fabricate a moneyness says the decision itself was blind.
        * ANY OTHER failure building the record -> logged ERROR with the traceback, and the
          entry PROCEEDS carrying ``{"version", "error": "<Type>: <msg>"}`` so the gap is
          visible on the row, never silent. That includes an account that declares no
          ``OPTION_GREEKS_SOURCE`` (``OptionGreeksSourceUndeclared``). Split-basis refusals
          (``failure_modes.is_never_absorbed``) still propagate.
        """
        try:
            if not self.account.records_option_trades():
                # A GA FITNESS TRIAL (``option_trade_records`` False): no record is built --
                # no snapshots, no payoff chart. The REFUSAL GATE still runs, identically:
                # whether this entry happens must not depend on whether it is being recorded.
                self._entry_record_spot(legs)
                return None, None
            return self._build_entry_record(
                legs, quantity=quantity, limit_price=limit_price,
                option_strategy=option_strategy,
                max_loss_per_contract=max_loss_per_contract), None
        except EntryRecordSpotUnavailable as e:
            logger.error(f"{option_strategy} for {self.instrument_name} REFUSED before the "
                         f"broker: {e}")
            return None, str(e)
        except Exception as e:  # noqa: BLE001 -- analysis data never blocks an entry (above)
            if is_never_absorbed(e):
                raise
            logger.error(f"Option entry record for {self.instrument_name} {option_strategy} "
                         f"could not be built ({type(e).__name__}: {e}); the entry proceeds "
                         f"with an error record", exc_info=True)
            return {"version": OPTION_TRADE_RECORD_VERSION,
                    "error": f"{type(e).__name__}: {e}"}, None

    def _entry_record_spot(self, legs: List[OptionLeg]) -> Tuple[str, Any]:
        """``(greeks_source, spot)`` for the entry record -- and THE REFUSAL GATE, which runs in
        both record shapes (full, and none on a GA fitness trial) so the entry decision is the
        same either way. Raises ``OptionGreeksSourceUndeclared`` (-> an error record, the entry
        proceeds) or ``EntryRecordSpotUnavailable`` (-> the entry is REFUSED)."""
        greeks_source = getattr(self.account, "OPTION_GREEKS_SOURCE", None)
        if not greeks_source:
            raise OptionGreeksSourceUndeclared(
                f"{type(self.account).__name__} declares no OPTION_GREEKS_SOURCE; an option "
                f"entry record for {self.instrument_name} cannot say how its greeks were "
                f"measured. Declare it on the account class ('broker', 'bs_from_close', ...).")
        spot = self._last_spot
        quoted = any(leg.quote is not None for leg in legs)
        if spot is None and quoted:
            # Only a leg snapshot needs the spot; a ticket with no chosen contract reads none.
            spot = self.account.get_option_underlying_price(self.instrument_name)
        if quoted:
            if usable_spot(spot) is None:
                raise EntryRecordSpotUnavailable(
                    f"no usable underlying price for {self.instrument_name} (got {spot!r}); "
                    f"the option trade record never stores a moneyness against a missing spot")
        return greeks_source, spot

    def _build_entry_record(self, legs: List[OptionLeg], *, quantity: int, limit_price: float,
                            option_strategy: str,
                            max_loss_per_contract: Optional[float]) -> Dict[str, Any]:
        """The ``option_trade_record_v1`` of this entry (``core.option_trade_record``).

        SOURCES, one per field family, the same calls on both paths:
          * spot           -- the value ``_spot`` returned to the builder (``_last_spot``); only
            when the builder read none is ``get_option_underlying_price`` asked, once. Unusable
            -> ``EntryRecordSpotUnavailable``, a refused entry (never a 0);
          * decision label -- ``_today()`` (the action's one read of ``account.decision_label``);
            data session = ``decision_data_session`` of it;
          * greeks source  -- PER ROW: the chain contract's own ``greeks_source`` when it states
            one, else the account's ``OPTION_GREEKS_SOURCE``. An account that declares none raises
            ``OptionGreeksSourceUndeclared``, which ``_entry_record_or_refusal`` logs at ERROR
            and records as an ``error`` record -- never a leg tagged unknown;
          * quote time     -- the chosen contract's own ``quote_time`` (live: Alpaca's quote
            stamp; backtest: None, the bar has no quote instant).

        A leg with no chain contract (``quote is None``) gets no leg snapshot and is NAMED in
        ``legs_without_quote``. Every entry builder sets ``quote`` today, so the list is empty
        on every entry; it exists so a future builder that forgets is visible, not silent.

        STRUCTURE: ``max_loss`` is the stamped ``max_loss_per_contract`` (the same measurement,
        not a second one); ``max_profit`` and ``breakevens`` come from
        ``option_payoff_chart.build_payoff_chart`` over ``_entry_payoff_legs`` -- the payoff
        engine the live option chart uses. Where that refuses (a leg with no right/strike, a
        multi-expiry structure such as the PMCC diagonal) both are None and the reason is kept.
        """
        greeks_source, spot = self._entry_record_spot(legs)
        label = self._today()
        data_session = decision_data_session(label)
        snapshots, without_quote = snapshot_legs(
            [(leg, leg.quote) for leg in legs], spot=spot, data_session=data_session,
            decision_label=label, greeks_source=greeks_source)
        max_profit = breakevens = None
        max_loss_state = max_profit_state = None
        unavailable = None
        payoff_legs = _entry_payoff_legs(legs, limit_price)
        if payoff_legs is None:
            unavailable = "the order's legs and limit do not derive a payoff"
        else:
            chart = build_payoff_chart([
                ChartLeg(payoff=p, expiry=(leg.expiry.isoformat() if leg.expiry else None),
                         underlying=leg.underlying)
                for p, leg in zip(payoff_legs, legs)])
            if isinstance(chart, PayoffUnavailable):
                unavailable = chart.reason
            else:
                max_loss_state = chart.max_loss.state
                max_profit_state = chart.max_profit.state
                max_profit = chart.max_profit.amount
                breakevens = list(chart.breakevens)
        structure = structure_snapshot(
            snapshots, strategy=option_strategy, quantity=quantity,
            multiplier=DEFAULT_OPTION_MULTIPLIER, net_price=limit_price,
            max_loss=max_loss_per_contract, max_profit=max_profit, breakevens=breakevens,
            max_loss_state=max_loss_state, max_profit_state=max_profit_state,
            payoff_unavailable_reason=unavailable)
        return _entry_record(snapshots, structure, without_quote)

    def _build_and_submit(self) -> Dict[str, Any]:
        raise NotImplementedError

    def _resolve(self):
        """Select contracts, build legs, price the structure. Return a ``ResolvedStructure``
        — or, for a refusal, the ``self._result(False, ...)`` dict the builder already returns.

        REFUSALS STAY AS ``_result`` DICTS, not ``StructureRefusal``. ``_result`` PERSISTS a
        ``TradeActionResult`` row (``create_and_save_action_result``), and the UI reads those
        rows; returning a pure value object here would silently stop writing them. The typed
        refusal is a Phase 3 concern, on the risk-manager side.

        NO QUANTITY, AND NO ACCOUNT STATE THAT DEPENDS ON ONE. Everything a single action can
        know about one structure belongs here; everything that needs the size belongs in
        ``_size_and_submit``.

        MIGRATION BRIDGE, DELIBERATE. The default delegates to the legacy ``_build_and_submit``
        because the split lands in three phases: 2a converts the 7 premium-sized builders, 2b
        the 8 reserve-sized ones and 2c the 2 share-overlay ones. An unconverted builder still
        ends at ``_submit_option_order`` and so returns a result dict, which ``execute()``
        passes straight back — byte-identical to calling ``_build_and_submit()`` directly, which
        is what makes this refactor behaviour-neutral for the builders it has not reached yet.
        Delete this body (back to ``raise NotImplementedError``) once ``_build_and_submit`` has
        no definitions left.
        """
        return self._build_and_submit()

    def _dte_for(self, expiry) -> int:
        """Days to expiry against the action's clock (simulated in a backtest, wall in live).

        Broken out because NO builder computed this before — it existed only transiently inside
        ``_refuse_if_arc_below_floor``, and only when an ARC floor was configured.
        ``ResolvedStructure`` needs it unconditionally.
        """
        return (expiry - self._today()).days

    def _capital_headroom(self):
        """``(headroom, unmeasurable names)``: what this entry's EXPERT may still commit.

        THE STOCK PATH'S "money left to spend", read for options and the same in backtest and live:
        ``MarketExpertInterface.get_available_equity_balance_detail`` (the expert's
        ``virtual_equity_pct`` slice of the account's equity, less what its stocks AND options have
        committed -- debit premium, credit collateral, working entries -- clamped by the broker's
        remaining buying power and the account's exposure headroom exactly as the stock path's is).
        An entry that belongs to no expert reads the account's own 100 % slice
        (``account_available_equity_detail``). ``(None, names)`` is UNKNOWN: every name is a row to
        repair, and no gate may read it as room."""
        rec = self.expert_recommendation
        instance_id = rec.instance_id if rec else None
        if instance_id:
            from ba2_common.core.instance_resolver import get_instance_resolver
            expert = get_instance_resolver().get_expert_instance(instance_id)
            if expert is None:
                return None, (f"expert instance {instance_id} could not be resolved",)
            return expert.get_available_equity_balance_detail()
        from ba2_common.core.interfaces.MarketExpertInterface import account_available_equity_detail
        return account_available_equity_detail(self.account)

    def _reserve_refusal(self, required: float) -> Optional[str]:
        """None if a ``required`` reserve fits, else WHICH gate refused it and by how much.

        Two gates, in order: the account's own reserve gate (``check_option_buying_power``, an
        outer check) and this expert's capital headroom (``_capital_headroom``). The headroom
        counts pending debit entries, open stock positions and every other structure's
        collateral, so a credit structure is refused when any of them has spoken for the capital
        -- wider than the debit arm it was added for, and the same in backtest and live.

        The reason names the binding gate because the two mean different things to an operator:
        the BROKER being out of option buying power is an account problem, while the EXPERT's
        slice (its ``virtual_equity_pct`` of equity, less what it has committed) being spent is
        the sizing rule working as designed. A single "Insufficient buying power" for both sent
        the 2026-10-22 investigation to the broker when the expert's slice was what refused."""
        if required <= 0:
            return None
        if not self.account.check_option_buying_power(required):
            return (f"the account's option buying power cannot reserve {required:,.2f} "
                    f"(broker limit, check_option_buying_power)")
        headroom, names = self._capital_headroom()
        if headroom is None:
            reason = (f"reserve {required:,.2f} cannot be checked, the expert's capital headroom "
                      f"is unmeasurable: " + "; ".join(names))
            logger.warning(f"{self.instrument_name}: {reason}")
            return reason
        if required <= headroom:
            return None
        return (f"reserve {required:,.2f} exceeds the expert's capital headroom {headroom:,.2f} "
                f"(its equity slice less what its open and pending positions commit)")

    def _fit_debit_to_capital(self, quantity: int, commit_per_contract: float,
                              option_strategy: str
                              ) -> "Tuple[int, Optional[Dict[str, Any]], Optional[str]]":
        """``(quantity that fits, None, note)`` or ``(quantity, refusal, None)`` for a
        premium-sized entry. ``note`` is non-None exactly when the size was CUT, and says why
        ("sized 12 -> 7 contracts: option capital headroom $X ..."); ``_size_and_submit`` carries it
        into the result message, the result data and the order comment.

        THE CAPITAL LIMIT OF THE OPTION BOOK (owner rule, 2026-10-06): an expert's stocks and options
        together never commit more than 100 % of its equity share, "like with stocks". The number is
        ``_capital_headroom`` -- the stock path's own remaining-balance calculation, per EXPERT,
        identical in backtest and live. The size is CUT to what fits; REFUSED when not even one
        contract fits, or when the headroom cannot be measured -- and then the refusal NAMES every
        row that could not be read, so it can be repaired. Unknown never reads as room.

        NO FAIL-OPEN: an expert with no capital model, or a non-numeric headroom, is a defect and
        raises (``AttributeError`` / ``TypeError``). Test doubles carry the model.
        """
        headroom, names = self._capital_headroom()
        if headroom is None:
            culprits = "; ".join(names)
            logger.warning(f"{option_strategy} on {self.instrument_name} REFUSED: the option "
                           f"capital headroom is unmeasurable: {culprits}")
            return quantity, self._result(
                False, f"{option_strategy} on {self.instrument_name} refused: the option capital "
                       f"headroom cannot be measured: {culprits}"), None
        if isinstance(headroom, bool) or not isinstance(headroom, (int, float)):
            raise TypeError(f"the capital headroom must be a number or None, got {headroom!r}")
        fits = int(math.floor(headroom / commit_per_contract)) if headroom > 0 else 0
        # The same float comparison the fill makes: never one contract past the room.
        while fits > 0 and fits * commit_per_contract > headroom:
            fits -= 1
        if fits >= quantity:
            return quantity, None, None
        if fits < 1:
            logger.warning(f"{option_strategy} on {self.instrument_name} REFUSED: one contract "
                           f"commits {commit_per_contract:.2f} but only {headroom:.2f} of option "
                           f"capital is uncommitted")
            return quantity, self._result(
                False, f"Insufficient option capital for {option_strategy} on "
                       f"{self.instrument_name}: one contract commits {commit_per_contract:.2f}, "
                       f"{headroom:.2f} is uncommitted"), None
        note = (f"sized {quantity} -> {fits} contract(s): option capital headroom "
                f"${headroom:,.2f} ({commit_per_contract:,.2f} per contract)")
        logger.warning(f"{option_strategy} on {self.instrument_name} DOWNSIZED: {note}")
        return fits, None, note

    def _size_and_submit(self, resolved) -> Dict[str, Any]:
        """Size ``resolved`` and submit it. The former tail of every ``_build_and_submit``.

        BYTE-IDENTICAL ARITHMETIC TO WHAT IT REPLACES. ``_size(premium, pct)`` computed
        ``floor(budget / (premium * 100))`` and ``_size_by_reserve(reserve, pct)`` computed
        ``floor(budget / reserve)``. Both are ``floor(budget / cost_per_contract)``, which is
        why ``ResolvedStructure`` carries that single number instead of the two inputs.
        """
        cost = resolved.cost_per_contract
        extra_per_contract = 0.0
        if resolved.sizing_basis == "premium":
            # A DEBIT structure is sized by what it can LOSE, which is its debit only when the
            # debit is the worst case (``option_payoff.sizing_risk``, the one definition live
            # and backtest share). A call butterfly with a wider upper wing can lose more; a
            # balanced one sizes exactly as before.
            risk = _sizing_risk(resolved.payoff_legs, cost)
            if risk.state == _PAYOFF_UNBOUNDED:
                logger.warning(
                    f"{resolved.option_strategy} on {self.instrument_name} REFUSED: unbounded "
                    f"loss, so there is no max loss to size a premium-sized entry by")
                return self._result(
                    False, f"{resolved.option_strategy} on {self.instrument_name} has unbounded "
                           f"loss: refused (a premium-sized entry is sized by its max loss)")
            cost = risk.risk_per_contract
            extra_per_contract = risk.extra_beyond_outlay
        quantity = self._size_by_cost(cost, self.sizing)
        sizing_note = None
        if quantity >= 1 and resolved.sizing_basis == "premium":
            # A DEBIT entry spends cash the account must still hold: what it pays (and, for a
            # structure that can lose more than its debit, the excess it reserves -- ``cost``
            # is that whole commitment per contract) cannot exceed the headroom left after the
            # collateral reserved by credit structures and the debit entries still in flight.
            quantity, refusal, sizing_note = self._fit_debit_to_capital(
                quantity, cost, resolved.option_strategy)
            if refusal is not None:
                return refusal
        # What ONE contract of this entry pays (the debit), recorded on the order so a working
        # entry with no limit price can still be valued by the capital headroom.
        entry_facts = ({OptionsAccountInterface.ENTRY_DEBIT_PER_CONTRACT_KEY: resolved.cost_per_contract}
                       if resolved.sizing_basis == "premium" else None)
        if quantity >= 1 and extra_per_contract > 0.0:
            # The loss beyond the debit is NOT paid at the fill, so it is reserved (the debit is
            # already out of the account). Honoured by ``reserved_option_buying_power_detail``
            # for any strategy that records a positive ``option_reserve``.
            reserve = extra_per_contract * quantity
            refused = self._reserve_refusal(reserve)
            if refused is not None:
                return self._result(
                    False, f"{resolved.option_strategy} on {self.instrument_name} NOT PLACED: "
                           f"{refused}")
            return self._submit_option_order(
                resolved.legs, quantity, resolved.limit_price, resolved.option_strategy,
                option_reserve=reserve, extra_entry_facts=entry_facts, sizing_note=sizing_note)
        if quantity < 1:
            # The structure's OWN historical wording, not a uniform one. These strings are
            # persisted to TradeActionResult.message and rendered in the UI as the reason an
            # entry did not fire; rewording five of seven of them would have made "behaviour
            # neutral" false in the one place a user actually looks.
            return self._budget_refusal(
                resolved.budget_refusal_message
                or (f"Insufficient budget to size {resolved.option_strategy} for "
                    f"{self.instrument_name}"))
        return self._submit_option_order(
            resolved.legs, quantity, resolved.limit_price, resolved.option_strategy,
            extra_entry_facts=entry_facts, sizing_note=sizing_note)

    def execute(self) -> "TradeActionResult":
        # Replay capture (option selection replay): a no-op outside a capture scope.
        with record_option_action(self) as _rec:
            _rec.result = result = self._execute_entry()
            return result

    def _execute_entry(self) -> "TradeActionResult":
        # One execute, one decision: the spot the record reuses is THIS run's, never a
        # previous execute's on the same action object.
        self._last_spot = None
        # Same for the 1-contract floor's state: a share-sized overlay never calls the sizer,
        # so without this reset it could report a previous execute's floor on its own order.
        self._min_one_contract_note = None
        self._min_one_contract_applied = False
        try:
            if not self._supports_options():
                return self._result(False, f"Account does not support options for {self.instrument_name}")
            resolved = self._resolve()
            if not isinstance(resolved, ResolvedStructure):
                return resolved          # a refusal dict from _result(False, ...)
            return self._size_and_submit(resolved)
        except OptionLiquidityDataMissingToday as e:
            # NOT a misconfiguration: this source HAS published the field before, so today's
            # chain simply came back without it (Alpaca types open_interest Optional). The
            # entry is still refused — a gate is never applied to a chain that cannot answer
            # it — but a transient broker gap must not shout ERROR once per symbol per day,
            # nor tell the user to clear a gate they will want back tomorrow.
            logger.warning(f"{self._action_type_value()} for {self.instrument_name}: {e}")
            return self._result(False, str(e))
        except OptionSelectionConfigError as e:
            # A parameter that can never select anything (a liquidity gate the data source
            # cannot answer, an inverted DTE window). NOT a runtime failure and not a
            # market condition — surface the exact knob instead of "No liquid <structure>",
            # which reads as "the chain is thin" and sends the user hunting the wrong thing.
            logger.error(f"{self._action_type_value()} for {self.instrument_name} is "
                         f"misconfigured: {e}")
            return self._result(False, str(e))
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error executing {self._action_type_value()} for {self.instrument_name}: {e}",
                         exc_info=True)
            return self._result(False, f"Error executing option action: {str(e)}")


class BuyCallAction(_OptionEntryAction):
    """Buy a single long call (debit) selected from the chain."""

    OPTION_TYPE = OptionRight.CALL

    def _action_type_value(self) -> str:
        return ExpertActionType.BUY_CALL.value

    def _resolve(self):
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        contract = select_single(
            chain, method=self.strike_method, strike_param=self.strike_param, spot=spot,
            option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if contract is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid call contract for {self.instrument_name}"))
        if contract.ask is None or contract.ask <= 0:
            return self._result(False, f"No ask price for {contract.symbol}")
        limit_price = contract.ask                          # buy at ASK
        leg = OptionLeg(contract_symbol=contract.symbol, side=OrderDirection.BUY,
                        position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                        strike=contract.strike, expiry=contract.expiry, underlying=contract.underlying, quote=contract)
        return ResolvedStructure(
            request=None, legs=[leg],
            payoff_legs=[PayoffLeg(kind="call", side=OrderDirection.BUY,
                                   premium=contract.ask, strike=contract.strike)],
            limit_price=limit_price, option_strategy="long_call",
            dte=self._dte_for(contract.expiry), reserve_per_contract=0.0,
            cost_per_contract=limit_price * 100.0, sizing_basis="premium",
            budget_refusal_message=(
                f"Insufficient budget to size long_call for {self.instrument_name} "
                f"(premium={limit_price})"),
            reserve_kwargs={})

    def get_description(self) -> str:
        return f"Buy long call on {self.instrument_name}"


class OpenBullCallSpreadAction(_OptionEntryAction):
    """Open a bull call (debit) vertical spread: buy lower strike, sell higher strike."""

    OPTION_TYPE = OptionRight.CALL

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_BULL_CALL_SPREAD.value

    def _resolve(self):
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        long_param, short_param = self._spread_params()
        pair = select_vertical_spread(
            chain, method=self.strike_method, long_param=long_param, short_param=short_param,
            spot=spot, option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if pair is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid bull call spread for {self.instrument_name}"))
        long_c, short_c = pair
        if long_c.ask is None or short_c.bid is None:
            return self._result(False, f"Missing quote for spread legs on {self.instrument_name}")
        net_debit = round(long_c.ask - short_c.bid, 4)      # buy long@ask, sell short@bid
        if net_debit <= 0:
            return self._result(False,
                                f"Non-positive net debit ({net_debit}) for {self.instrument_name} spread")
        long_leg = OptionLeg(contract_symbol=long_c.symbol, side=OrderDirection.BUY,
                             position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                             strike=long_c.strike, expiry=long_c.expiry, underlying=long_c.underlying, quote=long_c)
        short_leg = OptionLeg(contract_symbol=short_c.symbol, side=OrderDirection.SELL,
                              position_intent="sell_to_open", option_type=self.OPTION_TYPE,
                              strike=short_c.strike, expiry=short_c.expiry, underlying=short_c.underlying, quote=short_c)
        return ResolvedStructure(
            request=None, legs=[long_leg, short_leg],
            payoff_legs=[PayoffLeg(kind="call", side=OrderDirection.BUY,
                                   premium=long_c.ask, strike=long_c.strike),
                         PayoffLeg(kind="call", side=OrderDirection.SELL,
                                   premium=short_c.bid, strike=short_c.strike)],
            limit_price=net_debit, option_strategy="bull_call_spread",
            dte=self._dte_for(long_c.expiry), reserve_per_contract=0.0,
            cost_per_contract=net_debit * 100.0, sizing_basis="premium",
            budget_refusal_message=(
                f"Insufficient budget to size bull_call_spread for {self.instrument_name} "
                f"(net_debit={net_debit})"),
            reserve_kwargs={})

    def get_description(self) -> str:
        return f"Open bull call spread on {self.instrument_name}"


class BuyPutAction(_OptionEntryAction):
    """Buy a single long put (debit) selected from the chain."""

    OPTION_TYPE = OptionRight.PUT

    def _action_type_value(self) -> str:
        return ExpertActionType.BUY_PUT.value

    def _resolve(self):
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        contract = select_single(
            chain, method=self.strike_method, strike_param=self.strike_param, spot=spot,
            option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if contract is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid put contract for {self.instrument_name}"))
        if contract.ask is None or contract.ask <= 0:
            return self._result(False, f"No ask price for {contract.symbol}")
        limit_price = contract.ask                          # buy at ASK
        leg = OptionLeg(contract_symbol=contract.symbol, side=OrderDirection.BUY,
                        position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                        strike=contract.strike, expiry=contract.expiry, underlying=contract.underlying, quote=contract)
        return ResolvedStructure(
            request=None, legs=[leg],
            payoff_legs=[PayoffLeg(kind="put", side=OrderDirection.BUY,
                                   premium=contract.ask, strike=contract.strike)],
            limit_price=limit_price, option_strategy="long_put",
            dte=self._dte_for(contract.expiry), reserve_per_contract=0.0,
            cost_per_contract=limit_price * 100.0, sizing_basis="premium",
            budget_refusal_message=(
                f"Insufficient budget to size long_put for {self.instrument_name} "
                f"(premium={limit_price})"),
            reserve_kwargs={})

    def get_description(self) -> str:
        return f"Buy long put on {self.instrument_name}"


class OpenBearPutSpreadAction(_OptionEntryAction):
    """Open a bear put (debit) vertical spread: buy higher strike, sell lower strike."""

    OPTION_TYPE = OptionRight.PUT

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_BEAR_PUT_SPREAD.value

    def _resolve(self):
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        long_param, short_param = self._spread_params()
        pair = select_vertical_spread(
            chain, method=self.strike_method, long_param=long_param, short_param=short_param,
            spot=spot, option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if pair is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid bear put spread for {self.instrument_name}"))
        # For a PUT debit spread the selector returns (long, short) with long.strike > short.strike.
        long_c, short_c = pair
        if long_c.ask is None or short_c.bid is None:
            return self._result(False, f"Missing quote for spread legs on {self.instrument_name}")
        net_debit = round(long_c.ask - short_c.bid, 4)      # buy long@ask, sell short@bid
        if net_debit <= 0:
            return self._result(False,
                                f"Non-positive net debit ({net_debit}) for {self.instrument_name} spread")
        long_leg = OptionLeg(contract_symbol=long_c.symbol, side=OrderDirection.BUY,
                             position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                             strike=long_c.strike, expiry=long_c.expiry, underlying=long_c.underlying, quote=long_c)
        short_leg = OptionLeg(contract_symbol=short_c.symbol, side=OrderDirection.SELL,
                              position_intent="sell_to_open", option_type=self.OPTION_TYPE,
                              strike=short_c.strike, expiry=short_c.expiry, underlying=short_c.underlying, quote=short_c)
        return ResolvedStructure(
            request=None, legs=[long_leg, short_leg],
            payoff_legs=[PayoffLeg(kind="put", side=OrderDirection.BUY,
                                   premium=long_c.ask, strike=long_c.strike),
                         PayoffLeg(kind="put", side=OrderDirection.SELL,
                                   premium=short_c.bid, strike=short_c.strike)],
            limit_price=net_debit, option_strategy="bear_put_spread",
            dte=self._dte_for(long_c.expiry), reserve_per_contract=0.0,
            cost_per_contract=net_debit * 100.0, sizing_basis="premium",
            budget_refusal_message=(
                f"Insufficient budget to size bear_put_spread for {self.instrument_name} "
                f"(net_debit={net_debit})"),
            reserve_kwargs={})

    def get_description(self) -> str:
        return f"Open bear put spread on {self.instrument_name}"


#: WHY NO COVERED CALL WAS WRITTEN on a bar the ruleset asked for one. Named reasons rather
#: than prose, because two different readers consume them: the backtest counts consecutive
#: uncovered-assigned bars into its results payload, and the live status path shows the reason
#: on the action result. Free text at each site would give both of them a string to parse.
COVERED_CALL_DECLINE_NO_OPTIONS = "account_has_no_options"
COVERED_CALL_DECLINE_UNMEASURABLE_SHARES = "unmeasurable_shares"
COVERED_CALL_DECLINE_SUB_LOT = "sub_lot_shares"
COVERED_CALL_DECLINE_EMPTY_CHAIN = "empty_chain"
COVERED_CALL_DECLINE_NO_CONTRACT = "no_eligible_contract"
COVERED_CALL_DECLINE_NO_BID = "no_bid"
COVERED_CALL_DECLINE_COVER_SHORT = "cover_short"

#: The key a declined covered call carries on its ``TradeActionResult`` data, and the
#: greppable marker on its one log line.
COVERED_CALL_DECLINE_KEY = "covered_call_decline"
COVERED_CALL_DECLINE_MARKER = "COVERED CALL NOT WRITTEN"


class SellCoveredCallAction(_OptionEntryAction):
    """Sell a covered call against a held equity long (one contract per 100 shares).

    EVERY DECLINE IS NAMED AND LOGGED, exactly once per bar (M8). This action sits at the
    centre of a reachable SILENT steady state: on a wheel holding assigned shares with no
    call written, ``cc_sell`` still MATCHES (its trigger is ``has_assigned_shares``), so
    ``wheel_stock_guard`` halts the ruleset behind it and nothing else can act on the
    position -- while the assignment liquidation is a no-op under ``hold_assigned_stock``,
    there is no bracket on the lot, and the engine has no end-of-run flatten. If this action
    then declines without saying so, the sleeve sits on uncovered stock indefinitely and
    every log is quiet. Six paths could do that; each now returns a named reason.

    It does NOT auto-liquidate at any threshold. Selling assigned shares is a strategy
    decision the operator owns; the platform's job is to make the state impossible to miss.
    """

    OPTION_TYPE = OptionRight.CALL

    def _action_type_value(self) -> str:
        return ExpertActionType.SELL_COVERED_CALL.value

    def _decline(self, reason: str, detail: str,
                 held: Optional[float] = None,
                 extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """ONE place formats the warning and stamps the reason.

        Per-site logging would drift in wording and in what it names; a caller counting these
        bars needs the REASON as a value, and an operator reading the log needs the symbol and
        the share count on the same line as the cause.

        ``extra`` MERGES the declining check's own numbers rather than replacing them. The
        cover check computes required/held/pledged and this wrapper used to throw all three
        away and rebuild the result from the sentence alone -- so the one decline an operator
        can actually act on ("buy 200 shares, or write one fewer contract") arrived as prose to
        be re-parsed. The stamped reason still wins on a key clash: the marker is what counters
        read and a check must not be able to rename its own decline.
        """
        shares = "unknown" if held is None else f"{held:g}"
        logger.warning(
            f"{COVERED_CALL_DECLINE_MARKER} on {self.instrument_name} "
            f"(shares held: {shares}) -- {reason}: {detail}")
        data = dict(extra or {})
        data.update({COVERED_CALL_DECLINE_KEY: reason, "held_shares": held})
        return self._result(False, detail, data=data)

    def execute(self) -> "TradeActionResult":
        # The base execute records; this wrapper makes the declines below part of the SAME
        # record (re-entry for one action object is a no-op).
        with record_option_action(self) as _rec:
            _rec.result = result = self._execute_covered_call()
            return result

    def _execute_covered_call(self) -> "TradeActionResult":
        # The non-options account is refused by the BASE execute with a plain result; named
        # here instead, so all six decline paths carry a reason and exactly one warning.
        if not self._supports_options():
            return self._decline(
                COVERED_CALL_DECLINE_NO_OPTIONS,
                f"account does not support options, so no covered call can be written on "
                f"{self.instrument_name}")
        return super().execute()

    def _build_and_submit(self) -> Dict[str, Any]:
        held = self._held_equity_shares()
        if held is None:
            # UNMEASURABLE, not zero (OPT-L4). An executed order with no filled_qty means
            # the broker did not say how many shares moved; sizing a SHORT CALL off a count
            # that may already be wrong is how a naked contract gets written. FIRST, before
            # any chain fetch — nothing downstream can improve an unknown share count.
            return self._decline(
                COVERED_CALL_DECLINE_UNMEASURABLE_SHARES,
                f"Share count for {self.instrument_name} is UNMEASURABLE — an executed "
                f"equity order carries no filled_qty, so how many shares are held cannot "
                f"be measured and a covered call written against them could be naked. "
                f"Repair the order's filled_qty; unknown is not zero.")
        quantity = self._contracts_coverable_by(held)
        if quantity < 1:
            return self._decline(
                COVERED_CALL_DECLINE_SUB_LOT,
                f"Held equity below one contract lot for covered call on {self.instrument_name} "
                f"(shares={held}, 100 required per contract) - size the equity BUY with "
                f"lot_size=100 or pick a cheaper underlying", held=held)
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._decline(COVERED_CALL_DECLINE_EMPTY_CHAIN,
                                 f"Empty option chain for {self.instrument_name}", held=held)
        liq = self._liq(chain)
        spot = self._spot()
        contract = select_single(
            chain, method=self.strike_method, strike_param=self.strike_param, spot=spot,
            option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if contract is None:
            return self._decline(COVERED_CALL_DECLINE_NO_CONTRACT, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid call contract for covered call on "
                                f"{self.instrument_name}"), held=held)
        if contract.bid is None or contract.bid <= 0:
            return self._decline(COVERED_CALL_DECLINE_NO_BID,
                                 f"No bid price for {contract.symbol}", held=held)
        limit_price = contract.bid                          # sell at BID
        leg = OptionLeg(contract_symbol=contract.symbol, side=OrderDirection.SELL,
                        position_intent="sell_to_open", option_type=self.OPTION_TYPE,
                        strike=contract.strike, expiry=contract.expiry, underlying=contract.underlying, quote=contract)
        # The ACCOUNT-WIDE cover check, which ``_held_equity_shares`` above is not: that
        # sums THIS expert's own filled buys and consults no short-call book, so a second
        # covered call written against the same lot passes it (and shares bought by
        # another expert are invisible to it). The seam refuses the same write either
        # way — asking here is what turns that refusal into a recorded result instead of
        # an exception that skips every action queued behind this one.
        refusal = self._refuse_if_cover_is_short([leg], quantity, "covered_call")
        if refusal is not None:
            # The seam decided it and worded it; this only gives it the same NAME and the
            # same one-line warning as the other five, so a counter sees every decline.
            # ...and its NUMBERS, not only its sentence: required/held/pledged are the
            # operator's remedy, and re-deriving them from prose is worse than carrying them.
            return self._decline(COVERED_CALL_DECLINE_COVER_SHORT,
                                 str((refusal or {}).get("message") or "cover is short"),
                                 held=held,
                                 extra=(refusal or {}).get("data"))
        # THE STOCK COVER (2026-08-31, operator decision): both holding checks have now
        # passed -- this expert's own filled buys hold >= 100 shares/contract AND the
        # account-wide cover verdict is ok -- so the cover leg may be supplied to the
        # max-loss measurement and the option RM. Priced at CURRENT SPOT, not cost basis
        # (the ratified forward-looking-denominator choice; see _submit_option_order).
        # A path that has NOT verified the shares must never pass this argument: the
        # seam does not infer cover from the "covered_call" name.
        return self._submit_option_order([leg], quantity, limit_price, "covered_call",
                                         stock_cover_price=spot)

    def get_description(self) -> str:
        return f"Sell covered call on {self.instrument_name}"


class BuyProtectivePutAction(_OptionEntryAction):
    """Buy a protective put against a held equity long (one contract per 100 shares)."""

    OPTION_TYPE = OptionRight.PUT

    def _action_type_value(self) -> str:
        return ExpertActionType.BUY_PROTECTIVE_PUT.value

    def _build_and_submit(self) -> Dict[str, Any]:
        held = self._held_equity_shares()
        if held is None:
            # Same accessor, same refusal (OPT-L4). Over-buying protection is not the naked
            # risk the covered call carries, but it is still real money spent against a
            # position whose size nobody can state.
            return self._result(False,
                                f"Share count for {self.instrument_name} is UNMEASURABLE — an executed "
                                f"equity order carries no filled_qty, so how many shares need protecting "
                                f"cannot be measured. Repair the order's filled_qty; unknown is not zero.")
        quantity = self._contracts_coverable_by(held)
        if quantity < 1:
            return self._result(False,
                                f"Held equity below one contract lot for protective put on {self.instrument_name} "
                                f"(shares={held}, 100 required per contract) - size the equity BUY with "
                                f"lot_size=100 or pick a cheaper underlying")
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        contract = select_single(
            chain, method=self.strike_method, strike_param=self.strike_param, spot=spot,
            option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if contract is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid put contract for protective put on {self.instrument_name}"))
        if contract.ask is None or contract.ask <= 0:
            return self._result(False, f"No ask price for {contract.symbol}")
        limit_price = contract.ask                          # buy at ASK
        leg = OptionLeg(contract_symbol=contract.symbol, side=OrderDirection.BUY,
                        position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                        strike=contract.strike, expiry=contract.expiry, underlying=contract.underlying, quote=contract)
        # NO stock cover leg here, deliberately (checked with the covered-call fix,
        # 2026-08-31): the protective put also rides held stock, but a long put on its
        # own is already loss-bounded -- its max loss IS the debit, which is both what
        # the RM design charges a protective put against the budget (S8.1 lane 2) and
        # the denominator the opt_sl_ml stop should manage on the put itself. Folding
        # the stock in would inflate that denominator ~(spot - strike + debit)/debit-fold
        # and effectively disarm the stop on the hedge.
        return self._submit_option_order([leg], quantity, limit_price, "protective_put")

    def get_description(self) -> str:
        return f"Buy protective put on {self.instrument_name}"


class SellCashSecuredPutAction(_OptionEntryAction):
    """Sell a cash-secured put (short premium) and reserve strike*100 per contract.

    Income/entry strategy: collect the put premium (sold at BID); the account must
    reserve cash equal to the assignment cost (strike * 100) per contract so the
    position is fully secured. Assignment risk: if the underlying closes below the
    strike at expiry, the shares are put to the account at the strike.
    """

    OPTION_TYPE = OptionRight.PUT

    def _action_type_value(self) -> str:
        return ExpertActionType.SELL_CASH_SECURED_PUT.value

    def _build_and_submit(self) -> Dict[str, Any]:
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        contract = select_single(
            chain, method=self.strike_method, strike_param=self.strike_param, spot=spot,
            option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if contract is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid put contract for cash-secured put on {self.instrument_name}"))
        if contract.bid is None or contract.bid <= 0:
            return self._result(False, f"No bid price for {contract.symbol}")
        if contract.strike is None or contract.strike <= 0:
            return self._result(False, f"No strike for {contract.symbol}")
        # PREMIUM RICHNESS (OPT-C1): a positive bid is not a reason to tie up strike*100.
        refusal = self._refuse_if_arc_below_floor(
            "cash_secured_put", net_credit=contract.bid, expiry=contract.expiry,
            strike=contract.strike)
        if refusal is not None:
            return refusal
        # Sizing: budget by the cash that must be reserved (strike*100), not the premium.
        # Routed through the shared _size_by_reserve() (not inlined) so it also gets capped by
        # max_virtual_equity_per_instrument_percent, same as every other structure.
        per_contract_reserve = contract.strike * 100.0
        quantity = self._size_by_reserve(per_contract_reserve, self.sizing)
        if quantity < 1:
            return self._budget_refusal(
                f"Insufficient budget to size cash_secured_put for {self.instrument_name} "
                f"(strike={contract.strike})")
        reserve = self.account.option_reserve_required("cash_secured_put", quantity, strike=contract.strike)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"cash_secured_put on {self.instrument_name} NOT PLACED: {refused}")
        # ONE short put, `quantity` contracts, at contract.strike.
        quantity, refusal = self._downsize_to_delivery_capacity(
            "cash_secured_put", strike=contract.strike, quantity=quantity)
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required("cash_secured_put", quantity, strike=contract.strike)
        limit_price = contract.bid                          # sell at BID
        leg = OptionLeg(contract_symbol=contract.symbol, side=OrderDirection.SELL,
                        position_intent="sell_to_open", option_type=self.OPTION_TYPE,
                        strike=contract.strike, expiry=contract.expiry, underlying=contract.underlying, quote=contract)
        # THE ROLL'S SELECTION BOX rides the entry order row (design 2026-12-15 csp-roll §4),
        # the PMCC overlay spec's mechanism: a later ``roll_short_put_out`` /
        # ``roll_short_put_up`` re-selects under exactly this box. Read by nothing else.
        from ba2_common.core.option_lifecycle import ORDER_CSP_ROLL_SPEC_KEY
        return self._submit_option_order([leg], quantity, limit_price, "cash_secured_put",
                                         option_reserve=reserve,
                                         extra_entry_facts={ORDER_CSP_ROLL_SPEC_KEY: self._roll_spec()})

    def _roll_spec(self) -> Dict[str, Any]:
        """The selection box THIS entry picked its put from: every key of
        ``option_lifecycle.CSP_ROLL_SPEC_KEYS``, ``None``s included (an unset gate is a fact the
        roll must reproduce, and an absent key would read like an older build)."""
        return {
            "strike_method": self.strike_method,
            "strike_param": self.strike_param,
            "dte_min": self.dte_min,
            "dte_max": self.dte_max,
            "min_open_interest": self.min_open_interest,
            "max_spread_pct": self.max_spread_pct,
            "min_volume": self.min_volume,
        }

    def get_description(self) -> str:
        return f"Sell cash-secured put on {self.instrument_name}"


class OpenBearCallSpreadAction(_OptionEntryAction):
    """Open a bear call (credit) vertical spread: sell lower strike, buy higher strike.

    Short-premium defined-risk bearish structure. SHORT leg is the lower strike
    (sold at BID), LONG leg is the higher strike (bought at ASK as protection).
    net_credit = short.bid - long.ask (must be > 0). The limit price is NEGATIVE
    (Alpaca MLEG convention: negative = net credit). Max loss = (width - net_credit)
    is reserved as buying power. Assignment risk on the short leg if it goes ITM.
    """

    OPTION_TYPE = OptionRight.CALL

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_BEAR_CALL_SPREAD.value

    def _build_and_submit(self) -> Dict[str, Any]:
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        long_param, short_param = self._spread_params()
        pair = select_vertical_spread(
            chain, method=self.strike_method, long_param=long_param, short_param=short_param,
            spot=spot, option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if pair is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid bear call spread for {self.instrument_name}"))
        # For a CALL spread the selector returns (lo, hi) ordered by strike.
        # Bear CALL CREDIT spread: SHORT = lo (lower strike), LONG = hi (higher strike).
        lo_c, hi_c = pair
        short_c, long_c = lo_c, hi_c
        if short_c.bid is None or long_c.ask is None:
            return self._result(False, f"Missing quote for spread legs on {self.instrument_name}")
        net_credit = round(short_c.bid - long_c.ask, 4)     # sell short@bid, buy long@ask
        if net_credit <= 0:
            return self._result(False,
                                f"Non-positive net credit ({net_credit}) for {self.instrument_name} "
                                f"bear call spread")
        width = round(hi_c.strike - lo_c.strike, 4)
        if width <= 0:
            return self._result(False, f"Non-positive spread width ({width}) for {self.instrument_name}")
        per_spread_reserve = (width - net_credit) * 100.0   # max loss per spread
        if per_spread_reserve <= 0:
            return self._result(False,
                                f"Non-positive max-loss reserve for {self.instrument_name} bear call spread")
        # PREMIUM RICHNESS (OPT-C1). Placed here rather than at the net_credit check two lines
        # up because the collateral is (width - credit), so the width has to be known first.
        refusal = self._refuse_if_arc_below_floor(
            "bear_call_spread", net_credit=net_credit, expiry=short_c.expiry,
            spread_width=width)
        if refusal is not None:
            return refusal
        # Routed through the shared _size_by_reserve() (not inlined) so it also gets capped by
        # max_virtual_equity_per_instrument_percent, same as every other structure.
        quantity = self._size_by_reserve(per_spread_reserve, self.sizing)
        if quantity < 1:
            return self._budget_refusal(
                f"Insufficient budget to size bear_call_spread for {self.instrument_name} "
                f"(max_loss={per_spread_reserve})")
        reserve = self.account.option_reserve_required(
            "bear_call_spread", quantity, spread_width=width, net_credit=net_credit)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"bear_call_spread on {self.instrument_name} NOT PLACED: {refused}")
        short_leg = OptionLeg(contract_symbol=short_c.symbol, side=OrderDirection.SELL,
                              position_intent="sell_to_open", option_type=self.OPTION_TYPE,
                              strike=short_c.strike, expiry=short_c.expiry, underlying=short_c.underlying, quote=short_c)
        long_leg = OptionLeg(contract_symbol=long_c.symbol, side=OrderDirection.BUY,
                             position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                             strike=long_c.strike, expiry=long_c.expiry, underlying=long_c.underlying, quote=long_c)
        limit_price = -net_credit                           # NEGATIVE = net credit (Alpaca MLEG)
        return self._submit_option_order([short_leg, long_leg], quantity, limit_price,
                                         "bear_call_spread", option_reserve=reserve)

    def get_description(self) -> str:
        return f"Open bear call spread on {self.instrument_name}"


class OpenBullPutSpreadAction(_OptionEntryAction):
    """Open a bull put (credit) vertical spread: sell the HIGHER strike, buy the LOWER.

    The put mirror of ``OpenBearCallSpreadAction`` and the canonical defined-risk income
    structure — it was the sell arm's only missing directional expression (the searched
    credit residue was one neutral and one bearish structure). SHORT leg is the higher
    strike (sold at BID), LONG leg is the lower strike (bought at ASK as protection).
    net_credit = short.bid - long.ask (must be > 0). The limit price is NEGATIVE (Alpaca
    MLEG convention: negative = net credit). Max loss = (width - net_credit) is reserved
    as buying power. Bullish/neutral: it pays while the underlying stays ABOVE the short
    strike.

    ASSIGNMENT. The short leg is a PUT, so this structure can have shares put to it.
    ``_downsize_to_delivery_capacity`` charges it the spread width: the long wing of the
    same expiry nets the short strike down (see the comment at the gate below).
    """

    OPTION_TYPE = OptionRight.PUT

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_BULL_PUT_SPREAD.value

    def _build_and_submit(self) -> Dict[str, Any]:
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        long_param, short_param = self._spread_params()
        pair = select_vertical_spread(
            chain, method=self.strike_method, long_param=long_param, short_param=short_param,
            spot=spot, option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if pair is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid bull put spread for {self.instrument_name}"))
        # For a PUT chain the selector returns its DEBIT ordering: (higher, lower) =
        # (long, short) for a bear put spread. A bull put CREDIT spread is the mirror —
        # SHORT the higher strike, LONG the lower one.
        hi_c, lo_c = pair
        short_c, long_c = hi_c, lo_c
        if short_c.strike is None or long_c.strike is None:
            return self._result(False, f"Missing strike for spread legs on {self.instrument_name}")
        if short_c.strike <= long_c.strike:
            # Long ABOVE short is a bear put DEBIT spread: a different max loss, a
            # different (zero) reserve, and the opposite directional thesis. Opening it
            # under this label would reserve a max loss that does not apply and charge
            # assignment capacity against the wrong leg.
            return self._result(
                False,
                f"Inverted bull put spread for {self.instrument_name}: the short leg "
                f"({short_c.strike}) must be ABOVE the long leg ({long_c.strike}) — a long "
                f"above a short is a bear put DEBIT spread, not a put credit spread")
        if short_c.bid is None or long_c.ask is None:
            return self._result(False, f"Missing quote for spread legs on {self.instrument_name}")
        net_credit = round(short_c.bid - long_c.ask, 4)     # sell short@bid, buy long@ask
        if net_credit <= 0:
            return self._result(False,
                                f"Non-positive net credit ({net_credit}) for {self.instrument_name} "
                                f"bull put spread")
        width = round(short_c.strike - long_c.strike, 4)
        if width <= 0:
            return self._result(False, f"Non-positive spread width ({width}) for {self.instrument_name}")
        per_spread_reserve = (width - net_credit) * 100.0   # max loss per spread
        if per_spread_reserve <= 0:
            return self._result(False,
                                f"Non-positive max-loss reserve for {self.instrument_name} bull put spread")
        # PREMIUM RICHNESS (OPT-C1) — see the bear-call twin: collateral is (width - credit),
        # so this sits after the width rather than beside the net_credit check.
        refusal = self._refuse_if_arc_below_floor(
            "bull_put_spread", net_credit=net_credit, expiry=short_c.expiry,
            spread_width=width)
        if refusal is not None:
            return refusal
        # Routed through the shared _size_by_reserve() (not inlined) so it also gets capped by
        # max_virtual_equity_per_instrument_percent, same as every other structure.
        quantity = self._size_by_reserve(per_spread_reserve, self.sizing)
        if quantity < 1:
            return self._budget_refusal(
                f"Insufficient budget to size bull_put_spread for {self.instrument_name} "
                f"(max_loss={per_spread_reserve})")
        reserve = self.account.option_reserve_required(
            "bull_put_spread", quantity, spread_width=width, net_credit=net_credit)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"bull_put_spread on {self.instrument_name} NOT PLACED: {refused}")
        # The SHORT PUT leg (the HIGHER strike), `quantity` contracts, netted by the long
        # put wing down to the spread width (operator decision 2026-10-15, superseding the
        # full-strike charge): what a broker margins a put vertical at, and what the
        # backtest settles it at (``settle_defined_risk_combo_expiry``).
        quantity, refusal = self._downsize_to_delivery_capacity(
            "bull_put_spread", strike=short_c.strike, quantity=quantity,
            long_puts_per_unit=((long_c.strike, 1),))
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required(
            "bull_put_spread", quantity, spread_width=width, net_credit=net_credit)
        short_leg = OptionLeg(contract_symbol=short_c.symbol, side=OrderDirection.SELL,
                              position_intent="sell_to_open", option_type=self.OPTION_TYPE,
                              strike=short_c.strike, expiry=short_c.expiry, underlying=short_c.underlying, quote=short_c)
        long_leg = OptionLeg(contract_symbol=long_c.symbol, side=OrderDirection.BUY,
                             position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                             strike=long_c.strike, expiry=long_c.expiry, underlying=long_c.underlying, quote=long_c)
        limit_price = -net_credit                           # NEGATIVE = net credit (Alpaca MLEG)
        return self._submit_option_order([short_leg, long_leg], quantity, limit_price,
                                         "bull_put_spread", option_reserve=reserve)

    def get_description(self) -> str:
        return f"Open bull put spread on {self.instrument_name}"


class OpenStraddleAction(_OptionEntryAction):
    """Open a long straddle: BUY an ATM call AND an ATM put at the SAME strike.

    Long-volatility, debit structure that profits from a large move in EITHER
    direction (e.g. ahead of earnings). Both legs are bought to open at the strike
    nearest spot, which MUST be identical for the call and the put. net debit =
    call.ask + put.ask (positive); sized by the combined per-contract debit.

    IGNORES ``strike_method``, DELIBERATELY -- it is not one of the eight OPT-S2 builders left
    unfixed, it is a structure whose strike is not a parameter at all. A straddle IS the ATM
    pair: "the strike nearest spot" is the same contract whether you name it 0% OTM or ~0.50
    delta, and both legs are pinned to that one strike by definition. So the builder keeps
    ``method="percent_otm", strike_param=0`` (the ATM idiom the selector already has) and
    ``open_straddle`` stays OUT of ``types.get_strike_method_action_values()``: listing it
    would promise the rule editor and the GA a knob that can never move a strike, which is the
    OPT-S2 trap from the other side. Its SIBLING ``OpenStrangleAction`` DOES honour the method
    (2026-09-02) -- that is where the width lives.
    """

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_STRADDLE.value

    def _resolve(self):
        call_chain = self._chain(OptionRight.CALL)
        put_chain = self._chain(OptionRight.PUT)
        if not call_chain or not put_chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(call_chain, put_chain)
        spot = self._spot()
        # ATM: nearest-spot strike via percent_otm with strike_param=0 on the call chain.
        call_c = select_single(
            call_chain, method="percent_otm", strike_param=0, spot=spot,
            option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=None,
            policy=self.selection_policy, **liq)
        if call_c is None:
            return self._result(False, f"No liquid ATM call for straddle on {self.instrument_name}")
        # Force the put to the SAME strike + expiry as the chosen call leg.
        put_candidates = [c for c in put_chain
                          if c.strike == call_c.strike and c.expiry == call_c.expiry]
        put_c = select_single(
            put_candidates, method="percent_otm", strike_param=0, spot=spot,
            option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), target_price=None,
            policy=self.selection_policy, **liq)
        if put_c is None:
            return self._result(False,
                                f"No liquid ATM put at strike {call_c.strike} for straddle "
                                f"on {self.instrument_name}")
        if call_c.ask is None or put_c.ask is None:
            return self._result(False, f"Missing ask quote for straddle legs on {self.instrument_name}")
        net_debit = round(call_c.ask + put_c.ask, 4)        # buy both at ASK
        if net_debit <= 0:
            return self._result(False,
                                f"Non-positive net debit ({net_debit}) for {self.instrument_name} straddle")
        call_leg = OptionLeg(contract_symbol=call_c.symbol, side=OrderDirection.BUY,
                             position_intent="buy_to_open", option_type=OptionRight.CALL,
                             strike=call_c.strike, expiry=call_c.expiry, underlying=call_c.underlying, quote=call_c)
        put_leg = OptionLeg(contract_symbol=put_c.symbol, side=OrderDirection.BUY,
                            position_intent="buy_to_open", option_type=OptionRight.PUT,
                            strike=put_c.strike, expiry=put_c.expiry, underlying=put_c.underlying, quote=put_c)
        return ResolvedStructure(
            request=None, legs=[call_leg, put_leg],
            payoff_legs=[PayoffLeg(kind="call", side=OrderDirection.BUY,
                                   premium=call_c.ask, strike=call_c.strike),
                         PayoffLeg(kind="put", side=OrderDirection.BUY,
                                   premium=put_c.ask, strike=put_c.strike)],
            limit_price=net_debit, option_strategy="straddle",
            dte=self._dte_for(call_c.expiry), reserve_per_contract=0.0,
            cost_per_contract=net_debit * 100.0, sizing_basis="premium",
            budget_refusal_message=(
                f"Insufficient budget to size straddle for {self.instrument_name} "
                f"(net_debit={net_debit})"),
            reserve_kwargs={})

    def get_description(self) -> str:
        return f"Open long straddle on {self.instrument_name}"


class OpenStrangleAction(_OptionEntryAction):
    """Open a long strangle: BUY an OTM call AND an OTM put at DIFFERENT strikes.

    Cheaper long-volatility variant of the straddle: the call is bought above spot
    and the put below spot (both OTM by ``strike_param``). Both legs are bought to
    open. net debit = call.ask + put.ask (positive); sized by the combined
    per-contract debit. Needs a larger move than a straddle to pay off.

    HONOURS ``strike_method`` (2026-09-02). Both legs are selected with the SAME method and
    the SAME target, which is what makes a delta target a SYMMETRIC strangle: the selector
    compares ABSOLUTE delta (``option_selector._pick_by``), so one target picks a call above
    spot and a put below it at matching |delta|. Before this the builder hard-coded
    ``percent_otm`` at both sites (OPT-S2), which made design 2026-08-31 section 2's
    "strangle width delta 0.25-0.45" inexpressible -- a 0.25 handed to a percent selector
    targets 0.25% OTM, effectively at the money, i.e. a straddle wearing a strangle's name.
    ``percent_otm`` remains the default and the meaning of an unset method, so every existing
    O_STRG genome and every hand-written live rule decodes to the same strikes as before.
    """

    DEFAULT_OTM_PCT = 5.0   # OTM distance (percent) when strike_param is not configured
    # ... and the delta method's own default, because 5.0 read as a DELTA target is not "5%
    # OTM", it is "the contract whose |delta| is nearest 5" -- i.e. the deepest OTM strike on
    # the chain, every time. One default per method, never one shared number.
    DEFAULT_DELTA = 0.30

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_STRANGLE.value

    def _resolve(self):
        call_chain = self._chain(OptionRight.CALL)
        put_chain = self._chain(OptionRight.PUT)
        if not call_chain or not put_chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(call_chain, put_chain)
        spot = self._spot()
        method = str(self.strike_method or "percent_otm")
        default_param = self.DEFAULT_DELTA if method == "delta" else self.DEFAULT_OTM_PCT
        width = self.strike_param if self.strike_param is not None else default_param
        call_c, put_c, refusal = self._select_call_put_pair_one_expiry(
            call_chain, put_chain, param=width, spot=spot, liq=liq, label="strangle",
            method=method, role="long")
        if refusal is not None:
            return refusal
        if call_c.ask is None or put_c.ask is None:
            return self._result(False, f"Missing ask quote for strangle legs on {self.instrument_name}")
        net_debit = round(call_c.ask + put_c.ask, 4)        # buy both at ASK
        if net_debit <= 0:
            return self._result(False,
                                f"Non-positive net debit ({net_debit}) for {self.instrument_name} strangle")
        call_leg = OptionLeg(contract_symbol=call_c.symbol, side=OrderDirection.BUY,
                             position_intent="buy_to_open", option_type=OptionRight.CALL,
                             strike=call_c.strike, expiry=call_c.expiry, underlying=call_c.underlying, quote=call_c)
        put_leg = OptionLeg(contract_symbol=put_c.symbol, side=OrderDirection.BUY,
                            position_intent="buy_to_open", option_type=OptionRight.PUT,
                            strike=put_c.strike, expiry=put_c.expiry, underlying=put_c.underlying, quote=put_c)
        return ResolvedStructure(
            request=None, legs=[call_leg, put_leg],
            payoff_legs=[PayoffLeg(kind="call", side=OrderDirection.BUY,
                                   premium=call_c.ask, strike=call_c.strike),
                         PayoffLeg(kind="put", side=OrderDirection.BUY,
                                   premium=put_c.ask, strike=put_c.strike)],
            limit_price=net_debit, option_strategy="strangle",
            dte=self._dte_for(call_c.expiry), reserve_per_contract=0.0,
            cost_per_contract=net_debit * 100.0, sizing_basis="premium",
            budget_refusal_message=(
                f"Insufficient budget to size strangle for {self.instrument_name} "
                f"(net_debit={net_debit})"),
            reserve_kwargs={})

    def get_description(self) -> str:
        return f"Open long strangle on {self.instrument_name}"


class OpenShortStraddleAction(_OptionEntryAction):
    """Short straddle: SELL an ATM call AND an ATM put at the SAME strike (credit).

    Short-volatility: collect both premiums (sold at BID). Net premium is a CREDIT
    (limit price negative). Naked on both sides; reserve the TRUE Reg-T pair (the
    greater leg's naked margin + the other leg's premium — the same shared formula
    the maintenance model charges) and size off it."""

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_SHORT_STRADDLE.value

    def _build_and_submit(self) -> Dict[str, Any]:
        call_chain = self._chain(OptionRight.CALL)
        put_chain = self._chain(OptionRight.PUT)
        if not call_chain or not put_chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(call_chain, put_chain)
        spot = self._spot()
        call_c = select_single(
            call_chain, method="percent_otm", strike_param=0, spot=spot,
            option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), policy=self.selection_policy, **liq)
        if call_c is None:
            return self._result(False, f"No liquid ATM call for short straddle on {self.instrument_name}")
        put_candidates = [c for c in put_chain
                          if c.strike == call_c.strike and c.expiry == call_c.expiry]
        put_c = select_single(
            put_candidates, method="percent_otm", strike_param=0, spot=spot,
            option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), policy=self.selection_policy, **liq)
        if put_c is None:
            return self._result(False, f"No liquid ATM put for short straddle on {self.instrument_name}")
        if call_c.bid is None or put_c.bid is None:
            return self._result(False, f"Missing bid for short straddle legs on {self.instrument_name}")
        net_credit = round(call_c.bid + put_c.bid, 4)        # sell both at BID
        if net_credit <= 0:
            return self._result(False, f"Non-positive credit for {self.instrument_name} short straddle")
        # PREMIUM RICHNESS (OPT-C1). Reserve is the Reg-T naked bracket, so the collateral is
        # much smaller than the delivery bill and the ARC correspondingly larger — which is
        # why the floor for a naked structure is not the floor for a defined-risk one.
        refusal = self._refuse_if_arc_below_floor(
            "short_straddle", net_credit=net_credit, expiry=call_c.expiry,
            strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        if refusal is not None:
            return refusal
        # NAKED both sides: reserve the TRUE Reg-T pair — the greater leg's naked
        # margin + the OTHER leg's premium (operator decision 2026-08-31, replacing the
        # review-F10 per-leg sum) — through the same shared formula the backtest's
        # maintenance model charges the open position, so entry and maintenance move
        # together. Both legs share the strike; the leg premiums are the bids the legs
        # are sold at.
        per_contract_reserve = self.account.option_reserve_required(
            "short_straddle", 1, strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        quantity = self._size_by_reserve(per_contract_reserve, self.sizing)
        if quantity < 1:
            return self._budget_refusal(f"Insufficient budget to size short straddle for {self.instrument_name}")
        reserve = self.account.option_reserve_required(
            "short_straddle", quantity, strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"short straddle on {self.instrument_name} NOT PLACED: {refused}")
        # ONE short put leg (put_c), `quantity` contracts. The short CALL at the same
        # strike consumes no PUT-assignment capacity: assigned, it delivers shares and
        # pays cash IN.
        quantity, refusal = self._downsize_to_delivery_capacity(
            "short_straddle", strike=put_c.strike, quantity=quantity)
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required(
            "short_straddle", quantity, strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        call_leg = OptionLeg(contract_symbol=call_c.symbol, side=OrderDirection.SELL,
                             position_intent="sell_to_open", option_type=OptionRight.CALL,
                             strike=call_c.strike, expiry=call_c.expiry, underlying=call_c.underlying, quote=call_c)
        put_leg = OptionLeg(contract_symbol=put_c.symbol, side=OrderDirection.SELL,
                            position_intent="sell_to_open", option_type=OptionRight.PUT,
                            strike=put_c.strike, expiry=put_c.expiry, underlying=put_c.underlying, quote=put_c)
        return self._submit_option_order([call_leg, put_leg], quantity, -net_credit,
                                         "short_straddle", option_reserve=reserve)

    def get_description(self) -> str:
        return f"Open short straddle on {self.instrument_name}"


class OpenShortStrangleAction(_OptionEntryAction):
    """Short strangle: SELL an OTM call AND an OTM put at DIFFERENT strikes (credit).

    Both legs OTM by ``strike_param`` percent (default 10%), sold at BID. Net credit
    (limit negative). Naked both sides; reserve the TRUE Reg-T pair (the greater
    leg's naked margin + the other leg's premium — the same shared formula the
    maintenance model charges) and size off it."""

    DEFAULT_OTM_PCT = 10.0

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_SHORT_STRANGLE.value

    def _build_and_submit(self) -> Dict[str, Any]:
        call_chain = self._chain(OptionRight.CALL)
        put_chain = self._chain(OptionRight.PUT)
        if not call_chain or not put_chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(call_chain, put_chain)
        spot = self._spot()
        otm = self.strike_param if self.strike_param is not None else self.DEFAULT_OTM_PCT
        call_c = select_single(
            call_chain, method="percent_otm", strike_param=otm, spot=spot,
            option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), policy=self.selection_policy, **liq)
        put_c = select_single(
            put_chain, method="percent_otm", strike_param=otm, spot=spot,
            option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
            today=self._today(), policy=self.selection_policy, **liq)
        if call_c is None or put_c is None:
            return self._result(False, f"No liquid OTM legs for short strangle on {self.instrument_name}")
        # Pin both legs to the same expiry (use the call's expiry).
        if put_c.expiry != call_c.expiry:
            put_c = select_single(
                [c for c in put_chain if c.expiry == call_c.expiry],
                method="percent_otm", strike_param=otm, spot=spot,
                option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
                today=self._today(), policy=self.selection_policy, **liq)
            if put_c is None:
                return self._result(False, f"No same-expiry OTM put for short strangle on {self.instrument_name}")
        if call_c.bid is None or put_c.bid is None:
            return self._result(False, f"Missing bid for short strangle legs on {self.instrument_name}")
        net_credit = round(call_c.bid + put_c.bid, 4)
        if net_credit <= 0:
            return self._result(False, f"Non-positive credit for {self.instrument_name} short strangle")
        # PREMIUM RICHNESS (OPT-C1). Reserved on the Reg-T PAIR, matching the
        # option_reserve_required call below — collateral must be the same number twice.
        refusal = self._refuse_if_arc_below_floor(
            "short_strangle", net_credit=net_credit, expiry=put_c.expiry,
            strike=put_c.strike, call_strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        if refusal is not None:
            return refusal
        # NAKED both sides: reserve the TRUE Reg-T pair — the greater leg's naked
        # margin + the OTHER leg's premium (operator decision 2026-08-31, replacing the
        # review-F10 per-leg sum; before F10, put-leg-only sizing opened ~2x what
        # maintenance tolerated and was instantly force-unwound) — through the same
        # shared formula the backtest's maintenance model charges the open position.
        per_contract_reserve = self.account.option_reserve_required(
            "short_strangle", 1, strike=put_c.strike, call_strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        quantity = self._size_by_reserve(per_contract_reserve, self.sizing)
        if quantity < 1:
            return self._budget_refusal(f"Insufficient budget to size short strangle for {self.instrument_name}")
        reserve = self.account.option_reserve_required(
            "short_strangle", quantity, strike=put_c.strike, call_strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"short strangle on {self.instrument_name} NOT PLACED: {refused}")
        # ONE short put leg (put_c, the lower strike), `quantity` contracts. The short
        # OTM call is not put-assignment capacity.
        quantity, refusal = self._downsize_to_delivery_capacity(
            "short_strangle", strike=put_c.strike, quantity=quantity)
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required(
            "short_strangle", quantity, strike=put_c.strike, call_strike=call_c.strike, spot=spot,
            put_premium=put_c.bid, call_premium=call_c.bid)
        call_leg = OptionLeg(contract_symbol=call_c.symbol, side=OrderDirection.SELL,
                             position_intent="sell_to_open", option_type=OptionRight.CALL,
                             strike=call_c.strike, expiry=call_c.expiry, underlying=call_c.underlying, quote=call_c)
        put_leg = OptionLeg(contract_symbol=put_c.symbol, side=OrderDirection.SELL,
                            position_intent="sell_to_open", option_type=OptionRight.PUT,
                            strike=put_c.strike, expiry=put_c.expiry, underlying=put_c.underlying, quote=put_c)
        return self._submit_option_order([call_leg, put_leg], quantity, -net_credit,
                                         "short_strangle", option_reserve=reserve)

    def get_description(self) -> str:
        return f"Open short strangle on {self.instrument_name}"


class OpenIronCondorAction(_OptionEntryAction):
    """Iron condor (4 legs, credit, defined risk): SELL OTM put + BUY farther-OTM put
    + SELL OTM call + BUY farther-OTM call. Short legs at ``strike_param`` %OTM; wings
    ``wing_width_pct`` farther OTM. Credit = short bids - long asks (limit negative).
    Max loss = (wing width - credit); reserved per contract."""

    DEFAULT_OTM_PCT = 10.0
    DEFAULT_WING_PCT = 5.0

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_IRON_CONDOR.value

    def _build_and_submit(self) -> Dict[str, Any]:
        call_chain = self._chain(OptionRight.CALL)
        put_chain = self._chain(OptionRight.PUT)
        if not call_chain or not put_chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(call_chain, put_chain)
        spot = self._spot()
        otm = self.strike_param if self.strike_param is not None else self.DEFAULT_OTM_PCT
        wing = self.wing_width_pct if self.wing_width_pct is not None else self.DEFAULT_WING_PCT
        sc, sp, refusal = self._select_call_put_pair_one_expiry(
            call_chain, put_chain, param=otm, spot=spot, liq=liq, label="iron condor")
        if refusal is not None:
            return refusal
        # Wings farther OTM, same expiry as the matching short leg.
        lc = select_wing(call_chain, center_strike=sc.strike, width_pct=wing,
                         option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
                         today=self._today(), expiry=sc.expiry,
                         **liq)
        lp = select_wing(put_chain, center_strike=sp.strike, width_pct=wing,
                         option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
                         today=self._today(), expiry=sp.expiry,
                         **liq)
        if lc is None or lp is None or lc.strike <= sc.strike or lp.strike >= sp.strike:
            return self._result(False, f"No valid wings for iron condor on {self.instrument_name}")
        if None in (sc.bid, sp.bid, lc.ask, lp.ask):
            return self._result(False, f"Missing quotes for iron condor on {self.instrument_name}")
        net_credit = round(sc.bid + sp.bid - lc.ask - lp.ask, 4)
        if net_credit <= 0:
            return self._result(False, f"Non-positive credit for {self.instrument_name} iron condor")
        width = max(lc.strike - sc.strike, sp.strike - lp.strike)
        # PREMIUM RICHNESS (OPT-C1). After the width, for the same reason as the verticals:
        # a condor's collateral is (wing width - credit).
        refusal = self._refuse_if_arc_below_floor(
            "iron_condor", net_credit=net_credit, expiry=sc.expiry, spread_width=width)
        if refusal is not None:
            return refusal
        max_loss = max(0.0, width - net_credit)
        per_contract_reserve = max_loss * 100.0
        quantity = self._size_by_reserve(per_contract_reserve, self.sizing) if per_contract_reserve > 0 else 0
        if quantity < 1:
            return self._budget_refusal(f"Insufficient budget to size iron condor for {self.instrument_name}")
        reserve = self.account.option_reserve_required(
            "iron_condor", quantity, spread_width=width, net_credit=net_credit)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"iron condor on {self.instrument_name} NOT PLACED: {refused}")
        # The SHORT PUT leg (sp), `quantity` contracts, netted by the long put WING (lp)
        # down to the put-side width (operator decision 2026-10-15). Charging the full
        # short strike capped a $20k account at about one condor and bounded the whole
        # structure's search to ~2%/yr; the backtest settles a condor at its net payoff
        # and never delivers shares, so the full strike guarded an event it cannot model.
        quantity, refusal = self._downsize_to_delivery_capacity(
            "iron_condor", strike=sp.strike, quantity=quantity,
            long_puts_per_unit=((lp.strike, 1),))
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required(
            "iron_condor", quantity, spread_width=width, net_credit=net_credit)
        legs = [
            OptionLeg(contract_symbol=sp.symbol, side=OrderDirection.SELL, position_intent="sell_to_open",
                      option_type=OptionRight.PUT, strike=sp.strike, expiry=sp.expiry, underlying=sp.underlying, quote=sp),
            OptionLeg(contract_symbol=lp.symbol, side=OrderDirection.BUY, position_intent="buy_to_open",
                      option_type=OptionRight.PUT, strike=lp.strike, expiry=lp.expiry, underlying=lp.underlying, quote=lp),
            OptionLeg(contract_symbol=sc.symbol, side=OrderDirection.SELL, position_intent="sell_to_open",
                      option_type=OptionRight.CALL, strike=sc.strike, expiry=sc.expiry, underlying=sc.underlying, quote=sc),
            OptionLeg(contract_symbol=lc.symbol, side=OrderDirection.BUY, position_intent="buy_to_open",
                      option_type=OptionRight.CALL, strike=lc.strike, expiry=lc.expiry, underlying=lc.underlying, quote=lc),
        ]
        return self._submit_option_order(legs, quantity, -net_credit, "iron_condor",
                                         option_reserve=reserve)

    def get_description(self) -> str:
        return f"Open iron condor on {self.instrument_name}"


class OpenJadeLizardAction(_OptionEntryAction):
    """Jade lizard (3 legs, credit): SELL OTM put + SELL OTM call + BUY farther-OTM
    call (caps call-side risk). Short legs at ``strike_param`` %OTM; call wing
    ``wing_width_pct`` farther OTM. Put side remains naked (reserve strike*100).
    Credit = sp.bid + sc.bid - lc.ask (limit negative)."""

    DEFAULT_OTM_PCT = 10.0
    DEFAULT_WING_PCT = 5.0

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_JADE_LIZARD.value

    def _build_and_submit(self) -> Dict[str, Any]:
        call_chain = self._chain(OptionRight.CALL)
        put_chain = self._chain(OptionRight.PUT)
        if not call_chain or not put_chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(call_chain, put_chain)
        spot = self._spot()
        otm = self.strike_param if self.strike_param is not None else self.DEFAULT_OTM_PCT
        wing = self.wing_width_pct if self.wing_width_pct is not None else self.DEFAULT_WING_PCT
        sc, sp, refusal = self._select_call_put_pair_one_expiry(
            call_chain, put_chain, param=otm, spot=spot, liq=liq, label="jade lizard")
        if refusal is not None:
            return refusal
        lc = select_wing(call_chain, center_strike=sc.strike, width_pct=wing,
                         option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
                         today=self._today(), expiry=sc.expiry,
                         **liq)
        if lc is None or lc.strike <= sc.strike:
            return self._result(False, f"No valid call wing for jade lizard on {self.instrument_name}")
        if None in (sc.bid, sp.bid, lc.ask):
            return self._result(False, f"Missing quotes for jade lizard on {self.instrument_name}")
        net_credit = round(sc.bid + sp.bid - lc.ask, 4)
        if net_credit <= 0:
            return self._result(False, f"Non-positive credit for {self.instrument_name} jade lizard")
        # Put side is naked, but Alpaca's real MLEG margin engine does NOT grant this 3-leg
        # combo the standard Reg-T naked-margin discount (empirically confirmed exact against a
        # real order: reported cost_basis matched put_strike*100 + call_wing_width*100 -
        # net_credit*100 to the dollar, ~10x the naked_margin_per_contract Reg-T approximation
        # this used to size off — see option_reserve_required's "jade_lizard" branch). Size and
        # reserve off the SAME conservative formula so quantity and the persisted reserve agree
        # with what the broker will actually charge.
        call_wing_width = lc.strike - sc.strike
        # PREMIUM RICHNESS (OPT-C1). Same inputs the reserve is priced from immediately
        # below, so the gate and the sizing agree on the collateral by construction.
        refusal = self._refuse_if_arc_below_floor(
            "jade_lizard", net_credit=net_credit, expiry=sp.expiry,
            strike=sp.strike, spread_width=call_wing_width)
        if refusal is not None:
            return refusal
        per_contract_reserve = self.account.option_reserve_required(
            "jade_lizard", 1, strike=sp.strike, spread_width=call_wing_width, net_credit=net_credit)
        quantity = self._size_by_reserve(per_contract_reserve, self.sizing)
        if quantity < 1:
            return self._budget_refusal(f"Insufficient budget to size jade lizard for {self.instrument_name}")
        reserve = self.account.option_reserve_required(
            "jade_lizard", quantity, strike=sp.strike, spread_width=call_wing_width, net_credit=net_credit)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"jade lizard on {self.instrument_name} NOT PLACED: {refused}")
        # The NAKED short put leg (sp), `quantity` contracts. The other two legs are the
        # call credit spread, which owes shares rather than cash.
        quantity, refusal = self._downsize_to_delivery_capacity(
            "jade_lizard", strike=sp.strike, quantity=quantity)
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required(
            "jade_lizard", quantity, strike=sp.strike, spread_width=call_wing_width, net_credit=net_credit)
        legs = [
            OptionLeg(contract_symbol=sp.symbol, side=OrderDirection.SELL, position_intent="sell_to_open",
                      option_type=OptionRight.PUT, strike=sp.strike, expiry=sp.expiry, underlying=sp.underlying, quote=sp),
            OptionLeg(contract_symbol=sc.symbol, side=OrderDirection.SELL, position_intent="sell_to_open",
                      option_type=OptionRight.CALL, strike=sc.strike, expiry=sc.expiry, underlying=sc.underlying, quote=sc),
            OptionLeg(contract_symbol=lc.symbol, side=OrderDirection.BUY, position_intent="buy_to_open",
                      option_type=OptionRight.CALL, strike=lc.strike, expiry=lc.expiry, underlying=lc.underlying, quote=lc),
        ]
        return self._submit_option_order(legs, quantity, -net_credit, "jade_lizard",
                                         option_reserve=reserve)

    def get_description(self) -> str:
        return f"Open jade lizard on {self.instrument_name}"


class OpenCallButterflyAction(_OptionEntryAction):
    """Long call butterfly (debit, 1-2-1): BUY 1 lower call + SELL 2 body calls +
    BUY 1 upper call. Body at ``strike_param`` %OTM (~ATM at 0); wings
    ``wing_width_pct`` below/above the body. Net debit = lower.ask + upper.ask
    - 2*body.bid (limit positive). Size off the debit."""

    DEFAULT_BODY_PCT = 0.0
    DEFAULT_WING_PCT = 10.0

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_CALL_BUTTERFLY.value

    def _resolve(self):
        chain = self._chain(OptionRight.CALL)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        body_otm = self.strike_param if self.strike_param is not None else self.DEFAULT_BODY_PCT
        wing = self.wing_width_pct if self.wing_width_pct is not None else self.DEFAULT_WING_PCT
        body = select_single(chain, method="percent_otm", strike_param=body_otm, spot=spot,
                             option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
                             today=self._today(), policy=self.selection_policy, **liq)
        if body is None:
            return self._result(False, f"No liquid body call for butterfly on {self.instrument_name}")
        upper = select_wing(chain, center_strike=body.strike, width_pct=wing,
                            option_type=OptionRight.CALL, dte_min=self.dte_min, dte_max=self.dte_max,
                            today=self._today(), expiry=body.expiry,
                            **liq)
        # Lower wing: a call BELOW the body. Reuse select_wing with a PUT-style downward
        # target by searching for strike nearest body*(1 - wing%).
        lower_target = body.strike * (1 - wing / 100.0)
        lower_cands = [c for c in chain
                       if c.expiry == body.expiry and c.strike < body.strike
                       and passes_liquidity(c, liq["min_open_interest"],
                                            liq["max_spread_pct"], liq["min_volume"])]
        # option_selector._tie's key, MINUS its expiry term: the candidates above are already
        # pinned to body.expiry (a butterfly with legs in two expiries is a calendar), so an
        # expiry component could never order anything. It was there anyway, reading like a
        # rule that was being enforced — reversing it changed no test in the package suite.
        # Nearest strike wins, then the lower strike, which is all that is left to decide.
        lower = (min(lower_cands, key=lambda c: (abs(c.strike - lower_target), c.strike))
                 if lower_cands else None)
        if upper is None or lower is None or upper.strike <= body.strike or lower.strike >= body.strike:
            return self._result(False, f"No valid wings for butterfly on {self.instrument_name}")
        if None in (lower.ask, upper.ask, body.bid):
            return self._result(False, f"Missing quotes for butterfly on {self.instrument_name}")
        net_debit = round(lower.ask + upper.ask - 2 * body.bid, 4)
        if net_debit <= 0:
            return self._result(False, f"Non-positive debit for {self.instrument_name} butterfly")
        legs = [
            OptionLeg(contract_symbol=lower.symbol, side=OrderDirection.BUY, ratio_qty=1,
                      position_intent="buy_to_open", option_type=OptionRight.CALL,
                      strike=lower.strike, expiry=lower.expiry, underlying=lower.underlying, quote=lower),
            OptionLeg(contract_symbol=body.symbol, side=OrderDirection.SELL, ratio_qty=2,
                      position_intent="sell_to_open", option_type=OptionRight.CALL,
                      strike=body.strike, expiry=body.expiry, underlying=body.underlying, quote=body),
            OptionLeg(contract_symbol=upper.symbol, side=OrderDirection.BUY, ratio_qty=1,
                      position_intent="buy_to_open", option_type=OptionRight.CALL,
                      strike=upper.strike, expiry=upper.expiry, underlying=upper.underlying, quote=upper),
        ]
        return ResolvedStructure(
            request=None, legs=legs,
            payoff_legs=[PayoffLeg(kind="call", side=OrderDirection.BUY,
                                   premium=lower.ask, strike=lower.strike, ratio=1),
                         PayoffLeg(kind="call", side=OrderDirection.SELL,
                                   premium=body.bid, strike=body.strike, ratio=2),
                         PayoffLeg(kind="call", side=OrderDirection.BUY,
                                   premium=upper.ask, strike=upper.strike, ratio=1)],
            limit_price=net_debit, option_strategy="call_butterfly",
            dte=self._dte_for(body.expiry), reserve_per_contract=0.0,
            cost_per_contract=net_debit * 100.0, sizing_basis="premium",
            budget_refusal_message=(
                f"Insufficient budget to size butterfly for {self.instrument_name}"),
            reserve_kwargs={})

    def get_description(self) -> str:
        return f"Open call butterfly on {self.instrument_name}"


class OpenPutRatioSpreadAction(_OptionEntryAction):
    """Put front-ratio spread (1-2): BUY 1 put near ``strike_param`` %OTM + SELL 2
    puts ``wing_width_pct`` farther OTM. Typically a small credit/even with extra
    downside risk below the short strike. limit = long.ask - 2*short.bid (sign per
    result). The naked short put (1 net short) is reserved at short.strike*100."""

    DEFAULT_OTM_PCT = 5.0
    DEFAULT_WING_PCT = 5.0

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_PUT_RATIO_SPREAD.value

    def _build_and_submit(self) -> Dict[str, Any]:
        chain = self._chain(OptionRight.PUT)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        otm = self.strike_param if self.strike_param is not None else self.DEFAULT_OTM_PCT
        wing = self.wing_width_pct if self.wing_width_pct is not None else self.DEFAULT_WING_PCT
        long_p = select_single(chain, method="percent_otm", strike_param=otm, spot=spot,
                               option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
                               today=self._today(), policy=self.selection_policy, **liq)
        if long_p is None:
            return self._result(False, f"No liquid long put for ratio spread on {self.instrument_name}")
        # NOT policy-governed, unlike the long leg above: a wing is a width-derived strike,
        # not a box, so there is no band for the weights to rank inside. This is the site where
        # that exclusion is least comfortable -- the short put is the 2x leg -- and
        # ``option_selector.select_wing``'s docstring records both the reasoning and what it
        # would take to change it.
        short_p = select_wing(chain, center_strike=long_p.strike, width_pct=wing,
                              option_type=OptionRight.PUT, dte_min=self.dte_min, dte_max=self.dte_max,
                              today=self._today(), expiry=long_p.expiry,
                              **liq)
        if short_p is None or short_p.strike >= long_p.strike:
            return self._result(False, f"No valid short put wing for ratio spread on {self.instrument_name}")
        if long_p.ask is None or short_p.bid is None:
            return self._result(False, f"Missing quotes for ratio spread on {self.instrument_name}")
        net = round(long_p.ask - 2 * short_p.bid, 4)   # usually negative (credit)
        # Alpaca's real MLEG margin engine does NOT grant Reg-T naked-margin netting (nor any
        # credit for the long leg's partial protection) to this combo shape -- empirically
        # confirmed exact against a real order: it margins the WHOLE position as if it were a
        # plain naked short put at the SHORT strike (cash-secured-style full notional), netted
        # only by the total credit collected (see option_reserve_required's "put_ratio_spread"
        # branch). net_credit is expressed as a positive amount; net>=0 (a net debit, no credit
        # to net against) reserves the full short-strike notional with no discount.
        net_credit = max(0.0, -net)
        # PREMIUM RICHNESS (OPT-C1). This is the structure the gate matters most for: it is
        # "typically a small credit/even" against a full short-strike notional, so a
        # near-zero credit here is the pennies-in-front-of-a-steamroller shape by default.
        # A net DEBIT arrives as net_credit == 0.0, which is a MEASURED 0 %/yr and is refused
        # on its merits by any positive floor rather than for going missing.
        refusal = self._refuse_if_arc_below_floor(
            "put_ratio_spread", net_credit=net_credit, expiry=short_p.expiry,
            strike=short_p.strike)
        if refusal is not None:
            return refusal
        per_contract_reserve = self.account.option_reserve_required(
            "put_ratio_spread", 1, strike=short_p.strike, net_credit=net_credit)
        quantity = self._size_by_reserve(per_contract_reserve, self.sizing)
        if quantity < 1:
            return self._budget_refusal(f"Insufficient budget to size ratio spread for {self.instrument_name}")
        reserve = self.account.option_reserve_required(
            "put_ratio_spread", quantity, strike=short_p.strike, net_credit=net_credit)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"ratio spread on {self.instrument_name} NOT PLACED: {refused}")
        # TWO short puts per structure (`ratio_qty=2` on the short leg below). The single
        # long put at the HIGHER strike covers one of them in full (operator decision
        # 2026-10-15); the other is naked and owes its full short strike.
        quantity, refusal = self._downsize_to_delivery_capacity(
            "put_ratio_spread", strike=short_p.strike, quantity=quantity,
            contracts_per_unit=2, long_puts_per_unit=((long_p.strike, 1),))
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required(
            "put_ratio_spread", quantity, strike=short_p.strike, net_credit=net_credit)
        legs = [
            OptionLeg(contract_symbol=long_p.symbol, side=OrderDirection.BUY, ratio_qty=1,
                      position_intent="buy_to_open", option_type=OptionRight.PUT,
                      strike=long_p.strike, expiry=long_p.expiry, underlying=long_p.underlying, quote=long_p),
            OptionLeg(contract_symbol=short_p.symbol, side=OrderDirection.SELL, ratio_qty=2,
                      position_intent="sell_to_open", option_type=OptionRight.PUT,
                      strike=short_p.strike, expiry=short_p.expiry, underlying=short_p.underlying, quote=short_p),
        ]
        return self._submit_option_order(legs, quantity, net, "put_ratio_spread",
                                         option_reserve=reserve)

    def get_description(self) -> str:
        return f"Open put ratio spread on {self.instrument_name}"


class _BackspreadAction(_OptionEntryAction):
    """Ratio BACKSPREAD, 1x2: SELL 1 nearer-delta leg, BUY 2 further-OTM legs.

    One expiry, one right, a FIXED 1x2 ratio (``BACKSPREAD_SHORT_RATIO`` /
    ``BACKSPREAD_LONG_RATIO``). The convexity-financed family of design 2026-08-31 SS2:
    the short leg pays for most of the two longs, so the structure buys convexity with the
    bleed of long premium largely removed. ``O_PBS`` is additionally a crash hedge -- below
    the long strike the two puts outrun the one short.

    THE MIRROR OF ``OpenPutRatioSpreadAction``, and the two must not be confused. That one
    is a FRONTspread (BUY 1, SELL 2): net SHORT an option, reserved at the full short-strike
    notional because Alpaca margins it as a naked short put. This one is net LONG an option,
    covered by construction, and reserved at its defined max loss.

    RISK, MEASURED, NEVER ASSUMED. The payoff is a V with its trough at the LONG strike --
    at expiry there the short is fully ITM and the longs are worthless -- so the max loss is
    ``(width - net_credit) x 100`` per contract, where a net DEBIT is a negative credit and
    therefore ADDS. Both rights, one formula. Above the break-even the longs' 2x slope wins
    and the profit is UNBOUNDED on the call version; that is the point of the structure and
    it demotes nothing (``max_profit`` reporting UNBOUNDED is an inapplicable answer, and an
    inapplicable answer never counts against a candidate).

    The number is taken from ``_measured_max_loss_per_contract`` -- the payoff evaluator,
    the same MEASURED source the submit stamp uses -- and never from a formula written out
    here; ``option_reserve_required`` then re-derives it in closed form for the reserve, and
    ``test_backspread_builders`` pins the two against hand-derived dollars. A structure the
    evaluator cannot measure (UNBOUNDED, or a crossed quote it reads as an arbitrage) is
    REFUSED rather than submitted with the stamp missing.

    SIZING IS BY MAX LOSS, NOT BY PREMIUM -- and for this structure that is not a
    refinement (see ``_size_by_cost`` at the call site).

    NET CREDIT AND NET DEBIT ARE BOTH ADMISSIBLE. Which one a given pair of delta targets
    produces is a fact about the skew on the day, not a property of the strategy, so there
    is no sign refusal in either direction; the SIGN of the limit still has to be right,
    and it follows the house MLEG convention (negative = credit).

    PER ENTRY, NOT PER BAR. Everything here runs once, inside one entry action's
    ``execute()``: one chain fetch, one ``select_vertical_spread`` call, one payoff
    evaluation over 3 critical points. Nothing in this class is reachable from the per-bar
    loop, and an equity trial never constructs it.
    """

    #: Set by the two concrete subclasses; both are used by name in
    #: ``OptionsAccountInterface.RESERVING_STRATEGIES`` and priced by its defined-risk
    #: branch.
    OPTION_STRATEGY: str = ""

    def _legs_from_pair(self, pair) -> "Tuple[OptionContract, OptionContract]":
        """``(short_contract, long_contract)`` out of ``select_vertical_spread``'s pair.

        The selector returns its pair ordered for a DEBIT vertical -- ``(lo, hi)`` for
        calls, ``(hi, lo)`` for puts, i.e. (long, short) under THAT convention. A backspread
        sells the nearer leg and buys the further one, which is the opposite assignment on
        both rights, so the legs are re-derived from the STRIKES rather than from tuple
        position (the same thing ``OpenBearCallSpreadAction`` does for the same reason).
        """
        lo, hi = sorted(pair, key=lambda c: c.strike)
        if self.OPTION_TYPE == OptionRight.CALL:
            return lo, hi          # calls: sell the LOWER strike, buy the HIGHER
        return hi, lo              # puts: sell the HIGHER strike, buy the LOWER

    def _build_and_submit(self) -> Dict[str, Any]:
        chain = self._chain(self.OPTION_TYPE)
        if not chain:
            return self._result(False, f"Empty option chain for {self.instrument_name}")
        liq = self._liq(chain)
        spot = self._spot()
        long_param, short_param = self._spread_params()
        # ONE selector call for both legs, not two: ``select_vertical_spread`` is the idiom
        # for "two strikes, one expiry, each picked by the configured method", it pins both
        # legs to a single expiry by construction (a backspread whose legs expire on
        # different days is a different structure), and it routes BOTH picks through the
        # SelectionPolicy. ``select_wing`` -- the ratio FRONTspread's idiom -- would place
        # the second leg a fixed % away from the first, which cannot express a delta target
        # at all, and delta is what design SS2 searches on both legs of this structure.
        pair = select_vertical_spread(
            chain, method=self.strike_method, long_param=long_param,
            short_param=short_param, spot=spot, option_type=self.OPTION_TYPE,
            dte_min=self.dte_min, dte_max=self.dte_max, today=self._today(),
            target_price=self._consensus_target(), policy=self.selection_policy, **liq)
        if pair is None:
            return self._result(False, self._pick_refusal_message(
                chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=(f"No liquid {self.OPTION_STRATEGY} for "
                                 f"{self.instrument_name}")))
        short_c, long_c = self._legs_from_pair(pair)
        if short_c.bid is None or long_c.ask is None:
            return self._result(
                False, f"Missing quote for {self.OPTION_STRATEGY} legs on "
                       f"{self.instrument_name}")
        width = round(abs(long_c.strike - short_c.strike), 4)
        if width <= 0:
            return self._result(
                False, f"Non-positive strike width ({width}) for {self.OPTION_STRATEGY} "
                       f"on {self.instrument_name}")
        # SIGNED NET, the house MLEG convention: positive = net debit, negative = net
        # credit. Sell the short leg at its BID, buy each long at its ASK -- the same touch
        # every other builder quotes at. A backspread prices to either sign and BOTH are
        # admitted; what must never happen is the sign being wrong, because
        # ``_submit_option_order`` hands this straight to the broker as the MLEG limit.
        net = round(BACKSPREAD_LONG_RATIO * long_c.ask
                    - BACKSPREAD_SHORT_RATIO * short_c.bid, 4)
        legs = [
            OptionLeg(contract_symbol=short_c.symbol, side=OrderDirection.SELL,
                      ratio_qty=BACKSPREAD_SHORT_RATIO, position_intent="sell_to_open",
                      option_type=self.OPTION_TYPE, strike=short_c.strike,
                      expiry=short_c.expiry, underlying=short_c.underlying, quote=short_c),
            OptionLeg(contract_symbol=long_c.symbol, side=OrderDirection.BUY,
                      ratio_qty=BACKSPREAD_LONG_RATIO, position_intent="buy_to_open",
                      option_type=self.OPTION_TYPE, strike=long_c.strike,
                      expiry=long_c.expiry, underlying=long_c.underlying, quote=long_c),
        ]
        # THE RATIO INVARIANT, checked on the legs that would actually be sent.
        shape = _backspread_shape_refusal(legs, option_type=self.OPTION_TYPE)
        if shape is not None:
            logger.error(f"{self._action_type_value()} for {self.instrument_name}: "
                         f"{shape}")
            return self._result(False, f"{shape} on {self.instrument_name}")
        # THE RISK NUMBER, from the payoff evaluator over these same legs and this same
        # net. Not a formula written out here: sizing, the reserve and the stamp are one
        # MEASUREMENT (the payoff evaluator) rather than three formulas that happen to
        # agree -- but they are not always the same NUMBER. This one is measured from the
        # UNCONCEDED net, because `_submit_option_order` applies `entry_cross` after
        # sizing; with the gene set, the stamp it writes is measured from the conceded
        # limit and is the larger, more conservative of the two, by at most one modelled
        # half-spread per leg. Zero difference at the 0.0 default and on every live
        # account. See the note beside the stamp.
        max_loss_per_contract = _measured_max_loss_per_contract(legs, net)
        if max_loss_per_contract is None or max_loss_per_contract <= 0:
            return self._result(
                False, f"Max loss for {self.OPTION_STRATEGY} on {self.instrument_name} is "
                       f"not MEASURED (unbounded, or a quote the payoff evaluator reads "
                       f"as risk-free) -- refusing rather than sizing against an unknown")
        # SIZING BY MAX LOSS, AND HERE THAT IS LOAD-BEARING (the known premium-vs-max-loss
        # gap, closed for these two builders). Every premium-sized builder divides the
        # budget by what it PAYS; a backspread's net is near zero by design (the short
        # finances the longs) and can be a credit, so premium sizing would divide by ~0 --
        # unbounded contracts on a structure that genuinely risks (width - credit) x 100
        # each -- or by a negative. The max loss is the only quantity that is both positive
        # and meaningful for both signs, which is why ``_size_by_cost`` (dollars ONE
        # contract consumes) is called with it directly rather than through
        # ``_size``/``_size_by_reserve``.
        quantity = self._size_by_cost(max_loss_per_contract, self.sizing)
        if quantity < 1:
            return self._budget_refusal(
                f"Insufficient budget to size {self.OPTION_STRATEGY} for "
                f"{self.instrument_name} (max_loss={max_loss_per_contract})")
        # A net DEBIT is a NEGATIVE credit and the reserve branch subtracts it, so the
        # collateral is (width + debit) x 100 -- more than the width, which is correct: the
        # debit is money already spent that the worst case does not give back.
        net_credit = round(-net, 4)
        reserve = self.account.option_reserve_required(
            self.OPTION_STRATEGY, quantity, spread_width=width, net_credit=net_credit)
        refused = self._reserve_refusal(reserve)
        if refused is not None:
            return self._result(
                False, f"{self.OPTION_STRATEGY} on {self.instrument_name} NOT PLACED: {refused}")
        quantity, refusal = self._assignment_capacity(short_c, quantity, long_c)
        if refusal is not None:
            return refusal
        reserve = self.account.option_reserve_required(
            self.OPTION_STRATEGY, quantity, spread_width=width, net_credit=net_credit)
        return self._submit_option_order(legs, quantity, net, self.OPTION_STRATEGY,
                                         option_reserve=reserve)

    def _assignment_capacity(self, short_c, quantity, long_c):
        """The short-put delivery gate, for the right that has one. ``(quantity, refusal)``.

        Overridden by the PUT subclass. A CALL backspread's short leg is a CALL: assignment
        delivers shares and pays cash IN, so it consumes no delivery capacity -- charging it
        would refuse entries for an obligation that does not exist.
        """
        return quantity, None


class OpenCallBackspreadAction(_BackspreadAction):
    """``O_CBS`` -- call ratio backspread: SELL 1 nearer call, BUY 2 further-OTM calls.

    Long convexity to the UPSIDE, financed by the short. The worst case is a pin at the
    long strike; above the break-even the two longs outrun the one short and the profit is
    unbounded. ``upside_slope`` is +1 contract of calls, so the LOSS is bounded -- which is
    exactly what the inverted ratio would destroy.
    """

    OPTION_TYPE = OptionRight.CALL
    OPTION_STRATEGY = "call_backspread"

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_CALL_BACKSPREAD.value

    def get_description(self) -> str:
        return f"Open call backspread on {self.instrument_name}"


class OpenPutBackspreadAction(_BackspreadAction):
    """``O_PBS`` -- put ratio backspread: SELL 1 nearer put, BUY 2 further-OTM puts.

    The crash-hedge arm of the family (design 2026-08-31 SS2). No call leg at all, so
    ``upside_slope`` is 0 and the payoff is flat above the short strike; the worst case is
    the pin at the long strike, and below it the two longs outrun the one short all the way
    to an underlying of zero.
    """

    OPTION_TYPE = OptionRight.PUT
    OPTION_STRATEGY = "put_backspread"

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_PUT_BACKSPREAD.value

    def _assignment_capacity(self, short_c, quantity, long_c):
        """CHARGED, exactly like every other builder carrying a short put.

        One short put per unit (``BACKSPREAD_SHORT_RATIO``), netted by the lower-strike
        long puts of the same expiry down to the width (operator decision 2026-10-15, the
        same rule as the bull put spread's wing). The gate downsizes to what the cash can
        deliver on that net bill.
        """
        return self._downsize_to_delivery_capacity(
            self.OPTION_STRATEGY, strike=short_c.strike, quantity=quantity,
            contracts_per_unit=BACKSPREAD_SHORT_RATIO,
            long_puts_per_unit=((long_c.strike, BACKSPREAD_LONG_RATIO),))

    def get_description(self) -> str:
        return f"Open put backspread on {self.instrument_name}"


# DELIBERATELY DOWN HERE, not in the module header. ``tests/test_no_zero_coercion.py`` pins an
# allowlist entry to the EXACT line ``TradeActions.py:1548``, so an import added at the top of
# this file moves a line-numbered assertion in an unrelated suite. Both names are plain
# constants used from this point on, and neither module imports this one (``option_lifecycle``
# is the pure module and its import-leak gate forbids reaching back here), so there is no cycle.
from ba2_common.core.option_expiry import PMCC_STRATEGY, is_multi_expiry_strategy
from ba2_common.core.replay.option_action_record import (
    note_record, note_submit, record_option_action,
)
from ba2_common.core.option_lifecycle import (
    COVERED_CALL_STRATEGY, ORDER_PMCC_OVERLAY_KEY, PMCC_OVERLAY_SPEC_KEYS, PMCC_ROLL_STRATEGY,
    close_legs_are_fail_closed, restamped_max_loss, roll_legs_are_fail_closed,
)

#: Greppable marker on the PMCC admission refusal, so a structure the chain could not offer
#: is told apart in a log from a thin chain or an exhausted budget -- the same discipline as
#: ``BACKSPREAD_SHAPE_REFUSAL`` and ``option_economics.ARC_FLOOR_REFUSAL``.
PMCC_ADMISSION_REFUSAL = "not an admissible poor man's covered call"


class OpenPMCCAction(_OptionEntryAction):
    """``O_PMCC`` -- the poor man's covered call: a LEAPS call covered by a short call.

    TWO LEGS, TWO EXPIRIES, ONE STRUCTURE (design 2026-08-31 leaps-grid §3-§4). The long is a
    deep-ITM LEAPS call (DTE >= 365, delta 0.75-0.85) standing in for 100 shares; the short is
    a nearer-dated call (DTE 30-45, delta 0.15-0.30) at a HIGHER strike, sold against it. It
    is the first structure in this platform whose legs disagree about when they expire, which
    is why it is the sole declared member of
    ``option_expiry.MULTI_EXPIRY_OPTION_STRATEGIES``: the submit guard admits exactly two
    expiries for it, each leg's date is recorded on its own child row, and
    ``Transaction.expiry`` stays NULL because no single date is true of the whole position
    (plan Task 6-PRE).

    ADMISSION IS A REFUSAL, NOT A FILTER, and it has two clauses:

    * ``short.strike > long.strike``. A short at or below the LEAPS strike is a bear call
      spread wearing a diagonal's name: its worst case is no longer the debit paid, because
      the short can be assigned into a long that is itself further out of the money.
    * ``short.expiry < long.expiry``. It is the whole structure -- the long outliving the
      short is what makes the intrinsic floor below a real bound, and a "diagonal" whose
      short outlives its long is a naked call with a decoration.

    Both are stated as verdicts (a failed ``TradeActionResult``) rather than as selector
    filters, so a chain that cannot offer the structure today is RECORDED as such instead of
    silently producing a different structure.

    RISK: THE INTRINSIC FLOOR, AND IT IS ALREADY WHAT THE SHARED STAMP MEASURES.
    ``_measured_max_loss_per_contract`` builds the payoff legs and asks
    ``option_payoff.max_loss``; for BUY call K1 / SELL call K2 > K1 at net debit ``d`` the
    upside slope is zero (so not UNBOUNDED), the critical points are ``{0, K1, K2}`` and the
    worst is ``-d x 100`` at an underlying of zero. That is exactly design §3's "max loss =
    LEAPS debit - net credits" -- MEASURED, per contract, from the same evaluator every other
    structure uses, and never a formula written out here.

    THE EVALUATOR PRICES BOTH LEGS AT ONE EXPIRY. That is not an oversight: at the SHORT's
    expiry the long is worth AT LEAST its intrinsic, so treating it as worth exactly its
    intrinsic is the conservative bound the design chose ("errs against the strategy"). The
    number is the risk basis, the deployment-cap charge and ``opt_sl_ml``'s denominator, and
    it is RESTAMPED downward as each roll banks another credit (``RollPMCCShortAction``).

    COVERED, NEVER NAKED -- AND NO ``stock_cover_price``. ``structure_metrics`` pairs the
    short call with a long of the SAME right from the order's own legs, so a PMCC reports
    ``is_defined_risk=True`` and its max loss is charged to the deployment cap rather than to
    the naked sub-cap (``option_book._is_undefined_risk``). This is what "extends the
    covered-call stock-leg fix, cover kind = long option" means: the same seam and the same
    covered-vs-naked question, answered FROM THE LEGS. The ``stock_cover_price`` argument
    exists for cover the legs cannot see, and passing it here would ADD the whole stock value
    to the measured loss (``1700 + 100 x C`` on a 17.00 debit) -- a worse number for a
    structure that holds no stock.

    NO RESERVE. A diagonal whose long outlives its short is margined as covered, so ``"pmcc"``
    is deliberately absent from ``OptionsAccountInterface.RESERVING_STRATEGIES`` and this
    builder posts no collateral: the debit already paid IS the risk.

    PER ENTRY, NOT PER BAR. Two chain fetches, two ``select_single`` calls and one payoff
    evaluation, all inside one entry action's ``execute()``. Nothing here is reachable from
    the per-bar loop and an equity trial never constructs it.
    """

    OPTION_TYPE = OptionRight.CALL
    OPTION_STRATEGY = PMCC_STRATEGY

    def __init__(self, *args, short_dte_min: Optional[int] = None,
                 short_dte_max: Optional[int] = None, **kwargs):
        """``short_dte_min``/``short_dte_max`` are the OVERLAY's own expiry window.

        A second window, not a second gene: ``dte_min``/``dte_max`` carry the LEAPS window
        (searched, 365-550) and design §2 states the overlay's as a fixed 30-45 band. They are
        real action params -- forwarded by ``rule_builders._OPTION_ACTION_PARAM_KEYS`` and
        ``TradeActionEvaluator._OPTION_ENTRY_PARAM_KEYS`` like every other selection knob --
        rather than class constants, so the same builder serves the calendar in phase 2.
        """
        super().__init__(*args, **kwargs)
        self.short_dte_min = short_dte_min
        self.short_dte_max = short_dte_max

    def _action_type_value(self) -> str:
        return ExpertActionType.OPEN_PMCC.value

    def _overlay_window(self, today: date) -> Tuple[date, date]:
        """The overlay's ``[expiry_min, expiry_max]`` fetch window, or a LOUD config error.

        The twin of ``_expiry_window`` for the SECOND window, and it refuses the same two
        unusable configurations for the same reason: an unset ceiling asks the provider for
        an inverted window and then reports the empty answer as a thin chain, and an inverted
        window can never contain an expiry. It additionally refuses a window that is not
        strictly NEARER than the LEAPS window, because that is the structure itself -- see the
        class docstring's second admission clause. Caught by ``execute()``'s
        ``OptionSelectionConfigError`` branch, which names the knob instead of saying "no
        liquid contract".
        """
        if self.short_dte_min is None or self.short_dte_max is None:
            raise OptionDteWindowError(
                f"PMCC overlay DTE window for {self.instrument_name} is unusable: "
                f"short_dte_min={self.short_dte_min}, short_dte_max={self.short_dte_max}. "
                f"Both are required -- the overlay is selected from its OWN expiry window, "
                f"not from the LEAPS window.")
        lo, hi = int(self.short_dte_min), int(self.short_dte_max)
        if lo > hi:
            raise OptionDteWindowError(
                f"PMCC overlay DTE window for {self.instrument_name} is inverted: "
                f"short_dte_min={lo} > short_dte_max={hi}; no expiry can fall in it.")
        if self.dte_min is not None and hi >= int(self.dte_min):
            raise OptionDteWindowError(
                f"PMCC overlay DTE window [{lo},{hi}] for {self.instrument_name} is not "
                f"strictly nearer than the LEAPS window [{self.dte_min},{self.dte_max}]: the "
                f"overlay could be selected at or beyond the long's own expiry, which is a "
                f"naked call, not a diagonal.")
        return today + timedelta(days=lo), today + timedelta(days=hi)

    def _build_and_submit(self) -> Dict[str, Any]:
        today = self._today()
        # Both windows are validated BEFORE either fetch, so a misconfigured overlay window
        # is never reported as an empty LEAPS chain.
        leaps_min, leaps_max = self._expiry_window(today)
        overlay_min, overlay_max = self._overlay_window(today)
        leaps_chain = self.account.get_option_chain(
            self.instrument_name, leaps_min, leaps_max, self.OPTION_TYPE)
        if not leaps_chain:
            return self._result(
                False, f"Empty LEAPS option chain for {self.instrument_name} in the "
                       f"[{self.dte_min},{self.dte_max}] DTE window")
        overlay_chain = self.account.get_option_chain(
            self.instrument_name, overlay_min, overlay_max, self.OPTION_TYPE)
        if not overlay_chain:
            return self._result(
                False, f"Empty overlay option chain for {self.instrument_name} in the "
                       f"[{self.short_dte_min},{self.short_dte_max}] DTE window")
        # EACH CHAIN CHECKED ON ITS OWN (the 2026-08-23 rule): they are two separate fetches,
        # so a source that answers one and not the other must not have one vouch for both.
        liq = self._liq(leaps_chain, overlay_chain)
        spot = self._spot()
        long_param, short_param = self._spread_params()
        leaps = select_single(
            leaps_chain, method=self.strike_method, strike_param=long_param, spot=spot,
            option_type=self.OPTION_TYPE, dte_min=self.dte_min, dte_max=self.dte_max,
            today=today, target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if leaps is None:
            return self._result(False, self._pick_refusal_message(
                leaps_chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=f"No liquid LEAPS call for pmcc on {self.instrument_name}"))
        overlay = select_single(
            overlay_chain, method=self.strike_method, strike_param=short_param, spot=spot,
            option_type=self.OPTION_TYPE, dte_min=self.short_dte_min,
            dte_max=self.short_dte_max, today=today, target_price=self._consensus_target(),
            policy=self.selection_policy, **liq)
        if overlay is None:
            return self._result(False, self._pick_refusal_message(
                overlay_chain, option_type=self.OPTION_TYPE, liq=liq,
                generic_message=(f"No liquid short-call overlay for pmcc on "
                                 f"{self.instrument_name}")))
        refusal = self._admission_refusal(leaps, overlay)
        if refusal is not None:
            return refusal
        if leaps.ask is None or leaps.ask <= 0:
            return self._result(False, f"No ask price for LEAPS leg {leaps.symbol}")
        if overlay.bid is None or overlay.bid <= 0:
            return self._result(False, f"No bid price for overlay leg {overlay.symbol}")
        # Buy the long at the ASK, sell the overlay at the BID -- the touch every other
        # builder quotes at. Positive = net DEBIT, the house MLEG convention.
        net_debit = round(leaps.ask - overlay.bid, 4)
        if net_debit <= 0:
            return self._result(
                False, f"Non-positive net debit ({net_debit}) for pmcc on "
                       f"{self.instrument_name}: the overlay pays for the LEAPS outright, "
                       f"which is not this structure")
        legs = [
            OptionLeg(contract_symbol=leaps.symbol, side=OrderDirection.BUY,
                      position_intent="buy_to_open", option_type=self.OPTION_TYPE,
                      strike=leaps.strike, expiry=leaps.expiry, underlying=leaps.underlying, quote=leaps),
            OptionLeg(contract_symbol=overlay.symbol, side=OrderDirection.SELL,
                      position_intent="sell_to_open", option_type=self.OPTION_TYPE,
                      strike=overlay.strike, expiry=overlay.expiry,
                      underlying=overlay.underlying, quote=overlay),
        ]
        # THE RISK NUMBER, from the payoff evaluator over these same legs and this same net --
        # the same MEASUREMENT the submit stamp will make, not a second formula. A structure
        # the evaluator cannot measure is REFUSED rather than submitted with the stamp
        # missing, because that stamp is the intrinsic floor the whole design rests on.
        max_loss_per_contract = _measured_max_loss_per_contract(legs, net_debit)
        if max_loss_per_contract is None or max_loss_per_contract <= 0:
            return self._result(
                False, f"Max loss for pmcc on {self.instrument_name} is not MEASURED "
                       f"(unbounded, or a quote the payoff evaluator reads as risk-free) -- "
                       f"refusing rather than sizing against an unknown")
        quantity = self._size_by_cost(net_debit * 100.0, self.sizing)
        if quantity < 1:
            return self._budget_refusal(
                f"Insufficient budget to size pmcc for {self.instrument_name} "
                f"(net_debit={net_debit})")
        return self._submit_option_order(
            legs, quantity, net_debit, self.OPTION_STRATEGY,
            extra_entry_facts={ORDER_PMCC_OVERLAY_KEY: self._overlay_spec()})

    def _admission_refusal(self, leaps, overlay) -> Optional[Dict[str, Any]]:
        """The two admission clauses, as a recorded verdict. ``None`` to proceed."""
        why = None
        if leaps.strike is None or overlay.strike is None:
            why = (f"a leg with no strike ({leaps.symbol} @ {leaps.strike}, "
                   f"{overlay.symbol} @ {overlay.strike})")
        elif overlay.strike <= leaps.strike:
            why = (f"short strike {overlay.strike:g} <= LEAPS strike {leaps.strike:g} -- "
                   f"that is a bear call spread, and its worst case is not the debit paid")
        elif leaps.expiry is None or overlay.expiry is None:
            why = (f"a leg with no expiry ({leaps.symbol} @ {leaps.expiry}, "
                   f"{overlay.symbol} @ {overlay.expiry})")
        elif overlay.expiry >= leaps.expiry:
            why = (f"short expiry {overlay.expiry} >= LEAPS expiry {leaps.expiry} -- the "
                   f"long must outlive the short or the intrinsic floor is not a bound")
        if why is None:
            return None
        logger.warning(f"{self._action_type_value()} for {self.instrument_name}: "
                       f"{PMCC_ADMISSION_REFUSAL} ({why})")
        return self._result(
            False,
            f"{PMCC_ADMISSION_REFUSAL} on {self.instrument_name}: {why}. Refusing the entry.",
            {"option_strategy": self.OPTION_STRATEGY,
             "long_strike": leaps.strike, "short_strike": overlay.strike,
             "long_expiry": leaps.expiry.isoformat() if leaps.expiry else None,
             "short_expiry": overlay.expiry.isoformat() if overlay.expiry else None})

    def _overlay_spec(self) -> Dict[str, Any]:
        """The selection box THIS entry picked its overlay from, for the roll to re-use.

        Every key of ``option_lifecycle.PMCC_OVERLAY_SPEC_KEYS``, always -- including the
        ``None``s, because "this gate was not configured" is a fact the roll must reproduce
        exactly and an absent key would be indistinguishable from a spec written by an older
        build. See ``ORDER_PMCC_OVERLAY_KEY`` for why the spec rides the row at all.
        """
        _, short_param = self._spread_params()
        return {
            "strike_method": self.strike_method,
            "strike_param": short_param,
            "dte_min": self.short_dte_min,
            "dte_max": self.short_dte_max,
            "min_open_interest": self.min_open_interest,
            "max_spread_pct": self.max_spread_pct,
            "min_volume": self.min_volume,
        }

    def get_description(self) -> str:
        return f"Open poor man's covered call on {self.instrument_name}"


#: Greppable marker on every ``roll_pmcc_short`` refusal, so a roll that did not happen is
#: told apart in a log from a roll that was never due.
PMCC_ROLL_REFUSAL = "pmcc overlay not rolled"


class RollPMCCShortAction(_OptionEntryAction):
    """``roll_pmcc_short`` -- buy back the expiring overlay, sell the next one, keep the LEAPS.

    Design 2026-08-31 leaps-grid §4's roll loop, as ONE multi-leg order on the SAME
    transaction: ``buy_to_close`` the held short, then ``sell_to_open`` the newly selected
    one. Not an entry (it opens no structure) and not a close (the position survives it).

    IT IS A RULE, NOT AN ENGINE HOOK, and that is the whole reason this class exists rather
    than a per-bar branch in the backtest engine. Both runtimes walk the same OPEN_POSITIONS
    ruleset through the same ``TradeActionEvaluator``, so one action serves live and backtest
    with no second implementation to drift; the roll's TRIGGERS land in ruleset params, which
    is where a searched knob is allowed to live; and an equity trial, whose ruleset carries no
    such rule, does exactly nothing extra. ``O_WHEEL`` already puts an option entry action in
    an exit ruleset for the same reasons.

    THE NEW OVERLAY IS SELECTED FROM THE ENTRY'S OWN BOX, read back off the entry order's
    ``data[ORDER_PMCC_OVERLAY_KEY]``. Not from this action's parameters, and the launcher
    gives it none: a second delta gene on the roll rule would let a search enter at 0.15 delta
    and roll to 0.30 -- two theses in one position -- and would double the overlay's gene
    budget at a population of 40. A position with no such stamp was not opened by
    ``open_pmcc``, and this REFUSES rather than guessing what its overlay should be.

    FAIL-CLOSED, and the failure it is closed against is specific: the engine must never hold
    the short without the long. Three guards, in order, each refusing rather than adjusting:

    * a roll ALREADY IN FLIGHT (any non-terminal, unexecuted option order on the transaction)
      -- otherwise the rule, which fires on every bar its trigger holds, would stack a second
      overlay behind the first while the first was still working;
    * the ticket's LEG ORDER (``roll_legs_are_fail_closed``) -- the buy-back is written first,
      so the ticket can never describe a moment at which the position owes two overlays;
    * the position the ticket would LEAVE BEHIND (``uncovered_short_calls``) -- measured, not
      argued.

    A roll that cannot be built at all is the SAFE failure and is deliberately allowed to
    happen: the long is simply left uncovered for a while, which costs theta. The unsafe
    failure is two shorts against one long, and no path here can produce it.

    THE RESTAMP. Each roll's net changes the intrinsic floor -- design §3's "max loss = LEAPS
    debit - net credits, restamped as credits accrue" -- so the entry order's
    ``max_loss_per_contract`` is rewritten through ``option_lifecycle.restamped_max_loss``.
    That row is ``loss_pct_of_max_loss``'s denominator; leaving it at the entry value would
    make the stop progressively too loose as credits came in.

    NO RISK-MANAGER ADMISSION. ``admit_option_entry`` prices a structure ABOUT TO BE ADDED to
    the sleeve and charges the deployment cap for it. A roll adds no structure: the same
    position continues, with a max loss that a credit roll LOWERS. Running the entry gate here
    would charge the sleeve twice for one position and could refuse the maintenance of a
    position the sleeve already holds -- which would leave the overlay to expire, i.e. refuse
    a risk-REDUCING action on risk grounds.
    """

    OPTION_TYPE = OptionRight.CALL

    def _action_type_value(self) -> str:
        return ExpertActionType.ROLL_PMCC_SHORT.value

    def get_description(self) -> str:
        return f"Roll the poor man's covered call overlay on {self.instrument_name}"

    # -- refusals ------------------------------------------------------------
    def _refuse(self, why: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        logger.warning(f"{self._action_type_value()} for {self.instrument_name}: "
                       f"{PMCC_ROLL_REFUSAL} — {why}")
        return self._result(False, f"{PMCC_ROLL_REFUSAL} on {self.instrument_name}: {why}",
                            data or {})

    # -- the position --------------------------------------------------------
    def _entry_order(self, transaction_id):
        """The transaction's ENTRY order: the one with no parent. The row the overlay spec and
        the max-loss stamp both live on, and the row a later roll must rewrite."""
        from ba2_common.core.trade_store import orders_where
        rows = [o for o in orders_where(transaction_id=transaction_id)
                if getattr(o, "parent_order_id", None) is None
                and getattr(o, "asset_class", None) == AssetClass.OPTION
                and not getattr(o, "contract_symbol", None)]
        # THE OLDEST, by id. After one roll the transaction has TWO parentless option orders
        # and ``orders_where`` promises no ordering, so taking whichever came back first would
        # hand a later roll the ROLL's parent -- which carries no overlay spec, so the roll
        # would refuse for a reason that is not true.
        return min(rows, key=lambda o: (o.id is None, o.id or 0)) if rows else None

    def _roll_in_flight(self, transaction_id) -> Optional[str]:
        """The contract symbol of an option order on this transaction that is neither executed
        nor terminal, i.e. still working at the broker. ``None`` when the book is settled."""
        from ba2_common.core.trade_store import orders_where
        executed = OrderStatus.get_executed_statuses()
        terminal = set(OrderStatus.get_terminal_statuses())
        for o in orders_where(transaction_id=transaction_id):
            if getattr(o, "asset_class", None) != AssetClass.OPTION:
                continue
            if o.status in executed or o.status in terminal:
                continue
            return o.contract_symbol or f"order {o.id}"
        return None

    def execute(self) -> "TradeActionResult":
        """Roll the overlay, and say which transaction the roll acted on
        (``closed_transaction_ids``) so the same pass never re-arms a TP/SL on it."""
        with record_option_action(self) as _rec:
            self._raised = False
            result = self._execute_roll()
            txn_id = getattr(self.existing_order, "transaction_id", None) if self.existing_order else None
            data = result.get("data") if isinstance(result, dict) else None
            if isinstance(data, dict):
                data.setdefault("closed_transaction_ids", [txn_id] if txn_id is not None else [])
                if self._raised:
                    data["close_uncertain"] = True
            _rec.result = result
            return result

    def _execute_roll(self) -> "TradeActionResult":
        self._last_spot = None          # see _OptionEntryAction.execute
        try:
            from ba2_common.core.OptionRiskManagement import build_structure
            from ba2_common.core.models import Transaction
            from ba2_common.core.option_lifecycle import (
                held_long_leg, held_short_leg, uncovered_short_calls,
            )
            from ba2_common.core.trade_store import get_or_none

            if not self._supports_options():
                return self._refuse("this account does not support options")
            order = self.existing_order
            txn_id = getattr(order, "transaction_id", None) if order is not None else None
            if txn_id is None:
                return self._refuse("there is no open position on this evaluation")
            txn = get_or_none(Transaction, txn_id)
            if txn is None or not is_multi_expiry_strategy(getattr(txn, "option_strategy", None)):
                return self._refuse(
                    f"transaction {txn_id} is not a declared two-expiry structure "
                    f"({getattr(txn, 'option_strategy', None)!r}) — only a structure whose "
                    f"legs may legitimately span two expiries has an overlay to roll")
            working = self._roll_in_flight(txn_id)
            if working is not None:
                return self._refuse(
                    f"an option order on this position is still working ({working}). Rolling "
                    f"again now would write a SECOND overlay behind the first")
            entry = self._entry_order(txn_id)
            spec = ((getattr(entry, "data", None) or {}).get(ORDER_PMCC_OVERLAY_KEY)
                    if entry is not None else None)
            if not isinstance(spec, dict):
                return self._refuse(
                    "the entry order carries no overlay spec — this position was not opened "
                    "by open_pmcc, and which contract its next overlay should be is not "
                    "something to guess at")
            structure = build_structure(txn)
            if structure is None:
                return self._refuse(f"transaction {txn_id} has no executed option leg on "
                                    f"record — its legs cannot be assembled")
            short = held_short_leg(structure)
            long_leg = held_long_leg(structure)
            if short is None:
                return self._refuse("this structure holds no short leg — there is no overlay "
                                    "to roll")
            if long_leg is None or long_leg.strike is None:
                return self._refuse(
                    "this structure holds no long leg with a readable strike — rolling an "
                    "overlay onto nothing would write a naked call")
            return self._roll(order, entry, txn, structure, short, long_leg, spec)
        except OptionSelectionConfigError as e:
            logger.error(f"{self._action_type_value()} for {self.instrument_name} is "
                         f"misconfigured: {e}")
            return self._result(False, str(e))
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            self._raised = True
            logger.error(f"Error executing {self._action_type_value()} for "
                         f"{self.instrument_name}: {e}", exc_info=True)
            return self._result(False, f"Error executing option action: {str(e)}")

    def _roll(self, order, entry, txn, structure, short, long_leg, spec) -> Dict[str, Any]:
        from ba2_common.core.option_lifecycle import LifecycleLeg, uncovered_short_calls

        today = self._today()
        dte_min, dte_max = spec.get("dte_min"), spec.get("dte_max")
        if dte_min is None or dte_max is None or int(dte_min) > int(dte_max):
            raise OptionDteWindowError(
                f"the recorded overlay DTE window for {self.instrument_name} is unusable "
                f"({dte_min!r}..{dte_max!r}); no expiry can fall in it")
        chain = self.account.get_option_chain(
            self.instrument_name, today + timedelta(days=int(dte_min)),
            today + timedelta(days=int(dte_max)), self.OPTION_TYPE)
        if not chain:
            return self._refuse(f"no option chain in the recorded overlay window "
                                f"[{dte_min},{dte_max}] DTE")
        # THE ENTRY'S OWN GATES, from the stamp: the next overlay is picked under the same
        # liquidity conditions the first one was, or the position quietly changes character.
        liq = {"min_open_interest": spec.get("min_open_interest"),
               "max_spread_pct": spec.get("max_spread_pct"),
               "min_volume": spec.get("min_volume")}
        check_liquidity_data_available(chain, underlying=self.instrument_name,
                                       source=type(self.account).__name__, **liq)
        picked = select_single(
            chain, method=spec.get("strike_method"), strike_param=spec.get("strike_param"),
            spot=self._spot(), option_type=self.OPTION_TYPE, dte_min=int(dte_min),
            dte_max=int(dte_max), today=today, target_price=None, policy=None, **liq)
        if picked is None:
            return self._refuse(
                f"no liquid replacement overlay in the recorded window [{dte_min},{dte_max}] "
                f"DTE. The long is left uncovered until one appears, which costs theta — "
                f"writing a worse contract to avoid that is how a thesis drifts")
        if picked.strike is None or picked.strike <= long_leg.strike:
            return self._refuse(
                f"the replacement overlay's strike ({picked.strike}) is not above the long "
                f"leg's ({long_leg.strike}) — that is a vertical, not a covered call")
        if picked.symbol == short.contract_symbol:
            return self._refuse(f"the replacement overlay is the SAME contract as the one "
                                f"being rolled ({picked.symbol}) — buying a contract back and "
                                f"selling it again is a round trip that pays the spread twice "
                                f"for nothing")
        if short.expiry is not None and picked.expiry is not None \
                and picked.expiry <= short.expiry:
            return self._refuse(
                f"the replacement overlay expires {picked.expiry}, no later than the one it "
                f"replaces ({short.expiry}) — a roll moves the overlay FORWARD")
        old_row = self._safe_quote(short.contract_symbol)
        buyback = getattr(old_row, "ask", None) if old_row is not None else None
        if buyback is None or picked.bid is None or picked.bid <= 0:
            return self._refuse(
                f"the roll cannot be priced (buy back {short.contract_symbol} at "
                f"{buyback!r}, sell {picked.symbol} at {picked.bid!r})")
        contracts = abs(float(short.net_qty))
        # NOT ``structure.quantity or 0.0``: an unreadable structure count is UNKNOWN, and a
        # zero here would size a roll of nothing rather than say so. Refuse, name it, stop.
        structures = structure.quantity
        if structures is None or abs(float(structures)) <= 0 or contracts <= 0:
            return self._refuse(
                f"the position's size is unreadable ({structures!r} structures, "
                f"{contracts!r} short contracts), so the roll cannot be sized")
        structures = abs(float(structures))
        ratio = max(1, int(round(contracts / structures)))
        legs = [
            OptionLeg(contract_symbol=short.contract_symbol, side=OrderDirection.BUY,
                      ratio_qty=ratio, position_intent="buy_to_close",
                      option_type=self.OPTION_TYPE, strike=short.strike,
                      expiry=short.expiry, underlying=structure.underlying),
            OptionLeg(contract_symbol=picked.symbol, side=OrderDirection.SELL,
                      ratio_qty=ratio, position_intent="sell_to_open",
                      option_type=self.OPTION_TYPE, strike=picked.strike,
                      expiry=picked.expiry, underlying=picked.underlying, quote=picked),
        ]
        unsafe = roll_legs_are_fail_closed(legs)
        if unsafe is not None:
            logger.error(f"{self._action_type_value()} for {self.instrument_name}: {unsafe}")
            return self._refuse(unsafe)
        # THE INVARIANT, measured on the position this ticket would leave behind: the old
        # overlay nets to zero, the new one takes its place, the long is untouched.
        after = [l for l in structure.held_legs if l.contract_symbol != short.contract_symbol]
        # expiry/underlying too: uncovered_short_calls requires a long to OUTLIVE the short it
        # covers, and a roll that picks a short expiring after the long LEAPS is precisely the
        # leg set that leaves a naked call. Both are in hand from `picked` (see the ticket leg
        # built above); omitting them made the invariant a quantity count that could not see it.
        after.append(LifecycleLeg(contract_symbol=picked.symbol, net_qty=-contracts,
                                  option_type=self.OPTION_TYPE,
                                  expiry=picked.expiry, underlying=picked.underlying))
        stranded = uncovered_short_calls(after)
        if stranded:
            return self._refuse(
                f"the roll would leave short call(s) {', '.join(stranded)} with no long call "
                f"cover", {"uncovered_short_contracts": list(stranded)})
        # SIGNED NET, the house MLEG convention: positive = debit. Buy the old back at its
        # ASK, sell the new at its BID -- both crossing touches, so the roll is never
        # flattered by a mid.
        net = round(ratio * (float(buyback) - float(picked.bid)), 4)
        # The concession THIS position's entry conceded, read off the same row the overlay
        # spec came from. A roll is scheduled maintenance, not a risk exit, so it pays what
        # the entry paid rather than crossing the whole modelled spread (the F7 rule for a
        # DISCRETIONARY close).
        self.entry_cross = (getattr(entry, "data", None) or {}).get("entry_cross")
        quoted = self._quote_with_concession(legs, net)
        # THE TRADE RECORD OF THE NEW SHORT (BT/live parity Part C2): the same shared builder
        # the entries use. The buy-back leg has no chain contract and is listed in
        # ``legs_without_quote``. ``max_loss`` is None: a roll ticket's own payoff is not the
        # position's risk (see the NO RESTAMP note below).
        record, refusal = self._entry_record_or_refusal(
            legs, quantity=int(structures), limit_price=quoted,
            option_strategy=PMCC_ROLL_STRATEGY, max_loss_per_contract=None)
        if refusal is not None:
            return self._refuse(f"REFUSED before the broker: {refusal}",
                                {"entry_record_refusal": refusal})
        if not self.submit_to_broker:
            return self._result(True, f"PMCC roll deferred for {self.instrument_name} "
                                      f"(manual review, not submitted)",
                                {"contract_symbols": [l.contract_symbol for l in legs],
                                 "limit_price": quoted, "status": "PENDING",
                                 "entry_record": record})
        note_submit("submit_option_order", legs=legs, quantity=int(structures),
                    order_type="limit", limit_price=quoted, option_strategy=PMCC_ROLL_STRATEGY,
                    expert_recommendation_id=None, transaction_id=txn.id)
        submitted = self.account.submit_option_order(
            legs=legs, quantity=int(structures), order_type="limit", limit_price=quoted,
            option_strategy=PMCC_ROLL_STRATEGY, transaction_id=txn.id)
        if submitted is None:
            return self._refuse(f"the broker refused the roll order "
                                f"({short.contract_symbol} -> {picked.symbol})")
        # THE ROLL IS ALSO A CLOSE (plan Part C3): the buy-back leg closes the old overlay, so
        # the ticket carries that leg's exit_record beside the new short's entry_record, from
        # the quote the buy-back was priced at (``old_row``) and this decision's own label.
        exit_rec = build_exit_record(
            self.account, OptionCloseReason.ROLL, legs=[legs[0]],
            quotes={short.contract_symbol: old_row}, underlying=structure.underlying,
            decision_label=today)
        facts = {"exit_record": exit_rec}
        note_record("exit_record", exit_rec)
        if record is not None:                      # None on a GA fitness trial
            facts["entry_record"] = record
            note_record("entry_record", record)
        stamp_order_data(getattr(submitted, "id", None), facts,
                         f"the {self.instrument_name} roll's trade records")
        # NO RESTAMP HERE (2026-09-02 review). The stamp follows the FILL, not the ticket:
        # ``ReadOnlyAccountInterface.refresh_transactions`` re-derives it from the executed
        # rows through ``OptionRiskManagement.max_loss_from_fills``, which is the one place
        # both runtimes observe a fill. Writing it from ``quoted`` here moved the risk
        # denominator by a credit that a rejected or day-expired ticket never collected --
        # and an unfilled DEBIT roll RAISED the floor, loosening ``opt_sl_ml`` on a position
        # that had paid nothing. The projected value is reported for the audit row under a
        # name that says it is a projection.
        return self._result(
            True, f"Rolled the pmcc overlay on {self.instrument_name}: "
                  f"{short.contract_symbol} -> {picked.symbol}",
            {"option_strategy": PMCC_ROLL_STRATEGY,
             "closed_contract": short.contract_symbol,
             "opened_contract": picked.symbol,
             "limit_price": quoted,
             "projected_max_loss_per_contract": restamped_max_loss(
                 (getattr(entry, "data", None) or {}).get("max_loss_per_contract"), quoted),
             "entry_record": record})

    def _safe_quote(self, contract_symbol: str):
        try:
            return self.account.get_option_quote(contract_symbol)
        except Exception as e:  # noqa: BLE001 — an unpriceable roll is a refusal, not a crash
            absorb_if_benign(e, InstanceNotFound)
            logger.debug(f"get_option_quote failed for {contract_symbol}: {e}")
            return None


class _RollShortPutAction(_OptionEntryAction):
    """Shared body of ``roll_short_put_out`` and ``roll_short_put_up`` (design
    docs/plans/2026-12-15-csp-roll-design.md).

    ONE multi-leg ticket on the CSP's own transaction: ``buy_to_close`` the held short put, then
    ``sell_to_open`` the replacement, re-selected from the box the ENTRY stamped
    (``ORDER_CSP_ROLL_SPEC_KEY``) against today's spot. A sibling of ``RollPMCCShortAction``,
    not a refactor of it: the PMCC roll's results are pinned and stay untouched, and the pieces
    both need (in-flight check, quote, exit/entry records, the fail-closed leg order) are shared
    functions or borrowed methods.

    THE OWNER'S INVARIANT: the roll is sent ONLY for a strict net credit, measured on the price
    actually sent (buy back at the ASK, sell at the BID, then the entry's own ``entry_cross``
    concession). ``roll_min_credit_pct`` (percent of the ORIGINAL entry credit) can only raise
    that bar -- see ``option_lifecycle.csp_roll_credit_refusal``.

    EVERY GUARD REFUSES, NONE ADJUSTS, and a refusal is the fall-through: the roll rules carry
    ``continue_processing`` and the evaluator skips a same-pass ``close_option`` on a
    transaction only when a roll SUCCEEDED (``data["rolled_transaction_ids"]``), so a refused
    roll leaves the position to the exits it had before.

    NO RE-ADMISSION. A roll adds no structure. The only new risk a roll can add is a HIGHER
    strike, and that INCREMENT alone is checked -- buying power always, the sleeve rails in
    ``classic_options`` mode (``OptionRiskManagement.admit_option_increment``) -- and reserved
    on the roll parent (``data["option_reserve"]``).
    """

    OPTION_TYPE = OptionRight.PUT
    #: ``option_lifecycle.CSP_ROLL_KIND_OUT`` / ``CSP_ROLL_KIND_UP``, set by the subclass.
    ROLL_KIND: str = ""

    _safe_quote = RollPMCCShortAction._safe_quote
    _roll_in_flight = RollPMCCShortAction._roll_in_flight

    #: Two quotes further apart than this are not one market (review 2026-12-15 M5).
    MAX_QUOTE_SKEW = timedelta(minutes=5)

    def __init__(self, *args, roll_min_credit_pct: Any = None, roll_max_count: Any = None,
                 rule_id: Any = None, rule_name: Any = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.roll_min_credit_pct = roll_min_credit_pct
        #: HARD CAP on executed rolls per position (review 2026-12-15 I6), MANDATORY: a rule
        #: without it refuses, so a hand-authored rule that forgets the ``option_roll_count``
        #: condition still cannot roll on every pass.
        self.roll_max_count = roll_max_count
        self.rule_id = rule_id
        self.rule_name = rule_name

    # -- refusals ------------------------------------------------------------
    def _refuse(self, why: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from ba2_common.core.option_lifecycle import CSP_ROLL_REFUSAL
        logger.warning(f"{self._action_type_value()} for {self.instrument_name}: "
                       f"{CSP_ROLL_REFUSAL} — {why}")
        return self._result(False, f"{CSP_ROLL_REFUSAL} on {self.instrument_name}: {why}",
                            data or {})

    def execute(self) -> "TradeActionResult":
        """Roll the put, and say which transaction it acted on (``closed_transaction_ids``, so
        Phase 2 never re-arms a TP/SL on it). A roll that was SENT also names it in
        ``rolled_transaction_ids``, which is what makes the evaluator skip a same-pass close."""
        with record_option_action(self) as _rec:
            self._raised = False
            self._sent_txn_id = None
            result = self._execute_roll()
            txn_id = getattr(self.existing_order, "transaction_id", None) if self.existing_order else None
            data = result.get("data") if isinstance(result, dict) else None
            if isinstance(data, dict):
                data.setdefault("closed_transaction_ids", [txn_id] if txn_id is not None else [])
                if self._raised:
                    data["close_uncertain"] = True
                # ONCE THE BROKER HAS THE TICKET THE POSITION IS ROLLED (review I2), whatever
                # happened after: the evaluator must skip the same-pass close on it.
                if self._sent_txn_id is not None:
                    data["rolled_transaction_ids"] = [self._sent_txn_id]
            _rec.result = result
            return result

    def _execute_roll(self) -> "TradeActionResult":
        self._last_spot = None          # see _OptionEntryAction.execute
        try:
            from ba2_common.core.OptionRiskManagement import (
                build_structure, executed_roll_orders, working_csp_roll_ticket,
            )
            from ba2_common.core.entry_order import entry_order_for_transaction
            from ba2_common.core.models import Transaction
            from ba2_common.core.option_lifecycle import (
                CASH_SECURED_PUT_STRATEGY, CSP_ROLL_SPEC_KEYS, CSP_ROLL_STRATEGY,
                ORDER_CSP_ROLL_LABEL_KEY, ORDER_CSP_ROLL_SPEC_KEY,
            )
            from ba2_common.core.trade_store import get_or_none

            if not self._supports_options():
                return self._refuse("this account does not support options")
            order = self.existing_order
            txn_id = getattr(order, "transaction_id", None) if order is not None else None
            if txn_id is None:
                return self._refuse("there is no open position on this evaluation")
            txn = get_or_none(Transaction, txn_id)
            if txn is None or getattr(txn, "option_strategy", None) != CASH_SECURED_PUT_STRATEGY:
                return self._refuse(
                    f"transaction {txn_id} is not a cash-secured put "
                    f"({getattr(txn, 'option_strategy', None)!r}) — only a short put is rolled "
                    f"by this action (a wheel's covered call is never rolled)")
            ticket = working_csp_roll_ticket(txn_id)
            if ticket is not None:
                # Reported so the evaluator also skips a same-pass close_option on this
                # position: the resting ticket's buy_to_close is already on the wire (C2).
                return self._refuse(
                    f"a roll ticket on this position is still working (order "
                    f"{getattr(ticket, 'id', None)}). Rolling or closing now would send a second "
                    f"buy for the same put", {"roll_pending_transaction_ids": [txn_id]})
            working = self._roll_in_flight(txn_id)
            if working is not None:
                return self._refuse(
                    f"an option order on this position is still working ({working}). Rolling "
                    f"again now would stack a second ticket behind the first")
            cap = self._max_count_or_refusal()
            if isinstance(cap, dict):
                return cap
            rolls = executed_roll_orders(txn_id, (CSP_ROLL_STRATEGY,))
            if len(rolls) >= cap:
                return self._refuse(f"the position has been rolled {len(rolls)} time(s); "
                                    f"roll_max_count is {cap}")
            today_label = self._today().isoformat()
            if any((getattr(o, "data", None) or {}).get(ORDER_CSP_ROLL_LABEL_KEY) == today_label
                   for o in rolls):
                return self._refuse(f"the position was already rolled today ({today_label}) — "
                                    f"one roll per position per day")
            entry = entry_order_for_transaction(txn_id)
            spec = ((getattr(entry, "data", None) or {}).get(ORDER_CSP_ROLL_SPEC_KEY)
                    if entry is not None else None)
            if not isinstance(spec, dict):
                return self._refuse(
                    "the entry order carries no selection box (csp_roll_spec) — the position "
                    "was opened before CSP rolls existed, or not by sell_cash_secured_put, and "
                    "the box it would be rolled under is not something to guess at")
            missing = [k for k in CSP_ROLL_SPEC_KEYS if k not in spec]
            unset = [k for k in ("strike_method", "strike_param", "dte_min", "dte_max")
                     if k in spec and spec[k] is None]
            if missing or unset:
                return self._refuse(
                    f"the entry's selection box (csp_roll_spec) lacks {missing + unset} — a box "
                    f"with a hole in it is not one to re-select a contract from")
            entry_credit = getattr(entry, "open_price", None)
            structure = build_structure(txn)
            if structure is None:
                return self._refuse(f"transaction {txn_id} has no executed option leg on "
                                    f"record — its legs cannot be assembled")
            held = structure.held_legs
            if len(held) != 1 or not held[0].is_short \
                    or held[0].option_type != OptionRight.PUT:
                logger.error(f"{self._action_type_value()} for {self.instrument_name}: "
                             f"transaction {txn_id} holds "
                             f"{[(l.contract_symbol, l.net_qty) for l in held]} — not rolled "
                             f"(a partly filled roll leaves old and new puts; close it instead)")
                return self._refuse(
                    f"the position is not ONE held short put "
                    f"({[(l.contract_symbol, l.net_qty) for l in held]}) — there is no single "
                    f"put to roll")
            short = held[0]
            contracts = abs(float(short.net_qty))
            if short.strike is None or short.expiry is None or contracts <= 0 \
                    or abs(contracts - round(contracts)) > 1e-9:
                return self._refuse(
                    f"the held put's strike/expiry/size is unreadable ({short.strike!r}, "
                    f"{short.expiry!r}, {short.net_qty!r} contracts), so the roll cannot be "
                    f"built or sized")
            return self._roll(txn, entry, entry_credit, structure, short, int(round(contracts)),
                              spec, today_label)
        except OptionSelectionConfigError as e:
            logger.error(f"{self._action_type_value()} for {self.instrument_name} is "
                         f"misconfigured: {e}")
            return self._result(False, str(e))
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            self._raised = True
            logger.error(f"Error executing {self._action_type_value()} for "
                         f"{self.instrument_name}: {e}", exc_info=True)
            return self._result(False, f"Error executing option action: {str(e)}")

    def _max_count_or_refusal(self):
        """``roll_max_count`` as an int >= 1, or the refusal dict (it is mandatory)."""
        raw = self.roll_max_count
        if raw is None:
            return self._refuse("roll_max_count is not configured — a roll rule needs a hard cap "
                                "on rolls per position")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return self._refuse(f"roll_max_count {raw!r} is not a number")
        if isinstance(raw, bool) or not value.is_integer() or value < 1:
            return self._refuse(f"roll_max_count {raw!r} must be a whole number >= 1")
        return int(value)

    # -- the kind-specific part ----------------------------------------------
    def _pick(self, short, spec, today):
        """``(picked contract, None)`` or ``(None, refusal dict)``. Subclass."""
        raise NotImplementedError

    def _select(self, chain, spec, today, dte_min: int, dte_max: int):
        liq = {"min_open_interest": spec["min_open_interest"],
               "max_spread_pct": spec["max_spread_pct"],
               "min_volume": spec["min_volume"]}
        check_liquidity_data_available(chain, underlying=self.instrument_name,
                                       source=type(self.account).__name__, **liq)
        return select_single(
            chain, method=spec["strike_method"], strike_param=spec["strike_param"],
            spot=self._spot(), option_type=self.OPTION_TYPE, dte_min=int(dte_min),
            dte_max=int(dte_max), today=today, target_price=None, policy=None, **liq)

    def _roll(self, txn, entry, entry_credit, structure, short, contracts: int,
              spec, today_label: str) -> Dict[str, Any]:
        from ba2_common.core.option_lifecycle import (
            CSP_ROLL_STRATEGY, csp_roll_credit_refusal, csp_roll_legs_refusal, csp_roll_limit,
        )

        today = self._today()
        picked, refusal = self._pick(short, spec, today)
        if refusal is not None:
            return refusal
        if picked.symbol == short.contract_symbol:
            return self._refuse(f"the replacement is the SAME contract as the held put "
                                f"({picked.symbol}) — a round trip that pays the spread twice")
        old_row = self._safe_quote(short.contract_symbol)
        buyback = getattr(old_row, "ask", None) if old_row is not None else None
        if buyback is None or picked.bid is None or picked.bid <= 0:
            return self._refuse(
                f"the roll cannot be priced (buy back {short.contract_symbol} at "
                f"{buyback!r}, sell {picked.symbol} at {picked.bid!r})")
        bad_quote = self._quote_refusal(short.contract_symbol, old_row, picked)
        if bad_quote is not None:
            return self._refuse(bad_quote)
        legs = [
            OptionLeg(contract_symbol=short.contract_symbol, side=OrderDirection.BUY,
                      ratio_qty=1, position_intent="buy_to_close",
                      option_type=self.OPTION_TYPE, strike=short.strike,
                      expiry=short.expiry, underlying=structure.underlying),
            OptionLeg(contract_symbol=picked.symbol, side=OrderDirection.SELL,
                      ratio_qty=1, position_intent="sell_to_open",
                      option_type=self.OPTION_TYPE, strike=picked.strike,
                      expiry=picked.expiry, underlying=picked.underlying, quote=picked),
        ]
        unsafe = csp_roll_legs_refusal(legs)
        if unsafe is not None:
            logger.error(f"{self._action_type_value()} for {self.instrument_name}: {unsafe}")
            return self._refuse(unsafe)
        # SIGNED NET, the house MLEG convention: positive = debit. Both crossing touches.
        net = round(float(buyback) - float(picked.bid), 4)
        # The concession THIS position's entry conceded (the PMCC roll's rule: scheduled
        # maintenance pays what the entry paid, it does not cross the whole spread).
        self.entry_cross = (getattr(entry, "data", None) or {}).get("entry_cross")
        # THE INVARIANT, on the price the broker will actually receive (review C1): after the
        # concession, rounded to the combo tick TOWARD THE FILL (``csp_roll_limit``), so neither
        # broker's own rounding can turn it into an even-money or debit order.
        quoted = csp_roll_limit(self._quote_with_concession(legs, net))
        bad_credit = csp_roll_credit_refusal(quoted, entry_credit, self.roll_min_credit_pct)
        if bad_credit is not None:
            return self._refuse(bad_credit, {"limit_price": quoted, "net_before_concession": net})
        # THE INCREMENT: a strike above the level ALREADY reserved commits more cash (M1: after
        # an out-roll DOWN the entry's reserve still stands). Only the increment is checked, by
        # the position's own multiplier (M2).
        if not structure.multiplier:
            return self._refuse("the position has no contract multiplier — the cash a strike "
                                "change commits is unmeasurable")
        multiplier = float(structure.multiplier)
        level = self._reserved_strike(txn.id, entry)
        if isinstance(level, dict):
            return level
        increment = None
        self._increment_candidate = None
        if picked.strike is not None and float(picked.strike) > level:
            increment = (float(picked.strike) - level) * multiplier * contracts
            refused = self._increment_refusal(increment, -float(quoted) * multiplier * contracts,
                                              contracts)
            if refused is not None:
                return refused
        record, refusal = self._entry_record_or_refusal(
            legs, quantity=contracts, limit_price=quoted,
            option_strategy=CSP_ROLL_STRATEGY, max_loss_per_contract=None)
        if refusal is not None:
            return self._refuse(f"REFUSED before the broker: {refusal}",
                                {"entry_record_refusal": refusal})
        if not self.submit_to_broker:
            return self._result(True, f"CSP roll ({self.ROLL_KIND}) deferred for "
                                      f"{self.instrument_name} (manual review, not submitted)",
                                {"contract_symbols": [l.contract_symbol for l in legs],
                                 "limit_price": quoted, "status": "PENDING",
                                 "entry_record": record})
        note_submit("submit_option_order", legs=legs, quantity=contracts,
                    order_type="limit", limit_price=quoted, option_strategy=CSP_ROLL_STRATEGY,
                    expert_recommendation_id=None, transaction_id=txn.id)
        submitted = self.account.submit_option_order(
            legs=legs, quantity=contracts, order_type="limit", limit_price=quoted,
            option_strategy=CSP_ROLL_STRATEGY, transaction_id=txn.id)
        if submitted is None:
            return self._refuse(f"the broker refused the roll order "
                                f"({short.contract_symbol} -> {picked.symbol})")
        # From here the ticket is AT THE BROKER: the position is rolled whatever happens next
        # (review I2). ``execute`` reports it from this attribute even if what follows raises.
        self._sent_txn_id = txn.id
        data = {"option_strategy": CSP_ROLL_STRATEGY,
                "roll_kind": self.ROLL_KIND,
                "closed_contract": short.contract_symbol,
                "opened_contract": picked.symbol,
                "limit_price": quoted,
                "reserve_increment": increment,
                "rolled_transaction_ids": [txn.id],
                "entry_record": record}
        try:
            self._after_submit(submitted, legs, short, old_row, structure, today, today_label,
                               record, increment)
        except Exception as e:  # noqa: BLE001 -- the ticket is live; bookkeeping cannot undo it
            logger.error(f"{self._action_type_value()} for {self.instrument_name}: the roll "
                         f"ticket {getattr(submitted, 'id', None)} WAS SENT, but recording it "
                         f"failed: {e}", exc_info=True)
            data["bookkeeping_error"] = str(e)
        return self._result(
            True, f"Rolled the short put {self.ROLL_KIND} on {self.instrument_name}: "
                  f"{short.contract_symbol} -> {picked.symbol}", data)

    def _after_submit(self, submitted, legs, short, old_row, structure, today, today_label,
                      record, increment) -> None:
        """The roll's bookkeeping once the broker holds the ticket: its trade records, the day
        it was decided (the one-roll-per-day guard reads it), the reserve increment, and the
        increment's pending charge on the option sleeve (review I5)."""
        from ba2_common.core.option_lifecycle import (
            ORDER_CSP_ROLL_KIND_KEY, ORDER_CSP_ROLL_LABEL_KEY,
        )
        exit_rec = build_exit_record(
            self.account, OptionCloseReason.ROLL, legs=[legs[0]],
            quotes={short.contract_symbol: old_row}, underlying=structure.underlying,
            rule_id=self.rule_id, rule_name=self.rule_name, decision_label=today)
        facts: Dict[str, Any] = {"exit_record": exit_rec, ORDER_CSP_ROLL_KIND_KEY: self.ROLL_KIND,
                                 ORDER_CSP_ROLL_LABEL_KEY: today_label}
        note_record("exit_record", exit_rec)
        if record is not None:                      # None on a GA fitness trial
            facts["entry_record"] = record
            note_record("entry_record", record)
        if self.entry_cross is not None:
            facts["entry_cross"] = float(self.entry_cross)
        if increment is not None:
            # THE INCREMENT IS RESERVED for the position's remaining life: a non-reserving tag
            # that records a positive reserve counts in ``reserved_option_buying_power_detail``.
            facts["option_reserve"] = increment
        stamp_order_data(getattr(submitted, "id", None), facts,
                         f"the {self.instrument_name} put roll's trade records")
        candidate = getattr(self, "_increment_candidate", None)
        if candidate is not None:
            from ba2_common.core.OptionRiskManagement import record_submitted_increment
            record_submitted_increment(self._increment_rm_instance_id,
                                       getattr(submitted, "id", None), candidate)

    def _reserved_strike(self, txn_id, entry):
        """The strike the position's reserve ALREADY covers (review M1): the entry's strike,
        raised by every executed roll that reserved an increment up to its new strike. An
        out-roll DOWN reserves nothing new and frees nothing, so the level never falls. The
        refusal dict when the entry's strike is unreadable."""
        from ba2_common.core.OptionRiskManagement import executed_roll_orders
        from ba2_common.core.option_lifecycle import CSP_ROLL_STRATEGY
        from ba2_common.core.trade_store import orders_where

        if getattr(entry, "strike", None) is None:
            return self._refuse("the entry order's strike is unreadable, so the cash it already "
                                "secures cannot be measured")
        level = float(entry.strike)
        def reserved_more(ticket) -> bool:
            value = (getattr(ticket, "data", None) or {}).get("option_reserve")
            return value is not None and float(value) > 0

        tickets = [t for t in executed_roll_orders(txn_id, (CSP_ROLL_STRATEGY,))
                   if reserved_more(t)]
        if tickets:
            ids = {t.id for t in tickets}
            for o in orders_where(transaction_id=txn_id):
                if (getattr(o, "parent_order_id", None) in ids
                        and o.side == OrderDirection.SELL and o.strike is not None):
                    level = max(level, float(o.strike))
        return level

    def _quote_refusal(self, held_symbol, old_row, picked) -> Optional[str]:
        """Why the two quotes are not one market (review M5), else ``None``: a missing side, a
        CROSSED book (bid > ask), or quote instants more than ``MAX_QUOTE_SKEW`` apart.

        A LOCKED quote (bid == ask) is priced like any other: it is what the backtest's
        historical store synthesizes for every row (the as-of bar's close), so refusing it
        would make every backtest roll impossible."""
        for label, row in ((held_symbol, old_row), (picked.symbol, picked)):
            bid, ask = getattr(row, "bid", None), getattr(row, "ask", None)
            if bid is None or ask is None:
                return f"{label} has no two-sided quote (bid {bid!r}, ask {ask!r})"
            if float(bid) > float(ask):
                return f"{label}'s quote is crossed (bid {bid} > ask {ask})"
        t_old = getattr(old_row, "timestamp", None) or getattr(old_row, "quote_time", None)
        t_new = getattr(picked, "quote_time", None)
        if t_old is not None and t_new is not None:
            try:
                skew = abs(t_old - t_new)
            except TypeError:
                return f"the two quotes' instants cannot be compared ({t_old!r} vs {t_new!r})"
            if skew > self.MAX_QUOTE_SKEW:
                return (f"the two quotes are {skew} apart (held {held_symbol} at {t_old}, "
                        f"replacement {picked.symbol} at {t_new}) — not one market")
        return None

    def _increment_refusal(self, increment: float, credit_cash: float,
                           contracts: int) -> Optional[Dict[str, Any]]:
        """Refusal when the account (or the sleeve) cannot absorb the reserve INCREMENT of a
        higher strike, net of the credit the roll collects; ``None`` when it can."""
        required = increment - credit_cash
        try:
            affordable = self.account.check_option_buying_power(required)
        except Exception as e:  # noqa: BLE001 -- an unreadable BP is a refusal, not a crash
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"{self._action_type_value()} for {self.instrument_name}: buying "
                         f"power for the roll's increment could not be read: {e}", exc_info=True)
            affordable = False
        if not affordable:
            return self._refuse(
                f"the higher strike needs {increment:.2f} more cash secured ({required:.2f} net "
                f"of the {credit_cash:.2f} credit) and the account cannot absorb it",
                {"reserve_increment": increment, "required": required})
        rm_expert, rm_instance_id = self._option_risk_manager()
        if rm_expert is not None and required > 0:
            from ba2_common.core import OptionRiskManagement as _orm
            from ba2_common.core.option_lifecycle import CSP_ROLL_STRATEGY
            verdict = _orm.admit_option_increment(
                expert=rm_expert, account=self.account, expert_instance_id=rm_instance_id,
                underlying=self.instrument_name, option_strategy=CSP_ROLL_STRATEGY,
                max_loss=required, notional=increment, short_put_assignment=increment)
            if not verdict.allowed:
                return self._refuse(verdict.message, {"reserve_increment": increment,
                                                      "option_rm_rail": verdict.reason})
            # Charged to the sleeve once the ticket is sent (_after_submit), so a second roll-up
            # or an entry later in this cycle sees it (review I5).
            self._increment_candidate = verdict.candidate
            self._increment_rm_instance_id = rm_instance_id
        return None


class RollShortPutOutAction(_RollShortPutAction):
    """``roll_short_put_out`` -- the DEFENSIVE roll: buy the held put back and sell one at a
    STRICTLY LATER expiry, strike re-selected by the entry's box against today's spot (so the
    same or a lower strike when the stock fell). Only for a strict net credit. A higher strike
    (the stock rose) is allowed but goes through the reserve-increment check."""

    ROLL_KIND = "out"

    def _action_type_value(self) -> str:
        return ExpertActionType.ROLL_SHORT_PUT_OUT.value

    def get_description(self) -> str:
        return f"Roll the short put OUT (later expiry) on {self.instrument_name}"

    def _pick(self, short, spec, today):
        dte_min, dte_max = spec["dte_min"], spec["dte_max"]
        if int(dte_min) > int(dte_max):
            raise OptionDteWindowError(
                f"the recorded DTE window for {self.instrument_name} is unusable "
                f"({dte_min!r}..{dte_max!r}); no expiry can fall in it")
        chain = self.account.get_option_chain(
            self.instrument_name, today + timedelta(days=int(dte_min)),
            today + timedelta(days=int(dte_max)), self.OPTION_TYPE)
        if not chain:
            return None, self._refuse(f"no option chain in the recorded window "
                                      f"[{dte_min},{dte_max}] DTE")
        picked = self._select(chain, spec, today, int(dte_min), int(dte_max))
        if picked is None:
            return None, self._refuse(
                f"no liquid replacement put in the recorded window [{dte_min},{dte_max}] DTE")
        if picked.expiry is None or picked.expiry <= short.expiry:
            return None, self._refuse(
                f"the replacement expires {picked.expiry}, no later than the held put "
                f"({short.expiry}) — an OUT roll moves the expiry forward")
        return picked, None


class RollShortPutUpAction(_RollShortPutAction):
    """``roll_short_put_up`` -- the OFFENSIVE roll: the trade is going well, so buy the now
    cheap put back and sell a STRICTLY HIGHER strike in the SAME expiry, re-selected by the
    entry's box against today's spot, for a strict net credit. A higher strike commits more
    cash, so the increment always goes through the buying-power (and sleeve) check."""

    ROLL_KIND = "up"

    def _action_type_value(self) -> str:
        return ExpertActionType.ROLL_SHORT_PUT_UP.value

    def get_description(self) -> str:
        return f"Roll the short put UP (higher strike, same expiry) on {self.instrument_name}"

    #: An UP roll keeps the expiry, so it needs life left in it (review M4): on the expiry day
    #: the replacement would expire the same session it is sold.
    MIN_UP_ROLL_DTE = 1

    def _pick(self, short, spec, today):
        days = (short.expiry - today).days
        if days < self.MIN_UP_ROLL_DTE:
            return None, self._refuse(f"the held put expires {short.expiry} ({days} day(s) "
                                      f"left); an UP roll keeps the expiry and needs at least "
                                      f"{self.MIN_UP_ROLL_DTE} day(s) — no same-expiry put to "
                                      f"roll up to")
        chain = self.account.get_option_chain(
            self.instrument_name, short.expiry, short.expiry, self.OPTION_TYPE)
        chain = [c for c in (chain or []) if c.expiry == short.expiry]
        if not chain:
            return None, self._refuse(f"no option chain at the held put's expiry {short.expiry}")
        picked = self._select(chain, spec, today, days, days)
        if picked is None:
            return None, self._refuse(
                f"no liquid replacement put at the held expiry {short.expiry}")
        if picked.expiry != short.expiry:
            return None, self._refuse(
                f"the replacement expires {picked.expiry}, not the held put's {short.expiry} — "
                f"an UP roll keeps the expiry")
        if picked.strike is None or float(picked.strike) <= float(short.strike):
            return None, self._refuse(
                f"the entry's box against today's spot picks strike {picked.strike}, not above "
                f"the held {short.strike} — an UP roll needs a strictly higher strike")
        return picked, None



def build_exit_record(account, trigger, *, legs: List[OptionLeg], quotes: Dict[str, Any],
                      underlying: Optional[str], rule_id: Optional[int] = None,
                      rule_name: Optional[str] = None,
                      decision_label: Optional[date] = None) -> Dict[str, Any]:
    """The ``exit_record`` of one option CLOSING ticket (BT/live option parity, plan Part C3).

    ONE builder for every close path that runs through shared code (``CloseOptionAction``'s
    single-leg and multi-leg closes, the PMCC roll's buy-back), so the two runtimes write the
    same keys by the same arithmetic -- and the leg snapshots come from the SAME
    ``option_trade_record.snapshot_legs`` the entry record uses.

    ``quotes`` maps a contract to the quote the close PRICED ITSELF FROM (no second quote is
    fetched for the record). A leg whose quote is None is named in ``legs_without_quote``.
    The spot is read once, through ``get_option_underlying_price`` (the as-traded spot, the
    same call the entry uses), only when some leg has a quote; ``decision_label`` defaults to
    the account's own (``OptionsAccountInterface.decision_label``).

    NEVER BLOCKS THE CLOSE, and never fails silently: any failure (no usable spot, an account
    without ``OPTION_GREEKS_SOURCE``, a malformed quote) is logged at ERROR and returned as
    ``{"version", "trigger", "rule_id", "rule_name", "error"}`` -- the trigger survives, the
    gap is visible on the row. Only a ``failure_modes.is_never_absorbed`` refusal (a broken
    split basis) propagates, as it does on the entry path."""
    try:
        if not account.records_option_trades():
            # A GA FITNESS TRIAL: only what the row's ``exit_reason`` needs -- no quote
            # conversion, no spot read, no snapshot.
            return _exit_record_lean(trigger, rule_id=rule_id, rule_name=rule_name)
        pairs = [(leg, contract_from_quote(quotes.get(leg.contract_symbol), leg))
                 for leg in legs]
        snapshots: List[Dict[str, Any]] = []
        without_quote = [leg.contract_symbol for leg in legs]
        if any(contract is not None for _, contract in pairs):
            greeks_source = getattr(account, "OPTION_GREEKS_SOURCE", None)
            if not greeks_source:
                raise OptionGreeksSourceUndeclared(
                    f"{type(account).__name__} declares no OPTION_GREEKS_SOURCE")
            spot = account.get_option_underlying_price(underlying)
            if usable_spot(spot) is None:
                raise EntryRecordSpotUnavailable(
                    f"no usable underlying price for {underlying} (got {spot!r}); the exit "
                    f"record never stores a moneyness against a missing spot")
            label = decision_label if decision_label is not None else account.decision_label()
            snapshots, without_quote = snapshot_legs(
                pairs, spot=spot, data_session=decision_data_session(label),
                decision_label=label, greeks_source=greeks_source)
        return _exit_record(trigger, rule_id=rule_id, rule_name=rule_name, legs=snapshots,
                            legs_without_quote=without_quote)
    except Exception as e:  # noqa: BLE001 -- analysis data never blocks a close (above)
        if is_never_absorbed(e):
            raise
        logger.error(f"Option exit record for {underlying} ({trigger}) could not be built "
                     f"({type(e).__name__}: {e}); the close proceeds with an error record",
                     exc_info=True)
        try:
            return _exit_record_error(trigger, f"{type(e).__name__}: {e}", rule_id=rule_id,
                                      rule_name=rule_name)
        except ValueError as bad_trigger:
            # The TRIGGER itself is not an OptionCloseReason (a caller bug). Still recorded,
            # still named -- never dropped.
            logger.error(f"Option exit record for {underlying}: {bad_trigger}")
            return {"version": OPTION_TRADE_RECORD_VERSION, "trigger": None,
                    "rule_id": rule_id, "rule_name": rule_name,
                    "error": f"{type(e).__name__}: {e}"}


def stamp_order_data(order_id: Optional[int], facts: Dict[str, Any], what: str) -> None:
    """Merge ``facts`` into ``TradingOrder(order_id).data`` -- the one way a record rides the
    order row after submission. A failure is logged at ERROR (never raised: the order is
    already at the broker), and an order with no id is named, not skipped in silence."""
    if order_id is None:
        logger.error(f"Cannot persist {what} ({sorted(facts)}): the submitted order has no id")
        return
    try:
        stored = get_instance(TradingOrder, order_id)
        if stored is not None:
            stored.data = {**(stored.data or {}), **facts}
            update_instance(stored)
    except Exception as e:
        absorb_if_benign(e, InstanceNotFound)
        logger.error(f"Failed to persist {what} ({sorted(facts)}) on order {order_id}: {e}",
                     exc_info=True)


def build_closing_legs(children, parent_quantity: int, quote_fn, held_qty=None) -> "tuple[List[OptionLeg], Optional[float]]":
    """Build reversed legs (and a net limit price) that close a spread's child legs.

    Pure given ``quote_fn`` so it is unit-testable.

    Sign convention matches submit_option_order: net limit >= 0 is a debit (net
    BUY), negative is a credit (net SELL). Each closing leg contributes +ask when
    buying back a short leg and -bid when selling a long leg. Returns
    ``(legs, None)`` when any required quote is missing so the caller can pick a
    fallback price.

    Args:
        children: child TradingOrder rows of the spread parent (contract_symbol set).
        parent_quantity: the parent order quantity (children's ratio is derived from it).
        quote_fn: ``contract_symbol -> OptionQuote | None``.
        held_qty: optional ``{contract_symbol: signed remaining qty}`` netted over the
            transaction's executed option orders. A leg closed individually mid-life is
            FLAT and is SKIPPED — reversing it again would open a NEW opposite position
            (the B10 partial-close hazard); the close ratio is sized from the held qty,
            not the original leg qty. When None every child is closed at its original
            ratio (legacy behavior).

    THE DIRECTION COMES FROM ``held_qty`` TOO when it is supplied, not only the size. Both
    facts are questions about what is HELD NOW, and answering one from the netted position
    while answering the other from the original row is how the two could disagree. They
    cannot disagree on any structure that only ever opened and flattened — the sign of the
    net always matches the opening side, which is why this is byte-identical for every
    pre-existing caller — but they DO disagree on a rolled overlay, whose current short is a
    contract the entry order never mentioned and whose ``children`` row is somebody else's.
    """
    legs: List[OptionLeg] = []
    net: float = 0.0
    quotes_ok = True
    for child in children:
        if held_qty is not None:
            held = held_qty.get(child.contract_symbol, 0.0)
            if abs(held) < 1e-9:
                continue  # leg closed individually mid-life — nothing left to close
            qty_for_ratio = abs(held)
            open_side = OrderDirection.BUY if held > 0 else OrderDirection.SELL
        else:
            qty_for_ratio = abs(float(child.quantity or 0.0))
            open_side = child.side
        close_side = OrderDirection.SELL if open_side == OrderDirection.BUY else OrderDirection.BUY
        intent = "sell_to_close" if open_side == OrderDirection.BUY else "buy_to_close"
        ratio = 1
        if qty_for_ratio and parent_quantity:
            ratio = max(1, int(round(qty_for_ratio / parent_quantity)))
        legs.append(OptionLeg(
            contract_symbol=child.contract_symbol,
            side=close_side,
            ratio_qty=ratio,
            position_intent=intent,
            option_type=child.option_type,
            strike=child.strike,
            expiry=child.expiry,
            underlying=child.underlying_symbol or child.symbol,
        ))
        quote = quote_fn(child.contract_symbol)
        if close_side == OrderDirection.BUY:
            # Buying back a short leg: pay the ask.
            if quote is None or quote.ask is None:
                quotes_ok = False
            else:
                net += quote.ask * ratio
        else:
            # Selling a long leg: receive the bid.
            if quote is None or quote.bid is None:
                quotes_ok = False
            else:
                net -= quote.bid * ratio
    return legs, (round(net, 4) if quotes_ok else None)


class CloseOptionAction(TradeAction):
    """Close an existing option position via account.close_option_position().

    EXIT-QUOTE CONCESSION (review 2026-08-30 F7). In live, ``_close_limit_price`` quotes
    the real crossing side (a long sells the bid, a short buys the ask) and nothing here
    changes that. In the backtest the historical store synthesizes ``bid == ask == close``
    (the MID), so the raw quote made every exit a FILTER: the fill engine crosses the
    modelled spread first (``_option_cross``) and re-tests the limit, so a mid-quoted
    close only filled after the mid drifted half a spread in the position's favor —
    TP/SL/DTE exits slipped days and migrated to the spread-free expiry path. The fix
    applies the SAME concession machinery entries use (``entry_limit_with_concession``),
    keyed off the account's duck-typed ``option_modelled_half_spread`` seam, which only a
    simulator that models a spread implements — so live is byte-identical by
    construction:

      * DISCRETIONARY closes (TP, the ``days_opened`` staleness exit, sentiment, ...)
        concede the fraction the position's ENTRY conceded (``data['entry_cross']`` on
        the entry/parent order — the existing gene, no new one);
      * FORCED closes (``forced_exit=True``: SL stop / DTE roll / the O_ERN
        ``days_after_event`` post-print exit, classified from the firing rule's triggers
        by ``TradeActionEvaluator.forced_option_exit``) cross the modelled spread FULLY
        — a risk exit pays up.

    "Time exit" does not decide this, and the two time exits land on OPPOSITE sides:
    ``days_opened`` is discretionary, ``days_after_event`` is forced. The reasoning lives
    once, on ``_FORCED_EXIT_EVENT_TYPES``' ``days_after_event`` entry — read it there
    rather than re-deriving it here.

    RESIDUAL OPTIMISM, RECORDED (operator-delegated design, 2026-08-30): live closes
    always pay the full real touch, while a backtest DISCRETIONARY close concedes only
    the fraction its entry conceded — an ``entry_cross=0`` genome therefore keeps
    filter-flattered TP/time exits. Watch-item: if discretionary exits still migrate
    to expiry en masse for low-entry_cross genomes, the entry-fraction design gets
    revisited.
    """

    #: Class defaults so a double built with ``__new__`` (no ``__init__``) records a
    #: ``manual`` close with no rule, and remembers its quotes like any other instance.
    close_trigger: Any = OptionCloseReason.MANUAL
    rule_id: Optional[int] = None
    rule_name: Optional[str] = None
    _close_quotes: Optional[Dict[str, Any]] = None

    def __init__(self, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation,
                 existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 forced_exit: bool = False, close_target: Optional[str] = None,
                 close_trigger: Any = None, rule_id: Optional[int] = None,
                 rule_name: Optional[str] = None,
                 **kwargs):
        super().__init__(instrument_name, account, order_recommendation,
                         existing_order, expert_recommendation)
        #: WHY this close happens (an ``OptionCloseReason``), and WHICH rule fired it --
        #: RECORDED on the close order's ``exit_record`` (plan Part C3), never read by the
        #: close decision. The evaluator classifies it from the firing rule's triggers
        #: (``TradeActionEvaluator.option_close_trigger``); a close constructed outside the
        #: evaluator had no rule behind it and is ``manual``.
        self.close_trigger = (close_trigger if close_trigger is not None
                              else OptionCloseReason.MANUAL)
        self.rule_id = rule_id
        self.rule_name = rule_name
        #: The quote each contract's close limit was priced from (``contract -> quote|None``),
        #: kept so the exit record snapshots exactly what the close saw -- no second fetch.
        self._close_quotes: Dict[str, Any] = {}
        #: True when this close is a RISK exit (stop-loss / DTE roll) rather than a
        #: discretionary one — a forced close crosses the modelled spread fully.
        self.forced_exit = bool(forced_exit)
        #: WHICH option this close resolves, when the evaluation is not anchored to it.
        #: ``None`` (every pre-existing rule) is the unchanged behaviour: the evaluated
        #: order, else its transaction's option entry order. ``'covered_call'`` resolves the
        #: written call through ``trade_repository.held_covered_calls`` instead — the ONE
        #: lookup ``covered_call_days_to_expiry`` uses, because on an equity-entry overlay
        #: key the evaluated order is the STOCK and there is nothing else to anchor to.
        #: A PARAMETER rather than a second close action, deliberately: one close
        #: implementation means one exit-quote concession, one multi-leg path and one
        #: forced/discretionary rule, in both runtimes.
        self.close_target = (close_target or "").strip().lower() or None

    # -- exit-quote concession helpers (backtest-only by construction) -----------
    def _modelled_half(self, contract_symbol: str) -> Optional[float]:
        """The account's modelled half-spread for ``contract_symbol``, or None.

        Duck-typed exactly like the entry concession's ``_modelled_half_spreads``: only
        ``BacktestAccount`` publishes ``option_modelled_half_spread``, so on every live
        account this answers None and the close quote is untouched."""
        fn = getattr(self.account, "option_modelled_half_spread", None)
        if not callable(fn):
            return None
        try:
            half = fn(contract_symbol)
        except Exception as e:  # noqa: BLE001 — a spread-model hiccup must not block a close
            absorb_if_benign(e, InstanceNotFound)
            logger.debug(f"option_modelled_half_spread failed for {contract_symbol}: {e}")
            return None
        return None if half is None else float(half)

    def _close_cross_fraction(self, order: Optional[TradingOrder]) -> float:
        """The fraction of the modelled spread THIS close gives up.

        Forced -> the full cross. Discretionary -> the fraction the position's ENTRY
        conceded, read from the entry (or its parent) order's persisted
        ``data['entry_cross']`` — reusing the existing gene rather than adding one. An
        entry that conceded nothing persisted nothing -> 0.0, today's mid quote."""
        if self.forced_exit:
            return ENTRY_CROSS_FULL
        seen = 0
        while order is not None and seen < 3:
            data = getattr(order, "data", None) or {}
            if data.get("entry_cross") is not None:
                try:
                    return float(data["entry_cross"])
                except (TypeError, ValueError):
                    return ENTRY_CROSS_NEUTRAL
            parent_id = getattr(order, "parent_order_id", None)
            order = get_instance(TradingOrder, parent_id) if parent_id else None
            seen += 1
        return ENTRY_CROSS_NEUTRAL

    def _concede_close_limit(self, limit_price: Optional[float], legs: List[OptionLeg],
                             fraction: float) -> Optional[float]:
        """``limit_price`` after giving up ``fraction`` of each leg's modelled spread.

        Reuses ``entry_limit_with_concession`` verbatim — the closing legs already carry
        the CLOSING side, so "give up" points the right way for both shapes (a buy-back
        quotes higher, a sell-to-close lower, a multi-leg net pays more debit / takes
        less credit). Unchanged when the limit is None, the fraction is 0, or any leg's
        spread is unmodellable (every live account)."""
        if limit_price is None or float(fraction) == ENTRY_CROSS_NEUTRAL:
            return limit_price
        halves = []
        for leg in legs:
            half = self._modelled_half(leg.contract_symbol)
            if half is None:
                return limit_price
            halves.append(half)
        conceded = entry_limit_with_concession(float(limit_price), legs, halves, fraction)
        if conceded != limit_price:
            logger.debug(
                f"close_option for {self.instrument_name}: "
                f"{'forced' if self.forced_exit else 'discretionary'} exit concession "
                f"({float(fraction):.2f} of modelled spread) moved the close limit "
                f"{limit_price:+.4f} -> {conceded:+.4f}")
        return conceded

    def execute(self) -> "TradeActionResult":
        """Close the option position, and say which transaction it closed
        (``closed_transaction_ids``) so the same pass never re-arms a TP/SL on it."""
        with record_option_action(self) as _rec:
            self._closing_transaction_id = None
            self._raised = False
            result = self._execute_close()
            data = result.get("data") if isinstance(result, dict) else None
            if isinstance(data, dict):
                txn_id = self._closing_transaction_id
                data.setdefault("closed_transaction_ids", [txn_id] if txn_id is not None else [])
                if self._raised:
                    data["close_uncertain"] = True
            _rec.result = result
            return result

    def _execute_close(self) -> "TradeActionResult":
        try:
            if not isinstance(self.account, OptionsAccountInterface):
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                    message=f"Account does not support options for {self.instrument_name}", data={})

            order = self._resolve_option_order()
            if order is None:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                    message=f"No open option position to close for {self.instrument_name}", data={})
            self._closing_transaction_id = getattr(order, "transaction_id", None)

            # Multi-leg (spread) positions: the parent order intentionally has no
            # contract_symbol — closing it as a single leg would submit
            # LimitOrderRequest(symbol=None), which the broker rejects. Reverse the
            # child legs and submit one multi-leg closing order instead.
            if order.contract_symbol is None:
                return self._close_multi_leg(order)

            # A CSP WITH A ROLL TICKET STILL WORKING (review 2026-12-15 C2): the ticket's
            # buy_to_close is already on the wire for the held put. A second buy now could fill
            # too and leave the account LONG the old put. Only cash-secured puts carry roll
            # tickets, so every other position is closed exactly as before.
            if getattr(order, "option_strategy", None) == "cash_secured_put":
                from ba2_common.core.OptionRiskManagement import working_csp_roll_ticket
                ticket = working_csp_roll_ticket(getattr(order, "transaction_id", None))
                if ticket is not None:
                    return self.create_and_save_action_result(
                        action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                        message=(f"Not closing {self.instrument_name}: CSP roll ticket "
                                 f"{getattr(ticket, 'id', None)} on transaction "
                                 f"{order.transaction_id} is still working, and its "
                                 f"buy_to_close already covers the held put"),
                        data={"roll_pending_transaction_ids": [order.transaction_id]})

            # A ROLLED short put (design 2026-12-15 csp-roll §7): the entry order's contract may
            # be flat, so close every HELD put by ITS OWN net quantity -- after a partly filled
            # roll that is old and new puts side by side (review I1), never the entry's quantity.
            rolled = self._held_rolled_puts(order)
            if isinstance(rolled, str):
                logger.error(f"close_option for {self.instrument_name}: {rolled}")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                    message=f"Not closing {self.instrument_name}: {rolled}", data={})
            if rolled is not None:
                return self._close_held_puts(rolled)

            quantity = order.filled_qty or order.quantity
            position, limit_price = self._single_close_terms(order, quantity)

            if not self.submit_to_broker:
                logger.info(f"CloseOptionAction: submit disabled for {position.contract_symbol} "
                            f"- recording informational result")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE_OPTION.value, success=True,
                    message=f"Close option deferred for {position.contract_symbol} (manual review, not submitted)",
                    data={"contract_symbol": position.contract_symbol, "limit_price": limit_price,
                          "status": "PENDING"})

            # THE CLOSE RIDES THE TRANSACTION IT WAS DECIDED FOR (review 2026-09-25 I2). The
            # resolved order belongs to exactly one transaction; passing its id makes the
            # account book the close there instead of re-deriving "the" holder from the
            # contract, which picks the FIRST open holder when two transactions hold the same
            # contract (two experts, a merged lot) -- closing the wrong one and leaving the
            # other open (a spread leg closed out of the wrong structure leaves its partner
            # naked). Every account honours an explicit id (AlpacaAccount's close_option_position
            # "an explicit transaction_id from a caller that has one still wins";
            # _close_multi_leg already passes it); with one holder it is the same id as before.
            note_submit("close_option_position", position=position, order_type="limit",
                        limit_price=limit_price,
                        transaction_id=getattr(order, "transaction_id", None))
            result = self.account.close_option_position(
                position, order_type="limit", limit_price=limit_price,
                transaction_id=getattr(order, "transaction_id", None))
            if result is None:
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                    message=f"Failed to close option position {position.contract_symbol}", data={})
            self._stamp_exit_record(result, [self._closing_leg(position)], position.underlying)
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=True,
                message=f"Submitted close for {position.contract_symbol}",
                data={"contract_symbol": position.contract_symbol, "limit_price": limit_price})

        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            self._raised = True
            logger.error(f"Error executing close_option for {self.instrument_name}: {e}", exc_info=True)
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                message=f"Error executing close option: {str(e)}", data={})

    def _resolve_option_order(self) -> Optional[TradingOrder]:
        """Find the option order to close: prefer existing_order, else the
        transaction's filled option entry order.

        ``close_target='covered_call'`` takes neither: it asks the trade REPOSITORY which
        covered call this expert still holds on the underlying (see
        ``held_covered_calls``), because on an equity-entry overlay key both of the
        anchors above are the STOCK. Nothing else about the close changes -- the same
        quote, the same concession, the same submit -- which is the point of doing it here
        rather than in a second action.

        It REFUSES on more than one held contract rather than picking: two written calls
        with different strikes or expiries are two positions, and closing "one of them" on
        an arbitrary ordering is the silent-choice this codebase does not make. The
        matching condition reports the same shape as unevaluable.
        """
        if self.close_target == COVERED_CALL_STRATEGY:
            from ba2_common.core.trade_repository import get_trade_repository
            rec = self.expert_recommendation
            expert_id = getattr(rec, "instance_id", None) if rec is not None else None
            if expert_id is None:
                logger.warning(f"close_option(covered_call) for {self.instrument_name}: the "
                               f"evaluation carries no expert instance, so the written call "
                               f"cannot be looked up")
                return None
            from ba2_common.core.failure_modes import UnmeasuredValue
            try:
                held = get_trade_repository().held_covered_calls(
                    expert_id=expert_id, underlying=self.instrument_name)
            except UnmeasuredValue as e:
                # The same runtime condition the matching CONDITION answers as unevaluable,
                # named here for the same reason (the broad handler re-raises under
                # BA2_ERROR_MODE=enforce). Resolving nothing is the fail-closed answer: a
                # close sized off a quantity nobody recorded is the trade not to place.
                logger.error(f"close_option(covered_call) for {self.instrument_name}: "
                             f"refusing to close — {e}")
                return None
            if not held:
                return None
            if len(held) > 1:
                logger.warning(
                    f"close_option(covered_call) for {self.instrument_name}: "
                    f"{len(held)} covered calls are held "
                    f"({[o.contract_symbol for o in held]}) — refusing to close one of them "
                    f"on an arbitrary ordering")
                return None
            call = held[0]
            # A CLOSE ALREADY IN FLIGHT. ``held_covered_calls`` nets over EXECUTED rows only,
            # so a submitted-but-unfilled buy-to-close leaves the contract still held —
            # correct as a position statement, and fatal without this guard: ``cc_dte`` fires
            # on every cycle the working close takes to fill and each one submits ANOTHER
            # ticket for the same contract. That is the 2026-07-21 options-grid runaway,
            # documented on ``has_pending_closing_order`` itself.
            #
            # The manage passes' own guard cannot cover this path: it filters the EVALUATED
            # transaction set, which on a stock-anchored overlay key is the STOCK, while the
            # call lives on its own transaction. And the backtest would HIDE it (its closes
            # fill on the next bar), so it is exactly the live-only asymmetry this branch's
            # work exists to remove — hence the check goes here, in shared code, on the ONE
            # close implementation both runtimes walk. The deleted live pass had it
            # (``option_lifecycle_service._close`` -> ``skipped_pending_close``); this
            # replaces it rather than dropping it.
            if self.account.has_pending_closing_order(call.transaction_id):
                logger.info(
                    f"close_option(covered_call) for {self.instrument_name}: a close for "
                    f"{call.contract_symbol} (transaction {call.transaction_id}) is already "
                    f"working — not submitting a second one")
                return None
            return call
        if self.existing_order is not None and self.existing_order.asset_class == AssetClass.OPTION:
            return self.existing_order
        # Fall back to the OPENED transaction's option entry order
        txn_id = self.existing_order.transaction_id if self.existing_order else None
        if not txn_id:
            return None
        # BT store: TradingOrder is an in-mem model (see trade_store.IN_MEM_MODELS) -- the
        # raw select() below silently finds nothing when the backtest in-mem flag is active
        # (review 2026-07-18, M2). No routed helper covers this asset_class/contract_symbol
        # filter combination, so branch manually (mirrors orders_where's own dual-path shape).
        from ba2_common.core.trade_store import inmem_trades_active, store_all
        if inmem_trades_active():
            orders = [o for o in store_all(TradingOrder)
                     if o.transaction_id == txn_id and o.asset_class == AssetClass.OPTION
                     and o.contract_symbol is not None]
        else:
            from sqlmodel import select, Session
            with Session(get_db().bind) as session:
                orders = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.transaction_id == txn_id,
                        TradingOrder.asset_class == AssetClass.OPTION,
                        TradingOrder.contract_symbol.is_not(None),
                    )
                ).all()
        for o in orders:
            if o.status in OrderStatus.get_executed_statuses():
                return o
        return orders[0] if orders else None

    def _single_close_terms(self, order, quantity) -> "Tuple[OptionPosition, Optional[float]]":
        """The single-leg close of ``quantity`` contracts of ``order``'s contract: the position
        to close and its limit."""
        avg_entry = order.open_price if order.open_price is not None else order.limit_price
        position = OptionPosition(
            contract_symbol=order.contract_symbol,
            underlying=order.underlying_symbol or order.symbol,
            option_type=order.option_type,
            strike=order.strike,
            expiry=order.expiry,
            side=order.side,
            quantity=abs(float(quantity)) if quantity else 0.0,
            avg_entry_price=avg_entry if avg_entry is not None else 0.0,
        )
        return position, self._close_limit_price(position, order)

    def _close_held_puts(self, held: List[Tuple[Any, float]]) -> "TradeActionResult":
        """Close each held put of a ROLLED cash-secured put by its own net quantity, one
        single-leg close per contract. A failure part-way is reported as a failure that names
        what was and was not sent -- never as a success."""
        terms = [self._single_close_terms(row, qty) for row, qty in held]
        symbols = [p.contract_symbol for p, _ in terms]
        if not self.submit_to_broker:
            logger.info(f"CloseOptionAction: submit disabled for {symbols} - recording "
                        f"informational result")
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=True,
                message=f"Close option deferred for {symbols} (manual review, not submitted)",
                data={"contract_symbols": symbols, "limit_prices": [lp for _, lp in terms],
                      "status": "PENDING"})
        sent: List[str] = []
        for (row, _qty), (position, limit_price) in zip(held, terms):
            txn_id = getattr(row, "transaction_id", None)
            note_submit("close_option_position", position=position, order_type="limit",
                        limit_price=limit_price, transaction_id=txn_id)
            result = self.account.close_option_position(
                position, order_type="limit", limit_price=limit_price, transaction_id=txn_id)
            if result is None:
                missing = [s for s in symbols if s not in sent]
                if sent:
                    self._raised = True     # part of the position is closing: uncertain
                    logger.error(f"close_option for {self.instrument_name}: closes for {sent} "
                                 f"were sent but {position.contract_symbol} failed; {missing} "
                                 f"remain open")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                    message=(f"Failed to close option position {position.contract_symbol}"
                             + (f" (closes already sent for {sent})" if sent else "")),
                    data={"contract_symbols_sent": sent, "contract_symbols_open": missing})
            self._stamp_exit_record(result, [self._closing_leg(position)], position.underlying)
            sent.append(position.contract_symbol)
        data: Dict[str, Any] = {"contract_symbols": symbols,
                                "limit_prices": [lp for _, lp in terms]}
        if len(terms) == 1:
            data.update(contract_symbol=symbols[0], limit_price=terms[0][1])
        return self.create_and_save_action_result(
            action_type=ExpertActionType.CLOSE_OPTION.value, success=True,
            message=f"Submitted close for {', '.join(symbols)}", data=data)

    @staticmethod
    def _held_rolled_puts(order):
        """For the entry of a cash-secured put that has been ROLLED: ``[(the held put's own
        order row, contracts held), ...]``, one per held contract. ``None`` for every other
        position (closed exactly as before). A refusal STRING when the rolled position holds
        anything but short puts, or a held put has no executed sell row -- never guessed at.

        Each row is the executed leg that sold that contract (its strike, expiry and fill are
        that contract's); each quantity is that contract's NET held, so a partial earlier close
        and a partly filled roll (old AND new puts held, review 2026-12-15 I1) are honoured.
        """
        if getattr(order, "option_strategy", None) != "cash_secured_put":
            return None
        from ba2_common.core.OptionRiskManagement import (
            build_structure, executed_option_orders, is_rolled_short_put,
        )
        from ba2_common.core.models import Transaction
        from ba2_common.core.trade_store import get_or_none

        txn = get_or_none(Transaction, order.transaction_id) if order.transaction_id else None
        if not is_rolled_short_put(txn):
            return None
        structure = build_structure(txn)
        held = list(structure.held_legs) if structure is not None else []
        shape = [(l.contract_symbol, l.net_qty) for l in held]
        if not held or any(not l.is_short or l.option_type != OptionRight.PUT for l in held):
            return (f"rolled cash-secured put transaction {getattr(txn, 'id', None)} holds "
                    f"{shape}, not short puts only — not closed by guesswork")
        executed = executed_option_orders(txn.id)
        out = []
        for leg in held:
            rows = [o for o in executed
                    if o.contract_symbol == leg.contract_symbol and o.side == OrderDirection.SELL]
            if not rows:
                return (f"rolled cash-secured put transaction {txn.id} holds "
                        f"{leg.contract_symbol} but no executed sell of it is on record")
            out.append((max(rows, key=lambda o: (o.id is None, o.id or 0)),
                        abs(float(leg.net_qty))))
        return out

    @staticmethod
    def _closing_leg(position: OptionPosition) -> OptionLeg:
        """The single-leg CLOSING leg of ``position``: the opposite side, the close intent."""
        close_side = (OrderDirection.SELL if position.side == OrderDirection.BUY
                      else OrderDirection.BUY)
        return OptionLeg(
            contract_symbol=position.contract_symbol, side=close_side,
            position_intent="sell_to_close" if close_side == OrderDirection.SELL else "buy_to_close",
            option_type=position.option_type, strike=position.strike,
            expiry=position.expiry, underlying=position.underlying)

    def _remember_quote(self, contract_symbol: str, quote) -> None:
        if self._close_quotes is None:
            self._close_quotes = {}
        self._close_quotes[contract_symbol] = quote

    def _stamp_exit_record(self, submitted, legs: List[OptionLeg],
                           underlying: Optional[str]) -> None:
        """Write this close's ``exit_record`` onto the submitted closing order's row."""
        record = build_exit_record(
            self.account, self.close_trigger, legs=legs, quotes=self._close_quotes or {},
            underlying=underlying, rule_id=self.rule_id, rule_name=self.rule_name)
        note_record("exit_record", record)
        stamp_order_data(getattr(submitted, "id", None), {"exit_record": record},
                         f"the exit_record of the {self.instrument_name} option close")

    def _recording_quote(self, contract_symbol: str):
        """``_safe_option_quote``, remembering what it returned for the exit record."""
        quote = self._safe_option_quote(contract_symbol)
        self._remember_quote(contract_symbol, quote)
        return quote

    def _close_limit_price(self, position: OptionPosition, order: TradingOrder) -> Optional[float]:
        """Long(BUY) closes at the bid; short(SELL) closes at the ask. Use a fresh
        quote when available, else fall back to the entry premium.

        In the backtest the quote is a synthetic ``bid == ask == mid``, so the raw side
        is NOT the touch — the close then concedes ``_close_cross_fraction`` of the
        modelled spread (F7). Live quotes are real and the concession is inert (no
        ``option_modelled_half_spread`` on any live account)."""
        quote = None
        try:
            quote = self.account.get_option_quote(position.contract_symbol)
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.debug(f"get_option_quote failed for {position.contract_symbol}: {e}")
        self._remember_quote(position.contract_symbol, quote)
        px = None
        if position.side == OrderDirection.BUY:
            if quote is not None and quote.bid is not None:
                px = quote.bid
        else:
            if quote is not None and quote.ask is not None:
                px = quote.ask
        if px is None:
            return order.open_price if order.open_price is not None else order.limit_price
        return self._concede_close_limit(
            float(px), [self._closing_leg(position)], self._close_cross_fraction(order))

    def _close_multi_leg(self, order: TradingOrder) -> "TradeActionResult":
        """Close a spread position by reversing its child leg orders as one
        multi-leg order. The parent order carries the strategy/transaction; the
        legs carry the contract symbols."""
        # BT store: same M2 fix as _resolve_option_order -- a raw select() bypasses the
        # in-mem store and silently finds nothing when the backtest flag is active.
        from ba2_common.core.trade_store import inmem_trades_active, store_all
        if inmem_trades_active():
            children = [o for o in store_all(TradingOrder)
                       if o.parent_order_id == order.id and o.contract_symbol is not None]
        else:
            from sqlmodel import select, Session
            with Session(get_db().bind) as session:
                children = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.parent_order_id == order.id,
                        TradingOrder.contract_symbol.is_not(None),
                    )
                ).all()
                session.expunge_all()

        if not children:
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                message=f"Spread parent order {order.id} for {self.instrument_name} has no "
                        f"leg orders with contract symbols - cannot build closing order", data={})

        quantity = int(order.filled_qty or order.quantity or 0)
        if quantity < 1:
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                message=f"Spread parent order {order.id} for {self.instrument_name} has no quantity to close",
                data={})

        # Net every contract over the transaction's executed option orders (entry legs +
        # any standalone single-leg closes): a leg closed individually mid-life is FLAT
        # and must not be reversed again (that would OPEN a new opposite position — the
        # B10 partial-close hazard once refresh keeps the transaction OPENED).
        from ba2_common.core.types import OrderStatus
        executed = OrderStatus.get_executed_statuses()
        held_qty: Dict[str, float] = {}
        if inmem_trades_active():
            txn_orders = [o for o in store_all(TradingOrder)
                          if o.transaction_id == order.transaction_id
                          and o.asset_class == AssetClass.OPTION
                          and o.contract_symbol is not None]
        else:
            from sqlmodel import select, Session
            with Session(get_db().bind) as session:
                txn_orders = session.exec(
                    select(TradingOrder).where(
                        TradingOrder.transaction_id == order.transaction_id,
                        TradingOrder.asset_class == AssetClass.OPTION,
                        TradingOrder.contract_symbol.is_not(None),
                    )
                ).all()
                session.expunge_all()
        for o in txn_orders:
            if o.status in executed:
                q = float(o.filled_qty or o.quantity or 0.0)
                held_qty[o.contract_symbol] = held_qty.get(o.contract_symbol, 0.0) + (
                    q if o.side == OrderDirection.BUY else -q)

        # The INTENT record. Which side a two-expiry structure must be flattened from is a
        # property of what the position IS, and that is stamped on the transaction — not on
        # this closing order, which submits under "close" like every other close path.
        from ba2_common.core.models import Transaction
        from ba2_common.core.trade_store import get_or_none
        txn = (get_or_none(Transaction, order.transaction_id)
               if order.transaction_id is not None else None)
        # THE CLOSING SET IS THE TRANSACTION'S HELD CONTRACTS, not the entry parent's
        # children (plan Task 6). For every single-expiry structure the two are the same set
        # and this is a no-op; for a ROLLED PMCC they are not, because the live overlay is a
        # child of the ROLL order and the entry parent has never heard of it. Closing only
        # what the entry named would sell the LEAPS and leave that overlay standing — a naked
        # short call, which is precisely the invariant this structure is not allowed to break.
        children = self._closing_children(children, txn_orders, held_qty)
        legs, net_limit = build_closing_legs(
            children, parent_quantity=quantity, quote_fn=self._recording_quote,
            held_qty=held_qty)
        # FAIL-CLOSED ORDERING, for a DECLARED two-expiry structure only. The cover here is
        # an option leg, so the ticket must buy the short back before it releases the long;
        # on a single-expiry combo every leg settles on one day and the order inside the
        # ticket carries no risk meaning, so imposing it there would reshuffle existing
        # structures' leg lists for nothing. The guard behind the sort is not decoration: it
        # is what a future path that builds these legs some other way has to satisfy.
        if is_multi_expiry_strategy(getattr(txn, "option_strategy", None)):
            legs = sorted(
                legs, key=lambda l: 0 if (l.position_intent or "") == "buy_to_close" else 1)
            unsafe = close_legs_are_fail_closed(legs)
            if unsafe is not None:
                logger.error(f"close_option for {self.instrument_name}: {unsafe}")
                return self.create_and_save_action_result(
                    action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                    message=unsafe, data={"transaction_id": order.transaction_id})
        # AND THE INVARIANT ITSELF, measured on the position this ticket would LEAVE BEHIND.
        # It is the backstop for the enumeration above rather than a restatement of it: a
        # closing set that misses a held short call is refused here whatever produced it, so
        # the worst outcome of a future bug is a position that stays open, never one that
        # goes naked.
        stranded = self._uncovered_after(held_qty, legs, txn_orders, quantity)
        if stranded:
            message = (f"refusing to close {self.instrument_name}: the closing order would "
                       f"leave short call(s) {', '.join(stranded)} with no long call cover. "
                       f"A structure that cannot be flattened safely stays open.")
            logger.error(f"close_option for {self.instrument_name}: {message}")
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                message=message, data={"uncovered_short_contracts": list(stranded)})
        # F7: the synthetic net is a MID net — concede the exit fraction per leg (the
        # +debit/-credit convention makes "give up" = net UP for every leg; see
        # entry_limit_with_concession). No-op on live accounts and when net_limit is
        # None (the entry-premium fallback below is not a quote to concede on).
        net_limit = self._concede_close_limit(
            net_limit, legs, self._close_cross_fraction(order))
        if not legs:
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=True,
                message=f"Spread parent order {order.id} for {self.instrument_name}: "
                        f"all legs already closed — nothing left to close",
                data={"contract_symbols": []})
        if net_limit is None:
            # No usable quotes for one or more legs: close at the negated entry
            # premium (entry debit -> closing credit and vice versa) as a neutral
            # fallback rather than refusing to close.
            entry = order.open_price if order.open_price is not None else order.limit_price
            net_limit = -entry if entry is not None else None

        contract_syms = [l.contract_symbol for l in legs]
        if not self.submit_to_broker:
            logger.info(f"CloseOptionAction: submit disabled for spread {contract_syms} "
                        f"- recording informational result")
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=True,
                message=f"Close spread deferred for {self.instrument_name} (manual review, not submitted)",
                data={"contract_symbols": contract_syms, "limit_price": net_limit, "status": "PENDING"})

        note_submit("submit_option_order", legs=legs, quantity=quantity, order_type="limit",
                    limit_price=net_limit, option_strategy="close",
                    expert_recommendation_id=None, transaction_id=order.transaction_id)
        result = self.account.submit_option_order(
            legs, quantity, order_type="limit", limit_price=net_limit,
            option_strategy="close", transaction_id=order.transaction_id)
        if result is None:
            return self.create_and_save_action_result(
                action_type=ExpertActionType.CLOSE_OPTION.value, success=False,
                message=f"Failed to close spread position for {self.instrument_name} ({contract_syms})",
                data={"contract_symbols": contract_syms})
        self._stamp_exit_record(result, legs, order.underlying_symbol or order.symbol)
        return self.create_and_save_action_result(
            action_type=ExpertActionType.CLOSE_OPTION.value, success=True,
            message=f"Submitted multi-leg close for {self.instrument_name} ({contract_syms})",
            data={"contract_symbols": contract_syms, "limit_price": net_limit})

    @staticmethod
    def _closing_children(children, txn_orders, held_qty: Dict[str, float]) -> List[Any]:
        """``children`` plus one representative row per HELD contract they do not cover.

        The entry parent's children are kept FIRST and in their original order, so for every
        structure whose held contracts are exactly its entry legs — which is every
        single-expiry structure ever opened — this returns the same list it was given and
        ``build_closing_legs`` produces a byte-identical order.

        What it adds is the contract a ROLL created: the live overlay's opening row hangs off
        the roll parent, not the entry parent, so ``children`` alone does not mention it. Any
        row for that contract will do here because only per-contract-invariant fields are read
        off it (strike, right, expiry, underlying) — the SIZE and the DIRECTION both come from
        ``held_qty``, which is the only thing that knows what is still held.
        """
        seen = {c.contract_symbol for c in children}
        extra: Dict[str, Any] = {}
        for row in txn_orders:
            symbol = row.contract_symbol
            if symbol in seen or symbol in extra:
                continue
            if abs(held_qty.get(symbol, 0.0)) < 1e-9:
                continue
            extra[symbol] = row
        return list(children) + [extra[s] for s in sorted(extra)]

    @staticmethod
    def _uncovered_after(held_qty: Dict[str, float], legs: List[OptionLeg],
                         txn_orders, quantity: int) -> "tuple":
        """Short call contracts left NAKED once ``legs`` are applied to ``held_qty``.

        The invariant, measured rather than argued: apply the closing ticket to the netted
        position and ask ``option_lifecycle.uncovered_short_calls`` about what is left. Empty
        is the only acceptable answer, and it is the answer for a complete flatten by
        construction — everything nets to zero, and a set with no held legs has no naked one.

        The option RIGHT comes off the transaction's order rows, because ``held_qty`` is a
        bare ``{symbol: qty}`` map. A contract whose right cannot be read is left out of the
        check rather than guessed at: this is a refusal gate, and refusing a legitimate close
        on an unreadable row would strand the position it is trying to protect.
        """
        from ba2_common.core.option_lifecycle import LifecycleLeg, uncovered_short_calls

        remaining = dict(held_qty)
        for leg in legs:
            # CONTRACTS, not structures: ``held_qty`` counts contracts, while a closing leg
            # carries a per-structure RATIO. Multiplying by the parent quantity is what makes
            # a 5-lot PMCC net to zero instead of to -4 short calls.
            delta = float(leg.ratio_qty or 1) * float(quantity)
            if leg.side == OrderDirection.SELL:
                delta = -delta
            remaining[leg.contract_symbol] = remaining.get(leg.contract_symbol, 0.0) + delta
        rights = {}
        for row in txn_orders:
            if row.contract_symbol not in rights and row.option_type is not None:
                rights[row.contract_symbol] = row.option_type
        return uncovered_short_calls(
            LifecycleLeg(contract_symbol=symbol, net_qty=qty, option_type=rights[symbol])
            for symbol, qty in sorted(remaining.items()) if symbol in rights)

    def _safe_option_quote(self, contract_symbol: str):
        try:
            return self.account.get_option_quote(contract_symbol)
        except Exception as e:
            absorb_if_benign(e, InstanceNotFound)
            logger.debug(f"get_option_quote failed for {contract_symbol}: {e}")
            return None

    def get_description(self) -> str:
        return f"Close option position for {self.instrument_name}"


def create_action(action_type: ExpertActionType, instrument_name: str, account: AccountInterface,
                 order_recommendation: OrderRecommendation, existing_order: Optional[TradingOrder] = None,
                 expert_recommendation: Optional[ExpertRecommendation] = None,
                 **kwargs) -> TradeAction:
    """
    Factory function to create appropriate action based on action type.
    
    Args:
        action_type: Type of action to create
        instrument_name: Instrument name
        account: Account interface
        order_recommendation: Trade recommendation
        existing_order: Optional existing order
        expert_recommendation: Optional expert recommendation for linking
        **kwargs: Additional arguments for specific action types
        
    Returns:
        Appropriate TradeAction instance
    """
    action_map = {
        ExpertActionType.SELL: SellAction,
        ExpertActionType.BUY: BuyAction,
        ExpertActionType.CLOSE: CloseAction,
        ExpertActionType.ADJUST_TAKE_PROFIT: AdjustTakeProfitAction,
        ExpertActionType.ADJUST_STOP_LOSS: AdjustStopLossAction,
        ExpertActionType.INCREASE_INSTRUMENT_SHARE: IncreaseInstrumentShareAction,
        ExpertActionType.DECREASE_INSTRUMENT_SHARE: DecreaseInstrumentShareAction,
        ExpertActionType.BUY_CALL: BuyCallAction,
        ExpertActionType.OPEN_BULL_CALL_SPREAD: OpenBullCallSpreadAction,
        ExpertActionType.SELL_COVERED_CALL: SellCoveredCallAction,
        ExpertActionType.BUY_PUT: BuyPutAction,
        ExpertActionType.OPEN_BEAR_PUT_SPREAD: OpenBearPutSpreadAction,
        ExpertActionType.BUY_PROTECTIVE_PUT: BuyProtectivePutAction,
        ExpertActionType.SELL_CASH_SECURED_PUT: SellCashSecuredPutAction,
        ExpertActionType.OPEN_BEAR_CALL_SPREAD: OpenBearCallSpreadAction,
        ExpertActionType.OPEN_BULL_PUT_SPREAD: OpenBullPutSpreadAction,
        ExpertActionType.OPEN_STRADDLE: OpenStraddleAction,
        ExpertActionType.OPEN_STRANGLE: OpenStrangleAction,
        ExpertActionType.OPEN_SHORT_STRADDLE: OpenShortStraddleAction,
        ExpertActionType.OPEN_SHORT_STRANGLE: OpenShortStrangleAction,
        ExpertActionType.OPEN_IRON_CONDOR: OpenIronCondorAction,
        ExpertActionType.OPEN_JADE_LIZARD: OpenJadeLizardAction,
        ExpertActionType.OPEN_CALL_BUTTERFLY: OpenCallButterflyAction,
        ExpertActionType.OPEN_PUT_RATIO_SPREAD: OpenPutRatioSpreadAction,
        ExpertActionType.OPEN_CALL_BACKSPREAD: OpenCallBackspreadAction,
        ExpertActionType.OPEN_PUT_BACKSPREAD: OpenPutBackspreadAction,
        ExpertActionType.OPEN_PMCC: OpenPMCCAction,
        ExpertActionType.ROLL_PMCC_SHORT: RollPMCCShortAction,
        ExpertActionType.ROLL_SHORT_PUT_OUT: RollShortPutOutAction,
        ExpertActionType.ROLL_SHORT_PUT_UP: RollShortPutUpAction,
        ExpertActionType.CLOSE_OPTION: CloseOptionAction,
    }
    
    action_class = action_map.get(action_type)
    if not action_class:
        raise ValueError(f"Unknown action type: {action_type}")
    
    # Create action with appropriate arguments
    # All actions need expert_recommendation for TradeActionResult linking
    return action_class(instrument_name, account, order_recommendation, existing_order, expert_recommendation, **kwargs)


# TODO: Implement sequence management for complex trading scenarios
# 
# SEQUENCE MANAGEMENT TODO LIST:
# 
# 1. **Order Sequence Manager**: Create a class to manage sequences of dependent actions
#    - Queue multiple actions that need to be executed in order
#    - Wait for order fulfillment before executing next action
#    - Handle partial fills and order rejections
#    - Retry logic for failed actions
# 
# 2. **Order Status Monitoring**: Implement order status tracking
#    - Periodically check order status from broker
#    - Update database records with current status
#    - Trigger next action in sequence when order is filled
#    - Handle timeout scenarios for unfilled orders
# 
# 3. **Bracket Order Support**: Handle complex order types
#    - When opening new position, automatically set TP and SL
#    - Manage OCO (One-Cancels-Other) relationships
#    - Handle order modifications and cancellations
# 
# 4. **Risk Management Integration**: 
#    - Check risk limits before executing each action
#    - Calculate position sizes based on risk parameters
#    - Validate that new orders don't exceed account limits
#    - Emergency stop-loss triggers
# 
# 5. **Event-Driven Architecture**:
#    - Listen for order fill events from broker
#    - Trigger follow-up actions based on order status changes
#    - Handle market data events that might affect pending actions
#    - Integration with job queue system for async processing
# 
# 6. **Error Handling and Recovery**:
#    - Rollback mechanisms for failed sequences
#    - Alert system for critical failures
#    - Manual intervention capabilities
#    - Logging and audit trail for all actions
# 
# 7. **Performance Optimization**:
#    - Batch order submissions where possible
#    - Rate limiting to respect broker API limits
#    - Caching of market data and account information
#    - Efficient database queries for order history
# 
# Example usage scenarios that need sequence management:
# 
# Scenario 1: Open new position with TP/SL
# 1. Submit market buy order
# 2. Wait for fill confirmation
# 3. Create take profit limit order
# 4. Create stop loss order
# 5. Link all orders in database
# 
# Scenario 2: Scale into position
# 1. Submit initial buy order (25% of target position)
# 2. Wait for favorable price movement
# 3. Submit second buy order (25% more)
# 4. Continue until full position is built
# 5. Set TP/SL based on average entry price
# 
# Scenario 3: Dynamic stop loss adjustment
# 1. Monitor position P&L
# 2. When profit reaches certain threshold, move SL to breakeven
# 3. Continue trailing stop as position becomes more profitable
# 4. Handle rapid price movements and ensure orders are updated
# 
# Implementation approach:
# - Use async/await pattern for non-blocking execution
# - Integrate with existing WorkerQueue system
# - Store sequence state in database for persistence
# - Use event-driven callbacks for order status updates
# - Implement timeout and retry mechanisms
# - Add comprehensive logging for debugging and auditing
