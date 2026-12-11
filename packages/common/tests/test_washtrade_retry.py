"""``washtrade.retry_locked_order``: ONE wash-trade-locked order, one rule, two callers.

Live ``TradeManager._check_all_washtrade_locked_orders`` and the backtest's per-bar retry both
call it, so a locked order is re-submitted, left alone or given up on identically in both
runtimes. The live behaviour it was extracted from is guarded by the repo-root tests
(``tests/test_washtrade_lock.py`` and friends); these tests pin the shared body itself with a
fake account, so the contract is visible without a broker or a TradeManager.
"""
import logging

import pytest

from ba2_common.core import washtrade
from ba2_common.core.db import add_instance, get_instance
from ba2_common.core.models import TradingOrder, Transaction
from ba2_common.core.trade_cycle import entry_submit_stop
from ba2_common.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus


class _Blocker:
    id = 9001
    order_type = OrderType.SELL_STOP


class _FakeAccount:
    """Answers the opposing-order scan with a fixed blocker (or None) and records submits."""

    def __init__(self, blocker=None):
        self.blocker = blocker
        self.scans = []
        self.submits = []

    def _find_opposing_working_order(self, symbol, side, exclude_order_id=None):
        self.scans.append((symbol, side, exclude_order_id))
        return self.blocker

    def submit_order(self, order, tp_price=None, sl_price=None, is_closing_order=False):
        self.submits.append({"order_id": order.id, "status": order.status, "tp_price": tp_price,
                             "sl_price": sl_price, "is_closing_order": is_closing_order})
        return order


def _locked_order(*, side=OrderDirection.BUY, txn_side=OrderDirection.BUY, stop_price=None,
                  txn_stop_loss=None):
    txn_id = add_instance(Transaction(symbol="AAPL", quantity=10, side=txn_side,
                                      status=TransactionStatus.WAITING, stop_loss=txn_stop_loss))
    order_id = add_instance(TradingOrder(
        account_id=1, symbol="AAPL", quantity=10, side=side, order_type=OrderType.MARKET,
        status=OrderStatus.WASHTRADE_LOCKED, transaction_id=txn_id, stop_price=stop_price))
    return get_instance(TradingOrder, order_id)


def _no_expire(order, blocker, age_hours):  # pragma: no cover - asserting it is NOT called
    raise AssertionError("expire must not be called")


_LOG = logging.getLogger("test_washtrade_retry")


def test_blocked_and_young_stays_locked():
    order = _locked_order()
    account = _FakeAccount(blocker=_Blocker())

    result = washtrade.retry_locked_order(account, order, age_hours=2.0, expire=_no_expire, log=_LOG)

    assert result == washtrade.RETRY_STILL_LOCKED
    assert account.submits == []
    assert get_instance(TradingOrder, order.id).status == OrderStatus.WASHTRADE_LOCKED
    # The dependent-leg parent exclusion is passed through (None for a primary).
    assert account.scans == [("AAPL", OrderDirection.BUY, None)]


def test_blocked_with_unknown_age_is_never_expired():
    order = _locked_order()
    account = _FakeAccount(blocker=_Blocker())

    result = washtrade.retry_locked_order(account, order, age_hours=None, expire=_no_expire, log=_LOG)

    assert result == washtrade.RETRY_STILL_LOCKED


def test_blocked_at_max_age_is_expired():
    order = _locked_order()
    blocker = _Blocker()
    account = _FakeAccount(blocker=blocker)
    calls = []

    result = washtrade.retry_locked_order(
        account, order, age_hours=24.0, expire=lambda o, b, a: calls.append((o, b, a)), log=_LOG)

    assert result == washtrade.RETRY_EXPIRED
    assert calls == [(order, blocker, 24.0)]
    assert account.submits == []


def test_clear_market_entry_is_resubmitted_with_its_safeguard_stop():
    order = _locked_order(stop_price=95.0, txn_stop_loss=97.0)
    account = _FakeAccount(blocker=None)

    result = washtrade.retry_locked_order(account, order, age_hours=48.0, expire=_no_expire, log=_LOG)

    assert result == washtrade.RETRY_RESUBMITTED
    assert len(account.submits) == 1
    sub = account.submits[0]
    assert sub["status"] == OrderStatus.PENDING
    assert sub["is_closing_order"] is False
    assert sub["sl_price"] == entry_submit_stop(order, 95.0)
    assert sub["sl_price"] is not None
    assert get_instance(TradingOrder, order.id).status == OrderStatus.PENDING


