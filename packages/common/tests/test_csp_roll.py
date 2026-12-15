"""Rolling a cash-secured put: ``roll_short_put_out`` / ``roll_short_put_up``.

Design: ``docs/plans/2026-12-15-csp-roll-design.md``.

THE OWNER'S INVARIANT, pinned first: a CSP roll is ALWAYS for a strict net CREDIT -- a debit
roll and an even-money roll are refused by the action itself, whatever its credit floor says.

Every dollar is hand-derived from the fixture chain:

* entry: spot 100, percent_otm 10 -> the 90 put at 39 DTE, sold at the BID 2.00;
* OUT roll day (+25 days, 14 DTE left, spot 92): the 90 put costs 3.00 (ASK) to buy back; the
  entry's [25, 45] window now points at +60, where 10 % OTM of 92 picks the 85 put, sold at the
  BID 3.60 -> net -0.60 (a credit; the 10 % floor of the 2.00 original credit is 0.20);
* UP roll day (+10 days, 29 DTE left, spot 110): the 90 put costs 0.20 to buy back; 10 % OTM of
  110 picks the 100 put in the SAME expiry, sold at 1.50 -> net -1.30; the higher strike secures
  (100 - 90) x 100 = 1,000 more cash per contract.
"""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from ba2_common.core.TradeActions import create_action
from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
from ba2_common.core.interfaces.ReadOnlyAccountInterface import ReadOnlyAccountInterface
from ba2_common.core.models import Transaction, TradingOrder
from ba2_common.core.option_lifecycle import (
    CSP_ROLL_REFUSAL, CSP_ROLL_SPEC_KEYS, CSP_ROLL_STRATEGY, ORDER_CSP_ROLL_KIND_KEY,
    ORDER_CSP_ROLL_SPEC_KEY, csp_roll_credit_refusal,
)
from ba2_common.core.option_types import OptionContract, OptionLeg, OptionQuote
from ba2_common.core.types import (
    ExpertActionType, OptionRight, OrderDirection, OrderStatus, get_option_action_values,
    get_option_entry_action_values, is_option_action,
)

TODAY = date(2024, 6, 3)
E1 = TODAY + timedelta(days=39)          # the entry put's expiry
E2 = TODAY + timedelta(days=60)          # the OUT roll's replacement expiry
OUT_DAY = TODAY + timedelta(days=25)     # 14 DTE left on E1
UP_DAY = TODAY + timedelta(days=10)      # 29 DTE left on E1


def sym(strike, expiry):
    return f"XYZ{expiry:%y%m%d}P{int(strike * 1000):08d}"


ENTRY_PUT = sym(90.0, E1)
OUT_PUT = sym(85.0, E2)
UP_PUT = sym(100.0, E1)

#: expiry -> {strike: (bid, ask, delta)}
ENTRY_ROWS = {85.0: (1.00, 1.10, -0.20), 90.0: (2.00, 2.10, -0.30), 95.0: (3.50, 3.60, -0.45),
              100.0: (5.00, 5.10, -0.55)}
OUT_ROWS = {80.0: (2.00, 2.10, -0.25), 85.0: (3.60, 3.70, -0.35), 90.0: (5.00, 5.10, -0.50)}

BASE = dict(strike_method="percent_otm", strike_param=10.0, dte_min=25, dte_max=45,
            sizing=10.0)


@pytest.fixture(autouse=True)
def _own_db(tmp_path):
    from ba2_common.core import db
    db.configure_db(str(tmp_path / "csp_roll.sqlite"))
    db.init_db()
    yield


