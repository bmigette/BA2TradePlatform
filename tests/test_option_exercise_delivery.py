"""LIVE: the stock an option EXERCISE or ASSIGNMENT delivers is booked, netted and liquidated.

THE GAP (BT/live parity). The backtest never exercises a long option (an ITM long is cash-settled
at intrinsic, no shares) and liquidates the stock an assignment delivers at the next bar's open
unless ``hold_assigned_stock`` says hold. Live, Alpaca really exercises ITM longs (OPEXC) and
assigns ITM shorts (OPASN). Before this fix:

  * OPEXC only closed the option leg; the delivered shares were never booked or sold (200 GILD
    shares from a 2026-11-20 call exercise sat unmanaged for a month);
  * OPASN of a short call with no held long only logged "cover by hand"; the short stock was
    unmanaged.

AFTER: every delivery is booked as an equity lot and flagged for liquidation by the refresh sweep
(exercise: ALWAYS; assignment: the SAME hold policy as a CSP). Deliveries from ONE structure net
against each other first, so a fully-ITM vertical (exercise +100, assignment -100) books and sells
nothing; a lot whose structure still has a same-expiry leg unsettled waits for it.

No network: the reconciler's public entry point with canned activity dicts, and the refresh sweep
with ``close_transaction`` replaced by a recorder.
"""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlmodel import select

from ba2_common.core.assignment_liquidation import LIQUIDATION_META_KEY, PENDING_META
from ba2_trade_platform.core.db import add_instance, get_db, get_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.types import (
    AssetClass, OptionRight, OrderDirection, OrderOpenType, OrderStatus, OrderType,
    TransactionStatus, TXN_ORIGIN_CSP_ASSIGNMENT,
)
from ba2_trade_platform.modules.accounts.AlpacaAccount import AlpacaAccount

EXPIRY = date(2026, 1, 16)
C, P = OptionRight.CALL, OptionRight.PUT
BUY, SELL = OrderDirection.BUY, OrderDirection.SELL


def _occ(right, strike, root="AAPL"):
    return f"{root}260116{'C' if right == C else 'P'}{int(round(strike * 1000)):08d}"


def _make_alpaca(account_id):
    acct = AlpacaAccount.__new__(AlpacaAccount)
    acct.id = account_id
    acct._settings_cache = {"api_key": "k", "api_secret": "s",
                            "paper_account": True, "data_feed": "iex"}
    return acct


def _seed(account_id, expert_id, legs, *, strategy=None, root="AAPL"):
    """``legs`` = [(right, strike, side, contracts)]. One leg: the single-leg row shape; more:
    ONE transaction + a net-only parent + one child per leg (submit_option_order's shape)."""
    txn_id = add_instance(Transaction(
        symbol=root, quantity=1, side=legs[0][2], status=TransactionStatus.OPENED,
        open_price=2.5, open_date=datetime(2026, 1, 2, tzinfo=timezone.utc),
        expert_id=expert_id, asset_class=AssetClass.OPTION, multiplier=100))
    parent_id = None
    if len(legs) > 1:
        parent_id = add_instance(TradingOrder(
            account_id=account_id, symbol=root, quantity=1, side=BUY,
            order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=1,
            transaction_id=txn_id, asset_class=AssetClass.OPTION, option_strategy=strategy,
            multiplier=100, underlying_symbol=root, expiry=EXPIRY, open_price=2.5))
    for right, strike, side, n in legs:
        occ = _occ(right, strike, root)
        add_instance(TradingOrder(
            account_id=account_id, symbol=occ, quantity=n, side=side,
            order_type=OrderType.MARKET, status=OrderStatus.FILLED, filled_qty=n,
            transaction_id=txn_id, asset_class=AssetClass.OPTION, contract_symbol=occ,
            option_type=right, strike=strike, expiry=EXPIRY, underlying_symbol=root,
            parent_order_id=parent_id, multiplier=100, open_price=2.5))
    return txn_id


