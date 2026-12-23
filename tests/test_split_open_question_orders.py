"""While a split of a held symbol is undecided, no automatic order may be sized on its old share count.

The one point every equity order passes is ``AccountInterface.submit_order``; it asks the live hook of
``ba2_common.core.stock_splits`` (``core.split_day.order_refusal``). What acts on the broker BEFORE an order is submitted asks earlier:
the partial close (it cancels the exits first), the rule passes, the stuck-close retry and the FactorRanker rebalance."""
import types
from datetime import datetime, timedelta, timezone

import pytest

from ba2_common.core import stock_splits
from ba2_trade_platform.core import split_day
from ba2_trade_platform.core.db import get_db, get_instance, update_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.position_split_models import HELD, PULLED, RESTORED, PositionSplit
from ba2_trade_platform.core.TradeManager import TradeManager
from ba2_trade_platform.core.types import OrderDirection, OrderOpenType, OrderStatus, OrderType, TransactionStatus
from tests.factories import create_account_definition, create_expert_instance, create_trading_order, create_transaction
from tests.test_split_day import _sl_comment, all_orders, fresh, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("reset_test_db")
BUY, SELL = OrderDirection.BUY, OrderDirection.SELL


@pytest.fixture(autouse=True)
def live_hooks():
    stock_splits.set_live_split_state(question=split_day.open_question, refusal=split_day.order_refusal)
    yield
    stock_splits.set_live_split_state(question=None, refusal=None)


@pytest.fixture
def held(world, monkeypatch):  # noqa: F811
    """SNDK, 1 share from before a split of today the broker has not booked; the real ``submit_order``, a fake broker behind it."""
    txn = world.lot()
    with get_db() as s:
        s.add(PositionSplit(account_id=world.acct.id, symbol="SNDK", ratio=8.0, state=PULLED,
                            split_day=split_day.split_basis.trading_day(datetime.now(timezone.utc)).isoformat()))
        s.commit()
    monkeypatch.delattr(world.acct, "submit_order")
    sent = []

    def to_broker(order, **kw):
        order.status, order.broker_order_id = OrderStatus.NEW, f"n{order.id}"
        update_instance(order)
        sent.append(order.id)
        return order
    monkeypatch.setattr(world.acct, "_submit_order_impl", to_broker)
    monkeypatch.setattr(world.acct, "_validate_trading_order", lambda *a, **k: {"is_valid": True, "errors": []})
    monkeypatch.setattr(world.acct, "_find_opposing_working_order", lambda *a, **k: None)
    monkeypatch.setattr(world.acct, "_recalculate_transaction_quantity", lambda *a: None)
    return types.SimpleNamespace(world=world, acct=world.acct, txn=txn, sent=sent)


def order(held, side, *, txn="held", kind=OrderType.MARKET, open_type=OrderOpenType.AUTOMATIC, symbol="SNDK", **kw):
    row = create_trading_order(held.acct.id, symbol, 1.0, side, kind, OrderStatus.PENDING,
                               held.txn.id if txn == "held" else txn, open_type=open_type, **kw)
    return get_instance(TradingOrder, row.id)


@pytest.mark.parametrize("side", [BUY, SELL])
def test_an_automatic_order_on_the_position_is_not_sent(held, side):
    row = order(held, side)
    assert held.acct.submit_order(row, is_closing_order=side == SELL) is None
    got = get_instance(TradingOrder, row.id)
    assert held.sent == [] and got.status == OrderStatus.ERROR and "split" in got.comment


def test_an_automatic_entry_of_another_expert_is_not_sent_either(held):
    """Its size comes from a price nobody knows the basis of."""
    assert held.acct.submit_order(order(held, BUY, txn=None)) is None and held.sent == []


def test_the_owners_order_goes_out_with_a_warning(held, monkeypatch):
    said = []
    monkeypatch.setattr(split_day.logger, "warning", lambda m, *a, **k: said.append(str(m)))
    row = order(held, SELL, open_type=OrderOpenType.MANUAL)
    assert held.acct.submit_order(row, is_closing_order=True) and held.sent == [row.id]
    assert any("SNDK" in m and "split" in m for m in said)


def test_a_close_somebody_decided_goes_out(held):
    txn = fresh(held.txn)
    txn.status = TransactionStatus.CLOSING
    update_instance(txn)
    row = order(held, SELL)
    assert held.acct.submit_order(row, is_closing_order=True) and held.sent == [row.id]


