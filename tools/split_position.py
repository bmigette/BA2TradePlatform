"""One position and a stock split: show what the app stored and what it becomes, or repair it by hand.

    python tools/split_position.py --db PATH --transaction ID --day 2026-11-20 --ratio 8                      show (default)
    python tools/split_position.py --db PATH --transaction ID --day 2026-11-20 --ratio 8 --shares 7 --apply   repair
    python tools/split_position.py --db PATH --transaction ID --day 2026-11-20 --dismiss --apply              it did not happen

For a split the app reports as "not applied" (core/split_day.py): shares under an option, a count that does not fit, a position the
app closed on the split day although shares were left. ``--ratio``: new shares per old share (8 for 8-for-1, 0.1 for 1-for-10).

Showing runs the real repair on a copy of the database held in memory; the file is opened read-only and nothing is written. This
tool never talks to a broker: read the share count there and give it as ``--shares`` (required to apply; it must match).
A sale placed before the split that filled after it (an old stop at the open) cannot be told from the database: name it with
``--after ORDER_ID``; without it every fill placed before the split day counts as before.

``--apply``: STOP THE APP FIRST. A full copy of the database is written next to it, then the position is changed in one commit. A
closed position with shares left is opened again. The exits are placed by the app at its next start, at the rescaled prices.
"""
import argparse
import os
import sqlite3
import sys
from datetime import date, datetime, timezone

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_ROOT, "packages", d) for d in ("experts", "providers", "common")):
    sys.path.insert(0, _p)
sys.path.insert(0, _ROOT)


def _open(path: str, apply: bool, now: datetime):
    """Point the app's database layer at the file (``--apply``, after a backup) or at a copy in memory."""
    import ba2_common.core.db as db
    from sqlalchemy.pool import StaticPool
    from sqlmodel import create_engine
    import ba2_trade_platform.core.models  # noqa: F401 -- the tables position_split refers to
    from ba2_trade_platform.core.position_split_models import PositionSplit
    source = sqlite3.connect(f"file:{os.path.abspath(path).replace(os.sep, '/')}?mode=ro", uri=True)
    if apply:
        backup = f"{path}.before-split-repair-{now:%Y%m%d-%H%M%S}.sqlite"
        target = sqlite3.connect(backup)
        source.backup(target)
        target.close()
        print(f"backup: {backup}")
        engine = create_engine(f"sqlite:///{os.path.abspath(path)}", connect_args={"timeout": 5})
    else:
        memory = sqlite3.connect(":memory:", check_same_thread=False)
        source.backup(memory)
        engine = create_engine("sqlite://", creator=lambda: memory, poolclass=StaticPool)
    source.close()
    PositionSplit.__table__.create(engine, checkfirst=True)
    db._engine = engine
    return engine


def _show(title: str, txn, orders) -> None:
    def n(value):
        return "-" if value is None else f"{value:,.4f}".rstrip("0").rstrip(".")
    print(f"\n{title}\n  transaction {txn.id}: {txn.status.value} {txn.side.value} {n(txn.quantity)} {txn.symbol} at {n(txn.open_price)}, "
          f"stop {n(txn.stop_loss)}, take-profit {n(txn.take_profit)}, close {n(txn.close_price)}")
    for o in orders:
        print(f"  order {o.id:>6} {str(o.created_at)[:16]} {o.side.value:<4} {o.order_type.value:<11} {o.status.value:<15} "
              f"qty {n(o.quantity)} filled {n(o.filled_qty)} at {n(o.open_price)} limit {n(o.limit_price)} stop {n(o.stop_price)}"
              + (f"  [{o.comment}]" if o.data and "stock_split" in o.data else ""))