def _held_lot(account_id, expert_id, shares, *, basis=140.0, origin=TXN_ORIGIN_CSP_ASSIGNMENT):
    """An equity long the expert already holds (wheel stock by default)."""
    txn_id = add_instance(Transaction(
        symbol="AAPL", quantity=shares, side=BUY, status=TransactionStatus.OPENED,
        open_price=basis, open_date=datetime(2025, 12, 1, tzinfo=timezone.utc),
        expert_id=expert_id, asset_class=AssetClass.EQUITY,
        meta_data={"origin": origin} if origin else None))
    add_instance(TradingOrder(
        account_id=account_id, symbol="AAPL", quantity=shares, filled_qty=shares, side=BUY,
        order_type=OrderType.MARKET, status=OrderStatus.FILLED, open_price=basis,
        transaction_id=txn_id, asset_class=AssetClass.EQUITY,
        open_type=OrderOpenType.EXTERNAL))
    return txn_id


def _act(aid, atype, right, strike, qty=None, root="AAPL"):
    return {"id": aid, "activity_type": atype, "symbol": _occ(right, strike, root),
            "qty": qty, "price": "0"}


def _equity(expert_id, status=None, root="AAPL"):
    with get_db() as session:
        stmt = (select(Transaction).where(Transaction.expert_id == expert_id)
                .where(Transaction.symbol == root)
                .where(Transaction.asset_class == AssetClass.EQUITY))
        if status is not None:
            stmt = stmt.where(Transaction.status == status)
        return session.exec(stmt.order_by(Transaction.id)).all()


def _orders(txn_id):
    with get_db() as session:
        return session.exec(select(TradingOrder).where(TradingOrder.transaction_id == txn_id)).all()


def _pending(txn):
    return isinstance(txn.meta_data, dict) and txn.meta_data.get(LIQUIDATION_META_KEY) == PENDING_META


def _net_shares(expert_id, root="AAPL"):
    """Signed share position of the expert's OPENED equity lots, read off ORDER rows."""
    return sum(get_instance(Transaction, t.id).get_current_open_qty()
               for t in _equity(expert_id, TransactionStatus.OPENED, root))


@pytest.fixture(autouse=True)
def _quiet_activities(monkeypatch):
    seen = []
    monkeypatch.setattr("ba2_trade_platform.core.db.log_activity", lambda **kw: seen.append(kw))
    monkeypatch.setattr("ba2_common.core.db.log_activity", lambda **kw: seen.append(kw))
    return seen


def _owner(monkeypatch, settings):
    monkeypatch.setattr(
        "ba2_trade_platform.core.utils.get_expert_instance_from_id",
        lambda _id: None if settings is None else SimpleNamespace(settings=settings))


LIQUIDATE = {"hold_assigned_stock": False, "hold_assigned_stock_tags": None}
HOLD = {"hold_assigned_stock": True, "hold_assigned_stock_tags": None}


def _sweep(acct):
    """Run the refresh sweep with ``close_transaction`` recorded, not sent."""
    closed = []

    def _close(txn_id):
        closed.append(txn_id)
        return {"success": True, "message": "ok", "close_order_id": None}
    acct.close_transaction = _close
    acct.process_pending_assignment_liquidations()
    return closed


# ---- 1. single long call exercised ------------------------------------------------------------ #
@pytest.mark.parametrize("policy", [LIQUIDATE, HOLD])
def test_an_exercised_long_call_books_the_shares_and_the_sweep_sells_them(
        mock_account_def, mock_expert_instance, monkeypatch, policy):
    """Exercise is ALWAYS liquidated, whatever the hold policy: the BT never exercises a long."""
    _owner(monkeypatch, policy)
    acct = _make_alpaca(mock_account_def.id)
    opt = _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, BUY, 2)])

    (res,) = acct.reconcile_option_assignments([_act("x1", "OPEXC", C, 160.0)])

    (lot,) = _equity(mock_expert_instance.id)
    assert lot.side == BUY and lot.quantity == 200.0 and lot.open_price == 160.0
    assert lot.status == TransactionStatus.OPENED and _pending(lot), res
    assert lot.meta_data["origin"] == "option_exercise"
    assert lot.meta_data["contract"] == _occ(C, 160.0)
    assert lot.meta_data["activity_id"] == "x1"
    (entry,) = _orders(lot.id)
    assert (entry.side, entry.filled_qty, entry.open_price) == (BUY, 200.0, 160.0)
    assert entry.open_type == OrderOpenType.EXTERNAL and entry.broker_order_id is None
    assert entry.asset_class == AssetClass.EQUITY and entry.status == OrderStatus.FILLED
    assert get_instance(Transaction, opt).status == TransactionStatus.CLOSED
    assert "exercise" in res["result"]

    assert _sweep(acct) == [lot.id]