class CSPAccount(OptionsAccountInterface):
    """An option account with a hand-written PUT chain and the REAL shared submit path (guard,
    parent/leg rows, transaction, intent stamp). Only the broker call is stubbed: it fills every
    ticket immediately, the parent at its limit and each leg at its own touch."""

    refresh_transactions = ReadOnlyAccountInterface.refresh_transactions
    _restamp_declared_multi_expiry_max_loss = (
        ReadOnlyAccountInterface.__dict__["_restamp_declared_multi_expiry_max_loss"])
    _restamp_rolled_short_put_max_loss = (
        ReadOnlyAccountInterface.__dict__["_restamp_rolled_short_put_max_loss"])

    def __init__(self, balance=100_000.0):
        self.id = 1
        self._balance = balance
        self.today = TODAY
        self.spot = 100.0
        self.rows = {E1: dict(ENTRY_ROWS), E2: dict(OUT_ROWS)}
        self.submitted = []
        self.quotes = {}
        self.bp_ok = True
        self.bp_asked = []
        self.hold_next = False      # leave the next ticket WORKING (not filled)
        self.partial_next = None    # fill only this many contracts of the next ticket, then cancel
        self.closes = []
        self.chain_quote_time = None

    def decision_label(self):
        return self.today

    def _as_of_date(self):
        return self.today

    def get_balance(self):
        return self._balance

    def get_tradable_balance(self):
        return self._balance

    def get_option_tradable_balance(self):
        return self._balance

    def get_account_snapshot(self):
        from ba2_common.core.account_types import AccountSnapshot
        return AccountSnapshot(cash=self._balance, equity=self._balance,
                               net_liquidation=self._balance)

    def get_positions(self):
        return []

    def get_instrument_current_price(self, symbol, price_type=None):
        return self.spot

    def get_current_price(self, symbol=None):
        return self.spot

    def _contracts(self, expiry):
        return [OptionContract(symbol=sym(k, expiry), underlying="XYZ",
                               option_type=OptionRight.PUT, strike=k, expiry=expiry, bid=b,
                               ask=a, last=b, open_interest=1000, volume=500, delta=d,
                               quote_time=self.chain_quote_time)
                for k, (b, a, d) in sorted(self.rows.get(expiry, {}).items())]

    def get_option_chain(self, underlying, expiry_min, expiry_max, option_type,
                         strike_min=None, strike_max=None):
        out = []
        for expiry in sorted(self.rows):
            if expiry_min <= expiry <= expiry_max:
                out.extend(self._contracts(expiry))
        return out

    def get_option_quote(self, contract_symbol):
        if contract_symbol in self.quotes:
            return self.quotes[contract_symbol]
        for expiry in self.rows:
            for c in self._contracts(expiry):
                if c.symbol == contract_symbol:
                    return c
        return None

    def _create_transaction_for_order(self, trading_order):
        from ba2_common.core.db import add_instance
        trading_order.transaction_id = add_instance(Transaction(
            symbol=trading_order.symbol, quantity=trading_order.quantity,
            side=trading_order.side, multiplier=100, expert_id=None))

    def _submit_option_order_impl(self, trading_order, legs, leg_orders=None):
        from ba2_common.core.db import update_instance
        self.submitted.append((trading_order, list(legs), list(leg_orders or [])))
        if self.hold_next:
            self.hold_next = False
            trading_order.status = OrderStatus.ACCEPTED
            update_instance(trading_order)
            return trading_order
        partial, self.partial_next = self.partial_next, None
        # A PARTIAL fill that was then cancelled: the parent ends CANCELED with what it filled.
        trading_order.status = OrderStatus.FILLED if partial is None else OrderStatus.CANCELED
        trading_order.broker_order_id = f"double-{trading_order.id}"
        trading_order.open_price = trading_order.limit_price
        trading_order.filled_qty = trading_order.quantity if partial is None else float(partial)
        update_instance(trading_order)
        for child in (leg_orders or []):
            q = self.get_option_quote(child.contract_symbol)
            # As Alpaca reports it: each leg carries its own status, so a part-filled, then
            # cancelled leg is CANCELED with a filled_qty.
            child.status = OrderStatus.FILLED if partial is None else OrderStatus.CANCELED
            child.filled_qty = child.quantity if partial is None else float(partial)
            child.open_price = q.ask if child.side == OrderDirection.BUY else q.bid
            update_instance(child)
        return trading_order

    def check_option_buying_power(self, required):
        self.bp_asked.append(required)
        return self.bp_ok

    def available_option_buying_power(self):
        return self._balance

    def get_atm_implied_volatility(self, underlying):
        return 0.3

    def get_option_positions(self):
        return []

    def close_option_position(self, position, order_type="limit", limit_price=None,
                              transaction_id=None):
        self.closed = (position, limit_price, transaction_id)
        self.closes.append(self.closed)
        return SimpleNamespace(id=None)


def _rec():
    return SimpleNamespace(id=1, instance_id=None, data=None, price_at_date=None,
                           expected_profit_percent=None, recommended_action=None)


def open_csp(acct=None, **overrides):
    acct = acct or CSPAccount()
    action = create_action(ExpertActionType.SELL_CASH_SECURED_PUT, "XYZ", acct,
                           SimpleNamespace(), None, _rec(), **dict(BASE, **overrides))
    action.submit_to_broker = True
    res = action.execute()
    assert res["success"], res["message"]
    entry = acct.submitted[-1][0]
    from ba2_common.core.db import get_instance
    return acct, get_instance(TradingOrder, entry.id)


def roll(acct, entry, kind, min_credit=10.0, submit=True, max_count=3):
    at = (ExpertActionType.ROLL_SHORT_PUT_OUT if kind == "out"
          else ExpertActionType.ROLL_SHORT_PUT_UP)
    kw = {} if min_credit is None else {"roll_min_credit_pct": min_credit}
    if max_count is not None:
        kw["roll_max_count"] = max_count
    action = create_action(at, "XYZ", acct, SimpleNamespace(), entry, _rec(), **kw)
    action.submit_to_broker = submit
    return action.execute()


def to_out_day(acct, buyback_ask=3.00):
    acct.today = OUT_DAY
    acct.spot = 92.0
    acct.quotes[ENTRY_PUT] = OptionQuote(symbol=ENTRY_PUT, bid=buyback_ask - 0.10,
                                         ask=buyback_ask, last=buyback_ask, delta=-0.55)
    return acct


def to_up_day(acct, buyback_ask=0.20):
    acct.today = UP_DAY
    acct.spot = 110.0
    acct.quotes[ENTRY_PUT] = OptionQuote(symbol=ENTRY_PUT, bid=buyback_ask - 0.05,
                                         ask=buyback_ask, last=buyback_ask, delta=-0.05)
    acct.rows[E1][100.0] = (1.50, 1.60, -0.30)
    return acct


def held(txn_id):
    from ba2_common.core.trade_store import orders_where
    from ba2_common.core.types import AssetClass
    out = {}
    for o in orders_where(transaction_id=txn_id):
        if o.asset_class != AssetClass.OPTION or not o.contract_symbol:
            continue
        if o.status not in OrderStatus.get_executed_statuses():
            # What TRADED: a leg cancelled after a partial fill still moved its filled_qty.
            if not (o.status in OrderStatus.get_terminal_statuses() and o.filled_qty):
                continue
        q = float(o.filled_qty or o.quantity or 0.0)
        out[o.contract_symbol] = out.get(o.contract_symbol, 0.0) + (
            q if o.side == OrderDirection.BUY else -q)
    return {k: v for k, v in out.items() if abs(v) > 1e-9}


