"""Shared condition-tree / exit-rule -> EventAction(triggers, actions) conversion.

SINGLE source of truth for both the live trade platform and the backtest test platform.
Reconciles the API/UI field names (action/comparison/action_value) with the canonical
EventAction shape the TradeActionEvaluator parses (event_type/operator/value, action_type).
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from ba2_common.logger import logger
from ba2_common.core.types import (
    ExpertActionType,
    ExpertEventType,
    ReferenceValue,
    get_option_entry_action_values,
    is_option_action,
)
from ba2_common.core.market_conditions import BENCHMARK_FIELDS, PROFILES
from ba2_common.core.entry_tag import (
    ORDER_ENTRY_TAG_KEY,
    coerce_entry_tag,
    validate_entry_tag_comparison,
)

# Strategy condition-tree field -> ExpertEventType for value (N_*) gates. These are the
# numeric fields an entry/exit condition tree tunes on; an unknown field is skipped (it
# never silently breaks the ruleset). COPIED VERBATIM from the test platform's
# default_rulesets._FIELD_EVENT.
FIELD_EVENT: Dict[str, ExpertEventType] = {
    "confidence": ExpertEventType.N_CONFIDENCE,
    "expected_profit": ExpertEventType.N_EXPECTED_PROFIT_TARGET_PERCENT,
    "expected_profit_percent": ExpertEventType.N_EXPECTED_PROFIT_TARGET_PERCENT,
    "expected_profit_target_percent": ExpertEventType.N_EXPECTED_PROFIT_TARGET_PERCENT,
    # Cooldown gates (avoid re-buying the same symbol right after exiting it). Pair with ">"
    # so the entry only fires once N days have passed since the last (qualifying) close.
    "days_since_last_close": ExpertEventType.N_DAYS_SINCE_LAST_CLOSE,
    "days_since_last_profitable_close": ExpertEventType.N_DAYS_SINCE_LAST_PROFITABLE_CLOSE,
    "days_since_last_losing_close": ExpertEventType.N_DAYS_SINCE_LAST_LOSING_CLOSE,
    # Exit (open_positions) numeric conditions.
    "profit_loss_percent": ExpertEventType.N_PROFIT_LOSS_PERCENT,
    "profit_loss_amount": ExpertEventType.N_PROFIT_LOSS_AMOUNT,
    # Loss as a % of the persisted max_loss_per_contract (defined-risk stop, design
    # 2026-08-29 S6/S8.2). UNEVALUABLE -- fires in neither direction -- when the submit
    # path stamped no measured max loss on the parent order.
    "loss_pct_of_max_loss": ExpertEventType.N_LOSS_PCT_OF_MAX_LOSS,
    # Take-profit for a LONG (debit) option structure, scaled to what it cost: current
    # value / entry premium. UNEVALUABLE for a credit (SELL) entry -- see the condition
    # class docstring. A PROFIT-side gate, never a stop.
    "profit_multiple_of_premium": ExpertEventType.N_PROFIT_MULTIPLE_OF_PREMIUM,
    "days_opened": ExpertEventType.N_DAYS_OPENED,
    # Remaining option life (expiry - the evaluation date), the complement of days_opened.
    # MUST be listed here or the leaf is silently dropped by triggers_from_condition_tree
    # ("an unknown field is skipped") and the engine never sees the gate at all.
    "days_to_expiry": ExpertEventType.N_DAYS_TO_EXPIRY,
    # THE THREE PER-LEG READERS (plan Task 6). Same "list it here or the leaf is silently
    # dropped" rule as days_to_expiry above -- and on these it is sharper still, because two
    # of them drive a ROLL rather than a close: a dropped leaf leaves a PMCC's overlay to
    # expire unrolled while every log claims the rule is configured.
    "short_leg_days_to_expiry": ExpertEventType.N_SHORT_LEG_DAYS_TO_EXPIRY,
    "covered_call_days_to_expiry": ExpertEventType.N_COVERED_CALL_DAYS_TO_EXPIRY,
    "credit_decayed_pct": ExpertEventType.N_CREDIT_DECAYED_PCT,
    "long_leg_delta": ExpertEventType.N_LONG_LEG_DELTA,
    "percent_to_current_target": ExpertEventType.N_PERCENT_TO_CURRENT_TARGET,
    "new_target_percent": ExpertEventType.N_NEW_TARGET_PERCENT,
    # --- registered-but-unmapped numeric conditions -----------------------------------
    # Every one of these has a working condition class in TradeConditions.CONDITION_MAP and
    # was reachable from the UI / strategy builder, but was absent HERE — so the leaf was
    # dropped by triggers_from_condition_tree and the engine never evaluated the gate while
    # the GA kept tuning its :value/:enabled genes. On the built OS1 option group that was
    # 40 of 77 genes (the four price_vs_target_* gates on all five members).
    # The invariant is now enforced by
    # packages/common/tests/test_condition_registry_coverage.py.
    "percent_to_new_target": ExpertEventType.N_PERCENT_TO_NEW_TARGET,
    "percent_open_to_new_target": ExpertEventType.N_PERCENT_OPEN_TO_NEW_TARGET,
    # Price vs. the FMPRating analyst target range — the option grid's dip/extension gates.
    "price_vs_target_low_percent": ExpertEventType.N_PRICE_VS_TARGET_LOW_PERCENT,
    "price_vs_target_high_percent": ExpertEventType.N_PRICE_VS_TARGET_HIGH_PERCENT,
    "price_vs_target_consensus_percent": ExpertEventType.N_PRICE_VS_TARGET_CONSENSUS_PERCENT,
    "instrument_account_share": ExpertEventType.N_INSTRUMENT_ACCOUNT_SHARE,
    "percent_below_recent_high": ExpertEventType.N_PERCENT_BELOW_RECENT_HIGH,
    "percent_above_recent_low": ExpertEventType.N_PERCENT_ABOVE_RECENT_LOW,
    # Pullback entry gates (goal2027 part 3). Listed here or the leaf is silently dropped.
    "pullback_rsi_2": ExpertEventType.N_PULLBACK_RSI_2,
    "pullback_rsi_3": ExpertEventType.N_PULLBACK_RSI_3,
    "pullback_rsi_4": ExpertEventType.N_PULLBACK_RSI_4,
    "pullback_rsi_5": ExpertEventType.N_PULLBACK_RSI_5,
    "price_vs_sma200_percent": ExpertEventType.N_PRICE_VS_SMA200_PERCENT,
    "iv_rank": ExpertEventType.N_IV_RANK,
    # Volume / volatility entry gates. Both are UNEVALUABLE (never a plausible-looking
    # default) when the underlying measurement is missing -- see their condition classes.
    "relative_volume": ExpertEventType.N_RELATIVE_VOLUME,
    "iv_to_realized_vol": ExpertEventType.N_IV_TO_REALIZED_VOL,
    "days_to_earnings": ExpertEventType.N_DAYS_TO_EARNINGS,
    # The O_ERN TIMING SPLIT (design 2026-08-31 leaps-grid S9). Entry: days-to-earnings as
    # the ranking expert STAMPED it on the recommendation -- not a second calendar fetch.
    # Exit: calendar days since the event date the entry order carried forward. Both are
    # UNEVALUABLE (fire in NEITHER direction) without their stamp, which is every
    # recommendation and every position that did not come from an earnings-event expert.
    "rec_days_to_earnings": ExpertEventType.N_REC_DAYS_TO_EARNINGS,
    "days_after_event": ExpertEventType.N_DAYS_AFTER_EVENT,
    # The style-group MEMBER TAG (plan 2026-09-25 option-stage2-build, Task 2): which member of
    # a composed option expert opened the position, read back off its entry order row. ANDed
    # into each member's exits; UNEVALUABLE (never fires) on an untagged position.
    "entry_tag": ExpertEventType.N_ENTRY_TAG,
    # A style member's share of the sleeve (plan 2026-11-06); ANDed last into its entry rule.
    "structure_share": ExpertEventType.N_STRUCTURE_SHARE,
    # THE DIRECTION CALL AS A NUMBER (SELL -2 .. BUY +2, HOLD 0). MANDATORY here and not
    # merely tidy: the option grid's entry gate is this leaf, and an unmapped field is
    # DROPPED by triggers_from_condition_tree with nothing but a WARNING -- every option
    # strategy would then enter in BOTH directions while the GA kept tuning its mode gene.
    "rec_direction": ExpertEventType.N_REC_DIRECTION,
}


def register_market_condition_field_events() -> List[str]:
    """Market-condition entry gates (design 2026-09-15): ``FIELD_EVENT[field] =
    ExpertEventType(field)`` for every field of every registered profile -- GENERATED from the
    registry, not listed above. Idempotent; runs at import and is re-callable after
    ``market_conditions.register_profile``. A field without an enum member is skipped with a
    WARNING and returned. Guarded by tests/test_condition_registry_coverage.py (every
    CONDITION_MAP entry needs a mapping here) and tests/test_market_condition_conditions.py
    (every registered field has an ExpertEventType member). Raises if a field is already mapped
    to a DIFFERENT event type."""
    skipped: List[str] = []
    for prof in PROFILES.values():
        for spec in prof.fields:
            try:
                event = ExpertEventType(spec.name)
            except ValueError:
                logger.warning("Market-condition field %r has no ExpertEventType member; a rule "
                               "leaf naming it is not mapped", spec.name)
                skipped.append(spec.name)
                continue
            existing = FIELD_EVENT.get(spec.name)
            if existing is not None and existing is not event:
                raise ValueError(f"FIELD_EVENT[{spec.name!r}] is already {existing.name}; "
                                 f"refusing to replace it with {event.name}")
            FIELD_EVENT[spec.name] = event
    return skipped


register_market_condition_field_events()


def register_benchmark_field_events() -> None:
    """``FIELD_EVENT`` for the SPY benchmark regime fields (``market_conditions.BENCHMARK_FIELDS``,
    which are not in ``PROFILES``). Without it ``triggers_from_condition_tree`` silently DROPS a
    gate leaf."""
    for name in BENCHMARK_FIELDS:
        FIELD_EVENT[name] = ExpertEventType(name)


register_benchmark_field_events()

# Flag (boolean) condition fields -> ExpertEventType (no operator/value). Used by exit
# (open_positions) rules whose triggers include sentiment / term / risk / rating-change /
# position flags — exactly the live open_positions trigger vocabulary. COPIED VERBATIM from
# the test platform's default_rulesets._FLAG_FIELD_EVENT.
FLAG_FIELD_EVENT: Dict[str, ExpertEventType] = {
    "bullish": ExpertEventType.F_BULLISH,
    "bearish": ExpertEventType.F_BEARISH,
    "has_position": ExpertEventType.F_HAS_POSITION,
    "has_no_position": ExpertEventType.F_HAS_NO_POSITION,
    "has_buy_position": ExpertEventType.F_HAS_BUY_POSITION,
    "has_sell_position": ExpertEventType.F_HAS_SELL_POSITION,
    # Option-overlay position flags (added for the O_CC/O_PP overlay guards, bug B2): the
    # conditions themselves are registered in TradeConditions.create_condition and documented
    # in rules_documentation.py ("require NOT has_covered_call before sell_covered_call" —
    # expressed as a stop_processing guard rule, the codebase's negation idiom). Without these
    # mappings a condition-tree leaf naming one of these fields was silently SKIPPED here.
    "has_option_position": ExpertEventType.F_HAS_OPTION_POSITION,
    "has_covered_call": ExpertEventType.F_HAS_COVERED_CALL,
    "has_protective_put": ExpertEventType.F_HAS_PROTECTIVE_PUT,
    # The wheel's entry guard: stock the expert was ASSIGNED, as opposed to any stock it
    # holds (has_buy_position), which would let the overlay cover ordinary long equity.
    "has_assigned_shares": ExpertEventType.F_HAS_ASSIGNED_SHARES,
    "short_term": ExpertEventType.F_SHORT_TERM,
    "medium_term": ExpertEventType.F_MEDIUM_TERM,
    "long_term": ExpertEventType.F_LONG_TERM,
    "highrisk": ExpertEventType.F_HIGHRISK,
    "mediumrisk": ExpertEventType.F_MEDIUMRISK,
    "lowrisk": ExpertEventType.F_LOWRISK,
    "new_target_higher": ExpertEventType.F_NEW_TARGET_HIGHER,
    "new_target_lower": ExpertEventType.F_NEW_TARGET_LOWER,
    "current_rating_positive": ExpertEventType.F_CURRENT_RATING_POSITIVE,
    "current_rating_negative": ExpertEventType.F_CURRENT_RATING_NEGATIVE,
    # --- registered-but-unmapped flag conditions --------------------------------------
    # Same silent-drop hole as the numeric block above. The 5-grade rating buckets and the
    # ordinal upgrade/downgrade events have condition classes; the six 3-bucket rating
    # TRANSITION events are served by RatingChangeCondition (TradeConditions.
    # RATING_CHANGE_CONDITIONS). All were droppable leaves until now.
    "current_rating_overweight": ExpertEventType.F_CURRENT_RATING_OVERWEIGHT,
    "current_rating_neutral": ExpertEventType.F_CURRENT_RATING_NEUTRAL,
    "current_rating_underweight": ExpertEventType.F_CURRENT_RATING_UNDERWEIGHT,
    "rating_upgraded": ExpertEventType.F_RATING_UPGRADED,
    "rating_downgraded": ExpertEventType.F_RATING_DOWNGRADED,
    "rating_negative_to_neutral": ExpertEventType.F_RATING_NEGATIVE_TO_NEUTRAL,
    "rating_negative_to_positive": ExpertEventType.F_RATING_NEGATIVE_TO_POSITIVE,
    "rating_neutral_to_negative": ExpertEventType.F_RATING_NEUTRAL_TO_NEGATIVE,
    "rating_neutral_to_positive": ExpertEventType.F_RATING_NEUTRAL_TO_POSITIVE,
    "rating_positive_to_negative": ExpertEventType.F_RATING_POSITIVE_TO_NEGATIVE,
    "rating_positive_to_neutral": ExpertEventType.F_RATING_POSITIVE_TO_NEUTRAL,
    # Account-wide position flags (any expert holds it), as opposed to the expert-scoped
    # has_position / has_no_position above.
    "has_position_account": ExpertEventType.F_HAS_POSITION_ACCOUNT,
    "has_no_position_account": ExpertEventType.F_HAS_NO_POSITION_ACCOUNT,
}

#: The comparison that negates a flag leaf ("is false"). Anything else on a flag means "is true".
IS_FALSE = "is_false"

#: Flags with an EXACT opposite: the two are never both true, and never both false on a KNOWN input.
#: The only flags ``is_false`` can be said on. A live trigger cannot be negated in general: a flag
#: condition is also False when its input is unknown (a failed read, no recommendation), so "not X"
#: would act on missing data, while each of these handles unknown itself. ``bullish`` / ``bearish``
#: is NOT such a pair (HOLD is neither), nor are the buy/sell position flags (flat is neither).
FLAG_OPPOSITE: Dict[ExpertEventType, ExpertEventType] = {
    a: b for x, y in (
        (ExpertEventType.F_HAS_POSITION, ExpertEventType.F_HAS_NO_POSITION),
        (ExpertEventType.F_HAS_POSITION_ACCOUNT, ExpertEventType.F_HAS_NO_POSITION_ACCOUNT),
    ) for a, b in ((x, y), (y, x))
}


class NegatedFlagError(ValueError):
    """A flag said to be ``is_false`` that has no exact opposite, so no live trigger means it."""


def flag_is_negated(node: dict, where: str) -> bool:
    """Does this flag leaf (or live trigger) say ``is_false``, in any of the three spellings? Two
    spellings that disagree are refused: one of them would silently win."""
    said = {str(node[k]).strip().lower() == IS_FALSE for k in ("comparison", "op", "operator")
            if node.get(k) not in (None, "")}
    if len(said) > 1:
        raise NegatedFlagError(
            f"{where}: comparison={node.get('comparison')!r}, op={node.get('op')!r} and "
            f"operator={node.get('operator')!r} disagree on whether the flag is negated")
    return True in said


def negated_flag_event(event_type: ExpertEventType, where: str) -> ExpertEventType:
    """The flag that means "``event_type`` is false", or :class:`NegatedFlagError`. The one place
    ``is_false`` gets its meaning: the backtest seeder, the live export, the live importers and the
    live evaluator all come here, so they cannot disagree."""
    if event_type not in FLAG_OPPOSITE:
        raise NegatedFlagError(
            f"{where}: {event_type.value!r} {IS_FALSE} cannot be written as a live trigger: a flag "
            f"is also false when its input is unknown, so its negation would act on missing data. "
            f"Only {sorted(e.value for e in FLAG_OPPOSITE)} can be negated. Use the flag that states "
            f"what you want (e.g. bearish), or a stop_processing guard rule before this one.")
    return FLAG_OPPOSITE[event_type]


# action_type string -> (ExpertActionType, needs_reference_value). The adjust actions read
# reference_value (order_open_price/current_price/expert_target_price) + value (the % offset);
# close/sell take no params. Mirrors TradeActionEvaluator's action_config parsing. The base
# four entries are COPIED VERBATIM from the test platform's default_rulesets._EXIT_ACTION; the
# adjust_tp/adjust_sl aliases are ADDED so the API/UI shorthand resolves to the same actions.
EXIT_ACTION: Dict[str, Tuple[ExpertActionType, bool]] = {
    "close": (ExpertActionType.CLOSE, False),
    "sell": (ExpertActionType.SELL, False),
    "adjust_take_profit": (ExpertActionType.ADJUST_TAKE_PROFIT, True),
    "adjust_stop_loss": (ExpertActionType.ADJUST_STOP_LOSS, True),
    "adjust_tp": (ExpertActionType.ADJUST_TAKE_PROFIT, True),   # API/UI alias
    "adjust_sl": (ExpertActionType.ADJUST_STOP_LOSS, True),     # API/UI alias
}


# Builder word-form comparison -> engine symbol. The shared engine (TradeConditions.CompareCondition)
# accepts ONLY symbols and ValueErrors on 'gte'/'lte' — so normalise here, the single point where a
# leaf's operator becomes the trigger operator. This protects pre-existing strategies/rulesets that
# stored the builder word-form, and is once-per-leaf at seed time (zero per-bar cost).
_WORD_TO_SYMBOL = {
    "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "==", "neq": "!=", "ne": "!=",
}


def _operator_of(leaf: dict) -> str:
    # Reconcile API 'comparison' with seeding 'op'/'operator', then map any word-form to the
    # engine symbol so '>=' and 'gte' both resolve to '>='.
    raw = leaf.get("operator") or leaf.get("op") or leaf.get("comparison") or ">"
    return _WORD_TO_SYMBOL.get(str(raw).strip().lower(), raw)


def action_type_of(action_config: Any) -> Optional[str]:
    """The action-type string of ONE entry in an ``EventAction.actions`` dict.

    TWO SPELLINGS reach the database and both are live. ``action_type`` is what every
    builder in this module writes and what ``TradeActionEvaluator`` resolves against
    ``ExpertActionType``; ``type`` is the older API/UI spelling still present in seeded and
    hand-edited rulesets. Reading only one of them silently mis-reads half the rows -- a rule
    that IS a ``roll_pmcc_short`` would read as carrying no action at all -- so the pair is
    read HERE, once, in the order every consumer already used.

    Falsy-first ``or`` semantics are preserved deliberately: an entry that carries
    ``action_type: ""`` falls through to ``type``, exactly as the inline reads did. Anything
    that is not a mapping, and a mapping with neither key, answers ``None`` -- "this entry
    declares no action" -- rather than raising, because a caller asking *which* action a rule
    carries is asking a question a malformed row is allowed to answer with "none".
    """
    if not isinstance(action_config, dict):
        return None
    return action_config.get("action_type") or action_config.get("type") or None


def rule_carries_action(actions: Any, action_type: str) -> bool:
    """Does ONE ``EventAction.actions`` dict carry an action of ``action_type``?

    The dict is keyed by an arbitrary slot name ("act", "act2", ...), so the answer is over
    its VALUES. Used by the live lifecycle pass to ask whether a sleeve's OPEN_POSITIONS
    ruleset actually contains the action that owns a maintenance decision -- the difference
    between "the rule will do it" and "nothing will do it".
    """
    if not isinstance(actions, dict):
        return False
    return any(action_type_of(entry) == action_type for entry in actions.values())


def tree_leaves(node: Any) -> Iterable[dict]:
    """Yield leaf condition dicts (those with a 'field') from an AND/OR condition tree, in tree
    order. The order is the POSITION every trigger key ``cond_<i>`` refers to. It says nothing
    about the groups: use :func:`condition_tree_branches` for the tree's boolean structure."""
    if not isinstance(node, dict):
        return
    kids = node.get("conditions")
    if kids:
        for child in kids:
            yield from tree_leaves(child)
    elif node.get("field"):
        yield node