# ---- 2. long put exercised --------------------------------------------------------------------- #
def test_an_exercised_long_put_with_no_held_long_books_a_short_lot_bought_back(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, HOLD)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(P, 150.0, BUY, 1)])

    acct.reconcile_option_assignments([_act("x2", "OPEXC", P, 150.0)])

    (lot,) = _equity(mock_expert_instance.id)
    assert lot.side == SELL and lot.quantity == 100.0 and lot.open_price == 150.0
    assert _pending(lot)
    assert get_instance(Transaction, lot.id).get_current_open_qty() == -100.0
    (entry,) = _orders(lot.id)
    assert entry.side == SELL and entry.depends_on_order is None
    assert _sweep(acct) == [lot.id]


def test_an_exercised_long_put_delivers_away_a_held_long(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, HOLD)
    acct = _make_alpaca(mock_account_def.id)
    held = _held_lot(mock_account_def.id, mock_expert_instance.id, 300.0)
    _seed(mock_account_def.id, mock_expert_instance.id, [(P, 150.0, BUY, 1)])

    acct.reconcile_option_assignments([_act("x3", "OPEXC", P, 150.0)])

    closed = get_instance(Transaction, held)
    assert closed.status == TransactionStatus.CLOSED and closed.quantity == 100.0
    assert closed.close_price == 150.0
    assert _net_shares(mock_expert_instance.id) == 200.0
    assert not [t for t in _equity(mock_expert_instance.id) if t.side == SELL]
    assert _sweep(acct) == []


# ---- 3. naked short call assigned -------------------------------------------------------------- #
def test_a_naked_short_call_assigned_books_a_short_lot_and_the_sweep_covers_it(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, SELL, 1)])

    (res,) = acct.reconcile_option_assignments([_act("x4", "OPASN", C, 160.0, qty="1")])

    (lot,) = _equity(mock_expert_instance.id)
    assert lot.side == SELL and lot.quantity == 100.0 and lot.open_price == 160.0
    assert _pending(lot), res
    assert _sweep(acct) == [lot.id]


def test_a_wheel_held_instance_keeps_assignment_delivered_stock(
        mock_account_def, mock_expert_instance, monkeypatch):
    """Assignment honours hold_assigned_stock exactly like a CSP; an exercise lot does not."""
    _owner(monkeypatch, HOLD)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, SELL, 1)])
    _seed(mock_account_def.id, mock_expert_instance.id, [(P, 150.0, SELL, 1)], root="MSFT")
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 100.0, BUY, 1)], root="KO")

    acct.reconcile_option_assignments([
        _act("x5a", "OPASN", C, 160.0, qty="1"),
        _act("x5b", "OPASN", P, 150.0, qty="1", root="MSFT"),
        _act("x5c", "OPEXC", C, 100.0, root="KO")])

    (short,) = _equity(mock_expert_instance.id)
    (csp,) = _equity(mock_expert_instance.id, root="MSFT")
    (exercised,) = _equity(mock_expert_instance.id, root="KO")
    assert short.side == SELL and not _pending(short)
    assert csp.side == BUY and not _pending(csp)
    assert exercised.side == BUY and _pending(exercised)
    assert _sweep(acct) == [exercised.id]