# ======================================================================================
# 0. THE INVARIANT, as a pure function
# ======================================================================================
@pytest.mark.parametrize("net", [0.10, 0.0, 1e-12, -1e-12])
def test_a_debit_or_even_money_net_is_refused_whatever_the_floor(net):
    why = csp_roll_credit_refusal(net, entry_credit=2.00, min_credit_pct=5.0)
    assert why is not None


@pytest.mark.parametrize("pct", [None, 0, 0.0, -5.0, "x", float("nan")])
def test_a_floor_that_is_missing_or_not_above_zero_is_a_refusal(pct):
    assert csp_roll_credit_refusal(-1.00, entry_credit=2.00, min_credit_pct=pct) is not None


def test_the_floor_only_raises_the_bar():
    assert csp_roll_credit_refusal(-0.20, 2.00, 10.0) is None          # exactly the floor
    assert csp_roll_credit_refusal(-0.19, 2.00, 10.0) is not None      # below it
    assert csp_roll_credit_refusal(-0.60, None, 10.0) is not None      # unknown basis


# ======================================================================================
# 1. THE ENTRY STAMPS ITS BOX
# ======================================================================================
def test_the_csp_entry_stamps_its_selection_box_on_the_entry_order():
    _, entry = open_csp()
    spec = entry.data[ORDER_CSP_ROLL_SPEC_KEY]
    assert set(spec) == set(CSP_ROLL_SPEC_KEYS)
    assert (spec["strike_method"], spec["strike_param"]) == ("percent_otm", 10.0)
    assert (spec["dte_min"], spec["dte_max"]) == (25, 45)
    assert entry.contract_symbol == ENTRY_PUT
    assert entry.open_price == pytest.approx(2.00)


# ======================================================================================
# 2. THE OUT ROLL
# ======================================================================================
def test_the_out_roll_is_one_ticket_on_the_same_transaction_for_a_credit():
    acct, entry = open_csp()
    to_out_day(acct)
    before = len(acct.submitted)
    res = roll(acct, entry, "out")

    assert res["success"], res["message"]
    assert len(acct.submitted) == before + 1, "a roll is exactly ONE broker ticket"
    parent, legs, children = acct.submitted[-1]
    assert parent.option_strategy == CSP_ROLL_STRATEGY
    assert parent.transaction_id == entry.transaction_id
    assert [(l.contract_symbol, l.position_intent, l.side) for l in legs] == [
        (ENTRY_PUT, "buy_to_close", OrderDirection.BUY),
        (OUT_PUT, "sell_to_open", OrderDirection.SELL)]
    assert {l.expiry for l in legs} == {E1, E2}, "two expiries, admitted for csp_roll"
    assert len(children) == 2
    assert res["data"]["limit_price"] == pytest.approx(-0.60)
    assert res["data"]["rolled_transaction_ids"] == [entry.transaction_id]
    assert held(entry.transaction_id) == {OUT_PUT: -1.0}


def test_after_the_roll_the_position_is_still_one_cash_secured_put():
    from ba2_common.core.db import get_instance
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    txn = get_instance(Transaction, entry.transaction_id)
    assert txn.option_strategy == "cash_secured_put"
    parent = acct.submitted[-1][0]
    assert get_instance(TradingOrder, parent.id).data[ORDER_CSP_ROLL_KIND_KEY] == "out"


@pytest.mark.parametrize("new_bid, why", [(2.90, "DEBIT"), (3.00, "even-money")])
def test_a_debit_and_an_even_money_out_roll_are_refused_and_nothing_is_sent(new_bid, why):
    acct, entry = open_csp()
    to_out_day(acct)
    acct.rows[E2][85.0] = (new_bid, new_bid + 0.10, -0.35)
    before = len(acct.submitted)
    res = roll(acct, entry, "out")
    assert not res["success"]
    assert CSP_ROLL_REFUSAL in res["message"] and why in res["message"]
    assert len(acct.submitted) == before
    assert held(entry.transaction_id) == {ENTRY_PUT: -1.0}


def test_a_credit_below_the_floor_is_refused():
    acct, entry = open_csp()
    to_out_day(acct)
    # 0.60 credit is 30 % of the 2.00 original; a 35 % floor refuses it.
    res = roll(acct, entry, "out", min_credit=35.0)
    assert not res["success"] and "roll_min_credit_pct" in res["message"]


@pytest.mark.parametrize("pct", [None, 0.0, -10.0])
def test_a_missing_or_non_positive_floor_never_rolls(pct):
    acct, entry = open_csp()
    to_out_day(acct)
    res = roll(acct, entry, "out", min_credit=pct)
    assert not res["success"] and CSP_ROLL_REFUSAL in res["message"]


def test_a_position_without_the_stamped_box_is_refused():
    from ba2_common.core.db import update_instance
    acct, entry = open_csp()
    entry.data = {k: v for k, v in entry.data.items() if k != ORDER_CSP_ROLL_SPEC_KEY}
    update_instance(entry)
    to_out_day(acct)
    res = roll(acct, entry, "out")
    assert not res["success"] and "csp_roll_spec" in res["message"]


def test_a_second_roll_while_the_first_is_working_is_refused():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.hold_next = True
    assert roll(acct, entry, "out")["success"]
    res = roll(acct, entry, "out")
    assert not res["success"] and "still working" in res["message"]


def test_an_out_roll_whose_box_finds_no_later_expiry_is_refused():
    acct, entry = open_csp()
    to_out_day(acct)
    del acct.rows[E2]
    res = roll(acct, entry, "out")
    assert not res["success"] and CSP_ROLL_REFUSAL in res["message"]


