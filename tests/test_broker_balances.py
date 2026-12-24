"""Overview "Broker balances" widget: per-broker field mapping, missing fields, failed fetches,
redaction, and the phone layout's CSS. No broker is contacted: TastyTrade gets a fake session
returning a RAW dasherized payload, Alpaca a real alpaca-py ``TradeAccount``, IBKR the FakeIB."""
import asyncio
import inspect
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from alpaca.trading.enums import AccountStatus
from alpaca.trading.models import TradeAccount

from ba2_trade_platform.log_redaction import REDACTED
from ba2_trade_platform.modules.accounts import broker_balances as bb
from ba2_trade_platform.modules.accounts.AlpacaAccount import AlpacaAccount
from ba2_trade_platform.modules.accounts.TastyTradeAccount import TastyTradeAccount
from ba2_trade_platform.ui.utils import broker_balances_view as view
from ba2_trade_platform.ui.utils.responsive import PHONE_MAX_WIDTH_PX
from tests.ibkr_fakes import FakeIB  # noqa: F401
from tests.ibkr_helpers import ACCOUNT_ID as IBKR_ACCOUNT_ID, ibkr_logs, make_account  # noqa: F401

TT_ACCOUNT_NUMBER = "5WX98765"
TT_REFRESH_TOKEN = "rt-very-secret-refresh-token-value"

# The owner's prod example (2026-12-17), as TastyTrade's API sends it: dasherized keys, strings.
OWNER_PAYLOAD = {
    "account-number": TT_ACCOUNT_NUMBER,
    "cash-settle-balance": "222.87",
    "cash-available-to-withdraw": "220.61",
    "total-settle-balance": "-7389.21",
    "intraday-equities-cash-amount": "-260.22",
    "cash-balance": "-7649.43",
    "pending-cash": "0.0",
    "pending-cash-effect": "None",
    "pending-margin-interest": "2.26",
    "equity-buying-power": "878.05",
    "derivative-buying-power": "439.02",
    "net-liquidating-value": "6389.44",
    "long-equity-value": "14038.87",
}


def _amounts(rows):
    return {r.raw_field: r.amount for r in rows}


# --------------------------------------------------------------------------- TastyTrade mapping
class TestTastyTradeMapping:
    def test_owner_example_maps_every_field_in_order(self):
        rows = bb.tastytrade_rows(OWNER_PAYLOAD)
        assert [r.raw_field for r in rows] == [
            "cash-settle-balance", "cash-available-to-withdraw", "total-settle-balance",
            "intraday-equities-cash-amount", "cash-balance", "pending-cash", "pending-margin-interest",
            "equity-buying-power", "derivative-buying-power", "net-liquidating-value"]
        assert _amounts(rows) == {
            "cash-settle-balance": 222.87, "cash-available-to-withdraw": 220.61,
            "total-settle-balance": -7389.21, "intraday-equities-cash-amount": -260.22,
            "cash-balance": -7649.43, "pending-cash": 0.0, "pending-margin-interest": 2.26,
            "equity-buying-power": 878.05, "derivative-buying-power": 439.02,
            "net-liquidating-value": 6389.44}
        assert all(r.problem is None for r in rows)
        assert rows[0].label == "Cash Settle Balance"

    def test_nlv_meaning_derives_holdings_from_nlv_minus_cash(self):
        nlv = bb.tastytrade_rows(OWNER_PAYLOAD)[-1]
        assert nlv.meaning == "Total account equity: holdings $14,038.87 + cash -$7,649.43"

    def test_nlv_meaning_stays_static_when_cash_is_missing(self):
        payload = {k: v for k, v in OWNER_PAYLOAD.items() if k != "cash-balance"}
        nlv = bb.tastytrade_rows(payload)[-1]
        assert nlv.meaning == "Total account equity (holdings + cash)"
        assert "14,038" not in nlv.meaning

    def test_missing_field_is_listed_as_unknown_never_zero(self):
        payload = {k: v for k, v in OWNER_PAYLOAD.items() if k != "intraday-equities-cash-amount"}
        row = {r.raw_field: r for r in bb.tastytrade_rows(payload)}["intraday-equities-cash-amount"]
        assert row.amount is None and row.problem == bb.NOT_RETURNED

    def test_unparseable_value_is_named(self):
        row = {r.raw_field: r for r in bb.tastytrade_rows({**OWNER_PAYLOAD, "pending-cash": "n/a"})}["pending-cash"]
        assert row.amount is None and "n/a" in row.problem

    def test_debit_effect_signs_pending_cash_as_the_sdk_does(self):
        rows = bb.tastytrade_rows({**OWNER_PAYLOAD, "pending-cash": "150.00", "pending-cash-effect": "Debit"})
        assert _amounts(rows)["pending-cash"] == -150.0
        rows = bb.tastytrade_rows({**OWNER_PAYLOAD, "pending-cash": "150.00", "pending-cash-effect": "Credit"})
        assert _amounts(rows)["pending-cash"] == 150.0

    def test_sign_list_matches_the_sdk_validator(self):
        """The SDK signs exactly these fields from their -effect keys; if it ever signs more,
        the widget must follow."""
        from tastytrade.account import AccountBalance
        source = inspect.getsource(AccountBalance)
        signed = re.search(r'set_sign_for\(data, \[([^\]]*)\]\)', source).group(1)
        sdk_fields = sorted(s.strip().strip('"\'').replace('_', '-') for s in signed.split(','))
        assert sdk_fields == sorted(bb.TASTYTRADE_EFFECT_SIGNED)

    def test_sdk_still_has_the_raw_get_used_for_the_payload(self):
        from tastytrade.session import Session
        assert inspect.iscoroutinefunction(Session._get)


