"""Wash-trade gate, the shared retry, the complex-order exemption and buying power on a SHARED book (multi-expert plan
2026-12-10, Task 13). Two members on SYN through the real engine; one expert sells the symbol while the other has a
buy working, exactly the live situation docs/WASHTRADE-LOCK.md describes. A single-expert book keeps the gate off and
buying power = cash (test 4's ``shared_book=False`` arm, and the classic tests in test_multi_expert_shared_symbol)."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
from ba2_common.core.types import (OrderDirection, OrderRecommendation, OrderStatus, OrderType, Recommendation,
                                   TransactionStatus)
from tests.backtest import _multi_expert_harness as H

DAYS = H.business_days(date(2024, 1, 2), 12)
START = datetime(DAYS[0].year, DAYS[0].month, DAYS[0].day)
FLAT = [100.0] * len(DAYS)
A_ID, B_ID = 401, 402


class _Stub(MarketExpertInterface):
    """BUY SYN on the first bar when ``buys``; HOLD everything else."""
    def __init__(self, id, ps, buys):
        super().__init__(id)
        self._ps, self._buys = ps, buys

    @classmethod
    def description(cls):
        return "washtrade stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        sym = getattr(self, "_gather_symbol", None)
        close = self._ps.close_at(sym, as_of) if sym else None
        buy = self._buys and sym == "SYN" and as_of.date() == DAYS[0] and close
        return Recommendation(signal=OrderRecommendation.BUY if buy else OrderRecommendation.HOLD, confidence=80.0,
                              current_price=float(close or 0.0), details="stub", expected_profit_percent=5.0)


def _members(b_buys=True):
    def m(iid, label, buys):
        return {"instance_id": iid, "label": label, "symbols": ["SYN"], "pct": 50.0, "reserve": 0.0, "priority": 1,
                "factory": lambda i, ps, _b=buys: _Stub(i, ps, _b),
                "settings": {"max_virtual_equity_per_instrument_percent": (100.0, "float")}}
    return [m(A_ID, "A", False), m(B_ID, "B", b_buys)]


def _utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _build(shared_book=True, last_day=2):
    """Run the engine through DAYS[last_day]: B bought SYN on day 0 (filled day 1) and holds it; A holds nothing."""
    end = datetime(DAYS[last_day].year, DAYS[last_day].month, DAYS[last_day].day)
    engine, account, ps, ctx = H.build(_members(), {"SYN": H.bar_rows(DAYS, FLAT)}, start=START, end=end,
                                       account_id=A_ID, shared_book=shared_book, multi_block=shared_book)
    engine.run()
    return engine, account, ps, ctx


def _at(engine, ps, d: date) -> datetime:
    as_of = _utc(d)
    ps.set_clock(as_of)
    engine._bust_price_cache()
    return as_of


def _a_txn(qty):
    from ba2_common.core.db import add_instance, get_instance
    from ba2_common.core.models import Transaction
    tid = add_instance(Transaction(symbol="SYN", quantity=qty, side=OrderDirection.BUY, open_price=100.0,
                                   status=TransactionStatus.WAITING, expert_id=A_ID,
                                   created_at=datetime.now(timezone.utc)))
    return get_instance(Transaction, tid)


def _order(txn, side, qty, order_type=OrderType.MARKET, **kw):
    from ba2_common.core.models import TradingOrder
    return TradingOrder(account_id=A_ID, symbol="SYN", quantity=qty, side=side, order_type=order_type,
                        status=OrderStatus.NEW, transaction_id=txn.id, comment="washtrade-test", **kw)


def _b_txn():
    from ba2_common.core.trade_store import transactions_where
    rows = [t for t in transactions_where(expert_id=B_ID, symbol="SYN") if t.status == TransactionStatus.OPENED]
    assert len(rows) == 1, rows
    return rows[0]


def _strip_brackets(txn):
    from ba2_common.core.db import update_instance
    txn.take_profit = txn.stop_loss = None
    update_instance(txn)


def _close_order(account, txn_id):
    from ba2_common.core.trade_store import orders_where
    rows = [o for o in orders_where(account_id=account.id, transaction_id=txn_id) if o.side == OrderDirection.SELL]
    assert len(rows) == 1, rows
    return rows[0]


def _kinds(engine, member_id):
    return [c["kind"] for c in engine.conflicts if c["instance_id"] == member_id]


def test_a_close_behind_another_members_buy_locks_then_is_resubmitted_by_the_shared_retry():
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    engine, account, ps, ctx = _build()
    try:
        b = _b_txn()
        b_qty = b.get_current_open_qty()
        _at(engine, ps, DAYS[2])
        # B's entry ruleset gave it a stop, which (Task 13b) rests as a SELL_STOP leg and would lock A's plain BUY
        # (test_another_members_resting_stop_locks_a_plain_entry); this test is about a WORKING buy, so B holds bare.
        _strip_brackets(b)
        a = _a_txn(10)
        account.submit_order(_order(a, OrderDirection.BUY, 10))
        res = account.close_transaction(b.id)
        assert res["success"], res
        close = _close_order(account, b.id)
        assert close.status == OrderStatus.WASHTRADE_LOCKED      # A's MARKET BUY is working: live's gate

        # The fill pass of this bar: A's BUY fills (next bar's open); the LOCKED close never fills; then the shared
        # retry finds the symbol clear and re-submits B's close.
        engine._fills_and_settlements(_at(engine, ps, DAYS[2]))
        assert get_instance(Transaction, a.id).status == TransactionStatus.OPENED
        assert account._positions["SYN"].qty == pytest.approx(b_qty + 10)   # B's shares not sold yet
        close = _close_order(account, b.id)
        assert close.status == OrderStatus.ACCEPTED and close.broker_order_id
        assert _kinds(engine, B_ID) == ["washtrade_locked", "washtrade_resubmitted"]
        assert engine.conflicts[0]["member"] == "B" and engine.conflicts[0]["symbol"] == "SYN"

        # One bar later B's close fills; A's position is untouched.
        engine._fills_and_settlements(_at(engine, ps, DAYS[3]))
        assert get_instance(Transaction, b.id).status == TransactionStatus.CLOSED
        assert get_instance(Transaction, a.id).status == TransactionStatus.OPENED
        assert account._positions["SYN"].qty == pytest.approx(10)
    finally:
        ctx.__exit__(None, None, None)


def test_an_entry_with_a_stop_behind_a_working_sell_goes_through_as_a_complex_order():
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    from ba2_common.core.washtrade import WASHTRADE_COMPLEX_SUBMIT_KEY as COMPLEX_SUBMIT_KEY
    engine, account, ps, ctx = _build()
    try:
        b = _b_txn()
        _at(engine, ps, DAYS[2])
        account.close_transaction(b.id)
        assert _close_order(account, b.id).status == OrderStatus.ACCEPTED   # nothing opposing: B's SELL is working
        a = _a_txn(10)
        entry = _order(a, OrderDirection.BUY, 10)
        account.submit_order(entry, sl_price=90.0)
        assert entry.status == OrderStatus.ACCEPTED                        # not locked
        assert COMPLEX_SUBMIT_KEY in (entry.data or {})
        assert get_instance(Transaction, a.id).stop_loss == pytest.approx(90.0)   # the simulated broker built the leg
    finally:
        ctx.__exit__(None, None, None)


def test_a_lock_behind_a_blocker_that_never_clears_expires_after_24_simulated_hours():
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    engine, account, ps, ctx = _build()
    try:
        b = _b_txn()
        _at(engine, ps, DAYS[2])
        # B's far protective stop: a working SELL_STOP that never triggers, and a wash-trade blocker.
        account.submit_order(_order(b, OrderDirection.SELL, b.get_current_open_qty(), OrderType.SELL_STOP,
                                    stop_price=10.0))
        a = _a_txn(10)
        entry = _order(a, OrderDirection.BUY, 10)
        account.submit_order(entry)
        assert entry.status == OrderStatus.WASHTRADE_LOCKED

        engine._fills_and_settlements(_at(engine, ps, DAYS[2]))      # first seen: age 0
        assert entry.status == OrderStatus.WASHTRADE_LOCKED
        assert _kinds(engine, A_ID) == ["washtrade_locked"]
        engine._fills_and_settlements(_at(engine, ps, DAYS[3]))      # 24 simulated hours later
        from ba2_common.core.trade_store import orders_where
        stored = [o for o in orders_where(account_id=account.id, transaction_id=a.id)]
        assert [o.status for o in stored] == [OrderStatus.CANCELED]
        assert get_instance(Transaction, a.id).status == TransactionStatus.FAILED
        assert _kinds(engine, A_ID) == ["washtrade_locked", "washtrade_expired"]
        assert account._positions["SYN"].qty == pytest.approx(b.get_current_open_qty())
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("shared_book, expected", [(True, 60_000.0), (False, 100_000.0)])
def test_buying_power_on_a_shared_book_is_cash_net_of_working_buys(shared_book, expected):
    members = _members(b_buys=False) if shared_book else _members()[:1]      # nobody buys
    engine, account, ps, ctx = H.build(members, {"SYN": H.bar_rows(DAYS, FLAT)}, start=START, end=START,
                                       account_id=A_ID, shared_book=shared_book, multi_block=shared_book)
    try:
        engine.run()                                                 # cash 100k, no order
        _at(engine, ps, DAYS[0])
        assert account.get_account_info().buying_power == pytest.approx(100_000.0)
        account.submit_order(_order(_a_txn(400), OrderDirection.BUY, 400))   # $40k at 100, not filled yet
        assert account.get_account_info().cash == pytest.approx(100_000.0)
        assert account.get_account_info().buying_power == pytest.approx(expected)
    finally:
        ctx.__exit__(None, None, None)


# ---------------------------------------------------------------------------------------------------------------------
# Task 13b (review fixes): resting TP/SL legs block as live, the bracket of a complex entry, lock age from creation.
# Live keeps a transaction's TP/SL as broker order rows (an SL is a plain SELL_STOP / BUY_STOP, a TP a SELL_LIMIT /
# BUY_LIMIT); another expert's resting stop is the most common real blocker (docs/WASHTRADE-LOCK.md, 2026-08-03 and
# 2026-09-22). The lean simulator keeps them on the transaction, so a shared book shows them to the finder as
# ``RestingBracketLeg``s under live's predicates (only MARKET/BUY_STOP/SELL_STOP block).
# ---------------------------------------------------------------------------------------------------------------------
LONG, SHORT = OrderDirection.BUY, OrderDirection.SELL
#: side -> (far stop that never triggers, the member's stop crossed on DAYS[4], its take-profit, DAYS[4]'s close)
_LEVELS = {LONG: (80.0, 90.0, 120.0, 86.0), SHORT: (120.0, 110.0, 80.0, 114.0)}
_STOP_TYPE = {LONG: OrderType.SELL_STOP, SHORT: OrderType.BUY_STOP}
_CLOSE_SIDE = {LONG: OrderDirection.SELL, SHORT: OrderDirection.BUY}


def _world(closes=None, shared_book=True):
    """A shared book on SYN where nobody trades by itself; positions are opened by hand (``_hold``)."""
    members = _members(b_buys=False) if shared_book else _members(b_buys=False)[:1]
    engine, account, ps, ctx = H.build(members, {"SYN": H.bar_rows(DAYS, closes or FLAT)}, start=START, end=START,
                                       account_id=A_ID, shared_book=shared_book, multi_block=shared_book)
    engine.run()
    return engine, account, ps, ctx


def _crash_on(side):
    """FLAT, then DAYS[4] closes through the member stop of a ``side`` position (not through the far stop)."""
    closes = list(FLAT)
    closes[4:] = [_LEVELS[side][3]] * (len(DAYS) - 4)
    return closes


def _txn(expert_id, side, qty):
    from ba2_common.core.db import add_instance, get_instance
    from ba2_common.core.models import Transaction
    tid = add_instance(Transaction(symbol="SYN", quantity=qty, side=side, open_price=100.0,
                                   status=TransactionStatus.WAITING, expert_id=expert_id,
                                   created_at=datetime.now(timezone.utc)))
    return get_instance(Transaction, tid)


def _hold(engine, account, ps, day, expert_id, side, qty, tp=None, sl=None):
    """An OPENED ``side`` position of ``expert_id``: an entry with nothing opposing on DAYS[day], filled by that bar's
    fill pass, then its TP/SL recorded as the manage pass records them (``adjust_tp_sl``)."""
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    _at(engine, ps, DAYS[day])
    t = _txn(expert_id, side, qty)
    entry = _order(t, side, qty)
    account.submit_order(entry)
    assert entry.status == OrderStatus.ACCEPTED
    engine._fills_and_settlements(_at(engine, ps, DAYS[day]))
    t = get_instance(Transaction, t.id)
    assert t.status == TransactionStatus.OPENED
    if tp or sl:
        account.adjust_tp_sl(t, tp, sl, source="test")
    return get_instance(Transaction, t.id), entry


def _bracket_closes(account, txn_id):
    from ba2_common.core.trade_store import orders_where
    return [o for o in orders_where(account_id=account.id, transaction_id=txn_id) if "-OCO-" in (o.comment or "")]


def _passes(engine, ps, first, last):
    for d in DAYS[first:last + 1]:
        engine._fills_and_settlements(_at(engine, ps, d))


@pytest.mark.parametrize("side", [LONG, SHORT], ids=["long", "short"])
def test_another_members_resting_stop_locks_a_plain_entry(side):
    from app.services.backtest.backtest_account import RestingBracketLeg
    engine, account, ps, ctx = _world()
    try:
        far_sl = _LEVELS[side][0]
        b, _ = _hold(engine, account, ps, 0, B_ID, side, 10, sl=far_sl)
        _at(engine, ps, DAYS[1])
        blocker = account._find_opposing_working_order("SYN", side)
        assert isinstance(blocker, RestingBracketLeg)
        assert (blocker.order_type, blocker.side, blocker.transaction_id, blocker.stop_price) == (
            _STOP_TYPE[side], _CLOSE_SIDE[side], b.id, far_sl)
        assert blocker.id == f"bracket-SL:txn{b.id}"

        entry = _order(_txn(A_ID, side, 10), side, 10)
        account.submit_order(entry)                                  # no TP/SL: cannot form a complex order
        assert entry.status == OrderStatus.WASHTRADE_LOCKED
        engine._fills_and_settlements(_at(engine, ps, DAYS[1]))
        assert entry.status == OrderStatus.WASHTRADE_LOCKED          # B's stop rests for the whole position's life
        assert _kinds(engine, A_ID) == ["washtrade_locked"]
    finally:
        ctx.__exit__(None, None, None)


def test_a_resting_take_profit_alone_never_blocks():
    """Live's type filter: a lone TP is a SELL_LIMIT, and a limit order does not trigger the broker's check."""
    engine, account, ps, ctx = _world()
    try:
        _hold(engine, account, ps, 0, B_ID, LONG, 10, tp=120.0)
        _at(engine, ps, DAYS[1])
        assert [leg.order_type for leg in account.resting_bracket_legs("SYN")] == [OrderType.SELL_LIMIT]
        assert account._find_opposing_working_order("SYN", LONG) is None
        entry = _order(_txn(A_ID, LONG, 10), LONG, 10)
        account.submit_order(entry)
        assert entry.status == OrderStatus.ACCEPTED
    finally:
        ctx.__exit__(None, None, None)


def test_a_closing_transaction_has_no_resting_legs():
    """Live's close_transaction cancels the legs before it sends the close; the transaction is CLOSING from then."""
    engine, account, ps, ctx = _world()
    try:
        b, _ = _hold(engine, account, ps, 0, B_ID, LONG, 10, tp=120.0, sl=80.0)
        _at(engine, ps, DAYS[1])
        assert len(account.resting_bracket_legs("SYN")) == 2
        assert account.close_transaction(b.id)["success"]
        assert account.resting_bracket_legs("SYN") == []
        assert _close_order(account, b.id).status == OrderStatus.ACCEPTED
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("side", [LONG, SHORT], ids=["long", "short"])
def test_an_entry_with_tp_sl_behind_another_members_stop_is_complex_and_its_bracket_closes_its_side(side):
    """Task 13b fix 1 + the Task 4b interplay: the complex entry's TP/SL are written by ``adjust_tp_sl(source=
    "complex_submit")`` before the fill, and the bracket pass then closes it on the transaction's side without a
    ``BracketSideMismatch`` (raised on a shared book); the other member's position is untouched."""
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    from ba2_common.core.washtrade import complex_submit_record
    far_sl, sl, tp, _ = _LEVELS[side]
    engine, account, ps, ctx = _world(_crash_on(side))
    try:
        b, _ = _hold(engine, account, ps, 0, B_ID, side, 10, sl=far_sl)
        _at(engine, ps, DAYS[1])
        a = _txn(A_ID, side, 10)
        entry = _order(a, side, 10)
        account.submit_order(entry, tp_price=tp, sl_price=sl)
        assert entry.status == OrderStatus.ACCEPTED                  # not locked: sent as a bracket
        stamp = complex_submit_record(entry)
        assert stamp["blocker_order_id"] == f"bracket-SL:txn{b.id}"
        assert stamp["blocker_order_type"] == _STOP_TYPE[side].value
        a = get_instance(Transaction, a.id)
        assert (a.take_profit, a.stop_loss) == (pytest.approx(tp), pytest.approx(sl))

        _passes(engine, ps, 1, 3)                                    # fills on DAYS[2]; DAYS[4] crosses A's stop
        a = get_instance(Transaction, a.id)
        assert a.status == TransactionStatus.CLOSED
        (close,) = _bracket_closes(account, a.id)
        assert (close.side, close.order_type, close.status) == (_CLOSE_SIDE[side], _STOP_TYPE[side],
                                                                OrderStatus.FILLED)
        assert close.filled_qty == pytest.approx(10) and close.depends_on_order == entry.id
        assert get_instance(Transaction, b.id).status == TransactionStatus.OPENED
        assert account._positions["SYN"].qty == pytest.approx(10 if side == LONG else -10)
    finally:
        ctx.__exit__(None, None, None)


