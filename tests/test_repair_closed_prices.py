"""tools/repair_closed_prices.py: finds the rows whose stored result is not their fills', and
repairs prices only, after a backup. Real dev / options rows."""
import sqlite3

import pytest

from tools import repair_closed_prices as tool

BUY, SELL = "BUY", "SELL"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "trade.sqlite"
    con = sqlite3.connect(path)
    con.execute('create table "transaction" (id integer, symbol, side, quantity, open_price, close_price, '
                'multiplier, close_date, close_reason, status)')
    con.execute("create table tradingorder (id integer primary key, transaction_id, side, status, quantity, "
                "filled_qty, open_price, asset_class, contract_symbol, parent_order_id, open_type, multiplier, data)")

    def txn(id_, symbol, side, qty, o, c, mult=None, status="CLOSED"):
        con.execute('insert into "transaction" values (?,?,?,?,?,?,?,?,?,?)',
                    (id_, symbol, side, qty, o, c, mult, "2026-11-25 14:00:00", "position_balanced", status))

    def order(txn_id, side, qty, price, asset="EQUITY", contract=None, parent=None, status="FILLED"):
        return con.execute("insert into tradingorder (transaction_id, side, status, quantity, filled_qty, open_price, "
                           "asset_class, contract_symbol, parent_order_id, open_type, data) "
                           "values (?,?,?,?,?,?,?,?,?,'MANUAL','null')",
                           (txn_id, side, status, qty, qty, price, asset, contract, parent)).lastrowid

    txn(357, "CLF", BUY, 109, 13.2, 12.25)
    for side, q, p in ((BUY, 109, 13.2), (SELL, 3, 14.07), (SELL, 72, 14.79), (SELL, 34, 12.25)):
        order(357, side, q, p)
    txn(798, "DY", BUY, 1, 193.39, 169.713)
    order(798, BUY, 10, 193.39)
    order(798, SELL, 10, 169.713)
    txn(57, "ADI", SELL, 4, -21.2, 7.5, 100)
    parent = order(57, SELL, 4, -21.2, "OPTION")
    order(57, SELL, 4, 37.2, "OPTION", "S", parent)
    order(57, BUY, 4, 16.0, "OPTION", "L", parent)
    parent = order(57, BUY, 4, 19.4, "OPTION")
    order(57, BUY, 4, 26.9, "OPTION", "S", parent)
    order(57, SELL, 4, 7.5, "OPTION", "L", parent)
    txn(1, "OK", BUY, 5, 10, 11)
    order(1, BUY, 5, 10)
    order(1, SELL, 5, 11)
    txn(2, "GONE", BUY, 5, 10, 12)                       # closed at the broker: no exit row
    order(2, BUY, 5, 10)
    txn(3, "OPEN", BUY, 5, 10, None, status="OPENED")
    con.commit()
    con.close()
    return path


def _rows(path):
    con = sqlite3.connect(path)
    try:
        return {r[0]: r[1:] for r in con.execute('select id, quantity, open_price, close_price from "transaction"')}
    finally:
        con.close()


def test_the_default_lists_the_wrong_rows_and_writes_nothing(db, capsys):
    before = db.read_bytes()
    assert tool.main(["--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert db.read_bytes() == before and [p.name for p in db.parent.iterdir()] == [db.name]
    assert "3 wrong of 4 measurable (5 closed)" in out
    assert "-103.55" in out and "84.79" in out and "+188.34" in out          # CLF
    assert "-11,480.00" in out and "720.00" in out                           # ADI
    assert "QTY: 10 traded" in out and "-236.77" in out                      # DY


def test_apply_backs_up_then_corrects_prices_only(db, capsys):
    original = _rows(db)
    assert tool.main(["--db", str(db), "--apply"]) == 0
    after = _rows(db)
    backups = [p for p in db.parent.iterdir() if p.name.startswith("trade.sqlite.before-close-price-repair-")]
    assert len(backups) == 1 and _rows(backups[0]) == original
    assert {k: v[0] for k, v in after.items()} == {k: v[0] for k, v in original.items()}     # quantities untouched
    assert after[357][2] == pytest.approx((3 * 14.07 + 72 * 14.79 + 34 * 12.25) / 109)
    assert after[57][1:] == (pytest.approx(21.2), pytest.approx(19.4))
    assert {k: after[k] for k in (1, 2, 3)} == {k: original[k] for k in (1, 2, 3)}
    # DY's quantity is wrong, so a price repair cannot make its result right: it is still reported.
    assert "after the repair" in capsys.readouterr().out
    con = tool._connect(str(db), "ro")
    assert [w.txn.id for w in tool.check(con)["wrong"]] == [798]
    con.close()


def test_a_missing_database_is_refused_not_created(tmp_path):
    with pytest.raises(SystemExit):
        tool.main(["--db", str(tmp_path / "none.sqlite")])
    assert list(tmp_path.iterdir()) == []
