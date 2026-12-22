"""A close that never completes blocks its symbol: a WARNING names it once per symbol and New York day."""
from datetime import datetime, timezone

import pytest

from ba2_trade_platform.core import stuck_close
from ba2_trade_platform.core.types import AnalysisUseCase, OrderDirection, OrderStatus, OrderType, TransactionStatus
from tests import factories

pytestmark = pytest.mark.usefixtures("reset_test_db")
#: Friday 2026-12-11 17:00 New York, after the close
ASKED = datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc)


def at(day, hour):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc)


@pytest.fixture
def world(monkeypatch):
    stuck_close._WARNED.clear()
    monkeypatch.setattr(stuck_close, "_CLOSING", (float("-inf"), frozenset()))
    account = factories.create_account_definition()
    expert = factories.create_expert_instance(account_id=account.id).id
    said = []
    monkeypatch.setattr(stuck_close.logger, "warning", lambda m, *a, **k: said.append(m))

    def closing(symbol="AAPL", asked=ASKED, status=TransactionStatus.CLOSING):
        txn = factories.create_transaction(symbol=symbol, status=status, expert_id=expert)
        factories.create_trading_order(account.id, symbol=symbol, status=OrderStatus.FILLED, transaction_id=txn.id,
                                       created_at=datetime(2026, 11, 2, 15, tzinfo=timezone.utc))
        if asked is not None:
            factories.create_trading_order(account.id, symbol=symbol, side=OrderDirection.SELL,
                                           order_type=OrderType.MARKET, status=OrderStatus.WAITING_TRIGGER,
                                           transaction_id=txn.id, created_at=asked,
                                           comment=f"Closing position for transaction {txn.id}")
        return txn.id
    return expert, closing, said


def test_warns_with_the_transaction_and_its_age_once_a_day(world):
    expert, closing, said = world
    txn = closing()
    for moment in (at(12, 15), at(14, 15), at(14, 20)):            # the weekend and Monday's own session
        stuck_close.warn_if_close_is_stuck(expert, "AAPL", now=moment)
    assert said == [], "not a whole session yet"
    for _ in range(3):
        stuck_close.warn_if_close_is_stuck(expert, "AAPL", now=at(14, 22))
    assert len(said) == 1 and f"transaction {txn} (closing for 3.0 days" in said[0] and "AAPL" in said[0]
    stuck_close.warn_if_close_is_stuck(expert, "AAPL", now=at(15, 16))
    assert len(said) == 2


def test_a_retry_does_not_make_the_close_young_again(world):
    expert, closing, said = world
    txn = closing()
    factories.create_trading_order(1, symbol="AAPL", order_type=OrderType.MARKET, transaction_id=txn,
                                   created_at=at(15, 15), comment=f"Closing position for transaction {txn}")
    stuck_close.warn_if_close_is_stuck(expert, "AAPL", now=at(15, 16))
    assert len(said) == 1


def test_silent_for_an_open_position_and_per_symbol(world):
    expert, closing, said = world
    closing("MSFT", status=TransactionStatus.OPENED)
    closing("AAPL"), closing("NVDA")
    for symbol in ("MSFT", "AAPL", "NVDA"):
        stuck_close.warn_if_close_is_stuck(expert, symbol, now=at(16, 16))
    assert [m.split()[0] for m in said] == ["AAPL", "NVDA"]


def test_a_pass_over_many_held_symbols_costs_one_query(world, monkeypatch):
    expert, closing, said = world
    for symbol in ("MSFT", "NVDA", "KO"):
        closing(symbol, status=TransactionStatus.OPENED)
    opened = []
    real = stuck_close.get_db
    monkeypatch.setattr(stuck_close, "get_db", lambda: opened.append(1) or real())
    for _ in range(20):
        for symbol in ("MSFT", "NVDA", "KO", "AAPL"):
            stuck_close.warn_if_close_is_stuck(expert, symbol, now=at(16, 16))
    assert len(opened) == 1 and said == []
    closing("AAPL")
    clock = stuck_close.time.monotonic() + stuck_close.REFRESH_SECONDS
    monkeypatch.setattr(stuck_close.time, "monotonic", lambda: clock)
    stuck_close.warn_if_close_is_stuck(expert, "AAPL", now=at(16, 16))
    assert len(said) == 1, "seen at the next refresh"


def test_the_check_never_breaks_the_skip(world, monkeypatch):
    expert, _closing, _said = world
    monkeypatch.setattr(stuck_close, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("locked")))
    stuck_close.warn_if_close_is_stuck(expert, "AAPL")


def test_every_entry_skip_asks(world, monkeypatch):
    from ba2_trade_platform.core import JobManager as jm_module, WorkerQueue as wq_module
    expert, closing, _said = world
    closing()
    asked = []
    for module in (jm_module, wq_module):
        monkeypatch.setattr(module, "warn_if_close_is_stuck", lambda e, s: asked.append((e, s)))
    task = wq_module.AnalysisTask(id="t", expert_instance_id=expert, symbol="AAPL", subtype=AnalysisUseCase.ENTER_MARKET)
    assert wq_module.WorkerQueue()._should_skip_task(task)
    manager = jm_module.JobManager.__new__(jm_module.JobManager)
    monkeypatch.setattr(jm_module, "ensure_instrument_exists", lambda s: s, raising=False)
    manager._execute_scheduled_analysis(expert, "AAPL", AnalysisUseCase.ENTER_MARKET)
    assert manager.submit_market_analysis(expert, "AAPL") is None
    assert asked == [(expert, "AAPL")] * 3