@pytest.mark.parametrize("side", [LONG, SHORT], ids=["long", "short"])
def test_a_top_up_behind_its_own_stop_is_complex_and_the_bracket_closes_the_whole_position(side):
    """Live (2026-11-16 SOLS/VRT, 4a28bd16): the broker nets one position, so a top-up is blocked by its OWN resting
    stop and goes out as a complex order (OTO) because it carries a stop. The top-up is not the transaction's
    opener: the bracket still keys on the opener and closes the whole net (opener + top-up) on the declared side."""
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    from ba2_common.core.washtrade import complex_submit_record
    _, sl, _, _ = _LEVELS[side]
    tighter = sl + 1.0 if side == LONG else sl - 1.0
    engine, account, ps, ctx = _world(_crash_on(side))
    try:
        a, opener = _hold(engine, account, ps, 0, A_ID, side, 10, sl=sl)
        _at(engine, ps, DAYS[1])
        top_up = _order(a, side, 5)
        account.submit_order(top_up, sl_price=tighter)
        assert top_up.status == OrderStatus.ACCEPTED                 # not locked by its own stop
        assert complex_submit_record(top_up)["blocker_order_id"] == f"bracket-SL:txn{a.id}"
        assert get_instance(Transaction, a.id).stop_loss == pytest.approx(tighter)

        engine._fills_and_settlements(_at(engine, ps, DAYS[1]))      # the top-up fills on DAYS[2]
        a = get_instance(Transaction, a.id)
        assert a.status == TransactionStatus.OPENED
        entry, net = account._bracket_entry_and_net(a.id)
        assert entry.id == opener.id and net == pytest.approx(15 if side == LONG else -15)

        _passes(engine, ps, 2, 3)                                    # DAYS[4] crosses the (tighter) stop
        assert get_instance(Transaction, a.id).status == TransactionStatus.CLOSED
        (close,) = _bracket_closes(account, a.id)
        assert (close.side, close.order_type, close.depends_on_order) == (_CLOSE_SIDE[side], _STOP_TYPE[side],
                                                                          opener.id)
        assert close.filled_qty == pytest.approx(15) and close.stop_price == pytest.approx(tighter)
        assert account._positions["SYN"].qty == pytest.approx(0)
    finally:
        ctx.__exit__(None, None, None)


