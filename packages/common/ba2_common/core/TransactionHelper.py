"""
TransactionHelper provides business logic for managing transactions and their related orders.

This class handles:
- Adjusting transaction quantity and syncing all related orders
- Managing TP/SL order creation and updates
- Ensuring entry orders and dependent orders stay in sync
- Partial close and add-to-position with proper TP/SL order sequencing

Separates business logic from data models following clean architecture principles.
"""

import re
from typing import Optional, List, Dict, Any, TYPE_CHECKING
from datetime import datetime, timezone
from sqlmodel import Session, select

from ba2_common.core.models import Transaction, TradingOrder
from ba2_common.core.types import (
    AssetClass, OrderStatus, OrderDirection, OrderType, TransactionStatus)
from ba2_common.core.db import get_db, update_instance, add_instance, get_instance
from ba2_common.logger import logger

#: Statuses on an order handed back by ``AccountInterface.submit_order`` that mean
#: the broker is NOT working it. WASHTRADE_LOCKED is in here deliberately: that
#: order is PENDING at OUR end, the gate held it back, and nothing was sent.
_SUBMISSION_DEAD_STATUSES = frozenset(
    OrderStatus.get_terminal_statuses() | {OrderStatus.WASHTRADE_LOCKED})

#: The comment the live TP/SL writers stamp on a protective order:
#: ``AlpacaAccount._generate_tpsl_comment`` -> ``<ts>-TP-[``, ``<ts>-SL-[``, ``<ts>-TPSL-[``,
#: and the OCO leg rows ``<ts>-OCO-TP-[``, ``<ts>-OCO-SL-[``, ``<ts>-OCO-LEG-[``. Anchored on the
#: timestamp digit so free text that merely mentions "TP" or "SL" never matches.
_PROTECTIVE_COMMENT_RE = re.compile(r"\d-(?:OCO-(?:TP|SL|LEG)|TPSL|TP|SL)-\[")

if TYPE_CHECKING:
    from ba2_common.core.interfaces.AccountInterface import AccountInterface


