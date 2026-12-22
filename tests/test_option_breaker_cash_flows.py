"""The option breaker measures the whole account's equity: cash the owner moves is neither a loss nor a recovery."""
from datetime import date, timedelta

import pytest

from ba2_common.core import OptionRiskManagement as rm
from ba2_common.core.account_types import CashTransfer
from ba2_common.core.option_book import BreakerState
from ba2_trade_platform.core import option_breaker_store as store_module

pytestmark = pytest.mark.usefixtures("reset_test_db")
EXPERT_ID = 7
D0 = date(2026, 12, 1)


class _Expert:
    def get_setting_with_interface_default(self, name, log_warning=True):
        return 20.0


class _Account:
    id = 1

    def __init__(self):
        self.equity, self.transfers, self.reads, self.fails = 100_000.0, [], 0, False

    def true_equity(self):
        return self.equity

    def get_cash_transfers_strict(self, start_date=None, end_date=None):
        self.reads += 1
        if self.fails:
            raise RuntimeError("HTTP 500")
        return [t for t in self.transfers if t.event_date >= start_date]


class World:
    def __init__(self, monkeypatch):
        self.account, self.today, self.errors = _Account(), D0, []
        monkeypatch.setattr(store_module, "_today", lambda: self.today)
        monkeypatch.setattr(rm.logger, "error", lambda m, *a, **k: self.errors.append(str(m)))

    def on(self, day, equity, passes=1):
        """One day's passes at ``equity``."""
        self.today = D0 + timedelta(days=day)
        self.account.equity = equity
        for _ in range(passes):
            state = rm.update_sleeve_breaker(expert=_Expert(), account=self.account, expert_instance_id=EXPERT_ID)
        return state

    def lists(self, day, amount, tid=None, kind=None):
        self.account.transfers.append(CashTransfer(
            tid or f"t{len(self.account.transfers)}", D0 + timedelta(days=day),
            kind or ("DEPOSIT" if amount > 0 else "WITHDRAWAL"), amount))


@pytest.fixture
def world(monkeypatch):
    previous = rm.set_breaker_store(store_module.DbBreakerStore())
    rm.reset_breaker_states()
    yield World(monkeypatch)
    rm.set_breaker_store(previous)
    rm.reset_breaker_states()


def test_a_withdrawal_does_not_trip_and_is_counted_once_across_restarts(world):
    world.on(0, 100_000.0)
    world.lists(1, -30_000.0)
    assert not world.on(1, 70_000.0, passes=3).halted
    rm.reset_breaker_states()                                            # a restart
    state = world.on(2, 70_000.0, passes=2)
    assert (state.halted, state.peak_equity) == (False, 70_000.0)
    assert world.on(3, 57_000.0).halted is False                         # 18.6% below the shifted peak
    assert world.on(3, 55_000.0).tripped                                 # a real 21%


def test_a_real_loss_trips_and_does_not_suggest_a_withdrawal(world):
    """The text would lead the operator to ``--forget`` a real trip."""
    world.on(0, 100_000.0)
    assert world.on(1, 79_000.0).tripped
    assert world.errors == []


@pytest.mark.parametrize("why", ["unreadable", "no strict read", "waiting"])
def test_a_trip_that_may_be_a_withdrawal_says_so_and_how_to_clear_it(world, monkeypatch, why):
    world.on(0, 100_000.0)
    if why == "unreadable":
        world.account.fails = True
    elif why == "waiting":
        world.lists(1, -5_000.0)
    else:
        monkeypatch.delattr(_Account, "get_cash_transfers_strict")
    assert world.on(1, 70_000.0).tripped
    message, = world.errors
    assert "withdrawal could not be ruled out" in message and "option_breaker.py" in message and "--forget" in message
    assert ("withdrawal 5,000.00 of 2026-12-02" if why == "waiting" else "could not be read") in message


def test_a_withdrawal_never_matched_is_named_with_its_remedy(world, monkeypatch):
    warned = []
    monkeypatch.setattr(store_module.logger, "warning", lambda m, *a, **k: warned.append(str(m)))
    world.on(0, 100_000.0)
    world.lists(1, -10_000.0)
    for day in range(1, 8):
        world.on(day, 100_000.0)
    message = next(m for m in warned if "never seen" in m)
    assert "withdrawal 10,000.00" in message and "option_breaker.py" in message and "--forget" in message
    assert world.errors == []
    assert world.on(9, 75_000.0).tripped                    # debited late, on a day that also lost 15,000
    trip, = world.errors
    assert "could not be ruled out" in trip and "withdrawal 10,000.00" in trip and "--forget" in trip


def test_a_deposit_not_landed_yet_is_no_reason_to_doubt_a_fall(world):
    world.on(0, 100_000.0)
    world.lists(1, 10_000.0)
    assert world.on(1, 75_000.0).tripped and world.errors == []