# ---------------------------------------------------------------------------------------------
# Boolean structure: a condition TREE -> AND-only branches (disjunctive normal form)
# ---------------------------------------------------------------------------------------------
# A live ``EventAction`` has no groups: ``TradeActionEvaluator`` ANDs its triggers. So a tree with
# a real OR is written as SEVERAL live rules, one per AND-branch of its disjunctive normal form,
# carrying the same actions at consecutive ``order_index`` (rules_convert / the backtest seeder).
# Before this, every leaf was flattened into ONE AND and an exit ``OR[profit > 10, days > 5]`` ran
# as ``profit > 10 AND days > 5`` in the backtest and live alike.

#: The most AND-branches one rule may expand to. A wider tree is refused rather than silently
#: becoming dozens of live rules nobody reviewed (2 ** 3 = 8: three independent two-way ORs).
MAX_DNF_BRANCHES = 8

_AND, _OR = "AND", "OR"


class ConditionTreeExportError(ValueError):
    """A condition tree that cannot be written as AND-only rules without changing what it means."""


class UnsupportedConditionGroupError(ConditionTreeExportError):
    """A group whose boolean is not AND or OR (NOT, XOR, ...), or whose ``operator`` and ``type``
    disagree. A live rule cannot negate a trigger, and coercing the group to AND (what
    ``rule_models.ConditionGroup`` used to do) inverts it."""


