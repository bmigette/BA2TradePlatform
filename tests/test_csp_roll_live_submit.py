"""A CSP roll reaches every live broker as ONE ticket (design 2026-12-15 csp-roll §5).

The roll is buy_to_close the held put + sell_to_open the replacement, on the SAME transaction,
tagged ``csp_roll``. An OUT roll spans two expiries; the shared submit guard admits that shape
for a cash-secured put and nothing else. These tests send the real two-expiry ticket through the
real account adapters, faked only at the broker wire:

* IBKR: one BAG combo, two combo legs of different expiries, a negative (credit) limit;
* Alpaca: one MLEG request, two legs, a negative limit;
* TastyTrade: not an options account (``AccountInterface``, not ``OptionsAccountInterface``);
  the roll action refuses there before anything is built.
"""
import threading
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from ba2_common.core import ibkr_mapping as M
from ba2_common.core.option_lifecycle import CSP_ROLL_STRATEGY
from ba2_common.core.option_types import OptionLeg
from ba2_trade_platform.core.db import add_instance, get_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.types import (
    AssetClass, OptionRight, OrderDirection, OrderStatus, OrderType, TransactionStatus,
)


def _put_leg(root, expiry, strike, intent):
    side = OrderDirection.BUY if intent.startswith("buy") else OrderDirection.SELL
    return OptionLeg(contract_symbol=M.build_occ(root, expiry, OptionRight.PUT, strike), side=side,
                     ratio_qty=1, position_intent=intent, option_type=OptionRight.PUT,
                     strike=strike, expiry=expiry, underlying=root)


# ======================================================================= IBKR
class TestIBKR:
    def test_an_out_roll_is_one_bag_with_two_expiries_on_the_same_transaction(self, monkeypatch):
        from tests.test_ibkr_options import EXP_FAR, EXP_NEAR, ref_of, rows, seed_chain, ymd
        from tests.ibkr_helpers import make_account

        account, fake = make_account(monkeypatch)
        try:
            fake.add_stock("AAPL", 265598)
            fake.add_option_chain("AAPL", [ymd(EXP_NEAR), ymd(EXP_FAR)], [140.0, 150.0, 160.0],
                                  under_con_id=265598)
            seed_chain(fake)
            entry = account.submit_option_order(
                [_put_leg("AAPL", EXP_NEAR, 150.0, "sell_to_open")], 1, "limit", 2.0,
                option_strategy="cash_secured_put")
            assert entry is not None
            fake.simulate_fill(ref_of(account, entry), price=2.0)
            account.refresh_orders()
            txn_id = get_instance(TradingOrder, entry.id).transaction_id

            placed_before = len([p for p in fake.placed if not p["modification"]])
            legs = [_put_leg("AAPL", EXP_NEAR, 150.0, "buy_to_close"),
                    _put_leg("AAPL", EXP_FAR, 140.0, "sell_to_open")]
            parent = account.submit_option_order(legs, 1, "limit", -0.50,
                                                 option_strategy=CSP_ROLL_STRATEGY,
                                                 transaction_id=txn_id)
            assert parent is not None
            new = [p for p in fake.placed if not p["modification"]][placed_before:]
            assert len(new) == 1, "the roll is exactly ONE broker order"
            p = new[0]
            assert (p["sec_type"], p["orderType"], p["qty"]) == ("BAG", "LMT", 1.0)
            assert p["lmt"] == pytest.approx(-0.50)
            assert [side for _, _, side in p["combo_legs"]] == ["BUY", "SELL"]
            row = get_instance(TradingOrder, parent.id)
            assert row.transaction_id == txn_id and row.option_strategy == CSP_ROLL_STRATEGY
            kids = rows(account, parent_order_id=parent.id)
            assert {k.contract_symbol for k in kids} == {l.contract_symbol for l in legs}
        finally:
            account.close()


    def test_a_credit_that_rounds_to_even_money_is_never_placed(self, monkeypatch):
        """Review 2026-12-15 C1: _signed_round turns -0.004 into -0.0 -- an even-money BAG."""
        from tests.test_ibkr_options import EXP_FAR, EXP_NEAR, ref_of, seed_chain, ymd
        from tests.ibkr_helpers import make_account

        account, fake = make_account(monkeypatch)
        try:
            fake.add_stock("AAPL", 265598)
            fake.add_option_chain("AAPL", [ymd(EXP_NEAR), ymd(EXP_FAR)], [140.0, 150.0, 160.0],
                                  under_con_id=265598)
            seed_chain(fake)
            entry = account.submit_option_order(
                [_put_leg("AAPL", EXP_NEAR, 150.0, "sell_to_open")], 1, "limit", 2.0,
                option_strategy="cash_secured_put")
            fake.simulate_fill(ref_of(account, entry), price=2.0)
            account.refresh_orders()
            txn_id = get_instance(TradingOrder, entry.id).transaction_id
            placed_before = len([p for p in fake.placed if not p["modification"]])
            legs = [_put_leg("AAPL", EXP_NEAR, 150.0, "buy_to_close"),
                    _put_leg("AAPL", EXP_FAR, 140.0, "sell_to_open")]
            try:
                parent = account.submit_option_order(legs, 1, "limit", -0.004,
                                                     option_strategy=CSP_ROLL_STRATEGY,
                                                     transaction_id=txn_id)
            except Exception:       # a loud refusal is as good as a failed row
                parent = None
            assert len([p for p in fake.placed if not p["modification"]]) == placed_before
            if parent is not None:
                assert get_instance(TradingOrder, parent.id).status not in (
                    OrderStatus.ACCEPTED, OrderStatus.OPEN, OrderStatus.FILLED)
        finally:
            account.close()

    @pytest.mark.parametrize("limit", [-0.004, -0.0049])
    def test_the_combo_limit_refuses_a_credit_that_rounds_away(self, limit):
        from ba2_trade_platform.modules.accounts.ibkr_options import IBKROptionsMixin
        with pytest.raises(ValueError, match="credit"):
            IBKROptionsMixin._combo_limit(limit, IBKROptionsMixin._COMBO_RULES)

    def test_the_combo_limit_keeps_a_real_credit_and_a_debit(self):
        from ba2_trade_platform.modules.accounts.ibkr_options import IBKROptionsMixin
        rules = IBKROptionsMixin._COMBO_RULES
        assert IBKROptionsMixin._combo_limit(-0.50, rules) == pytest.approx(-0.50)
        assert IBKROptionsMixin._combo_limit(0.30, rules) == pytest.approx(0.30)


