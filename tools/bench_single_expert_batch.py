#!/usr/bin/env python
"""Single-expert TIMING benchmark for the multi-expert backtest change (plan 2026-12-10). NOT a pytest test.

ACCEPTANCE: every workload's median (pooled over 3 interleaved invocations per side, see NOISE) on the branch tip is
within +-2 % of the base (dev 5acba38f). Paste the JSON files' "median" lines and the --compare output into the PR.

Workloads (both single-expert, the GA's case):
  * synthetic: tools/perf_sample_bt.py's hermetic order-flow sample (PERF_SYMS x PERF_BARS), --runs times;
  * trial: a STORED optimization row's trial config (--row ID --window START END), rebuilt ONCE through
    rerun_handler.rebuild_config_for_backtest (the GA trial-config path, stored pins included) and run --trials
    times in-process with logging disabled, like a pool worker (first run discarded: memo warm-up).

    cd testplatform/backend
    set PYTHONPATH=<tree>/packages/common;<tree>/packages/providers;<tree>/packages/experts
    python ../../tools/bench_single_expert_batch.py --label tip1 --out bench-tip1.json [--row 1107 --window 2025-01-02 2025-03-31 --trials 5]
    python ../../tools/bench_single_expert_batch.py --compare bench-base1.json,bench-base2.json,bench-base3.json bench-tip1.json,bench-tip2.json,bench-tip3.json

Measure base and tip INTERLEAVED on the same idle machine (base, tip, base, tip, base, tip); the base tree is a
throwaway `git worktree add ..\\BA2-multiexpert-base 5acba38f` with this file copied into its tools/.

NOISE (measured 2026-12-11 on the unchanged tree, synthetic ~1.0 s/run): the median of ONE invocation moves by up to
3 % between identical runs (5 runs: 1.011 vs 1.034 s, a false FAIL at +-2 %; 15 runs: 1.010..1.040 s). The per-process
level varies, not only the per-run jitter, so more runs in one process do not fix it. Hence --runs defaults to 15 and
--compare takes a COMMA-SEPARATED list of files per side and judges the median of the POOLED times: 3 interleaved
invocations per side kept every same-code split within 1.75 % (pooled min within 0.8 %, printed for information).
The machine level drifts far more: the same code measured 1.01 s and, an hour later on a near-idle machine, 1.9-2.0 s
(a pure-Python loop slowed alike). A base figure from another session is NOT comparable; interleave, always.

The script refuses to measure when ba2_common / ba2_providers / ba2_experts or the backend ``app`` package resolve
OUTSIDE this tree: the shared venv's editable installs point at the main checkout, so a missing PYTHONPATH would
silently time the main clone's code instead of this tree's.
"""
import argparse
import json
import logging
import statistics
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
TOLERANCE_PCT = 2.0


def _assert_this_tree():
    """Fail loudly unless the timed code is THIS tree's (see the module docstring)."""
    import importlib
    wrong = []
    for name in ("ba2_common", "ba2_providers", "ba2_experts", "app"):
        mod = importlib.import_module(name)
        origin = Path(mod.__file__).resolve()
        if ROOT not in origin.parents:
            wrong.append(f"{name} -> {origin}")
    if wrong:
        raise SystemExit("refusing to measure: code resolves outside this tree " + str(ROOT) + ": "
                         + "; ".join(wrong) + " (set PYTHONPATH to this tree's packages/*, see the docstring)")


def _synthetic(runs):
    sys.path.insert(0, str(TOOLS))
    import perf_sample_bt as P  # hermetic; inserts this tree's backend on sys.path
    _assert_this_tree()
    # perf_sample_bt's hand-built engine config names no ``estimates_source`` and the engine refuses such a
    # config (EstimatesSourceMissing, no default). Answer "fmp" for this hermetic sample only, exactly as the
    # pytest harness does (tests/conftest.py _tolerant_estimates_source): the stub expert reads no estimates.
    # Done here, not in perf_sample_bt, so this ONE file copied into the base tree measures both trees alike.
    from ba2_common.core import estimates_source as es
    real = es.resolve_job_estimates_source
    es.resolve_job_estimates_source = (
        lambda cfg: "fmp" if cfg.get(es.ESTIMATES_SOURCE_KEY) in (None, "") else real(cfg))
    try:
        P._run_once()                               # warm: imports, seam wiring, first touch
        times, orders = [], 0
        for _ in range(runs):
            dt, orders = P._run_once()
            times.append(dt)
    finally:
        es.resolve_job_estimates_source = real
    if not orders:
        raise SystemExit("synthetic sample placed NO orders: the timing would not measure the order path")
    return {"times": times, "median": statistics.median(times), "min": min(times), "orders": orders}