class ConditionTreeTooWideError(ConditionTreeExportError):
    """A tree whose disjunctive normal form has more than :data:`MAX_DNF_BRANCHES` branches."""


def condition_group_operator(node: dict, where: str = "condition tree") -> str:
    """The boolean of ONE group (``operator`` or ``type``, absent = AND), upper-cased.

    REFUSED (:class:`UnsupportedConditionGroupError`): anything but AND/OR, and a group whose
    ``operator`` and ``type`` both name a boolean and disagree (the canonical form writes both,
    the same; a payload carrying two different ones says two things)."""
    spelled = [str(node[k]).strip().upper() for k in ("operator", "type")
               if node.get(k) not in (None, "")]
    if len(set(spelled)) > 1:
        raise UnsupportedConditionGroupError(
            f"{where}: group {node.get('id') or '<no id>'!r} has operator {node.get('operator')!r} "
            f"and type {node.get('type')!r}, which disagree. Write one boolean.")
    op = spelled[0] if spelled else _AND
    if op not in (_AND, _OR):
        raise UnsupportedConditionGroupError(
            f"{where}: group {node.get('id') or '<no id>'!r} is a {op!r} group. A live rule ANDs "
            f"its triggers and cannot negate one, so only AND and OR groups convert (a NOT group "
            f"would be read as AND, firing exactly when it should not). Rewrite the condition "
            f"without it, e.g. with the opposite flag or the opposite comparison.")
    return op