# ======================================================================= Alpaca
def _alpaca(account_id):
    from ba2_trade_platform.modules.accounts.AlpacaAccount import AlpacaAccount
    acct = AlpacaAccount.__new__(AlpacaAccount)        # bypass __init__/DB/network
    acct.id = account_id
    acct._settings_cache = {"api_key": "k", "api_secret": "s", "paper_account": True,
                            "data_feed": "iex"}
    acct._balance_cache_lock = threading.RLock()
    acct._balance_cache_time = 0.0
    return acct


class TestAlpaca:
    def test_an_out_roll_is_one_mleg_request_with_two_expiries(self, mock_account_def):
        from alpaca.trading.enums import OrderClass

        near = date.today() + timedelta(days=14)
        far = date.today() + timedelta(days=45)
        txn_id = add_instance(Transaction(symbol="AAPL", quantity=-1, side=OrderDirection.SELL,
                                          status=TransactionStatus.OPENED, multiplier=100,
                                          option_strategy="cash_secured_put",
                                          asset_class=AssetClass.OPTION, expiry=near))
        held = M.build_occ("AAPL", near, OptionRight.PUT, 150.0)
        add_instance(TradingOrder(account_id=mock_account_def.id, symbol="AAPL", quantity=1,
                                  side=OrderDirection.SELL, order_type=OrderType.SELL_LIMIT,
                                  status=OrderStatus.FILLED, filled_qty=1, open_price=2.0,
                                  limit_price=2.0, asset_class=AssetClass.OPTION,
                                  multiplier=100, contract_symbol=held,
                                  option_type=OptionRight.PUT, strike=150.0, expiry=near,
                                  position_intent="sell_to_open",
                                  option_strategy="cash_secured_put", transaction_id=txn_id))
        acct = _alpaca(mock_account_def.id)
        requests = []

        class FakeClient:
            def submit_order(self, req):
                requests.append(req)
                return SimpleNamespace(
                    id="parent-broker", side=None, type="limit", status="accepted", qty="1",
                    filled_qty="0", order_class="mleg",
                    legs=[SimpleNamespace(id=f"leg-{i}", symbol=l.symbol, side=getattr(l.side, "value", l.side),
                                          type="limit", status="accepted", qty="1",
                                          filled_qty="0")
                          for i, l in enumerate(req.legs)])
        acct.client = FakeClient()

        legs = [_put_leg("AAPL", near, 150.0, "buy_to_close"),
                _put_leg("AAPL", far, 140.0, "sell_to_open")]
        parent = acct.submit_option_order(legs, 1, "limit", -0.50,
                                          option_strategy=CSP_ROLL_STRATEGY,
                                          transaction_id=txn_id)
        assert parent is not None
        assert len(requests) == 1, "the roll is exactly ONE broker request"
        req = requests[0]
        assert req.order_class == OrderClass.MLEG
        assert float(req.limit_price) == pytest.approx(-0.50)
        assert [l.symbol for l in req.legs] == [l.contract_symbol for l in legs]
        assert get_instance(TradingOrder, parent.id).transaction_id == txn_id

    def test_the_same_two_expiry_ticket_is_refused_on_a_non_csp_transaction(self,
                                                                            mock_account_def):
        near = date.today() + timedelta(days=14)
        far = date.today() + timedelta(days=45)
        txn_id = add_instance(Transaction(symbol="AAPL", quantity=-1, side=OrderDirection.SELL,
                                          status=TransactionStatus.OPENED, multiplier=100,
                                          option_strategy="short_put",
                                          asset_class=AssetClass.OPTION, expiry=near))
        acct = _alpaca(mock_account_def.id)
        sent = []
        acct.client = SimpleNamespace(submit_order=lambda req: sent.append(req))
        legs = [_put_leg("AAPL", near, 150.0, "buy_to_close"),
                _put_leg("AAPL", far, 140.0, "sell_to_open")]
        with pytest.raises(ValueError, match="single expiry"):
            acct.submit_option_order(legs, 1, "limit", -0.50, option_strategy=CSP_ROLL_STRATEGY,
                                     transaction_id=txn_id)
        assert sent == []


    @pytest.mark.parametrize("limit", [-0.004, -0.0099])
    def test_a_credit_mleg_limit_that_rounds_to_even_money_is_refused_as_a_credit(self, limit):
        from ba2_trade_platform.modules.accounts.AlpacaAccount import AlpacaAccount
        with pytest.raises(ValueError, match="credit"):
            AlpacaAccount._round_option_limit(limit, up=True)

    def test_a_credit_mleg_limit_on_the_grid_is_unchanged(self):
        from ba2_trade_platform.modules.accounts.AlpacaAccount import AlpacaAccount
        assert AlpacaAccount._round_option_limit(-0.60, up=True) == pytest.approx(-0.60)
        assert AlpacaAccount._round_option_limit(-0.605, up=True) == pytest.approx(-0.60)