def repair(args, now: datetime) -> int:
    from sqlmodel import select
    from ba2_common.core.closed_prices import closed_fills
    from ba2_trade_platform.core import split_day as sd
    from ba2_trade_platform.core.db import get_db
    from ba2_trade_platform.core.models import ActivityLog, Transaction
    from ba2_trade_platform.core.position_split_models import NOT_TAKEN, RESCALED, PositionSplit
    from ba2_trade_platform.core.types import ActivityLogSeverity, ActivityLogType, AssetClass, TransactionStatus

    with get_db() as session:
        txn = session.get(Transaction, args.transaction)
        if txn is None:
            print(f"no transaction {args.transaction}")
            return 1
        if txn.asset_class == AssetClass.OPTION or txn.multiplier not in (None, 1):
            print("an option position: the exchange adjusts its contracts, this tool does not")
            return 1
        lot = sd.load_lot(session, txn)
    if not lot.orders:
        print("the transaction has no orders")
        return 1
    account_id, symbol = lot.orders[0].account_id, lot.txn.symbol

    def store(state: str, note: str) -> None:
        with get_db() as session:
            row = session.exec(select(PositionSplit).where(
                PositionSplit.account_id == account_id, PositionSplit.symbol == symbol,
                PositionSplit.split_day == args.day.isoformat())).first() or PositionSplit(
                account_id=account_id, symbol=symbol, split_day=args.day.isoformat())
            row.state, row.note, row.attempts, row.updated_at = state, note, 0, now
            row.ratio = args.ratio or row.ratio
            session.add(row)
            session.commit()

    _show("STORED", lot.txn, lot.orders)
    if sd.split_row(lot, args.day) is not None:
        print(f"\nREFUSED: the split of {args.day} is already applied to this position")
        return 1
    if args.dismiss:
        store(NOT_TAKEN, "dismissed by hand")
        print(f"\nthe split of {symbol} listed for {args.day} counts as not taken place"
              + ("" if args.apply else " (NOT written, add --apply)"))
        return 0

    late = set(args.after)
    unknown = late - {o.id for o in lot.orders}
    if unknown:
        print(f"order(s) {sorted(unknown)} do not belong to this transaction")
        return 1
    plans, unclear = sd.plan_lots([lot], args.day, None, lambda o: o.id in late)
    plan = plans[lot.txn.id]
    if unclear and not late:
        print("\nNOTE: an exit placed before the split day filled at an unknown time. It counts as BEFORE the split; if it filled "
              "after it, name it with --after")
    result = plan.held(args.ratio)
    if plan.before <= 0 or result < 0:
        print(f"\nREFUSED: {plan.before:g} shares before the split and {plan.after_trades:g} traded after it make {result:g}")
        return 1
    if args.shares is not None:
        missing = result - args.shares
        if missing < -1e-6 or missing > sd._rest_of(result) + 1e-6:
            print(f"\nREFUSED: the position becomes {result:g} shares, --shares says {args.shares:g}")
            return 1
        plan.fraction = max(0.0, missing) if missing > 1e-6 else 0.0
    elif args.apply:
        print("\nREFUSED: --apply needs --shares, the share count of this position at the broker now")
        return 1

    said = sd.rescale_lot(lot.txn.id, day=args.day, ratio=args.ratio, plan=plan, price=args.fraction_price,
                          opens=sd.Clock.of(args.day, now).opens, now=now)
    if said is None:
        print("\nREFUSED: the position changed, or the split was applied, meanwhile. Is the app still running? Look again")
        return 1
    with get_db() as session:
        txn = session.get(Transaction, args.transaction)
        reopened = txn.status == TransactionStatus.CLOSED and plan.held(args.ratio) > 1e-6
        if reopened:
            txn.status, txn.close_date, txn.close_reason, txn.close_price = TransactionStatus.OPENED, None, None, None
            session.add(txn)
        session.add(ActivityLog(severity=ActivityLogSeverity.SUCCESS, type=ActivityLogType.TP_SL_ADJUSTED, created_at=now,
                                description=f"{said} (transaction {txn.id}, repaired by hand{', opened again' if reopened else ''})",
                                source_account_id=account_id, source_expert_id=txn.expert_id,
                                data={"transaction_id": txn.id, "symbol": symbol, "ratio": args.ratio}))
        if not reopened and txn.status == TransactionStatus.CLOSED:
            fills, _why = closed_fills(txn, sd.load_lot(session, session.get(Transaction, txn.id)).orders)
            txn = session.get(Transaction, args.transaction)
            if fills is not None:
                txn.open_price, txn.close_price, txn.quantity = fills.open_price, fills.close_price, fills.quantity
                session.add(txn)
        session.commit()
        lot = sd.load_lot(session, session.get(Transaction, args.transaction))
    store(RESCALED, "applied by hand")
    _show("AFTER", lot.txn, lot.orders)
    print(f"\n{said}" + ("\nthe position is opened again" if reopened else ""))
    print("written; the app places the exits at its next refresh" if args.apply else "NOT written (dry run)")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True)
    parser.add_argument("--transaction", type=int, required=True)
    parser.add_argument("--day", type=date.fromisoformat, required=True, help="first day of the split")
    parser.add_argument("--ratio", type=float, help="new shares per old share")
    parser.add_argument("--shares", type=float, help="the position's shares at the broker now")
    parser.add_argument("--after", type=int, nargs="*", default=[], help="orders placed before the split that filled after it")
    parser.add_argument("--fraction-price", type=float, help="price at which the broker paid out a fraction")
    parser.add_argument("--dismiss", action="store_true", help="the listed split did not take place")
    parser.add_argument("--apply", action="store_true", help="write (stop the app first)")
    args = parser.parse_args(argv)
    if not os.path.isfile(args.db):
        parser.error(f"no such database: {args.db}")
    if not args.dismiss and (not args.ratio or args.ratio <= 0 or args.ratio == 1):
        parser.error("--ratio is required")
    now = datetime.now(timezone.utc)
    engine = _open(args.db, args.apply, now)
    try:
        return repair(args, now)
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
