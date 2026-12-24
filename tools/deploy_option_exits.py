"""Which exit rules can act on a HELD OPTION, as the action code executes them.

Used by ``import_deploy_payload.py``: exit rules are what manages an option in ``classic`` mode, and in
``classic_options`` mode the ruleset still owns some exits (``cc_dte``), so a deploy whose new rules can
no longer close a held option leaves it with no manager.

FROM THE CODE, not from the names (``tests/test_deploy_option_exits.py`` runs the real actions):

* ``close``, ``sell`` and ``buy`` do NOT close an option. ``AccountInterface.close_transaction`` refuses
  an option transaction, and the two others only ever net the expert's EQUITY transactions.
* ``close_option`` closes the option of the EVALUATED order. The pass evaluates a symbol once, against its
  oldest open transaction, so while an older STOCK position is open on the symbol a plain
  ``close_option`` finds no option at all. It would the day that stock is sold or called away, which is
  counted apart (``LATER``).
* ``close_option`` with ``close_target: covered_call`` looks the written call up by itself, whatever is
  evaluated, and closes nothing else.
* ``roll_pmcc_short`` closes no position but replaces the short leg of a two-expiry structure; losing it
  lets that leg run to expiry. Counted separately.
* Every other option action opens one.

A rule scoped to a style member (an ``entry_tag`` trigger) acts only on a position with that tag. The
other triggers are about the market or the position and are taken as satisfiable, and so is a
``stop_processing`` rule placed before.
"""
from __future__ import annotations

import operator
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ba2_common.core.entry_order import transaction_age_key, transaction_entry_tag
from ba2_common.core.entry_tag import ORDER_ENTRY_TAG_KEY
from ba2_common.core.option_expiry import is_multi_expiry_strategy
from ba2_common.core.option_lifecycle import COVERED_CALL_STRATEGY
from ba2_common.core.rule_builders import action_type_of
from ba2_common.core.types import (
    AssetClass, ExpertActionType, TransactionStatus, get_option_action_values,
    get_option_entry_action_values,
)

#: The option actions that act on a position that already exists.
OPTION_EXIT_ACTIONS = frozenset(get_option_action_values()) - frozenset(get_option_entry_action_values())
CLOSE, LATER, ROLL = "close", "close_later", "roll"
_TAG_OPERATORS = {"==": operator.eq, "!=": operator.ne}


def is_option(txn: Any) -> bool:
    """The asset class says so or, for a row older than that column, the contract multiplier does."""
    return txn.asset_class == AssetClass.OPTION or txn.multiplier not in (None, 1)


def _tag_allows(triggers: Optional[Dict[str, Any]], tag: Optional[int]) -> bool:
    for trigger in (triggers or {}).values():
        if isinstance(trigger, dict) and trigger.get("event_type") == ORDER_ENTRY_TAG_KEY:
            compare = _TAG_OPERATORS.get(trigger.get("operator"))
            if tag is None or compare is None or not compare(float(tag), float(trigger["value"])):
                return False
    return True


def exits_for(txn: Any, held: Iterable[Any], rules: Iterable[Tuple[str, dict, dict]]) -> Dict[str, List[str]]:
    """``{"close": [rule names], "close_later": [...], "roll": [...]}`` that can act on the option
    ``txn``: now, once the older stock position on its symbol is gone, and to roll its short leg.

    ``held``: every position of the instance. ``rules``: ``(name, triggers, actions)`` of its
    open-positions ruleset."""
    book = sorted((t for t in held if t.symbol == txn.symbol
                   and (t.status == TransactionStatus.OPENED or t.id == txn.id)), key=transaction_age_key)
    # The evaluated position is the oldest one; an older option is closed first, then it is this one's turn.
    behind_stock = any(not is_option(t) for t in book[:[t.id for t in book].index(txn.id)])
    own_tag, evaluated_tag = transaction_entry_tag(txn.id), transaction_entry_tag(book[0].id)
    strategy = (txn.option_strategy or "").strip().lower()
    out: Dict[str, List[str]] = {CLOSE: [], LATER: [], ROLL: []}
    for name, triggers, actions in rules:
        for config in (actions or {}).values():
            action = action_type_of(config)
            if action == ExpertActionType.CLOSE_OPTION.value:
                target = str(config.get("close_target") or "").strip().lower()
                if target == COVERED_CALL_STRATEGY:
                    if strategy == COVERED_CALL_STRATEGY and _tag_allows(triggers, evaluated_tag):
                        out[CLOSE].append(name)
                elif _tag_allows(triggers, own_tag):
                    out[LATER if behind_stock else CLOSE].append(name)
            elif action == ExpertActionType.ROLL_PMCC_SHORT.value:
                if is_multi_expiry_strategy(txn.option_strategy) and not behind_stock \
                        and _tag_allows(triggers, own_tag):
                    out[ROLL].append(name)
    return out


def lost_exits(options: Iterable[Any], held: List[Any], current: List[Tuple[str, dict, dict]],
               new: List[Tuple[str, dict, dict]]) -> List[str]:
    """One line per held option that ``current`` can close (or roll) and ``new`` cannot."""
    lines = []
    for txn in options:
        now, then = exits_for(txn, held, current), exits_for(txn, held, new)
        for what, verb, when, enough in (
                (CLOSE, "close", "", then[CLOSE]),
                (LATER, "close", " once the older stock position on the symbol is gone",
                 then[LATER] or then[CLOSE]),
                (ROLL, "roll", "", then[ROLL])):
            if now[what] and not enough:
                lines.append(f"exit rules: today {', '.join(repr(n) for n in dict.fromkeys(now[what]))} can "
                             f"{verb} transaction {txn.id} ({txn.symbol} {txn.option_strategy or 'option'})"
                             f"{when}, no new rule can")
    return lines
