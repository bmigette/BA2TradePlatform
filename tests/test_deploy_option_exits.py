"""``tools/deploy_option_exits.py`` says what the real actions do to a held option.

Each statement of its docstring is checked by RUNNING the action (``TradeActions.create_action``) on an
option position, against an account whose ``close_transaction`` is the real one.
"""
from __future__ import annotations

import os
import sys
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tests.conftest import MockAccount
from tests.test_import_deploy_payload_atomic import tool  # noqa: F401  (fixture: a throwaway DB)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import deploy_option_exits as exits  # noqa: E402

from ba2_common.core.types import (  # noqa: E402
    AssetClass, ExpertActionType, OptionRight, OrderDirection, OrderRecommendation, OrderStatus,
    OrderType, TransactionStatus, get_option_entry_action_values,
)

CLOSE_OPTION = {"a": {"action_type": "close_option"}}
CLOSE_CALL = {"a": {"action_type": "close_option", "close_target": "covered_call"}}


def _position(symbol="ACN", strategy=None, tag=None, status="OPENED"):
    """(transaction, its filled entry order), stock when ``strategy`` is None."""
    from ba2_common.core.db import add_instance, get_instance
    from ba2_common.core.models import TradingOrder, Transaction
    option = strategy is not None
    side = OrderDirection.SELL if strategy == "covered_call" else OrderDirection.BUY
    txn = add_instance(Transaction(
        symbol=symbol, quantity=1, side=side, status=TransactionStatus(status), expert_id=1, open_price=2.0,
        asset_class=AssetClass.OPTION if option else AssetClass.EQUITY, multiplier=100 if option else None,
        option_strategy=strategy))
    contract = dict(contract_symbol=f"{symbol}270115C00200000", underlying_symbol=symbol, strike=200.0,
                    option_type=OptionRight.CALL, expiry=date(2027, 1, 15), option_strategy=strategy,
                    asset_class=AssetClass.OPTION) if option else {}
    order = add_instance(TradingOrder(
        account_id=1, symbol=symbol, quantity=1, filled_qty=1, side=side, order_type=OrderType.MARKET,
        status=OrderStatus.FILLED, open_price=2.0, transaction_id=txn,
        data=None if tag is None else {"entry_tag": tag}, **contract))
    return get_instance(Transaction, txn), get_instance(TradingOrder, order)


def _run(action_type, order, **kwargs):
    """Execute the real action; returns the account double that saw it."""
    from ba2_common.core.TradeActions import create_action
    account = MockAccount(1)
    account.close_option_position = MagicMock(return_value=SimpleNamespace(id=99))
    account.has_pending_closing_order = lambda _txn_id: False
    account.submit_order = MagicMock(return_value=None)
    action = create_action(
        action_type, order.symbol, account, OrderRecommendation.SELL, existing_order=order,
        expert_recommendation=SimpleNamespace(id=None, instance_id=1, symbol=order.symbol,
                                              recommended_action=OrderRecommendation.SELL), **kwargs)
    action.submit_to_broker = True
    action.create_and_save_action_result = lambda **kw: kw
    action._stamp_exit_record = lambda *a, **k: None
    return account, action.execute()


def _status(txn):
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    return get_instance(Transaction, txn.id).status


# ------------------------------------------------------------------------ what the actions do
def test_close_refuses_an_option(tool):
    txn, order = _position(strategy="long_call")
    account, result = _run(ExpertActionType.CLOSE, order)
    assert result["success"] is False and "cannot be closed through the equity path" in result["message"]
    account.close_option_position.assert_not_called()
    account.submit_order.assert_not_called()
    assert _status(txn) == TransactionStatus.OPENED


@pytest.mark.parametrize("action_type", [ExpertActionType.SELL, ExpertActionType.BUY,
                                         ExpertActionType.DECREASE_INSTRUMENT_SHARE])
def test_the_stock_actions_do_not_touch_an_option(tool, action_type):
    txn, order = _position(strategy="long_call")
    kw = {"target_percent": 1.0} if action_type is ExpertActionType.DECREASE_INSTRUMENT_SHARE else {}
    account, _result = _run(action_type, order, **kw)
    account.close_option_position.assert_not_called()
    account.submit_order.assert_not_called()
    assert _status(txn) == TransactionStatus.OPENED