def test_the_roll_records_an_exit_for_the_buy_back_and_an_entry_for_the_new_put():
    from ba2_common.core.db import get_instance
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    data = get_instance(TradingOrder, acct.submitted[-1][0].id).data
    assert data["exit_record"]["trigger"] == "roll"
    assert "entry_record" in data


# ======================================================================================
# 3. THE UP ROLL
# ======================================================================================
def test_the_up_roll_sells_a_higher_strike_in_the_same_expiry_for_a_credit():
    from ba2_common.core.db import get_instance
    acct, entry = open_csp()
    to_up_day(acct)
    res = roll(acct, entry, "up")

    assert res["success"], res["message"]
    parent, legs, _ = acct.submitted[-1]
    assert [l.contract_symbol for l in legs] == [ENTRY_PUT, UP_PUT]
    assert {l.expiry for l in legs} == {E1}
    assert res["data"]["limit_price"] == pytest.approx(-1.30)
    # The INCREMENT is checked net of the credit and reserved on the roll parent.
    assert acct.bp_asked[-1] == pytest.approx(1000.0 - 130.0)
    assert get_instance(TradingOrder, parent.id).data["option_reserve"] == pytest.approx(1000.0)
    assert held(entry.transaction_id) == {UP_PUT: -1.0}


def test_an_up_roll_whose_increment_cannot_be_afforded_is_refused():
    acct, entry = open_csp()
    to_up_day(acct)
    acct.bp_ok = False
    before = len(acct.submitted)
    res = roll(acct, entry, "up")
    assert not res["success"] and "cannot absorb" in res["message"]
    assert len(acct.submitted) == before


def test_an_up_roll_that_is_not_a_credit_is_refused():
    acct, entry = open_csp()
    to_up_day(acct, buyback_ask=1.60)
    acct.rows[E1][100.0] = (1.50, 1.60, -0.30)
    res = roll(acct, entry, "up")
    assert not res["success"] and "DEBIT" in res["message"]


def test_an_up_roll_needs_a_strictly_higher_strike():
    acct, entry = open_csp()
    to_up_day(acct)
    acct.spot = 100.0        # 10 % OTM of 100 is the held 90 strike again
    res = roll(acct, entry, "up")
    assert not res["success"] and CSP_ROLL_REFUSAL in res["message"]


def test_a_roll_on_a_position_that_is_not_a_cash_secured_put_is_refused():
    from ba2_common.core.db import get_instance, update_instance
    acct, entry = open_csp()
    txn = get_instance(Transaction, entry.transaction_id)
    txn.option_strategy = "covered_call"
    update_instance(txn)
    to_up_day(acct)
    res = roll(acct, entry, "up")
    assert not res["success"] and "not a cash-secured put" in res["message"]


# ======================================================================================
# 4. THE SUBMIT GUARD ADMITS ONLY THE CSP ROLL SHAPE
# ======================================================================================
def _legs(intents=("buy_to_close", "sell_to_open"), right=OptionRight.PUT):
    sides = {"buy_to_close": OrderDirection.BUY, "sell_to_open": OrderDirection.SELL,
             "sell_to_close": OrderDirection.SELL, "buy_to_open": OrderDirection.BUY}
    return [OptionLeg(contract_symbol=ENTRY_PUT, side=sides[intents[0]], ratio_qty=1,
                      position_intent=intents[0], option_type=right, strike=90.0, expiry=E1,
                      underlying="XYZ"),
            OptionLeg(contract_symbol=OUT_PUT, side=sides[intents[1]], ratio_qty=1,
                      position_intent=intents[1], option_type=right, strike=85.0, expiry=E2,
                      underlying="XYZ")]


def test_the_guard_refuses_a_two_expiry_csp_roll_ticket_on_another_strategy():
    from ba2_common.core.db import get_instance, update_instance
    acct, entry = open_csp()
    txn = get_instance(Transaction, entry.transaction_id)
    txn.option_strategy = "short_put"
    update_instance(txn)
    with pytest.raises(ValueError, match="single expiry"):
        acct.submit_option_order(_legs(), quantity=1, order_type="limit", limit_price=-0.5,
                                 option_strategy=CSP_ROLL_STRATEGY,
                                 transaction_id=entry.transaction_id)


@pytest.mark.parametrize("intents", [("sell_to_open", "buy_to_close"),
                                     ("buy_to_close", "sell_to_close")])
def test_the_guard_refuses_any_other_two_expiry_shape(intents):
    acct, entry = open_csp()
    with pytest.raises(ValueError, match="single expiry"):
        acct.submit_option_order(_legs(intents), quantity=1, order_type="limit",
                                 limit_price=-0.5, option_strategy=CSP_ROLL_STRATEGY,
                                 transaction_id=entry.transaction_id)


def test_the_guard_still_refuses_two_expiries_under_any_other_tag():
    acct, entry = open_csp()
    with pytest.raises(ValueError, match="single expiry"):
        acct.submit_option_order(_legs(), quantity=1, order_type="limit", limit_price=-0.5,
                                 option_strategy="close", transaction_id=entry.transaction_id)


# ======================================================================================
# 5. THE READERS AFTER A ROLL
# ======================================================================================
def _condition(event, acct, entry, op, value):
    from ba2_common.core.TradeConditions import CONDITION_MAP
    from ba2_common.core.types import ExpertEventType
    cls = CONDITION_MAP[ExpertEventType(event)]
    return cls(account=acct, instrument_name="XYZ", expert_recommendation=_rec(),
               existing_order=entry, operator_str=op, value=value)


def test_days_to_expiry_reads_the_HELD_put_after_an_out_roll():
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    cond = _condition("days_to_expiry", acct, entry, "<=", 100)
    assert cond.evaluate()
    assert cond.calculated_value == (E2 - OUT_DAY).days


