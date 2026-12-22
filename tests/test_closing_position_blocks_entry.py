"""A symbol whose close is still WORKING (transaction CLOSING) is occupied: no entry path may buy it again.

Until 2026-12-22 every "is there already a position" test read ``[WAITING, OPENED]``. The first test drives
the REAL enter path (``TradeManager.process_expert_recommendations_after_analysis`` -> ruleset -> gate ->
risk manager -> ``AccountInterface.submit_order`` with its validations -> the broker call) over a resting
close: a second buy reached the broker.
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlmodel import select

from ba2_common.core.db import get_db
from ba2_common.core.interfaces.AccountInterface import AccountInterface
from ba2_common.core.models import Transaction
from ba2_common.core.types import (AnalysisUseCase, CAPITAL_HOLDING_TRANSACTION_STATUSES, OrderDirection,
                                   OrderRecommendation, OrderStatus, OrderType, TransactionStatus)

from tests import factories
from tests.conftest import MockAccount
from tests.test_live_enter_path import _EnterExpert, _resolver_for, _seed_enter_ruleset

pytestmark = pytest.mark.usefixtures("reset_test_db")

BLOCKING = [TransactionStatus.WAITING, TransactionStatus.OPENED, TransactionStatus.CLOSING]
FREE = [TransactionStatus.CLOSED, TransactionStatus.FAILED]


class _BrokerRecordingAccount(MockAccount):
    """The REAL ``AccountInterface.submit_order`` (persistence, validation, wash-trade gate); only the
    broker call is recorded."""

    submit_order = AccountInterface.submit_order

    def __init__(self, id_val):
        super().__init__(id_val)
        self.sent = []

    def _submit_order_impl(self, trading_order, tp_price=None, sl_price=None, is_closing_order=False,
                           use_complex_order=False):
        self.sent.append((trading_order.symbol, trading_order.side, trading_order.quantity))
        trading_order.status = OrderStatus.NEW
        trading_order.broker_order_id = f"brk-{len(self.sent)}"
        return trading_order

    def refresh_orders(self, fetch_all=False):
        return None

    def get_instrument_current_price(self, symbol_or_list, price_type="bid"):
        if isinstance(symbol_or_list, (list, tuple, set)):
            return {s: 100.0 for s in symbol_or_list}
        return 100.0


def _seed_position(account_id, expert_id, symbol="AAPL", status=TransactionStatus.CLOSING):
    """A bought position (entry FILLED) in ``status``; a CLOSING one has its close resting at the broker."""
    txn = factories.create_transaction(symbol=symbol, quantity=10, side=OrderDirection.BUY, status=status,
                                       expert_id=expert_id, open_price=100.0)
    factories.create_trading_order(account_id=account_id, symbol=symbol, quantity=10,
                                   side=OrderDirection.BUY, status=OrderStatus.FILLED, filled_qty=10.0,
                                   transaction_id=txn.id, broker_order_id=f"entry-{txn.id}")
    if status == TransactionStatus.CLOSING:
        factories.create_trading_order(account_id=account_id, symbol=symbol, quantity=10,
                                       side=OrderDirection.SELL, order_type=OrderType.MARKET,
                                       status=OrderStatus.NEW, transaction_id=txn.id,
                                       broker_order_id=f"close-{txn.id}",
                                       comment=f"Closing transaction {txn.id}")
    return txn


def _run_enter_pass(seed_status):
    from ba2_common.core.instance_resolver import get_instance_resolver, set_instance_resolver
    from ba2_trade_platform.core.TradeManager import get_trade_manager

    acct_def = factories.create_account_definition(provider="MockAccount")
    inst = factories.create_expert_instance(account_id=acct_def.id, expert="_EnterExpert",
                                            virtual_equity_pct=100.0,
                                            enter_market_ruleset_id=_seed_enter_ruleset())
    expert = _EnterExpert(inst.id)
    expert.save_settings({"allow_automated_trade_opening": (True, "bool"), "enable_buy": (True, "bool"),
                          "enable_sell": (False, "bool"),
                          "max_virtual_equity_per_instrument_percent": (40.0, "float")})
    account = _BrokerRecordingAccount(acct_def.id)
    if seed_status is not None:
        _seed_position(acct_def.id, inst.id, status=seed_status)
    factories.create_recommendation(
        instance_id=inst.id, symbol="AAPL", recommended_action=OrderRecommendation.BUY,
        expected_profit_percent=30.0, price_at_date=100.0, confidence=90.0,
        created_at=datetime.now(timezone.utc))

    try:
        previous = get_instance_resolver()
    except Exception:  # noqa: BLE001 -- none configured in this process yet
        previous = None
    set_instance_resolver(_resolver_for(expert, account))
    try:
        with patch("ba2_trade_platform.core.utils.get_expert_instance_from_id", return_value=expert), \
             patch("ba2_trade_platform.modules.accounts.get_account_class", return_value=lambda _id: account), \
             patch.object(type(get_trade_manager()), "_has_pending_analysis_jobs", return_value=False):
            get_trade_manager().process_expert_recommendations_after_analysis(inst.id, lookback_days=7)
    finally:
        if previous is not None:
            set_instance_resolver(previous)
    return account, inst


def test_the_enter_pass_buys_a_free_symbol():
    account, _ = _run_enter_pass(None)
    assert [(s, side) for s, side, _q in account.sent] == [("AAPL", OrderDirection.BUY)]


@pytest.mark.parametrize("status", BLOCKING)
def test_the_enter_pass_never_buys_an_occupied_symbol(status):
    account, inst = _run_enter_pass(status)
    assert account.sent == [], "a new buy reached the broker while the position is still held"
    with get_db() as session:
        rows = session.exec(select(Transaction).where(Transaction.expert_id == inst.id)).all()
    assert len(rows) == 1, "a second transaction was opened on the symbol"


# --- the checks before the analysis: entries see CLOSING as occupied, the exit pass does not manage it --------

@pytest.fixture
def world():
    acct = factories.create_account_definition(provider="MockAccount")
    inst = factories.create_expert_instance(account_id=acct.id)
    return acct, inst


@pytest.mark.parametrize("status", BLOCKING + FREE)
def test_entry_analysis_is_skipped_exactly_for_an_occupied_symbol(world, status):
    from ba2_trade_platform.core.utils import has_existing_transactions_for_expert_and_symbol
    from ba2_trade_platform.core.WorkerQueue import AnalysisTask, WorkerQueue

    acct, inst = world
    _seed_position(acct.id, inst.id, status=status)
    occupied = status in CAPITAL_HOLDING_TRANSACTION_STATUSES
    assert has_existing_transactions_for_expert_and_symbol(inst.id, "AAPL") is occupied
    task = AnalysisTask(id="t", expert_instance_id=inst.id, symbol="AAPL", subtype=AnalysisUseCase.ENTER_MARKET)
    assert (WorkerQueue()._should_skip_task(task) is not None) is occupied


@pytest.mark.parametrize("status,managed", [(TransactionStatus.WAITING, True), (TransactionStatus.OPENED, True),
                                            (TransactionStatus.CLOSING, False), (TransactionStatus.CLOSED, False)])
@pytest.mark.parametrize("symbol", ["AAPL", "EXPERT"])
def test_the_exit_pass_never_manages_a_closing_position(world, symbol, status, managed):
    from ba2_trade_platform.core.JobManager import JobManager
    from ba2_trade_platform.core.WorkerQueue import AnalysisTask, WorkerQueue

    acct, inst = world
    _seed_position(acct.id, inst.id, status=status)
    task = AnalysisTask(id="t", expert_instance_id=inst.id, symbol=symbol, subtype=AnalysisUseCase.OPEN_POSITIONS)
    assert (WorkerQueue()._should_skip_task(task) is None) is managed
    if symbol != "EXPERT":
        assert JobManager._has_open_transactions_for_symbol(MagicMock(), inst.id, symbol) is managed


# --- the experts that order without the enter pass ------------------------------------------------------------

def test_smart_risk_manager_does_not_open_over_a_working_close(world):
    from types import SimpleNamespace
    from ba2_trade_platform.core.SmartRiskManagerToolkit import SmartRiskManagerToolkit

    acct, inst = world
    txn = _seed_position(acct.id, inst.id)
    toolkit = object.__new__(SmartRiskManagerToolkit)
    toolkit.expert_instance_id, toolkit.account_id = inst.id, acct.id
    toolkit.account = MagicMock()
    toolkit.expert = SimpleNamespace(get_setting_with_interface_default=lambda *a, **k: "notional")
    out = toolkit._open_position_internal("AAPL", OrderDirection.BUY, 5, sl_price=90.0)
    assert out["success"] is False and out["transaction_id"] == txn.id
    assert "still being closed" in out["message"]
    toolkit.account.submit_order.assert_not_called()


def _factor_manager(inst, account):
    from ba2_experts.FactorRanker.portfolio import FactorPortfolioManager
    manager = object.__new__(FactorPortfolioManager)
    manager.expert_instance_id, manager.account_id, manager.account = inst.id, account.id, account
    manager.expert, manager.last_refused_adds = MagicMock(), []
    manager.expert.get_virtual_equity.return_value = 1000.0
    manager.expert.get_setting_with_interface_default.return_value = 0
    return manager


def test_factor_ranker_does_not_rebuy_a_position_being_closed(world):
    acct, inst = world
    _seed_position(acct.id, inst.id)
    account = MockAccount(acct.id)
    account.submit_order = MagicMock()
    _factor_manager(inst, account).rebalance({"AAPL": 0.5, "MSFT": 0.5})
    assert [call.args[0].symbol for call in account.submit_order.call_args_list] == ["MSFT"]


def test_penny_does_not_enter_over_a_working_close(world):
    from ba2_experts.PennyMomentumTrader.trade_manager import PennyTradeManager

    acct, inst = world
    _seed_position(acct.id, inst.id)
    manager = object.__new__(PennyTradeManager)
    manager.expert_instance_id, manager.account_id = inst.id, acct.id
    manager.account, manager.expert = MagicMock(), MagicMock()
    assert manager.execute_entry("AAPL", 5, 80.0, "news", "swing") is None
    manager.account.submit_order.assert_not_called()


# --- display: the floating P/L counts what the used capital counts --------------------------------------------

def test_floating_pl_of_a_closing_position_is_what_its_close_has_not_filled(world):
    from ba2_trade_platform.services.floating_pl import PerAccountPL

    acct, inst = world
    txn = factories.create_transaction(symbol="AAPL", quantity=10, side=OrderDirection.BUY,
                                       status=TransactionStatus.CLOSING, expert_id=inst.id, open_price=100.0)
    for side, qty, price in ((OrderDirection.BUY, 10, 100.0), (OrderDirection.SELL, 4, 108.0)):
        factories.create_trading_order(account_id=acct.id, symbol="AAPL", quantity=10, side=side,
                                       status=OrderStatus.PARTIALLY_FILLED if qty == 4 else OrderStatus.FILLED,
                                       filled_qty=float(qty), open_price=price, transaction_id=txn.id)
    account = MagicMock()
    account.get_positions.return_value = [{"symbol": "AAPL", "qty": 6.0, "current_price": 110.0}]
    with patch("ba2_trade_platform.services.floating_pl.get_account_instance_from_id", return_value=account):
        rows = PerAccountPL()._calculate_pl_sync(acct.id, [inst.id])
    assert [r.pl for r in rows] == [60.0]


# --- the backtest's gate is unchanged -------------------------------------------------------------------------

def test_the_backtest_gate_still_ignores_closing(world):
    from ba2_common.core.trade_cycle import open_or_waiting_position

    acct, inst = world
    txn = _seed_position(acct.id, inst.id)
    assert open_or_waiting_position(inst.id, "AAPL") is None
    assert open_or_waiting_position(inst.id, "AAPL", include_closing=True).id == txn.id
