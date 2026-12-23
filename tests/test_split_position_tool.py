"""``tools/split_position.py`` on the SNDK case: the app closed the position when the old stop sold 1 of the 8 shares."""
import importlib.util
import pathlib
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import SQLModel, create_engine, select

from ba2_trade_platform.core.db import get_db, get_instance
from ba2_trade_platform.core.models import TradingOrder, Transaction
from ba2_trade_platform.core.position_split_models import PositionSplit
from ba2_trade_platform.core.types import OrderDirection, OrderStatus, OrderType, TransactionStatus
from tests.factories import create_account_definition, create_trading_order, create_transaction

TOOL = pathlib.Path(__file__).resolve().parents[1] / "tools" / "split_position.py"
T0 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path, patch_db_engine, monkeypatch):
    import ba2_common.core.db as pkg_db
    path = tmp_path / "t.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(pkg_db, "_engine", engine)
    account = create_account_definition()
    txn = create_transaction(symbol="SNDK", quantity=1.0, open_price=1119.99, stop_loss=632.9828, close_price=89.67,
                             status=TransactionStatus.CLOSED, close_reason="tp_sl_filled",
                             close_date=T0 + timedelta(days=18), meta_data={"tpsl_anchor": {"stop": 1119.99}})
    create_trading_order(account.id, "SNDK", 1.0, OrderDirection.BUY, OrderType.MARKET, OrderStatus.FILLED, txn.id, filled_qty=1.0,
                         open_price=1119.99, broker_order_id="a", created_at=T0)
    stop = create_trading_order(account.id, "SNDK", 1.0, OrderDirection.SELL, OrderType.SELL_STOP, OrderStatus.FILLED, txn.id,
                                filled_qty=1.0, open_price=89.67, stop_price=632.9828, broker_order_id="b", created_at=T0)
    engine.dispose()
    spec = importlib.util.spec_from_file_location("split_position", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)

    def run(*extra):
        got = tool.main(["--db", str(path), "--transaction", str(txn.id), "--day", "2026-11-20", *map(str, extra)])
        monkeypatch.setattr(pkg_db, "_engine", engine)
        return got
    return path, txn, stop, run


def test_it_shows_and_writes_nothing(db, capsys):
    path, txn, stop, run = db
    before = path.read_bytes()
    assert run("--ratio", 8, "--after", stop.id) == 0
    out = capsys.readouterr().out
    assert "is now 8 at 140.00, stop 632.98 is now 79.12; 1 sold after the split, 7 held" in out and "NOT written" in out
    assert path.read_bytes() == before and list(path.parent.glob("*before-split*")) == []


def test_apply_opens_the_position_again_with_the_seven_shares(db):
    path, txn, stop, run = db
    assert run("--ratio", 8, "--after", stop.id, "--shares", 7, "--apply") == 0
    got = get_instance(Transaction, txn.id)
    assert (got.status, got.quantity, got.open_price) == (TransactionStatus.OPENED, 7.0, 1119.99 / 8)
    assert got.stop_loss == pytest.approx(79.1229, abs=1e-3) and got.close_price is None
    assert got.get_current_open_qty() == 7.0
    with get_db() as s:
        assert s.exec(select(PositionSplit)).one().state == "RESCALED"          # the app places the exit
    backup, = path.parent.glob("*before-split*")
    assert sqlite3.connect(backup).execute('select status from "transaction"').fetchone() == ("CLOSED",)
    assert run("--ratio", 8, "--shares", 7, "--apply") == 1                       # once


@pytest.mark.parametrize("extra", [("--apply",), ("--shares", 9, "--apply")])
def test_it_refuses_a_count_that_is_missing_or_does_not_fit(db, extra):
    path, txn, stop, run = db
    assert run("--ratio", 8, "--after", stop.id, *extra) == 1
    assert get_instance(Transaction, txn.id).status == TransactionStatus.CLOSED
    assert len(get_db().exec(select(TradingOrder)).all()) == 2


def test_dismiss(db):
    _path, _txn, _stop, run = db
    assert run("--dismiss", "--apply") == 0
    with get_db() as s:
        assert s.exec(select(PositionSplit)).one().state == "NOT_TAKEN"


def test_dismiss_refuses_a_split_that_is_already_applied(db, capsys):
    _path, txn, stop, run = db
    assert run("--ratio", 8, "--after", stop.id, "--shares", 7, "--apply") == 0
    assert run("--dismiss", "--apply") == 1
    assert "already applied" in capsys.readouterr().out
    with get_db() as s:
        assert s.exec(select(PositionSplit)).one().state == "RESCALED"


def test_the_app_applied_it_between_the_look_and_the_write(db, monkeypatch, capsys):
    """``rescale_lot`` looks again inside its own write transaction and does nothing; the tool must not reopen or record anything."""
    from ba2_trade_platform.core import split_day
    _path, txn, stop, run = db
    monkeypatch.setattr(split_day, "rescale_lot", lambda *a, **k: None)
    assert run("--ratio", 8, "--after", stop.id, "--shares", 7, "--apply") == 1
    assert "meanwhile" in capsys.readouterr().out
    assert get_instance(Transaction, txn.id).status == TransactionStatus.CLOSED
    with get_db() as s:
        assert s.exec(select(PositionSplit)).all() == []