# ======================================================================= TastyTrade
def test_tastytrade_is_not_an_options_account_so_the_roll_refuses():
    from ba2_common.core.TradeActions import create_action
    from ba2_common.core.interfaces.OptionsAccountInterface import OptionsAccountInterface
    from ba2_common.core.types import ExpertActionType
    from ba2_trade_platform.modules.accounts.TastyTradeAccount import TastyTradeAccount

    assert not issubclass(TastyTradeAccount, OptionsAccountInterface)
    acct = TastyTradeAccount.__new__(TastyTradeAccount)
    acct.id = 1
    entry = TradingOrder(id=1, account_id=1, symbol="AAPL", quantity=1, side=OrderDirection.SELL,
                         order_type=OrderType.SELL_LIMIT, status=OrderStatus.FILLED,
                         transaction_id=1, asset_class=AssetClass.OPTION)
    rec = SimpleNamespace(id=1, instance_id=None, data=None, price_at_date=None,
                          expected_profit_percent=None, recommended_action=None)
    for at in (ExpertActionType.ROLL_SHORT_PUT_OUT, ExpertActionType.ROLL_SHORT_PUT_UP):
        action = create_action(at, "AAPL", acct, None, entry, rec, roll_min_credit_pct=10.0)
        result = action.execute()
        assert not result["success"]
        assert "does not support options" in result["message"]