def test_another_symbol_and_a_settled_split_are_not_touched(held):
    other = create_transaction(symbol="AAPL", quantity=1.0)
    a = order(held, SELL, txn=other.id, symbol="AAPL")
    assert held.acct.submit_order(a, is_closing_order=True)
    with get_db() as s:
        row = s.query(PositionSplit).one()
        row.state = RESTORED
        s.add(row)
        s.commit()
    b = order(held, SELL)
    assert held.acct.submit_order(b, is_closing_order=True) and held.sent == [a.id, b.id]


def test_the_exits_of_a_position_on_the_new_shares_go_out(held):
    """One that was opened since, and one the app already rescaled while another waits for the owner."""
    since = create_transaction(symbol="SNDK", quantity=8.0, open_price=90.0, stop_loss=80.0)
    done = held.world.lot()
    held.world.order(done, BUY, 7.0, OrderType.MARKET, OrderStatus.FILLED, sent=False, filled_qty=7.0, at=datetime.now(timezone.utc),
                     data={"stock_split": {"day": split_day.split_basis.trading_day(datetime.now(timezone.utc)).isoformat()}})
    for txn in (since, done):
        row = order(held, SELL, txn=txn.id, kind=OrderType.SELL_STOP, stop_price=80.0)
        assert held.acct.submit_order(row), txn.id


def test_an_exit_at_an_old_level_is_refused_and_one_the_owner_stated_goes_out(held):
    """The last line of defence for every pass that puts a stop back."""
    from ba2_common.core.protective_legs import date_stated_levels
    stop = dict(kind=OrderType.SELL_STOP, comment=_sl_comment(held.world.definition, held.txn, 1))
    assert held.acct.submit_order(order(held, SELL, stop_price=632.9828, **stop)) is None
    txn = fresh(held.txn)
    date_stated_levels(txn, None, 80.0)
    txn.stop_loss = 80.0
    update_instance(txn)
    assert held.acct.submit_order(order(held, SELL, stop_price=80.0, **stop))


def test_a_partial_close_is_refused_before_the_stops_are_cancelled(held):
    from ba2_common.core.TransactionHelper import TransactionHelper
    before = len(all_orders(held.txn))
    got = TransactionHelper.adjust_quantity_with_tpsl(held.acct, fresh(held.txn), -0.5)
    assert got["success"] is False and "split" in got["message"]
    assert held.world.cancels == [] and len(all_orders(held.txn)) == before


def test_the_owners_adjust_dialog_works_and_says_so(held, monkeypatch):
    from ba2_trade_platform.services import trades
    monkeypatch.setattr(trades, "tp_sl_context", lambda _id: (fresh(held.txn), held.acct))
    txn = fresh(held.txn)
    got = trades.update_position(held.txn.id, trades.position_snapshot(txn), quantity=2.0, take_profit=None, stop_loss=632.98)
    assert got.success and "split" in got.message
    add = [o for o in all_orders(held.txn) if o.side == BUY][-1]
    assert add.quantity == 1.0 and add.open_type == OrderOpenType.MANUAL and add.id in held.sent


def test_a_dead_close_is_not_retried_on_the_old_count(held, monkeypatch):
    txn = fresh(held.txn)
    txn.status = TransactionStatus.CLOSING
    update_instance(txn)
    for o in all_orders(held.txn)[1:]:
        o.status = OrderStatus.CANCELED
        update_instance(o)
    closed = []
    monkeypatch.setattr(held.acct, "is_market_open", lambda: True)
    monkeypatch.setattr(held.acct, "close_transaction", lambda _id: closed.append(_id) or 1 / 0)
    TradeManager()._retry_stuck_closes(held.acct, now=datetime.now(timezone.utc) + timedelta(hours=2))
    assert closed == []


# ------------------------------------------------------------------------------------------------------------- the rebalance

class Expert:
    def __init__(self, equity):
        self.equity = equity

    def get_virtual_equity(self):
        return self.equity

    def get_setting_with_interface_default(self, key, **kw):
        return {"risk_per_trade_pct": 0.0, "allow_fractional_shares": False}[key]


def rebalance(held, monkeypatch, targets, prices, equity=10000.0):
    from ba2_experts.FactorRanker.portfolio import FactorPortfolioManager
    instance = create_expert_instance(held.acct.id)
    for txn_id in (held.txn.id, *held.extra):
        txn = get_instance(Transaction, txn_id)
        txn.expert_id = instance.id
        update_instance(txn)
    pm = FactorPortfolioManager.__new__(FactorPortfolioManager)
    pm.expert_instance_id, pm.account_id, pm.account, pm.expert = instance.id, held.acct.id, held.acct, Expert(equity)
    pm.last_refused_adds = []
    monkeypatch.setattr(held.acct, "get_instrument_current_price", lambda s, *a, **k: prices[s])
    pm.rebalance(targets)
    return pm, [(o.symbol, o.side, o.quantity) for o in all_orders() if o.id in held.sent]