def test_clear_opposite_side_order_is_resubmitted_as_closing_without_a_stop():
    order = _locked_order(side=OrderDirection.SELL, txn_side=OrderDirection.BUY, stop_price=95.0)
    account = _FakeAccount(blocker=None)

    result = washtrade.retry_locked_order(account, order, age_hours=1.0, expire=_no_expire, log=_LOG)

    assert result == washtrade.RETRY_RESUBMITTED
    assert account.submits[0]["is_closing_order"] is True
    assert account.submits[0]["sl_price"] is None


@pytest.mark.parametrize("comment", ["Partial close order (triggered by TP/SL cancel)", "closing position"])
def test_is_closing_order_reads_a_close_comment_on_a_transactionless_market_order(comment):
    order = TradingOrder(account_id=1, symbol="AAPL", quantity=1, side=OrderDirection.SELL,
                         order_type=OrderType.MARKET, status=OrderStatus.PENDING, comment=comment)
    assert washtrade.is_closing_order(order) is True


def test_expiry_reason_text():
    assert washtrade.washtrade_expiry_reason(_Blocker(), 48.0) == (
        "locked 48.0h (limit 24.0h) behind opposite-side order 9001 (sell_stop, still working); "
        "the entry signal is stale and this blocker may never clear")


# ---------------------------------------------------------------------------
# AccountInterface._find_opposing_working_order answers in BOTH stores: the live SQLite query
# (unchanged) and the backtest's in-memory book (where a raw select sees an empty table).
# ---------------------------------------------------------------------------
from itertools import count
from types import SimpleNamespace

from ba2_common.core import trade_store as ts
from ba2_common.core.interfaces.AccountInterface import AccountInterface

_acct_ids = count(88_000)


@pytest.fixture(params=["sqlite", "inmem"])
def store(request):
    if request.param == "inmem":
        with ts.inmem_trades():
            yield request.param
    else:
        yield request.param


def _scan(account_id, symbol, side, exclude_order_id=None):
    self_ = SimpleNamespace(id=account_id,
                            _WASHTRADE_BLOCKING_ORDER_TYPES=AccountInterface._WASHTRADE_BLOCKING_ORDER_TYPES)
    return AccountInterface._find_opposing_working_order(self_, symbol, side, exclude_order_id)


def _order(account_id, *, symbol="AAPL", side=OrderDirection.BUY, order_type=OrderType.MARKET,
           status=OrderStatus.NEW):
    return add_instance(TradingOrder(account_id=account_id, symbol=symbol, quantity=1, side=side,
                                     order_type=order_type, status=status))


def test_opposing_scan_finds_a_working_opposite_side_blocker(store):
    acct = next(_acct_ids)
    blocker_id = _order(acct)
    found = _scan(acct, "AAPL", OrderDirection.SELL)
    assert found is not None and found.id == blocker_id


def test_opposing_scan_applies_every_filter(store):
    acct = next(_acct_ids)
    _order(acct, symbol="MSFT")                                       # other symbol
    _order(acct, side=OrderDirection.SELL)                            # same side
    _order(acct, order_type=OrderType.BUY_LIMIT)                      # not a blocking type
    _order(acct, status=OrderStatus.WASHTRADE_LOCKED)                 # not working at the broker
    _order(acct, status=OrderStatus.FILLED)                           # terminal
    _order(next(_acct_ids))                                           # other account
    assert _scan(acct, "AAPL", OrderDirection.SELL) is None


def test_opposing_scan_skips_the_excluded_parent(store):
    acct = next(_acct_ids)
    parent_id = _order(acct)
    assert _scan(acct, "AAPL", OrderDirection.SELL, exclude_order_id=parent_id) is None
    other_id = _order(acct, order_type=OrderType.BUY_STOP)
    assert _scan(acct, "AAPL", OrderDirection.SELL, exclude_order_id=parent_id).id == other_id