def condition_tree_branches(tree: Any, where: str = "condition tree") -> List[List[int]]:
    """The tree's disjunctive normal form, as leaf POSITIONS (indices into ``tree_leaves(tree)``).

    Each inner list is one AND-branch, positions ascending; the tree is true exactly when one of
    the branches is (all its leaves true). ``[]`` for a tree with no leaf at all.

    Groups are read the way :func:`tree_leaves` walks them (a dict with non-empty
    ``conditions``). A group with no leaf under it is NEUTRAL -- it contributes no condition to an
    AND and no branch to an OR -- exactly as the flattening walk treats it, so a tree in which no
    OR has two non-empty children has ONE branch holding every leaf in order: the flattened
    conjunction, byte for byte.

    REFUSED: a non-AND/OR group (:class:`UnsupportedConditionGroupError`) and more than
    :data:`MAX_DNF_BRANCHES` branches (:class:`ConditionTreeTooWideError`).
    """
    counter = [0]

    def too_wide(n: int) -> None:
        if n > MAX_DNF_BRANCHES:
            raise ConditionTreeTooWideError(
                f"{where}: the condition tree expands to {n} AND-branches (more than "
                f"{MAX_DNF_BRANCHES}); each branch becomes its own live rule. Simplify the tree "
                f"or split it into separate rules by hand.")

    def walk(node: Any) -> Optional[List[Tuple[int, ...]]]:
        if not isinstance(node, dict):
            return None
        kids = node.get("conditions")
        if kids:
            op = condition_group_operator(node, where)
            parts = [p for p in (walk(child) for child in kids) if p is not None]
            if not parts:
                return None
            if op == _OR:
                out = [b for p in parts for b in p]
                too_wide(len(out))
                return out
            acc: List[Tuple[int, ...]] = [()]
            for p in parts:
                too_wide(len(acc) * len(p))
                acc = [a + b for a in acc for b in p]
            return acc
        if node.get("field"):
            i = counter[0]
            counter[0] += 1
            return [(i,)]
        return None

    branches = walk(tree)
    return [sorted(b) for b in branches] if branches else []


