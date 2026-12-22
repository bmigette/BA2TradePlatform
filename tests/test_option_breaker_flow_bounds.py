"""Property test of ``option_breaker_flows``: random transfers, settlement delays, listing delays and market moves.

One pass a day. ``A`` is the account without its cash flows, ``F`` the flows settled so far: equity = A + F, and the
true peak in today's dollars is max(A) + F. The bounds are the ones the module states."""
import random
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from ba2_trade_platform.core import option_breaker_flows as flows

D0 = date(2026, 1, 1)
EPS = 1e-6


def simulate(moves, transfers):
    """Yields ``(day, peak, true peak, equity)``. ``transfers``: (amount, dated, settles, listed) as day numbers."""
    rows = [SimpleNamespace(external_id=f"t{i}", event_type="DEPOSIT" if n > 0 else "WITHDRAWAL", amount=n,
                            event_date=D0 + timedelta(days=dated)) for i, (n, dated, _s, _l) in enumerate(transfers)]
    result, peak, own, high = flows.FlowResult(0.0, [], {}), None, 100_000.0, 0.0
    for day, move in enumerate(moves):
        own += move
        high = max(high, own)
        settled = sum(n for n, _d, s, _l in transfers if s <= day)
        equity = own + settled
        if peak is None:
            peak = equity
        listed = [r for r, (_n, _d, _s, l) in zip(rows, transfers) if l <= day]
        result = flows.apply_transfers(days=result.days, counted=result.counted, transfers=listed,
                                       peak=max(peak, equity), equity=equity, today=D0 + timedelta(days=day))
        flows.checkpoint(result, equity=equity, today=D0 + timedelta(days=day))
        peak = max(result.peak, equity)
        yield day, peak, high + settled, equity


def random_transfer(rng, dated, size):
    amount = rng.choice([-1, 1]) * rng.uniform(*size)
    settles = dated + rng.randint(-4, 12)
    return amount, dated, settles, dated + rng.randint(0, 3)


@pytest.mark.parametrize("seed", range(100))
def test_the_peak_is_exact_once_a_clear_transfer_is_listed_and_settled(seed):
    rng = random.Random(seed)
    transfers = [random_transfer(rng, dated, (10_000, 60_000)) for dated in (12, 36, 60)]
    moves = [rng.uniform(-400, 400) for _ in range(80)]                  # at most 4% of the smallest transfer
    for day, peak, true, _equity in simulate(moves, transfers):
        if all(day >= max(s, l) or day < min(s, d) for _n, d, s, l in transfers):
            assert abs(peak - true) < EPS, (day, transfers)


@pytest.mark.parametrize("seed", range(300))
def test_the_error_stays_within_the_stated_bounds(seed):
    rng = random.Random(10_000 + seed)
    transfers = [random_transfer(rng, rng.randint(10, 55), (500, 60_000)) for _ in range(rng.randint(1, 5))]
    vol = rng.choice([300, 1_500, 6_000])
    moves = [rng.gauss(0, vol) for _ in range(75)]
    own = [100_000.0]
    for m in moves[1:]:
        own.append(own[-1] + m)
    own = [x + moves[0] for x in own]

    def low_allowance(day):
        total = 0.0
        for n, d, s, l in transfers:
            if day < min(s, d):
                continue
            if day <= max(d, s, l) + flows.SETTLE_DAYS:
                total += abs(n)
            else:
                window = own[max(0, d - flows.BEFORE_DAYS - 1): d + flows.KEEP_DAYS + 1]
                total += min(abs(n), 2 * (max(window) - min(window)))
        return total
    for day, peak, true, _equity in simulate(moves, transfers):
        assert true - peak <= low_allowance(day) + EPS, ("hidden", day, transfers)
        assert peak - true <= sum(abs(n) for n, d, s, _l in transfers if day >= min(s, d)) + EPS, ("high", day, transfers)


def last(moves, transfers):
    return list(simulate(moves, transfers))[-1]


def test_a_real_loss_is_not_taken_for_a_withdrawal_that_has_not_moved():
    """The review's case: 100, a withdrawal of 20 dated today, a real loss of 15."""
    moves = [0.0] * 10 + [-15_000.0]
    _day, peak, _true, equity = last(moves, [(-20_000.0, 10, 99, 10)])
    assert (peak, equity) == (100_000.0, 85_000.0)


def test_a_withdrawal_that_never_moves_the_equity_never_lowers_the_peak():
    for loss in (0.0, -15_000.0, -9_000.0):
        _day, peak, _true, _equity = last([0.0] * 10 + [loss] + [0.0] * 20, [(-20_000.0, 10, 999, 10)])
        assert peak == 100_000.0, loss


def test_a_deposit_dated_days_after_the_equity_rose_is_not_added_twice():
    for late in range(0, flows.BEFORE_DAYS + 1):
        for _day, peak, _true, _equity in simulate([0.0] * 40, [(20_000.0, 10 + late, 10, 10 + late)]):
            assert peak <= 120_000.0, late
        assert peak == 120_000.0


@pytest.mark.parametrize("lands", [6, 8, 10, 13])
def test_a_deposit_credited_late_never_raises_the_peak_before_it_lands(lands):
    """ACH over a weekend and a holiday: listed on day 12, in the equity much later, small moves meanwhile."""
    rng = random.Random(lands)
    moves = [0.0] * 12 + [rng.uniform(-900, 900) for _ in range(30)]
    for day, peak, true, _equity in simulate(moves, [(30_000.0, 12, 12 + lands, 12)]):
        assert abs(peak - true) < EPS, day


def test_a_deposit_hidden_by_a_loss_of_the_same_day_leaves_the_peak_alone():
    """The price of never raising the peak on a guess: a loss of more than half the deposit, on the very day it
    lands, is not seen (true peak 150,000)."""
    moves = [0.0] * 15 + [-45_000.0] + [0.0] * 25
    assert last(moves, [(50_000.0, 15, 15, 15)])[1:] == (105_000.0, 150_000.0, 105_000.0)


def test_a_withdrawal_debited_late_is_matched_when_it_leaves():
    _day, peak, true, _equity = last([0.0] * 40, [(-30_000.0, 12, 22, 12)])
    assert peak == true == 70_000.0


def test_opposite_transfers_of_one_day_cancel_out():
    _day, peak, _true, _equity = last([0.0] * 30, [(50_000.0, 12, 12, 12), (-50_000.0, 12, 12, 12)])
    assert peak == 100_000.0
