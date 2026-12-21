"""Trade Performance widget: the 7d / 30d P&L line also says "w/ div", read from the STORED dividend copy.

The copy is the one the Portfolio Allocation page keeps (``growth_snapshot.save_dividends``): no broker call on the
Overview load. CASH dividends only, NET of tax (``cash_dividends_by_symbol``), dated inside the window."""
from datetime import datetime, timedelta, timezone

import pytest

from ba2_trade_platform.services import growth_snapshot as gs
from ba2_trade_platform.services import stats
from tests.factories import create_account_definition

pytestmark = pytest.mark.api_db

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 18, 0)


def _div(symbol, amount, days_ago, drip=None):
    return {"symbol": symbol, "amount": amount, "drip_quantity": drip, "date": NOW - timedelta(days=days_ago)}


def test_cash_dividends_inside_each_window_are_summed():
    acct = create_account_definition(name="A")
    fetched = datetime.now(UTC) - timedelta(minutes=5)
    gs.save_dividends(acct.id, [_div("O", 10.0, 2), _div("KO", 5.0, 20), _div("T", 7.0, 45)], fetched)
    d = stats.dividends_by_window(acct.id, now=NOW)
    assert d["dividends_7d"] == pytest.approx(10.0)
    assert d["dividends_30d"] == pytest.approx(15.0)
    assert d["as_of"] == fetched
    assert d["refresh_account_ids"] == []


def test_reinvested_dividends_are_not_cash():
    acct = create_account_definition(name="A")
    gs.save_dividends(acct.id, [_div("O", 10.0, 2), _div("O", 4.0, 3, drip=0.2)], datetime.now(UTC))
    assert stats.dividends_by_window(acct.id, now=NOW)["dividends_7d"] == pytest.approx(10.0)


def test_no_stored_copy_is_unknown_not_zero_and_asks_for_a_refresh():
    acct = create_account_definition(name="A")
    d = stats.dividends_by_window(acct.id, now=NOW)
    assert d["dividends_7d"] is None and d["dividends_30d"] is None and d["as_of"] is None
    assert d["refresh_account_ids"] == [acct.id]


def test_a_copy_older_than_15_minutes_is_still_used_and_asks_for_a_refresh():
    acct = create_account_definition(name="A")
    gs.save_dividends(acct.id, [_div("O", 10.0, 2)], datetime.now(UTC) - timedelta(days=3))
    d = stats.dividends_by_window(acct.id, now=NOW)
    assert d["dividends_7d"] == pytest.approx(10.0)
    assert d["refresh_account_ids"] == [acct.id]


def test_all_accounts_sums_every_account_and_reports_the_oldest_copy():
    a1, a2 = create_account_definition(name="A"), create_account_definition(name="B")
    old, new = datetime.now(UTC) - timedelta(minutes=10), datetime.now(UTC) - timedelta(minutes=1)
    gs.save_dividends(a1.id, [_div("O", 10.0, 2)], old)
    gs.save_dividends(a2.id, [_div("KO", 3.0, 1)], new)
    d = stats.dividends_by_window(None, now=NOW)
    assert d["dividends_7d"] == pytest.approx(13.0)
    assert d["as_of"] == old


def test_all_accounts_with_one_account_unknown_is_unknown():
    a1, a2 = create_account_definition(name="A"), create_account_definition(name="B")
    gs.save_dividends(a1.id, [_div("O", 10.0, 2)], datetime.now(UTC))
    d = stats.dividends_by_window(None, now=NOW)
    assert d["dividends_7d"] is None
    assert d["refresh_account_ids"] == [a2.id]


def test_with_dividends_text():
    from ba2_trade_platform.ui.pages.overview import with_dividends_text
    assert with_dividends_text(-126.34, 20.0) == "(w/ div: $-106.34)"
    assert with_dividends_text(10.0, 0.0) == "(w/ div: $10.00)"
    assert with_dividends_text(10.0, None) is None
