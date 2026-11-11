"""The market-open wait: the status, the candidate predicate and the staleness rule.

Design: docs/plans/2026-11-11-tastytrade-expert-trading-design.md. Pure tests: no DB, no broker.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ba2_common.core.market_open_wait import (
    is_market_open_wait_candidate, is_market_open_wait_stale, wait_session_close)
from ba2_common.core.types import (
    AssetClass, OrderDirection, OrderStatus, OrderType, TransactionStatus)


# ----------------------------------------------------------------------------- the status

def test_the_status_exists_and_is_an_unsent_active_state():
    status = OrderStatus.WAITING_MARKET_OPEN
    assert status.value == "waiting_market_open"
    assert status in OrderStatus.get_unsent_statuses()
    assert status in OrderStatus.get_active_statuses()


def test_the_status_is_neither_unfilled_nor_terminal_nor_working_at_the_broker():
    from ba2_common.core.interfaces.ReadOnlyAccountInterface import WORKING_ORDER_STATUSES
    status = OrderStatus.WAITING_MARKET_OPEN
    assert status not in OrderStatus.get_unfilled_statuses()
    assert status not in OrderStatus.get_terminal_statuses()
    assert status not in OrderStatus.get_executed_statuses()
    assert status not in WORKING_ORDER_STATUSES


# ----------------------------------------------------------------------------- the predicate

def _order(**over):
    base = dict(order_type=OrderType.MARKET, side=OrderDirection.BUY, depends_on_order=None,
                asset_class=AssetClass.EQUITY)
    base.update(over)
    return SimpleNamespace(**base)


def _txn(**over):
    base = dict(expert_id=7, status=TransactionStatus.WAITING, side=OrderDirection.BUY)
    base.update(over)
    return SimpleNamespace(**base)


def test_an_expert_opening_market_entry_is_a_candidate():
    assert is_market_open_wait_candidate(_order(), _txn(), is_closing_order=False) is True


def test_a_short_entry_is_a_candidate_too():
    assert is_market_open_wait_candidate(
        _order(side=OrderDirection.SELL), _txn(side=OrderDirection.SELL),
        is_closing_order=False) is True


@pytest.mark.parametrize("order_type", [
    OrderType.BUY_LIMIT, OrderType.SELL_LIMIT, OrderType.BUY_STOP, OrderType.SELL_STOP,
    OrderType.BUY_STOP_LIMIT, OrderType.SELL_STOP_LIMIT, OrderType.OCO])
def test_only_market_orders_wait(order_type):
    assert is_market_open_wait_candidate(
        _order(order_type=order_type), _txn(), is_closing_order=False) is False


def test_a_closing_order_never_waits():
    assert is_market_open_wait_candidate(_order(), _txn(), is_closing_order=True) is False


def test_a_dependent_leg_never_waits():
    assert is_market_open_wait_candidate(
        _order(depends_on_order=12), _txn(), is_closing_order=False) is False


def test_an_option_never_waits():
    assert is_market_open_wait_candidate(
        _order(asset_class=AssetClass.OPTION), _txn(), is_closing_order=False) is False


def test_an_order_without_a_transaction_never_waits():
    assert is_market_open_wait_candidate(_order(), None, is_closing_order=False) is False


def test_a_non_expert_transaction_never_waits():
    """Manual UI entries and the allocator's orders keep today's behaviour."""
    assert is_market_open_wait_candidate(
        _order(), _txn(expert_id=None), is_closing_order=False) is False


@pytest.mark.parametrize("status", [TransactionStatus.OPENED, TransactionStatus.CLOSING,
                                    TransactionStatus.CLOSED, TransactionStatus.FAILED])
def test_an_add_to_an_opened_position_never_waits(status):
    """An add-to-position must not be parked: TransactionHelper would cancel the live TP/SL around
    an add that has not happened."""
    assert is_market_open_wait_candidate(
        _order(), _txn(status=status), is_closing_order=False) is False


def test_an_order_pointing_against_its_transaction_never_waits():
    """It REDUCES the position: a close, whatever flag it was handed."""
    assert is_market_open_wait_candidate(
        _order(side=OrderDirection.SELL), _txn(side=OrderDirection.BUY),
        is_closing_order=False) is False


# ----------------------------------------------------------------------------- staleness

ET_OFFSET_NOV = 5  # EST, UTC-5 (2026-11-11 is after the DST change)


def _utc(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)


def test_an_evening_decision_waits_for_the_next_session():
    # Wed 2026-11-11 20:00 ET (after the close) -> Thu 2026-11-12 16:00 ET close
    created = _utc(2026, 11, 12, 1)
    assert wait_session_close(created) == _utc(2026, 11, 12, 16 + ET_OFFSET_NOV)


def test_a_pre_market_decision_waits_for_the_same_day_session():
    created = _utc(2026, 11, 12, 6 + ET_OFFSET_NOV)       # Thu 06:00 ET
    assert wait_session_close(created) == _utc(2026, 11, 12, 16 + ET_OFFSET_NOV)


def test_a_friday_evening_decision_waits_for_monday():
    created = _utc(2026, 11, 14, 3)                         # Fri 2026-11-13 22:00 ET
    assert wait_session_close(created) == _utc(2026, 11, 16, 16 + ET_OFFSET_NOV)


def test_a_holiday_is_skipped():
    # Thanksgiving 2026-11-26 is closed; Wed evening -> Fri 2026-11-27, a 13:00 ET half day
    created = _utc(2026, 11, 26, 2)                        # Wed 2026-11-25 21:00 ET
    assert wait_session_close(created) == _utc(2026, 11, 27, 13 + ET_OFFSET_NOV)


def test_a_naive_created_at_is_read_as_utc():
    """SQLite hands back naive datetimes that ARE UTC."""
    assert wait_session_close(datetime(2026, 11, 12, 1)) == _utc(2026, 11, 12, 21)


def test_the_wait_is_stale_once_its_session_has_closed():
    created = _utc(2026, 11, 12, 1)
    assert is_market_open_wait_stale(created, _utc(2026, 11, 12, 15)) is False   # 10:00 ET
    assert is_market_open_wait_stale(created, _utc(2026, 11, 12, 20, 59)) is False
    assert is_market_open_wait_stale(created, _utc(2026, 11, 12, 21)) is True    # the close
    assert is_market_open_wait_stale(created, _utc(2026, 11, 13, 15)) is True    # next day


def test_staleness_needs_an_aware_now():
    with pytest.raises(ValueError):
        is_market_open_wait_stale(_utc(2026, 11, 12, 1), datetime(2026, 11, 12, 15))


def test_a_missing_created_at_is_refused_not_guessed():
    with pytest.raises(ValueError):
        wait_session_close(None)
