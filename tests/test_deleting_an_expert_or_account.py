"""Deleting an expert or an account: refused while it still trades (naming what), and nothing keeps running after."""
from threading import Lock
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlmodel import select

from ba2_trade_platform.core.AccountInstanceCache import AccountInstanceCache
from ba2_trade_platform.core.db import add_instance, get_db
from ba2_trade_platform.core.ExpertInstanceCache import ExpertInstanceCache
from ba2_trade_platform.core.models import (AccountDefinition, AccountSetting, AppSetting, ExpertInstance,
                                            ExpertRecommendation, ExpertSetting, TradingOrder, Transaction)
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, TransactionStatus
from ba2_trade_platform.services import deletion
from ba2_trade_platform.services.errors import Conflict, NotFound
from tests import factories

pytestmark = pytest.mark.usefixtures("reset_test_db")


@pytest.fixture
def world(monkeypatch):
    account = factories.create_account_definition()
    expert = factories.create_expert_instance(account_id=account.id)
    refreshed = []
    monkeypatch.setattr("ba2_trade_platform.services.experts.refresh_schedules", refreshed.append)
    return SimpleNamespace(account=account.id, expert=expert.id, refreshed=refreshed)


def rows(model, *where):
    with get_db() as session:
        return session.exec(select(model).where(*where)).all()


def position(world, status, order_status=OrderStatus.FILLED):
    txn = factories.create_transaction(symbol="AAPL", status=status, expert_id=world.expert)
    order = factories.create_trading_order(account_id=world.account, symbol="AAPL", side=OrderDirection.BUY,
                                           status=order_status, transaction_id=txn.id)
    return txn, order


@pytest.mark.parametrize("status", [TransactionStatus.WAITING, TransactionStatus.OPENED, TransactionStatus.CLOSING])
def test_an_expert_or_account_that_still_holds_something_is_refused_by_name(world, status):
    txn, _ = position(world, status)
    for delete, target in ((deletion.delete_expert, world.expert), (deletion.delete_account, world.account)):
        with pytest.raises(Conflict) as refused:
            delete(target)
        assert f"#{txn.id} AAPL ({status.value})" in refused.value.message
    assert rows(ExpertInstance) and rows(AccountDefinition) and world.refreshed == []


@pytest.mark.parametrize("status", [OrderStatus.WAITING_TRIGGER, OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED,
                                    OrderStatus.PENDING_CANCEL, OrderStatus.WASHTRADE_LOCKED])
@pytest.mark.parametrize("linked_by", ["transaction", "recommendation"])
def test_a_working_order_alone_refuses(world, status, linked_by):
    if linked_by == "transaction":
        _, order = position(world, TransactionStatus.CLOSED, status)
    else:
        rec = factories.create_recommendation(instance_id=world.expert, symbol="AAPL")
        order = factories.create_trading_order(account_id=world.account, symbol="AAPL", status=status,
                                               expert_recommendation_id=rec.id)
    with pytest.raises(Conflict) as refused:
        deletion.delete_expert(world.expert)
    assert f"#{order.id} AAPL" in refused.value.message and "working order" in refused.value.message


def test_deleting_an_expert_removes_its_settings_schedules_cache_and_breaker_and_keeps_history(world, monkeypatch):
    txn, order = position(world, TransactionStatus.CLOSED)
    rec = factories.create_recommendation(instance_id=world.expert, symbol="AAPL")
    other = factories.create_expert_instance(account_id=world.account)
    for expert_id in (world.expert, other.id):
        add_instance(ExpertSetting(instance_id=expert_id, key="k", value_str="v"))
    add_instance(AppSetting(key=f"option_breaker_state:{world.expert}",
                            value_json={"halted": True, "peak_equity": 1.0}))
    monkeypatch.setitem(ExpertInstanceCache._cache, world.expert, SimpleNamespace())
    deletion.delete_expert(world.expert)
    assert [e.id for e in rows(ExpertInstance)] == [other.id]
    assert [s.instance_id for s in rows(ExpertSetting)] == [other.id]
    assert rows(AppSetting, AppSetting.key.like("option_breaker_state:%")) == []
    assert world.expert not in ExpertInstanceCache._cache and world.refreshed == [world.expert]
    assert rows(Transaction, Transaction.id == txn.id) and rows(TradingOrder, TradingOrder.id == order.id)
    assert rows(ExpertRecommendation, ExpertRecommendation.id == rec.id)


def test_a_new_expert_with_the_reused_id_starts_with_a_clean_breaker(world):
    from ba2_common.core import OptionRiskManagement as rm
    from ba2_common.core.option_book import BreakerState
    from ba2_trade_platform.core.option_breaker_store import DbBreakerStore
    previous = rm.set_breaker_store(DbBreakerStore())
    try:
        rm.set_breaker_state(world.expert, BreakerState(peak_equity=100_000.0, halted=True))
        rm._save_breaker(world.expert)
        rm.record_submitted(world.expert, None, SimpleNamespace(strategy="long_call", underlying="AAPL"))
        deletion.delete_expert(world.expert)
        assert rm.get_breaker_state(world.expert) == BreakerState()
        assert world.expert not in rm._BREAKER_SAVED and rm.pending_charges(world.expert) == ()
    finally:
        rm.set_breaker_store(previous)
        rm.reset_state()


