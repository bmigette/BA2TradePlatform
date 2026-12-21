"""The Close Position dialog shows the entry price AND the current price + open P/L.

It used to print ``CLF: +24.00 @ $10.44`` -- the ENTRY price, read as "will close at $10.44"
while the market was at $11.9 (prod 2026-12-21).
"""
from types import SimpleNamespace

from ba2_trade_platform.core.types import OrderDirection
from ba2_trade_platform.ui.utils import close_dialog


def _txn(side=OrderDirection.BUY, qty=24.0, open_price=10.4375, symbol='CLF', txn_id=398):
    return SimpleNamespace(id=txn_id, symbol=symbol, quantity=qty, open_price=open_price, side=side)


def test_summary_shows_entry_current_and_pnl_for_a_long():
    lines = close_dialog.close_summary_lines(_txn(), 11.92)
    assert lines == [
        'CLF: 24 long',
        'Entry $10.44',
        'Now $11.92 · P/L +$35.58 (+14.2%)',
    ]


def test_summary_for_a_short_uses_short_pnl():
    lines = close_dialog.close_summary_lines(_txn(side=OrderDirection.SELL, qty=10, open_price=50.0), 45.0)
    assert lines == ['CLF: 10 short', 'Entry $50.00', 'Now $45.00 · P/L +$50.00 (+10.0%)']


def test_summary_without_a_price_says_so_never_a_made_up_number():
    lines = close_dialog.close_summary_lines(_txn(), None)
    assert lines[-1] == 'Now: price unavailable'


def test_fetch_uses_the_same_held_position_price_as_the_table(monkeypatch):
    account = SimpleNamespace(id=1)
    calls = []

    def fake_held(acc, acc_id, symbols):
        calls.append((acc, acc_id, list(symbols)))
        return {'CLF': 11.92}

    monkeypatch.setattr(close_dialog, 'get_account_instance_from_transaction', lambda tid: account)
    monkeypatch.setattr(close_dialog, 'held_position_prices', fake_held)
    assert close_dialog.fetch_current_price(398, 'CLF') == 11.92
    assert calls == [(account, 1, ['CLF'])]


def test_fetch_returns_none_when_the_account_is_unknown(monkeypatch):
    monkeypatch.setattr(close_dialog, 'get_account_instance_from_transaction', lambda tid: None)
    assert close_dialog.fetch_current_price(398, 'CLF') is None