# ---- 4. a fully-ITM vertical nets to zero ------------------------------------------------------ #
@pytest.mark.parametrize("order", ["exercise_first", "assignment_first"])
def test_a_fully_itm_vertical_nets_to_zero_in_one_batch(
        mock_account_def, mock_expert_instance, monkeypatch, order):
    """+100 (long 150C exercised) and -100 (short 160C assigned) are ONE structure: nothing is
    left, nothing is sold -- and the expert's unrelated wheel lot is not touched."""
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    wheel = _held_lot(mock_account_def.id, mock_expert_instance.id, 100.0)
    opt = _seed(mock_account_def.id, mock_expert_instance.id,
                [(C, 150.0, BUY, 1), (C, 160.0, SELL, 1)], strategy="bull_call_spread")
    acts = [_act("v-exc", "OPEXC", C, 150.0), _act("v-asn", "OPASN", C, 160.0, qty="1")]
    if order == "assignment_first":
        acts.reverse()

    acct.reconcile_option_assignments(acts)

    assert get_instance(Transaction, opt).status == TransactionStatus.CLOSED
    w = get_instance(Transaction, wheel)
    assert w.status == TransactionStatus.OPENED and w.quantity == 100.0
    opened = _equity(mock_expert_instance.id, TransactionStatus.OPENED)
    assert [t.id for t in opened] == [wheel]
    assert _net_shares(mock_expert_instance.id) == 100.0
    assert _sweep(acct) == []


def test_a_vertical_split_across_two_batches_still_nets_to_zero(
        mock_account_def, mock_expert_instance, monkeypatch):
    """The exercise lot WAITS while its structure has a same-expiry leg unsettled, so the
    assignment arriving on a later refresh still finds it."""
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(C, 150.0, BUY, 1), (C, 160.0, SELL, 1)], strategy="bull_call_spread")

    acct.reconcile_option_assignments([_act("s-exc", "OPEXC", C, 150.0)])
    assert _sweep(acct) == [], "sold before the short leg settled"
    acct.reconcile_option_assignments([_act("s-asn", "OPASN", C, 160.0, qty="1")])

    assert _equity(mock_expert_instance.id, TransactionStatus.OPENED) == []
    assert _sweep(acct) == []


def test_a_vertical_split_with_the_assignment_first_still_nets_to_zero(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(C, 150.0, BUY, 1), (C, 160.0, SELL, 1)], strategy="bull_call_spread")

    acct.reconcile_option_assignments([_act("r-asn", "OPASN", C, 160.0, qty="1")])
    assert _sweep(acct) == [], "bought back before the long leg settled"
    acct.reconcile_option_assignments([_act("r-exc", "OPEXC", C, 150.0)])

    assert _equity(mock_expert_instance.id, TransactionStatus.OPENED) == []
    assert _sweep(acct) == []


# ---- 5. RTX: bull call spread, long ITM, short OTM -------------------------------------------- #
def test_a_spread_with_only_the_long_itm_sells_the_delivered_shares(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, HOLD)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(C, 195.0, BUY, 1), (C, 210.0, SELL, 1)], strategy="bull_call_spread", root="RTX")

    acct.reconcile_option_assignments([_act("rtx-exc", "OPEXC", C, 195.0, root="RTX")])
    assert _sweep(acct) == [], "the short 210C has not been reported yet"
    acct.reconcile_option_assignments([_act("rtx-exp", "OPEXP", C, 210.0, root="RTX")])

    (lot,) = _equity(mock_expert_instance.id, root="RTX")
    assert lot.side == BUY and lot.quantity == 100.0 and lot.open_price == 195.0
    assert _sweep(acct) == [lot.id]


def test_a_spread_settled_in_one_batch_sells_on_the_same_refresh(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, HOLD)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(C, 195.0, BUY, 1), (C, 210.0, SELL, 1)], strategy="bull_call_spread", root="RTX")

    acct.reconcile_option_assignments([_act("rtx1-exc", "OPEXC", C, 195.0, root="RTX"),
                                       _act("rtx1-exp", "OPEXP", C, 210.0, root="RTX")])

    (lot,) = _equity(mock_expert_instance.id, root="RTX")
    assert _sweep(acct) == [lot.id]


