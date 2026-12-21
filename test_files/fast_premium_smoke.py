"""Smoke backtest of the ``fast_premium`` option style (plan docs/plans/2026-12-21-fast-premium-lane.md).

NOT a pytest test (slow, needs real option data). Runs the style's AUTHORED genome (or a variant) once
through the real ``run_daily_backtest`` on a few volatile large caps over ~2 months, daily clock, the
Alpha Vantage option store, DeterministicScorer, $20k + equity cap, and prints what the plan needs:
entry DTEs, entry fill rate, how positions ended (take-profit, other exits, expiry, assignment), P&L.

The job's backtest block is the one ``ba2-test optimize`` itself builds and stores (the GA is stubbed
out and nothing is run by it); the trial config is built from it by ``_build_daily_trial_config``,
exactly as a GA trial. The universe is STATIC (no screener state), like tools/run_genome_once.py.

ISOLATION (never touches a shared store): the cache it reads is a PRIVATE COPY of the few files the run
needs (``CACHE_FOLDER``); ``--copy-from <shared cache>`` makes it first with plain file copies (reads
only: OHLCV parquets, the symbols' fmp_history files, FRED, the Alpaca build's top-level _meta files and
the Alpha Vantage expiries inside the window). BA2_HOME, the host DB and every trading DB live in a temp
folder; FMP_API_KEY is a dummy, so a cache miss fails instead of fetching.

    python test_files/fast_premium_smoke.py <private cache dir> --copy-from ~/Documents/ba2/common/cache \
        --symbols MU,NVDA,AMD,INTC,DELL,PLTR,SOFI,HOOD,UBER,RIVN,F,SNAP,MARA,SMCI,AAL,CCL --loose \
        --set entry:o_csp-entry:a0:option_sizing=60 --set exit:o_csp-csp_roll_out:enabled=1 \
        --set exit:o_csp-csp_roll_up:enabled=1 [--spread pess] [--start 2024-09-03] [--end 2024-10-31]
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import os
import sys
import tempfile


def _parse_cli():
    ap = argparse.ArgumentParser()
    ap.add_argument("cache")
    ap.add_argument("--symbols", default="MU,NVDA,AMD,INTC,AAPL,AMZN")
    ap.add_argument("--start", default="2024-09-03")
    ap.add_argument("--end", default="2024-10-31")
    ap.add_argument("--set", action="append", default=[], help="gene=value override of the authored genome")
    ap.add_argument("--loose", action="store_true",
                    help="entry gates off (confidence, IV rank, rel. volume, IV/RV, expected profit) and strikes by "
                         "delta 0.20: exercises the lane's entries/exits; not a candidate genome")
    ap.add_argument("--spread", default="pow-2026-09-22",
                    help="option spread model; 'pess' = legacy-pct 20 %% / $0.05 tick (the plan's pessimistic job)")
    ap.add_argument("--copy-from", default=None,
                    help="the SHARED cache to copy the run's files from (read only) into <cache> first")
    return ap.parse_args()


def _copy_private_cache(src, dst, symbols, start, end):
    """Plain read-and-copy of what the run reads; never writes under ``src``."""
    import shutil
    from datetime import date, timedelta
    lo = date.fromisoformat(start) - timedelta(days=10)
    hi = date.fromisoformat(end) + timedelta(days=15)

    def cp(a, b):
        os.makedirs(os.path.dirname(b), exist_ok=True)
        if not os.path.exists(b):
            shutil.copy2(a, b)

    for prov in ("FMPOHLCVProvider", "AlpacaHistoryOHLCVProvider"):
        for sym in symbols + ["SPY", "QQQ"]:
            f = os.path.join(src, prov, f"{sym}_1d.parquet")
            if os.path.exists(f):
                cp(f, os.path.join(dst, prov, os.path.basename(f)))
    meta = os.path.join(src, "AlpacaHistoryOHLCVProvider", "_meta")
    for fn in os.listdir(meta):
        if os.path.isfile(os.path.join(meta, fn)) and not fn.endswith(".bak"):
            cp(os.path.join(meta, fn), os.path.join(dst, "AlpacaHistoryOHLCVProvider", "_meta", fn))
    wanted = set(symbols) | {"SPY"}
    for fn in os.listdir(os.path.join(src, "fmp_history")):
        base = fn.split(".json")[0]
        if "__" not in base or base.split("__")[-1] in wanted:
            cp(os.path.join(src, "fmp_history", fn), os.path.join(dst, "fmp_history", fn))
    for fn in os.listdir(os.path.join(src, "fred")):
        cp(os.path.join(src, "fred", fn), os.path.join(dst, "fred", fn))
    cp(os.path.join(src, "symbol_facts", "fractionable.json"), os.path.join(dst, "symbol_facts", "fractionable.json"))
    for sym in symbols:
        root = os.path.join(src, "AlphaVantageOptionsProvider", sym)
        if not os.path.isdir(root):
            print(f"no Alpha Vantage chains for {sym}")
            continue
        for d in os.listdir(root):
            a, b = os.path.join(root, d), os.path.join(dst, "AlphaVantageOptionsProvider", sym, d)
            if d.startswith("exp=") and not lo <= date.fromisoformat(d[4:]) <= hi:
                continue
            if os.path.isdir(a):
                shutil.copytree(a, b, dirs_exist_ok=True)
            else:
                cp(a, b)


CLI = _parse_cli()
if CLI.copy_from:
    _copy_private_cache(os.path.abspath(os.path.expanduser(CLI.copy_from)), os.path.abspath(CLI.cache),
                        CLI.symbols.split(","), CLI.start, CLI.end)
_TMP = tempfile.mkdtemp(prefix="fpsmoke-")
os.environ["CACHE_FOLDER"] = os.path.abspath(CLI.cache)
os.environ["BA2_HOME"] = os.path.join(_TMP, "home")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_TMP, "host.sqlite").replace("\\", "/")
os.environ["FMP_API_KEY"] = "smoke-dummy-no-network"
os.environ.pop("BACKTEST_OPTIONS_STORE", None)
os.environ.pop("BACKTEST_OPTIONS_PARQUET_ROOT", None)
os.makedirs(os.environ["BA2_HOME"], exist_ok=True)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(REPO, "testplatform", "backend")
for p in (BACKEND, os.path.join(REPO, "testplatform")):
    if p not in sys.path:
        sys.path.insert(0, p)
os.chdir(BACKEND)
logging.disable(logging.NOTSET if os.environ.get("SMOKE_LOG") else logging.DEBUG)


class _Counter(logging.Handler):
    """Counts the order-path messages the result blob does not carry: entries submitted / refused at
    creation (by reason) and DAY limits that expired unfilled (by direction)."""
    import re as _re
    SUB = _re.compile(r"Order creation result: True - Submitted (\w+) for (\S+)")
    REF = _re.compile(r"Order creation result: False - (.+?)(?: for | on |:|$)")
    EXP = _re.compile(r"option DAY order expired unfilled: OrderDirection\.(\w+) (\S+)")

    def __init__(self):
        super().__init__(logging.INFO)
        self.submitted = collections.Counter()
        self.refused = collections.Counter()
        self.expired = collections.Counter()

    def emit(self, record):
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 -- a malformed record is not ours to count
            return
        m = self.SUB.search(msg)
        if m:
            self.submitted[m.group(1)] += 1
            return
        m = self.REF.search(msg)
        if m:
            self.refused[m.group(1)[:90]] += 1
            return
        m = self.EXP.search(msg)
        if m:
            self.expired[m.group(1)] += 1


COUNTER = _Counter()
logging.getLogger().addHandler(COUNTER)


def _arm_counter():
    """Called right before the run (the launcher reconfigures logging while it builds the job)."""
    lg = logging.getLogger("ba2_common")
    for h in lg.handlers:               # its own console/file handlers stay at WARNING
        if h is not COUNTER:
            h.setLevel(max(h.level, logging.WARNING))
    lg.setLevel(logging.INFO)
    if COUNTER not in lg.handlers:
        lg.addHandler(COUNTER)          # ba2_common does not propagate to the root

import ba2test_launcher as L  # noqa: E402
from ba2_common.core import db as common_db  # noqa: E402

common_db.configure_db(os.path.join(_TMP, "keys.sqlite"))
common_db.init_db()

import app.models  # noqa: E402,F401
from app.models.database import Base, SessionLocal, engine  # noqa: E402

Base.metadata.create_all(engine)

STYLES = os.path.join(REPO, "tools", "option_styles.stage2.json")


def _job_config():
    """Run ``optimize`` for real with the GA and the top-N persist stubbed: returns the STORED config."""
    import app.services.strategy_optimization_handler as SOH
    from app.models.strategy_optimization import StrategyOptimization

    argv = ["optimize", "--expert", "DeterministicScorer", "--strategy", "O_STYLE",
            "--style-config", STYLES, "--style", "fast_premium", "--universe", CLI.symbols,
            "--start", CLI.start, "--end", CLI.end, "--interval", "1d", "--population", "2",
            "--generations", "1", "--rerun", "--name", f"fpsmoke-{os.getpid()}",
            "--initial-capital", "20000", "--equity-cap", "20000",
            "--options-store", "alphavantage", "--option-history-source", "alphavantage",
            "--option-size-within-fill-volume", "--estimates-source", "fmp",
            "--ohlcv-history-source", "alpaca", "--fill-model", "next_bar_open", "--run-schedule", "daily",
            "--profit-cap-pct", "2000.0", "--profit-share-cap-pct", "25.0"]
    if CLI.spread == "pess":
        argv += ["--option-spread-model", "legacy-pct", "--option-spread-pct", "20", "--option-spread-min-tick", "0.05"]
    else:
        argv += ["--option-spread-model", CLI.spread]
    captured = {}
    orig = L._cmd_optimize
    L._cmd_optimize = lambda a: (captured.__setitem__("args", a), 0)[1]
    try:
        L.main(list(argv))
    finally:
        L._cmd_optimize = orig
    SOH.handle_strategy_optimization = lambda t, p: {"status": "completed"}
    L._persist_top_backtests = lambda *a, **k: 0
    rc = L._cmd_optimize(captured["args"])
    assert rc in (0, None), rc
    db = SessionLocal()
    row = db.query(StrategyOptimization).order_by(StrategyOptimization.id.desc()).first()
    return row.optimization_config, row.strategy_id


def _seed_dummy_keys():
    """The launcher repointed ba2_common at the (temp) host DB: give it a DUMMY FMP key so providers
    construct; a cache miss then fails at the network instead of fetching anything."""
    from sqlmodel import Session, select
    from ba2_common.core.models import AppSetting
    common_db.init_db()
    with Session(common_db.get_engine()) as s:
        for k in ("FMP_API_KEY", "finnhub_api_key"):
            if s.exec(select(AppSetting).where(AppSetting.key == k)).first() is None:
                s.add(AppSetting(key=k, value_str="smoke-dummy-no-network"))
        s.commit()


def main() -> int:
    from app.models.strategy import Strategy
    from app.services.strategy_optimization_handler import _build_daily_trial_config
    from app.services.strategy_param_space import authored_genome, decode_params
    from app.services.backtest.daily_backtest_handler import run_daily_backtest

    cfg, strategy_id = _job_config()
    _seed_dummy_keys()
    db = SessionLocal()
    strat = db.query(Strategy).filter_by(id=strategy_id).first()
    from app.services.strategy_optimization_handler import job_param_space
    space = job_param_space(strat, cfg["expert_params"], False)
    genome = authored_genome(strat, space)
    missing = sorted(k for k in space if k not in genome)
    if missing:
        print("genes without an authored value (set to the domain middle/first choice):", missing)
    from ba2_experts.DeterministicScorer import DeterministicScorer
    defs = DeterministicScorer.get_settings_definitions()
    for k in missing:
        d = space[k]
        if k.startswith("schedule:"):
            genome[k] = 1          # analyse every weekday (the trader sells daily)
            continue
        dflt = (defs.get(k.split(":", 1)[1]) or {}).get("default")
        if dflt is not None and (d["type"] == "choice" and dflt in d["choices"]
                                 or d["type"] != "choice" and d["min"] <= float(dflt) <= d["max"]):
            genome[k] = dflt if d["type"] != "int" else int(dflt)
        else:
            genome[k] = d["choices"][0] if d["type"] == "choice" else (
                int((d["min"] + d["max"]) // 2) if d["type"] == "int" else (d["min"] + d["max"]) / 2)
    print("risk/model genes:", {k: v for k, v in genome.items() if k.startswith("model:")})
    if os.environ.get("SMOKE_LIST"):
        print({k: v for k, v in sorted(genome.items()) if not k.startswith("model:")})
    if CLI.loose:
        for k in list(genome):
            if k.startswith("cond:") and k.endswith(":enabled"):
                genome[k] = 0
            if k.endswith(":option_strike_method"):
                genome[k] = "delta"
            if k.endswith(":option_strike_delta"):
                genome[k] = 0.2
    for kv in CLI.set:
        k, v = kv.split("=", 1)
        assert k in genome, f"unknown gene {k}"
        genome[k] = type(genome[k])(float(v)) if not isinstance(genome[k], str) else v
    decoded = decode_params(strat, genome)
    windows = sorted({(a["option_dte_min"], a["option_dte_max"]) for r in decoded["entry_rules"]
                      for a in r["actions"] if "option_dte_min" in a})
    bt = dict(cfg["backtest"])
    trial = _build_daily_trial_config(bt, decoded, {"backtest_cfg": bt}, option_trade_records=True)
    trial["name"] = "fpsmoke"
    print(f"window {CLI.start}..{CLI.end} universe {CLI.symbols} spread {CLI.spread}")
    print("decoded entry DTE windows:", windows,
          "| tp", genome.get("cond:o_csp-tp:value"), "sl", genome.get("cond:o_csp-sl:value"),
          "| overrides", CLI.set or "none", "| loose" if CLI.loose else "")
    _arm_counter()
    res = run_daily_backtest(trial)
    _report(res)
    return 0


def _report(res):
    trades = res.get("trades") or []
    print(f"\nresult: total_return {res.get('total_return')}  max_drawdown {res.get('max_drawdown')}  "
          f"trades {res.get('total_trades')}  win_rate {res.get('win_rate')}")
    by_reason = collections.Counter()
    dtes = collections.Counter()
    kinds = collections.Counter()
    pnl_by_reason = collections.defaultdict(float)
    rows = []
    for t in trades:
        reason = t.get("exit_reason") or "?"
        exp = t.get("expiry")
        ed = (t.get("entry_time") or "")[:10]          # the DECISION bar
        leg = (t.get("entry_record") or {}).get("leg") or {}
        dte = leg.get("dte")                            # counted from the decision label (fill session)
        dtes[dte] += 1
        by_reason[reason] += 1
        pnl = float(t.get("pnl") or 0.0)
        pnl_by_reason[reason] += pnl
        kinds[t.get("option_strategy") or "(protective leg)"] += 1
        rows.append((ed, t.get("symbol"), exp, dte, reason, round(pnl, 2)))
    print("entries submitted:", dict(COUNTER.submitted), "| DAY limits expired unfilled (by side):",
          dict(COUNTER.expired))
    print("entries refused at creation:", dict(COUNTER.refused))
    print("entry DTE (from the decision label), per trade row:", dict(sorted(dtes.items(), key=lambda kv: (kv[0] is None, kv[0]))))
    print("exit reasons:", dict(by_reason))
    print("P&L by exit reason:", {k: round(v, 2) for k, v in pnl_by_reason.items()})
    print("by structure:", dict(kinds))
    for r in rows[:60]:
        print("  ", r)
    if os.environ.get("SMOKE_DUMP"):
        for t in trades:
            print(json.dumps(t, default=str)[:3000])
    if os.environ.get("SMOKE_KEYS"):
        print("result keys:", {k: (len(v) if isinstance(v, (list, dict)) else v) for k, v in res.items()})
        for k in ("analysis_failures", "entry_gate_record", "option_ledger_mismatches", "fill_bar_exits"):
            print(k, json.dumps(res.get(k), default=str)[:1500])
    extra = {k: res[k] for k in res if "option" in k.lower() and not isinstance(res[k], (list, dict))}
    if extra:
        print("option counters:", json.dumps(extra, default=str))


if __name__ == "__main__":
    sys.exit(main())