def test_close_option_closes_the_evaluated_option(tool):
    txn, order = _position(strategy="long_call")
    account, _result = _run(ExpertActionType.CLOSE_OPTION, order)
    assert account.close_option_position.call_args.kwargs["transaction_id"] == txn.id


def test_a_plain_close_option_evaluated_on_the_stock_finds_no_option(tool):
    _stock, stock_order = _position()
    _position(strategy="covered_call")
    account, result = _run(ExpertActionType.CLOSE_OPTION, stock_order)
    account.close_option_position.assert_not_called()
    assert result["success"] is False


def test_the_covered_call_target_finds_the_call_from_the_stock_and_nothing_else(tool):
    _stock, stock_order = _position()
    call, _ = _position(strategy="covered_call")
    account, _result = _run(ExpertActionType.CLOSE_OPTION, stock_order, close_target="covered_call")
    assert account.close_option_position.call_args.kwargs["transaction_id"] == call.id
    _other, other_order = _position("KO", strategy="long_call")
    account, _result = _run(ExpertActionType.CLOSE_OPTION, other_order, close_target="covered_call")
    account.close_option_position.assert_not_called()


def test_no_action_type_is_forgotten():
    """A new action fails here until it is decided what it does to a held option."""
    from ba2_common.core.TradeActionEvaluator import _CLOSING_ACTION_TYPES
    stock_or_none = {"sell", "buy", "close", "adjust_take_profit", "adjust_stop_loss",
                     "increase_instrument_share", "decrease_instrument_share", "stop_processing"}
    assert exits.OPTION_EXIT_ACTIONS == {"close_option", "roll_pmcc_short"}
    assert {a.value for a in ExpertActionType} == (
        stock_or_none | set(get_option_entry_action_values()) | exits.OPTION_EXIT_ACTIONS)
    # what the evaluator itself treats as closing, minus the three stock actions tested above
    assert {a.value for a in _CLOSING_ACTION_TYPES} - {"sell", "buy", "close"} == exits.OPTION_EXIT_ACTIONS


# ------------------------------------------------------------------------ what the tool says
def _closable(txn, held, actions, triggers=None):
    return bool(exits.exits_for(txn, held, [("r", triggers or {}, actions)])["close"])


@pytest.mark.parametrize("name", ["close", "sell", "buy", "adjust_stop_loss", "roll_pmcc_short"])
def test_these_rules_cannot_close_an_option(tool, name):
    txn, _ = _position(strategy="long_call")
    assert not _closable(txn, [txn], {"a": {"action_type": name}})


def test_the_symbols_oldest_position_decides_for_a_plain_close_option(tool):
    stock, _ = _position()
    call, _ = _position(strategy="covered_call")
    elsewhere, _ = _position("KO", strategy="long_call")
    held = [stock, call, elsewhere]
    assert not _closable(call, held, CLOSE_OPTION) and _closable(call, held, CLOSE_CALL)
    assert _closable(elsewhere, held, CLOSE_OPTION) and not _closable(elsewhere, held, CLOSE_CALL)
    assert _closable(call, [call], CLOSE_OPTION)                      # the stock is gone
    older, _ = _position("PEP", strategy="long_call")
    younger, _ = _position("PEP", strategy="long_call")
    assert _closable(younger, [older, younger], CLOSE_OPTION)         # its turn comes


@pytest.mark.parametrize("op,value,tag,expected", [
    ("==", 2, 2, True), ("==", 2, 3, False), ("==", 2, None, False), ("!=", 2, 3, True),
    ("!=", 2, None, False)])
def test_a_rule_of_another_style_member_does_not_count(tool, op, value, tag, expected):
    txn, _ = _position(strategy="long_call", tag=tag)
    triggers = {"t": {"event_type": "entry_tag", "operator": op, "value": value}}
    assert _closable(txn, [txn], CLOSE_OPTION, triggers) is expected


def test_the_roll_counts_only_for_a_two_expiry_structure(tool):
    pmcc, _ = _position(strategy="pmcc")
    call, _ = _position("KO", strategy="long_call")
    rules = [("r", {}, {"a": {"action_type": "roll_pmcc_short"}})]
    assert exits.exits_for(pmcc, [pmcc], rules)["roll"] == ["r"]
    assert exits.exits_for(call, [call], rules)["roll"] == []