def test_the_roll_count_comes_from_order_history():
    acct, entry = open_csp()
    cond = _condition("option_roll_count", acct, entry, "<", 2)
    assert cond.evaluate() and cond.calculated_value == 0
    to_out_day(acct)
    acct.hold_next = True
    assert roll(acct, entry, "out")["success"]
    cond = _condition("option_roll_count", acct, entry, "<", 2)
    assert cond.evaluate() and cond.calculated_value == 0, "an unfilled ticket counts nothing"


def test_the_roll_count_counts_a_filled_roll():
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    cond = _condition("option_roll_count", acct, entry, "<", 1)
    assert not cond.evaluate() and cond.calculated_value == 1


def test_credit_decayed_pct_reads_a_single_leg_short_put():
    acct, entry = open_csp()
    to_up_day(acct)
    cond = _condition("credit_decayed_pct", acct, entry, ">=", 50)
    assert cond.evaluate()
    assert cond.calculated_value == pytest.approx((2.00 - 0.20) / 2.00 * 100)


def test_short_leg_delta_reads_the_held_put_and_refuses_bad_data():
    acct, entry = open_csp()
    to_out_day(acct)
    cond = _condition("short_leg_delta", acct, entry, ">=", 0.50)
    assert cond.evaluate() and cond.calculated_value == pytest.approx(0.55)
    acct.quotes[ENTRY_PUT] = OptionQuote(symbol=ENTRY_PUT, bid=2.9, ask=3.0, last=3.0,
                                         delta=-1.2)
    cond = _condition("short_leg_delta", acct, entry, ">=", 0.40)
    assert not cond.evaluate() and cond.calculated_value is None


def test_profit_loss_after_a_roll_is_the_whole_position_over_the_original_credit():
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    # cash: +2.00 - 3.00 + 3.60 = +2.60; the held 85 put costs 3.70 to flatten: -1.10
    # per share, over the 2.00 original credit = -55 %.
    acct.refresh_transactions()          # the one seam that records the entry's open price
    cond = _condition("profit_loss_percent", acct, entry, "<", 0)
    assert cond.evaluate()
    assert cond.calculated_value == pytest.approx(-55.0)


def test_the_max_loss_stamp_is_re_derived_from_fills_after_a_roll():
    from ba2_common.core.db import get_instance
    acct, entry = open_csp()
    assert entry.data["max_loss_per_contract"] == pytest.approx((90.0 - 2.00) * 100)
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    acct.refresh_transactions()
    # 85 strike, credits 2.00 - 3.00 + 3.60 = 2.60 -> (85 - 2.60) x 100
    assert get_instance(TradingOrder, entry.id).data["max_loss_per_contract"] == \
        pytest.approx(8240.0)


def test_close_option_closes_the_HELD_put_after_a_roll():
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    action = create_action(ExpertActionType.CLOSE_OPTION, "XYZ", acct, SimpleNamespace(),
                           entry, _rec())
    action.submit_to_broker = True
    action.execute()
    position, _, txn_id = acct.closed
    assert position.contract_symbol == OUT_PUT and position.quantity == pytest.approx(1.0)
    assert txn_id == entry.transaction_id


def test_an_unrolled_csp_is_read_exactly_as_before():
    from ba2_common.core.OptionRiskManagement import build_structure, is_rolled_short_put
    from ba2_common.core.db import get_instance
    acct, entry = open_csp()
    txn = get_instance(Transaction, entry.transaction_id)
    assert not is_rolled_short_put(txn)
    assert build_structure(txn).expiry == txn.expiry == E1


# ======================================================================================
# 6. FALL-THROUGH IN THE EVALUATOR
# ======================================================================================
def _evaluate(acct, entry, *actions):
    from ba2_common.core.TradeActionEvaluator import TradeActionEvaluator
    from ba2_common.core.db import get_instance
    txn = get_instance(Transaction, entry.transaction_id)
    ev = TradeActionEvaluator(account=acct, instrument_name="XYZ", existing_transactions=[txn])
    ev.expert_recommendation = _rec()
    ev.trade_actions = list(actions)
    return ev.execute(submit_to_broker=True)


def _roll_action(acct, entry, min_credit=10.0):
    return create_action(ExpertActionType.ROLL_SHORT_PUT_OUT, "XYZ", acct, SimpleNamespace(),
                         entry, _rec(), roll_min_credit_pct=min_credit, roll_max_count=3)


def _close_action(acct, entry):
    return create_action(ExpertActionType.CLOSE_OPTION, "XYZ", acct, SimpleNamespace(),
                         entry, _rec())


def test_a_successful_roll_supersedes_the_same_pass_close():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.closed = None
    results = _evaluate(acct, entry, _roll_action(acct, entry), _close_action(acct, entry))
    assert results[0]["success"]
    assert results[1]["data"]["superseded_by_roll"] is True
    assert acct.closed is None, "the close never reached the account"


def test_a_refused_roll_falls_through_to_the_close():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.rows[E2][85.0] = (2.90, 3.00, -0.35)      # a debit: refused
    acct.closed = None
    results = _evaluate(acct, entry, _roll_action(acct, entry), _close_action(acct, entry))
    assert not results[0]["success"]
    assert acct.closed is not None and acct.closed[0].contract_symbol == ENTRY_PUT


# ======================================================================================
# 7. REGISTRATION
# ======================================================================================
@pytest.mark.parametrize("at", ["roll_short_put_out", "roll_short_put_up"])
def test_the_roll_actions_are_option_actions_but_not_entries(at):
    assert is_option_action(at) and at in get_option_action_values()
    assert at not in get_option_entry_action_values()