# ---- 6. PG butterfly ------------------------------------------------------------------------- #
BUTTERFLY = [(C, 160.0, BUY, 1), (C, 170.0, SELL, 2), (C, 185.0, BUY, 1)]


def test_a_butterfly_above_the_body_leaves_net_short_100_which_is_bought_back(
        mock_account_def, mock_expert_instance, monkeypatch):
    """PG ~171: long 160 exercised (+100), two short 170 assigned (-200), 185 expires."""
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    opt = _seed(mock_account_def.id, mock_expert_instance.id, BUTTERFLY,
                strategy="long_call_butterfly", root="PG")

    acct.reconcile_option_assignments([
        _act("pg-asn", "OPASN", C, 170.0, qty="2", root="PG"),
        _act("pg-exc", "OPEXC", C, 160.0, root="PG"),
        _act("pg-exp", "OPEXP", C, 185.0, root="PG")])

    assert get_instance(Transaction, opt).status == TransactionStatus.CLOSED
    (short,) = _equity(mock_expert_instance.id, TransactionStatus.OPENED, root="PG")
    assert short.side == SELL and short.quantity == 100.0 and _pending(short)
    assert _net_shares(mock_expert_instance.id, root="PG") == -100.0
    assert _sweep(acct) == [short.id]


def test_a_butterfly_between_the_wings_leaves_net_long_100_which_is_sold(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, BUTTERFLY,
          strategy="long_call_butterfly", root="PG")

    acct.reconcile_option_assignments([
        _act("pg2-exc", "OPEXC", C, 160.0, root="PG"),
        _act("pg2-exp1", "OPEXP", C, 170.0, root="PG"),
        _act("pg2-exp2", "OPEXP", C, 185.0, root="PG")])

    (lot,) = _equity(mock_expert_instance.id, TransactionStatus.OPENED, root="PG")
    assert lot.side == BUY and lot.quantity == 100.0
    assert _sweep(acct) == [lot.id]


# ---- 7. idempotency ------------------------------------------------------------------------- #
def test_reconciling_the_same_exercise_twice_books_one_lot(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, BUY, 1)])
    acts = [_act("idem-x", "OPEXC", C, 160.0)]
    acct.reconcile_option_assignments(acts)
    acct.reconcile_option_assignments(acts)
    assert len(_equity(mock_expert_instance.id)) == 1


def test_a_short_lot_sweep_failure_is_loud_and_stays_pending(
        mock_account_def, mock_expert_instance, monkeypatch, _quiet_activities):
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, SELL, 1)])
    acct.reconcile_option_assignments([_act("fail-asn", "OPASN", C, 160.0, qty="1")])
    (lot,) = _equity(mock_expert_instance.id)

    calls = []

    def _refuse(txn_id):
        calls.append(txn_id)
        return {"success": False, "message": "broker said no", "close_order_id": None}
    acct.close_transaction = _refuse
    acct.process_pending_assignment_liquidations()
    acct.process_pending_assignment_liquidations()

    assert calls == [lot.id, lot.id]
    assert _pending(get_instance(Transaction, lot.id))
    fails = [a for a in _quiet_activities if (a.get("data") or {}).get("assignment_liquidation")]
    assert fails and "broker said no" in fails[0]["description"]


