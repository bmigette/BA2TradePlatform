"""
TradeActionEvaluator - Evaluates trading conditions and executes actions based on rulesets

This module provides functionality to evaluate trading conditions against rulesets
and execute appropriate trading actions based on the evaluation results.
"""

from typing import List, Dict, Any, Optional, Tuple
from ba2_common.core.TradeConditions import TradeCondition, create_condition
from ba2_common.core.TradeActions import TradeAction, create_action, AdjustTakeProfitAction, AdjustStopLossAction, IncreaseInstrumentShareAction, DecreaseInstrumentShareAction
from ba2_common.core.TradeActions import RULESET_STOP_KEPT_REASONS, ruleset_stop_policy, stop_is_long_position
from ba2_common.core.interfaces import AccountInterface
from ba2_common.core.models import Ruleset, EventAction, TradingOrder, TradeActionResult, ExpertRecommendation
from ba2_common.core.types import (
    OrderRecommendation, ExpertEventType, ExpertActionType, OptionCloseReason, AssetClass,
    get_option_action_values,
    get_option_entry_action_values,
    ACTION_ADJUST_TP_SL,
)
from ba2_common.core.db import get_db, get_instance, InstanceNotFound
from ba2_common.logger import logger
from sqlmodel import select
import enum
import datetime
from ba2_common.core.failure_modes import absorb_if_benign
from ba2_common.core.entry_tag import order_entry_tag


# Canonical option action-type sets, derived from get_option_action_values() so a new
# option action added there is automatically routed by the evaluator (no more silently
# dropped actions). ``_OPTION_ENTRY_ACTION_TYPES`` excludes CLOSE_OPTION (which resolves
# its contract from the held position and takes no selection params).
_ALL_OPTION_ACTION_TYPES = frozenset(ExpertActionType(v) for v in get_option_action_values())
#: The option actions that OPEN a structure from a chain, and so are the ones a rule's
#: selection params are forwarded to. Derived from ``types.get_option_entry_action_values``
#: rather than by subtracting ``CLOSE_OPTION`` here, so the one classification serves this
#: forwarding rule and every "for each entry builder" audit alike. ``roll_pmcc_short`` is
#: excluded with ``close_option``: it re-selects its overlay from the spec the ENTRY stamped
#: on the order row, so a param forwarded to it would be a knob nothing reads.
_OPTION_ENTRY_ACTION_TYPES = frozenset(
    ExpertActionType(v) for v in get_option_entry_action_values())
#: The option entries written as an OVERLAY on a held position by an OPEN_POSITIONS rule: they
#: inherit that position's style-member tag (see ``_create_trade_action``).
_OVERLAY_ACTION_TYPES = frozenset({
    ExpertActionType.SELL_COVERED_CALL, ExpertActionType.BUY_PROTECTIVE_PUT})

# Selection-param keys forwarded from an option action config to the _OptionEntryAction
# ctor. ``wing_width_pct`` is required by the 4-/3-leg structures (iron condor, jade
# lizard, butterfly, ratio spread); only keys present in the config are forwarded so each
# action's own defaults apply otherwise.
_OPTION_ENTRY_PARAM_KEYS = (
    'strike_method', 'strike_param', 'dte_min', 'dte_max',
    # The PMCC's SECOND expiry window (plan Task 6): the short overlay is selected from its
    # own 30-45 DTE band while dte_min/dte_max carry the LEAPS' 365+ one. Only keys present
    # in an action's config are forwarded, so every single-expiry builder is unaffected.
    'short_dte_min', 'short_dte_max',
    'sizing', 'min_open_interest', 'max_spread_pct', 'min_volume', 'wing_width_pct',
    # PREMIUM-RICHNESS floor (a FRACTION, 0.15 == 15 %/yr), read by the CREDIT builders via
    # _refuse_if_arc_below_floor. Absent means no floor -- the pre-OPT-C1 behaviour where any
    # positive net credit is enough -- so it must NOT be defaulted here: 0.0 is a configured
    # gate, not an absent one, and it refuses every structure whose ARC cannot be measured.
    'min_arc',
    # ENTRY-QUOTE CONCESSION (F3): fraction of the contract's own MODELLED spread the entry
    # gives up when it quotes. Absent or 0.0 leaves the builder's quote untouched, and a live
    # account -- which models no spread -- ignores it entirely. See core.option_entry_quote.
    'entry_cross',
    # 1-CONTRACT SIZING FLOOR (plan 2026-09-24 Task 8): lets a cost-sized entry whose budget
    # rounds to 0 buy ONE contract when it fits under the per-instrument cap. Absent is off;
    # the ctor reads it through coerce_bool (a GA/deploy "1" must mean on). Shared by live
    # and backtest -- this forwarding is what makes the two size identically.
    'min_one_contract',
    # SELECTION-POLICY WEIGHTS (design 2026-08-29 §7): the GA-wired choosing inside the box.
    # Absent or all-zero builds no policy and the selector keeps its legacy path byte for
    # byte. w_profit/w_rr are deliberately not forwarded until a builder supplies the
    # structure_fn they need -- see _OptionEntryAction.__init__.
    'w_premium', 'w_iv', 'w_rvol',
    # STYLE-GROUP MEMBER TAG (plan 2026-09-25 option-stage2-build, Task 1): stamped by
    # _submit_option_order onto the parent order row, read back by EntryTagCondition. Absent
    # on every rule not emitted by a style expert, and then never forwarded (only keys present
    # in the config are), so the ctor keeps its None default -- byte-identical. Not a user
    # knob: the live rule editor deliberately offers no widget for it (see
    # tests/test_option_ui_param_reachability.py).
    'entry_tag',
)


#: Trigger event types that make a CLOSE_OPTION a FORCED (risk) exit rather than a
#: discretionary one — see ``forced_option_exit``.
_FORCED_EXIT_EVENT_TYPES = frozenset({
    ExpertEventType.N_DAYS_TO_EXPIRY.value,
    # `days_after_event` -- the O_ERN post-print exit (design 2026-08-31 leaps-grid S9).
    #
    # THIS IS CLASSIFIED OPPOSITE TO `days_opened`, DELIBERATELY, AND THE DIFFERENCE IS NOT
    # "both count days". `days_opened` is a STALENESS exit: nothing about the position
    # changed, the thesis simply has not paid, and the close can wait for a decent quote --
    # that is what makes it discretionary, and it stays discretionary (pinned by test).
    # `days_after_event` is the terminal date of a BINARY EVENT trade. The position is long
    # premium bought for one announcement; once that announcement has passed and the searched
    # number of days has elapsed, the thesis is over and what remains is a decaying option
    # nobody chose to own. There is no waiting for a better print -- theta and the post-event
    # vol crush are both running against it every day it stays on -- so the exit pays up, the
    # same reading `days_to_expiry` gets. Classifying it discretionary would let a trial book
    # its event exits at the entry concession fraction instead of the modelled spread, which
    # is the filter-flattering exit F7 exists to remove, on the ONE grid key whose result the
    # design says deserves statistical weight (hundreds of independent events in-window).
    ExpertEventType.N_DAYS_AFTER_EVENT.value,
})
#: LOSS-SIDE STOP TRIGGERS, keyed by the field's SIGN CONVENTION.
#:
#: A numeric trigger is a stop-loss when it fires as the position gets WORSE, and which
#: operators mean "worse" depends entirely on which way the field is signed. The two
#: conventions in the registry today point in OPPOSITE directions, so the classifier
#: cannot key on a single operator set:
#:
#:   * SIGNED RESULT (``profit_loss_percent`` / ``profit_loss_amount`` /
#:     ``profit_multiple_of_premium``): the position's own P&L, or an affine transform of
#:     it — NEGATIVE (or, for the multiple, below 1.0) while losing. Worse == smaller, so
#:     ``<`` / ``<=`` is the stop and ``>`` / ``>=`` is the take-profit.
#:     ``profit_multiple_of_premium < 1.0`` reads "worth less than what was paid" — the
#:     same de-facto stop as ``profit_loss_percent < 0``, just rescaled (``multiple = 1 +
#:     percent / 100``), so it takes the identical operator set.
#:   * LOSS MAGNITUDE (``loss_pct_of_max_loss``, design 2026-08-29 S8.2): unrealized loss
#:     as a % of the structure's DEFINED max loss — POSITIVE while losing, +100 when the
#:     whole defined risk is gone, negative while profitable. INVERTED vs the P&L fields:
#:     worse == bigger, so ``>`` / ``>=`` is the stop and there is no take-profit reading.
#:
#: Review 2026-08-30 (dev-merge, FIX 1): the classifier previously enumerated only the
#: signed-result convention, so the grid-wide ``opt_sl_ml`` stop (``loss_pct_of_max_loss``
#: with ``>``) matched no test and was classified like a take-profit — a discretionary
#: mid-quote close, exactly the filter-flattered exit F7 exists to remove. On the 9 debit
#: kinds it is the ONLY stop (``opt_sl`` is credit-only), so 100 % of its firings were
#: misclassified.
#:
#: Review 2026-09-01 (Task 4 follow-up): ``profit_multiple_of_premium`` was registered in
#: ``CONDITION_MAP``/``FIELD_EVENT`` without a row here, so its loss-side reading
#: (``< 1.0``) classified as discretionary — a real stop paying only the entry's
#: concession fraction instead of crossing the full modelled spread, the same defect FIX 1
#: fixed for ``loss_pct_of_max_loss``. It joins the SIGNED-RESULT bucket (its take-profit
#: side, ``>=``, was already correctly discretionary and stays that way).
#:
#: A NEW loss-side field is registered by adding its convention HERE, not by adding a
#: branch below. Keeping the mechanism a lookup was deliberate: ``loss_pct_of_max_loss``
#: is the only INVERTED-sign field in ``ExpertEventType`` today (audited against
#: ``get_number_event_values()``: every other numeric event that IS a stop follows the
#: signed-result convention above; the rest are distances, counts of days, or unsigned
#: market statistics that are not stops at all), but the S8.2 family it belongs to —
#: "loss as a fraction of a measured risk budget" — is the shape a second inverted field
#: would take.
_LOSS_SIDE_STOP_OPERATORS = {
    ExpertEventType.N_PROFIT_LOSS_PERCENT.value: frozenset({"<", "<="}),
    ExpertEventType.N_PROFIT_LOSS_AMOUNT.value: frozenset({"<", "<="}),
    ExpertEventType.N_LOSS_PCT_OF_MAX_LOSS.value: frozenset({">", ">="}),
    # multiple = 1 + profit_loss_percent / 100 -- same signed-result convention as the
    # profit_loss_* pair above: below 1.0 (worth less than paid) is the stop, at/above the
    # searched threshold is the take-profit. See the module docstring above.
    ExpertEventType.N_PROFIT_MULTIPLE_OF_PREMIUM.value: frozenset({"<", "<="}),
}


