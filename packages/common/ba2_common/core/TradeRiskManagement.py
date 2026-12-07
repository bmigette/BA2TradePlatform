"""
TradeRiskManagement - Risk management system for automated trading

This module implements comprehensive risk management for pending orders,
including profit-based prioritization, position sizing, and diversification.
"""

import functools
import time
from typing import Dict, List, Optional, Tuple, Any, TYPE_CHECKING
from datetime import datetime, timezone

from ba2_common.core.knowability import require_decision_price
from ba2_common.core.ohlcv_history import HistoryUnavailable
from ba2_common.core.interfaces import AccountInterface
from ba2_common.core.interfaces.MarketExpertInterface import log_capital_mapping
from ba2_common.core.interfaces.ExtendableSettingsInterface import trading_permission, coerce_bool
from ba2_common.logger import logger
from ba2_common.core.models import TradingOrder, ExpertRecommendation, ExpertInstance, Transaction
from ba2_common.core.types import (CAPITAL_HOLDING_TRANSACTION_STATUSES, OrderStatus, OrderDirection,
                                   TransactionStatus)
from ba2_common.core.db import get_instance, get_all_instances, update_instance, get_db
from sqlmodel import select, Session
from ba2_common.core.failure_modes import absorb_if_benign
from ba2_common.core.entry_tag import member_share_cap_of
from ba2_common.core.share_grid import (
    PROTECTIVE_ORDERS_BLOCK_FRACTIONAL, WHOLE_SHARE, floor_to_unit, fractional_unit,
    is_whole_grid,
)

if TYPE_CHECKING:
    from ba2_common.core.interfaces import MarketExpertInterface


# ---------------------------------------------------------------------------------------------
# THE BINDING CONSTRAINT: which limit actually produced the quantity.
#
# Named, and recorded from the BRANCH THAT RAN -- never re-derived afterwards by comparing the
# recorded numbers. Two constraints are routinely equal to the cent (a symbol whose cap headroom
# IS the remaining balance), and several of them (the weight, the lot floor, the minimum-one-share
# rescue) leave no trace in the operands at all, so an after-the-fact comparison reports a limit
# that did not decide anything. The whole point of the record is to answer "why THIS size", and a
# plausible-looking guess is worse than no answer.
# ---------------------------------------------------------------------------------------------
BINDING_INSTRUMENT_CAP = "instrument_cap"       # the per-instrument equity ceiling
BINDING_BALANCE = "balance"                     # the remaining budget
BINDING_WEIGHT = "weight"                       # the per-instrument weight% shrank it
BINDING_DIVERSIFICATION = "diversification"     # diversification_factor reserved the rest
BINDING_MIN_ONE_SHARE = "min_one_share"         # rounding gave 0, the one-share floor rescued it
BINDING_LOT_SIZE = "lot_size"                   # rounded down to a whole round lot
BINDING_RISK_ATR = "risk_atr"                   # sized by distance-to-stop (risk_atr mode)
BINDING_EARLY_SKIP_CAP = "early_skip_cap"       # one share did not fit under the cap
BINDING_EARLY_SKIP_BALANCE = "early_skip_balance"   # one share did not fit in the budget
BINDING_NO_PRICE = "no_price"                   # unmeasurable: no price, so no limit can be named
BINDING_MEMBER_SHARE = "member_share"           # a style member's structure_share cap (O_CC / O_PP stock entry)

#: ``compute_risk_based_quantity``'s own ``capped_by`` -> the binding it means. The sizer
#: speaks in terms of what it clamped ('notional' = the per-instrument notional ceiling,
#: 'balance' = cash); the record speaks in terms of the limit the operator configured. One
#: map, so the two vocabularies are joined in a single place rather than at each call.
_RISK_CLAMP_BINDINGS = {
    "notional": BINDING_INSTRUMENT_CAP,
    "balance": BINDING_BALANCE,
}

SIZING_BINDINGS = (
    BINDING_INSTRUMENT_CAP, BINDING_BALANCE, BINDING_WEIGHT, BINDING_DIVERSIFICATION,
    BINDING_MIN_ONE_SHARE, BINDING_LOT_SIZE, BINDING_RISK_ATR, BINDING_EARLY_SKIP_CAP,
    BINDING_EARLY_SKIP_BALANCE, BINDING_NO_PRICE, BINDING_MEMBER_SHARE,
)

#: The trace fields that become part of a decision ROW, in the order they read.
#:
#: An ALLOWLIST, not "everything in the trace": the trace is a working record kept inside the
#: sizing loop and anything added to it there would otherwise land in a JSON column of the
#: database by accident. ``quantity``/``price``/``cost`` are deliberately absent -- the decision
#: builder owns those, because a REFUSED row must carry no quantity at all (see ``decision``).
DECISION_TRACE_FIELDS = (
    "rank", "score", "profit_pct", "confidence", "weight",
    "existing_allocation", "cap_available", "balance_before",
    "max_qty_by_instrument", "max_qty_by_balance", "balance_after", "binding",
    "stop_price", "stop_distance_pct", "risk_budget_pct", "risk_dollars", "qty_by_risk",
    "refusal_reason", "safeguard_candidate", "member_share_room",
)


def compute_order_priority_score(expected_profit_percent: float | None,
                                 confidence: float | None) -> float:
    """Confidence-aware priority score for ranking pending orders (higher = funded first).

    Pure function (no DB/IO) so it can be unit-tested.

    - When the expert provides an expected profit estimate (non-zero), rank by
      profit weighted by conviction: ``expected_profit_percent * (confidence/100)``.
      A 40%-confidence / 30%-profit moonshot should not automatically outrank an
      85%-confidence / 10%-profit setup.
    - When the expert does NOT estimate profit (e.g. FinnHubRating stores 0.0, RM-3/
      EX-5), profit-only sorting would push it permanently last. Such orders fall
      into a reserved band ``[-1, 0)`` ordered by confidence: always below any order
      with genuine positive expected profit, but still ranked by conviction amongst
      themselves (so they can get funded rather than being starved indefinitely).
    """
    profit = expected_profit_percent or 0.0
    conf_frac = (confidence or 0.0) / 100.0
    if profit != 0.0:
        return profit * conf_frac
    # No profit estimate available: reserved confidence-ordered band below positive profit.
    return -1.0 + conf_frac


def estimate_transaction_allocation(quantity: float | None,
                                    open_price: float | None,
                                    fallback_price: float | None) -> float:
    """Estimate the capital committed by a transaction (RM-4). Pure function.

    Prefer ``open_price``; when it is absent (e.g. a WAITING transaction created
    without an estimated fill price), fall back to ``fallback_price`` — typically
    the linked pending order's limit/stop price — so committed capital is not
    undercounted (which would open a per-instrument over-allocation window across
    risk-manager runs). Returns 0.0 only when no price is available at all.
    """
    if not quantity:
        return 0.0
    price = open_price if open_price else fallback_price
    if not price:
        return 0.0
    return abs(quantity * price)