# ---- 8. put spreads: the CSP path nets with its own structure's long put ------------------- #
@pytest.mark.parametrize("order", ["assignment_first", "exercise_first"])
def test_a_fully_itm_put_spread_nets_to_zero_in_one_batch(
        mock_account_def, mock_expert_instance, monkeypatch, order):
    """Short 160P assigned (+100) and long 150P exercised (-100) of ONE bull put spread:
    the exercise takes its shares off the spread's own assignment lot, not the wheel lot."""
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    wheel = _held_lot(mock_account_def.id, mock_expert_instance.id, 100.0)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(P, 160.0, SELL, 1), (P, 150.0, BUY, 1)], strategy="bull_put_spread")
    acts = [_act("ps-asn", "OPASN", P, 160.0, qty="1"), _act("ps-exc", "OPEXC", P, 150.0)]
    if order == "exercise_first":
        acts.reverse()

    acct.reconcile_option_assignments(acts)

    assert [t.id for t in _equity(mock_expert_instance.id, TransactionStatus.OPENED)] == [wheel]
    assert get_instance(Transaction, wheel).quantity == 100.0
    assert _sweep(acct) == []


def test_a_put_spread_assigned_before_its_long_put_is_reported_waits_for_it(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(P, 160.0, SELL, 1), (P, 150.0, BUY, 1)], strategy="bull_put_spread")

    acct.reconcile_option_assignments([_act("ps2-asn", "OPASN", P, 160.0, qty="1")])
    (lot,) = _equity(mock_expert_instance.id, TransactionStatus.OPENED)
    assert not _pending(lot) and _sweep(acct) == [], "sold before the long put settled"
    acct.reconcile_option_assignments([_act("ps2-exc", "OPEXC", P, 150.0)])

    assert _equity(mock_expert_instance.id, TransactionStatus.OPENED) == []
    assert _sweep(acct) == []


def test_a_put_spread_with_only_the_short_itm_still_liquidates_the_assigned_stock(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(P, 160.0, SELL, 1), (P, 150.0, BUY, 1)], strategy="bull_put_spread")

    acct.reconcile_option_assignments([_act("ps3-asn", "OPASN", P, 160.0, qty="1"),
                                       _act("ps3-exp", "OPEXP", P, 150.0)])

    (lot,) = _equity(mock_expert_instance.id, TransactionStatus.OPENED)
    assert lot.side == BUY and _sweep(acct) == [lot.id]


def test_a_lot_whose_sibling_never_settles_is_released_after_the_grace_period(
        mock_account_def, mock_expert_instance, monkeypatch):
    from datetime import timedelta
    from ba2_trade_platform.core.db import update_instance
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(C, 195.0, BUY, 1), (C, 210.0, SELL, 1)], strategy="bull_call_spread", root="RTX")
    acct.reconcile_option_assignments([_act("g-exc", "OPEXC", C, 195.0, root="RTX")])
    (lot,) = _equity(mock_expert_instance.id, root="RTX")
    assert _sweep(acct) == []

    lot.open_date = datetime.now(timezone.utc) - timedelta(days=4)
    update_instance(lot)
    assert _sweep(acct) == [lot.id]


def test_the_refresh_liquidates_only_after_the_whole_batch_is_reconciled(
        mock_account_def, mock_expert_instance, monkeypatch):
    """Netting needs the WHOLE batch applied before anything is sold: TradeManager reconciles
    the activity batch first and sweeps after, and a netted vertical then trades nothing."""
    from ba2_trade_platform.core.TradeManager import TradeManager
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id,
          [(C, 150.0, BUY, 1), (C, 160.0, SELL, 1)], strategy="bull_call_spread")
    acts = [_act("tm-asn", "OPASN", C, 160.0, qty="1"), _act("tm-exc", "OPEXC", C, 150.0)]
    calls = []
    real_reconcile = AlpacaAccount.reconcile_option_assignments
    monkeypatch.setattr(type(acct), "get_option_activities", lambda self, after: acts)
    monkeypatch.setattr(type(acct), "reconcile_option_assignments",
                        lambda self, a: calls.append("reconcile") or real_reconcile(self, a))
    closed = []
    acct.close_transaction = lambda txn_id: (closed.append(txn_id) or
                                             {"success": True, "message": "ok",
                                              "close_order_id": None})
    real_sweep = AlpacaAccount.process_pending_assignment_liquidations
    monkeypatch.setattr(type(acct), "process_pending_assignment_liquidations",
                        lambda self: calls.append("sweep") or real_sweep(self))
    fake_self = SimpleNamespace(logger=SimpleNamespace(
        info=lambda *a, **k: None, error=lambda *a, **k: None))

    TradeManager._reconcile_account_option_activities(fake_self, acct)

    assert calls == ["reconcile", "sweep"]
    assert closed == [] and _equity(mock_expert_instance.id, TransactionStatus.OPENED) == []