def test_a_dividend_is_a_return_not_a_transfer(world):
    world.on(0, 100_000.0)
    world.lists(1, 30_000.0, kind="DIVIDEND")
    assert world.on(1, 130_000.0).peak_equity == 130_000.0
    assert world.on(2, 130_000.0).peak_equity == 130_000.0


def test_a_deposit_does_not_hide_a_drawdown(world):
    world.on(0, 100_000.0)
    world.on(1, 85_000.0)                                                # -15%
    world.lists(2, 50_000.0)
    state = world.on(2, 135_000.0)                                       # above the old peak, still -10% in truth
    assert (state.halted, state.peak_equity) == (False, 150_000.0)
    assert world.on(3, 118_000.0).tripped                                # -21% from 150,000; -13% from 135,000


def test_a_deposit_at_the_peak_is_not_counted_on_top_of_the_ratchet(world):
    world.on(0, 100_000.0)
    world.on(1, 150_000.0)                                               # the money is there, not listed yet
    world.lists(1, 50_000.0)
    for day in range(2, 9):
        state = world.on(day, 150_000.0)
        assert (state.halted, state.peak_equity) == (False, 150_000.0)


@pytest.mark.parametrize("listed,moved", [(1, 3), (3, 2), (2, 2)])
@pytest.mark.parametrize("amount", [-30_000.0, 50_000.0])
def test_the_listing_day_and_the_day_the_money_moves_may_differ(world, listed, moved, amount):
    world.on(0, 100_000.0)
    for day in range(1, 10):
        if day == listed:
            world.lists(listed if amount > 0 or listed <= moved else moved, amount)
        state = world.on(day, 100_000.0 + (amount if day >= moved else 0.0), passes=2)
        if not (amount < 0 and listed > moved):
            assert not state.halted, day
    if not (amount < 0 and listed > moved):
        assert state.peak_equity == 100_000.0 + amount


def test_a_withdrawal_listed_after_it_tripped_lifts_the_stand_down_by_itself(world):
    world.on(0, 100_000.0)
    assert world.on(1, 70_000.0).tripped                                 # not listed yet: as before
    world.lists(1, -30_000.0)
    state = world.on(2, 70_000.0)
    assert (state.halted, state.peak_equity) == (False, 70_000.0)


def test_a_deposit_does_not_lift_a_stand_down(world):
    world.on(0, 100_000.0)
    assert world.on(1, 75_000.0).tripped
    world.lists(1, 25_000.0)
    assert world.on(1, 100_000.0).halted, "75,000 of its own money is still 25% down"
    assert rm.get_breaker_state(EXPERT_ID).peak_equity == 125_000.0


def test_two_transfers_the_same_day(world):
    world.on(0, 100_000.0)
    world.lists(1, -20_000.0, "a"), world.lists(1, -20_000.0, "b")
    state = world.on(1, 60_000.0)
    assert (state.halted, state.peak_equity) == (False, 60_000.0)


def test_a_listed_withdrawal_much_larger_than_the_fall_does_not_excuse_a_loss(world):
    world.on(0, 100_000.0)
    world.lists(1, -60_000.0)                                            # listed, the money has not left yet
    assert world.on(1, 78_000.0).tripped


def test_the_broker_is_asked_once_a_day_and_when_it_decides(world):
    world.on(0, 100_000.0, passes=5)
    assert world.account.reads == 0, "the first checkpoint has nothing to ask about"
    world.on(1, 99_000.0, passes=5)
    assert world.account.reads == 1
    world.on(1, 79_000.0)
    assert world.account.reads == 2


def test_a_failed_write_changes_nothing_and_is_not_half_counted(world, monkeypatch):
    world.on(0, 100_000.0)
    world.lists(1, -10_000.0)
    with monkeypatch.context() as m:
        m.setattr(store_module.DbBreakerStore, "_write",
                  lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
        assert world.on(1, 90_000.0).peak_equity == 100_000.0
    assert world.on(1, 90_000.0).peak_equity == 90_000.0
    assert world.on(2, 90_000.0).peak_equity == 90_000.0


def test_an_operator_rearm_keeps_the_checkpoints(world):
    world.on(0, 100_000.0), world.on(1, 79_000.0)
    rm.rearm_breaker(EXPERT_ID)
    row = store_module._row(EXPERT_ID)
    assert [d["day"] for d in row.value_json["days"]] == ["2026-12-01", "2026-12-02"]


def test_a_backtest_never_asks_for_transfers(world, monkeypatch):
    from ba2_common.core import trade_store
    monkeypatch.setattr(trade_store, "inmem_trades_active", lambda: True)
    monkeypatch.setattr(store_module.DbBreakerStore, "adjust_for_cash_flows",
                        lambda *a, **k: pytest.fail("the backtest reached the store"))
    world.lists(1, -30_000.0)
    world.on(0, 100_000.0)
    assert world.on(1, 70_000.0) == BreakerState(100_000.0, True, True, rm.get_breaker_state(EXPERT_ID).detail)
    assert world.account.reads == 0 and world.errors == []
    rm.reset_thread_state()