def _trial(row, window, trials):
    sys.path.insert(0, str(ROOT / "testplatform"))
    from ba2test_launcher import _enter_backend
    _enter_backend()
    _assert_this_tree()
    from app.models.backtest import Backtest
    from app.models.database import SessionLocal
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from app.services.backtest.rerun_handler import rebuild_config_for_backtest
    db = SessionLocal()
    try:
        bt = db.query(Backtest).filter(Backtest.id == row).first()
        if bt is None:
            raise SystemExit(f"backtest {row} not found")
        config = rebuild_config_for_backtest(bt, db, window=tuple(window))
    finally:
        db.close()
    config.update(backtest_id=980_000_000 + row, persist_trading_db=False)
    logging.disable(logging.INFO)
    times, trades = [], None
    for k in range(trials + 1):
        t = time.perf_counter()
        res = run_daily_backtest(dict(config))
        dt = time.perf_counter() - t
        if k:                                        # discard the memo-filling first run
            times.append(dt)
        trades = res["total_trades"]
    return {"times": times, "median": statistics.median(times), "min": min(times), "total_trades": trades}


def _pooled(paths):
    """{workload: all run times} over a comma-separated list of result files (see NOISE in the docstring)."""
    files = [json.loads(Path(p).read_text()) for p in paths.split(",") if p]
    names = set.intersection(*(set(f["workloads"]) for f in files))
    return {n: [x for f in files for x in f["workloads"][n]["times"]] for n in names}, len(files)


def _compare(base_paths, tip_paths):
    (base, nb), (tip, nt) = _pooled(base_paths), _pooled(tip_paths)
    if not base or set(base) != set(tip):
        print(f"REFUSED: the two sides measured different workloads (base {sorted(base)}, tip {sorted(tip)})")
        return 1
    if nb != nt:
        print(f"REFUSED: {nb} base file(s) vs {nt} tip file(s); interleave equal counts so process offsets balance")
        return 1
    ok = True
    for name in sorted(set(base) & set(tip)):
        b, t = statistics.median(base[name]), statistics.median(tip[name])
        delta = (t - b) / b * 100.0
        dmin = (min(tip[name]) - min(base[name])) / min(base[name]) * 100.0
        verdict = "PASS" if abs(delta) <= TOLERANCE_PCT else "FAIL"
        ok &= verdict == "PASS"
        print(f"{name:<10} base {b:.3f}s ({nb} files, {len(base[name])} runs)  tip {t:.3f}s ({nt} files, "
              f"{len(tip[name])} runs)  median delta {delta:+.2f}%  {verdict}  (min delta {dmin:+.2f}%)")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label")
    ap.add_argument("--out")
    ap.add_argument("--runs", type=int, default=15)
    ap.add_argument("--row", type=int)
    ap.add_argument("--window", nargs=2)
    ap.add_argument("--trials", type=int, default=5)
    ap.add_argument("--compare", nargs=2, metavar=("BASE[,BASE...]", "TIP[,TIP...]"))
    ns = ap.parse_args()
    if ns.compare:
        return _compare(*ns.compare)
    if not (ns.label and ns.out):
        ap.error("--label and --out are required to measure")
    if (ns.row is None) != (ns.window is None):
        ap.error("--row and --window go together")
    out_path = Path(ns.out).resolve()               # before _trial's _enter_backend chdirs into backend/
    out = {"label": ns.label, "workloads": {"synthetic": _synthetic(ns.runs)}}
    if ns.row is not None:
        out["workloads"]["trial"] = _trial(ns.row, ns.window, ns.trials)
    out_path.write_text(json.dumps(out, indent=1))
    for name, w in out["workloads"].items():
        print(f"{ns.label} {name}: median {w['median']:.3f}s over {len(w['times'])} runs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