def _rule_share_cap_pct(event_action) -> Optional[float]:
    """The ``value`` of the rule's ``structure_share`` trigger, or None when it has none.

    The cap is an UPPER bound (``share < X``; ``<=`` too), the only form a sizing ceiling can keep;
    any other operator, or two such triggers, raises ``ValueError`` (the action is then not built and
    the rule does not fire, loudly) instead of being read as some other cap."""
    triggers = getattr(event_action, "triggers", None)
    if not isinstance(triggers, dict):
        return None
    caps = []
    for cfg in triggers.values():
        if isinstance(cfg, dict) and cfg.get("event_type") == ExpertEventType.N_STRUCTURE_SHARE.value:
            if cfg.get("operator") not in ("<", "<="):
                raise ValueError(f"structure_share must be an upper bound ('<' or '<='), "
                                 f"got {cfg.get('operator')!r}; it cannot be kept as a sizing cap")
            caps.append(cfg.get("value"))
    if len(caps) > 1:
        raise ValueError(f"a rule carries {len(caps)} structure_share triggers; which one caps the member?")
    return caps[0] if caps else None


def forced_option_exit(event_action) -> bool:
    """True when ``event_action``'s CLOSE_OPTION is a FORCED (risk) exit.

    Review 2026-08-30 F7: a forced close crosses the whole modelled spread in the
    backtest (a risk exit pays up) while a discretionary one concedes only the entry's
    ``entry_cross`` fraction. The classification keys off the rule's TRIGGER SEMANTICS
    — never its name, which is free text:

      * a ``days_to_expiry`` trigger is the DTE/roll exit — forced;
      * a ``days_after_event`` trigger is the O_ERN post-print exit — forced. See the
        note on its entry in ``_FORCED_EXIT_EVENT_TYPES`` above for why this ONE time
        exit is classified opposite to ``days_opened``;
      * a numeric trigger whose operator points at the LOSS side of its own field is a
        stop — forced. Which operators those are is per-field and looked up in
        ``_LOSS_SIDE_STOP_OPERATORS``, because the two sign conventions disagree: a
        ``profit_loss_*`` stop is ``<``/``<=`` (P&L is negative while losing) while a
        ``loss_pct_of_max_loss`` stop is ``>``/``>=`` (a loss MAGNITUDE, positive while
        losing);
      * everything else (TP gates, the REMAINING time exits, sentiment/rating flags) is
        discretionary. The ``days_opened`` time exit is DELIBERATELY discretionary —
        the F7 brief's forced list was SL / DTE / breaker / margin only — recorded so
        it is not re-litigated. "Time exits are discretionary" is therefore NOT the
        rule and never was: ``days_after_event`` is the counter-example, and the two
        are pinned side by side in
        ``packages/common/tests/test_earnings_event_timing_gates.py``.

    THE BREAKER AND THE MARGIN CALL ARE NOT MISSING FROM THAT LIST — they never reach
    this function. F5's shared-rails work has since landed (``update_sleeve_breaker`` is
    called per bar by ``daily_engine._update_option_breakers`` and by the live
    ``run_option_lifecycle_pass``), and a breaker stand-down flattens the book through
    ``option_lifecycle.decide``'s ``LIFECYCLE_BREAKER`` while a margin call goes through
    the account's liquidation — neither is a RULE, so neither has ``triggers`` for this
    classifier to read. There is no ``ExpertEventType`` for either, and adding one is not
    what forced classification needs: those paths choose their own quoting. (Review
    2026-08-30 dev-merge, FIX 6 — the earlier note said the breaker was "deferred to F5",
    which has been true of nothing since 2026-09-01.)

    The flag is inert in live by construction: only an account that models a spread
    (``option_modelled_half_spread``) lets ``CloseOptionAction`` act on it.
    """
    for trigger in (getattr(event_action, "triggers", None) or {}).values():
        if not isinstance(trigger, dict):
            continue
        event_type = trigger.get("event_type")
        if event_type in _FORCED_EXIT_EVENT_TYPES:
            return True
        loss_side = _LOSS_SIDE_STOP_OPERATORS.get(event_type)
        if loss_side is not None and trigger.get("operator") in loss_side:
            return True
    return False


#: CLOSE-TRIGGER CLASSES by event type (plan Part C3), consulted by ``option_close_trigger``.
#: Remaining-life triggers are a DTE exit; elapsed-time triggers a time exit.
_DTE_EXIT_EVENT_TYPES = frozenset({
    ExpertEventType.N_DAYS_TO_EXPIRY.value,
    ExpertEventType.N_SHORT_LEG_DAYS_TO_EXPIRY.value,
    ExpertEventType.N_COVERED_CALL_DAYS_TO_EXPIRY.value,
})
_TIME_EXIT_EVENT_TYPES = frozenset({
    ExpertEventType.N_DAYS_OPENED.value,
    ExpertEventType.N_DAYS_AFTER_EVENT.value,
})
#: PROFIT-SIDE thresholds, keyed like ``_LOSS_SIDE_STOP_OPERATORS``: the operators that make
#: the trigger fire as the position gets BETTER. ``loss_pct_of_max_loss`` has no entry -- it
#: has no take-profit reading (see its note above).
_PROFIT_SIDE_OPERATORS = {
    ExpertEventType.N_PROFIT_LOSS_PERCENT.value: frozenset({">", ">="}),
    ExpertEventType.N_PROFIT_LOSS_AMOUNT.value: frozenset({">", ">="}),
    ExpertEventType.N_PROFIT_MULTIPLE_OF_PREMIUM.value: frozenset({">", ">="}),
    # the share of the entry credit already decayed away: bigger == more of it captured.
    ExpertEventType.N_CREDIT_DECAYED_PCT.value: frozenset({">", ">="}),
}
#: When a rule ANDs triggers of several classes, the one recorded is the first of these the
#: rule carries: a risk reading outranks a schedule, a schedule outranks a profit target.
_CLOSE_TRIGGER_PRECEDENCE = (
    OptionCloseReason.STOP_LOSS, OptionCloseReason.DTE_EXIT, OptionCloseReason.TIME_EXIT,
    OptionCloseReason.TAKE_PROFIT,
)


def option_close_trigger(event_action) -> OptionCloseReason:
    """WHY this rule's CLOSE_OPTION closes the position -- recorded, never decided on.

    Classified from the rule's TRIGGER SEMANTICS, the same reading ``forced_option_exit``
    takes (never the rule's name, which is free text):

      * a loss-side numeric trigger (``_LOSS_SIDE_STOP_OPERATORS``) -> ``stop_loss``;
      * a remaining-life trigger (``_DTE_EXIT_EVENT_TYPES``) -> ``dte_exit``;
      * an elapsed-time trigger (``_TIME_EXIT_EVENT_TYPES``) -> ``time_exit``;
      * a profit-side numeric trigger (``_PROFIT_SIDE_OPERATORS``) -> ``take_profit``;
      * anything else, or no trigger at all -> ``rule_exit``.

    Triggers inside one rule are ANDed, so a rule carrying two classes fired on both; the one
    recorded is the first in ``_CLOSE_TRIGGER_PRECEDENCE``. The result is written into the
    close order's ``exit_record`` and read back only by reporting: nothing about WHETHER or
    HOW the close happens depends on it (that is ``forced_option_exit``'s job, unchanged).
    """
    found = set()
    for trigger in (getattr(event_action, "triggers", None) or {}).values():
        if not isinstance(trigger, dict):
            continue
        event_type = trigger.get("event_type")
        op = trigger.get("operator")
        loss_side = _LOSS_SIDE_STOP_OPERATORS.get(event_type)
        if loss_side is not None and op in loss_side:
            found.add(OptionCloseReason.STOP_LOSS)
        elif event_type in _DTE_EXIT_EVENT_TYPES:
            found.add(OptionCloseReason.DTE_EXIT)
        elif event_type in _TIME_EXIT_EVENT_TYPES:
            found.add(OptionCloseReason.TIME_EXIT)
        elif op in _PROFIT_SIDE_OPERATORS.get(event_type, ()):
            found.add(OptionCloseReason.TAKE_PROFIT)
    for reason in _CLOSE_TRIGGER_PRECEDENCE:
        if reason in found:
            return reason
    return OptionCloseReason.RULE_EXIT


def _sanitize_for_json(obj):
    """Recursively convert non-JSON-serialisable values (enums, datetimes) to primitives."""
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_for_json(v) for v in obj]
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    return obj


#: Phase-1 action types that can CLOSE or REDUCE a position (a buy covers a short, a sell
#: closes a long). Their results must say which transactions they touched
#: (``data.closed_transaction_ids``) so Phase 2 leaves those alone; one that raises, or does not
#: say, blocks every TP/SL adjustment of the pass (``_closed_ids_or_unknown``).
_CLOSING_ACTION_TYPES = frozenset({
    ExpertActionType.SELL, ExpertActionType.BUY, ExpertActionType.CLOSE,
    ExpertActionType.CLOSE_OPTION, ExpertActionType.ROLL_PMCC_SHORT,
    ExpertActionType.ROLL_SHORT_PUT_OUT, ExpertActionType.ROLL_SHORT_PUT_UP,
})

#: The CSP roll actions (design 2026-12-15 csp-roll §3). One whose ticket REACHED THE BROKER names
#: the transaction it rolled in ``data["rolled_transaction_ids"]`` -- even if its bookkeeping
#: failed afterwards (review 2026-12-15 I2) -- and one refused because an earlier roll ticket is
#: still WORKING names it in ``data["roll_pending_transaction_ids"]`` (review C2). A later
#: ``close_option`` (or second roll) on that transaction in the SAME Phase-1 pass is skipped: a
#: buy_to_close for the held put is already on the wire. Any other refusal names nothing, so the
#: close runs exactly as it would have without the roll rule: that is the fall-through. Only
#: these actions ever set the keys, so every other ruleset is unchanged.
_CSP_ROLL_ACTION_TYPES = frozenset({
    ExpertActionType.ROLL_SHORT_PUT_OUT, ExpertActionType.ROLL_SHORT_PUT_UP,
})