@pytest.mark.parametrize("at", ["roll_short_put_out", "roll_short_put_up"])
def test_the_roll_actions_are_documented(at):
    from ba2_common.core.rules_documentation import get_action_type_documentation
    assert at in get_action_type_documentation()


def test_the_credit_floor_and_the_roll_cap_reach_the_action_config():
    from ba2_common.core.rule_builders import action_from_rule
    cfg = action_from_rule({"action_type": "roll_short_put_out",
                            "option_roll_min_credit_pct": 15.0,
                            "option_roll_max_count": 3})["act"]
    assert cfg == {"action_type": "roll_short_put_out", "roll_min_credit_pct": 15.0,
                   "roll_max_count": 3}


# ======================================================================================
# 8. REPLAY CAPTURE
# ======================================================================================
def test_a_roll_is_captured_as_one_option_action_and_rebuilds_with_its_floor():
    from datetime import datetime, timezone
    from ba2_common.core.replay import codec, option_action_record as oar
    from ba2_common.core.replay.context import CaptureHealth, capture_scope
    from ba2_common.core.replay.schemas import ReplayStatus

    class _Store:
        def __init__(self):
            self.health = CaptureHealth()
            self.submitted = []

        def submit(self, record, objects=None, observations=()):
            self.submitted.append((record, dict(objects or {}), list(observations)))

    now = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    meta = {"analysis_id": "a1", "attempt_id": "att-1", "session_id": "s1",
            "expert_class": "TradeManager", "expert_instance_id": 7, "symbol": "XYZ",
            "use_case": ReplayStatus.USE_CASE_OPEN_POSITIONS, "scheduled_at": now,
            "started_at": now}
    acct, entry = open_csp()
    to_out_day(acct)
    from ba2_common.core.types import OrderRecommendation
    action = create_action(ExpertActionType.ROLL_SHORT_PUT_OUT, "XYZ", acct,
                           OrderRecommendation.HOLD, entry, _rec(), roll_min_credit_pct=12.5,
                           roll_max_count=2)
    action.submit_to_broker = True
    store = _Store()
    with capture_scope(store, meta):
        result = action.execute()
    assert result["success"], result["message"]
    obs = [o for o in store.submitted[0][2] if o.observation.provider == "option_action"]
    assert len(obs) == 1
    encoded = codec.encode(obs[0].payload)
    payload = codec.decode(encoded.kind, encoded.data, encoded.meta)
    assert payload["inputs"]["action_class"] == "RollShortPutOutAction"
    assert payload["inputs"]["ctor_kwargs"]["roll_min_credit_pct"] == 12.5
    submits = payload["outcome"]["submits"]
    assert len(submits) == 1 and submits[0]["option_strategy"] == CSP_ROLL_STRATEGY
    rebuilt = oar.rebuild_option_action(payload, acct)
    assert type(rebuilt).__name__ == "RollShortPutOutAction"
    assert rebuilt.roll_min_credit_pct == 12.5 and rebuilt.roll_max_count == 2


def test_a_second_matching_roll_rule_does_not_roll_the_fresh_put_again():
    acct, entry = open_csp()
    to_out_day(acct)
    before = len(acct.submitted)
    results = _evaluate(acct, entry, _roll_action(acct, entry), _roll_action(acct, entry))
    assert results[0]["success"]
    assert results[1]["data"]["superseded_by_roll"] is True
    assert len(acct.submitted) == before + 1


# ======================================================================================
# 9. REVIEW 2026-12-15 (C1-C2, I1-I6, M1-M6)
# ======================================================================================
# -- C1: the credit invariant on the price the broker will actually see -------------------
def test_the_roll_limit_is_rounded_to_the_cent_toward_the_fill_never_toward_more_credit():
    from ba2_common.core.option_lifecycle import csp_roll_limit
    assert csp_roll_limit(-0.605) == pytest.approx(-0.60)       # less credit, not -0.61
    assert csp_roll_limit(-0.60000000001) == pytest.approx(-0.60)
    assert csp_roll_limit(-0.004) == 0.0                         # a sub-tick credit is no credit
    assert csp_roll_limit(0.301) == pytest.approx(0.31)


@pytest.mark.parametrize("net", [-0.004, -0.0099])
def test_a_credit_below_one_tick_is_refused_whatever_the_floor(net):
    why = csp_roll_credit_refusal(net, entry_credit=0.02, min_credit_pct=1.0)
    assert why is not None and "tick" in why


def test_one_tick_of_credit_is_enough_when_the_floor_allows_it():
    assert csp_roll_credit_refusal(-0.01, entry_credit=0.10, min_credit_pct=5.0) is None


def test_a_sub_tick_roll_is_refused_before_the_broker():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.rows[E2][85.0] = (3.004, 3.10, -0.35)       # nets -0.004: rounds to even money
    before = len(acct.submitted)
    res = roll(acct, entry, "out", min_credit=0.1)
    assert not res["success"] and CSP_ROLL_REFUSAL in res["message"]
    assert len(acct.submitted) == before


def test_the_floor_is_checked_on_the_rounded_limit_and_the_rounded_limit_is_sent():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.rows[E2][85.0] = (3.605, 3.70, -0.35)       # raw -0.605, sent -0.60
    # 30.1 % of 2.00 = 0.602: the raw credit clears it, the credit actually sent does not.
    res = roll(acct, entry, "out", min_credit=30.1)
    assert not res["success"] and "roll_min_credit_pct" in res["message"]
    res = roll(acct, entry, "out", min_credit=10.0)
    assert res["success"], res["message"]
    assert acct.submitted[-1][0].limit_price == pytest.approx(-0.60)