def _tt_account(session_get):
    acct = object.__new__(TastyTradeAccount)
    acct.id = 3
    acct._authentication_error = None
    acct._session = SimpleNamespace(_get=session_get)
    acct._account = SimpleNamespace(account_number=TT_ACCOUNT_NUMBER)
    acct._settings_cache = {"client_secret": "cs-super-secret-value", "refresh_token": TT_REFRESH_TOKEN,
                            "account_id": TT_ACCOUNT_NUMBER, "is_test": False}
    acct._run_async = lambda coro, timeout=None: asyncio.run(coro)
    return acct


class TestTastyTradeAccount:
    def test_reads_the_raw_balances_endpoint(self):
        session_get = AsyncMock(return_value=dict(OWNER_PAYLOAD))
        rows = _tt_account(session_get).get_broker_balances()
        session_get.assert_awaited_once_with(f"/accounts/{TT_ACCOUNT_NUMBER}/balances/USD")
        assert _amounts(rows)["total-settle-balance"] == -7389.21
        assert all(TT_ACCOUNT_NUMBER not in (r.label + r.meaning) for r in rows)

    def test_fetch_error_is_raised_redacted(self, ibkr_logs):
        session_get = AsyncMock(side_effect=RuntimeError(
            f"GET https://api.tastyworks.com/accounts/{TT_ACCOUNT_NUMBER}/balances/USD failed; "
            f"token {TT_REFRESH_TOKEN}"))
        with pytest.raises(bb.BrokerBalancesError) as caught:
            _tt_account(session_get).get_broker_balances()
        text = str(caught.value)
        assert TT_ACCOUNT_NUMBER not in text and TT_REFRESH_TOKEN not in text
        assert REDACTED in text and "balances/USD failed" in text
        logged = ibkr_logs.text()
        assert "broker balances could not be read" in logged
        assert TT_ACCOUNT_NUMBER not in logged and TT_REFRESH_TOKEN not in logged

    def test_empty_sdk_error_gets_the_scope_diagnosis(self):
        from tastytrade.utils import TastytradeError
        with pytest.raises(bb.BrokerBalancesError, match="broker-balances fetch"):
            _tt_account(AsyncMock(side_effect=TastytradeError(""))).get_broker_balances()

    def test_unauthenticated_account_raises(self):
        acct = _tt_account(AsyncMock())
        acct._session = None
        acct._authentication_error = f"Account {TT_ACCOUNT_NUMBER} not found on TastyTrade."
        with pytest.raises(bb.BrokerBalancesError) as caught:
            acct.get_broker_balances()
        assert "not authenticated" in str(caught.value) and TT_ACCOUNT_NUMBER not in str(caught.value)