def _closed_ids_or_unknown(action_type, data, into: set) -> bool:
    """Add a Phase-1 result's closed/reduced transaction ids to ``into``; True when the result
    is a closing-type action's and it cannot say what it closed (``close_uncertain``, or no
    ``closed_transaction_ids`` and not a plain buy/sell ENTRY carrying its new ``order_id``)."""
    data = data if isinstance(data, dict) else {}
    ids = data.get('closed_transaction_ids')
    for tid in (ids or []):
        if tid is not None:
            into.add(tid)
    if action_type not in _CLOSING_ACTION_TYPES:
        return False
    if data.get('close_uncertain'):
        return True
    if ids is not None:
        return False
    if action_type in (ExpertActionType.BUY, ExpertActionType.SELL) and data.get('order_id'):
        return False            # an entry: it opened, it closed nothing
    return True


def _is_option_order(order) -> bool:
    """An order of an OPTION position (its own asset class, else its transaction's)."""
    if getattr(order, 'asset_class', None) == AssetClass.OPTION:
        return True
    txn_id = getattr(order, 'transaction_id', None)
    if txn_id is None:
        return False
    from ba2_common.core.models import Transaction
    try:
        txn = get_instance(Transaction, txn_id)
    except InstanceNotFound:
        return False
    return getattr(txn, 'asset_class', None) == AssetClass.OPTION


def share_adjust_target_percent(action_type, action_config: Dict[str, Any]) -> Optional[float]:
    """The target % of virtual equity for an increase/decrease-instrument-share action.

    Two spellings reach here: the unified/tree rule format and the converters write
    ``value``; the settings rule editor saves ``target_percent``. Before 2026-09-25 only
    ``value`` was read, so every rule built in the editor reached execution with None and
    failed. Either key is accepted now. When BOTH are set and disagree the rule is
    ambiguous, so it is refused (None -> the action fails with its own message) rather
    than guessing which one the author meant.
    """
    name = getattr(action_type, 'value', action_type)
    value = action_config.get('value')
    target = action_config.get('target_percent')
    if value is not None and target is not None:
        try:
            same = float(value) == float(target)
        except (TypeError, ValueError):
            same = False
        if not same:
            logger.error(f"{name} action has both value={value!r} and target_percent={target!r} "
                         f"and they disagree -- refusing the ambiguous rule")
            return None
        return value
    chosen = value if value is not None else target
    if chosen is None:
        logger.warning(f"{name} action has no 'value' or 'target_percent' configured -- "
                       f"target_percent will be None and the action will fail at execution")
    return chosen