def apply_lot_size(order_data: dict, quantity: int) -> int | None:
    """Round a computed quantity DOWN to the order's round-lot multiple. Pure function.

    Orders may carry ``data["lot_size"]`` (e.g. 100 for equity legs of covered
    calls / protective puts — one option contract covers 100 shares). Sizing
    such an order to a partial lot produces a position the option overlay can
    never use, so anything below one lot becomes 0 (order is then deleted as
    unfunded by the caller).

    Returns:
        The lot-rounded quantity, or None when no valid lot constraint is set
        (caller keeps the original quantity).
    """
    try:
        lot = int(order_data.get("lot_size") or 0)
    except (TypeError, ValueError):
        return None
    if lot <= 1:
        return None
    return (int(quantity) // lot) * lot


#: Host seam: ``fn(expert_id) -> indicator provider | None`` (plan 2026-10-24-history-source-task11: ATR follows the
#: account's history source; None = the default stack). Unwired = always the injected provider.
_indicator_provider_resolver = None


def set_indicator_provider_resolver(fn) -> None:
    global _indicator_provider_resolver
    _indicator_provider_resolver = fn


def get_indicator_provider_resolver():
    return _indicator_provider_resolver


class TradeRiskManagement:
    """
    Risk management system for automated trading orders.
    
    Responsibilities:
    - Review pending orders with quantity=0
    - Prioritize orders based on expected profit
    - Calculate appropriate position sizes
    - Ensure diversification and risk limits
    - Update orders with calculated quantities
    """
    
    def __init__(self, indicator_provider=None, as_of=None):
        """Initialize the risk management system.

        Args:
            indicator_provider: optional MarketIndicatorsInterface impl used by the
                risk_atr sizing mode to fetch the latest ATR when an order has no
                explicit stop price. ba2_common must not import ba2_providers, so the
                host (live platform / backtest) injects the provider here. When None,
                the ATR fall-back path is skipped — risk sizing then requires an
                explicit stop price on the order (Phase-6 wiring point).
            as_of: the reference "now" for ATR fetches (``get_latest_atr``'s ``end_date``).
                LIVE callers omit it (defaults to wall-clock ``datetime.now()`` inside
                ``get_latest_atr``, correct for live). The BACKTEST must pass its SIMULATED
                clock here — using wall-clock now() for a historical bar would leak future
                (today's) ATR into that bar's sizing/stop (a lookahead bug).
        """
        # Use the parent logger directly instead of getChild to avoid double logging
        # The parent logger already has all necessary handlers configured
        self.logger = logger
        self.indicator_provider = indicator_provider
        self.as_of = as_of

    def _indicator_provider_for(self, expert):
        """The ATR indicator provider for ``expert``'s orders. LIVE only (``as_of`` None): the host seam may name a
        provider built on the expert's account history source (an ``alpaca`` account); None (an ``fmp`` account, no seam)
        keeps the injected default, exactly as before. A backtest (``as_of`` given) always uses its injected provider."""
        if self.as_of is not None or _indicator_provider_resolver is None:
            return self.indicator_provider
        override = _indicator_provider_resolver(expert.id)
        return override if override is not None else self.indicator_provider
    
    def review_and_prioritize_pending_orders(self, expert_instance_id: int) -> List[TradingOrder]:
        """
        Review and prioritize pending orders for an expert instance.
        
        This method processes all pending orders with quantity=0, calculates appropriate
        quantities based on profit potential, risk limits, and diversification requirements.
        
        Args:
            expert_instance_id: The expert instance ID to process orders for
            
        Returns:
            List of TradingOrder objects that were updated with quantities
        """
        updated_orders = []
        # Monotonic, so the recorded duration cannot jump if the wall clock is adjusted
        # mid-run. Taken before ANY work so the figure covers the whole pass.
        run_started_at = time.monotonic()

        try:
            from ba2_common.core.instance_resolver import get_instance_resolver

            # Get the expert instance with settings (resolved via the injected host resolver)
            expert = get_instance_resolver().get_expert_instance(expert_instance_id)
            if not expert:
                error_msg = f"Expert instance {expert_instance_id} not found"
                self.logger.error(error_msg)
                raise ValueError(error_msg)
            
            # Get the expert instance model
            expert_instance = get_instance(ExpertInstance, expert_instance_id)
            if not expert_instance:
                error_msg = f"Expert instance model {expert_instance_id} not found"
                self.logger.error(error_msg)
                raise ValueError(error_msg)
            
            # Check if automated trade opening is enabled
            allow_automated_trade_opening = expert.get_setting_with_interface_default(
                'allow_automated_trade_opening', log_warning=False
            )
            if not allow_automated_trade_opening:
                self.logger.debug(f"Automated trade opening disabled for expert {expert_instance_id}, skipping risk management")
                return updated_orders
            
            # Get expert trading permissions using interface defaults, through the ONE shared
            # permission reader (SellAction's short gate reads enable_sell the same way).
            enable_buy = trading_permission(expert, 'enable_buy')
            enable_sell = trading_permission(expert, 'enable_sell')
            
            # Get virtual equity per instrument limit using interface default
            max_virtual_equity_per_instrument_percent = expert.get_setting_with_interface_default(
                'max_virtual_equity_per_instrument_percent', log_warning=False
            )
            if max_virtual_equity_per_instrument_percent is None:
                # No hidden money defaults (CLAUDE.md). get_setting_with_interface_default
                # already supplies the interface default; a None here means a genuine
                # misconfiguration — fail loudly rather than silently using 10%.
                raise ValueError(
                    f"Expert {expert_instance_id} has no max_virtual_equity_per_instrument_percent "
                    f"setting and the interface provides no default; cannot size orders safely"
                )
            max_equity_per_instrument_ratio = max_virtual_equity_per_instrument_percent / 100.0
            
            self.logger.info(f"Starting risk management for expert {expert_instance_id}: "
                           f"buy={enable_buy}, sell={enable_sell}, "
                           f"max_per_instrument={max_virtual_equity_per_instrument_percent}%")
            self.logger.debug(f"Expert settings retrieved: allow_automated_trade_opening={allow_automated_trade_opening}")
            
            # Step 1: Collect pending orders with quantity=0
            pending_orders = self._get_pending_orders_for_review(expert_instance_id)
            if not pending_orders:
                self.logger.info(f"No pending orders found for expert {expert_instance_id}")
                return updated_orders
            
            # Step 2: Filter orders based on expert permissions
            filtered_orders = self._filter_orders_by_permissions(pending_orders, enable_buy, enable_sell)
            # Orders dropped by the permission filter (e.g. a SELL entry created for a
            # buy-only expert) must be cleaned up — otherwise they leak as permanent
            # PENDING qty=0 orders with dangling TP/SL legs and a stuck WAITING txn.
            filtered_ids = {o.id for o in filtered_orders}
            dropped_by_permission = [o for o in pending_orders if o.id not in filtered_ids]
            if dropped_by_permission and allow_automated_trade_opening:
                self.logger.info(
                    f"Cleaning up {len(dropped_by_permission)} pending order(s) dropped by "
                    f"buy/sell permission filter for expert {expert_instance_id}"
                )
                self._delete_unfunded_orders(dropped_by_permission)
            if not filtered_orders:
                self.logger.info(f"No orders remain after permission filtering for expert {expert_instance_id}")
                return updated_orders
            
            # Step 3: Get linked recommendations with profit data
            orders_with_recommendations = self._get_orders_with_recommendations(filtered_orders)
            if not orders_with_recommendations:
                self.logger.warning(f"No orders with valid recommendations found for expert {expert_instance_id}")
                return updated_orders
            
            # Steps 4-8: prioritize + resolve balance/account/allocations + size (SHARED with the
            # in-memory candidate path, size_candidate_orders — see _size_prioritized_orders).
            run_record: Dict[str, Any] = {}
            (orders_to_update, orders_to_delete, symbol_prices,
             total_virtual_balance, max_equity_per_instrument) = self._size_prioritized_orders(
                expert, expert_instance, expert_instance_id,
                orders_with_recommendations, max_equity_per_instrument_ratio,
                run_record=run_record)

            # Step 9: Update orders in database
            updated_in_db, failed_in_db = self._update_orders_in_database(orders_to_update)

            # Step 10: Delete orders with quantity=0 if automated trade opening is enabled
            if allow_automated_trade_opening and orders_to_delete:
                self._delete_unfunded_orders(orders_to_delete, symbol_prices, max_equity_per_instrument)
            
            updated_orders = orders_to_update  # For return value compatibility
            
            self.logger.info(f"Risk management completed for expert {expert_instance_id}: "
                           f"updated {len(updated_orders)} orders, deleted {len(orders_to_delete) if orders_to_delete else 0} unfunded orders")
            
            # The per-SYMBOL record. The activity row below carries counts, which answer
            # "how many" and never "which, and why not" -- the only question anyone
            # actually brings to this manager. Every drop point above is represented:
            # the permission filter, the missing-recommendation gate, and the sizing
            # core's funded/unfunded split. Nothing is written during a BACKTEST; see
            # risk_manager_run.record_run.
            self._record_classic_run(
                expert_instance_id=expert_instance_id,
                account_id=expert_instance.account_id,
                started_at=run_started_at,
                pending_orders=pending_orders,
                dropped_by_permission=dropped_by_permission,
                orders_with_recommendations=orders_with_recommendations,
                orders_to_update=orders_to_update,
                orders_to_delete=orders_to_delete,
                symbol_prices=symbol_prices,
                # The same map the sizing core multiplies quantities by, so the record
                # shows the weight that was actually applied rather than a re-read that
                # could have changed since.
                instrument_weights=self._safe_instrument_config(expert),
                traces=run_record.get("traces"),
                context=self._run_context_with_permissions(
                    run_record, enable_buy=enable_buy, enable_sell=enable_sell),
            )

            # Log activity for risk manager execution
            try:
                from ba2_common.core.db import log_activity
                from ba2_common.core.types import ActivityLogSeverity, ActivityLogType
                
                # Reflect partial DB-update failures in the activity log (RM-5):
                # don't report SUCCESS if some orders failed to persist.
                rm_severity = ActivityLogSeverity.WARNING if failed_in_db else ActivityLogSeverity.SUCCESS
                failure_note = f", {failed_in_db} FAILED to persist" if failed_in_db else ""
                log_activity(
                    severity=rm_severity,
                    activity_type=ActivityLogType.RISK_MANAGER_RAN,
                    description=f"Classic risk manager: reviewed {len(pending_orders)} pending orders, updated {len(updated_orders)}, deleted {len(orders_to_delete) if orders_to_delete else 0} unfunded orders{failure_note}",
                    data={
                        "mode": "classic",
                        "orders_reviewed": len(pending_orders),
                        "orders_filtered": len(filtered_orders),
                        "orders_with_recommendations": len(orders_with_recommendations),
                        "orders_updated": len(updated_orders),
                        "orders_failed_to_persist": failed_in_db,
                        "orders_deleted": len(orders_to_delete) if orders_to_delete else 0,
                        "available_balance": total_virtual_balance,
                        "max_per_instrument": max_equity_per_instrument
                    },
                    source_expert_id=expert_instance_id,
                    source_account_id=expert_instance.account_id
                )
            except Exception as log_error:
                self.logger.warning(f"Failed to log risk manager activity: {log_error}")
            
        except Exception as e:
            self.logger.error(f"Error in risk management for expert {expert_instance_id}: {e}", exc_info=True)
            
            # Log activity for risk manager failure
            try:
                from ba2_common.core.db import log_activity
                from ba2_common.core.types import ActivityLogSeverity, ActivityLogType
                
                expert_instance = get_instance(ExpertInstance, expert_instance_id)
                
                log_activity(
                    severity=ActivityLogSeverity.FAILURE,
                    activity_type=ActivityLogType.RISK_MANAGER_RAN,
                    description=f"Classic risk manager failed: {str(e)}",
                    data={
                        "mode": "classic",
                        "error": str(e)
                    },
                    source_expert_id=expert_instance_id,
                    source_account_id=expert_instance.account_id if expert_instance else None
                )
            except Exception as log_error:
                self.logger.warning(f"Failed to log risk manager failure activity: {log_error}")
            
            raise  # Re-raise the exception to allow UI to handle it
        
        return updated_orders

    # ------------------------------------------------------------------------------------------
    # Shared sizing core + in-memory candidate path (temp-order-list order flow)
    # ------------------------------------------------------------------------------------------
    def _size_prioritized_orders(self, expert, expert_instance, expert_instance_id,
                                 orders_with_recommendations, max_equity_per_instrument_ratio,
                                 run_record=None):
        """Steps 4-8 of the classic RM sizing: prioritize by expected profit, resolve available
        balance + account + existing allocations, and compute per-order quantities.

        PURE of DB writes/deletes — it only reads (balance, prices, allocations) and sets
        ``order.quantity``/``order.stop_price`` on the passed order objects (which may be
        persisted OR transient/in-memory). Shared by both the DB path
        (``review_and_prioritize_pending_orders``) and the in-memory candidate path
        (``size_candidate_orders``). Returns
        ``(orders_to_update, orders_to_delete, symbol_prices, total_virtual_balance,
        max_equity_per_instrument)``.

        ``run_record``: an OUT dict for the run RECORD -- filled with ``"context"`` (the capital
        this pass sized against) and ``"traces"`` (the per-order operands, keyed by
        ``id(order)``). An out-parameter and not two more return values on purpose: this
        5-tuple is unpacked positionally by callers outside this module (the margin parity
        pins, which assert on ``result[-1]``/``result[-2:]`` precisely because the ceiling is a
        return value), and widening it would silently re-point those at a different field.
        Omitting it costs nothing and is exactly today's behaviour.
        """
        # Step 4: Sort orders by expected profit (descending)
        prioritized_orders = self._prioritize_orders_by_profit(orders_with_recommendations)

        # Step 5: Get available balance from expert interface.
        #
        # The BREAKDOWN, not get_available_balance(): it is the same pass (that method is
        # now a one-line wrapper over it) and it also carries the virtual and used figures
        # the capital-mapping line below reports. Asking for those separately would run
        # the whole pass -- a transactions query and a bulk price fetch -- a second time,
        # and would explain a DIFFERENT instant than the one this sizing decision used.
        from ba2_common.core.interfaces.MarketExpertInterface import CAPITAL_REPAIR_HINT
        capital_failure: List[str] = []
        balances = expert._available_balance_breakdown(failure=capital_failure)
        if balances is None:
            # An expert that HOLDS OPTIONS can reach this because one of its option rows cannot be
            # valued (``used_balance_for_transactions`` refuses: unknown is never zero). Name it,
            # and say how to repair it. A stock-only expert has no option row to be unreadable.
            error_msg = f"Could not get available balance for expert {expert_instance_id}"
            if capital_failure:
                error_msg += ": " + "; ".join(capital_failure) + ". " + CAPITAL_REPAIR_HINT
            self.logger.error(error_msg)
            raise RuntimeError(error_msg)
        # ...net of the collateral this expert's open option positions reserve (stage-2 E1b):
        # a cash-secured put's used charge is only its premium, so without this a style run
        # holding a CSP member and a stock-buying member spent the put's collateral on stock.
        # The SHARED budget both runtimes size from; the same ``balances`` object (nothing
        # read) when no option position is open. Only the expert's own term is charged, so a
        # broker figure that already nets the collateral (live Alpaca Reg-T) is not charged
        # twice -- see option_collateral_budget.
        if balances.option_used:
            from ba2_common.core.instance_resolver import get_instance_resolver
            from ba2_common.core.option_collateral_budget import rm_equity_budget
            try:
                balances = rm_equity_budget(
                    balances,
                    get_instance_resolver().get_account_instance(expert_instance.account_id))
            except ValueError as e:
                error_msg = (f"Could not state the equity budget for expert "
                             f"{expert_instance_id}: {e}")
                self.logger.error(error_msg)
                raise RuntimeError(error_msg) from e
        available_balance = balances.available
        total_virtual_balance = available_balance
        # THE PER-INSTRUMENT CEILING IS A SHARE OF THE SLEEVE, NOT OF WHAT IS LEFT IN IT.
        #
        # Two different questions, and they were answered with one number until 2026-09-16:
        #   * how much may this run still SPEND?      -> balances.available (the wallet above)
        #   * how much may ONE instrument ever hold?  -> balances.virtual x the ratio
        #
        # ``max_virtual_equity_per_instrument_percent`` says virtual in its own name, and
        # every other place that reads it uses the expert's virtual equity: the option cap
        # (TradeActions._max_equity_per_instrument_cap, called with _virtual_equity()),
        # adjust_position_percent, AccountInterface's order validation and both Smart RM
        # sites. Only this path used ``available``, which made the ceiling SHRINK as the
        # sleeve filled: at 15% of a $1,895 sleeve the cap is $284, but once $568 was
        # committed the same setting allowed only $195 for the next symbol -- a tightening
        # nobody configured, and one that depends on the order symbols happen to be funded in.
        max_equity_per_instrument = balances.virtual * max_equity_per_instrument_ratio
        self.logger.info(f"Virtual balance: ${balances.virtual:.2f}, "
                         f"available: ${total_virtual_balance:.2f}, "
                         f"max per instrument: ${max_equity_per_instrument:.2f} "
                         f"(ratio: {max_equity_per_instrument_ratio:.3f})")
        # ...and WHERE that balance came from: raw equity x the effective margin factor.
        # The figures above are the expert's slice of a capital base that, with margin
        # on, is not the account's equity -- without this line a levered live run cannot
        # be read back against the unlevered backtest it is meant to reproduce. Passed
        # the SAME breakdown, so the line explains the numbers immediately above it
        # rather than a second reading. INFO only when leverage is actually in play;
        # margin off (every backtest) is DEBUG and costs no broker snapshot.
        # The RETURN is kept, not discarded: it is the mapping this pass already paid for, and
        # it carries the equity -> tradable -> factor half of the run record's capital line.
        # Recording it costs nothing; asking the account again would cost a broker round trip
        # and would describe a different instant than the quantities below.
        capital = log_capital_mapping(expert, self.logger, balances=balances)

        # Step 6: Get account instance for price lookups (via the injected host resolver)
        from ba2_common.core.instance_resolver import get_instance_resolver
        account = get_instance_resolver().get_account_instance(expert_instance.account_id)
        if not account:
            error_msg = f"Account {expert_instance.account_id} not found for expert {expert_instance_id}"
            self.logger.error(error_msg)
            raise ValueError(error_msg)

        # Step 7: Get existing positions to account for current allocations
        existing_allocations = self._get_existing_allocations(expert_instance_id)
        self.logger.debug(f"Existing allocations for expert {expert_instance_id}: {existing_allocations}")

        # Step 8: Calculate quantities for prioritized orders
        context = self._run_context(
            balances=balances, capital=capital,
            max_per_instrument=max_equity_per_instrument,
            max_per_instrument_ratio=max_equity_per_instrument_ratio)
        traces: Dict[int, Dict[str, Any]] = {}
        orders_to_update, orders_to_delete, symbol_prices = self._calculate_order_quantities(
            prioritized_orders, total_virtual_balance, max_equity_per_instrument,
            existing_allocations, account, expert, traces=traces, context=context)
        if run_record is not None:
            run_record["context"] = context
            run_record["traces"] = traces
        return (orders_to_update, orders_to_delete, symbol_prices,
                total_virtual_balance, max_equity_per_instrument)

    def size_candidate_orders(self, expert_instance_id: int, candidates,
                              option_decisions: Optional[List[Dict[str, Any]]] = None):
        """Size the candidates (see ``_size_candidate_orders``); one ``size`` decision-step record
        inside a capture scope, a plain call everywhere else."""
        from ba2_common.core.replay.decision_record import record_size

        with record_size(self, expert_instance_id, candidates, option_decisions) as step:
            funded = self._size_candidate_orders(expert_instance_id, candidates, option_decisions)
            step.result = funded
            return funded

    def _size_candidate_orders(self, expert_instance_id: int, candidates,
                               option_decisions: Optional[List[Dict[str, Any]]] = None):
        """Size a list of IN-MEMORY candidate (TradingOrder, ExpertRecommendation) pairs and return
        the funded subset — the temp-order-list order flow.

        Instead of persisting qty=0 PENDING orders and deleting the unfunded ones (the churn the
        DB path ``review_and_prioritize_pending_orders`` does), the enter path builds candidate
        orders IN MEMORY and calls this. It runs the SAME permission filter + sizing core the DB
        path uses (``_size_prioritized_orders`` → ``_calculate_order_quantities``) but performs NO
        DB writes and NO deletes: unfunded candidates are simply dropped (logged). The caller then
        persists + submits ONLY the returned funded candidates (quantity > 0, ``stop_price`` set
        for risk_atr sizing).

        Returns the funded candidate ``TradingOrder`` objects (each with ``.quantity`` set),
        already ordered by the RM's profit prioritization. Returns [] when automated trade opening
        is disabled or nothing is fundable.

        Records a ``RiskManagerRun`` (mode=classic) for every symbol RECEIVED, same as the DB
        path — this IS the live enter path, so it is the one that must carry the "why did
        nothing trade today?" record, not just the DB path nothing on dev actually calls (see
        ``_record_candidate_run``).

        ``option_decisions``: rows (``risk_manager_run.option_entry_decision``) for the
        OPTION entries this pass already executed. They size and submit themselves and never
        reach this sizing, but they are part of the same pass, so they are appended to its
        run -- and recorded on their own when the pass had no equity candidate to size.
        """
        from ba2_common.core.instance_resolver import get_instance_resolver

        # Monotonic, so the recorded duration cannot jump if the wall clock is adjusted
        # mid-run. Taken before ANY work, matching review_and_prioritize_pending_orders.
        run_started_at = time.monotonic()
        option_decisions = list(option_decisions or [])

        if not candidates:
            self._record_option_only_run(expert_instance_id, option_decisions, run_started_at)
            return []

        expert = get_instance_resolver().get_expert_instance(expert_instance_id)
        if not expert:
            raise ValueError(f"Expert instance {expert_instance_id} not found")
        expert_instance = get_instance(ExpertInstance, expert_instance_id)
        if not expert_instance:
            raise ValueError(f"Expert instance model {expert_instance_id} not found")

        allow_automated_trade_opening = expert.get_setting_with_interface_default(
            'allow_automated_trade_opening', log_warning=False)
        if not allow_automated_trade_opening:
            self.logger.debug(f"Automated trade opening disabled for expert {expert_instance_id}, "
                              f"skipping candidate sizing")
            return []

        enable_buy = trading_permission(expert, 'enable_buy')
        enable_sell = trading_permission(expert, 'enable_sell')
        max_pct = expert.get_setting_with_interface_default(
            'max_virtual_equity_per_instrument_percent', log_warning=False)
        if max_pct is None:
            raise ValueError(
                f"Expert {expert_instance_id} has no max_virtual_equity_per_instrument_percent "
                f"setting and the interface provides no default; cannot size orders safely")
        ratio = max_pct / 100.0

        # Permission filter (buy/sell). Candidate orders are transient (no .id) so match by identity.
        orders = [o for (o, _rec) in candidates]
        filtered = self._filter_orders_by_permissions(orders, enable_buy, enable_sell)
        filtered_ids = {id(o) for o in filtered}
        pairs = [(o, rec) for (o, rec) in candidates if id(o) in filtered_ids]
        dropped_by_permission = [o for (o, _rec) in candidates if id(o) not in filtered_ids]
        for o in dropped_by_permission:
            self.logger.debug(f"candidate {o.symbol} {o.side} dropped by buy/sell permission filter")
        if not pairs:
            self._record_option_only_run(expert_instance_id, option_decisions, run_started_at)
            return []

        run_record: Dict[str, Any] = {}
        orders_to_update, orders_to_delete, symbol_prices, available_balance, max_per_instrument = (
            self._size_prioritized_orders(expert, expert_instance, expert_instance_id, pairs, ratio,
                                          run_record=run_record))
        for o in (orders_to_delete or []):
            self.logger.debug(f"candidate {o.symbol} {o.side} not funded by RM (qty=0) — dropped "
                              f"(temp-list flow: never persisted)")
        funded = [o for o in orders_to_update if o.quantity and o.quantity > 0]
        self.logger.info(f"Candidate sizing for expert {expert_instance_id}: {len(funded)} funded "
                         f"of {len(pairs)} candidate(s)")

        self._record_candidate_run(
            expert_instance_id=expert_instance_id,
            account_id=expert_instance.account_id,
            started_at=run_started_at,
            candidates=candidates,
            dropped_by_permission=dropped_by_permission,
            orders_to_update=orders_to_update,
            orders_to_delete=orders_to_delete,
            symbol_prices=symbol_prices,
            traces=run_record.get("traces"),
            context=self._run_context_with_permissions(
                run_record, enable_buy=enable_buy, enable_sell=enable_sell),
            extra_decisions=option_decisions,
        )
        return funded

    def _record_option_only_run(self, expert_instance_id: int,
                                option_decisions: List[Dict[str, Any]],
                                started_at: float) -> None:
        """A classic run holding only this pass's option entries (no equity was sized).

        Nothing when there are none: a pass with nothing to say writes no row, as before.
        """
        if not option_decisions:
            return
        try:
            from ba2_common.core.trade_store import inmem_trades_active
            if inmem_trades_active():
                return
            from ba2_common.core.risk_manager_run import MODE_CLASSIC, record_run
            expert_instance = get_instance(ExpertInstance, expert_instance_id)
            record_run(expert_instance_id=expert_instance_id,
                       account_id=getattr(expert_instance, "account_id", None),
                       mode=MODE_CLASSIC, decisions=option_decisions,
                       context={"option_entries_only": True}, started_at=started_at)
        except Exception as e:  # noqa: BLE001 -- observability must not fail the pass
            self.logger.warning(f"Failed to record the option entries of expert "
                                f"{expert_instance_id}'s pass: {e}")

    def _get_pending_orders_for_review(self, expert_instance_id: int) -> List[TradingOrder]:
        """Get all pending orders for an expert (RM-2: single JOIN, no N+1)."""
        try:
            from ba2_common.core.trade_store import inmem_trades_active, orders_where
            if inmem_trades_active():
                # BT store: PENDING orders AND their ExpertRecommendation rows both live in the
                # in-memory store (ExpertRecommendation is an in-mem model too, see
                # trade_store.IN_MEM_MODELS -- expanded 2026-07-18, senate-basket-dispatch
                # changeset). get_instance routes correctly either way; correlate the two by id
                # and keep only this expert's (rec.instance_id == expert_instance_id).
                from ba2_common.core.db import get_instance
                expert_orders = []
                seen_order_ids = set()
                for order in orders_where(statuses=[OrderStatus.PENDING]):
                    if order.id in seen_order_ids or not order.expert_recommendation_id:
                        continue
                    try:
                        rec = get_instance(ExpertRecommendation, order.expert_recommendation_id)
                    except Exception:  # noqa: BLE001 — a missing rec just excludes the order
                        rec = None
                    if rec is None or rec.instance_id != expert_instance_id:
                        continue
                    seen_order_ids.add(order.id)
                    expert_orders.append(order)
                self.logger.info(f"Found {len(expert_orders)} pending orders for review for expert {expert_instance_id}")
                return expert_orders
            with get_db() as session:
                # Single JOIN filtered by the expert instance, instead of loading every
                # pending order in the system and issuing one ExpertRecommendation lookup
                # per order (the previous O(N) pattern). select(TradingOrder) with
                # sqlmodel returns TradingOrder instances (not Row tuples).
                statement = (
                    select(TradingOrder)
                    .join(
                        ExpertRecommendation,
                        TradingOrder.expert_recommendation_id == ExpertRecommendation.id,
                    )
                    .where(
                        TradingOrder.status == OrderStatus.PENDING,
                        TradingOrder.expert_recommendation_id.is_not(None),
                        ExpertRecommendation.instance_id == expert_instance_id,
                    )
                )

                expert_orders = []
                seen_order_ids = set()  # Guard against any duplicate rows from the join
                for order in session.exec(statement).all():
                    if order.id in seen_order_ids:
                        continue
                    seen_order_ids.add(order.id)
                    expert_orders.append(order)
                    self.logger.debug(
                        f"Found pending order {order.id} for {order.symbol} (side: {order.side.value})"
                    )

                self.logger.info(f"Found {len(expert_orders)} pending orders for review for expert {expert_instance_id}")
                return expert_orders

        except Exception as e:
            absorb_if_benign(e)
            self.logger.error(f"Error getting pending orders for expert {expert_instance_id}: {e}", exc_info=True)
            return []
    
    def _filter_orders_by_permissions(self, orders: List[TradingOrder], enable_buy: bool, enable_sell: bool) -> List[TradingOrder]:
        """Filter orders based on expert buy/sell permissions."""
        filtered_orders = []
        
        for order in orders:
            if order.side == OrderDirection.BUY and enable_buy:
                filtered_orders.append(order)
                self.logger.debug(f"Including BUY order {order.id} for {order.symbol}")
            elif order.side == OrderDirection.SELL and enable_sell:
                filtered_orders.append(order)
                self.logger.debug(f"Including SELL order {order.id} for {order.symbol}")
            else:
                self.logger.debug(f"Skipping order {order.id} - {order.side.value} not enabled for {order.symbol}")
        
        self.logger.info(f"Filtered {len(filtered_orders)} orders from {len(orders)} based on permissions")
        return filtered_orders
    
    # ------------------------------------------------------------------------------------------
    # The sizing TRACE: the operands, captured where they are computed
    # ------------------------------------------------------------------------------------------
    def _open_trace(self, traces, order, **fields) -> Optional[Dict[str, Any]]:
        """Start this order's trace inside ``traces`` and return it (``None`` on failure).

        KEYED BY ``id(order)`` -- python identity -- because that is the ONE key both classic
        paths have. The candidate path's orders are transient and have no ``.id`` at all (see
        ``_record_candidate_run``), and identity separates two pending orders for the same
        symbol exactly as the order id did. Every order object survives the whole pass in the
        caller's list, so an id cannot be reused mid-run.

        NEVER RAISES: a trace is an observation of a sizing decision that has already been
        made, and losing one must cost the annotation, not the order.
        """
        try:
            trace: Dict[str, Any] = {}
            traces[id(order)] = trace
        except Exception as e:  # noqa: BLE001 -- observability must not fail the sizing loop
            self.logger.warning(f"Could not open a sizing trace for "
                                f"{getattr(order, 'symbol', '?')}: {e}")
            return None
        self._trace_note(trace, **fields)
        return trace

    def _trace_note(self, trace: Optional[Dict[str, Any]], **fields) -> None:
        """Record operands on a trace, dropping the ones that are not known.

        ABSENT means "not recorded" (the UI draws a dash); ``0`` means "measured, and it was
        zero" -- a real and different outcome for a quantity or a balance. So ``None`` values
        are dropped and zeros are kept.
        """
        if trace is None:
            return
        try:
            trace.update({k: v for k, v in fields.items() if v is not None})
        except Exception as e:  # noqa: BLE001 -- see _open_trace
            self.logger.warning(f"Could not record sizing operands {sorted(fields)}: {e}")

    def _trace_overwrite(self, trace: Optional[Dict[str, Any]], **fields) -> None:
        """Record operands INCLUDING the ones that are ``None``.

        The one case ``_trace_note`` cannot express: putting a field back to what it was
        when what it was is "nothing". Used by the weight revert, where the weight has
        already been written as the binding and has to be taken back off.
        """
        if trace is None:
            return
        try:
            trace.update(fields)
        except Exception as e:  # noqa: BLE001 -- see _open_trace
            self.logger.warning(f"Could not restore sizing operands {sorted(fields)}: {e}")

    def _clamp_binding(self, capped_by) -> Optional[str]:
        """The binding a sizer clamp means, or ``None`` when nothing clamped.

        A name the map does not know is REPORTED, not shrugged off: returning None quietly
        leaves ``risk_atr`` standing, so a clamp added to ``compute_risk_based_quantity``
        would show up as "the risk budget bound it" on every affected row until somebody
        happened to notice. None is still what is returned -- inventing a binding for an
        unknown clamp would be worse -- but the mismatch is now in the log, and
        ``test_the_map_covers_every_clamp_the_sizer_can_report`` fails at the map itself.
        """
        if capped_by is None:
            return None
        binding = _RISK_CLAMP_BINDINGS.get(capped_by)
        if binding is None:
            logger.warning(
                f"risk sizing reported an unknown clamp {capped_by!r}; the run record cannot "
                f"name the limit that bound this order and will report the sizing mode "
                f"instead. Add it to _RISK_CLAMP_BINDINGS.")
        return binding

    @staticmethod
    def _run_context_with_permissions(run_record, *, enable_buy, enable_sell) -> Dict[str, Any]:
        """The sizing pass's own context, plus the two permissions the CALLER read.

        The permissions gate which orders even reach the sizing, so they belong in the run's
        context; but they are read one level above the sizing core, by each entry point.

        No fall-back for the capital figures. ``_size_prioritized_orders`` fills the context
        before it returns, and if it does NOT return, neither entry point reaches the
        recorder at all -- so a "missing context" floor here could only ever have papered
        over a sizing pass that never happened.
        """
        context = dict(run_record.get("context") or {})
        context["enable_buy"] = enable_buy
        context["enable_sell"] = enable_sell
        return context

    @staticmethod
    def _ranking_fields(recommendation, instrument_configs, symbol) -> Dict[str, Any]:
        """What the RANKING saw for this order. Never raises (returns ``{}``).

        These are the two numbers that actually allocate, and they are recorded for REFUSED
        orders as well -- that is the point: the score of a symbol that lost IS the reason
        it lost, and it can only be read against the scores that won if every row carries it.

          score   ``compute_order_priority_score(profit%, confidence)`` -- the sort key the
                  funding order was built from, carried WITH its two inputs so the number can
                  be re-derived instead of trusted.
          weight  the per-instrument weight% the sized quantity is multiplied by, read from
                  the SAME map the sizing multiplies by, a few lines below.
        """
        try:
            profit_pct = getattr(recommendation, "expected_profit_percent", None)
            confidence = getattr(recommendation, "confidence", None)
            fields: Dict[str, Any] = {
                "score": round(compute_order_priority_score(profit_pct, confidence), 4),
                "profit_pct": None if profit_pct is None else float(profit_pct),
                "confidence": None if confidence is None else float(confidence),
            }
            config = (instrument_configs or {}).get(symbol)
            # ``.get("weight")`` with NO default: an instrument configured without a weight
            # is "not configured" (the UI draws a dash), never a recorded 100%.
            if isinstance(config, dict) and config.get("weight") is not None:
                fields["weight"] = float(config["weight"])
            return fields
        except Exception as e:  # noqa: BLE001 -- an annotation must not reach the sizing loop
            # SAID OUT LOUD. This costs the score column, which is the thing the record
            # exists for; swallowed, the run would look as though the ranking simply had
            # nothing to report. The module logger, because this is a staticmethod (the two
            # instance helpers beside it log through self.logger for the same reason).
            logger.warning(f"Could not read what the ranking saw for {symbol}: {e}")
            return {}

    @staticmethod
    def _run_context(*, balances, capital, max_per_instrument,
                     max_per_instrument_ratio) -> Dict[str, Any]:
        """The capital this pass sized against, as one record. Pure; never raises.

        ONE builder for both classic paths, from the two readings the sizing already took:
        the ``_available_balance_breakdown()`` it sized from and the capital mapping
        ``log_capital_mapping`` returned for that same breakdown. Nothing here reads the
        account again -- a second reading would describe a different instant than the
        quantities came from.

        A figure the sizing did not read is OMITTED. An account that publishes no capital
        description (the getattr seam, and every backtest double) leaves equity/tradable/
        factor absent rather than 0.0: a zero equity reads as a measured, broke account.
        """
        context: Dict[str, Any] = {}
        # The chain the reader follows: equity -> tradable (x margin factor) -> this expert's
        # allocation% -> virtual -> what its own open positions hold -> what is left.
        for key, source_key in (("equity", "balance"),
                                ("tradable_balance", "tradable_balance"),
                                ("margin_factor", "effective_factor"),
                                ("allocation_pct", "virtual_equity_pct")):
            value = (capital or {}).get(source_key)
            if value is not None:
                context[key] = value
        if balances is not None:
            context["virtual_balance"] = balances.virtual
            context["used_balance"] = balances.used
            context["available_balance"] = balances.available
        context["max_per_instrument"] = max_per_instrument
        context["max_per_instrument_ratio"] = max_per_instrument_ratio
        return context

    @staticmethod
    def _safe_instrument_config(expert) -> dict:
        """The expert's per-instrument weight map, or ``{}``. Never raises.

        Only ever used to ANNOTATE a run record, so a settings failure must cost the
        weight column and nothing else -- the sizing pass has already happened by the
        time this is asked.
        """
        try:
            return expert._get_enabled_instruments_config() or {}
        except Exception as e:  # noqa: BLE001 -- observability only
            # SAID OUT LOUD: this costs the whole Weight column, and an empty one reads as
            # "no instrument weights are configured" rather than "they could not be read".
            logger.warning(f"Could not read the instrument weight configuration for the run "
                           f"record; the Weight column will be empty: {e}")
            return {}

    def _decision_extras(self, order, traces, weights) -> Dict[str, Any]:
        """The ranking + sizing fields for one order's decision row, omitting the unknown.

        An ABSENT key means "not recorded", which the UI draws as a dash. A 0.0 would read as
        a measurement -- "scored zero", "no weight", "capped at nothing" -- which is a real
        and different outcome, so a value the pass did not produce is left out.

        ONE resolver for BOTH classic paths. The same function decorating both records is
        what makes the dialog able to render either without asking which manager wrote it.
        """
        trace = (traces or {}).get(id(order)) or {}
        row = {key: trace[key] for key in DECISION_TRACE_FIELDS
               if key in trace and trace[key] is not None}
        if "weight" not in row:
            # The caller-supplied weight map, for a record built without a sizing trace
            # (the DB path's own callers, and every stored run older than the trace).
            weight = (weights or {}).get(str(getattr(order, "symbol", "")).upper())
            if weight is not None:
                row["weight"] = float(weight)
        return row

    @staticmethod
    def _unfunded_reason(price, cap, extras) -> str:
        """Why this symbol got nothing, in the terms the BINDING names.

        The sentence and the ``binding`` column have to be the same claim. They were not:
        the sentence was re-derived by comparing the price against the FULL per-instrument
        cap, while the branch that actually refused had compared it against what was LEFT
        under that cap -- the cap minus this symbol's existing position, and after the regime
        scale. A half-invested symbol therefore showed "Binding: early_skip_cap" beside a
        sentence quoting a ceiling it never met, or (worse) a sentence blaming the budget.

        So each binding quotes ITS OWN operand, off the trace. Only a record with no trace at
        all -- every run written before the trace existed -- keeps the old comparison, which
        is the best that can be said when the operands were never captured.
        """
        if price is None:
            # UNMEASURABLE stays unmeasurable: with no price there is no way to say which
            # limit bound this order, and naming one would be a guess.
            return ("sized to zero; no price was available, so the binding "
                    "limit cannot be identified")
        price = float(price)
        binding = extras.get("binding")
        room = extras.get("cap_available")
        budget = extras.get("balance_before")

        if binding == BINDING_EARLY_SKIP_CAP and room is not None:
            return (f"one share at {price:,.2f} exceeds the {float(room):,.2f} this symbol "
                    f"had left under its per-instrument cap")
        if binding == BINDING_EARLY_SKIP_BALANCE and budget is not None:
            return (f"one share at {price:,.2f} exceeds the {float(budget):,.2f} of budget "
                    f"still unspent when this symbol's turn came")
        if binding == BINDING_INSTRUMENT_CAP and room is not None:
            return (f"sized to zero; the per-instrument cap left {float(room):,.2f} for this "
                    f"symbol, not enough for a share at {price:,.2f}")
        if binding == BINDING_BALANCE and budget is not None:
            return (f"sized to zero; the {float(budget):,.2f} of budget still unspent did "
                    f"not cover a share at {price:,.2f}")
        if binding == BINDING_MEMBER_SHARE:
            room = extras.get("member_share_room")
            if room is None:
                return ("refused; the member's share of the sleeve could not be measured, so its "
                        "structure_share cap cannot be kept")
            return (f"sized to zero; the member's structure_share cap left {float(room):,.2f} for "
                    f"this entry, not enough for one {'round lot' if extras.get('lot_size') else 'share'} "
                    f"at {price:,.2f}")
        if binding == BINDING_LOT_SIZE:
            return ("sized below one whole round lot, so nothing was bought — a partial lot "
                    "is unusable to the strategy that asked for the lot size")
        if binding == BINDING_RISK_ATR:
            # Only when the sizer actually DIVIDED the budget -- ``qty_by_risk`` is recorded
            # at that division and nowhere else. Before it, the sizer can refuse for want of
            # equity, of a budget, or of any stop to measure against, and then neither the
            # budget nor the stop distance is on this row for the sentence to point at. Its
            # own words are, so they are what is quoted.
            if extras.get("qty_by_risk") is None:
                refusal = extras.get("refusal_reason")
                return (f"risk-based sizing refused before sizing: {refusal}" if refusal
                        else "risk-based sizing bought no shares and gave no reason")
            return ("risk-based sizing bought no shares: the risk budget on this row does "
                    "not cover one share at the stop distance recorded beside it")
        if binding is not None:
            # A binding this sentence has no wording for. Named rather than guessed at --
            # the column and the sentence still agree, which is the property that matters.
            return f"sized to zero; the binding constraint was {binding}"

        # NO TRACE: a legacy row. Same comparison it has always carried.
        if cap is not None and price > float(cap):
            return (f"one share at {price:,.2f} exceeds the "
                    f"{float(cap):,.2f} per-instrument cap")
        return ("sized to zero; the remaining budget did not cover one "
                f"share at {price:,.2f}")

    def _build_run_decisions(self, *, received, permission_keys, recommended_keys,
                             funded_by_key, unfunded_keys, prices, cap,
                             traces=None, weights=None) -> List[Dict[str, Any]]:
        """One decision row per RECEIVED order -- the SAME builder for both classic paths.

        Keyed by ``id(order)`` throughout (see ``_open_trace``): the DB path's orders have a
        persisted id and the candidate path's do not, and identity is the one key both have.
        It separates two pending orders carrying the same symbol just as the order id did,
        which collapsing by ticker would not.

        Ordered by the RECEIVED list, so the record reads in the order the manager actually
        worked rather than in the order the outcomes happened to be collected.

        ``recommended_keys`` is ``None`` on a path where an order CANNOT lose its
        recommendation (the candidate path receives ``(order, rec)`` pairs by construction);
        passing a set opts into the DB path's missing-recommendation gate. None is not an
        empty set: an empty set would refuse every order as unranked.
        """
        from ba2_common.core.risk_manager_run import (
            OUTCOME_FUNDED, OUTCOME_NO_RECOMMENDATION, OUTCOME_PERMISSION, OUTCOME_UNFUNDED,
            decision)

        decisions: List[Dict[str, Any]] = []
        for order in (received or []):
            symbol = order.symbol
            side = getattr(order.side, "value", order.side)
            key = id(order)
            extras = self._decision_extras(order, traces, weights)
            if key in permission_keys:
                # No extras: it was dropped BEFORE the ranking, so it has no rank, no score
                # and no binding limit. Inventing any of them would put it in a funding
                # order it never entered.
                decisions.append(decision(
                    symbol, OUTCOME_PERMISSION,
                    f"{side} entries are disabled for this expert", side=side))
            elif recommended_keys is not None and key not in recommended_keys:
                decisions.append(decision(
                    symbol, OUTCOME_NO_RECOMMENDATION,
                    "no linked recommendation, so the order could not be ranked "
                    "against the others", side=side, **extras))
            elif key in funded_by_key:
                raw_qty = funded_by_key[key].quantity
                if raw_qty is None:
                    # UNMEASURABLE, not zero. The sizing pass put this order in the FUNDED
                    # list, so it will be submitted; a 0 here would record it as "funded at
                    # nothing" -- a size the reader could reconcile against the cap and
                    # believe. The quantity key is omitted entirely and the defect is named
                    # instead. Not raised: the caller is wrapped, and a raise would lose the
                    # record for every OTHER symbol in the run.
                    decisions.append(decision(
                        symbol, OUTCOME_FUNDED,
                        "funded, but the order carries no quantity — the size is "
                        "UNMEASURABLE (not zero); repair the order's quantity",
                        side=side, **extras))
                    continue
                qty = float(raw_qty)
                price = prices.get(symbol)
                # The cost is stated because the cap it is measured against is in the run's
                # context -- a funded row the reader can check, beside the refused ones they
                # came for.
                cost = None if price is None else round(qty * float(price), 2)
                decisions.append(decision(
                    symbol, OUTCOME_FUNDED,
                    (f"funded at {qty:g}" if cost is None
                     else f"funded at {qty:g} (~{cost:,.2f})"),
                    quantity=qty, side=side, price=price, cost=cost, **extras))
            elif key in unfunded_keys:
                price = prices.get(symbol)
                decisions.append(decision(symbol, OUTCOME_UNFUNDED,
                                          self._unfunded_reason(price, cap, extras),
                                          side=side, price=price, **extras))
            else:
                # Reached the sizing core and came back neither funded nor deleted --
                # possible when automated opening is on but the delete pass was skipped.
                # Recorded as unexplained rather than dropped, so an uninstrumented path is
                # visible instead of silently absent.
                decisions.append(decision(
                    symbol, OUTCOME_UNFUNDED,
                    "not funded by the sizing pass and not queued for deletion",
                    side=side, **extras))
        return decisions

    def _record_classic_run(self, *, expert_instance_id, account_id, started_at,
                            pending_orders, dropped_by_permission,
                            orders_with_recommendations, orders_to_update,
                            orders_to_delete, symbol_prices, context,
                            instrument_weights=None, traces=None) -> None:
        """Turn this pass's drop points into one ``RiskManagerRun`` (the DB-pending path).

        Every drop point is represented: the permission filter, the missing-recommendation
        gate, and the sizing core's funded/unfunded split. The rows themselves are built by
        ``_build_run_decisions``, shared with the live candidate path.

        ``traces``: the sizing core's per-order operands (``_size_prioritized_orders``'
        ``run_record``). Optional -- a record without one still writes every row, just
        without the ranking and sizing columns.

        ``instrument_weights``: the weight map, for a caller that has no trace. The trace
        carries the weight the sizing ACTUALLY multiplied by and wins when both are present.
        """
        try:
            # The backtest check comes FIRST, before any decision is built. record_run
            # refuses in a backtest too, but by then this method would already have walked
            # every pending order and formatted a sentence for each -- per bar, per expert,
            # per GA trial. The guard is only cheap if it is asked first.
            from ba2_common.core.trade_store import inmem_trades_active
            if inmem_trades_active():
                return

            from ba2_common.core.risk_manager_run import MODE_CLASSIC, record_run

            weights: Dict[str, float] = {}
            for _sym, _cfg in (instrument_weights or {}).items():
                if isinstance(_cfg, dict) and _cfg.get("weight") is not None:
                    weights[str(_sym).upper()] = float(_cfg["weight"])

            # WHAT THE RANKING SAW, for every order that reached it -- including the ones the
            # sizing core never traced, because it never sized them (no price, an error) or
            # because this caller took no trace at all. The SAME ``_ranking_fields`` the
            # sizing core uses, so "what the ranking saw" has one definition; the trace wins
            # where both speak, since it was taken at the decision itself.
            merged: Dict[int, Dict[str, Any]] = {}
            for _order, _rec in (orders_with_recommendations or []):
                merged[id(_order)] = self._ranking_fields(_rec, None, _order.symbol)
            for _key, _trace in (traces or {}).items():
                merged[_key] = {**merged.get(_key, {}), **_trace}

            decisions = self._build_run_decisions(
                received=pending_orders or [],
                permission_keys={id(o) for o in (dropped_by_permission or [])},
                recommended_keys={id(o) for o, _rec in (orders_with_recommendations or [])},
                funded_by_key={id(o): o for o in (orders_to_update or [])},
                unfunded_keys={id(o) for o in (orders_to_delete or [])},
                prices=symbol_prices or {},
                cap=context.get("max_per_instrument"),
                traces=merged, weights=weights)

            record_run(expert_instance_id=expert_instance_id, account_id=account_id,
                       mode=MODE_CLASSIC, decisions=decisions, context=context,
                       started_at=started_at)
        except Exception as e:  # noqa: BLE001 -- observability must not fail the sizing pass
            self.logger.warning(
                f"Failed to record classic risk-manager run for expert "
                f"{expert_instance_id}: {e}")

    def _record_candidate_run(self, *, expert_instance_id, account_id, started_at,
                              candidates, dropped_by_permission,
                              orders_to_update, orders_to_delete, symbol_prices,
                              context, traces=None, extra_decisions=None) -> None:
        """The in-memory-candidate twin of ``_record_classic_run``.

        ``size_candidate_orders`` (the LIVE enter path) never persists a qty=0 order — that
        is the whole point of it, see its docstring — so there is no order ``.id`` to key
        decisions by. Candidates are correlated by python IDENTITY (``id(order)``) instead,
        the same technique the permission filter a few lines up in ``size_candidate_orders``
        already uses; object identity survives ``_size_prioritized_orders`` because it mutates
        the SAME order objects in place rather than returning new ones. The shared builder
        keys BOTH paths that way, so the two records cannot drift apart.

        No ``OUTCOME_NO_RECOMMENDATION`` case here, unlike the DB path (hence
        ``recommended_keys=None``): every candidate this method receives already carries its
        ``ExpertRecommendation`` by construction (a ``(order, rec)`` pair) — the DB path's
        pending orders can lose that link, candidates never had one to lose.

        Found 2026-09-02: this recording was wired ONLY into ``review_and_prioritize_pending_
        orders`` (the DB-pending-order path), which dev's live orders do not actually go
        through (they arrive already-sized via this method), leaving ``risk_manager_run``
        permanently empty despite the classic manager genuinely running every day.

        Found 2026-09-11: and when it was wired in, it built its rows by hand instead of
        through the DB path's builder — so the score/weight columns 5edf15de added showed a
        dash on every row of every run production has ever recorded.
        """
        try:
            from ba2_common.core.replay.decision_record import note_sizing_run, sizing_frame_open
            from ba2_common.core.trade_store import inmem_trades_active
            in_backtest = inmem_trades_active()
            # A backtest builds this explanation only for an open decision ``size`` step (never
            # today: capture is a live feature), so a backtest is exactly as before.
            if in_backtest and not sizing_frame_open():
                return

            from ba2_common.core.risk_manager_run import MODE_CLASSIC, record_run

            decisions = self._build_run_decisions(
                received=[o for o, _rec in (candidates or [])],
                permission_keys={id(o) for o in (dropped_by_permission or [])},
                recommended_keys=None,
                funded_by_key={id(o): o for o in (orders_to_update or [])},
                unfunded_keys={id(o) for o in (orders_to_delete or [])},
                prices=symbol_prices or {},
                cap=context.get("max_per_instrument"),
                traces=traces)
            # The pass's option entries (sized by their own actions), after the ranked
            # equity rows: they carry no rank, so the funding order above is untouched.
            decisions = list(decisions) + list(extra_decisions or [])

            # The RM's own explanation, handed to the open decision ``size`` step BEFORE the row is
            # written: the same decisions/context live capture and a backtest both get.
            note_sizing_run(decisions, context)
            if in_backtest:
                return

            record_run(expert_instance_id=expert_instance_id, account_id=account_id,
                       mode=MODE_CLASSIC, decisions=decisions, context=context,
                       started_at=started_at)
        except Exception as e:  # noqa: BLE001 -- observability must not fail the sizing pass
            self.logger.warning(
                f"Failed to record candidate risk-manager run for expert "
                f"{expert_instance_id}: {e}")

    def _get_orders_with_recommendations(self, orders: List[TradingOrder]) -> List[Tuple[TradingOrder, ExpertRecommendation]]:
        """Get orders with their linked recommendations.

        RM-2: batch-fetch all recommendations in a single query instead of one
        ``session.get`` per order (the previous N+1).
        """
        orders_with_recommendations = []

        try:
            rec_ids = {o.expert_recommendation_id for o in orders if o.expert_recommendation_id}
            if not rec_ids:
                return []

            from ba2_common.core.trade_store import inmem_trades_active
            if inmem_trades_active():
                # BT store: ExpertRecommendation is an in-mem model too (see trade_store.
                # IN_MEM_MODELS) — a raw ``select()`` bypasses that store and would find
                # nothing (rows never touch the real :memory: SQLite table), so fetch by id
                # through get_instance (routed) instead of the bulk SELECT below.
                recs_by_id = {}
                for rec_id in rec_ids:
                    try:
                        recs_by_id[rec_id] = get_instance(ExpertRecommendation, rec_id)
                    except Exception:  # noqa: BLE001 — a missing rec just excludes the order
                        continue
            else:
                with get_db() as session:
                    rows = session.exec(
                        select(ExpertRecommendation).where(ExpertRecommendation.id.in_(rec_ids))
                    ).all()
                    recs_by_id = {rec.id: rec for rec in rows}

            for order in orders:
                recommendation = recs_by_id.get(order.expert_recommendation_id)
                if recommendation:
                    # Include even when expected_profit_percent is None/0.0 —
                    # prioritization is confidence-aware (RM-3/EX-5), so experts
                    # that don't estimate profit are ranked by conviction, not dropped.
                    orders_with_recommendations.append((order, recommendation))
                else:
                    self.logger.debug(f"Order {order.id} has no linked recommendation")

        except Exception as e:
            absorb_if_benign(e)
            self.logger.error(f"Error getting recommendations for orders: {e}", exc_info=True)

        self.logger.debug(f"Found {len(orders_with_recommendations)} orders with valid recommendations")
        return orders_with_recommendations
    
    def _prioritize_orders_by_profit(self, orders_with_recommendations: List[Tuple[TradingOrder, ExpertRecommendation]]) -> List[Tuple[TradingOrder, ExpertRecommendation]]:
        """Sort orders by a confidence-aware priority score (descending).

        See compute_order_priority_score: profit weighted by confidence, with a
        confidence-ordered fallback band for experts that don't estimate profit so
        they are not permanently starved (RM-3/EX-5).
        """
        try:
            prioritized = sorted(
                orders_with_recommendations,
                key=lambda x: compute_order_priority_score(
                    x[1].expected_profit_percent, x[1].confidence
                ),
                reverse=True
            )

            self.logger.debug(f"Prioritized {len(prioritized)} orders by confidence-aware score")
            for i, (order, rec) in enumerate(prioritized[:5]):  # Log top 5
                score = compute_order_priority_score(rec.expected_profit_percent, rec.confidence)
                self.logger.debug(
                    f"#{i+1}: {order.symbol} - score={score:.3f} "
                    f"(profit={rec.expected_profit_percent or 0.0:.2f}%, conf={rec.confidence or 0.0:.0f})"
                )

            return prioritized

        except Exception as e:
            absorb_if_benign(e)
            self.logger.error(f"Error prioritizing orders by score: {e}", exc_info=True)
            return orders_with_recommendations
    
    def _get_existing_allocations(self, expert_instance_id: int) -> Dict[str, float]:
        """Get existing allocations per instrument for the expert."""
        allocations = {}

        try:
            from ba2_common.core.trade_store import transactions_where, orders_where, inmem_trades_active

            # Get existing transactions for this expert that still HOLD capital -- WAITING, OPENED and
            # CLOSING (a resting close has not released the position; dual-path: the
            # in-memory store in a backtest, SQLite in live — same rows either way).
            transactions = transactions_where(
                expert_id=expert_instance_id,
                statuses=list(CAPITAL_HOLDING_TRANSACTION_STATUSES))

            for transaction in transactions:
                symbol = transaction.symbol
                # Prefer open_price (capital allocated when the position opened).
                # WAITING transactions may lack open_price; in that case estimate
                # committed capital from the linked pending order's limit/stop price
                # so the per-instrument cap isn't undercounted (RM-4).
                fallback_price = None
                if not transaction.open_price and transaction.quantity:
                    # Use the store/SQLite accessor rather than the ORM relationship: store objects
                    # aren't session-bound, so ``transaction.trading_orders`` can't lazy-load.
                    txn_orders = orders_where(transaction_id=transaction.id)
                    for o in txn_orders:
                        fallback_price = o.limit_price or o.open_price or o.stop_price
                        if fallback_price:
                            break
                    if not fallback_price:
                        self.logger.warning(
                            f"WAITING transaction {transaction.id} ({symbol}) has no open_price "
                            f"and no order price; counting allocation as 0 "
                            f"(may understate committed capital)"
                        )
                current_value = estimate_transaction_allocation(
                    transaction.quantity, transaction.open_price, fallback_price
                )

                allocations[symbol] = allocations.get(symbol, 0.0) + current_value

            self.logger.debug(f"Found existing allocations for expert {expert_instance_id}: {allocations}")

        except Exception as e:
            self.logger.error(f"Error getting existing allocations for expert {expert_instance_id}: {e}", exc_info=True)
            raise  # Re-raise to propagate error to caller

        return allocations
    
    def _calculate_order_quantities(
        self,
        prioritized_orders: List[Tuple[TradingOrder, ExpertRecommendation]],
        total_virtual_balance: float,
        max_equity_per_instrument: float,
        existing_allocations: Dict[str, float],
        account: AccountInterface,
        expert: 'MarketExpertInterface',
        traces: Optional[Dict[int, Dict[str, Any]]] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> List[TradingOrder]:
        """Calculate appropriate quantities for each order.

        Args:
            prioritized_orders: List of (order, recommendation) tuples sorted by profit
            total_virtual_balance: Total available balance for trading
            max_equity_per_instrument: Maximum allocation per instrument
            existing_allocations: Dict of symbol -> allocated amount
            account: Account instance for fetching current prices
            expert: Expert instance for accessing instrument weight configurations
            traces: OUT map ``id(order) -> operands`` for the run record. Filled from the
                values this method already computes -- the rank it funded in, the two share
                ceilings, the balance before and after, and the BRANCH that set the final
                quantity (``binding``). Observation only: nothing read back, nothing that can
                change a quantity, and every write guarded (see ``_open_trace``).
            context: OUT dict for the run record's per-run figures, extended here with the
                knobs only this method reads (sizing mode, diversification, regime scale,
                commission). ``None`` for both is exactly today's behaviour.
        """
        updated_orders = []
        remaining_balance = total_virtual_balance
        early_skipped_count = 0  # Track orders skipped early due to unaffordability
        instrument_allocations = existing_allocations.copy()
        # A caller that wants no record still writes into a throwaway, so the loop below has
        # one shape instead of a `if traces is not None` beside every operand it captures.
        if traces is None:
            traces = {}
        if context is None:
            context = {}

        # Get instrument weight configurations from expert settings
        instrument_configs = expert._get_enabled_instruments_config()
        self.logger.debug(f"Retrieved instrument weight configurations: {len(instrument_configs)} instruments")

        # Diversification factor (RM-5): configurable per expert. Defaults to 1.0 (off)
        # so diversification is governed by the per-instrument cap; when set < 1.0 and
        # multiple instruments still have headroom, only this fraction of the available
        # equity is used for a single instrument, reserving the rest for others.
        diversification_factor = expert.get_setting_with_interface_default(
            'diversification_factor', log_warning=False
        )
        if diversification_factor is None:
            diversification_factor = 1.0

        # Position sizing mode (risk_atr -> size by distance-to-stop; B2 doc #1).
        sizing_mode = expert.get_setting_with_interface_default('sizing_mode', log_warning=False) or 'notional'
        if sizing_mode == 'risk_atr':
            self.logger.info("Sizing mode: risk_atr (risk-based ATR position sizing)")

        # REGIME OVERLAY (size): shrink/grow the per-instrument cap while the benchmark is
        # stressed. Applied to the CAP so it bites in BOTH sizing modes -- notional sizes straight
        # off this number, and risk_atr passes it as max_position_value. risk_atr additionally
        # scales risk_per_trade_pct (see _risk_atr_quantity); both terms are linear in the scale,
        # and quantity is the min of them, so the position scales by exactly the factor either way
        # rather than by its square. 1.0 (the default, and the value in an unstressed bar) leaves
        # the arithmetic bit-for-bit unchanged.
        # ONE function (per_instrument_cap.regime_scaled_cap) for this and the account's
        # pre-submit validation, so the account never refuses an order this sized.
        from ba2_common.core.per_instrument_cap import regime_scaled_cap
        cap = regime_scaled_cap(expert, max_equity_per_instrument)
        risk_scale = cap.regime_scale
        if risk_scale != 1.0:
            self.logger.info(
                f"Regime overlay: stressed market -> regime_risk_scale={risk_scale:g}, "
                f"max per instrument ${max_equity_per_instrument:.2f} -> ${cap.value:.2f}")
            max_equity_per_instrument = cap.value

        # The knobs only THIS method reads, into the run record. The regime scale is recorded
        # ALWAYS -- 1.0 is the answer "the market was not stressed", and leaving it out would
        # make an unstressed run indistinguishable from a run of the code that had no overlay.
        # The scaled cap is recorded only when it differs, since otherwise it is the cap
        # already in the context and a second identical number invites a hunt for the change.
        context["sizing_mode"] = sizing_mode
        context["diversification_factor"] = diversification_factor
        context["regime_risk_scale"] = risk_scale
        if risk_scale != 1.0:
            context["max_per_instrument_scaled"] = max_equity_per_instrument

        # Group orders by symbol for diversity calculation
        orders_by_symbol = {}
        for order, recommendation in prioritized_orders:
            symbol = order.symbol
            if symbol not in orders_by_symbol:
                orders_by_symbol[symbol] = []
            orders_by_symbol[symbol].append((order, recommendation))
        
        self.logger.info(f"Processing {len(prioritized_orders)} orders across {len(orders_by_symbol)} instruments")
        self.logger.debug(f"Available balance: ${remaining_balance:.2f}, Max per instrument: ${max_equity_per_instrument:.2f}")
        
        # Fetch all prices at once (bulk fetching)
        all_symbols = list(set(order.symbol for order, _ in prioritized_orders))
        self.logger.debug(f"Fetching prices for {len(all_symbols)} symbols in bulk")
        symbol_prices = account.get_instrument_current_price(all_symbols)
        self.logger.info(f"Bulk fetched {len(symbol_prices)} prices in single API call")

        # FRACTIONAL SHARES: never here. This risk manager ALWAYS arms a protective stop --
        # the ruleset's own SL, else the safeguard stop (notional) or the risk stop
        # (risk_atr) -- and a broker will not carry a fractional protective order (see
        # share_grid "NO FRACTIONS UNDER PROTECTIVE ORDERS"). An opted-in expert is told so
        # and sized in whole shares, i.e. exactly as before the setting existed: no broker
        # lookup, every unit below is the whole share. The grid plumbing stays so a broker
        # that can protect a fraction only needs this line changed.
        if expert.get_setting_with_interface_default('allow_fractional_shares', log_warning=False):
            self.logger.warning(
                f"allow_fractional_shares is ignored by the classic risk manager: it always "
                f"attaches a stop-loss, and {PROTECTIVE_ORDERS_BLOCK_FRACTIONAL}. "
                f"Sizing in whole shares.")
            context["allow_fractional_shares_ignored"] = True
        allow_fractional = False
        fractionable_by_symbol = self._fractionable_by_symbol(account, all_symbols,
                                                              allow_fractional)
        context["allow_fractional_shares"] = allow_fractional
        
        # STRUCTURE-SHARE CAP of a stock-entry style member (O_CC / O_PP). Opt-in per candidate: only an
        # order whose ``data`` carries ``member_share_cap`` (the fired BuyAction's rule has a
        # structure_share leaf) is touched; for every other order none of the three names below is ever
        # read, and the share book is never queried. The snapshot is taken lazily, once per pass.
        member_snapshot = None
        member_granted: Dict[int, float] = {}

        # ``rank`` is the 1-based position in the FUNDING order -- the list is already sorted by
        # the priority score, so rank 1 is served first and the budget runs out somewhere down
        # this loop. It is the single most useful thing the record can carry: a refused symbol's
        # rank, next to the ranks that got the money, IS the explanation for its refusal.
        for rank, (order, recommendation) in enumerate(prioritized_orders, 1):
            trace = None    # bound BEFORE the try, so the handler can always reach it
            try:
                symbol = order.symbol
                current_allocation = instrument_allocations.get(symbol, 0.0)
                available_for_instrument = max_equity_per_instrument - current_allocation
                trace = self._open_trace(
                    traces, order, rank=rank,
                    existing_allocation=current_allocation,
                    cap_available=available_for_instrument,
                    balance_before=remaining_balance,
                    **self._ranking_fields(recommendation, instrument_configs, symbol))

                # Get current market price from bulk-fetched prices
                current_price = symbol_prices.get(symbol) if symbol_prices else None
                if current_price is None:
                    self.logger.error(f"Could not get current price for {symbol}, skipping order {order.id}")
                    order.quantity = 0
                    self._trace_note(trace, binding=BINDING_NO_PRICE, quantity=0,
                                     balance_after=remaining_balance)
                    updated_orders.append(order)
                    continue
                # the anchor of the size (budget / price) and of the safeguard stop below: on an
                # intraday clock it must be the decision price, never a daily bar
                require_decision_price(current_price, what="position size", symbol=symbol)
                self._trace_note(trace, price=current_price)

                member_cap = member_share_cap_of(order)
                member_bound = False
                if member_cap is not None:
                    member_tag, member_pct = member_cap
                    from ba2_common.core import OptionRiskManagement as orm
                    if member_snapshot is None:
                        member_snapshot = orm.member_share_snapshot(account, expert.id)
                    headroom = orm.member_headroom(member_snapshot, member_tag, member_pct,
                                                   member_granted.get(member_tag, 0.0))
                    lot_for_member = int((order.data or {}).get("lot_size") or 0)
                    member_unit_cost = current_price * max(lot_for_member, 1)
                    self._trace_note(trace, member_share_room=headroom.room)
                    if headroom.room is None:
                        self.logger.error(
                            f"  Order {order.id} ({symbol}) REFUSED: member {member_tag}'s share is "
                            f"UNMEASURABLE ({'; '.join(headroom.unmeasurable)}); its structure_share "
                            f"cap of {member_pct:g}% cannot be kept, and unknown is never read as zero")
                        order.quantity = 0
                        self._trace_note(trace, binding=BINDING_MEMBER_SHARE, quantity=0,
                                         balance_after=remaining_balance)
                        updated_orders.append(order)
                        continue
                    if headroom.room < member_unit_cost:
                        self.logger.warning(
                            f"  Order {order.id} ({symbol}) REFUSED by member share: member "
                            f"{member_tag} holds ${headroom.committed:,.2f} and was granted "
                            f"${headroom.granted:,.2f} this pass against its {member_pct:g}% cap of "
                            f"${headroom.equity:,.2f}; ${max(headroom.room, 0.0):,.2f} left is less than "
                            f"one {'lot' if lot_for_member else 'share'} (${member_unit_cost:,.2f})")
                        order.quantity = 0
                        self._trace_note(trace, binding=BINDING_MEMBER_SHARE, quantity=0,
                                         balance_after=remaining_balance)
                        updated_orders.append(order)
                        continue
                    if headroom.room < available_for_instrument:
                        member_bound = True
                        self.logger.info(
                            f"  Member share clamp: member {member_tag} ({member_pct:g}% cap) has "
                            f"${headroom.room:,.2f} left, below the per-instrument "
                            f"${available_for_instrument:,.2f}")
                        available_for_instrument = headroom.room

                # THE GRID for this symbol: 1.0 (whole shares) unless the expert opted in AND
                # the broker said True AND no round lot applies. ``min_share_cost`` is what
                # "can afford one unit" means on that grid -- a share, or a sliver of one.
                unit = self._quantity_unit(order, fractionable_by_symbol.get(symbol),
                                           allow_fractional)
                whole_grid = is_whole_grid(unit)
                min_share_cost = current_price * unit
                if not whole_grid:
                    self._trace_note(trace, quantity_unit=unit)

                # Log calculation inputs
                self.logger.info(f"Order {order.id} ({symbol}) - Calculating quantity:")
                self.logger.info(f"  Inputs: price=${current_price:.2f}, remaining_balance=${remaining_balance:.2f}, "
                               f"max_per_instrument=${max_equity_per_instrument:.2f}, "
                               f"current_allocation=${current_allocation:.2f}, "
                               f"available_for_instrument=${available_for_instrument:.2f}")
                self.logger.debug(f"  ROI={recommendation.expected_profit_percent:.2f}%")
                
                # EARLY AFFORDABILITY CHECK: Skip if can't afford even 1 share within the
                # per-instrument limit. The order is marked qty=0 -> deleted (transaction
                # cancelled) rather than left stuck PENDING. Respects the user's limit with
                # no special-case bypass.
                if available_for_instrument < min_share_cost:
                    self.logger.warning(f"  ⚡ EARLY SKIP: {symbol} price ${current_price:.2f} exceeds available per-instrument "
                                      f"${available_for_instrument:.2f} (can't afford 1 share within limit) - marking for deletion")
                    order.quantity = 0
                    early_skipped_count += 1
                    self._trace_note(trace, binding=BINDING_EARLY_SKIP_CAP, quantity=0,
                                     balance_after=remaining_balance)
                    updated_orders.append(order)
                    continue

                if remaining_balance < min_share_cost:
                    self.logger.warning(f"  ⚡ EARLY SKIP: {symbol} price ${current_price:.2f} exceeds remaining balance "
                                      f"${remaining_balance:.2f} (can't afford 1 share) - marking for deletion")
                    order.quantity = 0
                    early_skipped_count += 1
                    self._trace_note(trace, binding=BINDING_EARLY_SKIP_BALANCE, quantity=0,
                                     balance_after=remaining_balance)
                    updated_orders.append(order)
                    continue

                try:
                    # RISK-BASED SIZING (risk_atr): size by the distance to the stop so the
                    # dollar loss if stopped out is capped at risk_per_trade_pct of equity.
                    sized_by_risk = False
                    quantity = 0
                    if sizing_mode == 'risk_atr':
                        sized_by_risk = True
                        quantity = self._risk_atr_quantity(
                            order, symbol, current_price, expert,
                            max_position_value=available_for_instrument,
                            available_balance=remaining_balance,
                            account=account,
                            trace=trace,
                            context=context,
                            quantity_unit=unit,
                        )
                    else:
                        # notional mode still sizes purely by equity/balance below (unaffected), but
                        # a strategy whose exit conditions set NO stop-loss must not trade fully
                        # unprotected just because it isn't in risk_atr mode -- attach the same
                        # safeguard stop here (quantity-neutral: it only sets order.stop_price so the
                        # existing bracket mechanism creates a protective SL leg).
                        self._ensure_safeguard_stop(order, symbol, current_price, expert, trace=trace)
                except HistoryUnavailable as e:
                    # the history the stop / size depends on is not usable (lock timeout, gap, stale corporate actions, a symbol too new for
                    # the window): the order is REFUSED loudly, never sized or protected on a silently missing ATR
                    self.logger.error(f"  Order {order.id} ({symbol}) REFUSED: history unavailable ({type(e).__name__}: {e})")
                    order.quantity = 0
                    self._trace_note(trace, binding="history_unavailable", quantity=0, balance_after=remaining_balance)
                    updated_orders.append(order)
                    continue

                if not sized_by_risk:
                    # Calculate maximum affordable quantity based on available equity per instrument
                    max_quantity_by_instrument = max(0, available_for_instrument / current_price) if current_price > 0 else 0
                
                    # Calculate maximum affordable quantity based on remaining total balance.
                    # Commission is RESERVED first: the fill costs qty*price + commission, so
                    # dividing raw cash by price over-sizes by up to one commission's worth. At
                    # near-full deployment that produced an order which fitted in cash but not in
                    # cash+commission, tripping the engine's cash-secured safeguard (and, when
                    # even one share no longer fitted, cancelling the order outright).
                    _commission = self._commission_per_trade(account)
                    max_quantity_by_balance = (max(0, (remaining_balance - _commission) / current_price)
                                               if current_price > 0 else 0)

                    self.logger.info(f"  Calculated: max_qty_by_instrument={max_quantity_by_instrument:.2f} shares, "
                                   f"max_qty_by_balance={max_quantity_by_balance:.2f} shares")
                    self._trace_note(trace,
                                     max_qty_by_instrument=max_quantity_by_instrument,
                                     max_qty_by_balance=max_quantity_by_balance)
                    # The commission the balance ceiling reserved -- an ACCOUNT setting, read
                    # here, so the record carries the figure the sizing actually used rather
                    # than a re-read of a settings row that may have changed since.
                    context["commission_per_trade"] = _commission

                    # Standard allocation logic — respect the user's per-instrument limit.
                    # No special-case bypass: a symbol whose 1-share price exceeds the cap is
                    # simply not bought (early-skipped above), never forced through at qty=1.
                    if available_for_instrument <= 0:
                        quantity = 0
                        self._trace_note(trace, binding=BINDING_INSTRUMENT_CAP)
                        self.logger.info(f"  Result: quantity=0 (no available equity for {symbol}, limit exceeded)")
                    elif remaining_balance <= min_share_cost:
                        quantity = 0
                        self._trace_note(trace, binding=BINDING_BALANCE)
                        self.logger.info(f"  Result: quantity=0 (insufficient remaining balance: ${remaining_balance:.2f} < ${current_price:.2f})")
                    else:
                        # Use the minimum of the two constraints
                        max_quantity = min(max_quantity_by_instrument, max_quantity_by_balance)
                        # WHICH of the two the min took, recorded AT the min. Reading it back
                        # off the two numbers afterwards is a coin toss whenever they are
                        # equal -- which is the normal case for a fully deployed expert.
                        self._trace_note(
                            trace,
                            binding=(BINDING_INSTRUMENT_CAP
                                     if max_quantity_by_instrument <= max_quantity_by_balance
                                     else BINDING_BALANCE))
                        self.logger.info(f"  Using min of constraints: max_quantity={max_quantity:.2f} shares")

                        # For diversification, prefer smaller positions when multiple instruments available
                        num_remaining_instruments = len([s for s in orders_by_symbol.keys()
                                                       if instrument_allocations.get(s, 0) < max_equity_per_instrument])

                        if num_remaining_instruments > 1 and diversification_factor < 1.0:
                            # Reserve some balance for other instruments (configurable, RM-5;
                            # default 1.0 = off, so this only runs when explicitly lowered)
                            original_max = max_quantity
                            max_quantity *= diversification_factor
                            self._trace_note(trace, binding=BINDING_DIVERSIFICATION)
                            self.logger.info(f"  Diversification ({num_remaining_instruments} remaining instruments): "
                                          f"applied factor {diversification_factor}: {original_max:.2f} -> {max_quantity:.2f} shares")

                        # First rounding: onto the grid. ``int`` on whole shares exactly as
                        # before; the shared grid's floor on a fractional one.
                        quantity = (max(0, int(max_quantity)) if whole_grid
                                    else floor_to_unit(max_quantity, unit))
                        self.logger.info(f"  First rounding: {max_quantity:.2f} -> {quantity} shares "
                                         f"({'int conversion' if whole_grid else f'fractional grid {unit:g}'})")

                        # Ensure we don't allocate less than 1 share unless we can't afford it.
                        # WHOLE GRID ONLY: on a fractional grid the floor above already bought
                        # the affordable fraction, and bumping it to a whole share would spend
                        # money the cap did not grant.
                        if (whole_grid and quantity == 0 and max_quantity_by_balance >= 1
                                and max_quantity_by_instrument >= 1):
                            quantity = 1
                            self._trace_note(trace, binding=BINDING_MIN_ONE_SHARE)
                            self.logger.info(f"  Minimum allocation enforced: setting quantity to 1 share "
                                          f"(had funds: max_by_balance={max_quantity_by_balance:.2f}, "
                                          f"max_by_instrument={max_quantity_by_instrument:.2f})")
                
                    # Apply instrument weight (formula: result * (weight/100))
                    if quantity > 0 and symbol in instrument_configs:
                        instrument_weight = instrument_configs[symbol].get('weight', 100.0)
                        if instrument_weight != 100.0:  # Only apply if weight is non-default
                            original_quantity = quantity
                            # The limit that stood BEFORE the weight touched the size, so the
                            # revert below can put it back. A reverted weight bound nothing.
                            # ``is not None``, not truthiness: an empty dict is a LIVE trace
                            # (the operands simply have not been written into it yet), and
                            # reading it as "no trace" would drop the restore below.
                            binding_before_weight = (
                                trace.get("binding") if trace is not None else None)
                            weighted_quantity = quantity * (instrument_weight / 100.0)
                            self.logger.info(f"  Instrument weight {instrument_weight}%: "
                                           f"{original_quantity} shares * {instrument_weight/100:.2f} = {weighted_quantity:.2f} shares")
                        
                            # Second rounding: weighted quantity onto the grid
                            quantity = (max(0, int(weighted_quantity)) if whole_grid
                                        else floor_to_unit(weighted_quantity, unit))
                            self._trace_note(trace, binding=BINDING_WEIGHT)
                            self.logger.info(f"  Second rounding: {weighted_quantity:.2f} -> {quantity} shares (int conversion)")

                            # CRITICAL: Ensure minimum quantity of 1 if we have funds for at least 1 share
                            # This covers the case where weighting reduces quantity below 1 after rounding
                            if whole_grid and quantity == 0 and max_quantity_by_balance >= 1:
                                quantity = 1
                                self._trace_note(trace, binding=BINDING_MIN_ONE_SHARE)
                                self.logger.info(f"  Minimum allocation enforced after weighting: setting quantity to 1 share "
                                              f"(weighted calc gave 0 but max_by_balance={max_quantity_by_balance:.2f})")
                        
                            # Check if we can afford the weighted quantity
                            weighted_cost = quantity * current_price
                            if weighted_cost > remaining_balance or weighted_cost > available_for_instrument:
                                # Revert to original quantity if weighted amount exceeds limits
                                quantity = original_quantity
                                # OVERWRITE, not note: _trace_note drops None, and here None
                                # is the answer -- "nothing had bound it yet" -- which must
                                # replace the weight rather than be discarded.
                                self._trace_overwrite(trace, binding=binding_before_weight)
                                self.logger.info(f"  Weight {instrument_weight}% would exceed limits "
                                              f"(cost ${weighted_cost:.2f} > remaining ${remaining_balance:.2f} or available ${available_for_instrument:.2f}), "
                                              f"keeping original quantity {quantity}")
                            else:
                                self.logger.info(f"  Final after weighting: {quantity} shares (cost ${weighted_cost:.2f})")
                
                # Round-lot constraint (e.g. lot_size=100 for option-overlay
                # strategies): size in whole lots; below one lot the order is
                # unfundable and gets quantity 0 (deleted as unfunded) instead of
                # buying a useless partial lot.
                lot_size = apply_lot_size((order.data or {}), quantity)
                if lot_size is not None and lot_size != quantity:
                    if lot_size == 0:
                        # A REFUSAL, said as one: the strategy asked for whole lots (O_CC / O_PP
                        # need 100 shares per contract) and not even one fits.
                        self.logger.warning(
                            f"  Lot sizing REFUSED {symbol}: {quantity} affordable share(s) is "
                            f"less than one lot of {(order.data or {}).get('lot_size')} -- "
                            f"not buying a partial lot the strategy cannot use"
                        )
                    else:
                        self.logger.info(
                            f"  Lot sizing: {quantity} -> {lot_size} shares "
                            f"(lot_size={(order.data or {}).get('lot_size')})"
                        )
                    quantity = lot_size
                    self._trace_note(trace, binding=BINDING_LOT_SIZE)

                # The member cap was the tighter of the two caps and the cap-bound branch set the size:
                # name it (the sizers above speak of "instrument_cap"; here it was the member's).
                if (member_bound and quantity > 0 and trace is not None
                        and trace.get("binding") == BINDING_INSTRUMENT_CAP):
                    self._trace_overwrite(trace, binding=BINDING_MEMBER_SHARE)

                # Update order with calculated quantity
                order.quantity = quantity

                if quantity > 0:
                    total_cost = quantity * current_price
                    remaining_balance -= total_cost
                    instrument_allocations[symbol] = current_allocation + total_cost
                    if member_cap is not None:
                        member_granted[member_tag] = member_granted.get(member_tag, 0.0) + total_cost

                    self.logger.info(f"  ✓ FINAL: Allocated {quantity} shares of {symbol} at ${current_price:.2f} "
                                   f"(cost: ${total_cost:.2f}, ROI: {recommendation.expected_profit_percent:.2f}%)")
                    self.logger.info(f"  Updated balances: remaining=${remaining_balance:.2f}, "
                                   f"{symbol}_allocation=${instrument_allocations[symbol]:.2f}")
                    self._trace_note(trace, quantity=quantity, cost=total_cost,
                                     balance_after=remaining_balance)
                else:
                    self.logger.warning(f"  ✗ FINAL: Set quantity to 0 for {symbol} - insufficient funds or limits reached")
                    # No cost: nothing was allocated, and 0.00 in the money column reads as a
                    # position that was sized and happened to be free.
                    self._trace_note(trace, quantity=0, balance_after=remaining_balance)

                updated_orders.append(order)

            except Exception as e:
                absorb_if_benign(e)
                self.logger.error(f"Error calculating quantity for order {order.id}: {e}", exc_info=True)
                order.quantity = 0
                # The trace stops where the sizing stopped. No binding is named: nothing
                # DECIDED this size, the pass failed -- which the decision's own ERROR-shaped
                # reason has to say, not a limit invented here.
                self._trace_note(trace, quantity=0)
                updated_orders.append(order)
        
        total_allocated = total_virtual_balance - remaining_balance
        self.logger.info(f"Risk management allocation complete: ${total_allocated:.2f} allocated, "
                        f"${remaining_balance:.2f} remaining")
        
        if early_skipped_count > 0:
            self.logger.info(f"⚡ Early skip optimization: {early_skipped_count} orders skipped due to unaffordability "
                           f"(preventing unnecessary TP/SL creation attempts)")
        
        # Separate orders into those to update (qty > 0) and those to delete (qty = 0)
        orders_to_update = [o for o in updated_orders if o.quantity > 0]
        orders_to_delete = [o for o in updated_orders if o.quantity == 0]

        if orders_to_delete:
            self.logger.info(f"Found {len(orders_to_delete)} orders with quantity=0 that will be deleted")

        return orders_to_update, orders_to_delete, symbol_prices

    def _fractionable_by_symbol(self, account, symbols, allow_fractional: bool
                                ) -> Dict[str, Optional[bool]]:
        """``{symbol: True/False/None}`` for this batch, or ``{}`` when not opted in.

        Empty when the expert did not opt in, so an expert that never asked for fractions
        makes no new broker call at all. A failed lookup also returns ``{}`` -- every
        symbol then reads as unknown, which the grid sizes in WHOLE shares: the safe
        direction, never a fraction the broker might refuse.
        """
        if not allow_fractional or not symbols:
            return {}
        getter = getattr(account, 'get_fractionable', None)
        if getter is None:
            return {}
        try:
            return getter(list(symbols)) or {}
        except Exception as e:  # noqa: BLE001 -- sizing must degrade to whole shares
            absorb_if_benign(e)
            self.logger.warning(f"Fractionability lookup failed ({e}); sizing in whole shares")
            return {}

    @staticmethod
    def _quantity_unit(order, fractionable: Optional[bool], allow_fractional: bool) -> float:
        """The grid STEP for one order: 1.0 unless fractions are allowed AND possible.

        A round lot (``order.data['lot_size'] > 1``) forces whole shares whatever the
        broker says -- it exists for an option overlay, one contract per 100 shares, and a
        fractional share can never be part of one.
        """
        try:
            lot = int(((order.data or {}) if order.data else {}).get('lot_size') or 0)
        except (TypeError, ValueError):
            lot = 0
        if lot > 1:
            return WHOLE_SHARE
        return fractional_unit(fractionable, allow_fractional=allow_fractional)

    def _commission_per_trade(self, account) -> float:
        """Per-fill commission to RESERVE out of cash before sizing, or 0.0 when unknown.

        It is an ACCOUNT setting, not an expert one -- reading it off the expert raises, because
        ExtendableSettingsInterface rejects unknown keys by design. Live equities at Alpaca are
        commission-free, so 0.0 is both the correct live value and an exact no-op; only the
        backtest account carries a non-zero one.

        ASK BEFORE READING. ``get_setting_with_interface_default`` raises AND logs at ERROR for
        a key the interface never declared -- that is its contract, an undeclared key is
        normally a bug. Here the key is legitimately undeclared on every live broker (measured on
        prod 2026-09-09: two ERROR lines per sized candidate on the Alpaca account, then the
        correct 0.0), so the interface is asked whether it declares the key first and the
        settings reader is only consulted when it does.
        """
        def _declared_setting():
            definitions = getattr(type(account), 'get_merged_settings_definitions', None)
            if definitions is None or 'commission_per_trade' not in (definitions() or {}):
                return None
            return account.get_setting_with_interface_default(
                'commission_per_trade', log_warning=False)

        for getter in (_declared_setting,
                       lambda: (getattr(account, '_cfg', None) or {}).get('commission_per_trade')):
            try:
                v = getter()
            except Exception:  # noqa: BLE001 -- an unknown key must degrade to "no commission"
                continue
            if v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return 0.0
        return 0.0

    def _regime_scale(self, expert, setting_name: str) -> float:
        """This bar's regime multiplier for ``setting_name`` (1.0 = exact no-op).

        Reads the regime the HOST published for the bar (backtest daily_engine / live
        TradeManager) -- never classifies it here: the regime is market-wide and the RM runs
        inside a per-symbol loop, so classifying here would repeat a 504-bar rank window once per
        symbol.
        """
        from ba2_common.core.regime_overlay import get_stressed, regime_scale
        return regime_scale(expert, setting_name, get_stressed())

    def _ensure_safeguard_stop(self, order, symbol: str, current_price: float, expert,
                               trace: Optional[Dict[str, Any]] = None) -> None:
        """Write a protective stop-loss to ``order.stop_price`` when the strategy's exit
        conditions left none — REGARDLESS of ``sizing_mode``. An entry with no explicit SL must
        never trade fully unprotected just because it happens to be sized in ``notional`` mode
        (the default); the risk_atr-only version of this safeguard let a live instance that never
        set ``sizing_mode`` (defaulting to notional) hold positions with literally no stop for
        days. No-ops if the order already has a stop_price (an explicit SL from the ruleset always
        wins). The caller (live TradeManager / backtest daily_engine, both share this method) must
        pass the result as ``submit_order(..., sl_price=order.stop_price)`` — the EXISTING bracket
        mechanism — for the WAITING_TRIGGER protective SL leg to actually be created.

        ``trace`` (optional, result-neutral): the caller's per-order sizing trace, if it has one.
        Records ``safeguard_candidate`` (atr_grid_2027 design §3.3) next to the other DECISION_
        TRACE_FIELDS -- which candidate (ATR / risk% / the min_stop_pct floor) the safeguard stop
        actually came from, so results can report the ATR-bound share of entries.
        """
        if order.stop_price:
            return
        from ba2_common.core.position_sizing import get_latest_atr, synthesize_safeguard_stop

        # STOP DISTANCE, and therefore risk_per_trade_pct -- NOT the sizing budget.
        #
        # dd1f912e (2026-08-16, "ATR budget gene") introduced atr_risk_budget_pct to carry the
        # SIZE budget so that risk_per_trade_pct could keep owning stop distance. Its own commit
        # message says exactly that. But the edit landed in THIS function, the stop synthesiser,
        # and never touched _risk_atr_quantity -- so the two genes ended up driving each other's
        # jobs: a 0.25-3.0 budget set the stop, and a 0.5-10.0 stop gene set the size. A stop
        # gene ranging to 10% driving SIZE is precisely what pushes the risk-based quantity past
        # the per-instrument cap and collapses risk_atr onto notional, which is the failure the
        # decoupling existed to prevent.
        risk_pct = float(
            expert.get_setting_with_interface_default('risk_per_trade_pct', log_warning=False) or 1.0)
        atr_mult = float(expert.get_setting_with_interface_default('atr_multiplier', log_warning=False) or 2.0)
        atr_period = int(expert.get_setting_with_interface_default('atr_period', log_warning=False) or 14)
        min_stop_pct = float(expert.get_setting_with_interface_default('min_stop_loss_pct', log_warning=False) or 0.0)
        # use_atr_stop off -> ignore ATR entirely and size purely off risk_per_trade_pct%
        # (still floored at min_stop_loss_pct%). Lets the GA/user drop ATR when its implied
        # stops are too tight and causing frequent whipsaw (see synthesize_safeguard_stop).
        #
        # coerce_bool, NOT bool(): the setting arrives as a GA int gene (backtest path) or a
        # stored string (live path), and bool("0") is True -- the exact historical defect that
        # kept this toggle silently on/off backwards until coerce_bool existed (see
        # _INERT_RM_TOGGLES / strategy_param_space.INERT_RM_TOGGLES).
        use_atr_stop = coerce_bool(
            expert.get_setting_with_interface_default('use_atr_stop', log_warning=False))

        # REGIME OVERLAY (stop distance): all three inputs are DISTANCES here -- risk_pct and
        # min_stop_pct as percents of price, atr_mult as a multiple of ATR -- and
        # synthesize_safeguard_stop is max(min(...)) over them, which is linear. Scaling all three
        # therefore scales the resulting stop distance by exactly the factor; scaling only one
        # would silently change WHICH candidate wins the min and produce a distance that is not
        # the intended multiple.
        stop_scale = self._regime_scale(expert, 'regime_stop_scale')
        if stop_scale != 1.0:
            self.logger.info(
                f"  regime overlay: stressed market -> regime_stop_scale={stop_scale:g}, "
                f"widening safeguard stop distance for {symbol}")
            risk_pct *= stop_scale
            atr_mult *= stop_scale
            min_stop_pct *= stop_scale

        sl_atr = None
        if use_atr_stop:
            sl_atr = get_latest_atr(
                symbol, self._indicator_provider_for(expert), period=atr_period, end_date=self.as_of)
        _synth_trace: Dict[str, Any] = {}
        sl = synthesize_safeguard_stop(
            current_price, order.side == OrderDirection.BUY, risk_pct,
            atr=sl_atr, atr_multiplier=atr_mult, min_stop_pct=min_stop_pct, trace=_synth_trace)
        if sl:
            order.stop_price = sl
            self.logger.info(
                f"  safeguard SL for {symbol}: ${sl:.2f} "
                f"(min of ATR×{atr_mult:g} / {risk_pct:g}% risk, floor {min_stop_pct:g}%)")
        self._trace_note(trace, safeguard_candidate=_synth_trace.get("safeguard_candidate"))

    def _risk_atr_quantity(self, order, symbol: str, current_price: float, expert,
                           max_position_value: float, available_balance: float,
                           account=None, trace=None, context=None,
                           quantity_unit: float = 1.0) -> float:
        """Risk-based share count for one order (risk_atr sizing mode).

        Stop distance comes from the order's explicit SL price when present, else
        atr_multiplier * ATR. Result is clamped by the per-instrument cap and the
        remaining balance (passed in), and respects any lot_size on the order.
        Returns 0 (order will be deleted as unfunded) when it can't be sized.

        ``trace``: the run record's per-order trace. The risk operands are recorded from what
        the sizer already returns -- the budget, the dollar risk, the stop it keyed off and
        the share count that budget alone bought -- so a risk_atr size can be checked without
        re-running the formula (and without a SECOND formula here that could disagree with it).

        ``context``: the run record's per-run figures. Only the commission is written here,
        and only because this mode's cash clamp is the one that reads it -- in ``notional``
        mode the same figure is recorded by the caller. Without this, a risk_atr run's record
        would show no commission at all, which reads as "none was charged".
        """
        from ba2_common.core.position_sizing import (compute_risk_based_quantity,
                                                     resolve_sizing_risk_budget_pct)

        equity = expert.get_virtual_balance()
        # SIZING budget -- see resolve_sizing_risk_budget_pct for the atr_risk_budget_pct ->
        # risk_per_trade_pct precedence. The Smart Risk Manager calls the SAME resolver, so a
        # config cannot size differently live than it does in a backtest (review finding 1).
        #
        # THIS is the function dd1f912e (2026-08-16) meant to edit; it changed the stop
        # synthesiser instead, leaving the two genes wired to each other's jobs. See
        # _ensure_safeguard_stop.
        risk_pct = resolve_sizing_risk_budget_pct(
            functools.partial(expert.get_setting_with_interface_default, log_warning=False))
        atr_mult = float(expert.get_setting_with_interface_default('atr_multiplier', log_warning=False) or 2.0)
        min_stop_pct = float(expert.get_setting_with_interface_default('min_stop_loss_pct', log_warning=False) or 0.0)

        # REGIME OVERLAY (size): here risk_pct is the dollar RISK BUDGET, not a distance -- the
        # stop distance was already set (and already stop_scale'd) by _ensure_safeguard_stop
        # below. So this scales SIZE and reads regime_risk_scale, not regime_stop_scale.
        risk_pct *= self._regime_scale(expert, 'regime_risk_scale')

        # SAFEGUARD SL FIRST, then size off it — ONE stop distance for both. Writes
        # order.stop_price BEFORE sizing (no-ops if already set), so compute_risk_based_quantity
        # keys the share count off the ACTUAL stop that will protect the position. Previously
        # sizing and safeguard computed their distances independently (sizing: ATR-or-min_stop
        # fallback; safeguard: min-of-two floored) — when they disagreed (e.g. use_atr_stop=0
        # with risk% > min_stop%) the realized loss at the stop exceeded risk_per_trade_pct by up
        # to risk%/min_stop%.
        self._ensure_safeguard_stop(order, symbol, current_price, expert, trace=trace)

        lot = (order.data or {}).get('lot_size') if order.data else None
        # Hoisted to a local ONLY so the run record can report the same figure the cash clamp
        # reserved -- the same single call, in the same place in the sequence, as before.
        commission = self._commission_per_trade(account)
        if context is not None:
            context["commission_per_trade"] = commission
        result = compute_risk_based_quantity(
            equity=equity, current_price=current_price, risk_per_trade_pct=risk_pct,
            stop_price=order.stop_price, atr=None, atr_multiplier=atr_mult,
            min_stop_pct=min_stop_pct,
            max_position_value=max_position_value, available_balance=available_balance,
            commission_per_trade=commission,
            lot_size=int(lot) if lot else None,
            quantity_unit=quantity_unit,
        )
        # The operands, straight off the result -- ``stop_distance_pct`` is the same
        # risk-per-share the sizer used, expressed against the price so a 7% stop is legible
        # as one; it is a rendering of that number, not a second measurement of the stop.
        #
        # AND WHICH LIMIT ACTUALLY BOUND IT. risk_atr sizes off the risk budget and THEN
        # clamps to the per-instrument ceiling and to cash, so the mode is the answer only
        # while nothing clamped: an order the cap cut from 200 shares to 10 was bound by the
        # cap, and recording "risk_atr" there sends the reader to check a budget that was not
        # the limit. ``capped_by`` is the sizer's own report of which clamp trimmed it, taken
        # from the branch that ran; ``None`` (no clamp) is dropped by _trace_note and leaves
        # the mode standing.
        risk_per_share = result["risk_per_share"]
        self._trace_note(trace, binding=BINDING_RISK_ATR)
        self._trace_note(trace, binding=self._clamp_binding(result["capped_by"]))
        self._trace_note(
            trace,
            risk_budget_pct=risk_pct,
            risk_dollars=result["risk_dollars"],
            stop_price=order.stop_price,
            stop_distance_pct=(None if not risk_per_share or current_price <= 0
                               else risk_per_share / current_price * 100.0),
            qty_by_risk=result["qty_by_risk"] if "qty_by_risk" in result else None,
            # THE SIZER'S OWN WORDS, kept instead of only logged. It can refuse BEFORE it
            # ever divides the budget -- no equity, a budget that resolved to zero, no stop
            # and nothing to imply one -- and in those cases the row has no budget and no
            # stop distance to explain itself with. Empty string when it did size, so
            # _trace_note's "absent means not recorded" still reads correctly.
            refusal_reason=result["reason"] or None,
        )

        # Already on the grid: an ``int`` on whole shares exactly as before, a float on a
        # fractional one. Re-``int``-ing here would silently floor 2.5 shares back to 2.
        qty = result["quantity"]
        if qty <= 0:
            self.logger.warning(f"  risk_atr sizing -> 0 for {symbol}: {result['reason']}")
            return qty
        cap = f" (capped by {result['capped_by']})" if result["capped_by"] else ""
        self.logger.info(
            f"  risk_atr sizing -> {qty} shares for {symbol} "
            f"(risk ${result['risk_dollars']:.2f}, risk/share ${result['risk_per_share']:.2f}){cap}")
        return qty

    def _update_orders_in_database(self, orders: List[TradingOrder]) -> Tuple[int, int]:
        """
        Update orders in the database with calculated quantities using TransactionHelper.

        For each order, updates its transaction and all related orders (entry + TP/SL) in sync
        to prevent qty mismatches and invalid order states.

        Returns:
            (updated_count, failed_count). Per-transaction failures are counted and
            returned (RM-5) so the caller can reflect partial failure in the activity
            log instead of always reporting SUCCESS. A hard/unexpected error is
            re-raised so it is not silently swallowed.
        """
        from ba2_common.core.TransactionHelper import TransactionHelper
        from ba2_common.core.db import get_db, get_instance
        from ba2_common.core.trade_store import inmem_trades_active
        from sqlmodel import Session, select

        try:
            updated_count = 0
            failed_count = 0
            grouped_by_transaction = {}

            # BT store: Transaction is an in-mem model (see trade_store.IN_MEM_MODELS) --
            # a raw Session(get_db().bind).get() bypasses that store and silently finds
            # nothing, so review 2026-07-18 (M2) routes this through get_instance() instead
            # when the backtest in-mem flag is on. Live keeps the original shared-session
            # bulk-load path unchanged.
            if inmem_trades_active():
                for order in orders:
                    if order.transaction_id:
                        if order.transaction_id not in grouped_by_transaction:
                            try:
                                transaction = get_instance(Transaction, order.transaction_id)
                            except Exception:  # noqa: BLE001 — a missing transaction just skips grouping
                                transaction = None
                            if transaction:
                                grouped_by_transaction[order.transaction_id] = {
                                    'transaction': transaction,
                                    'orders': [order]
                                }
                        else:
                            grouped_by_transaction[order.transaction_id]['orders'].append(order)
                    else:
                        from ba2_common.core.db import update_instance
                        if update_instance(order):
                            updated_count += 1
                            self.logger.debug(f"Updated orphan order {order.id} with quantity {order.quantity}")
                return self._finish_update_orders_in_database(
                    grouped_by_transaction, updated_count, failed_count)

            # Group orders by transaction
            with Session(get_db().bind) as session:
                for order in orders:
                    if order.transaction_id:
                        if order.transaction_id not in grouped_by_transaction:
                            # Load transaction from DB
                            transaction = session.get(Transaction, order.transaction_id)
                            if transaction:
                                grouped_by_transaction[order.transaction_id] = {
                                    'transaction': transaction,
                                    'orders': [order]
                                }
                        else:
                            grouped_by_transaction[order.transaction_id]['orders'].append(order)
                    else:
                        # Order without transaction - update directly (legacy support)
                        from ba2_common.core.db import update_instance
                        if update_instance(order):
                            updated_count += 1
                            self.logger.debug(f"Updated orphan order {order.id} with quantity {order.quantity}")

            return self._finish_update_orders_in_database(
                grouped_by_transaction, updated_count, failed_count)

        except Exception as e:
            # Don't swallow: surface the failure to the caller so the activity log
            # reflects it rather than reporting SUCCESS over a broken update (RM-5).
            self.logger.error(f"Error updating orders in database: {e}", exc_info=True)
            raise

    def _finish_update_orders_in_database(self, grouped_by_transaction: dict,
                                          updated_count: int, failed_count: int) -> Tuple[int, int]:
        """Shared tail of ``_update_orders_in_database``: apply ``TransactionHelper.adjust_qty``
        to each grouped transaction + its related orders, log, and return the final counts.
        Split out so the in-mem-store path and the live shared-session path (which load the
        ``grouped_by_transaction`` dict differently) share this logic instead of duplicating it."""
        from ba2_common.core.TransactionHelper import TransactionHelper

        for txn_id, data in grouped_by_transaction.items():
            transaction = data['transaction']
            orders_in_txn = data['orders']

            # Use the first order's new quantity (all should be the same)
            if orders_in_txn:
                new_quantity = orders_in_txn[0].quantity

                # Use TransactionHelper to update transaction and all related orders in sync
                if TransactionHelper.adjust_qty(transaction, new_quantity):
                    updated_count += len(orders_in_txn)
                    self.logger.debug(
                        f"Updated transaction {txn_id} with quantity {new_quantity} "
                        f"and {len(orders_in_txn)} related orders"
                    )
                else:
                    failed_count += len(orders_in_txn)
                    self.logger.error(f"Failed to update transaction {txn_id}")

        if failed_count:
            self.logger.warning(
                f"Updated {updated_count} orders in database via TransactionHelper; "
                f"{failed_count} order(s) FAILED to update"
            )
        else:
            self.logger.info(f"Successfully updated {updated_count} orders in database via TransactionHelper")

        return updated_count, failed_count

    def _delete_unfunded_orders(self, orders: List[TradingOrder], symbol_prices: Dict[str, float] = None, max_equity_per_instrument: float = None) -> None:
        """
        Delete orders with quantity=0 (insufficient funds) and their linked orders/transactions.

        This is called when automated trade opening is enabled and risk management
        determines some orders cannot be funded.

        Args:
            orders: List of TradingOrder objects with quantity=0 to delete
            symbol_prices: Optional dict of symbol -> current price for logging
            max_equity_per_instrument: Optional max allocation per instrument for logging
        """
        try:
            from ba2_common.core.db import delete_instance
            from ba2_common.core.trade_store import inmem_trades_active, orders_where, get_or_none

            deleted_order_count = 0
            deleted_linked_order_count = 0
            deleted_transaction_count = 0

            # BT store: TradingOrder/Transaction are in-mem models (see trade_store.
            # IN_MEM_MODELS) -- the raw select()/session.get() below bypass that store and
            # silently find nothing, leaving linked orders/transactions never deleted (review
            # 2026-07-18, M2). orders_where/get_or_none are the routed, dual-path equivalents
            # (in-mem filter when the flag is on, the exact original SQLite query otherwise).
            in_mem = inmem_trades_active()

            with get_db() as session:
                for order in orders:
                    try:
                        # Log the deletion with price details
                        price = symbol_prices.get(order.symbol) if symbol_prices else None
                        price_info = f"price=${price:.2f}" if price else "price=unknown"
                        limit_info = f", limit=${max_equity_per_instrument:.2f}" if max_equity_per_instrument else ""
                        self.logger.info(f"Deleting unfunded order {order.id} ({order.symbol}, {order.side}) - "
                                       f"{price_info}{limit_info} (can't afford 1 share)")

                        # Find and delete any linked orders (orders that depend on this order)
                        if order.id:
                            if in_mem:
                                linked_orders = orders_where(depends_on_order=order.id)
                            else:
                                linked_orders_statement = select(TradingOrder).where(
                                    TradingOrder.depends_on_order == order.id
                                )
                                linked_orders = session.exec(linked_orders_statement).all()

                            for linked_order in linked_orders:
                                self.logger.debug(f"  Deleting linked order {linked_order.id} (waiting on trigger order {order.id})")
                                delete_instance(linked_order, session)
                                deleted_linked_order_count += 1

                        # Find and delete any transaction linked to this order
                        if order.transaction_id:
                            transaction = (get_or_none(Transaction, order.transaction_id) if in_mem
                                         else session.get(Transaction, order.transaction_id))
                            if transaction:
                                self.logger.debug(f"  Deleting transaction {transaction.id} linked to order {order.id}")
                                delete_instance(transaction, session)
                                deleted_transaction_count += 1
                        
                        # Delete the main order
                        delete_instance(order, session)
                        deleted_order_count += 1
                        
                    except Exception as e:
                        absorb_if_benign(e)
                        self.logger.error(f"Error deleting unfunded order {order.id}: {e}", exc_info=True)
                        # Continue with other orders even if one fails
                        continue
                
                # Commit all deletions
                session.commit()
            
            self.logger.info(f"Deleted {deleted_order_count} unfunded orders, "
                           f"{deleted_linked_order_count} linked orders, "
                           f"{deleted_transaction_count} transactions")
            
        except Exception as e:
            absorb_if_benign(e)
            self.logger.error(f"Error deleting unfunded orders: {e}", exc_info=True)


# Global risk management instance
_risk_management = None

def get_risk_management() -> TradeRiskManagement:
    """Get the global risk management instance."""
    global _risk_management
    if _risk_management is None:
        _risk_management = TradeRiskManagement()
    return _risk_management