def assert_market_fields_mappable(tree: Any, where: str) -> None:
    """Refuse a MARKET-CONDITION leaf this server cannot map to an event type.

    ``triggers_from_condition_tree`` DROPS an unknown field (with a warning) so a partially-edited
    tree still seeds a working rule. That is the right default for a hand-edited condition and
    exactly the wrong one for a deploy: importing a gated ruleset onto a server whose
    ``FIELD_EVENT`` predates these fields would drop every gate and run the strategy UNGATED --
    not a degraded version of it, a different strategy with the same name and the same label.

    So for the names in ``STRICT_FIELD_NAMES`` (permanent, registry-independent -- see
    ``market_condition_rules``) the drop becomes a refusal. Callers on the DEPLOY path
    (``rules_convert.trade_rules_to_live_export``) invoke it; the editing paths keep the warning.
    """
    from ba2_common.core.market_condition_rules import iter_market_condition_leaves

    unmapped = [f"{label} ({leaf.get('field')})"
                for label, leaf in iter_market_condition_leaves(tree, where)
                if leaf.get("field") not in FIELD_EVENT and leaf.get("field") not in FLAG_FIELD_EVENT]
    if unmapped:
        raise ValueError(
            f"{where}: market-condition leaf/leaves {unmapped!r} name a field this server has no "
            f"event type for. It is NEWER than this installation's condition vocabulary: importing "
            f"would drop the gate and trade the strategy ungated. Update the target platform "
            f"(ba2_common market_conditions + TradeConditions registration) before deploying this "
            f"ruleset.")


def _leaf_label(leaf: dict, i: int) -> str:
    """Stable label of a condition leaf: its ``id``, else ``<field>@<position>``."""
    return str(leaf.get("id") or f"{leaf.get('field')}@{i}")


def _triggers_and_leaf_ids(tree: Any, warn: bool = True):
    """The ONE walk behind :func:`triggers_from_condition_tree` and :func:`trigger_leaf_ids`:
    ``(triggers, {trigger_key: leaf label})``. Keys are positional ``cond_{i}`` and a dropped
    leaf leaves a gap, so the label map must come from this same walk."""
    triggers: Dict[str, dict] = {}
    leaf_ids: Dict[str, str] = {}
    for i, leaf in enumerate(tree_leaves(tree)):
        field = str(leaf.get("field"))
        flag_et = FLAG_FIELD_EVENT.get(field)
        if flag_et is not None:
            where = f"condition leaf {leaf.get('id') or i!r}"
            if flag_is_negated(leaf, where):
                flag_et = negated_flag_event(flag_et, where)
            triggers[f"cond_{i}"] = {"event_type": flag_et.value}
            leaf_ids[f"cond_{i}"] = _leaf_label(leaf, i)
            continue
        num_et = FIELD_EVENT.get(field)
        if num_et is None:
            if warn:
                logger.warning(
                    f"Condition leaf {leaf.get('id') or i!r} names field {field!r}, which has no "
                    f"rule_builders FIELD_EVENT/FLAG_FIELD_EVENT mapping — the gate is DROPPED "
                    f"and the rule will run without it")
            continue
        if field == ORDER_ENTRY_TAG_KEY:
            raw_op = leaf.get("operator") or leaf.get("op") or leaf.get("comparison")
            # No operator is REFUSED, not defaulted: _operator_of's ">" fallback would turn an
            # authoring slip into an ordering comparison on a label.
            validate_entry_tag_comparison(
                _operator_of(leaf) if raw_op else None, leaf.get("value"),
                where=f"condition leaf {leaf.get('id') or i!r}")
        if leaf.get("value") is None:
            if warn:
                logger.warning(
                    f"Numeric condition leaf {leaf.get('id') or i!r} ({field!r}) has no value — "
                    f"the gate is DROPPED and the rule will run without it")
            continue
        triggers[f"cond_{i}"] = {
            "event_type": num_et.value,
            "operator": _operator_of(leaf),
            "value": leaf.get("value"),
        }
        leaf_ids[f"cond_{i}"] = _leaf_label(leaf, i)
    return triggers, leaf_ids




def triggers_from_condition_tree(tree: Any) -> Dict[str, dict]:
    """Build an EventAction 'triggers' dict (ANDed) from a condition tree. Flag leaves ->
    value-less {event_type}; numeric leaves -> {event_type, operator, value}. Unknown fields
    are skipped (a partial/edited tree must never break the rule) but NOT silently: the skip
    is logged at WARNING with the field name.

    Muteness here is what let three separate batches of registered conditions go unmapped —
    the leaf vanishes, the rule seeds looking healthy, the strategy runs ungated and the GA
    keeps scoring genes the engine cannot see. Dropping a gate is never routine, so it gets a
    line in the log; the structural guarantee is
    packages/common/tests/test_condition_registry_coverage.py, which fails if any condition
    in ``TradeConditions.CONDITION_MAP`` lacks a mapping here.

    ONE FIELD IS NEVER DROPPED: ``entry_tag``, the style-group member tag. It is what scopes a
    member's exit to that member's positions, so a tag leaf with no value (or with an operator
    or value the engine would refuse) raises ``ValueError`` here instead -- on EVERY conversion
    path, since they all come through this function. A tree without a tag leaf (every rule that
    existed before the tag) converts exactly as before.

    A flag leaf saying ``is_false`` becomes its exact opposite flag (``has_position`` ->
    ``has_no_position``) or, where there is none, raises :class:`NegatedFlagError`.

    A tree with a REAL OR (an OR group with two or more non-empty children) has no single-AND
    form, so it is REFUSED here (:class:`ConditionTreeExportError`) instead of being flattened
    into an AND of every leaf; convert it with :func:`trigger_sets_from_condition_tree` /
    :func:`rule_trigger_sets_from_tree`, one rule per branch. A NOT group is refused too
    (:func:`condition_group_operator`).
    """
    branches = condition_tree_branches(tree)
    if len(branches) > 1:
        raise ConditionTreeExportError(
            f"the condition tree has {len(branches)} OR-branches, and one EventAction ANDs its "
            f"triggers: flattening it would require every branch at once. Convert it with "
            f"trigger_sets_from_condition_tree (one rule per branch).")
    return _triggers_and_leaf_ids(tree)[0]


