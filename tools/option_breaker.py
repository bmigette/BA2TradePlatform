"""Show, re-arm or forget the stored option circuit breaker of one expert instance.

    python tools/option_breaker.py --db-file <db.sqlite> --expert-id N [--rearm | --forget]

  (nothing)   show the stored state, change nothing
  --rearm     lift the stand-down, KEEP the peak: the sleeve trips again on its next pass if it is still more
              than circuit_breaker_pct below that peak
  --forget    delete the stored state: the peak restarts at the equity of the next pass. For an equity drop that
              was not a loss (a withdrawal, a paper account reset) or a sleeve you decide to restart

STOP the app first (or restart it right after): a running app holds the state in memory and reads this row once.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, *(ROOT / "packages" / n for n in ("common", "providers", "experts"))):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def run(expert_id: int, action: str) -> int:
    from ba2_common.core import OptionRiskManagement as rm
    from ba2_trade_platform.core.option_breaker_store import DbBreakerStore, state_key

    store = DbBreakerStore()
    try:
        state = store.load(expert_id)
    except Exception as e:  # noqa: BLE001 -- shown to the operator; --rearm / --forget still work on it
        print(f"{state_key(expert_id)}: UNREADABLE ({type(e).__name__}: {e}) -- option entries are blocked")
    else:
        if state is None:
            print(f"{state_key(expert_id)}: nothing stored")
            return 0
        print(f"{state_key(expert_id)}: {'STANDING DOWN' if state.halted else 'trading'}, "
              f"peak equity {state.peak_equity} -- {state.detail}")
    if action == "rearm":
        previous = rm.set_breaker_store(store)
        try:
            state = rm.rearm_breaker(expert_id)
        finally:
            rm.set_breaker_store(previous)
        print(f"re-armed, peak equity kept at {state.peak_equity}. Restart the app.")
    elif action == "forget":
        store.delete(expert_id)
        print("forgotten: the peak restarts at the equity of the next pass. Restart the app.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db-file", required=True)
    parser.add_argument("--expert-id", type=int, required=True)
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--rearm", action="store_true")
    what.add_argument("--forget", action="store_true")
    args = parser.parse_args(argv)
    if not Path(args.db_file).is_file():
        parser.error(f"no database at {args.db_file}")
    from ba2_common.core import db
    db.configure_db(args.db_file)
    return run(args.expert_id, "rearm" if args.rearm else "forget" if args.forget else "show")


if __name__ == "__main__":
    raise SystemExit(main())