# -- C2: a working roll ticket blocks a second buy-back -------------------------------------
def test_a_working_roll_ticket_suppresses_the_same_pass_close():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.hold_next = True
    assert roll(acct, entry, "out")["success"]          # the ticket now rests at the broker
    acct.closed = None
    results = _evaluate(acct, entry, _roll_action(acct, entry), _close_action(acct, entry))
    assert not results[0]["success"] and "still working" in results[0]["message"]
    assert results[1]["data"]["superseded_by_roll"] is True
    assert acct.closed is None, "no second buy_to_close behind the resting roll"


def test_close_option_refuses_while_a_roll_ticket_is_working():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.hold_next = True
    assert roll(acct, entry, "out")["success"]
    acct.closed = None
    res = _close_action(acct, entry).execute()
    assert not res["success"] and "roll" in res["message"]
    assert acct.closed is None


def test_close_option_without_a_roll_ticket_is_unchanged():
    acct, entry = open_csp()
    acct.closed = None
    action = _close_action(acct, entry)
    action.submit_to_broker = True
    assert action.execute()["success"]
    assert acct.closed[0].contract_symbol == ENTRY_PUT


# -- I1: a partially filled roll ------------------------------------------------------------
def _partially_rolled():
    acct, entry = open_csp(sizing=20.0)
    assert float(entry.quantity) == 2.0, "the fixture needs a 2-contract position"
    to_out_day(acct)
    acct.partial_next = 1
    assert roll(acct, entry, "out")["success"]
    assert held(entry.transaction_id) == {ENTRY_PUT: -1.0, OUT_PUT: -1.0}
    return acct, entry


def test_close_option_after_a_partial_roll_closes_each_held_put_by_its_own_quantity():
    acct, entry = _partially_rolled()
    acct.closes = []
    action = _close_action(acct, entry)
    action.submit_to_broker = True
    res = action.execute()
    assert res["success"], res["message"]
    assert sorted((p.contract_symbol, p.quantity) for p, _, _ in acct.closes) == [
        (ENTRY_PUT, 1.0), (OUT_PUT, 1.0)], "never the entry's 2 contracts of the old put"
    assert all(t == entry.transaction_id for _, _, t in acct.closes)


def test_a_partially_rolled_position_is_not_rolled_again():
    acct, entry = _partially_rolled()
    acct.today = OUT_DAY + timedelta(days=3)
    before = len(acct.submitted)
    res = roll(acct, entry, "out")
    assert not res["success"] and "not ONE held short put" in res["message"]
    assert len(acct.submitted) == before


# -- I2: bookkeeping after the broker accepted the roll ---------------------------------------
def test_a_bookkeeping_failure_after_submit_still_reports_the_roll(monkeypatch):
    import ba2_common.core.TradeActions as TA

    def boom(*a, **k):
        raise RuntimeError("record store down")

    monkeypatch.setattr(TA, "build_exit_record", boom)
    acct, entry = open_csp()
    to_out_day(acct)
    acct.closed = None
    results = _evaluate(acct, entry, _roll_action(acct, entry), _close_action(acct, entry))
    assert results[0]["success"], results[0]["message"]
    assert results[0]["data"]["rolled_transaction_ids"] == [entry.transaction_id]
    assert "record store down" in results[0]["data"]["bookkeeping_error"]
    assert results[1]["data"]["superseded_by_roll"] is True
    assert acct.closed is None


# -- I5: the increment is a pending charge while the ticket works ------------------------------
def test_an_up_roll_increment_is_charged_to_the_sleeve_until_its_ticket_resolves(monkeypatch):
    import ba2_common.core.OptionRiskManagement as ORM
    import ba2_common.core.TradeActions as TA
    from ba2_common.core.db import get_instance, update_instance

    seen = {}

    def admit(**kw):
        seen.update(kw)
        cand = ORM.CandidateStructure(underlying=kw["underlying"], strategy=kw["option_strategy"],
                                      max_loss=kw["max_loss"], notional=kw["notional"],
                                      short_put_assignment=kw["short_put_assignment"],
                                      is_defined_risk=True)
        return ORM.OptionEntryVerdict(True, "", ORM.RAIL_OK, "ok", cand, None)

    monkeypatch.setattr(ORM, "admit_option_increment", admit)
    monkeypatch.setattr(TA._RollShortPutAction, "_option_risk_manager",
                        lambda self: (object(), 4242))
    ORM.reset_pending_charges()
    try:
        acct, entry = open_csp()
        to_up_day(acct)
        acct.hold_next = True
        assert roll(acct, entry, "up")["success"]
        owed = ORM.pending_charges(4242)
        assert [c.strategy for c in owed] == [CSP_ROLL_STRATEGY]
        assert owed[0].max_loss == pytest.approx(1000.0 - 130.0)
        assert [c.strategy for c in ORM._prune_pending(4242, [])] == [CSP_ROLL_STRATEGY]
        ticket = get_instance(TradingOrder, acct.submitted[-1][0].id)
        ticket.status = OrderStatus.FILLED
        update_instance(ticket)
        assert ORM._prune_pending(4242, []) == [], "a resolved ticket is the book's to count"
    finally:
        ORM.reset_pending_charges()


# -- I6: a hard cap in the action -----------------------------------------------------------
def test_a_roll_without_a_max_count_is_refused():
    acct, entry = open_csp()
    to_out_day(acct)
    res = roll(acct, entry, "out", max_count=None)
    assert not res["success"] and "roll_max_count" in res["message"]


