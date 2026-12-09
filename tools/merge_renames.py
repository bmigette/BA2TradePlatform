#!/usr/bin/env python
"""ONE TICKER PER COMPANY in backtests: merge each verified rename's old-ticker history into the new ticker (owner 2026-10-21).

Design: docs/plans/2026-12-09-single-ticker-renames.md.  Rules: ``ba2_providers/ohlcv/alpaca_history/renames.py`` (verdicts, OHLCV,
the table), ``ba2_providers/rename_merge_fmp.py`` (fundamentals); I/O: ``ba2_providers/ohlcv/alpaca_history/rename_build.py``.
Runs AFTER the Alpaca ``build`` (and after every FMP / screener-fundamentals warm-up), BEFORE ``verify`` and the metric store / panel.

    # 1. judge + write the merged layout and a report into a NEW dir (read-only on the cache; exit 1 = apply would refuse)
    python tools/merge_renames.py plan --out <new dir>
    # 2. install it (copies the merged files, moves the old tickers' OHLCV files to _meta/renamed_out/<run_id>/, table last)
    python tools/merge_renames.py apply --overlay <that dir>
    # 3. any time later (and before a grid): is the installed merge intact?  exit 1 = a later fetch / rebuild undid part of it
    python tools/merge_renames.py check

Defaults: ``--cache`` = the platform CACHE_FOLDER (``~/Documents/ba2/common/cache``), ``--store`` = the daily Alpaca store
(``~/Documents/ba2/alpaca_store_daily2016``: its pinned corporate actions give the name-change chains and CUSIPs).
``--universe-file`` (repeatable; default the committed universe files) is only REPORTED on (old tickers it lists).
Exit codes: 0 ok; 1 plan has unacknowledged refusals / check found drift; 2 a refused apply or bad input.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_UNIVERSES = [os.path.join(REPO, "tools", n) for n in ("screener_store_universe.txt", "screener_store_universe_dated.txt")]


def main(argv=None) -> int:
    from ba2_common import config as cfg
    from ba2_providers.ohlcv.alpaca_history import rename_build as rb
    from ba2_providers.ohlcv.alpaca_history.renames import RenameError

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--cache", default=cfg.CACHE_FOLDER)
    p.add_argument("--store", default=os.path.join(cfg.BA2_HOME, "alpaca_store_daily2016"))
    p.add_argument("--out", required=True, help="a NEW directory outside the cache")
    p.add_argument("--decisions", default=None, help="reviewed acknowledgements (default: the package's rename_decisions.json)")
    p.add_argument("--exclusions", default=None, help="screener panel_exclusions.json (default: the package's)")
    p.add_argument("--universe-file", action="append", default=None)
    a = sub.add_parser("apply")
    a.add_argument("--overlay", required=True)
    a.add_argument("--cache", default=cfg.CACHE_FOLDER)
    a.add_argument("--decisions", default=None)
    c = sub.add_parser("check")
    c.add_argument("--cache", default=cfg.CACHE_FOLDER)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "plan":
            unis = args.universe_file if args.universe_file is not None else [u for u in DEFAULT_UNIVERSES if os.path.isfile(u)]
            r = rb.plan(args.cache, args.store, args.out, decisions_path=args.decisions, exclusions_path=args.exclusions,
                        universe_files=unis, log=lambda m: None)
            print(json.dumps({k: r[k] for k in ("run_id", "candidates", "verdicts", "accepted", "old_ohlcv_files_moved_out",
                                                 "ohlcv_files_merged", "fmp_files_merged", "fmp_records_added",
                                                 "fundamentals_files_merged")}, indent=1))
            for line in r["review"]:
                print(f"REVIEW: {line}")
            for line in r["unacknowledged"]:
                print(f"UNACKNOWLEDGED: {line}")
            print(f"report: {os.path.join(args.out, 'rename_report.json')}")
            return 1 if r["unacknowledged"] else 0
        if args.cmd == "apply":
            rb.apply(args.overlay, args.cache, decisions_path=args.decisions)
            return 0
        problems = rb.check(args.cache)
        for line in problems:
            print(f"DRIFT: {line}")
        print("rename merge intact" if not problems else f"{len(problems)} problem(s)")
        return 1 if problems else 0
    except RenameError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