class TransactionHelper:
    """Helper class for transaction-related business logic."""

    @staticmethod
    def validate_tp_sl_prices(side: OrderDirection,
                              tp_price: Optional[float],
                              sl_price: Optional[float],
                              reference_price: Optional[float] = None) -> tuple:
        """Direction-aware sanity check for (manual) TP/SL prices. Pure function.

        Catches inverted values before they reach the broker (Alpaca rejects a
        sell-side OCO with ``take_profit.limit_price <= stop_loss.stop_price``,
        error 42210000 — and the inverse for shorts).

        Rules (only applied to the values that are provided):
        - LONG (BUY):  TP must be above SL; vs the reference price (current or
          entry): TP above it, SL below it.
        - SHORT (SELL): mirrored — TP below SL; TP below the reference, SL above.

        Args:
            side: transaction direction (BUY = long, SELL = short).
            tp_price / sl_price: the candidate values (None = not being set).
            reference_price: current price (preferred) or entry price; when None
                only the TP-vs-SL ordering is checked.

        Returns:
            (True, "") when valid, else (False, "human-readable reason").
        """
        tp = float(tp_price) if tp_price else None
        sl = float(sl_price) if sl_price else None
        ref = float(reference_price) if reference_price else None
        if tp is None and sl is None:
            return True, ""

        is_long = side == OrderDirection.BUY
        direction = "long" if is_long else "short"

        if tp is not None and sl is not None:
            if is_long and tp <= sl:
                return False, (f"Invalid TP/SL for a {direction} position: take-profit ({tp:g}) must be "
                               f"ABOVE stop-loss ({sl:g}) — the values look swapped")
            if not is_long and tp >= sl:
                return False, (f"Invalid TP/SL for a {direction} position: take-profit ({tp:g}) must be "
                               f"BELOW stop-loss ({sl:g}) — the values look swapped")

        if ref is not None:
            if tp is not None:
                if is_long and tp <= ref:
                    return False, (f"Take-profit {tp:g} is at/below the {direction} position's price "
                                   f"({ref:g}) — it would fill immediately; expected a value above it")
                if not is_long and tp >= ref:
                    return False, (f"Take-profit {tp:g} is at/above the {direction} position's price "
                                   f"({ref:g}) — it would fill immediately; expected a value below it")
            if sl is not None:
                if is_long and sl >= ref:
                    return False, (f"Stop-loss {sl:g} is at/above the {direction} position's price "
                                   f"({ref:g}) — it would trigger immediately; expected a value below it")
                if not is_long and sl <= ref:
                    return False, (f"Stop-loss {sl:g} is at/below the {direction} position's price "
                                   f"({ref:g}) — it would trigger immediately; expected a value above it")

        return True, ""

    @staticmethod
    def reconcile_canceled_partial_fill(order: TradingOrder) -> bool:
        """Fold a canceled-but-partially-filled CLOSING order back into its transaction.

        A cancel-and-replace (e.g. a TP/SL rebase) can race a live fill: the broker
        executes part of the order before honoring the cancel, leaving the order
        CANCELED with ``filled_qty > 0``. Those shares are genuinely sold/bought at
        the broker, but nothing used to reduce the transaction — producing the
        "Quantity Mismatch" warning (broker < sum of open transactions).

        Conditions (all must hold, otherwise no-op):
        - order.status is CANCELED with filled_qty > 0
        - order belongs to an OPENED transaction and is a CLOSING order
          (side opposite to the transaction side)
        - not already reconciled (idempotent via ``order.data['partial_fill_reconciled']``)

        Effect (audit note in meta_data either way):
        - partial (filled < quantity): transaction.quantity -= filled_qty; inactive
          dependent TP/SL orders are resized to the remainder. The trim's own P&L is
          not booked (known limitation).
        - fully consumed: closed via ``close_transaction_with_logging`` at the order's
          average fill price (``open_price``), quantity kept at the consumed size so the
          realised P&L is measured; unsent dependents are retired (CLOSED). With no
          average fill price it is NOT closed: an ERROR is logged and False returned
          without the idempotency flag, so a later refresh can complete it.

        Returns True when a reconciliation was applied.
        """
        order_id = order.id
        try:
            with Session(get_db().bind) as session:
                # The caller's instance may be detached — work on a fresh row.
                db_order = session.get(TradingOrder, order_id)
                if db_order is None or db_order.status != OrderStatus.CANCELED:
                    return False
                filled = float(db_order.filled_qty or 0)
                if filled <= 0 or not db_order.transaction_id:
                    return False
                if (db_order.data or {}).get("partial_fill_reconciled"):
                    return False

                txn = session.get(Transaction, db_order.transaction_id)
                if txn is None or txn.status != TransactionStatus.OPENED:
                    return False
                if txn.side is None or db_order.side == txn.side:
                    # Entry-side partial cancel is a different case (position smaller
                    # than recorded entry) — out of scope here.
                    return False

                old_qty = float(txn.quantity or 0)
                new_qty = max(0.0, old_qty - filled)
                consumes_position = new_qty <= 0
                symbol, txn_id = db_order.symbol, txn.id

                if consumes_position:
                    # The close price of a CLOSED transaction is what its realised P&L is
                    # booked at, so only the order's real average fill price may become it.
                    # A stop/limit price never traded. Leave everything untouched (no
                    # idempotency flag) so a later refresh carrying the fill price completes it.
                    if db_order.open_price is None:
                        logger.error(
                            f"reconcile_canceled_partial_fill: order {order_id} ({symbol}) filled "
                            f"{filled} before cancel, consuming transaction {txn_id} "
                            f"(qty {old_qty}), but carries no average fill price; NOT closing "
                            f"the transaction at an invented price. It stays OPENED until a "
                            f"refresh supplies the fill price.")
                        return False
                    fill_price = db_order.open_price
                else:
                    # Audit note only: a partial reduction books no close price.
                    fill_price = db_order.open_price or db_order.stop_price or db_order.limit_price

                meta = dict(txn.meta_data or {})
                notes = list(meta.get("partial_fill_reconciliations") or [])
                notes.append({
                    "date": datetime.now(timezone.utc).isoformat(),
                    "order_id": order_id,
                    "filled_qty": filled,
                    "fill_price": fill_price,
                    "qty_before": old_qty,
                    "qty_after": new_qty,
                    "reason": "order canceled after partial fill (cancel/replace race)",
                })
                meta["partial_fill_reconciliations"] = notes
                txn.meta_data = meta

                if consumes_position:
                    # quantity is KEPT at the size this fill consumed, as every other
                    # close keeps it (refresh_transactions never writes a flat 0 back):
                    # calculate_transaction_pnl multiplies by it, so zeroing it booked the
                    # close at P&L 0.0. Closed through the shared helper for the standard
                    # status/close_date/activity-log bookkeeping (it does not commit).
                    # Earlier partial exits belong to the result too; fills that do not balance
                    # leave the price above.
                    txn.close_price = fill_price
                    from ba2_common.core.closed_prices import book_closed_fills
                    book_closed_fills(txn, session.exec(select(TradingOrder).where(
                        TradingOrder.transaction_id == txn.id)).all())
                    from ba2_common.core.utils import close_transaction_with_logging
                    close_transaction_with_logging(
                        transaction=txn,
                        account_id=db_order.account_id,
                        close_reason="partial fill on canceled order consumed position",
                        session=session,
                        additional_data={"order_id": order_id, "filled_qty": filled},
                    )
                else:
                    txn.quantity = new_qty
                session.add(txn)

                # Resync still-inactive dependent TP/SL orders (PENDING/WAITING_TRIGGER,
                # not deliberately-partial ones) so they can't oversell the remainder.
                dependents = session.exec(select(TradingOrder).where(
                    TradingOrder.transaction_id == txn.id,
                    TradingOrder.id != order_id,
                )).all()
                for dep in dependents:
                    if dep.depends_on_order is None:
                        continue
                    if consumes_position:
                        # Nothing is left to protect or sell: retire every never-sent
                        # dependent (fixed_quantity ones too) the way
                        # AccountInterface.close_transaction retires unsent orders.
                        if dep.status in OrderStatus.get_unsent_statuses():
                            logger.info(
                                f"reconcile_canceled_partial_fill: closing unsent dependent "
                                f"order {dep.id} ({dep.status.value}); transaction {txn_id} "
                                f"position consumed")
                            dep.status = OrderStatus.CLOSED
                            session.add(dep)
                        continue
                    if (dep.data or {}).get("fixed_quantity"):
                        continue
                    if dep.status in (OrderStatus.PENDING, OrderStatus.WAITING_TRIGGER) and dep.quantity:
                        if float(dep.quantity) > new_qty:
                            logger.info(
                                f"reconcile_canceled_partial_fill: resizing dependent order "
                                f"{dep.id} {dep.quantity} -> {new_qty}")
                            dep.quantity = new_qty
                            session.add(dep)

                # Idempotency flag on the canceled order
                odata = dict(db_order.data or {})
                odata["partial_fill_reconciled"] = True
                db_order.data = odata
                session.add(db_order)

                session.commit()

            logger.warning(
                f"Reconciled canceled partial fill: order {order_id} ({symbol}) filled "
                f"{filled} before cancel; transaction {txn_id} qty {old_qty} -> {new_qty}"
                + (f" (transaction CLOSED at {fill_price})" if consumes_position else ""))
            return True

        except Exception as e:
            logger.error(f"Error reconciling canceled partial fill for order {order_id}: {e}", exc_info=True)
            return False

    @staticmethod
    def adjust_qty(
        transaction: Transaction,
        new_quantity: float,
        session: Optional[Session] = None
    ) -> bool:
        """
        Adjust the quantity of a transaction and automatically update all related orders.
        
        This method handles:
        1. Updating the transaction's quantity
        2. Updating the entry order's quantity
        3. Updating all dependent TP/SL orders' quantities to match new entry quantity
        4. Ensuring WAITING_TRIGGER TP/SL orders don't get submitted with qty=0
        
        This ensures all orders stay in sync and prevents invalid TP/SL orders from being submitted.
        
        Args:
            transaction: The transaction to adjust
            new_quantity: New quantity for the transaction
            session: Optional database session (creates new one if not provided)
        
        Returns:
            bool: True if adjustment succeeded, False otherwise
        """
        close_session = False
        if session is None:
            session = Session(get_db().bind)
            close_session = True
        
        try:
            # Validate new quantity
            if new_quantity is None or new_quantity < 0:
                logger.error(f"Cannot adjust transaction {transaction.id} quantity: invalid value {new_quantity}")
                return False
            
            logger.info(f"Adjusting transaction {transaction.id} quantity from {transaction.quantity} to {new_quantity}")
            
            # Update transaction quantity with abs() safety
            if new_quantity < 0:
                logger.error(
                    f"NEGATIVE QUANTITY DETECTED in adjust_transaction_quantity: {new_quantity}"
                )
            transaction.quantity = abs(float(new_quantity))
            
            # Find all orders for this transaction
            statement = select(TradingOrder).where(
                TradingOrder.transaction_id == transaction.id
            )
            orders = session.exec(statement).all()
            
            # Separate into entry orders and dependent orders
            entry_order = None
            dependent_orders = []
            
            for order in orders:
                if order.depends_on_order is None and order.status not in OrderStatus.get_terminal_statuses():
                    # This is an active entry order (no dependencies)
                    entry_order = order
                elif order.depends_on_order is not None:
                    # This is a dependent order (TP/SL)
                    dependent_orders.append(order)
            
            # Update entry order quantity
            if entry_order:
                old_qty = entry_order.quantity
                entry_order.quantity = new_quantity
                session.add(entry_order)
                logger.debug(f"Updated entry order {entry_order.id} quantity from {old_qty} to {new_quantity}")
            
            # Update all dependent orders (TP/SL)
            for dep_order in dependent_orders:
                old_qty = dep_order.quantity

                # Partial-exit orders (e.g. PennyMomentum stepped take-profit) carry a
                # deliberate quantity smaller than the position. Never resize them.
                if dep_order.data and dep_order.data.get("fixed_quantity"):
                    logger.debug(
                        f"Skipped dependent order {dep_order.id} (fixed_quantity, "
                        f"keeping qty={dep_order.quantity})"
                    )
                    continue

                # For WAITING_TRIGGER orders, only set qty once entry order is filled
                if dep_order.status == OrderStatus.WAITING_TRIGGER:
                    if entry_order and entry_order.status in OrderStatus.get_executed_statuses():
                        # Entry is filled, now set qty and mark for submission
                        dep_order.quantity = new_quantity
                        logger.debug(
                            f"Updated dependent order {dep_order.id} (WAITING_TRIGGER) quantity from {old_qty} to {new_quantity}, "
                            f"ready for submission"
                        )
                    else:
                        # Entry still pending, keep qty at current value or 0
                        logger.debug(
                            f"Dependent order {dep_order.id} (WAITING_TRIGGER) keeping qty={dep_order.quantity} "
                            f"(entry not yet filled)"
                        )
                elif dep_order.status == OrderStatus.PENDING:
                    # PENDING dependent orders get the new quantity
                    dep_order.quantity = new_quantity
                    logger.debug(f"Updated dependent order {dep_order.id} (PENDING) quantity from {old_qty} to {new_quantity}")
                else:
                    # Already at broker or terminal - don't change
                    logger.debug(f"Skipped dependent order {dep_order.id} (status: {dep_order.status})")
                
                session.add(dep_order)
            
            # Commit all changes
            session.commit()
            logger.info(
                f"Successfully adjusted transaction {transaction.id}: qty={new_quantity}, "
                f"updated {1 if entry_order else 0} entry order, {len(dependent_orders)} dependent orders"
            )
            return True
            
        except Exception as e:
            logger.error(f"Error adjusting transaction {transaction.id} quantity: {e}", exc_info=True)
            session.rollback()
            return False
        finally:
            if close_session:
                session.close()
    
    @staticmethod
    def get_entry_order(transaction: Transaction, session: Optional[Session] = None) -> Optional[TradingOrder]:
        """
        Get the entry order (MARKET/LIMIT order without dependencies) for a transaction.
        
        Args:
            transaction: The transaction to find entry order for
            session: Optional database session
        
        Returns:
            TradingOrder: The entry order if found, None otherwise
        """
        from ba2_common.core.trade_store import orders_where
        matches = orders_where(
            transaction_id=transaction.id, depends_on_order=None,
            not_statuses=OrderStatus.get_terminal_statuses(), session=session)
        return matches[0] if matches else None
    
    @staticmethod
    def is_resting_protection(order: TradingOrder) -> bool:
        """True if ``order`` is the position's own TP/SL protection, never a close of it.

        Meant for the transaction's ROOT rows (``depends_on_order IS NULL``); a dependent row
        is already set apart by its ``depends_on_order``. Live writes protection at the root in
        three shapes, and none of them is a close someone submitted:

        * a LEG of a composite order (``parent_order_id`` set): Alpaca's OCO TP/SL legs
          (the stop leg is typically ``HELD``) and the per-contract legs of a multi-leg option
          structure. A leg is not an order of its own: its parent carries the status;
        * a bracket container, ``order_type`` OCO/OTO (``_create_broker_oco_order`` places
          one with no ``depends_on_order`` once the entry has filled);
        * a standalone TP or SL placed once the entry has filled
          (``_create_broker_tp_order`` / ``_create_broker_sl_order``), recognised by the
          comment its writer stamps: ``<ts>-TP-[`` / ``<ts>-SL-[`` / ``<ts>-TPSL-[``, or an
          OCO leg's ``<ts>-OCO-TP|SL|LEG-[`` (older leg rows lack ``parent_order_id``).

        Never a MARKET order: see the check below.

        NOT ``data["sl_percent_target"]``: the ENTRY carries that key too (its safeguard
        stop), and reading the entry as protection would promote a real close to "entry"
        and let a second close through (measured on prod transaction 238 and 46 dev rows).

        The backtest writes none of these at the root: its TP/SL live on the transaction and
        a bracket close is synthesised filled with ``depends_on_order`` set.
        """
        if order.parent_order_id is not None:
            return True
        if order.order_type in (OrderType.OCO, OrderType.OTO):
            return True
        # A MARKET order is a close, whatever its comment says. A stop rejected as already
        # breached is re-sent as MARKET on the SAME row and keeps its ``<ts>-SL-[`` comment
        # (``AccountInterface._handle_order_submit_error``): that row is a full-size market
        # sell, and reading it as resting protection would let a second close through.
        if order.order_type == OrderType.MARKET:
            return False
        return bool(order.comment) and _PROTECTIVE_COMMENT_RE.search(order.comment) is not None

    @staticmethod
    def post_fill_position_quantity(transaction: Transaction, entry_side: OrderDirection,
                                    orders: List[TradingOrder]) -> float:
        """The position this transaction will hold once its WORKING non-protection orders fill.

        What a protective exit must cover. ``transaction.quantity`` is not it: that is the sum
        of the entry-side orders ever sent (``_recalculate_transaction_quantity``), so a trim
        never lowers it, and an add raises it before the add has filled. This is:

            net filled quantity (every executed order, and the partial fill of a CANCELED/EXPIRED one; BUY +, SELL -)
          + the unfilled remainder of every working order that is NOT resting protection
            (an add, a trim, a close someone submitted), signed the same way

        expressed in the direction of the position (a long is positive, and so is a short's
        size). Protection is excluded because it does not move the position until it fires,
        and a triggered leg is already in the executed sum.

        RAISES ``ValueError`` when an executed order carries no ``filled_qty``: the size is
        then unmeasurable, and a stop sized on a guess reserves the wrong number of shares.

        ``orders``: the transaction's orders (any status).
        """
        executed = OrderStatus.get_executed_statuses()
        terminal = OrderStatus.get_terminal_statuses()
        working = (OrderStatus.get_unfilled_statuses() | OrderStatus.get_unsent_statuses()
                   | {OrderStatus.PARTIALLY_FILLED})
        net = 0.0
        for order in orders:
            sign = 1.0 if order.side == OrderDirection.BUY else -1.0
            if order.status in executed:
                if order.filled_qty is None:
                    raise ValueError(
                        f"transaction {transaction.id}: order {order.id} is {order.status} with "
                        f"no filled_qty -- the position size is unmeasurable")
                net += sign * float(order.filled_qty)
            elif order.status in terminal and order.filled_qty:
                # CANCELED/EXPIRED after a PARTIAL fill: those shares traded (dev 2026-11-10
                # NVDA txn 95, PRG 2026-10-28). Skipping them sized the replacement stop on the
                # pre-fill position and the broker refused it. Same rule as
                # Transaction.get_current_open_qty.
                net += sign * float(order.filled_qty)
            if order.status in working and not TransactionHelper.is_resting_protection(order):
                if order.quantity is None or (order.status == OrderStatus.PARTIALLY_FILLED
                                              and order.filled_qty is None):
                    raise ValueError(
                        f"transaction {transaction.id}: working order {order.id} "
                        f"({order.status}) has quantity={order.quantity}, "
                        f"filled_qty={order.filled_qty} -- the position size is unmeasurable")
                # An order that has not started filling carries no filled_qty: all of it is
                # still to come.
                remaining = float(order.quantity)
                if order.filled_qty is not None:
                    remaining -= float(order.filled_qty)
                if remaining > 0:
                    net += sign * remaining
        return net if entry_side == OrderDirection.BUY else -net

    @staticmethod
    def tpsl_comment(kind: str, account_id: Optional[int], transaction_id: Optional[int],
                     parent_order_id: Optional[int], note: Optional[str] = None) -> str:
        """The comment every TP/SL writer stamps: ``<ts>-<kind>-[ACC:a/TR:t/PORD:p]``.

        ``kind`` is TP, SL or TPSL (an OCO). The mark is what ``is_resting_protection``
        recognises on a root row, so a writer that stamps anything else leaves its resting
        leg looking like a pending close. ``note`` (free text, e.g. what the leg replaces) is
        appended after the mark.
        """
        if kind not in ("TP", "SL", "TPSL"):
            raise ValueError(f"tpsl_comment kind must be TP, SL or TPSL, got {kind!r}")
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        mark = f"{timestamp}-{kind}-[ACC:{account_id}/TR:{transaction_id}/PORD:{parent_order_id}]"
        return f"{mark} {note}" if note else mark

    @staticmethod
    def pending_closing_orders(root_orders: List[TradingOrder]) -> List[TradingOrder]:
        """The transaction's closing orders that are still WORKING, oldest first.

        ``root_orders`` are the transaction's ``depends_on_order IS NULL`` rows. A pending
        closing order is one that
          * is not resting protection (``is_resting_protection``): a TP/SL leg, bracket or
            standalone TP/SL guards the position, it is not a close anyone submitted;
          * is not the entry, i.e. the oldest remaining root order (ordered by UTC-normalised
            ``created_at``, then id: naive and aware timestamps both come back from SQLite);
          * is neither terminal nor FILLED. PARTIALLY_FILLED counts as pending: the rest of
            the close is still working.

        So: a submitted close / reduce / sell that has not resolved, or the net-only parent
        of a multi-leg option close. A missing ``created_at`` sorts first (as the entry).
        """
        if len(root_orders) <= 1:  # just the entry: the backtest's hot path, per bar
            return []
        from ba2_common.core.utils import as_utc_key

        candidates = [o for o in root_orders if not TransactionHelper.is_resting_protection(o)]
        if len(candidates) <= 1:
            return []
        candidates.sort(key=lambda o: (as_utc_key(o.created_at, default=datetime.min), o.id or 0))
        # get_terminal_statuses() deliberately excludes FILLED (tracked as "executed"); a
        # FILLED close has resolved and must not read as still pending.
        resolved = OrderStatus.get_terminal_statuses() | {OrderStatus.FILLED}
        return [o for o in candidates[1:] if o.status not in resolved]

    @staticmethod
    def is_tpsl_order(order: TradingOrder) -> bool:
        """
        Check if an order is a TP/SL order.
        
        TP/SL orders are identified by:
        1. Having depends_on_order set (depends on entry order)
        2. OR having order_type = OCO/OTO
        3. OR having "OCO-" in the comment
        
        Args:
            order: The order to check
        
        Returns:
            bool: True if this is a TP/SL order
        """
        if order.depends_on_order is not None:
            return True
        
        if order.order_type in [OrderType.OCO, OrderType.OTO]:
            return True
        
        if order.comment and "OCO-" in order.comment:
            return True
        
        return False
    
    @staticmethod
    def is_tp_order(order: TradingOrder, entry_direction: Optional[OrderDirection] = None) -> bool:
        """
        Check if an order is a Take Profit order.
        
        TP orders are identified by:
        - Being a TP/SL order (depends on entry)
        - Having a limit_price set (TP uses limit orders to take profit)
        - OR having 'tp' or 'take_profit' in the comment
        
        For OCO orders, checks if limit_price is set.
        
        Args:
            order: The order to check
            entry_direction: Optional entry direction to validate TP direction
        
        Returns:
            bool: True if this is a Take Profit order
        """
        if not TransactionHelper.is_tpsl_order(order):
            return False
        
        # Check comment for explicit TP indicator
        comment_lower = (order.comment or '').lower()
        if 'tp' in comment_lower or 'take_profit' in comment_lower or 'take profit' in comment_lower:
            return True
        
        # OCO orders have both TP (limit_price) and SL (stop_price)
        if order.order_type == OrderType.OCO:
            # For OCO, check if it has a limit_price (TP component)
            return order.limit_price is not None
        
        # Individual TP orders are LIMIT type orders with limit_price
        order_type_value = order.order_type.value.lower() if hasattr(order.order_type, 'value') else str(order.order_type).lower()
        if 'limit' in order_type_value and 'stop' not in order_type_value:
            return order.limit_price is not None
        
        # SELL_LIMIT or BUY_LIMIT types
        if order_type_value in ['sell_limit', 'buy_limit']:
            return order.limit_price is not None
        
        return False
    
    @staticmethod
    def is_sl_order(order: TradingOrder, entry_direction: Optional[OrderDirection] = None) -> bool:
        """
        Check if an order is a Stop Loss order.
        
        SL orders are identified by:
        - Being a TP/SL order (depends on entry)
        - Having a stop_price set (SL uses stop orders)
        - OR having 'sl' or 'stop_loss' in the comment
        
        For OCO orders, checks if stop_price is set.
        
        Args:
            order: The order to check
            entry_direction: Optional entry direction to validate SL direction
        
        Returns:
            bool: True if this is a Stop Loss order
        """
        if not TransactionHelper.is_tpsl_order(order):
            return False
        
        # Check comment for explicit SL indicator
        comment_lower = (order.comment or '').lower()
        if 'sl' in comment_lower or 'stop_loss' in comment_lower or 'stop loss' in comment_lower:
            return True
        
        # OCO orders have both TP (limit_price) and SL (stop_price)
        if order.order_type == OrderType.OCO:
            # For OCO, check if it has a stop_price (SL component)
            return order.stop_price is not None
        
        # Individual SL orders are STOP type orders with stop_price
        order_type_value = order.order_type.value.lower() if hasattr(order.order_type, 'value') else str(order.order_type).lower()
        if 'stop' in order_type_value and 'limit' not in order_type_value:
            return order.stop_price is not None
        
        # SELL_STOP or BUY_STOP types
        if order_type_value in ['sell_stop', 'buy_stop']:
            return order.stop_price is not None
        
        return False
    
    @staticmethod
    def get_tpsl_orders(
        transaction: Transaction,
        session: Optional[Session] = None,
        include_terminal: bool = False
    ) -> Dict[str, List[TradingOrder]]:
        """
        Get all TP/SL orders for a transaction, categorized by type.
        
        Args:
            transaction: The transaction to find TP/SL orders for
            session: Optional database session
            include_terminal: If True, include orders in terminal states (CANCELED, etc.)
        
        Returns:
            Dict with keys:
            - 'tp': List of Take Profit orders
            - 'sl': List of Stop Loss orders
            - 'oco': List of OCO orders (contain both TP and SL)
            - 'all': All TP/SL orders combined
        """
        close_session = False
        if session is None:
            session = Session(get_db().bind)
            close_session = True
        
        try:
            # Get all orders for transaction
            statement = select(TradingOrder).where(
                TradingOrder.transaction_id == transaction.id
            )
            if not include_terminal:
                statement = statement.where(
                    TradingOrder.status.notin_(OrderStatus.get_terminal_statuses())
                )
            
            all_orders = list(session.exec(statement).all())
            
            result = {
                'tp': [],
                'sl': [],
                'oco': [],
                'all': []
            }
            
            for order in all_orders:
                if not TransactionHelper.is_tpsl_order(order):
                    continue
                
                result['all'].append(order)
                
                # OCO orders contain both TP and SL
                if order.order_type == OrderType.OCO:
                    result['oco'].append(order)
                    # Also add to tp/sl if they have the respective prices
                    if order.limit_price is not None:
                        result['tp'].append(order)
                    if order.stop_price is not None:
                        result['sl'].append(order)
                else:
                    # Individual orders
                    if TransactionHelper.is_tp_order(order):
                        result['tp'].append(order)
                    elif TransactionHelper.is_sl_order(order):
                        result['sl'].append(order)
            
            return result
        finally:
            if close_session:
                session.close()
    
    @staticmethod
    def get_active_tpsl_orders(
        transaction: Transaction,
        session: Optional[Session] = None
    ) -> List[TradingOrder]:
        """
        Get all active (non-terminal) TP/SL orders for a transaction.
        
        This is a convenience method that returns all active TP/SL orders
        regardless of whether they are TP, SL, or OCO.
        
        Args:
            transaction: The transaction to find TP/SL orders for
            session: Optional database session
        
        Returns:
            List[TradingOrder]: List of active TP/SL orders
        """
        result = TransactionHelper.get_tpsl_orders(
            transaction, session, include_terminal=False
        )
        return result['all']
    
    @staticmethod
    def get_tpsl_order_dicts(
        transaction: Transaction,
        session: Optional[Session] = None
    ) -> Dict[str, Optional[Dict[str, Any]]]:
        """
        Get TP and SL order info as dicts for use in position_data structures.

        Handles OCO orders (single order containing both TP limit_price and SL stop_price)
        as well as separate SELL_LIMIT/SELL_STOP (or BUY_LIMIT/BUY_STOP) orders.

        Returns:
            Dict with keys:
            - 'tp_order': dict with order_id, price, quantity, status — or None
            - 'sl_order': dict with order_id, price, quantity, status — or None
        """
        tpsl_orders = TransactionHelper.get_tpsl_orders(transaction, session, include_terminal=False)

        tp_order_dict = None
        sl_order_dict = None

        # OCO orders carry both prices in one order
        for order in tpsl_orders['oco']:
            if tp_order_dict is None and order.limit_price is not None:
                tp_order_dict = {
                    "order_id": order.id,
                    "price": order.limit_price,
                    "quantity": order.quantity,
                    "status": order.status.value
                }
            if sl_order_dict is None and order.stop_price is not None:
                sl_order_dict = {
                    "order_id": order.id,
                    "price": order.stop_price,
                    "quantity": order.quantity,
                    "status": order.status.value
                }

        # Fall back to individual TP orders
        if tp_order_dict is None:
            for order in tpsl_orders['tp']:
                if order.limit_price is not None:
                    tp_order_dict = {
                        "order_id": order.id,
                        "price": order.limit_price,
                        "quantity": order.quantity,
                        "status": order.status.value
                    }
                    break

        # Fall back to individual SL orders
        if sl_order_dict is None:
            for order in tpsl_orders['sl']:
                if order.stop_price is not None:
                    sl_order_dict = {
                        "order_id": order.id,
                        "price": order.stop_price,
                        "quantity": order.quantity,
                        "status": order.status.value
                    }
                    break

        return {"tp_order": tp_order_dict, "sl_order": sl_order_dict}

    @staticmethod
    def submission_was_refused(submitted_order) -> bool:
        """Did ``AccountInterface.submit_order`` fail to place this order?

        The adapter returning an OBJECT is not the same as the broker accepting
        the order, and returning None is not the same as raising:

        * ``None`` -- ``_handle_order_submit_error`` has already stamped the
          persisted row ERROR with the broker's own words and handed back None.
          Treating that as success is how a REFUSED add-to-position came to be
          reported as filled.
        * ``WASHTRADE_LOCKED`` -- the gate held the order at our end. It is
          PENDING in the database, nothing went out, and it is retried later.
        * any other terminal status with NOTHING filled -- the broker took it and
          killed it.

        A terminal status WITH a fill is NOT a refusal: a cancel that raced a
        partial execution really did move the position, and pretending otherwise
        loses shares that exist.

        Returns:
            bool: True when nothing is working at the broker as a result of this
            call.
        """
        if submitted_order is None:
            return True
        status = getattr(submitted_order, "status", None)
        if status == OrderStatus.WASHTRADE_LOCKED:
            return True
        if status in _SUBMISSION_DEAD_STATUSES:
            try:
                filled = float(getattr(submitted_order, "filled_qty", 0) or 0)
            except (TypeError, ValueError):
                filled = 0.0
            return filled <= 0
        return False

    @staticmethod
    def _mark_order_canceled(order_id: Optional[int], reason: str) -> None:
        """Kill an order chain we created and then could not arm.

        Leaving it PENDING/WAITING_TRIGGER would let it fire later, long after
        the caller has been told the adjustment failed -- the position would then
        shrink for no reason anybody can trace.
        """
        if not order_id:
            return
        try:
            order = get_instance(TradingOrder, order_id)
            if order is None:
                return
            order.status = OrderStatus.CANCELED
            order.comment = (f"{order.comment} | {reason}" if order.comment else reason)[:500]
            update_instance(order)
        except Exception as e:  # noqa: BLE001 -- must not mask the real failure
            logger.error(f"Could not cancel stranded order {order_id}: {e}", exc_info=True)

    @staticmethod
    def adjust_quantity_with_tpsl(
        account: "AccountInterface",
        transaction: Transaction,
        qty_change: float,
        tp_price: Optional[float] = None,
        sl_price: Optional[float] = None,
        expert_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Adjust transaction quantity with proper triggered order sequencing.
        
        This method handles Alpaca's "held_for_orders" constraint by creating triggered
        orders that execute in sequence based on status changes. The TradeManager
        processes WAITING_TRIGGER orders when their parent reaches the trigger status.
        
        **DECREASING QTY (partial close)**:
        1. Create WAITING_TRIGGER SELL order (triggered when TP/SL status == CANCELED)
        2. Cancel existing TP/SL orders (this triggers the SELL order to submit)
        3. Create WAITING_TRIGGER TP/SL orders (triggered when SELL order status == FILLED)
        
        **INCREASING QTY (add-to-position)**:
        1. Submit the add-to-position BUY order immediately
        2. Cancel existing TP/SL orders
        3. Create WAITING_TRIGGER TP/SL orders (triggered when old TP/SL status == CANCELED)
        
        The TradeManager's _check_all_waiting_trigger_orders() method monitors these
        orders and submits them when their trigger conditions are met.

        TWO REFUSALS LIVE HERE, both returned as ``{"success": False, ...}`` rather than
        raised (see each guard's comment): an OPTION transaction, which this method cannot
        resize at all, and a SELL trim that would take the account's holding below the
        shares pledged as cover for an open short call
        (``AccountInterface.cover_refusal_for_equity_sale``, shared with
        ``submit_close_order_for_transaction``). Both refuse before any order is created
        and before any protective leg is cancelled.

        Args:
            account: The AccountInterface instance to use for order operations
            transaction: The transaction to adjust
            qty_change: Quantity change (positive to add, negative to reduce)
            tp_price: Optional new take-profit price (uses existing if not provided)
            sl_price: Optional new stop-loss price (uses existing if not provided)
            expert_id: Optional expert ID for logging
        
        Returns:
            Dict with keys:
                - success: bool
                - message: str
                - orders_created: List of order IDs created
                - orders_canceled: List of order IDs canceled
        """
        result = {
            "success": False,
            "message": "",
            "orders_created": [],
            "orders_canceled": []
        }
        
        # Refused before the exits are cancelled (live only): the share count is from before a stock split nobody has settled.
        from ba2_common.core.stock_splits import is_owner_action, placed_by, split_questions
        undecided = {} if is_owner_action() else split_questions(account.id, [transaction.symbol])
        if undecided:
            result["message"] = f"Not adjusted: {undecided[transaction.symbol]}"
            logger.error(f"Quantity of transaction {transaction.id} ({transaction.symbol}) not changed by {qty_change:+g}: "
                         f"{undecided[transaction.symbol]}")
            return result

        try:
            # SEAM 1 / OPT-L3 — same defect as AccountInterface.submit_close_order_for_transaction:
            # this builds an EQUITY order from `transaction.symbol`, which for an option is the
            # UNDERLYING, sized in CONTRACTS. Refuse rather than route: routing would make the
            # generic equity path quietly become an option path, hiding the asset class one
            # layer further up, which is the defect being fixed.
            #
            # What it did before the guard, for a 2-contract position trimmed by 1: it persisted
            # `Order(symbol=AAPL, quantity=1.0, side=SELL, type=MARKET)` -- one SHARE of the
            # underlying, an instrument the account may not even hold -- armed a follow-on OCO
            # at the option's PREMIUM levels read as share prices (TP $5.20 / SL $1.10 against a
            # $150 spot, i.e. instantly marketable), wrote the transaction down to 1 as though
            # the trim had happened, and returned success=True.
            #
            # WHEN that equity order reaches the broker depends on which of two mutually
            # exclusive branches it takes, and neither is safe:
            #   * with a live protective leg, the close order is created WAITING_TRIGGER and the
            #     only broker traffic in-call is the CANCEL of the option's real TP/SL. The
            #     equity order goes out later, from TradeManager's trigger sweep -- so the
            #     option is stripped of its legs now and mis-hedged afterwards, with the
            #     replacement OCO armed on the underlying rather than on the contract.
            #   * with no live leg there is nothing to cancel, and the equity order is submitted
            #     straight out inside this call.
            # The false success is the worst of it either way: every caller here branches on
            # result["success"].
            #
            # This refuses with the method's own failure convention -- a result dict, never a
            # raise -- because that IS its contract: all four call sites index
            # result["success"] directly, and a raise could not reach any of them anyway, since
            # the whole body sits inside this try, whose `except Exception` at the bottom
            # flattens every raise into a generic "Error: ..." string that loses the reason.
            # (Both NiceGUI callers DO wrap their own handler bodies in try/except, so a missing
            # exception boundary is not the reason; what makes the dict right is that the
            # method provably cannot raise.)
            #
            # Placed ahead of the qty_change == 0 early return on purpose. That return reports
            # success, and "success" is never the right answer for an instrument this method
            # cannot resize at all.
            if transaction.asset_class == AssetClass.OPTION:
                result["message"] = (
                    f"Transaction {transaction.id} is an OPTION position (underlying "
                    f"{transaction.symbol}); adjust_quantity_with_tpsl builds an EQUITY order "
                    f"and cannot resize an option structure. No order was created. There is no "
                    f"option resize API: close the position with close_option_position() / the "
                    f"close_option action, then reopen it at the size you want."
                )
                logger.error(f"adjust_quantity_with_tpsl: {result['message']}")
                return result

            # Validate inputs
            if qty_change == 0:
                result["message"] = "Quantity change is zero, nothing to adjust"
                result["success"] = True
                return result
            
            # Get current transaction state
            current_qty = transaction.quantity or 0
            new_qty = current_qty + qty_change
            
            if new_qty < 0:
                result["message"] = f"Cannot reduce quantity by {abs(qty_change)}, current quantity is {current_qty}"
                return result
            
            # Get the instrument symbol
            symbol = transaction.symbol
            if not symbol:
                result["message"] = "Transaction has no symbol"
                return result
            
            # Get existing TP/SL orders using helper
            existing_tpsl_orders = TransactionHelper.get_active_tpsl_orders(transaction)
            
            # Determine direction based on transaction's entry direction
            with Session(get_db().bind) as session:
                # Get entry order to determine direction
                entry_order = TransactionHelper.get_entry_order(transaction, session)
                entry_order_id = entry_order.id if entry_order else None
                if entry_order:
                    entry_direction = entry_order.side
                else:
                    # Try to infer from existing orders
                    if existing_tpsl_orders:
                        # TP/SL orders have opposite direction to position
                        entry_direction = (OrderDirection.BUY 
                                         if existing_tpsl_orders[0].side == OrderDirection.SELL 
                                         else OrderDirection.SELL)
                    else:
                        result["message"] = "Cannot determine position direction"
                        return result
            
            # Get existing TP/SL prices if not provided
            if tp_price is None:
                tp_price = transaction.take_profit
            if sl_price is None:
                sl_price = transaction.stop_loss
            
            # Determine close direction (opposite of position)
            close_direction = OrderDirection.SELL if entry_direction == OrderDirection.BUY else OrderDirection.BUY
            
            if qty_change < 0:
                # ========== DECREASING QUANTITY (partial close) ==========
                # Flow: Create triggered SELL -> Cancel TP/SL (triggers SELL) -> Create triggered new TP/SL
                close_qty = abs(qty_change)
                
                if close_qty >= current_qty:
                    result["message"] = f"Cannot close {close_qty} shares, only have {current_qty}"
                    return result

                # SEAM 1 / OPT-L1, THE EXIT HALF — the TRIM is the other way these shares
                # leave. The close path has refused to sell pledged cover since Task 7, but
                # this method sells equity too and carried only the OPT-L3 asset-class
                # guard: a "set AAPL to 50%" allocation run reaches it through
                # ``portfolio_allocation_service._adjust_symbol`` and, measured on the
                # doubles, sold 50 of the 100 shares collateralising an open short call and
                # returned success=True. Half a cover is no cover.
                #
                # ONE shared decision (``AccountInterface.cover_refusal_for_equity_sale``),
                # not a second copy of the comparison: this seam being the one that never
                # got the check is itself the argument against writing it twice.
                #
                # Placed BEFORE anything is created or cancelled — the very next statement
                # persists the close order, and the step after it cancels the position's
                # real TP/SL at the broker. A refusal further down would leave the position
                # stripped of its protective legs on its way to being refused.
                #
                # Only on a SELL close: trimming a SHORT position BUYS shares back, which
                # can only ADD cover.
                #
                # NO ``except_transaction_id``, and that is the difference from the CLOSE
                # seam — the one exclusion the shared decision offers is wrong here. It
                # exists so a close being RETRIED does not refuse itself: a close disposes
                # of the WHOLE net open quantity, so its own staged row and the row it is
                # about to write are two readings of the SAME inventory. A TRIM is never a
                # retry of itself. Every trim writes an ADDITIONAL partial sale and writes
                # ``transaction.quantity`` DOWN, so the next trim measures its own slice
                # against the already-reduced size and knows nothing about the slice
                # before it. Excluding this transaction therefore hides exactly the rows
                # that make the difference: 150 held with 100 pledged, trimmed -50 twice,
                # admitted BOTH times (the second one saw working=0 instead of 50) and
                # committed 100 of the 150 shares to be sold — 50 left against a 100-share
                # pledge, i.e. NAKED, from the guard whose whole purpose is to prevent it.
                #
                # Step 2 below does not make that safe. It cancels
                # ``get_active_tpsl_orders``, whose business is TP/SL/OCO legs; a partial
                # close submitted with no protective leg to trigger off carries no
                # ``depends_on_order`` and is not in that list at all. (One that DID get a
                # trigger is swept up incidentally, because ``is_tpsl_order`` answers True
                # to any ``depends_on_order`` — a separate defect, pinned by
                # ``test_a_WAITING_TRIGGER_trim_CANCELS_the_previous_one__recorded_here``.
                # It cannot be leaned on here either way: this guard runs BEFORE step 2, so
                # at the moment of the decision the earlier sale is outstanding, and the
                # sweep cannot reach one that has already filled.)
                #
                # A result dict, never a raise, for this method's own stated reason (see
                # the OPT-L3 guard above): all four call sites index result["success"], and
                # the whole body sits inside a try whose handler would flatten a raise into
                # a generic "Error: ..." and lose the reason.
                if close_direction == OrderDirection.SELL:
                    refusal = account.cover_refusal_for_equity_sale(
                        symbol, close_qty,
                        action=(f"trimming transaction {transaction.id} by "
                                f"{close_qty:g} share(s)"),
                        except_transaction_id=None,
                        order_noun="order")
                    if refusal:
                        logger.error(f"adjust_quantity_with_tpsl: {refusal}")
                        result["message"] = refusal
                        return result

                remaining_qty = new_qty

                # Step 1: Create WAITING_TRIGGER partial close order
                # This order will be triggered when the first TP/SL order is CANCELED
                trigger_order_id = None
                if existing_tpsl_orders:
                    trigger_order_id = existing_tpsl_orders[0].id
                
                close_order = TradingOrder(
                    open_type=placed_by(),
                    transaction_id=transaction.id,
                    account_id=account.id,
                    symbol=symbol,
                    side=close_direction,
                    quantity=close_qty,
                    order_type=OrderType.MARKET,
                    status=OrderStatus.WAITING_TRIGGER if trigger_order_id else OrderStatus.PENDING,
                    depends_on_order=trigger_order_id,
                    depends_order_status_trigger=OrderStatus.CANCELED if trigger_order_id else None,
                    comment="Partial close order (triggered by TP/SL cancel)",
                    created_at=datetime.now(timezone.utc)
                )
                
                close_order_id = add_instance(close_order)
                result["orders_created"].append(close_order_id)
                logger.info(
                    f"Created partial close order {close_order_id} for {close_qty} shares; "
                    + (f"will trigger when order {trigger_order_id} is CANCELED"
                       if trigger_order_id else "submitting it directly (no TP/SL to trigger off)")
                )

                # Step 2: Cancel existing TP/SL orders (this will trigger the close order)
                for tpsl_order in existing_tpsl_orders:
                    try:
                        cancel_result = account.cancel_order(tpsl_order.id)
                        if cancel_result:
                            result["orders_canceled"].append(tpsl_order.id)
                            logger.info(f"Canceled TP/SL order {tpsl_order.id}")
                        else:
                            logger.warning(f"Failed to cancel TP/SL order {tpsl_order.id}")
                    except Exception as e:
                        logger.error(f"Error canceling TP/SL order {tpsl_order.id}: {e}", exc_info=True)

                # Step 2b: MAKE SURE THE SELL ACTUALLY HAPPENS.
                #
                # The close order above only ever reaches the broker by one of two
                # routes, and both of them can be absent:
                #
                #  * WAITING_TRIGGER on `trigger_order_id` reaching CANCELED --
                #    TradeManager._check_all_waiting_trigger_orders submits it then.
                #    If the cancel of that ONE order was refused, the trigger can
                #    never fire and the order waits forever.
                #  * ...and when there is no TP/SL leg at all (the DEFAULT for a
                #    position opened without protective legs) the order is created
                #    PENDING, which NOTHING submits -- TradeManager's PENDING sweep
                #    DELETES such rows.
                #
                # Either way the caller used to be told the trim succeeded and the
                # transaction was written down to a size the account never reached.
                if trigger_order_id is None:
                    fresh_close = get_instance(TradingOrder, close_order_id)
                    try:
                        submitted_close = account.submit_order(fresh_close, is_closing_order=True)
                    except Exception as e:
                        logger.error(
                            f"Error submitting partial close order {close_order_id}: {e}",
                            exc_info=True)
                        TransactionHelper._mark_order_canceled(
                            close_order_id, "partial close submission raised")
                        result["message"] = f"Failed to submit partial close order: {str(e)}"
                        return result
                    if TransactionHelper.submission_was_refused(submitted_close):
                        logger.error(
                            f"Broker refused the partial close order {close_order_id} for "
                            f"{close_qty} {symbol}; transaction {transaction.id} left at "
                            f"{current_qty}")
                        result["message"] = (
                            f"Broker refused the partial close of {close_qty} {symbol}; "
                            f"the position is unchanged at {current_qty}")
                        return result
                elif trigger_order_id not in result["orders_canceled"]:
                    # The chain is dead on arrival: nothing will ever put this order
                    # in front of the broker. Kill it rather than leave it armed.
                    TransactionHelper._mark_order_canceled(
                        close_order_id,
                        f"trigger order {trigger_order_id} could not be canceled")
                    logger.error(
                        f"Could not cancel TP/SL order {trigger_order_id}; the partial close "
                        f"of {close_qty} {symbol} can never trigger and was canceled")
                    result["message"] = (
                        f"Could not cancel the existing TP/SL order {trigger_order_id}, so the "
                        f"partial close could never be triggered; the position is unchanged at "
                        f"{current_qty}")
                    return result

                # Step 3: Create WAITING_TRIGGER OCO order (or single TP/SL if only one is set)
                # These will be triggered when the close order is FILLED
                if remaining_qty > 0 and (tp_price or sl_price):
                    if tp_price and sl_price:
                        # Both TP and SL - create a single OCO order
                        oco_order = TradingOrder(
                            open_type=placed_by(),
                            transaction_id=transaction.id,
                            account_id=account.id,
                            symbol=symbol,
                            side=close_direction,
                            quantity=remaining_qty,
                            order_type=OrderType.OCO,
                            limit_price=tp_price,
                            stop_price=sl_price,
                            status=OrderStatus.WAITING_TRIGGER,
                            depends_on_order=close_order_id,
                            depends_order_status_trigger=OrderStatus.FILLED,
                            comment=TransactionHelper.tpsl_comment(
                                "TPSL", account.id, transaction.id, entry_order_id,
                                note="OCO TP/SL (triggered by close fill)"),
                            created_at=datetime.now(timezone.utc)
                        )
                        oco_id = add_instance(oco_order)
                        result["orders_created"].append(oco_id)
                        logger.info(
                            f"Created WAITING_TRIGGER OCO order {oco_id} TP=${tp_price}/SL=${sl_price}, qty={remaining_qty}, "
                            f"will trigger when order {close_order_id} is FILLED"
                        )
                    elif tp_price:
                        tp_order_type = OrderType.SELL_LIMIT if entry_direction == OrderDirection.BUY else OrderType.BUY_LIMIT
                        tp_order = TradingOrder(
                            open_type=placed_by(),
                            transaction_id=transaction.id,
                            account_id=account.id,
                            symbol=symbol,
                            side=close_direction,
                            quantity=remaining_qty,
                            order_type=tp_order_type,
                            limit_price=tp_price,
                            status=OrderStatus.WAITING_TRIGGER,
                            depends_on_order=close_order_id,
                            depends_order_status_trigger=OrderStatus.FILLED,
                            comment=TransactionHelper.tpsl_comment(
                                "TP", account.id, transaction.id, entry_order_id,
                                note="Take Profit order (triggered by close fill)"),
                            created_at=datetime.now(timezone.utc)
                        )
                        tp_id = add_instance(tp_order)
                        result["orders_created"].append(tp_id)
                        logger.info(
                            f"Created WAITING_TRIGGER TP order {tp_id} at ${tp_price}, qty={remaining_qty}, "
                            f"will trigger when order {close_order_id} is FILLED"
                        )
                    else:
                        sl_order_type = OrderType.SELL_STOP if entry_direction == OrderDirection.BUY else OrderType.BUY_STOP
                        sl_order = TradingOrder(
                            open_type=placed_by(),
                            transaction_id=transaction.id,
                            account_id=account.id,
                            symbol=symbol,
                            side=close_direction,
                            quantity=remaining_qty,
                            order_type=sl_order_type,
                            stop_price=sl_price,
                            status=OrderStatus.WAITING_TRIGGER,
                            depends_on_order=close_order_id,
                            depends_order_status_trigger=OrderStatus.FILLED,
                            comment=TransactionHelper.tpsl_comment(
                                "SL", account.id, transaction.id, entry_order_id,
                                note="Stop Loss order (triggered by close fill)"),
                            created_at=datetime.now(timezone.utc)
                        )
                        sl_id = add_instance(sl_order)
                        result["orders_created"].append(sl_id)
                        logger.info(
                            f"Created WAITING_TRIGGER SL order {sl_id} at ${sl_price}, qty={remaining_qty}, "
                            f"will trigger when order {close_order_id} is FILLED"
                        )
                
                # Update transaction with abs() safety
                if remaining_qty < 0:
                    logger.error(
                        f"NEGATIVE QUANTITY DETECTED in partial close (remaining_qty): {remaining_qty}"
                    )
                # Update transaction scalars directly to avoid session conflict
                # (transaction may have relationship objects loaded from a different session)
                with Session(get_db().bind) as update_session:
                    db_txn = update_session.get(Transaction, transaction.id)
                    if db_txn:
                        db_txn.quantity = abs(float(remaining_qty))
                        if tp_price:
                            db_txn.take_profit = tp_price
                        if sl_price:
                            db_txn.stop_loss = sl_price
                        update_session.commit()
                
                result["success"] = True
                result["message"] = (
                    f"Created triggered order chain for partial close of {close_qty} shares. "
                    f"New position size will be {remaining_qty} shares after close order fills."
                )
                
            else:
                # ========== INCREASING QUANTITY (add-to-position) ==========
                # Flow: Submit BUY immediately -> Cancel TP/SL -> Create triggered new TP/SL
                add_qty = qty_change
                
                # Step 1: Submit add-to-position order immediately
                add_order = TradingOrder(
                    open_type=placed_by(),
                    transaction_id=transaction.id,
                    account_id=account.id,
                    symbol=symbol,
                    side=entry_direction,
                    quantity=add_qty,
                    order_type=OrderType.MARKET,
                    status=OrderStatus.PENDING,
                    comment="Add-to-position order",
                    created_at=datetime.now(timezone.utc)
                )
                
                try:
                    submitted_order = account.submit_order(add_order)
                except Exception as e:
                    logger.error(f"Error submitting add-to-position order: {e}", exc_info=True)
                    if getattr(add_order, 'id', None):
                        result["orders_created"].append(add_order.id)
                    result["message"] = f"Failed to submit add-to-position order: {str(e)}"
                    return result

                # The order row is reported either way: on a refusal
                # ``_handle_order_submit_error`` has stamped it ERROR with the broker's
                # own words, and an audit that cannot point at the refused row cannot
                # explain the failure it reports.
                add_order_id = getattr(submitted_order, 'id', None) or getattr(add_order, 'id', None)
                if add_order_id:
                    result["orders_created"].append(add_order_id)

                # submit_order returning None -- or handing the order straight back
                # dead, or WASHTRADE_LOCKED -- means the broker has NOTHING. Falling
                # through from here cancels the live TP/SL legs protecting the real
                # position and writes the transaction UP to a size the account never
                # reached, while the caller is told it succeeded.
                if TransactionHelper.submission_was_refused(submitted_order):
                    logger.error(
                        f"Broker refused the add-to-position order {add_order_id} for {add_qty} "
                        f"{symbol}; transaction {transaction.id} left at {current_qty}")
                    result["message"] = (
                        f"Broker refused the add of {add_qty} {symbol}; the position is "
                        f"unchanged at {current_qty}")
                    return result

                logger.info(f"Submitted add-to-position order {add_order_id} for {add_qty} shares")


                # Step 2: Get trigger order ID before canceling, then cancel existing TP/SL orders
                trigger_order_id = None
                if existing_tpsl_orders:
                    trigger_order_id = existing_tpsl_orders[0].id
                
                for tpsl_order in existing_tpsl_orders:
                    try:
                        cancel_result = account.cancel_order(tpsl_order.id)
                        if cancel_result:
                            result["orders_canceled"].append(tpsl_order.id)
                            logger.info(f"Canceled TP/SL order {tpsl_order.id}")
                        else:
                            logger.warning(f"Failed to cancel TP/SL order {tpsl_order.id}")
                    except Exception as e:
                        logger.error(f"Error canceling TP/SL order {tpsl_order.id}: {e}", exc_info=True)
                
                # Step 3: Create WAITING_TRIGGER OCO order (or single TP/SL if only one is set)
                # These will be triggered when the old TP/SL order is CANCELED
                if new_qty > 0 and (tp_price or sl_price):
                    order_status = OrderStatus.WAITING_TRIGGER if trigger_order_id else OrderStatus.PENDING
                    trigger_status = OrderStatus.CANCELED if trigger_order_id else None

                    if tp_price and sl_price:
                        # Both TP and SL - create a single OCO order
                        oco_order = TradingOrder(
                            open_type=placed_by(),
                            transaction_id=transaction.id,
                            account_id=account.id,
                            symbol=symbol,
                            side=close_direction,
                            quantity=new_qty,
                            order_type=OrderType.OCO,
                            limit_price=tp_price,
                            stop_price=sl_price,
                            status=order_status,
                            depends_on_order=trigger_order_id,
                            depends_order_status_trigger=trigger_status,
                            comment=TransactionHelper.tpsl_comment(
                                "TPSL", account.id, transaction.id, entry_order_id,
                                note="OCO TP/SL (triggered by old TP/SL cancel)"),
                            created_at=datetime.now(timezone.utc)
                        )
                        oco_id = add_instance(oco_order)
                        result["orders_created"].append(oco_id)
                        logger.info(
                            f"Created WAITING_TRIGGER OCO order {oco_id} TP=${tp_price}/SL=${sl_price}, qty={new_qty}, "
                            f"will trigger when order {trigger_order_id} is CANCELED"
                        )
                    elif tp_price:
                        tp_order_type = OrderType.SELL_LIMIT if entry_direction == OrderDirection.BUY else OrderType.BUY_LIMIT
                        tp_order = TradingOrder(
                            open_type=placed_by(),
                            transaction_id=transaction.id,
                            account_id=account.id,
                            symbol=symbol,
                            side=close_direction,
                            quantity=new_qty,
                            order_type=tp_order_type,
                            limit_price=tp_price,
                            status=order_status,
                            depends_on_order=trigger_order_id,
                            depends_order_status_trigger=trigger_status,
                            comment=TransactionHelper.tpsl_comment(
                                "TP", account.id, transaction.id, entry_order_id,
                                note="Take Profit order (triggered by old TP/SL cancel)"),
                            created_at=datetime.now(timezone.utc)
                        )
                        tp_id = add_instance(tp_order)
                        result["orders_created"].append(tp_id)
                        logger.info(
                            f"Created WAITING_TRIGGER TP order {tp_id} at ${tp_price}, qty={new_qty}, "
                            f"will trigger when order {trigger_order_id} is CANCELED"
                        )
                    else:
                        sl_order_type = OrderType.SELL_STOP if entry_direction == OrderDirection.BUY else OrderType.BUY_STOP
                        sl_order = TradingOrder(
                            open_type=placed_by(),
                            transaction_id=transaction.id,
                            account_id=account.id,
                            symbol=symbol,
                            side=close_direction,
                            quantity=new_qty,
                            order_type=sl_order_type,
                            stop_price=sl_price,
                            status=order_status,
                            depends_on_order=trigger_order_id,
                            depends_order_status_trigger=trigger_status,
                            comment=TransactionHelper.tpsl_comment(
                                "SL", account.id, transaction.id, entry_order_id,
                                note="Stop Loss order (triggered by old TP/SL cancel)"),
                            created_at=datetime.now(timezone.utc)
                        )
                        sl_id = add_instance(sl_order)
                        result["orders_created"].append(sl_id)
                        logger.info(
                            f"Created WAITING_TRIGGER SL order {sl_id} at ${sl_price}, qty={new_qty}, "
                            f"will trigger when order {trigger_order_id} is CANCELED"
                        )
                
                # Update transaction with abs() safety
                if new_qty < 0:
                    logger.error(
                        f"NEGATIVE QUANTITY DETECTED in bulk_modify_tp_sl (new_qty): {new_qty}"
                    )
                # Update transaction scalars directly to avoid session conflict
                # (transaction may have relationship objects loaded from a different session)
                with Session(get_db().bind) as update_session:
                    db_txn = update_session.get(Transaction, transaction.id)
                    if db_txn:
                        db_txn.quantity = abs(float(new_qty))
                        if tp_price:
                            db_txn.take_profit = tp_price
                        if sl_price:
                            db_txn.stop_loss = sl_price
                        update_session.commit()
                
                result["success"] = True
                result["message"] = (
                    f"Submitted add-to-position order for {add_qty} shares. "
                    f"New TP/SL orders will activate when old orders are canceled. "
                    f"New position size: {new_qty} shares."
                )
            
            return result
            
        except Exception as e:
            logger.error(f"Error adjusting transaction {transaction.id} quantity: {e}", exc_info=True)
            result["message"] = f"Error: {str(e)}"
            return result

    @staticmethod
    def calculate_pnl(transaction: Transaction, current_price: float) -> Optional[Dict[str, float]]:
        """
        Calculate current unrealised P&L for an open transaction.

        Uses the same formula as the Live Trades page:
            Long:  pnl = (current_price - open_price) * quantity
            Short: pnl = (open_price - current_price) * quantity
            pnl_pct = pnl / (open_price * abs(quantity)) * 100

        Args:
            transaction: An open Transaction with open_price, quantity and side set.
            current_price: Current market price of the instrument.

        Returns:
            Dict with keys 'amount' (float, $) and 'percent' (float, %),
            or None if required fields are missing.
        """
        if not transaction.open_price or not transaction.quantity:
            return None
        if current_price is None or current_price <= 0:
            return None

        open_price = transaction.open_price
        quantity = transaction.quantity

        if transaction.side == OrderDirection.BUY:
            pnl_amount = (current_price - open_price) * quantity
        else:
            pnl_amount = (open_price - current_price) * quantity

        cost_basis = open_price * abs(quantity)
        pnl_pct = (pnl_amount / cost_basis * 100) if cost_basis > 0 else 0.0

        return {'amount': round(pnl_amount, 2), 'percent': round(pnl_pct, 4)}

    @staticmethod
    def calculate_option_pnl(transaction: Transaction, current_premium: float, multiplier: int) -> Optional[Dict[str, float]]:
        """
        Calculate current unrealised P&L for an open OPTION transaction.

        Same shape as calculate_pnl, but priced off the option premium (the
        transaction's open_price is the per-share entry premium, not the
        underlying price) and scaled by the contract multiplier:
            Long:  pnl = (current_premium - open_price) * |quantity| * multiplier
            Short: pnl = (open_price - current_premium) * |quantity| * multiplier
            pnl_pct = pnl / (open_price * |quantity| * multiplier) * 100

        Args:
            transaction: An open option Transaction with open_price (premium),
                quantity and side set.
            current_premium: Current option premium (bid for long, ask for short).
            multiplier: Contract multiplier (100 for standard options).

        Returns:
            Dict with keys 'amount' (float, $) and 'percent' (float, %),
            or None if required fields are missing.
        """
        if not transaction.open_price or not transaction.quantity:
            return None
        if current_premium is None or current_premium <= 0:
            return None
        if not multiplier or multiplier <= 0:
            return None

        open_price = transaction.open_price
        quantity = abs(transaction.quantity)

        if transaction.side == OrderDirection.BUY:
            pnl_amount = (current_premium - open_price) * quantity * multiplier
        else:
            pnl_amount = (open_price - current_premium) * quantity * multiplier

        cost_basis = open_price * quantity * multiplier
        pnl_pct = (pnl_amount / cost_basis * 100) if cost_basis > 0 else 0.0

        return {'amount': round(pnl_amount, 2), 'percent': round(pnl_pct, 4)}
