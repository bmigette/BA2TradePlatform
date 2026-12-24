"""Closed transactions whose stored result is not what their fills made: list them, or repair them.

    python tools/repair_closed_prices.py --db PATH [--since YYYY-MM-DD]          read-only (default)
    python tools/repair_closed_prices.py --db PATH [--since YYYY-MM-DD] --apply

Up to APP 2026.12.1330 a close stamped ``close_price`` from ONE order row (for a multi-leg option:
the last LEG), so trims, adds, part-filled stops and combos stored a wrong result. New closes are
right (``ba2_common.core.closed_prices``); this uses the SAME function on the rows already stored.

The default opens the database read-only (``mode=ro``) and prints every closed transaction whose
stored result differs from its fills by more than ``--min-diff`` dollars (1.00). Transactions whose
fills do not say what they made (no recorded price, fills that do not balance, closed at the broker,
assigned or exercised) are counted by reason and never touched.

``--apply`` first writes a full copy of the database next to it, then corrects ``open_price``,
``close_price`` and ``quantity`` together, as a new close stores them. A row marked QTY stored what was
LEFT after a part fill instead of what was traded. Only closed rows are written; nothing that sizes or
protects a position reads the quantity of a closed row.
"""
import argparse
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from types import SimpleNamespace

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_COMMON = os.path.join(_ROOT, "packages", "common")
if _COMMON not in sys.path:
    sys.path.insert(0, _COMMON)

from ba2_common.core.closed_prices import closed_fills  # noqa: E402
from ba2_common.core.types import (  # noqa: E402
    AssetClass, OrderDirection, OrderOpenType, OrderStatus)
from ba2_common.core.utils import calculate_transaction_pnl  # noqa: E402

_TXN_COLS = "id, symbol, side, quantity, open_price, close_price, multiplier, close_date, close_reason"
_ORDER_COLS = ("id, transaction_id, side, status, quantity, filled_qty, open_price, asset_class, "
               "contract_symbol, parent_order_id, open_type, multiplier, data")


def _enum(cls, text):
    """The column stores the member NAME; accept the value too. None stays None."""
    if text is None:
        return None
    return cls[text] if text in cls.__members__ else cls(text)


def _connect(path: str, mode: str) -> sqlite3.Connection:
    if not os.path.isfile(path):
        raise SystemExit(f"no such database: {path}")
    con = sqlite3.connect(f"file:{os.path.abspath(path).replace(os.sep, '/')}?mode={mode}", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _order(row) -> SimpleNamespace:
    data = json.loads(row["data"]) if row["data"] else None
    return SimpleNamespace(**{**dict(row), "data": data, "side": _enum(OrderDirection, row["side"]),
                              "status": _enum(OrderStatus, row["status"]),
                              "asset_class": _enum(AssetClass, row["asset_class"]),
                              "open_type": _enum(OrderOpenType, row["open_type"])})


def check(con: sqlite3.Connection, min_diff: float = 1.0, since: str = None) -> dict:
    """``{"closed", "measured", "wrong": [...], "unmeasured": Counter, "no_result": n}``."""
    where = "status = 'CLOSED'" + (" and close_date >= ?" if since else "")
    args = (since,) if since else ()
    orders = defaultdict(list)
    for row in con.execute(f"select {_ORDER_COLS} from tradingorder where transaction_id in "
                           f"(select id from \"transaction\" where {where})", args):
        orders[row["transaction_id"]].append(_order(row))
    out = {"closed": 0, "measured": 0, "wrong": [], "unmeasured": Counter(), "no_result": 0}
    for row in con.execute(f"select {_TXN_COLS} from \"transaction\" where {where} order by id", args):
        out["closed"] += 1
        txn = SimpleNamespace(**{**dict(row), "side": _enum(OrderDirection, row["side"])})
        fills, reason = closed_fills(txn, orders[txn.id])
        if fills is None:
            out["unmeasured"][reason] += 1
            continue
        stored = calculate_transaction_pnl(txn)
        if stored is None:                    # shown as unknown, not as a wrong number
            out["no_result"] += 1
            continue
        out["measured"] += 1
        if abs(fills.pnl - stored) > min_diff:
            out["wrong"].append(SimpleNamespace(
                txn=txn, fills=fills, stored=stored, true=fills.pnl,
                quantity_wrong=abs(float(txn.quantity) - fills.quantity) > 1e-4))
    return out


def _report(result: dict) -> None:
    wrong = result["wrong"]
    if wrong:
        print(f"{'id':>6} {'symbol':<7} {'side':<4} {'stored':>12} {'true':>12} {'difference':>12}"
              f"  open -> close (stored)      open -> close (fills)      quantity")
    for w in wrong:
        t, f = w.txn, w.fills
        print(f"{t.id:>6} {t.symbol:<7} {t.side.value:<4} {w.stored:>12,.2f} {w.true:>12,.2f} "
              f"{w.true - w.stored:>+12,.2f}  {t.open_price:.4f} -> {t.close_price:.4f}   "
              f"{f.open_price:.4f} -> {f.close_price:.4f}   {t.quantity:g}"
              + (f"  QTY: {f.quantity:g} traded" if w.quantity_wrong else ""))
    stored, true = sum(w.stored for w in wrong), sum(w.true for w in wrong)
    print(f"{len(wrong)} wrong of {result['measured']} measurable ({result['closed']} closed): "
          f"stored {stored:,.2f}, true {true:,.2f}, difference {true - stored:+,.2f}")
    print(f"  of which {sum(w.quantity_wrong for w in wrong)} also store a wrong quantity "
          f"(what was left after a part fill)")
    print(f"  not measurable: {sum(result['unmeasured'].values())}"
          + "".join(f"; {n} {reason}" for reason, n in result["unmeasured"].most_common())
          + f"; {result['no_result']} with no stored result")


def _backup(path: str) -> str:
    target = f"{path}.before-close-price-repair-{datetime.now():%Y%m%d-%H%M%S}.sqlite"
    if os.path.exists(target):
        raise SystemExit(f"backup already exists: {target}")
    source, copy = _connect(path, "ro"), sqlite3.connect(target)
    try:
        source.backup(copy)
        state = copy.execute("pragma quick_check").fetchone()[0]
    finally:
        source.close()
        copy.close()
    if state != "ok":
        raise SystemExit(f"the backup {target} failed its check ({state}); nothing was changed")
    return target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--since", help="only transactions closed on or after this day (YYYY-MM-DD)")
    parser.add_argument("--min-diff", type=float, default=1.0)
    parser.add_argument("--apply", action="store_true", help="correct prices and quantity (backs the DB up first)")
    args = parser.parse_args(argv)
    if args.since:
        datetime.strptime(args.since, "%Y-%m-%d")

    if not args.apply:
        con = _connect(args.db, "ro")
        try:
            _report(check(con, args.min_diff, args.since))
        finally:
            con.close()
        return 0

    print(f"backup: {_backup(args.db)}")
    con = _connect(args.db, "rw")
    con.isolation_level = None                         # explicit transaction below
    try:
        con.execute("begin immediate")                 # the check and the writes see one state
        try:
            result = check(con, args.min_diff, args.since)
            for w in result["wrong"]:
                con.execute("update \"transaction\" set open_price = ?, close_price = ?, quantity = ? "
                            "where id = ? and status = 'CLOSED'",
                            (w.fills.open_price, w.fills.close_price, w.fills.quantity, w.txn.id))
            con.execute("commit")
        except BaseException:
            con.execute("rollback")
            raise
        _report(result)
        print(f"corrected {len(result['wrong'])} transaction(s); after the repair:")
        _report(check(con, args.min_diff, args.since))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