# --------------------------------------------------------------------------- Alpaca
ALPACA_KEY = "PKABCDEFGHIJKLMNOP12"
ALPACA_SECRET = "alpaca-secret-0123456789abcdef"


def _trade_account(**overrides):
    kwargs = dict(
        id=uuid4(), account_number="PA9999999", status=AccountStatus.ACTIVE,
        cash="-973.40", long_market_value="3038.12", short_market_value="0",
        initial_margin="1519.06", maintenance_margin="911.44",
        pending_transfer_in="0", pending_transfer_out="0", accrued_fees="1.37",
        regt_buying_power="869.00", buying_power="2077.00", daytrading_buying_power="0",
        non_marginable_buying_power="0", options_buying_power="434.50",
        last_equity="2050.00", equity="2064.72", multiplier="2")
    kwargs.update(overrides)
    return TradeAccount(**kwargs)


def _alpaca_account(get_account):
    acct = object.__new__(AlpacaAccount)
    acct.id = 1
    acct.client = MagicMock()
    acct.client.get_account.side_effect = get_account
    acct._authentication_error = None
    acct._settings_cache = {"api_key": ALPACA_KEY, "api_secret": ALPACA_SECRET, "paper_account": False}
    return acct


class TestAlpaca:
    def test_native_fields_in_display_order(self):
        rows = _alpaca_account(lambda: _trade_account()).get_broker_balances()
        assert [r.raw_field for r in rows] == [
            "cash", "long_market_value", "short_market_value", "initial_margin", "maintenance_margin",
            "pending_transfer_in", "pending_transfer_out", "accrued_fees", "regt_buying_power",
            "buying_power", "daytrading_buying_power", "non_marginable_buying_power",
            "options_buying_power", "last_equity", "equity"]
        amounts = _amounts(rows)
        assert amounts["cash"] == -973.40 and amounts["regt_buying_power"] == 869.0
        assert amounts["buying_power"] == 2077.0 and amounts["equity"] == 2064.72
        regt = {r.raw_field: r for r in rows}["regt_buying_power"]
        assert "what Alpaca checks for new stock orders" in regt.meaning
        assert all(r.meaning for r in rows)

    def test_a_field_alpaca_did_not_send_is_unknown(self):
        rows = _alpaca_account(lambda: _trade_account(pending_transfer_out=None,
                                                      options_buying_power=None)).get_broker_balances()
        by = {r.raw_field: r for r in rows}
        assert by["pending_transfer_out"].amount is None
        assert by["pending_transfer_out"].problem == bb.NOT_RETURNED
        assert by["options_buying_power"].amount is None
        assert by["cash"].amount == -973.40

    def test_fetch_error_is_raised_redacted(self):
        def boom():
            raise ConnectionError(f"401 for key {ALPACA_KEY} / {ALPACA_SECRET}")
        with pytest.raises(bb.BrokerBalancesError) as caught:
            _alpaca_account(boom).get_broker_balances()
        text = str(caught.value)
        assert ALPACA_KEY not in text and ALPACA_SECRET not in text and "401" in text

    def test_unauthenticated_raises(self):
        acct = _alpaca_account(lambda: _trade_account())
        acct.client = None
        acct._authentication_error = "Missing required settings: api_key"
        with pytest.raises(bb.BrokerBalancesError, match="not authenticated with Alpaca"):
            acct.get_broker_balances()


# --------------------------------------------------------------------------- IBKR
class TestIBKR:
    @pytest.fixture
    def world(self, monkeypatch):
        account, fake = make_account(monkeypatch)
        yield account, fake
        account.close()

    def test_tags_map_to_rows(self, world):
        account, fake = world
        rows = account.get_broker_balances()
        amounts = _amounts(rows)
        assert [r.raw_field for r in rows][0] == "SettledCash"
        assert [r.raw_field for r in rows][-1] == "NetLiquidation"
        assert amounts["NetLiquidation"] == 100000.0 and amounts["TotalCashValue"] == 50000.0
        assert amounts["SettledCash"] == 48000.0 and amounts["BuyingPower"] == 320000.0

    def test_a_tag_ibkr_did_not_publish_is_unknown(self, world):
        account, _ = world
        by = {r.raw_field: r for r in account.get_broker_balances()}
        # FakeIB's default rows carry no SMA / AccruedCash.
        assert by["SMA"].amount is None and by["SMA"].problem == bb.NOT_RETURNED
        assert by["AccruedCash"].amount is None

    def test_fetch_error_is_raised_with_the_account_id_redacted(self, world):
        account, fake = world
        fake.fail_account_reads(ConnectionError(f"socket closed for {IBKR_ACCOUNT_ID}"))
        with pytest.raises(bb.BrokerBalancesError) as caught:
            account.get_broker_balances()
        assert IBKR_ACCOUNT_ID not in str(caught.value)
        assert "socket closed" in str(caught.value)


