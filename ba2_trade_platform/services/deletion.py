"""Deleting an expert or a broker account: refused while it still trades, and nothing of it keeps running after.

Until 2026-12-22 the Settings page deleted the row and nothing else: open positions lost their owner (no exit rule
reads them any more), the schedules kept firing and the cached instance kept answering.

WHAT IS DELETED. Expert: the instance, its settings, its schedules and queued tasks, its cached instance, its option
circuit breaker. Account: the account, its settings, its allocation plan and allocator TP/SL rows, its cached instance.
WHAT IS KEPT: every analysis, recommendation, order, transaction and activity-log row. (The database runs with
foreign keys off, so no declared ON DELETE ever fires.)

Closing or cancelling what blocks a deletion is never done here: that is the owner's decision.
"""
from collections import Counter
from typing import List

from sqlmodel import or_, select

from ..core.db import get_db
from ..core.models import (AccountDefinition, AccountSetting, ExpertInstance, ExpertRecommendation, ExpertSetting,
                           PersistedQueueTask, TradingOrder, Transaction)
from ..core.types import CAPITAL_HOLDING_TRANSACTION_STATUSES, OrderStatus
from ..logger import logger
from .errors import Conflict, NotFound

#: At most this many are named in the refusal; the rest are counted.
_NAMED = 12


def _line(what: str, names: List[str]) -> List[str]:
    if not names:
        return []
    more = f" and {len(names) - _NAMED} more" if len(names) > _NAMED else ""
    return [f"{len(names)} {what}: {', '.join(names[:_NAMED])}{more}"]


def _transaction_names(rows) -> List[str]:
    return [f"#{t.id} {t.symbol} ({t.status.value})" for t in rows]


def _order_names(rows) -> List[str]:
    return [f"#{o.id} {o.symbol} {o.side.value} ({o.status.value})" for o in rows]


def expert_blockers(expert_id: int) -> List[str]:
    """Why this expert may not be deleted now, one line per reason; empty when it may."""
    with get_db() as session:
        transactions = session.exec(
            select(Transaction).where(Transaction.expert_id == expert_id,
                                      Transaction.status.in_(CAPITAL_HOLDING_TRANSACTION_STATUSES))
            .order_by(Transaction.id)).all()
        orders = session.exec(
            select(TradingOrder)
            .join(Transaction, Transaction.id == TradingOrder.transaction_id, isouter=True)
            .join(ExpertRecommendation, ExpertRecommendation.id == TradingOrder.expert_recommendation_id, isouter=True)
            .where(TradingOrder.status.in_(OrderStatus.get_active_statuses()),
                   or_(Transaction.expert_id == expert_id, ExpertRecommendation.instance_id == expert_id))
            .order_by(TradingOrder.id)).all()
        blockers = (_line("open or closing transaction(s)", _transaction_names(transactions))
                    + _line("working order(s)", _order_names(orders)))
    from ..core.WorkerQueue import get_worker_queue
    return blockers + _line("analysis task(s) running, wait for them to finish",
                            get_worker_queue().running_tasks_of(expert_id))


def account_blockers(account_id: int) -> List[str]:
    """Why this account may not be deleted now: its experts, transactions, working orders and resting TP/SL."""
    from ..core import allocator_protection_service as protection
    with get_db() as session:
        experts = session.exec(select(ExpertInstance).where(ExpertInstance.account_id == account_id)
                               .order_by(ExpertInstance.id)).all()
        transactions = session.exec(
            select(Transaction).where(
                Transaction.status.in_(CAPITAL_HOLDING_TRANSACTION_STATUSES),
                Transaction.id.in_(select(TradingOrder.transaction_id).where(TradingOrder.account_id == account_id)))
            .order_by(Transaction.id)).all()
        orders = session.exec(
            select(TradingOrder).where(TradingOrder.account_id == account_id,
                                       TradingOrder.status.in_(OrderStatus.get_active_statuses()))
            .order_by(TradingOrder.id)).all()
        reasons = (_line("expert(s) still trade on it, delete them first",
                         [f"#{e.id} {e.alias or e.expert}" for e in experts])
                   + _line("open or closing transaction(s)", _transaction_names(transactions))
                   + _line("working order(s)", _order_names(orders)))
    resting = Counter()
    for p in protection.list_protections(account_id):
        resting[p.symbol] += sum(1 for s in protection.get_slices(p.id) if protection.may_rest(s))
    return reasons + _line("symbol(s) with allocator TP/SL orders at the broker",
                           [symbol for symbol, count in sorted(resting.items()) if count])