def trigger_leaf_ids(tree: Any) -> Dict[str, str]:
    """``{trigger key: leaf id}`` for exactly the triggers :func:`triggers_from_condition_tree`
    returns for ``tree`` (same walk, same dropped leaves; read-only, used by backtest gate counters).
    Keys are positions in the WHOLE tree, so the map also labels every per-branch trigger dict of
    :func:`trigger_sets_from_condition_tree`."""
    return _triggers_and_leaf_ids(tree, warn=False)[1]


def _refuse_fail_open(where: str, leaves: List[dict], triggers: Dict[str, dict],
                      check_market: bool = True) -> None:
    """The two drops that turn ONE AND-rule fail-OPEN (see :func:`rule_trigger_sets_from_tree`):
    authored leaves but no authored trigger (ALWAYS TRUE), and a market leaf with no trigger."""
    # The style-group MEMBER TAG leaf (``entry_tag``, ANDed into every member exit) is not an
    # authored condition: it always converts, so counting it here would turn "every authored
    # leaf dropped" into ``{entry_tag == N}`` -- ALWAYS TRUE for that member's positions, while
    # the same rule built as a single structure is refused. So the check judges the AUTHORED
    # leaves and triggers only. A rule without a tag leaf (every rule that predates the tag)
    # compares exactly the lists it always compared.
    tag_event = ExpertEventType.N_ENTRY_TAG.value
    authored_leaves = [leaf for leaf in leaves if leaf.get("field") != ORDER_ENTRY_TAG_KEY]
    authored_triggers = [t for t in triggers.values() if t.get("event_type") != tag_event]
    if authored_leaves and not authored_triggers:
        raise ValueError(
            f"{where}: none of the rule's {len(authored_leaves)} condition leaf/leaves "
            f"{[leaf.get('id') or leaf.get('field') for leaf in authored_leaves]!r} produced a "
            f"trigger (unknown field or missing value). A rule with no trigger is ALWAYS TRUE: "
            f"it would fire on every position"
            + (" of its member (the entry_tag leaf alone scopes, it does not gate)"
               if len(authored_leaves) < len(leaves) else "")
            + ". Fix or remove the leaves.")
    if not check_market:
        return
    # (A member-tag leaf that cannot be honoured never reaches this point: the shared trigger
    # walk refuses it on every path.)
    from ba2_common.core.market_condition_rules import market_condition_fields

    fields = market_condition_fields()
    market_leaves = [leaf for leaf in leaves if leaf.get("field") in fields]
    market_triggers = [t for t in triggers.values() if t.get("event_type") in fields]
    if len(market_triggers) < len(market_leaves):
        raise ValueError(
            f"{where}: {len(market_leaves) - len(market_triggers)} of the rule's "
            f"{len(market_leaves)} market-condition leaf/leaves "
            f"{[leaf.get('id') or leaf.get('field') for leaf in market_leaves]!r} produced no "
            f"trigger. The rule would run without its market gate.")


def _branch_trigger_sets(tree: Any, where: str, strict: bool) -> List[Dict[str, dict]]:
    """The ONE expansion behind :func:`trigger_sets_from_condition_tree` (``strict`` False) and
    :func:`rule_trigger_sets_from_tree` (``strict`` True)."""
    if not tree:
        return [{}]
    branches = condition_tree_branches(tree, where)   # NOT / too wide refused before any warning
    try:
        triggers = _triggers_and_leaf_ids(tree)[0]
    except ValueError as e:
        # Name the RULE as well as the leaf (the shared walk only knows the leaf).
        raise ValueError(f"{where}: {e}") from e
    leaves = list(tree_leaves(tree))
    if len(branches) <= 1:
        # A plain conjunction: exactly the flattened dict, refused exactly as before.
        if strict:
            _refuse_fail_open(where, leaves, triggers)
        return [triggers]
    sets: List[Dict[str, dict]] = []
    for n, branch in enumerate(branches, start=1):
        # Keys stay the leaf's position in the WHOLE tree (``trigger_leaf_ids`` labels them).
        branch_triggers = {f"cond_{i}": triggers[f"cond_{i}"] for i in branch
                           if f"cond_{i}" in triggers}
        # A branch whose leaves ALL dropped would be an always-true live rule -- something the
        # flattened form could never produce -- so it is refused on the lenient path too.
        _refuse_fail_open(f"{where} (OR-branch {n} of {len(branches)})",
                          [leaves[i] for i in branch], branch_triggers, check_market=strict)
        sets.append(branch_triggers)
    return sets


def trigger_sets_from_condition_tree(tree: Any, where: str = "condition tree") -> List[Dict[str, dict]]:
    """One ANDed EventAction 'triggers' dict per AND-branch of ``tree`` (its disjunctive normal
    form, :func:`condition_tree_branches`), in branch order. Each becomes its own live rule with
    the same actions; together they fire exactly when the tree is true.

    A tree with no real OR returns ONE dict, identical to :func:`triggers_from_condition_tree`
    (same keys, same leniency about a dropped ordinary leaf). With several branches a branch whose
    every leaf dropped is REFUSED -- it would be always true. NOT groups and trees wider than
    :data:`MAX_DNF_BRANCHES` are refused. The LEGACY converters use this (the legacy exporter and
    the backtest's legacy seeders); TradeRule lists use :func:`rule_trigger_sets_from_tree`."""
    return _branch_trigger_sets(tree, where, strict=False)