def test_the_rebalance_leaves_the_position_as_it_is(held, monkeypatch):
    """1 share at 89 looks like 1/8 of its weight: it bought 7 more. The other names get their own weight, not SNDK's too."""
    from ba2_experts.FactorRanker import portfolio
    said = []
    monkeypatch.setattr(portfolio.logger, "error", lambda m, *a, **k: said.append(str(m)))
    held.extra = []
    pm, sent = rebalance(held, monkeypatch, {"SNDK": 0.11, "AAPL": 0.5}, {"SNDK": 89.0, "AAPL": 100.0})
    assert sent == [("AAPL", BUY, 50.0)] and held.world.cancels == []
    assert [m for m in said if "SNDK" in m and "split" in m] and len(said) == 1 and pm.last_refused_adds == []


def test_a_position_that_should_go_keeps_its_place_in_the_book(held, monkeypatch):
    """Not in the targets any more: it is still held, at a cost of 1,119.99. The others share what is left of 10,000."""
    held.extra = []
    _pm, sent = rebalance(held, monkeypatch, {"AAPL": 0.5, "MSFT": 0.5}, {"SNDK": 89.0, "AAPL": 10.0, "MSFT": 10.0})
    assert sent == [("AAPL", BUY, 444.0), ("MSFT", BUY, 444.0)]


def test_a_reverse_split_does_not_sell_shares_that_are_gone(held, monkeypatch):
    held.extra = []
    _pm, sent = rebalance(held, monkeypatch, {"SNDK": 0.01}, {"SNDK": 9000.0})
    assert sent == []


def test_without_the_hook_nothing_is_asked(held):
    """The backtest never sets it: one ``is None`` test per order, and every caller goes on as before."""
    stock_splits.set_live_split_state(question=None, refusal=None)
    assert stock_splits.split_questions(1 / 1, ["SNDK"]) == {} and stock_splits.order_refusal(1, object()) is None
    row = order(held, SELL)
    assert held.acct.submit_order(row, is_closing_order=True) and held.sent == [row.id]


def test_the_app_sets_the_hook_at_startup():
    import inspect
    from ba2_trade_platform.core import seam_wiring
    assert "set_live_split_state(question=split_day.open_question, refusal=split_day.order_refusal)" in inspect.getsource(
        seam_wiring.wire_all_seams)


def test_the_backtest_never_sets_the_hook():
    """Nothing the test platform runs calls the setter or the live seam wiring, so its orders and rebalances ask nobody."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1]
    files = [*(root / "testplatform" / "backend" / "app").rglob("*.py"), root / "testplatform" / "ba2test_launcher.py",
             *(root / "packages").glob("*/ba2_*/**/*.py")]
    assert len(files) > 300
    calls = [str(f) for f in files if re.search(r"^[^#\"']*\b(wire_all_seams|set_live_split_state)\(", f.read_text(encoding="utf-8"),
                                                re.MULTILINE)
             and f.name != "stock_splits.py"]
    assert calls == []


def test_the_entry_rules_are_not_evaluated(monkeypatch):
    """The real pass and the real order path: the same recommendation that opens a short is left alone."""
    from tests import test_short_selling_live_path as live
    acct_def, inst, expert = live._world(enter_ruleset_id=live._seed_short_entry_ruleset())
    account = live._FakeAlpaca(acct_def.id, asset=live._asset())
    live._bearish_rec(inst.id)
    monkeypatch.setattr(split_day, "open_question", lambda account_id, symbol, **kw: f"the split of {symbol} is not settled")
    with live._wired(expert, account) as manager:
        assert manager.process_expert_recommendations_after_analysis(inst.id, lookback_days=1) == []
        assert account.sent() == [] and live._rows(TradingOrder) == []
        monkeypatch.setattr(split_day, "open_question", lambda *a, **kw: None)
        assert len(manager.process_expert_recommendations_after_analysis(inst.id, lookback_days=1)) == 1


def test_no_option_is_opened_on_it_but_one_can_be_closed(held):
    from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
    from ba2_common.core.option_types import OptionLeg
    leg = lambda intent: OptionLeg("SNDK261218C01200000", SELL, position_intent=intent, underlying="SNDK")

    class Reached(Exception):
        pass

    def cap(*a):
        raise Reached
    account = types.SimpleNamespace(id=held.acct.id, option_order_quantity_limit=cap, _transaction_declares_multi_expiry=lambda _id: False)
    assert OptionsAccountInterface.submit_option_order(account, [leg("sell_to_open")], 1) is None
    with pytest.raises(Reached):
        OptionsAccountInterface.submit_option_order(account, [leg("buy_to_close")], 1)