def test_a_failure_half_way_leaves_the_expert_whole(world, monkeypatch):
    from ba2_common.core import OptionRiskManagement as rm
    from sqlmodel import Session
    add_instance(ExpertSetting(instance_id=world.expert, key="k", value_str="v"))
    add_instance(AppSetting(key=f"option_breaker_state:{world.expert}", value_json={"halted": True, "peak_equity": 1.0}))
    forgotten = []
    monkeypatch.setattr(rm, "forget_sleeve", forgotten.append)
    with monkeypatch.context() as m:
        m.setattr(Session, "commit", lambda self: (_ for _ in ()).throw(RuntimeError("database is locked")))
        with pytest.raises(RuntimeError):
            deletion.delete_expert(world.expert)
    assert [s.instance_id for s in rows(ExpertSetting)] == [world.expert] and rows(ExpertInstance)
    assert len(rows(AppSetting, AppSetting.key.like("option_breaker_state:%"))) == 1
    assert forgotten == [] and world.refreshed == []


def test_an_expert_being_processed_is_not_deleted(world, monkeypatch):
    from ba2_trade_platform.core.TradeManager import get_trade_manager
    from ba2_trade_platform.services import _locks
    monkeypatch.setattr(_locks, "LOCK_WAIT_S", 0.05)
    with get_trade_manager()._processing_lock(world.expert, "enter_market"):
        with pytest.raises(Conflict, match="being processed"):
            deletion.delete_expert(world.expert)
    assert rows(ExpertInstance)
    deletion.delete_expert(world.expert)


@pytest.fixture
def queue(monkeypatch):
    from ba2_trade_platform.core import WorkerQueue as wq
    q = wq.WorkerQueue()                      # never started: nothing is executed
    q._running = True
    monkeypatch.setattr(wq, "get_worker_queue", lambda: q)
    return q


def test_the_queued_and_persisted_tasks_of_a_deleted_expert_never_run(world, queue):
    from ba2_trade_platform.core.models import PersistedQueueTask
    from ba2_trade_platform.core.types import WorkerTaskStatus
    other = factories.create_expert_instance(account_id=world.account)
    batch = "{}_0935_20261221".format
    for expert_id in (world.expert, other.id):
        queue.submit_analysis_task(expert_id, "AAPL", batch_id=batch(expert_id))
        queue.submit_instrument_expansion_task(expert_id, "SCREENER", batch_id=batch(expert_id))
    queue._deferred_open_positions[world.expert] = {"batch_id": batch(world.expert)}
    deletion.delete_expert(world.expert)
    assert {t.expert_instance_id for t in queue._tasks.values() if t.status == WorkerTaskStatus.PENDING} == {other.id}
    assert {t.expert_instance_id for t in rows(PersistedQueueTask)} == {other.id}
    assert world.expert not in queue._deferred_open_positions


def test_a_deletion_never_waits_for_a_running_pass_of_another_expert(world, queue):
    """``_risk_manager_lock`` is held for a whole order-processing pass."""
    import threading
    queue._deferred_open_positions[world.expert] = {"batch_id": "b"}
    with queue._risk_manager_lock:
        done = threading.Event()
        result = []
        thread = threading.Thread(target=lambda: (result.append(queue.drop_expert_tasks(world.expert)), done.set()))
        thread.start()
        assert done.wait(5), "it waits for the lock of a pass"
    thread.join()
    assert result == [0] and world.expert not in queue._deferred_open_positions