def rule_trigger_sets_from_tree(tree: Any, where: str) -> List[Dict[str, dict]]:
    """:func:`trigger_sets_from_condition_tree` for ONE enabled TradeRule, refusing (per branch)
    the two drops that turn a rule fail-OPEN. Used where a TradeRule list becomes EventActions:
    the backtest seeder (``default_rulesets.seed_ruleset_from_rules``) and the live export
    (``rules_convert.trade_rules_to_live_export``), so both expand and refuse the same rules.

    * A branch has at least one leaf but ZERO triggers came out. Empty triggers are ALWAYS TRUE:
      an exit rule would close every position on every pass. No author means that. A style
      member's ``entry_tag`` leaf does not count on either side: it scopes, it does not gate, so
      a tagged rule whose AUTHORED leaves all dropped is refused like its single-structure twin.
    * A MARKET-CONDITION leaf was dropped (fewer market triggers than market leaves). The rule
      would run without its gate: a different strategy under the same name.

    A partial drop of ordinary (non-market) leaves is NOT refused. That is the long-standing
    behaviour of :func:`triggers_from_condition_tree` (logged at WARNING), and existing rulesets
    rely on it. A tree with no leaf at all (``None``, or an empty group) is not refused either:
    that rule was authored with no condition, or a decode removed every leaf, and this function
    cannot tell which.
    """
    return _branch_trigger_sets(tree, where, strict=True)


def rule_triggers_from_tree(tree: Any, where: str) -> Dict[str, dict]:
    """:func:`rule_trigger_sets_from_tree` for a rule that must stay ONE EventAction: refuses
    (:class:`ConditionTreeExportError`) a tree with more than one OR-branch."""
    sets = rule_trigger_sets_from_tree(tree, where)
    if len(sets) > 1:
        raise ConditionTreeExportError(
            f"{where}: the condition tree has {len(sets)} OR-branches and cannot be one "
            f"EventAction; convert it with rule_trigger_sets_from_tree (one rule per branch).")
    return sets[0]


# Strategy rule option_* field -> the action-config key the ``TradeActionEvaluator`` reads
# when constructing an option ``TradeAction`` (see TradeActionEvaluator._create_trade_action:
# it forwards strike_method/strike_param/dte_min/dte_max/sizing/min_open_interest/max_spread_pct
# from action_config to the _OptionEntryAction ctor). These keys are the EXACT shape the live
# UI persists into ``EventAction.actions[key]`` (settings.py option-action save path), so a
# strategy option exit rule seeds an action config identical to live. Liquidity fields accept
# both the strategy option_* name and the bare evaluator name as a source. Each value is only
# emitted when present so the option action's own defaults apply otherwise.
_OPTION_ACTION_PARAM_KEYS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("strike_method", ("option_strike_method",)),
    ("strike_param", ("option_strike_param",)),
    ("dte_min", ("option_dte_min",)),
    ("dte_max", ("option_dte_max",)),
    # THE SECOND EXPIRY WINDOW, read only by ``OpenPMCCAction`` (plan Task 6): the OVERLAY's
    # own DTE band, distinct from the LEAPS band above. Absent for every single-expiry
    # structure, which is what keeps them byte-identical -- only keys present in a config are
    # forwarded.
    ("short_dte_min", ("option_short_dte_min",)),
    ("short_dte_max", ("option_short_dte_max",)),
    ("sizing", ("option_sizing",)),
    ("min_open_interest", ("option_min_oi", "option_min_open_interest")),
    ("max_spread_pct", ("option_max_spread_pct", "option_max_spread")),
    ("min_volume", ("option_min_volume", "option_min_vol")),
    ("wing_width_pct", ("option_wing_width_pct", "option_wing_width")),
    # PREMIUM-RICHNESS floor: the minimum per-contract annualised return on collateral a
    # CREDIT structure must offer to be opened (a FRACTION, 0.15 == 15 %/yr). See
    # ``option_economics``. Absent means no floor -- today's behaviour, where a credit
    # structure is admitted on ``net_credit > 0`` alone -- so it must stay absent rather than
    # defaulting to 0.0, which would be a configured gate that refuses every unmeasurable ARC.
    ("min_arc", ("option_min_arc",)),
    # ENTRY-QUOTE CONCESSION (F3): the fraction of the contract's own MODELLED bid-ask spread
    # the entry gives up when it quotes (0 = the mid, which is where the historical option
    # store's degenerate bid==ask quote puts every entry today; 1 = the far touch the fill
    # engine already models). Absent or 0.0 is the pre-F3 quote EXACTLY. See
    # ``core.option_entry_quote``.
    ("entry_cross", ("option_entry_cross",)),
    # 1-CONTRACT SIZING FLOOR (plan 2026-09-24 Task 8): a size that rounds to 0 becomes 1
    # when one contract fits under the per-instrument cap -- see
    # ``_OptionEntryAction._size_by_cost``. Absent is OFF, and absent stays absent here, so
    # every rule written before the flag converts to the byte-identical action config.
    ("min_one_contract", ("option_min_one_contract",)),
    # SELECTION-POLICY WEIGHTS (design 2026-08-29 §7): which contract inside the rule's box
    # wins. GA genes, shared per debit/credit half by the launcher; absent means the default
    # policy, which is a proven no-op over the legacy selector. w_profit/w_rr are deliberately
    # unmapped -- no builder supplies the structure_fn they need, so mapping them would
    # forward a knob the pick cannot see (the silently-inert-gene defect).
    ("w_premium", ("option_w_premium",)),
    ("w_iv", ("option_w_iv",)),
    ("w_rvol", ("option_w_rvol",)),
    # STYLE-GROUP MEMBER TAG (plan 2026-09-25 option-stage2-build, Task 1): which member of a
    # composed option expert this entry belongs to, stamped on the parent order row and read
    # back by ``EntryTagCondition`` to scope that member's exits. Absent stays absent --
    # byte-identical for every existing rule. The bare ``entry_tag`` is ALSO accepted as a
    # source so a live ruleset round-trips (``_live_action_to_action_cfg`` keeps the live key
    # verbatim): a tag lost on re-export would leave that member's positions untagged, and
    # its tag-scoped exits could then never fire. Validated here too (``coerce_entry_tag``),
    # so a bad tag is refused where the rule is converted, not first at live evaluation.
    ("entry_tag", ("option_entry_tag", "entry_tag")),
)