# --------------------------------------------------------------------------- the widget's fetch
class TestFetch:
    def test_rows(self):
        acct = _alpaca_account(lambda: _trade_account())
        result = bb.fetch_broker_balances(1, "Prod", "Alpaca", get_instance=lambda _id: acct)
        assert result.error is None and result.unsupported is None and len(result.rows) == 15

    def test_adapter_without_the_method_is_unsupported_not_empty(self):
        class Other:
            pass
        result = bb.fetch_broker_balances(1, "X", "Other", get_instance=lambda _id: Other())
        assert result.rows == () and result.error is None
        assert "Other accounts do not publish broker balances" in result.unsupported

    def test_adapter_error_reaches_the_card(self):
        def boom():
            raise ConnectionError(f"bad key {ALPACA_KEY}")
        result = bb.fetch_broker_balances(1, "Prod", "Alpaca",
                                          get_instance=lambda _id: _alpaca_account(boom))
        assert result.rows == () and "bad key" in result.error and ALPACA_KEY not in result.error

    def test_construction_failure_is_redacted_from_the_stored_settings(self, monkeypatch):
        monkeypatch.setattr(bb, "sensitive_values_for_account", lambda _id: (TT_ACCOUNT_NUMBER,))

        def construct(_id):
            raise ValueError(f"Account {TT_ACCOUNT_NUMBER} not found on TastyTrade.")
        result = bb.fetch_broker_balances(2, "TT", "TastyTrade", get_instance=construct)
        assert result.error == f"ValueError: Account {REDACTED} not found on TastyTrade."

    def test_redaction_reads_the_accounts_stored_settings(self):
        from tests.ibkr_helpers import write_settings
        from tests.factories import create_account_definition
        definition = create_account_definition(name="TT", provider="TastyTrade")
        write_settings(definition.id, {"account_id": TT_ACCOUNT_NUMBER, "refresh_token": TT_REFRESH_TOKEN,
                                       "is_test": False})
        values = bb.sensitive_values_for_account(definition.id)
        assert set(values) == {TT_ACCOUNT_NUMBER, TT_REFRESH_TOKEN}

    def test_missing_account_definition_is_an_error(self):
        result = bb.fetch_broker_balances(9, "Gone", "Alpaca", get_instance=lambda _id: None)
        assert "not found" in result.error


# --------------------------------------------------------------------------- view + phone layout
class TestView:
    @pytest.mark.parametrize("amount, text, negative", [
        (-7389.21, "-$7,389.21", True), (222.87, "$222.87", False), (0.0, "$0.00", False),
        (-0.001, "$0.00", False), (1234567.891, "$1,234,567.89", False), (None, "—", False)])
    def test_amount_cell(self, amount, text, negative):
        assert view.amount_cell(amount) == (text, negative)

    def test_row_views_carry_problem(self):
        rows = bb.tastytrade_rows({k: v for k, v in OWNER_PAYLOAD.items() if k != "pending-cash"})
        pending = {v.raw_field: v for v in view.row_views(rows)}["pending-cash"]
        assert pending.amount_text == "—" and pending.problem == bb.NOT_RETURNED

    def test_desktop_is_three_columns_that_can_shrink(self):
        desktop = view.BROKER_BALANCES_CSS.split("@media")[0]
        assert "grid-template-columns: minmax(0, 1.1fr) auto minmax(0, 1.6fr)" in desktop
        assert ".bb-row { display: contents; }" in desktop

    def test_phone_stacks_meaning_under_field_and_amount(self):
        css = view.BROKER_BALANCES_CSS
        phone = css[css.index(f"@media (max-width: {PHONE_MAX_WIDTH_PX}px)"):]
        assert "grid-template-columns: minmax(0, 1fr) auto" in phone
        assert ".bb-cell.bb-meaning { grid-column: 1 / -1" in phone
        assert ".bb-head .bb-col-meaning { display: none; }" in phone

    def test_nothing_forces_a_width_wider_than_a_phone(self):
        css = view.BROKER_BALANCES_CSS
        # Cards: one full-width column on a phone (min(100%, ...)), several on a desktop.
        assert "minmax(min(100%, 30rem), 1fr)" in css
        # Long unbreakable raw names wrap instead of widening the grid.
        assert re.search(r"\.bb-raw \{[^}]*overflow-wrap: anywhere", css)
        # No fixed (px / rem / em) width or min-width anywhere; percentages are fine.
        assert not re.search(r"(?<![-\w])(min-)?width:\s*[\d.]+(px|rem|em)\b", css)
        assert "width: 100%" in css