@pytest.mark.parametrize("broken", ["breaker", "queue"])
def test_a_failed_cleanup_after_the_deletion_is_not_a_failed_deletion(world, queue, monkeypatch, broken):
    import asyncio
    from nicegui import run, ui
    from ba2_trade_platform.core.option_breaker_store import DbBreakerStore
    from ba2_trade_platform.ui.pages import settings as page

    def boom(*_a, **_k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(*((DbBreakerStore, "delete") if broken == "breaker" else (queue, "drop_expert_tasks")), boom)
    said = []

    async def io_bound(fn, *args):
        return fn(*args)
    monkeypatch.setattr(run, "io_bound", io_bound)
    monkeypatch.setattr(ui, "notify", lambda message, **kw: said.append((message, kw["type"])))
    tab = object.__new__(page.ExpertSettingsTab)
    tab._update_table_rows = lambda: said.append("refreshed")
    asyncio.run(tab._confirm_delete_expert(rows(ExpertInstance)[0], MagicMock()))
    (message, kind), refreshed = said
    assert kind == "warning" and "deleted, but" in message and "database is locked" in message
    assert refreshed == "refreshed" and rows(ExpertInstance) == [] and world.refreshed == [world.expert]


def test_a_failure_leaves_the_whole_account(world, monkeypatch):
    from ba2_trade_platform.core import allocator_protection_models as m
    from ba2_trade_platform.core import portfolio_allocation_store as store
    deletion.delete_expert(world.expert)
    store.set_managed_label(world.account, "CORE", target_pct=100.0)
    add_instance(m.AllocatorProtection(account_id=world.account, symbol="NUAI", sl_price=1.0))
    add_instance(AccountSetting(account_id=world.account, key="k", value_str="v"))
    with monkeypatch.context() as patched:
        patched.setattr(deletion, "_delete_allocator_rows",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
        with pytest.raises(RuntimeError):
            deletion.delete_account(world.account)
    assert rows(AccountDefinition) and rows(AccountSetting) and rows(m.AllocatorProtection)
    assert store.get_managed_labels(world.account)
    deletion.delete_account(world.account)                  # the retry works
    assert not (rows(AccountDefinition) or rows(AccountSetting) or rows(m.AllocatorProtection)
                or store.get_managed_labels(world.account))


def test_a_running_analysis_blocks_the_deletion(world, queue):
    from ba2_trade_platform.core.types import WorkerTaskStatus
    task_id = queue.submit_analysis_task(world.expert, "AAPL")
    queue._tasks[task_id].status = WorkerTaskStatus.RUNNING
    with pytest.raises(Conflict, match="running, wait"):
        deletion.delete_expert(world.expert)


def test_the_schedule_refresh_of_a_deleted_expert_removes_its_jobs():
    from ba2_trade_platform.core.JobManager import JobManager
    jm = JobManager.__new__(JobManager)
    jm._lock, jm._scheduler = Lock(), MagicMock()
    jm._scheduled_jobs = {"expert_999_AAPL_a": 1, "expert_9_AAPL_a": 1, "account_refresh_job": 1}
    jm._stop_live_expert = jm._schedule_iv_chain_prefetch_job = MagicMock()
    jm._refresh_expert_schedules_sync(999)
    assert set(jm._scheduled_jobs) == {"expert_9_AAPL_a", "account_refresh_job"}
    jm._scheduler.remove_job.assert_called_once_with("expert_999_AAPL_a")


def test_an_account_with_experts_is_refused_and_deleted_once_they_are_gone(world, monkeypatch):
    add_instance(AccountSetting(account_id=world.account, key="k", value_str="v"))
    monkeypatch.setitem(AccountInstanceCache._cache, world.account, SimpleNamespace())
    with pytest.raises(Conflict, match="delete them first"):
        deletion.delete_account(world.account)
    deletion.delete_expert(world.expert)
    deletion.delete_account(world.account)
    assert rows(AccountDefinition) == [] and rows(AccountSetting) == []
    assert world.account not in AccountInstanceCache._cache


def test_an_account_with_a_resting_allocator_stop_is_refused_and_its_configuration_goes_with_it():
    from ba2_trade_platform.core import allocator_protection_models as m
    account = factories.create_account_definition().id
    pid = add_instance(m.AllocatorProtection(account_id=account, symbol="NUAI", enabled=True, sl_price=1.0))
    sid = add_instance(m.AllocatorProtectionOrder(protection_id=pid, quantity=18, state=m.SLICE_LIVE, sl_order_id=5))
    with pytest.raises(Conflict, match="NUAI"):
        deletion.delete_account(account)
    with get_db() as session:
        session.get(m.AllocatorProtectionOrder, sid).state = m.SLICE_CANCELLED_BY_US
        session.commit()
    deletion.delete_account(account)
    assert rows(m.AllocatorProtection) == [] and rows(m.AllocatorProtectionOrder) == []


def test_a_missing_row_is_not_found():
    for delete in (deletion.delete_expert, deletion.delete_account):
        with pytest.raises(NotFound):
            delete(12345)


def test_the_page_reports_the_refusal_and_deletes_nothing(world, monkeypatch):
    import asyncio
    from nicegui import run, ui
    from ba2_trade_platform.ui.pages import settings as page
    said, off_loop = [], []

    async def io_bound(fn, *args):
        off_loop.append(fn)
        return fn(*args)
    monkeypatch.setattr(run, "io_bound", io_bound)
    monkeypatch.setattr(ui, "notify", lambda message, **kw: said.append((message, kw["type"])))
    txn, _ = position(world, TransactionStatus.OPENED)
    accounts = object.__new__(page.AccountDefinitionsTab)
    asyncio.run(accounts.delete_account(rows(AccountDefinition)[0]))
    experts = object.__new__(page.ExpertSettingsTab)
    dialog = MagicMock()
    asyncio.run(experts._confirm_delete_expert(rows(ExpertInstance)[0], dialog))
    assert off_loop == [deletion.delete_account, deletion.delete_expert], "never on the event loop"
    dialog.close.assert_called_once()
    assert len(said) == 2 and all(f"#{txn.id} AAPL" in m and t == "negative" for m, t in said)
    assert rows(ExpertInstance) and rows(AccountDefinition)
