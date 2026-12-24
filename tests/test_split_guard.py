"""No sale and no stop order because of a stock split.

Dev 8080, SNDK transaction 465, 2026-11-20: bought at 1119.99 with a stop at 632.98, 8-for-1 split, 89.67 at the open -- above
the same stop on the new basis (79.12). The stop resting at the broker sold the share; the refresh sweeps would have done the
same a moment later, since nothing in the live app rescales a transaction for a split.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ba2_trade_platform.core import allocator_split_basis as sb
from ba2_trade_platform.core import split_guard
from ba2_trade_platform.core.db import update_instance
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from ba2_trade_platform.services import split_calendar_store as store
from tests.factories import create_account_definition, create_trading_order, create_transaction

pytestmark = pytest.mark.usefixtures("reset_test_db")
NOW = datetime.now(timezone.utc)
TODAY = sb.trading_day(NOW)


class Calendar:
    """``stored``: what the on-disk calendar knows (None = never read). ``live``: what FMP answers, or an exception."""

    def __init__(self):
        self.stored, self.live, self.asked = [], [], 0

    def split_inputs(self, symbols, *, reload=True):
        if self.stored is None:
            return store.SplitInputs({}, {}, {}, tuple(symbols))
        return store.SplitInputs({s: [d for d, _ in self.stored] for s in symbols}, {}, {s: NOW for s in symbols}, ())

    def fetch(self, symbol):
        self.asked += 1
        if isinstance(self.live, Exception):
            raise self.live
        return list(self.live)

    def split(self, days_ago, ratio):
        self.stored = self.live = [(TODAY - timedelta(days=days_ago), ratio)]


@pytest.fixture
def calendar(monkeypatch):
    c = Calendar()
    monkeypatch.setattr(store, "split_inputs", c.split_inputs)
    monkeypatch.setattr(store, "queue_due", lambda symbols: 0)
    monkeypatch.setattr(sb, "_fetch", c.fetch)
    sb._FAILED_AT.clear()
    sb._ANSWERS.clear()
    return c


def position(*, bought_days_ago=18, qty=1.0, cost=1119.99, stop=632.98, take_profit=None, **kw):
    """SNDK as the app knows it; returns the account definition's id and the transaction."""
    definition = create_account_definition()
    then = NOW - timedelta(days=bought_days_ago)
    txn = create_transaction(symbol="SNDK", side=OrderDirection.BUY, quantity=qty, open_price=cost, stop_loss=stop,
                             take_profit=take_profit, status=TransactionStatus.OPENED, **kw)
    txn.open_date = then
    update_instance(txn)
    create_trading_order(account_id=definition.id, transaction_id=txn.id, symbol="SNDK", side=OrderDirection.BUY, quantity=qty,
                         order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=qty, open_price=cost,
                         broker_order_id="b", created_at=then)
    return SimpleNamespace(id=definition.id), txn


def hold(account, txn, price, held=1.0, avg=1119.99):
    book = None if held is None else [SimpleNamespace(symbol="SNDK", qty=held, avg_entry_price=avg)]
    return split_guard.hold_reason(account, txn, price=price, positions=lambda: book)


def test_the_sndk_morning_is_held(calendar):
    account, txn = position()
    calendar.split(0, 8.0)
    reason = hold(account, txn, 89.67)                         # the broker has not booked the split yet
    assert "SNDK" in reason and "632.98" in reason and "split" in reason


def test_a_split_the_broker_has_booked_is_held_too(calendar):
    account, txn = position()
    calendar.split(4, 8.0)
    assert hold(account, txn, 89.67, held=8.0, avg=140.0)


def test_a_booked_split_the_calendar_does_not_list_is_held(calendar):
    account, txn = position()
    assert "did not come from a trade" in hold(account, txn, 89.67, held=8.0, avg=140.0)


def test_a_reverse_split_is_held(calendar):
    account, txn = position(qty=100.0, cost=10.0, stop=8.0, take_profit=13.0)
    calendar.split(1, 0.1)
    assert hold(account, txn, 100.0, held=10.0, avg=100.0)


def test_a_plain_crash_is_not_a_split(calendar):
    """An emergency close goes out, whatever the size of the fall, as soon as the calendar says there was no split."""
    account, txn = position()
    assert hold(account, txn, 600.0) is None and calendar.asked == 0      # the stored calendar answers: no request
    assert hold(account, txn, 90.0) is None and calendar.asked == 1       # split-like: asked once, live


@pytest.fixture
def fmp_down(calendar):
    calendar.stored, calendar.live = None, RuntimeError("FMP is down")


def test_without_a_calendar_an_unchanged_book_means_a_crash(fmp_down):
    """A real fall of 40 % must not wait for FMP."""
    account, txn = position()
    assert hold(account, txn, 90.0) is None


def test_without_a_calendar_both_figures_moved_by_one_ratio_mean_a_split(fmp_down):
    """SNDK, 2026-11-20: Alpaca already showed the 8 shares that morning."""
    account, txn = position()
    assert hold(account, txn, 90.0, held=8.0, avg=140.0)


def test_without_a_calendar_several_positions_are_compared_as_a_sum(fmp_down):
    account, txn = position(qty=2.0, cost=1000.0)
    other = create_transaction(symbol="SNDK", side=OrderDirection.BUY, quantity=6.0, open_price=1200.0, stop_loss=600.0,
                               status=TransactionStatus.OPENED)
    create_trading_order(account_id=account.id, transaction_id=other.id, symbol="SNDK", side=OrderDirection.BUY, quantity=6.0,
                         order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=6.0, broker_order_id="b2")
    assert hold(account, txn, 90.0, held=8.0, avg=1150.0) is None
    assert hold(account, txn, 90.0, held=64.0, avg=1150.0 / 8)