def test_the_max_count_caps_the_rolls_even_without_a_count_condition():
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out", max_count=1)["success"]
    acct.today = OUT_DAY + timedelta(days=3)
    res = roll(acct, entry, "out", max_count=1)
    assert not res["success"] and "roll_max_count" in res["message"]


def _second_up_setup(acct):
    acct.spot = 120.0                                  # 10 % OTM -> 108 -> the 110 put
    acct.rows[E1][110.0] = (2.00, 2.10, -0.30)
    acct.quotes[UP_PUT] = OptionQuote(symbol=UP_PUT, bid=0.25, ask=0.30, last=0.30, delta=-0.05)


def test_one_roll_per_position_per_day():
    acct, entry = open_csp()
    to_up_day(acct)
    assert roll(acct, entry, "up")["success"]
    _second_up_setup(acct)
    res = roll(acct, entry, "up")
    assert not res["success"] and "already rolled" in res["message"]
    acct.today = UP_DAY + timedelta(days=1)
    assert roll(acct, entry, "up")["success"]


# -- M1/M2: the increment is measured from the reserve already held, by the multiplier ------------
def test_an_up_roll_after_an_out_roll_down_only_reserves_above_the_level_already_held():
    from ba2_common.core.db import get_instance
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]            # 90 -> 85: the 90 reserve stands
    acct.today = OUT_DAY + timedelta(days=5)
    acct.spot = 112.0                                     # 10 % OTM -> 100.8 -> the 100 put
    acct.rows[E2][100.0] = (1.50, 1.60, -0.30)
    acct.quotes[OUT_PUT] = OptionQuote(symbol=OUT_PUT, bid=0.15, ask=0.20, last=0.20,
                                       delta=-0.05)
    res = roll(acct, entry, "up")
    assert res["success"], res["message"]
    assert res["data"]["reserve_increment"] == pytest.approx((100.0 - 90.0) * 100)
    assert get_instance(TradingOrder, acct.submitted[-1][0].id).data["option_reserve"] == \
        pytest.approx(1000.0)


def test_the_increment_uses_the_position_multiplier():
    from ba2_common.core.db import get_instance, update_instance
    acct, entry = open_csp()
    txn = get_instance(Transaction, entry.transaction_id)
    txn.multiplier = 10
    update_instance(txn)
    to_up_day(acct)
    res = roll(acct, entry, "up")
    assert res["success"], res["message"]
    assert res["data"]["reserve_increment"] == pytest.approx((100.0 - 90.0) * 10)
    assert acct.bp_asked[-1] == pytest.approx(100.0 - 1.30 * 10)


# -- M3/M4/M5 ---------------------------------------------------------------------------------
def test_a_selection_box_missing_a_key_is_refused_by_name():
    from ba2_common.core.db import update_instance
    acct, entry = open_csp()
    spec = dict(entry.data[ORDER_CSP_ROLL_SPEC_KEY])
    del spec["dte_max"]
    entry.data = dict(entry.data, **{ORDER_CSP_ROLL_SPEC_KEY: spec})
    update_instance(entry)
    to_out_day(acct)
    res = roll(acct, entry, "out")
    assert not res["success"] and "dte_max" in res["message"]


def test_an_up_roll_on_the_expiry_day_is_refused():
    acct, entry = open_csp()
    to_up_day(acct)
    acct.today = E1
    res = roll(acct, entry, "up")
    assert not res["success"] and CSP_ROLL_REFUSAL in res["message"]
    assert "expir" in res["message"]


def test_a_crossed_quote_is_refused():
    acct, entry = open_csp()
    to_out_day(acct)
    acct.quotes[ENTRY_PUT] = OptionQuote(symbol=ENTRY_PUT, bid=3.10, ask=3.00, last=3.0,
                                         delta=-0.55)
    res = roll(acct, entry, "out")
    assert not res["success"] and "crossed" in res["message"]


def test_a_locked_quote_is_priced_like_any_other():
    """bid == ask is what the backtest's historical store synthesizes for every row (the bar's
    close), so refusing it would make every backtest roll impossible."""
    acct, entry = open_csp()
    to_out_day(acct)
    acct.quotes[ENTRY_PUT] = OptionQuote(symbol=ENTRY_PUT, bid=3.00, ask=3.00, last=3.0,
                                         delta=-0.55)
    assert roll(acct, entry, "out")["success"]


def test_quotes_minutes_apart_are_refused():
    from datetime import datetime, timezone
    acct, entry = open_csp()
    to_out_day(acct)
    t0 = datetime(2024, 6, 28, 14, 0, tzinfo=timezone.utc)
    acct.quotes[ENTRY_PUT] = OptionQuote(symbol=ENTRY_PUT, bid=2.90, ask=3.00, last=3.0,
                                         delta=-0.55, timestamp=t0)
    acct.chain_quote_time = t0 + timedelta(minutes=10)
    res = roll(acct, entry, "out")
    assert not res["success"] and "apart" in res["message"]
    acct.chain_quote_time = t0 + timedelta(seconds=30)
    assert roll(acct, entry, "out")["success"]


# -- M6: the position's open quantity after a roll ---------------------------------------------
def test_the_open_quantity_of_a_rolled_put_counts_contracts_held_not_ticket_rows():
    from ba2_common.core.db import get_instance
    acct, entry = open_csp()
    to_out_day(acct)
    assert roll(acct, entry, "out")["success"]
    assert get_instance(Transaction, entry.transaction_id).get_current_open_qty() == -1.0


def test_the_open_quantity_after_a_partial_roll_is_every_short_put_held():
    from ba2_common.core.db import get_instance
    _, entry = _partially_rolled()
    assert get_instance(Transaction, entry.transaction_id).get_current_open_qty() == -2.0