class TradeActionEvaluator:
    """
    Evaluates trade conditions and executes actions based on rulesets.
    
    This class takes trade action and condition parameters along with a ruleset ID,
    creates condition instances from the ruleset, evaluates them against the given
    parameters, and returns a list of actions to execute.
    """
    
    def __init__(self, account: AccountInterface, instrument_name: Optional[str] = None,
                 existing_transactions: Optional[List[Any]] = None, 
                 evaluate_all_conditions: bool = False,
                 force_generate_actions: bool = False):
        """
        Initialize the evaluator with an account interface.
        
        Args:
            account: Account interface for executing trades and accessing account data
            instrument_name: Instrument symbol for looking up existing transactions
            existing_transactions: List of existing Transaction objects for open_positions use case
            evaluate_all_conditions: If True, evaluate all conditions even after first failure (for debugging)
            force_generate_actions: If True, generate actions even when conditions fail (for debugging)
        """
        self.account = account
        self.instrument_name = instrument_name
        self.existing_transactions = existing_transactions or []
        self.evaluate_all_conditions = evaluate_all_conditions
        self.force_generate_actions = force_generate_actions
        # Track condition evaluation results for detailed reporting
        self.condition_evaluations = []
        self.rule_evaluations = []
        # Store TradeAction objects for reuse between evaluate() and execute()
        self.trade_actions = []
        # Store expert recommendation for use in execute() after evaluate() sets it
        self.expert_recommendation = None
        # Flag to control whether orders are submitted to broker or created as PENDING
        self.submit_to_broker = True
    
    def evaluate(self, instrument_name: str, expert_recommendation: ExpertRecommendation,
                 ruleset_id: int, existing_order: Optional[TradingOrder] = None) -> List[Dict[str, Any]]:
        """Evaluate the ruleset (see ``_evaluate``); one ``rules`` decision-step record inside a
        capture scope, a plain call (one ``current_capture()`` check) everywhere else."""
        from ba2_common.core.replay.decision_record import record_rules

        with record_rules(self, instrument_name, expert_recommendation, ruleset_id,
                          existing_order) as step:
            summaries = self._evaluate(instrument_name, expert_recommendation, ruleset_id,
                                       existing_order)
            step.result = summaries
            return summaries

    def _evaluate(self, instrument_name: str, expert_recommendation: ExpertRecommendation,
                  ruleset_id: int, existing_order: Optional[TradingOrder] = None) -> List[Dict[str, Any]]:
        """
        Evaluate trading conditions from a ruleset and create TradeAction objects for applicable actions.
        
        Args:
            instrument_name: Name of the instrument being evaluated
            expert_recommendation: The expert recommendation triggering evaluation
            ruleset_id: ID of the ruleset to evaluate
            existing_order: Optional existing order related to this evaluation
            
        Returns:
            List of action summaries for display, each containing:
            - action_type: ExpertActionType
            - description: str describing what the action does
            - condition_evaluations: List of condition evaluation results
            - rule_evaluations: List of rule evaluation results
        """
        try:
            # Clear previous evaluation tracking and stored actions
            self.condition_evaluations = []
            self.rule_evaluations = []
            self.trade_actions = []
            
            # NEW: Track generated actions to prevent duplicates (key: action_type + config hash)
            generated_actions = set()
            
            # Store instrument name and expert recommendation for later use in execute()
            self.instrument_name = instrument_name
            self.expert_recommendation = expert_recommendation
            
            # Load the ruleset + its ordered event-actions. These are STATIC within a backtest run
            # but this evaluate() is called per (symbol, bar), so the join was re-run thousands of
            # times per run — cached_ruleset_eventactions memoises it per-thread FOR THE BACKTEST
            # ONLY (live always reloads, since a user can edit a ruleset between analyses). The
            # cached EventAction rows are read-only here.
            from ba2_common.core.db import cached_ruleset_eventactions, ruleset_event_actions

            def _load_ruleset_and_actions():
                rs = get_instance(Ruleset, ruleset_id)
                if not rs:
                    return None, []
                # The ordered join lives in ``db.ruleset_event_actions`` -- the live option
                # lifecycle pass asks the same question (does this ruleset carry the action
                # that owns a roll?) and must not re-derive the load, least of all the
                # detached-relationship trap it works around.
                return rs, ruleset_event_actions(ruleset_id)

            ruleset, event_actions = cached_ruleset_eventactions(ruleset_id, _load_ruleset_and_actions)
            if not ruleset:
                logger.error(f"Ruleset with ID {ruleset_id} not found")
                return []

            logger.info(f"Evaluating ruleset '{ruleset.name}' for {instrument_name}")

            if not event_actions:
                logger.info(f"No event actions found for ruleset {ruleset_id}")
                return []
            
            action_summaries = []
            
            # Process each event action
            for event_action in event_actions:
                logger.debug(f"Processing event action: {event_action.name}")
                
                # Evaluate conditions (triggers) for this event action
                conditions_met = self._evaluate_conditions(
                    event_action, instrument_name, expert_recommendation, existing_order
                )
                
                # In debug mode, we can force action generation even if conditions not met
                should_generate_actions = conditions_met or self.force_generate_actions
                
                if should_generate_actions:
                    if conditions_met:
                        logger.info(f"Conditions met for event action: {event_action.name}")
                    else:
                        logger.warning(f"DEBUG MODE: Forcing action generation despite failed conditions for: {event_action.name}")

                    # Check if this is a STOP_PROCESSING action (guard rule)
                    is_stop_processing = any(
                        (ac.get('action_type') or ac.get('type')) == ExpertActionType.STOP_PROCESSING.value
                        for ac in (event_action.actions or {}).values()
                    )

                    if is_stop_processing and conditions_met:
                        logger.info(f"STOP_PROCESSING triggered by {event_action.name} — halting ruleset evaluation")
                        if self.rule_evaluations:
                            self.rule_evaluations[-1]['actions'] = [{"action_type": "stop_processing", "message": "Ruleset evaluation halted by guard rule"}]
                        break

                    # Create and store TradeAction objects (with duplicate prevention)
                    new_actions = self._create_and_store_trade_actions(
                        event_action, instrument_name, expert_recommendation, existing_order, generated_actions
                    )
                    action_summaries.extend(new_actions)

                    # Attach triggered actions to the rule_evaluation entry for UI display.
                    # Sanitise enum/datetime values so the dict remains JSON-serialisable
                    # when stored in TradeActionResult.data.
                    if self.rule_evaluations and new_actions:
                        self.rule_evaluations[-1]['actions'] = _sanitize_for_json(new_actions)

                    # Check if we should continue processing more event actions
                    # In force mode, always continue to see all possible actions
                    if not event_action.continue_processing and not self.force_generate_actions:
                        logger.debug(f"Stopping processing after {event_action.name} (continue_processing=False)")
                        break
                else:
                    logger.debug(f"Conditions not met for event action: {event_action.name}")
            
            # Add evaluation tracking to each action summary
            for action_summary in action_summaries:
                if "error" not in action_summary:
                    action_summary["condition_evaluations"] = self.condition_evaluations.copy()
                    action_summary["rule_evaluations"] = self.rule_evaluations.copy()
            
            logger.info(f"✅ Evaluation complete: {len(action_summaries)} action(s) created, {len(self.trade_actions)} stored for execution")
            
            return action_summaries
            
        except Exception as e:
            # InstanceNotFound is a genuine RUNTIME condition here, not a defect: a Ruleset can
            # be deleted while a recommendation still references its id, and the designed
            # behaviour is to report an error for THIS evaluation rather than take down the
            # trading loop. Named explicitly (2026-07-28) rather than left to the broad catch,
            # so every other exception still propagates under BA2_ERROR_MODE=enforce.
            absorb_if_benign(e, InstanceNotFound)
            logger.error(f"Error evaluating ruleset {ruleset_id}: {e}", exc_info=True)
            return [{"error": f"Error evaluating ruleset: {str(e)}"}]
    
    def execute(self, submit_to_broker: bool = True) -> List[Dict[str, Any]]:
        """
        Execute the TradeAction objects that were previously created and stored by evaluate().
        
        Two execution modes:
        1. entering_markets: Execute BUY/SELL actions first, then use created orders for TP/SL
        2. open_positions: Use existing transactions to find orders for TP/SL adjustments
        
        Args:
            submit_to_broker: If True, submit orders to broker immediately. If False, create orders
                            as PENDING without submission (for manual review/execution).
        
        Returns:
            List of action execution results
        """
        action_results = []
        created_order_ids = []  # Track orders created during this execution
        # Transactions a Phase-1 action in THIS pass closed or reduced (a closing sell/buy, a
        # CloseAction, a partial trim). Phase 2 must never adjust their TP/SL: the close is in
        # flight, and re-arming exit legs on it cancels a pending partial close at the broker
        # (AlpacaAccount._handle_filled_entry_exit) or stages exit legs on a closing position.
        closed_or_reduced_txn_ids = set()
        # A closing-type action that RAISED, or returned without saying which transactions it
        # touched: nobody knows what it closed, so Phase 2 adjusts NOTHING on this symbol.
        close_outcome_unknown = False
        
        # Store the submit_to_broker flag for use by actions
        self.submit_to_broker = submit_to_broker
        
        logger.info(f"🚀 EXECUTE() CALLED with {len(self.trade_actions)} trade actions for {self.instrument_name} (submit_to_broker={submit_to_broker})")
        
        # Prepare evaluation details for storage in TradeActionResult
        # This includes condition evaluations, rule evaluations, and action calculations
        evaluation_details = {
            "condition_evaluations": self.condition_evaluations.copy() if hasattr(self, 'condition_evaluations') else [],
            "rule_evaluations": self.rule_evaluations.copy() if hasattr(self, 'rule_evaluations') else []
        }
        
        try:
            if not self.trade_actions:
                logger.warning("No trade actions to execute. Call evaluate() first.")
                return [{
                    "action_type": None,
                    "success": False,
                    "message": "No trade actions to execute. Call evaluate() first.",
                    "data": None,
                    "description": "No actions available for execution"
                }]
            
            # Sort actions by priority (order-creating actions first, then adjustments)
            sorted_actions = self._sort_actions_by_priority(self.trade_actions)
            
            # Categorize actions
            order_creating_actions = []
            adjustment_actions = []
            share_adjustment_actions = []

            for action in sorted_actions:
                action_type = self._get_action_type_from_action(action)
                if (action_type in (ExpertActionType.BUY, ExpertActionType.SELL, ExpertActionType.CLOSE)
                        or action_type in _ALL_OPTION_ACTION_TYPES):
                    # Option actions self-submit (create their own broker order + transaction);
                    # they run in Phase 1 like equity order-creating actions. The option set is
                    # the canonical get_option_action_values() (incl. CLOSE_OPTION + all the
                    # multi-leg credit/debit structures) so no option action is silently dropped.
                    order_creating_actions.append(action)
                elif action_type in [ExpertActionType.ADJUST_TAKE_PROFIT, ExpertActionType.ADJUST_STOP_LOSS]:
                    adjustment_actions.append(action)
                elif action_type in [ExpertActionType.INCREASE_INSTRUMENT_SHARE, ExpertActionType.DECREASE_INSTRUMENT_SHARE]:
                    share_adjustment_actions.append(action)
                else:
                    logger.warning(f"Action {action.__class__.__name__} has unknown type ({action_type}) and will not be executed")

            # Deduplicate: keep only the last TP and last SL action (multiple conflicting TP/SL actions
            # would create multiple OCO orders and override each other — only the last matters)
            tp_actions = [a for a in adjustment_actions if isinstance(a, AdjustTakeProfitAction)]
            sl_actions = [a for a in adjustment_actions if isinstance(a, AdjustStopLossAction)]
            if len(tp_actions) > 1:
                logger.warning(f"Multiple TP actions ({len(tp_actions)}) found for {self.instrument_name} — keeping only last")
            if len(sl_actions) > 1:
                logger.warning(f"Multiple SL actions ({len(sl_actions)}) found for {self.instrument_name} — keeping only last")
            last_tp_action = tp_actions[-1] if tp_actions else None
            last_sl_action = sl_actions[-1] if sl_actions else None
            adjustment_actions = [a for a in [last_tp_action, last_sl_action] if a is not None]

            # Deduplicate share adjustment actions: keep only the last INCREASE and last DECREASE
            increase_actions = [a for a in share_adjustment_actions if isinstance(a, IncreaseInstrumentShareAction)]
            decrease_actions = [a for a in share_adjustment_actions if isinstance(a, DecreaseInstrumentShareAction)]
            if len(increase_actions) > 1:
                logger.warning(f"Multiple INCREASE_SHARE actions ({len(increase_actions)}) found for {self.instrument_name} — keeping only last")
            if len(decrease_actions) > 1:
                logger.warning(f"Multiple DECREASE_SHARE actions ({len(decrease_actions)}) found for {self.instrument_name} — keeping only last")
            share_adjustment_actions = [a for a in [
                increase_actions[-1] if increase_actions else None,
                decrease_actions[-1] if decrease_actions else None
            ] if a is not None]

            logger.info(f"📊 Categorized actions: {len(order_creating_actions)} order-creating, {len(adjustment_actions)} adjustments (deduped), {len(share_adjustment_actions)} share-adjustments (deduped)")
            
            # Validate: If we have adjustment actions, we need either order-creating actions OR existing transactions
            if adjustment_actions and not order_creating_actions and not self.existing_transactions:
                error_msg = f"Cannot execute TP/SL adjustment actions without a BUY/SELL action or existing open transactions for {self.instrument_name or 'unknown instrument'}"
                logger.error(error_msg)
                return [{
                    "action_type": ExpertActionType.ADJUST_TAKE_PROFIT,
                    "success": False,
                    "message": error_msg,
                    "data": None,
                    "description": "Missing order dependency"
                }]
            
            # Transactions a CSP roll rolled in THIS pass (see _CSP_ROLL_ACTION_TYPES).
            rolled_txn_ids: set = set()

            # Phase 1: Execute order-creating actions (entering_markets use case)
            for i, action in enumerate(order_creating_actions):
                try:
                    superseded = self._superseded_by_roll(action, rolled_txn_ids)
                    if superseded is not None:
                        action_results.append(superseded)
                        continue
                    logger.info(f"Phase 1 - Creating order: {action.get_description()}")
                    
                    # Attach evaluation details to the action for storage in TradeActionResult
                    action.evaluation_details = evaluation_details
                    # Set the submit_to_broker flag on the action
                    action.submit_to_broker = self.submit_to_broker
                    
                    execution_result = action.execute()
                    action_type = self._get_action_type_from_action(action)
                    
                    result_dict = {
                        "action_type": execution_result.get('action_type') or action_type,
                        "success": execution_result.get('success', False),
                        "message": execution_result.get('message', ''),
                        "data": execution_result.get('data', {}),
                        "description": action.get_description()
                    }
                    
                    action_results.append(result_dict)
                    
                    # Log trade action activity (entering markets = new entry)
                    from ba2_common.core.utils import log_trade_action_activity
                    expert_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
                    log_trade_action_activity(
                        action_type=action_type,
                        symbol=self.instrument_name,
                        account_id=self.account.id,
                        expert_id=expert_id,
                        success=result_dict['success'],
                        message=result_dict['message'],
                        is_open_position=False,  # New entry
                        additional_data=result_dict.get('data', {})
                    )
                    
                    if action_type in _CSP_ROLL_ACTION_TYPES:
                        roll_data = result_dict.get('data') or {}
                        for key in ('rolled_transaction_ids', 'roll_pending_transaction_ids'):
                            for tid in roll_data.get(key) or []:
                                if tid is not None:
                                    rolled_txn_ids.add(tid)

                    # Closed/reduced transactions, whatever the outcome: a failed leg may still
                    # have cancelled legs or sent part of the close.
                    if _closed_ids_or_unknown(action_type, result_dict.get('data'),
                                              closed_or_reduced_txn_ids):
                        close_outcome_unknown = True

                    # Capture created order ID for use in phase 2
                    if result_dict['success'] and result_dict.get('data', {}).get('order_id'):
                        created_order_ids.append(result_dict['data']['order_id'])
                        logger.info(f"Created order {result_dict['data']['order_id']} - will be used for TP/SL adjustments")
                    
                    logger.info(f"Order creation result: {result_dict['success']} - {result_dict['message']}")
                    
                except Exception as e:
                    if self._get_action_type_from_action(action) in _CLOSING_ACTION_TYPES:
                        # A closing action that RAISED may have sent part of its close. Set
                        # BEFORE absorb_if_benign: a non-benign error propagates out of this
                        # pass entirely (no Phase 2 at all), a benign one continues to Phase 2.
                        close_outcome_unknown = True
                    absorb_if_benign(e)
                    logger.error(f"Error creating order: {e}", exc_info=True)
                    action_results.append({
                        "action_type": self._get_action_type_from_action(action),
                        "success": False,
                        "message": f"Error executing action: {str(e)}",
                        "data": None,
                        "description": action.get_description()
                    })
            
            # Phase 1.5: Create transactions for newly created orders (required for TP/SL)
            if created_order_ids and adjustment_actions:
                logger.info(f"Creating transactions for {len(created_order_ids)} new orders before TP/SL adjustments")
                from ba2_common.core.db import update_instance
                from ba2_common.core.models import TradingOrder
                from ba2_common.core.types import AssetClass

                for order_id in created_order_ids:
                    order = get_instance(TradingOrder, order_id)
                    # Option actions self-submit via submit_option_order, which already
                    # creates the order's own Transaction. Such orders arrive here already
                    # FILLED + linked to a transaction; skip them so we don't double-handle.
                    if order and order.asset_class == AssetClass.OPTION:
                        logger.debug(f"Skipping Phase 1.5 transaction creation for self-submitted option order {order_id}")
                        continue
                    if order and not order.transaction_id:
                        try:
                            # Create transaction for the order using account interface private method
                            self.account._create_transaction_for_order(order)
                            # Update the order in database with new transaction_id
                            update_instance(order)
                            logger.info(f"Created transaction {order.transaction_id} for order {order_id}")
                        except Exception as e:
                            absorb_if_benign(e)
                            logger.error(f"Error creating transaction for order {order_id}: {e}", exc_info=True)
            
            # Phase 2: Execute adjustment actions (TP/SL)
            if adjustment_actions:
                # Determine which orders to adjust
                orders_to_adjust = []
                
                if created_order_ids:
                    # entering_markets: Use newly created orders (refresh from DB to get transaction_id)
                    from ba2_common.core.models import TradingOrder

                    for order_id in created_order_ids:
                        order = get_instance(TradingOrder, order_id)
                        if order:
                            orders_to_adjust.append(order)
                            logger.info(f"Will adjust TP/SL for newly created order {order_id} (transaction: {order.transaction_id})")
                    
                elif self.existing_transactions:
                    # open_positions: Find entry orders for existing transactions
                    from ba2_common.core.TransactionHelper import TransactionHelper

                    for transaction in self.existing_transactions:
                        try:
                            entry_order = TransactionHelper.get_entry_order(transaction)
                            if entry_order:
                                orders_to_adjust.append(entry_order)
                                logger.info(f"Will adjust TP/SL for existing transaction {transaction.id} entry order {entry_order.id}")
                            else:
                                logger.error(
                                    f"No entry order found for transaction {transaction.id} "
                                    f"(symbol: {transaction.symbol}) — cannot adjust TP/SL"
                                )
                        except Exception as e:
                            absorb_if_benign(e)
                            logger.error(
                                f"Error finding entry order for transaction {transaction.id}: {e}",
                                exc_info=True
                            )

                if orders_to_adjust:
                    kept = []
                    for _order in orders_to_adjust:
                        _txn_id = getattr(_order, 'transaction_id', None)
                        if _is_option_order(_order):
                            # TP/SL adjust actions are SHARE-price actions. An option position's
                            # exits are its own rules (close_option on its P&L fields); a share
                            # stop written on it would, live, cancel its pending close.
                            reason, why = "option_position", "it is an OPTION position"
                        elif close_outcome_unknown:
                            reason, why = ("close_outcome_unknown",
                                           "a closing action this pass failed or did not say "
                                           "what it closed")
                        elif _txn_id in closed_or_reduced_txn_ids:
                            reason, why = ("closed_or_reduced_this_pass",
                                           "this pass closed or reduced the position")
                        else:
                            kept.append(_order)
                            continue
                        logger.info(
                            f"Phase 2 - skipping TP/SL adjustment of transaction {_txn_id} "
                            f"({self.instrument_name}): {why}")
                        action_results.append({
                            "action_type": ExpertActionType.ADJUST_STOP_LOSS,
                            "success": True,
                            "message": f"TP/SL adjustment skipped for {self.instrument_name}: {why}",
                            "data": {"transaction_id": _txn_id, "skipped": reason},
                            "description": f"TP/SL adjustment skipped ({reason})",
                        })
                    if not kept:
                        adjustment_actions = []
                    orders_to_adjust = kept

                if not orders_to_adjust and adjustment_actions:
                    error_msg = (
                        f"No orders available for TP/SL adjustments for {self.instrument_name or 'unknown'} "
                        f"(created_orders: {len(created_order_ids)}, existing_transactions: {len(self.existing_transactions)})"
                    )
                    logger.error(error_msg)

                    # Log failure activity so it appears in Activity Monitor
                    try:
                        from ba2_common.core.db import log_activity
                        from ba2_common.core.types import ActivityLogSeverity, ActivityLogType

                        expert_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
                        action_descs = [a.get_description() for a in adjustment_actions]
                        log_activity(
                            severity=ActivityLogSeverity.FAILURE,
                            activity_type=ActivityLogType.TP_SL_ADJUSTED,
                            description=f"Failed TP/SL adjustment for {self.instrument_name}: no entry orders found",
                            data={
                                "symbol": self.instrument_name,
                                "error": error_msg,
                                "adjustment_actions": action_descs,
                                "existing_transaction_ids": [t.id for t in self.existing_transactions],
                            },
                            source_account_id=self.account.id if self.account else None,
                            source_expert_id=expert_id
                        )
                    except Exception as log_error:
                        logger.warning(f"Failed to log TP/SL adjustment failure activity: {log_error}")
                
                # Execute adjustment actions for each order
                # When both TP and SL are present, merge into a single adjust_tp_sl call
                for order in orders_to_adjust:
                    try:
                        from ba2_common.core.utils import log_trade_action_activity
                        expert_id = self.expert_recommendation.instance_id if self.expert_recommendation else None

                        if last_tp_action and last_sl_action:
                            # Merged: compute both prices and call adjust_tp_sl once
                            last_tp_action.existing_order = order
                            last_sl_action.existing_order = order
                            tp_price = last_tp_action.compute_price(order)
                            sl_price = last_sl_action.compute_price(order)

                            if tp_price and sl_price:
                                from ba2_common.core.models import Transaction
                                transaction = get_instance(Transaction, order.transaction_id) if order.transaction_id else None
                                if transaction:
                                    # The SAME stop policy the SL-only path applies (ratchet by
                                    # default; opt-in loosening to the max-loss stop). When the
                                    # existing stop stands, pass None -- "don't adjust SL" to both
                                    # AlpacaAccount._adjust_tpsl_internal and
                                    # BacktestAccount.adjust_tp_sl -- so the TP half still applies
                                    # and the SL is neither rewritten nor re-sent. The TP is
                                    # unaffected by the policy.
                                    requested_sl = sl_price
                                    sl_price, sl_reason = ruleset_stop_policy(
                                        transaction, requested_sl,
                                        stop_is_long_position(transaction, order),
                                        last_sl_action.resolve_expert,
                                        price_getter=last_sl_action.get_current_price,
                                        # compute_price above recorded the rule's pre-floor stop
                                        rule_price=last_sl_action.rule_price)
                                    sl_kept = sl_reason in RULESET_STOP_KEPT_REASONS
                                    sl_to_send = None if sl_kept else sl_price
                                    logger.info(f"Phase 2 (merged) - Adjusting order {order.id}: TP=${tp_price:.2f}, SL=${sl_price:.2f}"
                                                + (f" (kept: {sl_reason}; ruleset asked ${requested_sl:.2f})" if sl_kept else ""))
                                    # Stamp where each level was computed from BEFORE the account
                                    # builds anything from them (a kept stop keeps its anchor).
                                    from ba2_common.core.trade_cycle import record_level_anchor
                                    _anchors = {"tp": last_tp_action.last_anchor_price}
                                    if sl_to_send is not None:
                                        _anchors["stop"] = last_sl_action.last_anchor_price
                                    record_level_anchor(transaction.id, **_anchors)
                                    transaction = get_instance(Transaction, transaction.id) or transaction
                                    success = self.account.adjust_tp_sl(transaction, tp_price, sl_to_send, source="ruleset")
                                    if sl_kept:
                                        desc = (f"Adjusted TP=${tp_price:.2f} for {self.instrument_name}; "
                                                f"SL kept at ${sl_price:.2f} ({sl_reason})")
                                    else:
                                        desc = f"Adjusted TP=${tp_price:.2f} and SL=${sl_price:.2f} for {self.instrument_name}"
                                    result_dict = {
                                        "action_type": ExpertActionType.ADJUST_TAKE_PROFIT,
                                        "success": success,
                                        "message": desc if success else f"Failed to adjust TP/SL for {self.instrument_name}",
                                        "data": {"order_id": order.id, "tp_price": tp_price, "sl_price": sl_price,
                                                 "sl_requested": requested_sl, "sl_policy": sl_reason},
                                        "description": desc
                                    }
                                    action_results.append(result_dict)
                                    log_trade_action_activity(
                                        # Log what was actually adjusted: a kept stop means only the TP moved.
                                        action_type=(ExpertActionType.ADJUST_TAKE_PROFIT if sl_kept
                                                     else ACTION_ADJUST_TP_SL),
                                        symbol=self.instrument_name,
                                        account_id=self.account.id,
                                        expert_id=expert_id,
                                        success=success,
                                        message=result_dict['message'],
                                        is_open_position=True,
                                        additional_data=result_dict.get('data', {})
                                    )
                                    logger.info(f"Merged TP/SL result: {success} - {result_dict['message']}")
                                else:
                                    logger.error(f"No transaction found for order {order.id}, cannot merge TP/SL")
                            else:
                                logger.error(f"Could not compute TP ({tp_price}) or SL ({sl_price}) for order {order.id} — falling back to sequential execution")
                                for action in [last_tp_action, last_sl_action]:
                                    action.existing_order = order
                                    action.evaluation_details = evaluation_details
                                    action.submit_to_broker = self.submit_to_broker
                                    execution_result = action.execute()
                                    action_type = self._get_action_type_from_action(action)
                                    result_dict = {
                                        "action_type": execution_result.get('action_type') or action_type,
                                        "success": execution_result.get('success', False),
                                        "message": execution_result.get('message', ''),
                                        "data": execution_result.get('data', {}),
                                        "description": action.get_description()
                                    }
                                    action_results.append(result_dict)

                        else:
                            # Single TP or single SL — execute normally
                            for action in adjustment_actions:
                                action.existing_order = order
                                action.evaluation_details = evaluation_details
                                action.submit_to_broker = self.submit_to_broker

                                logger.info(f"Phase 2 - Adjusting order {order.id}: {action.get_description()}")
                                execution_result = action.execute()
                                action_type = self._get_action_type_from_action(action)

                                result_dict = {
                                    "action_type": execution_result.get('action_type') or action_type,
                                    "success": execution_result.get('success', False),
                                    "message": execution_result.get('message', ''),
                                    "data": execution_result.get('data', {}),
                                    "description": action.get_description()
                                }
                                action_results.append(result_dict)
                                log_trade_action_activity(
                                    action_type=action_type,
                                    symbol=self.instrument_name,
                                    account_id=self.account.id,
                                    expert_id=expert_id,
                                    success=result_dict['success'],
                                    message=result_dict['message'],
                                    is_open_position=True,
                                    additional_data=result_dict.get('data', {})
                                )
                                logger.info(f"Adjustment result: {result_dict['success']} - {result_dict['message']}")

                    except Exception as e:
                        absorb_if_benign(e)
                        logger.error(f"Error executing adjustment action for order {order.id}: {e}", exc_info=True)
                        action_results.append({
                            "action_type": ExpertActionType.ADJUST_TAKE_PROFIT,
                            "success": False,
                            "message": f"Error executing action: {str(e)}",
                            "data": None,
                            "description": f"Adjustment failed for order {order.id}"
                        })
            
            # Phase 3: Execute share adjustment actions (INCREASE/DECREASE_INSTRUMENT_SHARE)
            for action in share_adjustment_actions:
                try:
                    action.evaluation_details = evaluation_details
                    action.submit_to_broker = self.submit_to_broker
                    action_type = self._get_action_type_from_action(action)

                    logger.info(f"Phase 3 - Share adjustment: {action.get_description()}")
                    execution_result = action.execute()

                    result_dict = {
                        "action_type": execution_result.get('action_type') or action_type,
                        "success": execution_result.get('success', False),
                        "message": execution_result.get('message', ''),
                        "data": execution_result.get('data', {}),
                        "description": action.get_description()
                    }
                    action_results.append(result_dict)

                    from ba2_common.core.utils import log_trade_action_activity
                    expert_id = self.expert_recommendation.instance_id if self.expert_recommendation else None
                    log_trade_action_activity(
                        action_type=action_type,
                        symbol=self.instrument_name,
                        account_id=self.account.id,
                        expert_id=expert_id,
                        success=result_dict['success'],
                        message=result_dict['message'],
                        is_open_position=True,
                        additional_data=result_dict.get('data', {})
                    )
                    logger.info(f"Share adjustment result: {result_dict['success']} - {result_dict['message']}")

                except Exception as e:
                    absorb_if_benign(e)
                    logger.error(f"Error executing share adjustment action: {e}", exc_info=True)
                    action_results.append({
                        "action_type": self._get_action_type_from_action(action),
                        "success": False,
                        "message": f"Error executing action: {str(e)}",
                        "data": None,
                        "description": action.get_description()
                    })

        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error in execute: {e}", exc_info=True)
            action_results.append({
                "action_type": None,
                "success": False,
                "message": f"Error executing actions: {str(e)}",
                "data": None,
                "description": "Action execution failed due to error"
            })

        return action_results
    
    def _evaluate_conditions(self, event_action: EventAction, instrument_name: str,
                           expert_recommendation: ExpertRecommendation,
                           existing_order: Optional[TradingOrder]) -> bool:
        """
        Evaluate all conditions (triggers) for an event action.
        
        Args:
            event_action: The event action containing triggers to evaluate
            instrument_name: Instrument name
            expert_recommendation: Expert recommendation
            existing_order: Optional existing order
            
        Returns:
            True if all conditions are met, False otherwise
        """
        try:
            rule_evaluation = {
                "rule_name": event_action.name,
                "rule_id": event_action.id,
                "conditions": [],
                "all_conditions_met": True,
                "executed": False
            }
            
            triggers = event_action.triggers
            if not triggers:
                logger.debug(f"No triggers defined for event action {event_action.name}")
                rule_evaluation["all_conditions_met"] = True
                rule_evaluation["executed"] = True
                self.rule_evaluations.append(rule_evaluation)
                return True  # No conditions means always true
            
            # Process each trigger condition
            for trigger_key, trigger_config in triggers.items():
                logger.debug(f"Evaluating trigger: {trigger_key}")
                
                condition_evaluation = {
                    "trigger_key": trigger_key,
                    "event_type": None,
                    "operator": trigger_config.get('operator'),
                    "value": trigger_config.get('value'),
                    "reference_value": trigger_config.get('reference_value'),  # NEW: For storing reference value type
                    "condition_result": False,
                    "condition_description": None,
                    "error": None,
                    "left_operand": None,  # NEW: Actual calculated/compared value
                    "right_operand": None  # NEW: The threshold/target value
                }
                
                # Parse trigger configuration
                event_type_str = trigger_config.get('event_type')
                if not event_type_str:
                    logger.warning(f"No event_type specified for trigger {trigger_key}")
                    condition_evaluation["error"] = "No event_type specified"
                    condition_evaluation["condition_description"] = "Invalid trigger configuration"
                    rule_evaluation["conditions"].append(condition_evaluation)
                    # An unreadable trigger FAILS the rule, like "Could not create condition"
                    # below: skipping it left the other triggers to decide, so a one-trigger
                    # rule fired unconditionally.
                    rule_evaluation["all_conditions_met"] = False
                    continue
                
                try:
                    event_type = ExpertEventType(event_type_str)
                    condition_evaluation["event_type"] = event_type_str
                except ValueError:
                    logger.error(f"Invalid event type: {event_type_str}")
                    condition_evaluation["error"] = f"Invalid event type: {event_type_str}"
                    condition_evaluation["condition_description"] = "Invalid event type"
                    rule_evaluation["conditions"].append(condition_evaluation)
                    # Unknown to THIS code (a rollback, or a rule from newer code): fail the rule.
                    rule_evaluation["all_conditions_met"] = False
                    continue
                
                # Create condition instance
                condition = self._create_condition_from_trigger(
                    event_type, trigger_config, instrument_name, 
                    expert_recommendation, existing_order
                )
                
                if not condition:
                    logger.warning(f"Could not create condition for trigger {trigger_key}")
                    condition_evaluation["error"] = "Could not create condition"
                    condition_evaluation["condition_description"] = "Condition creation failed"
                    rule_evaluation["conditions"].append(condition_evaluation)
                    rule_evaluation["all_conditions_met"] = False
                    continue
                
                # A condition that must know WHICH member its own rule opens (structure_share)
                # defines ``bind_event_action``; no other condition does, so for every other
                # trigger this is one attribute lookup and nothing happens (GA-neutral).
                bind = getattr(condition, "bind_event_action", None)
                if bind is not None:
                    bind(event_action)

                # Get condition description
                condition_evaluation["condition_description"] = condition.get_description()
                
                # Evaluate condition
                condition_result = condition.evaluate()
                condition_evaluation["condition_result"] = condition_result
                
                # Capture calculated value for numeric conditions
                if hasattr(condition, 'get_calculated_value'):
                    calculated_value = condition.get_calculated_value()
                    if calculated_value is not None:
                        condition_evaluation["calculated_value"] = calculated_value
                        # For numeric conditions, left_operand is calculated value, right_operand is the threshold
                        condition_evaluation["left_operand"] = calculated_value
                        condition_evaluation["right_operand"] = trigger_config.get('value')

                # Capture actual value display for all condition types
                actual_display = condition.get_actual_value_display()
                if actual_display is not None:
                    condition_evaluation["actual_value_display"] = actual_display

                # Market-condition gates (design 2026-09-15 section 7) record WHY an observation
                # was unusable, not only that the gate failed: a threshold miss and a missing
                # feature row are the same False here and must never be counted as the same
                # thing (the per-run report separates "gate rejected" from "unknown input by
                # reason"). Only MarketConditionCompare defines ``last_status``, so this is one
                # attribute lookup for every other condition and adds no key to their records.
                mc_status = getattr(condition, "last_status", None)
                if mc_status is not None:
                    condition_evaluation["market_condition_status"] = mc_status
                    condition_evaluation["market_condition_reason"] = getattr(
                        condition, "last_reason", "")

                # For flag conditions (like new_target_higher), try to capture comparison values
                # Check if condition has stored comparison attributes after evaluation
                if hasattr(condition, 'current_tp_price'):
                    condition_evaluation["left_operand"] = getattr(condition, 'current_tp_price', None)
                if hasattr(condition, 'new_target_price'):
                    condition_evaluation["right_operand"] = getattr(condition, 'new_target_price', None)
                if hasattr(condition, 'percent_diff'):
                    condition_evaluation["calculated_value"] = getattr(condition, 'percent_diff', None)
                
                logger.debug(f"Condition description: {condition.get_description()}")
                logger.debug(f"Condition {trigger_key} result: {condition_result}")
                
                rule_evaluation["conditions"].append(condition_evaluation)
                self.condition_evaluations.append(condition_evaluation.copy())
                
                if not condition_result:
                    logger.debug(f"Condition {trigger_key} not met")
                    rule_evaluation["all_conditions_met"] = False
                    
                    # If not in "evaluate all" mode, stop here
                    if not self.evaluate_all_conditions:
                        logger.debug(f"Stopping evaluation (evaluate_all_conditions=False)")
                        self.rule_evaluations.append(rule_evaluation)
                        return False
                    else:
                        logger.debug(f"Continuing to next condition (evaluate_all_conditions=True)")
            
            # Check final result
            all_met = rule_evaluation["all_conditions_met"]
            if all_met:
                logger.debug(f"All conditions met for event action {event_action.name}")
                rule_evaluation["executed"] = True
            else:
                logger.debug(f"Not all conditions met for event action {event_action.name}")
            
            self.rule_evaluations.append(rule_evaluation)
            return all_met
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error evaluating conditions for event action {event_action.name}: {e}", exc_info=True)
            # Add error to rule evaluation
            rule_evaluation = {
                "rule_name": event_action.name,
                "rule_id": event_action.id,
                "conditions": [],
                "all_conditions_met": False,
                "executed": False,
                "error": str(e)
            }
            self.rule_evaluations.append(rule_evaluation)
            return False
    
    def _create_condition_from_trigger(self, event_type: ExpertEventType, trigger_config: Dict[str, Any],
                                     instrument_name: str, expert_recommendation: ExpertRecommendation,
                                     existing_order: Optional[TradingOrder]) -> Optional[TradeCondition]:
        """
        Create a condition instance from trigger configuration.
        
        Args:
            event_type: Type of condition to create
            trigger_config: Configuration for the trigger
            instrument_name: Instrument name
            expert_recommendation: Expert recommendation
            existing_order: Optional existing order
            
        Returns:
            TradeCondition instance or None if creation failed
        """
        try:
            # Extract operator and value for numeric conditions
            operator_str = trigger_config.get('operator')
            value = trigger_config.get('value')
            
            # Create condition using factory function
            condition = create_condition(
                event_type=event_type,
                account=self.account,
                instrument_name=instrument_name,
                expert_recommendation=expert_recommendation,
                existing_order=existing_order,
                operator_str=operator_str,
                value=value
            )
            
            return condition
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error creating condition for {event_type}: {e}", exc_info=True)
            return None
    
    def _create_and_store_trade_actions(self, event_action: EventAction, instrument_name: str,
                                      expert_recommendation: ExpertRecommendation,
                                      existing_order: Optional[TradingOrder],
                                      generated_actions: set) -> List[Dict[str, Any]]:
        """
        Create TradeAction objects for an event action and store them for later execution.
        
        Args:
            event_action: The event action containing actions to create
            instrument_name: Instrument name
            expert_recommendation: Expert recommendation
            existing_order: Optional existing order
            generated_actions: Set of action keys already generated (to prevent duplicates)
            
        Returns:
            List of action summaries
        """
        action_summaries = []
        
        try:
            actions = event_action.actions
            if not actions:
                logger.debug(f"No actions defined for event action {event_action.name}")
                return action_summaries
            
            # Create trade recommendation from expert recommendation
            # Use recommended_action which is the correct attribute name in ExpertRecommendation model
            # The recommended_action is already an OrderRecommendation enum, so use it directly
            order_recommendation = expert_recommendation.recommended_action
            
            # Process each action
            for action_key, action_config in actions.items():
                logger.debug(f"Creating TradeAction: {action_key}")
                
                # Parse action configuration
                action_type_str = action_config.get('action_type') or action_config.get('type')
                if not action_type_str:
                    logger.warning(f"No action_type specified for action {action_key}")
                    continue
                
                try:
                    action_type = ExpertActionType(action_type_str)
                except ValueError:
                    logger.error(f"Invalid action type: {action_type_str}")
                    continue
                
                # NEW: Create unique key for this action (prevents duplicates)
                # Hash based on action type + key configuration parameters
                import hashlib
                import json
                action_hash_data = {
                    "type": action_type.value,
                    "reference_value": action_config.get('reference_value'),
                    "value": action_config.get('value'),
                    "instrument": instrument_name
                }
                # Option actions are distinguished by their strike/dte/sizing params (not
                # reference_value/value), so include those when present to avoid two
                # different option actions hashing to the same key and being deduped.
                for opt_key in ('strike_method', 'strike_param', 'dte_min', 'dte_max', 'sizing'):
                    if opt_key in action_config:
                        action_hash_data[opt_key] = action_config.get(opt_key)
                action_hash = hashlib.md5(json.dumps(action_hash_data, sort_keys=True).encode()).hexdigest()
                action_unique_key = f"{action_type.value}_{action_hash}"
                
                # Skip if this exact action was already generated
                if action_unique_key in generated_actions:
                    logger.debug(f"Skipping duplicate action: {action_type.value} (already generated)")
                    continue
                
                # Mark this action as generated
                generated_actions.add(action_unique_key)
                
                # Create TradeAction instance
                trade_action = self._create_trade_action(
                    action_type, action_config, instrument_name,
                    order_recommendation, existing_order, expert_recommendation,
                    event_action=event_action,
                )
                
                if trade_action:
                    # Store the action for later execution
                    self.trade_actions.append(trade_action)
                    
                    # Create summary for display with calculation details
                    action_summary = {
                        "action_type": action_type,
                        "description": trade_action.get_description(),
                        "action_config": {}  # Store configuration for display
                    }
                    
                    # Extract calculation details for TP/SL actions
                    if action_type in [ExpertActionType.ADJUST_TAKE_PROFIT, ExpertActionType.ADJUST_STOP_LOSS]:
                        # Get calculation preview if action supports it
                        if hasattr(trade_action, 'get_calculation_preview'):
                            calc_preview = trade_action.get_calculation_preview()
                            action_summary["action_config"]["reference_type"] = calc_preview.get("reference_type")
                            action_summary["action_config"]["adjustment_percent"] = calc_preview.get("percent")
                            action_summary["action_config"]["reference_price"] = calc_preview.get("reference_price")
                            action_summary["action_config"]["calculated_price"] = calc_preview.get("calculated_price")
                        else:
                            # Fallback to basic config
                            action_summary["action_config"]["reference_value"] = action_config.get('reference_value')
                            action_summary["action_config"]["percent"] = action_config.get('value')
                    elif action_type in _OPTION_ENTRY_ACTION_TYPES:
                        # The EFFECTIVE selection box (strike method/param, DTE window, sizing,
                        # liquidity gates, policy weights) read off the built action, so a key
                        # the rule left out shows the default the action actually used.
                        action_summary["action_config"]["option_params"] = {
                            key: getattr(trade_action, key)
                            for key in _OPTION_ENTRY_PARAM_KEYS
                            if isinstance(getattr(trade_action, key, None), (bool, int, float, str))
                        }
                    
                    action_summaries.append(action_summary)
                    logger.info(f"Created and stored TradeAction: {action_type.value} for {instrument_name}")
                else:
                    logger.warning(f"Failed to create TradeAction for {action_type}")
                    action_summaries.append({
                        "error": f"Failed to create TradeAction for {action_type}",
                        "description": f"Action creation failed for {action_type_str}"
                    })
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error creating trade actions for event action {event_action.name}: {e}", exc_info=True)
            action_summaries.append({
                "error": f"Error creating trade actions: {str(e)}",
                "description": "Action creation failed due to error"
            })
        
        return action_summaries
    
    def _create_trade_action(self, action_type: ExpertActionType, action_config: Dict[str, Any],
                           instrument_name: str, order_recommendation: OrderRecommendation,
                           existing_order: Optional[TradingOrder],
                           expert_recommendation: ExpertRecommendation,
                           event_action: Any = None) -> Optional[TradeAction]:
        """
        Create a TradeAction instance from action configuration.
        
        Args:
            action_type: Type of action to create
            action_config: Configuration for the action
            instrument_name: Instrument name
            order_recommendation: Trade recommendation
            existing_order: Optional existing order
            expert_recommendation: Expert recommendation for linking
            
        Returns:
            TradeAction instance or None if creation failed
        """
        try:
            # Extract additional parameters for specific action types
            kwargs = {}

            if action_type in (ExpertActionType.BUY, ExpertActionType.SELL):
                # Optional CLOSE PERCENT (1..100) for a buy covering a short / a sell closing a
                # long: the rule's action value. Absent -> a full close. Entries ignore it.
                if action_config.get('value') is not None:
                    kwargs['percent'] = action_config.get('value')
            if action_type == ExpertActionType.BUY:
                # Optional round-lot sizing (e.g. lot_size=100 for option-overlay
                # strategies whose contracts cover 100 shares each).
                if 'lot_size' in action_config and action_config.get('lot_size'):
                    kwargs['lot_size'] = action_config.get('lot_size')
                # The style-group MEMBER TAG of an equity-entry member (O_CC / O_PP, plan
                # 2026-09-25 option-stage2-build E1): only when the rule carries one, so every
                # existing BUY is built exactly as before.
                if action_config.get('entry_tag') is not None:
                    kwargs['entry_tag'] = action_config.get('entry_tag')
                    # ...and the cap of the rule's own structure_share leaf, when it has one: the stock
                    # is sized later, in a batch, where the rule-time condition cannot see the
                    # same-cycle candidates (plan 2026-11-11 stock-member share cap).
                    share_cap = _rule_share_cap_pct(event_action)
                    if share_cap is not None:
                        kwargs['share_cap_pct'] = share_cap
            elif action_type == ExpertActionType.ADJUST_TAKE_PROFIT:
                # Extract reference_value and percent (value) for TP calculation
                kwargs['reference_value'] = action_config.get('reference_value')
                kwargs['percent'] = action_config.get('value')  # 'value' in config is the percentage
                # Also allow direct take_profit_price if provided
                kwargs['take_profit_price'] = action_config.get('take_profit_price')
            elif action_type == ExpertActionType.ADJUST_STOP_LOSS:
                # Extract reference_value and percent (value) for SL calculation
                kwargs['reference_value'] = action_config.get('reference_value')
                kwargs['percent'] = action_config.get('value')  # 'value' in config is the percentage
                # Also allow direct stop_loss_price if provided
                kwargs['stop_loss_price'] = action_config.get('stop_loss_price')
            elif action_type in (ExpertActionType.INCREASE_INSTRUMENT_SHARE,
                                 ExpertActionType.DECREASE_INSTRUMENT_SHARE):
                kwargs['target_percent'] = share_adjust_target_percent(action_type, action_config)
            elif action_type == ExpertActionType.CLOSE_OPTION:
                # FORCED vs DISCRETIONARY exit (review 2026-08-30 F7): classified from
                # the firing rule's triggers so the backtest's close concession knows
                # whether to cross the modelled spread fully (SL/DTE) or concede the
                # entry's fraction. Inert in live (no modelled spread).
                kwargs['forced_exit'] = forced_option_exit(event_action)
                # WHY it closes, and WHICH rule fired it -- RECORDED on the close order's
                # exit_record (plan Part C3), never read by the close decision itself.
                kwargs['close_trigger'] = option_close_trigger(event_action)
                kwargs['rule_id'] = getattr(event_action, 'id', None)
                kwargs['rule_name'] = getattr(event_action, 'name', None)
                # WHICH option to close. Absent on every pre-existing rule (unchanged
                # behaviour: the evaluated order, else its transaction's option entry).
                # Present only on the equity-entry overlay keys, whose evaluated order is
                # the STOCK -- see CloseOptionAction.close_target.
                if action_config.get('close_target'):
                    kwargs['close_target'] = action_config.get('close_target')
            elif action_type in _CSP_ROLL_ACTION_TYPES:
                # The roll's parameters: its credit floor and its hard cap on rolls per position.
                # Forwarded only when present -- an absent one reaches the action as None and the
                # action REFUSES (never read as "no minimum" / "no cap"). Which contract comes
                # from the entry's own stamped box.
                for key in ('roll_min_credit_pct', 'roll_max_count'):
                    if key in action_config:
                        kwargs[key] = action_config[key]
                kwargs['rule_id'] = getattr(event_action, 'id', None)
                kwargs['rule_name'] = getattr(event_action, 'name', None)
            elif action_type in _OPTION_ENTRY_ACTION_TYPES:
                # Option ENTRY actions: pull strike/dte/sizing/liquidity/wing params from config.
                # Only forward keys that are present so the action's own defaults apply otherwise.
                # (CLOSE_OPTION takes none of these — it resolves the contract from the position.)
                for opt_key in _OPTION_ENTRY_PARAM_KEYS:
                    if opt_key in action_config:
                        kwargs[opt_key] = action_config.get(opt_key)
                # An OVERLAY (covered call / protective put, written by an OPEN_POSITIONS rule
                # on a held position) authors no member tag: it INHERITS the tag of the
                # position it is written on -- the evaluated ``existing_order``, the row the
                # rule's own ``entry_tag`` leaf was scoped by (stage-2 E2 review C1). So a
                # wheel member's covered call carries the wheel's tag and that member's own
                # tag-scoped exits can see it. Untagged position -> nothing inherited
                # (byte-identical); an authored tag wins. Shared by both runtimes: the live
                # open-positions pass builds its actions through this same evaluator.
                if (action_type in _OVERLAY_ACTION_TYPES and kwargs.get('entry_tag') is None
                        and existing_order is not None):
                    inherited = order_entry_tag(existing_order)
                    if inherited is not None:
                        kwargs['entry_tag'] = inherited

            # Create action using factory function, passing expert_recommendation
            action = create_action(
                action_type=action_type,
                instrument_name=instrument_name,
                account=self.account,
                order_recommendation=order_recommendation,
                existing_order=existing_order,
                expert_recommendation=expert_recommendation,
                **kwargs
            )
            
            return action
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error creating trade action for {action_type}: {e}", exc_info=True)
            return None
    
    def _get_action_type_from_action(self, action: TradeAction) -> Optional[ExpertActionType]:
        """
        Get the ExpertActionType from a TradeAction instance.
        
        Args:
            action: TradeAction instance
            
        Returns:
            Corresponding ExpertActionType or None
        """
        try:
            # Map action classes to action types
            action_type_map = {
                'BuyAction': ExpertActionType.BUY,
                'SellAction': ExpertActionType.SELL,
                'CloseAction': ExpertActionType.CLOSE,
                'AdjustTakeProfitAction': ExpertActionType.ADJUST_TAKE_PROFIT,
                'AdjustStopLossAction': ExpertActionType.ADJUST_STOP_LOSS,
                'IncreaseInstrumentShareAction': ExpertActionType.INCREASE_INSTRUMENT_SHARE,
                'DecreaseInstrumentShareAction': ExpertActionType.DECREASE_INSTRUMENT_SHARE,
                'BuyCallAction': ExpertActionType.BUY_CALL,
                'OpenBullCallSpreadAction': ExpertActionType.OPEN_BULL_CALL_SPREAD,
                'SellCoveredCallAction': ExpertActionType.SELL_COVERED_CALL,
                'BuyPutAction': ExpertActionType.BUY_PUT,
                'OpenBearPutSpreadAction': ExpertActionType.OPEN_BEAR_PUT_SPREAD,
                'BuyProtectivePutAction': ExpertActionType.BUY_PROTECTIVE_PUT,
                'SellCashSecuredPutAction': ExpertActionType.SELL_CASH_SECURED_PUT,
                'OpenBearCallSpreadAction': ExpertActionType.OPEN_BEAR_CALL_SPREAD,
                'OpenBullPutSpreadAction': ExpertActionType.OPEN_BULL_PUT_SPREAD,
                'OpenStraddleAction': ExpertActionType.OPEN_STRADDLE,
                'OpenStrangleAction': ExpertActionType.OPEN_STRANGLE,
                'OpenShortStraddleAction': ExpertActionType.OPEN_SHORT_STRADDLE,
                'OpenShortStrangleAction': ExpertActionType.OPEN_SHORT_STRANGLE,
                'OpenIronCondorAction': ExpertActionType.OPEN_IRON_CONDOR,
                'OpenJadeLizardAction': ExpertActionType.OPEN_JADE_LIZARD,
                'OpenCallButterflyAction': ExpertActionType.OPEN_CALL_BUTTERFLY,
                'OpenPutRatioSpreadAction': ExpertActionType.OPEN_PUT_RATIO_SPREAD,
                'OpenCallBackspreadAction': ExpertActionType.OPEN_CALL_BACKSPREAD,
                'OpenPutBackspreadAction': ExpertActionType.OPEN_PUT_BACKSPREAD,
                'OpenPMCCAction': ExpertActionType.OPEN_PMCC,
                'RollPMCCShortAction': ExpertActionType.ROLL_PMCC_SHORT,
                'RollShortPutOutAction': ExpertActionType.ROLL_SHORT_PUT_OUT,
                'RollShortPutUpAction': ExpertActionType.ROLL_SHORT_PUT_UP,
                'CloseOptionAction': ExpertActionType.CLOSE_OPTION,
            }
            
            class_name = action.__class__.__name__
            return action_type_map.get(class_name)
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error getting action type from action: {e}", exc_info=True)
            return None
    
    def _superseded_by_roll(self, action, rolled_txn_ids: set) -> Optional[Dict[str, Any]]:
        """The skipped result of a ``close_option`` -- or of a SECOND short-put roll -- whose
        transaction a CSP roll already rolled in this pass, else ``None`` (run it). Design
        2026-12-15 csp-roll §3: the roll rules carry ``continue_processing`` so a REFUSED roll
        falls through to the closes behind it; a roll that WENT OUT replaces them, and a second
        matching roll rule (up + out on one bar) must not roll the fresh put again."""
        if not rolled_txn_ids:
            return None
        action_type = self._get_action_type_from_action(action)
        if action_type != ExpertActionType.CLOSE_OPTION and action_type not in _CSP_ROLL_ACTION_TYPES:
            return None
        order = getattr(action, 'existing_order', None)
        txn_id = getattr(order, 'transaction_id', None) if order is not None else None
        if txn_id is None or txn_id not in rolled_txn_ids:
            return None
        verb = getattr(action_type, "value", action_type)
        message = (f"{verb} on {self.instrument_name} skipped: transaction {txn_id} was "
                   f"rolled by a short-put roll earlier in this pass, or has a roll ticket "
                   f"still working (the roll replaced it)")
        logger.info(message)
        return {"action_type": action_type, "success": False,
                "message": message,
                "data": {"superseded_by_roll": True, "closed_transaction_ids": []},
                "description": action.get_description()}

    def _sort_actions_by_priority(self, actions: List[TradeAction]) -> List[TradeAction]:
        """
        Sort actions by execution priority to ensure order-creating actions execute first.
        
        Priority order (lower number = higher priority):
        1. BUY, SELL (create orders)
        2. CLOSE (closes positions)
        3. ADJUST_TAKE_PROFIT, ADJUST_STOP_LOSS (require existing orders)
        
        Args:
            actions: List of TradeAction objects to sort
            
        Returns:
            Sorted list of TradeAction objects
        """
        try:
            # Define priority levels for each action type
            priority_map = {
                ExpertActionType.BUY: 1,
                ExpertActionType.SELL: 1,
                ExpertActionType.BUY_CALL: 1,
                ExpertActionType.OPEN_BULL_CALL_SPREAD: 1,
                ExpertActionType.SELL_COVERED_CALL: 1,
                ExpertActionType.BUY_PUT: 1,
                ExpertActionType.OPEN_BEAR_PUT_SPREAD: 1,
                ExpertActionType.BUY_PROTECTIVE_PUT: 1,
                ExpertActionType.SELL_CASH_SECURED_PUT: 1,
                ExpertActionType.OPEN_BEAR_CALL_SPREAD: 1,
                ExpertActionType.OPEN_BULL_PUT_SPREAD: 1,
                ExpertActionType.OPEN_STRADDLE: 1,
                ExpertActionType.OPEN_STRANGLE: 1,
                ExpertActionType.OPEN_PMCC: 1,
                ExpertActionType.CLOSE: 2,
                ExpertActionType.CLOSE_OPTION: 2,
                # The overlay roll runs WITH the closes, not with the entries: it acts on a
                # position that is already open. Ahead of them in the list only by the rules'
                # own order, which is where first-match priority is decided.
                ExpertActionType.ROLL_PMCC_SHORT: 2,
                # The CSP rolls likewise: same priority as the closes, so the RULES' order
                # decides, and the roll rules are authored first.
                ExpertActionType.ROLL_SHORT_PUT_OUT: 2,
                ExpertActionType.ROLL_SHORT_PUT_UP: 2,
                ExpertActionType.ADJUST_TAKE_PROFIT: 3,
                ExpertActionType.ADJUST_STOP_LOSS: 3,
            }
            
            def get_priority(action: TradeAction) -> int:
                """Get priority value for an action (lower = higher priority)"""
                action_type = self._get_action_type_from_action(action)
                return priority_map.get(action_type, 99)  # Unknown actions go last
            
            # Sort by priority (stable sort preserves original order for equal priorities)
            sorted_actions = sorted(actions, key=get_priority)
            
            # Log the sorted order for debugging
            if sorted_actions:
                logger.info(f"Sorted {len(sorted_actions)} actions by priority:")
                for i, action in enumerate(sorted_actions):
                    action_type = self._get_action_type_from_action(action)
                    priority = get_priority(action)
                    logger.debug(f"  {i+1}. Priority {priority}: {action_type.value if action_type else 'Unknown'} - {action.get_description()}")
            
            return sorted_actions
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error sorting actions by priority: {e}", exc_info=True)
            return actions  # Return unsorted list if sorting fails
    
    def get_ruleset_description(self, ruleset_id: int) -> Optional[str]:
        """
        Get a human-readable description of what a ruleset does.
        
        Args:
            ruleset_id: ID of the ruleset
            
        Returns:
            Description string or None if ruleset not found
        """
        try:
            ruleset = get_instance(Ruleset, ruleset_id)
            if not ruleset:
                return None
            
            description_parts = [f"Ruleset: {ruleset.name}"]
            
            if ruleset.description:
                description_parts.append(f"Description: {ruleset.description}")
            
            # Get event actions and their descriptions (custom order)
            with get_db() as session:
                from ba2_common.core.models import RulesetEventActionLink
                statement = (
                    select(EventAction)
                    .join(RulesetEventActionLink, EventAction.id == RulesetEventActionLink.eventaction_id)
                    .where(RulesetEventActionLink.ruleset_id == ruleset_id)
                    .order_by(RulesetEventActionLink.order_index)
                )
                event_actions = session.exec(statement).all()
            
            if event_actions:
                description_parts.append("Rules:")
                for i, event_action in enumerate(event_actions, 1):
                    description_parts.append(f"  {i}. {event_action.name}")
                    
                    # Describe triggers
                    if event_action.triggers:
                        description_parts.append("     Conditions:")
                        for trigger_key, trigger_config in event_action.triggers.items():
                            event_type_str = trigger_config.get('event_type') or trigger_config.get('type', 'Unknown')
                            operator_str = trigger_config.get('operator', '')
                            value = trigger_config.get('value', '')
                            condition_desc = f"{event_type_str}"
                            if operator_str and value is not None:
                                condition_desc += f" {operator_str} {value}"
                            description_parts.append(f"       - {condition_desc}")
                    
                    # Describe actions
                    if event_action.actions:
                        description_parts.append("     Actions:")
                        for action_key, action_config in event_action.actions.items():
                            action_type_str = action_config.get('action_type') or action_config.get('type', 'Unknown')
                            description_parts.append(f"       - {action_type_str}")
            
            return "\n".join(description_parts)
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error getting ruleset description for {ruleset_id}: {e}", exc_info=True)
            return f"Error getting description: {str(e)}"
    
    def get_evaluation_details(self) -> Dict[str, Any]:
        """
        Get detailed information about the last evaluation run.
        
        Returns:
            Dictionary containing:
            - condition_evaluations: List of individual condition results
            - rule_evaluations: List of rule-level results
            - summary: High-level summary of the evaluation
        """
        try:
            total_conditions = len(self.condition_evaluations)
            passed_conditions = sum(1 for cond in self.condition_evaluations if cond.get("condition_result", False))
            failed_conditions = total_conditions - passed_conditions
            
            total_rules = len(self.rule_evaluations)
            executed_rules = sum(1 for rule in self.rule_evaluations if rule.get("executed", False))
            
            summary = {
                "total_conditions": total_conditions,
                "passed_conditions": passed_conditions,
                "failed_conditions": failed_conditions,
                "total_rules": total_rules,
                "executed_rules": executed_rules,
                "rules_with_all_conditions_met": sum(1 for rule in self.rule_evaluations if rule.get("all_conditions_met", False))
            }
            
            return {
                "condition_evaluations": self.condition_evaluations.copy(),
                "rule_evaluations": self.rule_evaluations.copy(),
                "summary": summary
            }
            
        except Exception as e:
            absorb_if_benign(e)
            logger.error(f"Error getting evaluation details: {e}", exc_info=True)
            return {
                "condition_evaluations": [],
                "rule_evaluations": [],
                "summary": {"error": str(e)}
            }