#: The actions that WRITE a style-group member tag onto the order row they create: every
#: option ENTRY (``_OptionEntryAction._submit_option_order``) and the equity ``buy``
#: (``BuyAction``, the O_CC / O_PP stock entry -- plan 2026-09-25 option-stage2-build, E1).
_TAG_WRITING_ACTIONS = frozenset(get_option_entry_action_values()) | {ExpertActionType.BUY.value}


def checked_entry_tag(action: dict) -> Optional[int]:
    """The style-group member tag an action config carries (``option_entry_tag`` or the bare
    ``entry_tag``), validated, or None when it carries none.

    REFUSED (``ValueError`` naming ``entry_tag``): a tag that is not a positive integer, the two
    spellings disagreeing, and a tag on an action that never writes one (a close, a sell, an
    adjust, ``stop_processing``, ``close_option``, a roll): the member's exits would look for a
    label nothing stamps, and so silently never fire.
    """
    raw_tag = action.get("option_entry_tag")
    bare = action.get("entry_tag")
    if raw_tag is not None and bare is not None and coerce_entry_tag(raw_tag) != coerce_entry_tag(bare):
        raise ValueError(f"entry_tag: option_entry_tag={raw_tag!r} and entry_tag={bare!r} disagree")
    tag = coerce_entry_tag(raw_tag if raw_tag is not None else bare)
    if tag is None:
        return None
    at = str(action.get("action_type") or action.get("action") or "")
    if at not in _TAG_WRITING_ACTIONS:
        raise ValueError(
            f"entry_tag={tag} on a {at!r} action: only entry actions (option entries and "
            f"'buy') write the member tag onto their order, so on {at!r} it would be a label "
            f"nothing stamps")
    return tag


def _option_action_config(raw: str, rule: dict) -> dict:
    """Build the option action config for ``raw`` (an option ExpertActionType value), pulling
    the selection params from the rule's ``option_*`` fields into the evaluator's keys.

    ``close_option`` resolves its contract from the held position, so it carries no selection
    params (mirrors live, where CLOSE_OPTION takes none)."""
    cfg: dict = {"action_type": raw}
    if raw == ExpertActionType.CLOSE_OPTION.value:
        # ...with ONE exception: WHICH option. A close on an equity-entry overlay key cannot
        # resolve its contract from the evaluated position (that is the stock), so the rule
        # names the target and ``CloseOptionAction`` looks it up through the trade
        # repository. Forwarded only when present, so every pre-existing close_option rule
        # emits the identical config it always did.
        target = rule.get("close_target") or rule.get("option_close_target")
        if target:
            cfg["close_target"] = target
        return cfg
    for cfg_key, source_keys in _OPTION_ACTION_PARAM_KEYS:
        for src in source_keys:
            val = rule.get(src)
            if val is not None:
                if cfg_key == ORDER_ENTRY_TAG_KEY:
                    val = coerce_entry_tag(val)
                cfg[cfg_key] = val
                break
    return cfg


def action_from_rule(rule: dict, key: str = "act") -> Optional[Dict[str, dict]]:
    """Build an EventAction 'actions' dict for one exit/entry rule, or None if the action is
    unknown. Accepts API 'action' or seeding 'action_type'; value from 'value' or
    'action_value'.

    OPTION actions (buy_call/buy_put/sell_covered_call/open_*_spread/open_straddle/
    open_strangle/close_option, ...) emit an action config carrying the option selection
    params (strike_method/strike_param/dte_min/dte_max/sizing/liquidity) in the EXACT shape
    the ``TradeActionEvaluator`` reads — so the BACKTEST builds the option ``TradeAction``
    identically to live.

    ``rule.get("enabled") is False`` -> None, UNCONDITIONALLY, before anything else runs —
    including before the option branch, which returns early and would otherwise let an
    authored-off option rule (``opt_sl_ml`` is exactly that) straight through. This is the
    LEGACY-shape half of the 2026-09-02 fail-closed guard: ``live_actions_from_trade_rule``
    covers the ordered-``actions`` pair (``default_rulesets.seed_ruleset_from_rules`` +
    ``rules_convert.trade_rules_to_live_export``), and THIS covers the one-action-per-rule
    pair that never reaches it — ``rules_convert.strategy_to_live_export``'s exit loop (live)
    and ``default_rulesets.seed_open_positions_ruleset`` (backtest). Both shapes, both
    runtimes, same rule: an ``enabled: False`` rule produces no action at all rather than an
    inert flag nothing downstream reads. ``is False`` and not falsiness, so an absent key and
    an explicit ``True`` both convert normally (pinned in
    packages/common/tests/test_live_actions_enabled_flag.py)."""
    if rule.get("enabled") is False:
        return None
    raw = rule.get("action_type") or rule.get("action")
    # A member tag on an action that never writes one is refused here, before any branch (the
    # option branch keeps the tag it validates; every other branch would drop it silently).
    checked_entry_tag(rule)
    if is_option_action(str(raw)):
        return {key: _option_action_config(str(raw), rule)}
    spec = EXIT_ACTION.get(str(raw))
    if spec is None:
        return None
    action_type, needs_ref = spec
    cfg: dict = {"action_type": action_type.value}
    if needs_ref:
        cfg["reference_value"] = rule.get("reference_value") or ReferenceValue.ORDER_OPEN_PRICE.value
        val = rule.get("value")
        cfg["value"] = val if val is not None else rule.get("action_value")
    elif action_type == ExpertActionType.SELL:
        # A sell's optional CLOSE PERCENT (1..100 of a held long; absent = a full close). Carried
        # only when set, so every existing sell converts byte-identically.
        val = rule.get("value")
        val = val if val is not None else rule.get("action_value")
        if val is not None:
            cfg["value"] = val
    return {key: cfg}


# NOTE: the REVERSE direction (live ruleset / export file -> backtester condition tree) lives in
# ``rules_convert.py``, which imports the canonical maps + forward converters FROM this module.
# This module deliberately does NOT import anything back from ``rules_convert`` (that used to be
# a bottom-of-file re-export "for a single import point", but it made the pair import-order
# dependent: importing ``rules_convert`` cold, before anything had imported ``rule_builders``,
# raised ``ImportError: cannot import name 'ACTION_VALUES' from partially initialized module``.
# ``rules_convert`` is a strict superset of this module's names (it re-exports everything it
# imports from here plus its own reverse-direction names), so callers who want the reverse
# direction should import from ``rules_convert`` directly — see its module docstring.