def test_a_plain_top_up_is_locked_behind_its_own_stop_as_live():
    """No TP/SL: no complex order can be formed, so live locks it (the transaction's own stop is not excused; only a
    dependent leg's own PARENT is, through ``exclude_order_id``)."""
    engine, account, ps, ctx = _world()
    try:
        a, _ = _hold(engine, account, ps, 0, A_ID, LONG, 10, sl=80.0)
        _at(engine, ps, DAYS[1])
        top_up = _order(a, LONG, 5)
        account.submit_order(top_up)
        assert top_up.status == OrderStatus.WASHTRADE_LOCKED
    finally:
        ctx.__exit__(None, None, None)


def test_a_single_expert_book_never_sees_resting_legs():
    engine, account, ps, ctx = _world(shared_book=False)
    try:
        a, _ = _hold(engine, account, ps, 0, A_ID, LONG, 10, sl=80.0)
        _at(engine, ps, DAYS[1])
        assert account._find_opposing_working_order("SYN", LONG) is None    # live's answer: no order rows
        top_up = _order(a, LONG, 5)
        account.submit_order(top_up)
        assert top_up.status == OrderStatus.ACCEPTED                          # the gate is off
    finally:
        ctx.__exit__(None, None, None)


def test_lock_age_counts_from_creation_not_from_the_first_retry_pass():
    """Live ages a lock from the order's ``created_at`` (24 h); the backtest from its SIMULATED creation. An order
    locked on DAYS[1] whose first retry pass is DAYS[2] is already 24 h old there and expires."""
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import Transaction
    engine, account, ps, ctx = _world()
    try:
        _hold(engine, account, ps, 0, B_ID, LONG, 10, sl=10.0)
        _at(engine, ps, DAYS[1])
        a = _txn(A_ID, LONG, 10)
        entry = _order(a, LONG, 10)
        account.submit_order(entry)
        assert entry.status == OrderStatus.WASHTRADE_LOCKED
        assert account.order_sim_created_at(entry) == _utc(DAYS[1])
        engine._fills_and_settlements(_at(engine, ps, DAYS[2]))
        assert entry.status == OrderStatus.CANCELED
        assert get_instance(Transaction, a.id).status == TransactionStatus.FAILED
        assert _kinds(engine, A_ID) == ["washtrade_locked", "washtrade_expired"]
    finally:
        ctx.__exit__(None, None, None)


def test_lock_seen_is_pruned_to_the_current_locked_set():
    engine, account, ps, ctx = _world()
    try:
        _hold(engine, account, ps, 0, B_ID, LONG, 10, sl=10.0)
        _at(engine, ps, DAYS[1])
        entry = _order(_txn(A_ID, LONG, 10), LONG, 10)
        account.submit_order(entry)
        engine._fills_and_settlements(_at(engine, ps, DAYS[1]))
        assert engine._lock_seen == {entry.id}
        account.cancel_order(str(entry.id))                          # cancelled outside the retry (e.g. by a rule)
        engine._fills_and_settlements(_at(engine, ps, DAYS[1]))
        assert engine._lock_seen == set()
    finally:
        ctx.__exit__(None, None, None)
