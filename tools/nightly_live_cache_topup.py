#!/usr/bin/env python
"""Nightly: store in the shared backtest cache the data the LIVE instances used today, so every live day can be
backtested later (tools/live_vs_backtest.py) without a manual download.

    python tools/nightly_live_cache_topup.py                      # today's session, every default live DB
    python tools/nightly_live_cache_topup.py --date 2026-11-06 --dry-run

What it stores, for every symbol a live instance ANALYSED or HELD on the session (read from the live DBs,
read-only): the FMP DAILY bars through that finished session, and the per-symbol history files the instances'
experts read (``ba2-test prewarm`` for those experts). 5-minute bars are NOT stored (owner, 2026-11-07): the
comparison tool downloads them on demand (``live_vs_backtest.py fetch``).

Run it after the close, on finished sessions only (the OHLCV cache drops an unfinished session anyway). Never
touches a live process or a live DB row; it writes only the shared cache, through the same launcher commands a
manual top-up uses.
"""
import argparse
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
NY = ZoneInfo("America/New_York")
DEFAULT_LIVE_DBS = [os.path.expanduser(p) for p in (
    r"~\Documents\ba2_trade_platform-prod\db.sqlite",
    r"~\Documents\ba2_trade_platform-opt\db.sqlite",
    r"~\Documents\ba2\trade\db.sqlite",
)]


def _session(ts) -> str:
    s = str(ts)
    dt = datetime.fromisoformat(s[:26] if "." in s else s[:19]).replace(tzinfo=timezone.utc)
    return dt.astimezone(NY).date().isoformat()


def collect(live_db: str, session: str):
    """(symbols, experts, estimates_source) a live DB analysed or held on ``session``."""
    con = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
    lo = (date.fromisoformat(session) - timedelta(days=1)).isoformat()
    hi = (date.fromisoformat(session) + timedelta(days=1)).isoformat()
    symbols, experts = set(), set()
    for sym, created, expert in con.execute(
            "select m.symbol, m.created_at, e.expert from marketanalysis m join expertinstance e "
            "on e.id = m.expert_instance_id where m.created_at >= ? and m.created_at < ?", (lo, hi)):
        if _session(created) == session and sym:
            symbols.add(sym.upper())
            experts.add(expert)
    for sym, expert in con.execute(
            "select t.symbol, e.expert from 'transaction' t join expertinstance e on e.id = t.expert_id "
            "where t.status in ('OPENED', 'opened', 'WAITING', 'waiting') or t.close_date >= ?", (lo,)):
        if sym:
            symbols.add(sym.upper())
            experts.add(expert)
    est = con.execute("select value_str from appsetting where key='data_provider_estimates'").fetchone()
    return symbols, experts, (est[0] if est and est[0] else "fmp")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live-db", action="append", default=None, help="live trade DB (repeatable); default: prod, "
                                                                       "options and dev")
    ap.add_argument("--date", default=None, help="the session (default: today in New York)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    session = args.date or datetime.now(NY).date().isoformat()
    dbs = [p for p in (args.live_db or DEFAULT_LIVE_DBS) if os.path.exists(os.path.expanduser(p))]
    symbols, experts, sources = set(), set(), set()
    for db in dbs:
        s, e, est = collect(os.path.expanduser(db), session)
        print(f"{db}: {len(s)} symbols, experts {sorted(e)}, estimates {est}", flush=True)
        symbols |= s
        experts |= e
        sources.add(est)
    if not symbols:
        print(f"{session}: nothing analysed or held; nothing to store")
        return 0
    from ba2_experts import get_expert_class  # noqa: F401  (validates the venv can see the experts)
    backtestable = sorted(x for x in experts if x in _backtestable_experts())
    lst = Path(os.path.expanduser("~")) / f".nightly_live_cache_topup_{session}.txt"
    lst.write_text("\n".join(sorted(symbols)), encoding="utf-8")
    launcher = [sys.executable, str(ROOT / "testplatform" / "ba2test_launcher.py")]
    start = (date.fromisoformat(session) - timedelta(days=10)).isoformat()
    steps = [launcher + ["fetch-cache", "--provider", "fmp", "--timeframes", "1d", "--symbols", f"@{lst}",
                         "--start", start, "--end", session]]
    for est in sorted(sources):
        if backtestable:
            steps.append(launcher + ["prewarm", "--symbols", f"@{lst}", "--experts", ",".join(backtestable),
                                     "--start", start, "--end", session, "--estimates-source", est])
    print(f"{session}: {len(symbols)} symbols; experts to warm {backtestable}", flush=True)
    for cmd in steps:
        print("+ " + " ".join(cmd), flush=True)
        if not args.dry_run:
            rc = subprocess.run(cmd).returncode
            if rc != 0:
                print(f"step failed rc={rc}", flush=True)
                return rc
    return 0


def _backtestable_experts():
    sys.path.insert(0, str(ROOT / "testplatform"))
    from ba2test_launcher import _enter_backend
    _enter_backend()
    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS
    return set(_SUPPORTED_EXPERTS)


if __name__ == "__main__":
    sys.exit(main())