# --------------------------------------------------------------------------- the widget itself
@pytest.fixture
def nicegui_client():
    """A slot stack, so ``ui.*`` calls have somewhere to draw (same harness as
    tests/test_overview_account_scoped_widgets.py)."""
    from nicegui.client import Client
    from nicegui.page import page as nicegui_page
    client = Client(nicegui_page('/test-broker-balances'), request=None)
    yield client
    client.remove_elements(client.elements.values())


def test_widget_draws_one_card_per_account_each_in_its_own_state(nicegui_client, monkeypatch):
    import importlib
    from nicegui import ui
    from tests.factories import create_account_definition
    widget_mod = importlib.import_module('ba2_trade_platform.ui.components.BrokerBalancesWidget')

    tt = create_account_definition(name="TT prod", provider="TastyTrade")
    alp = create_account_definition(name="Alpaca prod", provider="Alpaca")
    other = create_account_definition(name="Legacy", provider="Other")
    results = {
        tt.id: bb.BrokerBalancesResult(tt.id, tt.name, tt.provider, rows=bb.tastytrade_rows(OWNER_PAYLOAD)),
        alp.id: bb.BrokerBalancesResult(alp.id, alp.name, alp.provider, error="ConnectionError: 401"),
        other.id: bb.BrokerBalancesResult(other.id, other.name, other.provider, unsupported="Other accounts do not publish"),
    }
    fetched = []

    def fake_fetch(account_id, name, provider):
        fetched.append(account_id)
        return results[account_id]

    async def inline(fn, *args):
        return fn(*args)

    css = []
    monkeypatch.setattr(widget_mod, 'fetch_broker_balances', fake_fetch)
    monkeypatch.setattr(widget_mod.run, 'io_bound', inline)
    monkeypatch.setattr(widget_mod.ui, 'add_css', lambda text: css.append(text))

    async def go():
        with nicegui_client:
            with ui.column() as root:
                widget_mod.BrokerBalancesWidget()
            # The stylesheet is in BEFORE anything awaited (NiceGUI drops later add_css).
            assert css == [view.BROKER_BALANCES_CSS]
            for _ in range(10):
                await asyncio.sleep(0)
            return root

    root = asyncio.run(go())
    assert sorted(fetched) == sorted(results)
    texts = [el._text for el in root.descendants(include_self=True) if el._text]
    assert "TT prod" in texts and "Alpaca prod" in texts and "Legacy" in texts
    assert "-$7,389.21" in texts and "total-settle-balance" in texts and "Margin / Total Settle Balance" in texts
    assert any("Could not read balances from Alpaca: ConnectionError: 401" in t for t in texts)
    assert any(t.startswith("Not supported: Other accounts") for t in texts)
    assert not any("Reading balances" in t for t in texts)          # every loading label replaced
    negative = [el for el in root.descendants() if el._text == "-$7,389.21"][0]
    assert "bb-neg" in negative.classes and "bb-amount" in negative.classes
    positive = [el for el in root.descendants() if el._text == "$222.87"][0]
    assert "bb-neg" not in positive.classes