# ---- 9. review follow-ups: loud edges --------------------------------------------------------- #
def _capture(monkeypatch, level):
    import sys
    module = sys.modules["ba2_trade_platform.modules.accounts.AlpacaAccount"]
    seen = []
    monkeypatch.setattr(module.logger, level, lambda msg, *a, **k: seen.append(str(msg)))
    return seen


def test_an_exercise_of_a_leg_the_ledger_does_not_hold_long_is_a_FAILURE_activity(
        mock_account_def, mock_expert_instance, monkeypatch, _quiet_activities):
    """The delivered stock is UNMANAGED: an ERROR in a log nobody reads is not enough."""
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, SELL, 1)])

    acct.reconcile_option_assignments([_act("nolong-x", "OPEXC", C, 160.0, qty="1")])

    assert _equity(mock_expert_instance.id) == []
    (act,) = [a for a in _quiet_activities
              if (a.get("data") or {}).get("contract") == _occ(C, 160.0)]
    assert act["severity"].value == "failure"
    assert act["data"]["underlying"] == "AAPL" and act["data"]["shares"] == 100.0
    assert act["source_expert_id"] == mock_expert_instance.id


def test_an_exercise_reporting_ZERO_contracts_is_refused_and_retried(
        mock_account_def, mock_expert_instance, monkeypatch):
    """100 x 0 is not "no shares were delivered": refuse BEFORE any write, retry next pass."""
    _owner(monkeypatch, LIQUIDATE)
    acct = _make_alpaca(mock_account_def.id)
    opt = _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, BUY, 1)])

    (res,) = acct.reconcile_option_assignments([_act("zero-x", "OPEXC", C, 160.0, qty="0")])
    assert res["result"].startswith("unhandled:") and "exception" not in res["result"]
    assert _equity(mock_expert_instance.id) == []
    assert get_instance(Transaction, opt).status == TransactionStatus.OPENED

    (res,) = acct.reconcile_option_assignments([_act("zero-x", "OPEXC", C, 160.0, qty="1")])
    (lot,) = _equity(mock_expert_instance.id)
    assert lot.quantity == 100.0 and get_instance(Transaction, opt).status == TransactionStatus.CLOSED


def test_a_HELD_short_lot_is_an_error_and_a_failure_activity(
        mock_account_def, mock_expert_instance, monkeypatch, _quiet_activities):
    _owner(monkeypatch, HOLD)
    errors = _capture(monkeypatch, "error")
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, SELL, 1)])

    acct.reconcile_option_assignments([_act("held-short", "OPASN", C, 160.0, qty="1")])

    (lot,) = _equity(mock_expert_instance.id)
    assert lot.side == SELL and not _pending(lot)
    assert any("SHORT" in e and "no cover" in e for e in errors), errors
    (act,) = [a for a in _quiet_activities if "no cover" in a["description"]]
    assert act["severity"].value == "failure" and act["source_expert_id"] == mock_expert_instance.id


def test_the_liquidate_message_names_a_buy_to_cover_for_a_short_lot(
        mock_account_def, mock_expert_instance, monkeypatch):
    _owner(monkeypatch, LIQUIDATE)
    warnings = _capture(monkeypatch, "warning")
    acct = _make_alpaca(mock_account_def.id)
    _seed(mock_account_def.id, mock_expert_instance.id, [(C, 160.0, SELL, 1)])

    acct.reconcile_option_assignments([_act("cover-msg", "OPASN", C, 160.0, qty="1")])

    liquidate = [w for w in warnings if "LIQUIDATE" in w]
    assert liquidate and "BUY to cover" in liquidate[0] and "market SELL" not in liquidate[0]