def test_shares_bought_by_hand_do_not_make_a_crash_a_split(fmp_down):
    """A split always moves the average price."""
    account, txn = position()
    assert hold(account, txn, 90.0, held=3.0, avg=1100.0) is None


@pytest.fixture
def clock(monkeypatch):
    """The market opens at 14:30 UTC today; ``set(minutes)`` = that long after the open."""
    c = SimpleNamespace(open=NOW.replace(hour=14, minute=30, second=0, microsecond=0))
    c.now = c.open
    c.set = lambda minutes: setattr(c, "now", c.open + timedelta(minutes=minutes))
    monkeypatch.setattr(split_guard, "_now", lambda: c.now)
    monkeypatch.setattr("ba2_common.core.market_calendar.nyse_regular_sessions",
                        lambda a, b: [(c.open - timedelta(days=1), c.open - timedelta(days=1) + timedelta(hours=6.5)),
                                      (c.open, c.open + timedelta(hours=6.5))])
    monkeypatch.setattr(split_guard, "_UNDECIDED_SINCE", {})
    return c


def test_with_nothing_readable_it_holds_one_hour_of_market_time_then_acts_with_an_error(fmp_down, clock, monkeypatch):
    said = []
    monkeypatch.setattr(split_guard.logger, "error", lambda m, *a, **k: said.append(str(m)))
    account, txn = position()
    clock.set(-14 * 60)                                         # noticed the evening before, after the close
    assert "one hour" in hold(account, txn, 90.0, held=None)
    for minutes in (0, 25, 50, 59):
        clock.set(minutes)
        assert hold(account, txn, 90.0, held=None)
    assert not any("acted on" in m for m in said)
    clock.set(61)
    assert hold(account, txn, 90.0, held=None) is None
    assert any("acted on" in m and "SNDK" in m for m in said)


def test_the_hour_starts_again_after_an_answer(fmp_down, clock):
    account, txn = position()
    assert hold(account, txn, 90.0, held=None)
    clock.set(40)
    assert hold(account, txn, 90.0) is None                     # the broker answers: decided on that
    clock.set(65)
    assert hold(account, txn, 90.0, held=None)


def test_an_older_episode_does_not_use_up_the_hour(fmp_down, clock):
    """Nobody asks while the price is above the stop; a breach later in the day is a new question."""
    account, txn = position()
    assert hold(account, txn, 90.0, held=None)
    clock.set(200)
    assert hold(account, txn, 90.0, held=None)
    clock.set(225)
    assert hold(account, txn, 90.0, held=None)
    clock.set(250)
    assert hold(account, txn, 90.0, held=None)
    clock.set(265)
    assert hold(account, txn, 90.0, held=None) is None


def test_an_average_price_that_moved_alone_is_undecided_too(fmp_down, clock):
    """Half sold by hand, then 2-for-1: the share count is back where it was."""
    account, txn = position(qty=10.0, cost=100.0, stop=80.0)
    assert hold(account, txn, 45.0, held=10.0, avg=50.0)
    clock.set(29)
    assert hold(account, txn, 45.0, held=10.0, avg=50.0)
    clock.set(58)
    assert hold(account, txn, 45.0, held=10.0, avg=50.0)
    clock.set(61)
    assert hold(account, txn, 45.0, held=10.0, avg=50.0) is None


def test_an_ordinary_breach_is_not_held_up_by_fmp(fmp_down, clock):
    account, txn = position()
    assert hold(account, txn, 600.0) is None and hold(account, txn, 600.0, held=None) is None


def test_a_symbol_never_looked_up_is_looked_up_before_a_sale(calendar):
    account, txn = position()
    calendar.stored, calendar.live = None, [(TODAY, 1.5)]       # 3-for-2: not split-like from the price alone
    assert hold(account, txn, 600.0) and calendar.asked == 1


def test_a_split_before_the_entry_or_before_the_last_change_of_the_level_is_history(calendar):
    account, txn = position(bought_days_ago=3)
    calendar.split(5, 8.0)
    assert hold(account, txn, 600.0) is None

    account, txn = position(bought_days_ago=30, stop=79.0, meta_data={"exit_levels_set_at": {"sl": NOW.isoformat()}})
    assert hold(account, txn, 70.0, held=8.0, avg=140.0) is None


def test_a_level_that_was_not_set_again_keeps_the_hold(calendar):
    account, txn = position(take_profit=1500.0, meta_data={"exit_levels_set_at": {"sl": NOW.isoformat()}})
    calendar.split(2, 8.0)
    assert hold(account, txn, 70.0, held=8.0, avg=140.0)


def test_a_stock_dividend_of_one_percent_changes_nothing(calendar):
    account, txn = position()
    calendar.split(1, 1.0106)                                   # SCCO, 2026-11-03
    assert hold(account, txn, 600.0) is None


def test_a_listed_split_that_never_happened_stops_holding(calendar):
    """The broker still shows our shares at our price a week later."""
    account, txn = position()
    calendar.split(8, 8.0)
    assert hold(account, txn, 600.0) is None
    calendar.split(0, 8.0)
    sb._ANSWERS.clear()
    assert hold(account, txn, 600.0)                            # on the day itself nothing is concluded


def test_shares_bought_outside_the_app_are_not_a_split(calendar):
    account, txn = position()
    assert hold(account, txn, 600.0, held=3.0, avg=1100.0) is None


def test_an_unreadable_book_leaves_the_calendar_to_decide(calendar):
    account, txn = position()
    assert hold(account, txn, 600.0, held=None) is None
    calendar.split(0, 8.0)
    sb._ANSWERS.clear()
    assert hold(account, txn, 89.67, held=None)