def _refuse(what: str, blockers: List[str]) -> None:
    if blockers:
        raise Conflict(f"{what} was NOT deleted. Close or cancel these first, or disable it instead: "
                       + "; ".join(blockers), {"blockers": blockers})


def _delete_rows(model, row_id: int, *owned) -> None:
    """Delete the row and what it owns (``where`` clauses by model) in ONE transaction: all of it or nothing."""
    with get_db() as session:
        for child, clause in owned:
            for row in session.exec(select(child).where(clause)).all():
                session.delete(row)
        session.delete(session.get(model, row_id))
        session.commit()


def delete_expert(expert_id: int) -> None:
    """Delete one expert instance. Raises ``Conflict`` naming what still trades (or that a pass is processing it
    right now), ``NotFound`` when it is gone. The instance and its settings go in one transaction, under the
    expert's processing locks; what is only in memory, and the stored breaker, are forgotten after it."""
    from ba2_common.core.OptionRiskManagement import forget_sleeve
    from ..core.option_breaker_store import DbBreakerStore
    from ..core.WorkerQueue import get_worker_queue
    from ._locks import expert_write_lock
    from .experts import _drop_caches, refresh_schedules
    row = _row(ExpertInstance, expert_id, "expert instance")
    name = f"Expert {expert_id} ({row.alias or row.expert})"
    with expert_write_lock(expert_id):
        _refuse(name, expert_blockers(expert_id))
        # A persisted task of a missing expert makes the queue's "restore" fail for every expert.
        _delete_rows(ExpertInstance, expert_id, (ExpertSetting, ExpertSetting.instance_id == expert_id),
                     (PersistedQueueTask, PersistedQueueTask.expert_instance_id == expert_id))
        get_worker_queue().drop_expert_tasks(expert_id)
        refresh_schedules(expert_id)         # removes its jobs; with the row gone it schedules nothing
        _drop_caches(expert_id)
        forget_sleeve(expert_id)
        DbBreakerStore().delete(expert_id)
    logger.info(f"{name} deleted with its settings and schedules; its history rows are kept")


def delete_account(account_id: int) -> None:
    """Delete one account definition. Raises ``Conflict`` naming what still trades, ``NotFound`` when it is gone."""
    from ..core.AccountInstanceCache import AccountInstanceCache
    from ..core.portfolio_allocation_store import delete_account_allocation_data
    row = _row(AccountDefinition, account_id, "account")
    name = f"Account {account_id} ({row.name})"
    _refuse(name, account_blockers(account_id))
    _delete_rows(AccountDefinition, account_id, (AccountSetting, AccountSetting.account_id == account_id))
    AccountInstanceCache.invalidate_instance(account_id)
    # an id reused by a future account must not inherit labels, weights, ledger, runs or a TP/SL configuration
    counts = delete_account_allocation_data(account_id)
    _delete_allocator_rows(account_id)
    logger.info(f"{name} deleted with its settings and allocation data ({counts}); its history rows are kept")


def _row(model, row_id: int, what: str):
    with get_db() as session:
        row = session.get(model, row_id)
        if row is None:
            raise NotFound(f"No {what} with id {row_id}", {"id": row_id})
        session.expunge(row)
        return row


def _delete_allocator_rows(account_id: int) -> None:
    from ..core import allocator_protection_models as m
    with get_db() as session:
        ids = [p.id for p in session.exec(select(m.AllocatorProtection).where(
            m.AllocatorProtection.account_id == account_id)).all()]
        for model in (m.AllocatorProtectionOrder, m.AllocatorProtectionBasis):
            for row in session.exec(select(model).where(model.protection_id.in_(ids))).all():
                session.delete(row)
        for model in (m.AllocatorProtection, m.AllocatorExclusion, m.AllocatorFrozen, m.AllocatorWeightChange,
                      m.AllocatorRebalanceReminder):
            for row in session.exec(select(model).where(model.account_id == account_id)).all():
                session.delete(row)
        session.commit()
