# Multi-expert backtest Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replay a deployment: several experts (stock, FactorRanker, option) trade ONE `BacktestAccount`, each with
its live share (`virtual_equity_pct`), reserve (`overalloc_min_res_pct`) and priority. The output is a report with
the combined result, each member's share of it, a conflict log and the standalone-sum diagnostic. It ships as the CLI
command `ba2-test multi-expert run --spec spec.json --out report.json`. Spec:
`docs/plans/2026-12-10-multi-expert-backtest-design.md`.

**Architecture:** A new module `testplatform/backend/app/services/backtest/multi_expert.py` parses the spec, resolves
each member into one complete single-expert run config (a stored row through `rerun_handler.rebuild_config_for_backtest`,
a live instance read read-only from its trade DB), and merges the members into ONE run config that carries a
`multi_expert` block. `run_daily_backtest` seeds each member as its own `ExpertInstance` (share, reserve, priority,
`enabled=True`) in descending priority order. The live share/reserve functions then run unchanged. Every new engine and
account behaviour (per-member universe/screener gate, wash-trade gate and retry, buying power net of working buys,
conflict log, capital samples) is gated on **more than one member**. A one-member run takes today's code path byte for
byte.

**Tech Stack:** Python 3, SQLModel/SQLAlchemy (SQLite, read-only URI for the live DB), the in-memory trade store
(`ba2_common.core.trade_store`), pytest, argparse (`testplatform/ba2test_launcher.py`).

---

## Code facts (verified on dev 5acba38f; re-check line numbers before editing)

Live share, reserve and priority:
- `packages/common/ba2_common/core/interfaces/MarketExpertInterface.py`:
  - `capital_transactions` :186 and `used_balance_for_transactions` :355.
  - `OVERALLOC_MIN_RES_PCT` :497. The setting definition is :824 (float, default 0.0).
  - `overalloc_reserved_by_others` :500-543. It reads ALL `ExpertInstance` rows plus each row's settings on every
    call, and returns 0.0 at :531 when no expert reserves. The one-expert path already pays for this today.
  - `_virtual_share` :1939 and `get_available_balance` :2049.
  - `_available_balance_breakdown` :2069-2226: it clamps to the actual available balance minus the reserve at
    :2129-2150, then to the exposure headroom at :2182-2215.
  - `_get_actual_available_balance` :2334 is static. `ExpertBalance` :125. `resolve_all_settings` :1618.
    `enabled_instruments_config` :140.
- `ba2_trade_platform/core/ExpertPriority.py`:
  - `_blocked` :56-58 blocks a run only while a run with **strictly higher** priority exists on the same
    (cohort, account).
  - `_next_action` :98-127 drains in `sorted(-priority)`, which is stable in registration order.
  - Entry is processed before manage (:109-112).
- `JobManager._execute_scheduled_group` :1797-1882 registers the runs in the order of the due jobs (the scheduler
  registry's insertion order, which `_schedule_all_expert_jobs` :674 fills in `get_all_instances` order). It submits
  them sorted by `(-priority, str(subtype))`. **There is no tie-break: equal priorities are not mutually blocked and
  process concurrently.**

Backtest engine (`testplatform/backend/app/services/backtest/daily_engine.py`):
- `_screened_symbols_for_bar` :231-299 is pure and takes (runtime, gate, wheel).
- `DailyBacktestEngine` :533:
  - `__init__` :556-690. It reads `config.get("screener_runtime")` at :591 and builds `PanelGate`/`WheelGate` at
    :599-615.
  - `run`/`_run_in_scope` :760-1120. The per-expert loop is :958-1034, in list order: entry pass then manage pass per
    expert.
  - `_bar_universes` :1168-1198. `_entry_schedule` :1451 and `_manage_schedule` :1464 (config-level overrides win).
  - `_run_expert_bar` :1483. `_stage_recommendation_candidate` :1556, with the option route at :1706-1710.
  - `_manage_open_positions` :1861 reads the expert's `open_positions_ruleset_id` off its row.
    `_held_transactions` :2036 is per expert.
  - `_run_bypass_expert_bar` :2089. `_fills_and_settlements` :2155-2260, with the margin call at :2235-2244.
  - `_size_and_submit_candidates` :2480-2562 and `_fail_refused_entry` :2564. Snapshot :1087; `_is_session_close` :328.
- **Rulesets are already per expert in the engine** (the tuple's `ruleset_id` and the row's open-positions id). Only
  the handler makes them run-level.

Handler (`daily_backtest_handler.py`):
- `_SUPPORTED_EXPERTS` :240, `derive_warmup_days` :312 (takes `[{"class": name}]`), `strategy_uses_options` :149,
  `_build_config` :476.
- `run_daily_backtest` :999-1353. The experts are built at :1215; the results are assembled at :1278-1348, inside the
  per-run trading-DB `with` block.
- `_run_facts` :1423 and `_expert_decision_settings` :1729.
- `_build_experts` :1468-1689 reads `buy_tree`/`exit_rules`/`entry_rules`/`entry_action`/`enable_short` from the
  RUN config (:1505-1513) and seeds `instance_id=idx` (1-based, :1587). The bypass seed is :1621-1632 and the classic
  seed :1633-1642. Forced settings are applied at :1682.
- `backtest_db.seed_expert_instance` :220-264 sets `enabled=True` and a `virtual_equity_pct` parameter (default
  100). It never sets priority, so the column default is 1.

Account (`backtest_account.py`):
- `BacktestAccount` :616. `get_account_info` :3029 has `buying_power = max(cash, 0)` at :3051, multiplier 1.0, and
  the note "leverage = larger starting balance (operator decision 2026-09-08)".
- `opened_position_snapshot` :3119, `_active_orders` :3164, `_orders_filtered` :3191.
- `_is_washtrade_lock_candidate` :3275-3284 returns False.
- `refresh_orders` :3314-3412 builds its working set from every ACTIVE status (WASHTRADE_LOCKED included) at
  :3349-3358.
- `_apply_bracket_exits` :4722-4834 works **per transaction**: it sums the net filled quantity of the transaction's
  own orders (:4757-4771).
- `_submit_order_impl` :7546 ignores `use_complex_order`. Also `reduce_transaction` :7580, `adjust_tp/sl/tp_sl`
  :7635-7687 (lean: levels stored on the transaction) and `_apply_fill` :7912.

Shared trade code:
- `AccountInterface.py`:
  - Wash-trade gate in `submit_order` :475-532 (complex when TP/SL, else `WASHTRADE_LOCKED`). The adjust block is
    skipped for a complex submission at :541-545.
  - `_is_washtrade_lock_candidate` :596-617. `_find_opposing_working_order` :619-647 queries SQLite through
    `get_db()`, so it **sees nothing in the backtest's in-memory trade store**.
  - `close_transaction` :2392 works per transaction.
- `TradeActions.py`: `SellAction` :731-860 closes the expert's OWN transactions. `CloseAction` :1088-1122 goes
  through `close_transaction(transaction_id)`.
- `TradeManager.py`:
  - `_WASHTRADE_LOCK_MAX_AGE_HOURS` :104 and `_WASHTRADE_LOCK_WARN_AGE_HOURS` :107.
  - `_check_all_washtrade_locked_orders` :1521-1614 is LIVE-ONLY and has no backtest counterpart.
  - `_is_closing_order` :1616-1667, `_washtrade_lock_age_hours` :1670, `_expire_washtrade_locked_order` :1684.
  - The shared helpers `entry_submit_stop` and `fail_unsent_entry` live in `ba2_common/core/trade_cycle.py` (:659,
    :475).
- **Bug (the design's "first task" failure):** `packages/experts/ba2_experts/FactorRanker/portfolio.py`
  `get_holdings` :166-251 reads the held quantity in a backtest from the ACCOUNT LEDGER (`account._positions`,
  :219-238). That figure is netted across every expert. On a shared book FactorRanker therefore counts, and sells,
  other members' shares. `_submit_sell` :623-689 attaches the whole sale to FactorRanker's own transaction.

Member sources:
- `rerun_handler.rebuild_config_for_backtest(bt, db, window=...)` :422 applies the stored pins. It allows a window
  override **only for optimization-derived rows** (:450-451). `tools/rerun_stored_row.py` is the reference caller,
  including the read-only `--source-db` URI.
- `ba2_common/core/rules_export_import.py`: `ruleset_export_body` :181 (pure) and `RulesImporter.import_ruleset`
  :458.
- `ExtendableSettingsInterface.decode_setting_rows` :74 (pure).
- `models.py`: `ExpertInstance` :27-38 (`priority` :32), `ExpertSetting` :40, `Ruleset` :65, `EventAction` :79,
  `RulesetEventActionLink` :13.
- Live export reference (the forward direction): `ba2_trade_platform/core/expert_batch_export_import._export_one` :69.

CLI: `testplatform/ba2test_launcher.py`. `main` :13017 calls `_enter_backend()` first. Subparsers start at :13043; the
nested pattern is `replay` :13194-13195; the dispatch dict is :14010-14030; `_caller_path` is :71.

Existing goldens and fixtures (run from `testplatform/backend`):
- `tests/backtest/test_equity_golden_run.py`: `run_golden_backtest()`, `fingerprint(account)`, equity stub, engine
  level.
- `tests/backtest/test_option_golden_run.py`: `run_option_golden_backtest()`, O_LEAP, engine level, uses
  `seed_expert_instance`.
- `tests/backtest/test_daily_engine_bypass.py`: `_StubBypassExpert`, `_build_run`.
- `tests/backtest/fixtures/e2e_support.py`: `earnings_drift_payload`, `insider_cluster_payload`,
  `hermetic_providers`, `new_backtest_row`.
- `tests/backtest/test_factorranker_weighting_gene.py` (`W._space/_genome/_trial/_hermetic`) and
  `test_factorranker_rebalance_equity.MULTI_END`: a real FactorRanker GA trial through `run_daily_backtest`.
- `tests/backtest/_no_atr.NoAtrIndicatorProvider`.
- `tests/test_flag_off_golden_names.py` (capband job names; must stay green).
- Live wash-trade tests (repo root): `tests/test_washtrade_lock.py`, `tests/test_reductions_survive_the_ceiling.py`,
  `tests/test_live_entry_stop_reconciliation.py`, `tests/test_funded_entry_loop.py`.

Versions on base: `TEST_APP_VERSION` 2026.12.0212; `APP_VERSION` 2026.12.1321; ba2_common 2026.12.00058; ba2_experts
2026.12.00026. Minimums: ba2_common .00058, ba2_providers .00030, ba2_experts .00026.

## Decisions where the design is silent

All of these are flagged in the PR.
1. **Tie-break.** Live has none (equal priorities process concurrently). The backtest orders equal priorities by spec
   position, which is the seeded instance id 1..n. The report states this.
2. **`margin_factor` must be 1.0.** The backtest is unlevered by operator decision 2026-09-08
   (`get_account_info` docstring; `docs/plans/2026-09-09-margin-live-backtest-parity.md`). To model a levered live
   account, give `initial_cash = equity x factor`. Any other value is refused.
3. **A required `run` block in the spec**: `execution_interval`, `ohlcv_history_source`, `estimates_source`,
   `account_settings`, `seed`, plus option data keys when an option member exists. Live members carry none of these.
   Stored-row members must equal the block, otherwise the run is refused (the data-source rule).
4. **Buying power on a shared book** is cash minus working BUY notional, which is what Alpaca reports. Without it the
   higher-priority member's same-bar entry is invisible to the next member's sizing, and the fill-time cash-secured
   guard clamps instead. Shared book only.
5. **Wash-trade retry.** The live retry is extracted to `ba2_common/core/washtrade.py`, and `TradeManager` and the
   engine both call it (one function, two callers). `_find_opposing_working_order` reads through `trade_store`, so the
   backtest's in-memory book is visible to it. Live behaviour is unchanged (the live wash-trade tests are the guard).
   The backtest retries right after the fill pass, so a re-submitted order fills one bar later than its blocker.
6. **v1 refusals**: a live FactorRanker with `universe_source == "screener"` (lifted by Task 11b); a
   standalone stored row whose window differs from the spec; a row with more than one expert; `_ga_trial` set.
7. **Equity cap.** A stored row's `equity_cap` is dropped (the design says no cap). The report notes each one.

## Test commands

- Test-platform tests: cwd `C:/Users/basti/Documents/dev/BA2-multiexpert/testplatform/backend` (its `pytest.ini`
  pins this worktree's `packages/*` and `..`). Run:
  `C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/backtest/<file>.py -x -q`
- Repo-root tests (live `TradeManager`, `packages/common/tests`): cwd `C:/Users/basti/Documents/dev/BA2-multiexpert`.
  Run: `C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/<file>.py -x -q`. **VERIFY** that this venv
  carries the live deps (`nicegui`, `ib_async`, …). If it does not, use the main clone's `.venv\Scripts\python.exe` as
  the interpreter only; never edit the main clone.
- **One pytest at a time** (worktree quirk).

## Versions for the final push (Task 17)

Read each file at push time and add 1 to NNNNN; the month stays 2026.12.

| File | From → To (at base) | Why |
|---|---|---|
| `testplatform/version.py` `TEST_APP_VERSION` | 2026.12.0212 → 0213 | engine, handler, account, CLI, tests |
| `packages/common/ba2_common/version.py` + `packages/common/pyproject.toml` | 2026.12.00058 → 00059 | `washtrade.py`, `AccountInterface.py` |
| `packages/experts/ba2_experts/version.py` + `packages/experts/pyproject.toml` | 2026.12.00026 → 00027 | `FactorRanker/portfolio.py` |
| `ba2_trade_platform/version.py` `APP_VERSION` | 2026.12.1321 → 1322 | `TradeManager.py` delegation |
| `testplatform/required_package_versions.py` | **unchanged** | goldens unchanged, so GA results do not move |
| `testplatform/ga_neutral_package_paths.py` | **unchanged** | `AccountInterface`, `washtrade`, `FactorRanker` are backtest-imported, so they are never neutral |

Guard: `tools/check_package_versions.py` rule 1 passes on the two PACKAGE bumps. Rule 2 (shipped non-neutral package
change) passes because `TEST_APP_VERSION` is bumped in the same diff. Workers re-sync on the TEST bump when a master
running the new code serves them. Push only between jobs, per the CLAUDE.md boundary checklist.

---

## Task 1: Capture the single-expert golden baseline (BEFORE any code change)

**Files:**
- Create: `testplatform/backend/tests/backtest/_results_fingerprint.py`
- Create: `testplatform/backend/tests/backtest/test_single_expert_golden_guard.py`
- Create (generated): `testplatform/backend/tests/backtest/golden/single_expert_guard.json`

**Step 1: Write the fingerprint helper**

```python
# tests/backtest/_results_fingerprint.py
"""Full-precision fingerprint of a ``run_daily_backtest`` results dict (multi-expert plan 2026-12-10).

Equity-golden style: every float through repr, trades in a canonical order, the curve point by point.
DB-assigned ids are deliberately excluded."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict

TRADE_FIELDS = ("symbol", "direction", "entry_time", "exit_time", "size", "entry_price", "exit_price",
                "pnl", "pnl_pct", "bars_held", "exit_reason")
SUMMARY_FIELDS = ("total_trades", "total_return", "max_drawdown", "annualized_return", "final_equity")


def _r(x: Any) -> Any:
    if x is None:
        return None
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return repr(float(x))
    return str(x)


def results_fingerprint(results: Dict[str, Any], *, with_curve: bool = True) -> Dict[str, Any]:
    trades = sorted(({f: _r(t[f]) for f in TRADE_FIELDS} for t in results["trades"]),
                    key=lambda row: json.dumps(row, sort_keys=True))
    payload: Dict[str, Any] = {"trades": trades, **{k: _r(results[k]) for k in SUMMARY_FIELDS}}
    if with_curve:
        payload["curve"] = [[str(p["date"]), _r(p["equity"])] for p in results["equity_curve"]]
    payload["sha256"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return payload
```

**Step 2: Write the guard test**

```python
# tests/backtest/test_single_expert_golden_guard.py
"""SINGLE-EXPERT RESULTS GUARD for the multi-expert backtest (plan 2026-12-10).

Pinned on dev 5acba38f BEFORE any multi-expert change: the full results of two single-expert runs through the REAL
``run_daily_backtest`` (the GA's path), namely
  * a stock expert: FMPEarningsDrift over the hermetic e2e fixture;
  * FactorRanker: the real expert on a GA trial config (_build_daily_trial_config).
The engine-level option (O_LEAP) and equity-stub runs are pinned by test_option_golden_run.py and
test_equity_golden_run.py. The four together are the plan's golden set, and the multi-expert work must leave all
four EXACTLY as pinned.

Regenerate ONLY on the untouched base, deliberately:
    BA2_REGEN_SINGLE_EXPERT_GOLDEN=1 python -m pytest tests/backtest/test_single_expert_golden_guard.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.backtest._results_fingerprint import results_fingerprint

GOLDEN_PATH = Path(__file__).with_name("golden") / "single_expert_guard.json"


def _earnings_drift_results():
    from app.services.backtest import daily_backtest_handler as H
    from tests.backtest.fixtures.e2e_support import (earnings_drift_payload, hermetic_providers,
                                                     new_backtest_row)
    config = H._build_config(earnings_drift_payload(new_backtest_row("golden-guard-ed"), seed=42))
    with hermetic_providers():
        return H.run_daily_backtest(config)


def _factorranker_results():
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from tests.backtest import test_factorranker_weighting_gene as W
    from tests.backtest.test_factorranker_rebalance_equity import MULTI_END
    _, space = W._space()
    flat = W._genome(space, "rank", **{"model:risk_per_trade_pct": 5.0})
    _, trial = W._trial(flat, end=MULTI_END)
    with W._hermetic(fractionable=False):
        return run_daily_backtest(trial)


RUNS = {"earnings_drift_handler": _earnings_drift_results,
        "factorranker_trial": _factorranker_results}


@pytest.mark.parametrize("name", sorted(RUNS))
def test_single_expert_run_matches_the_pre_change_baseline(name):
    fp = results_fingerprint(RUNS[name]())
    assert fp["trades"], f"{name}: the guard run placed no trade; the pin would mean nothing"
    if os.environ.get("BA2_REGEN_SINGLE_EXPERT_GOLDEN") == "1":
        data = json.loads(GOLDEN_PATH.read_text(encoding="utf-8")) if GOLDEN_PATH.exists() else {}
        data[name] = fp
        GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN_PATH.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        pytest.skip(f"regenerated {name}")
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))[name]
    assert fp["sha256"] == golden["sha256"], (
        f"{name}: single-expert results MOVED (golden {golden['sha256'][:12]} now {fp['sha256'][:12]}); "
        f"first differing trade: "
        f"{next((a, b) for a, b in zip(golden['trades'], fp['trades']) if a != b) if golden['trades'] != fp['trades'] else 'curve/summary'}")
```

**VERIFY** the helper signatures (`W._genome(space, weighting, **pins)`, `W._trial(...)` returning
`(decoded, trial)`, `W._hermetic(fractionable=...)`) against `test_factorranker_rebalance_equity._run` (:76-86).

**Step 3: Run and see it fail (there is no golden file yet)**

`C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q`
Expected: FAIL with `FileNotFoundError` on `single_expert_guard.json`.

**Step 4: Capture the baseline on the untouched tree**

```
set BA2_REGEN_SINGLE_EXPERT_GOLDEN=1
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/backtest/test_single_expert_golden_guard.py -q
set BA2_REGEN_SINGLE_EXPERT_GOLDEN=
```
(In Git Bash, prefix the command with `BA2_REGEN_SINGLE_EXPERT_GOLDEN=1` instead.) Expected: 2 skipped ("regenerated").
`git diff --stat` must show only the three new files.

**Step 5: Run the guard and the two existing goldens**

```
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/backtest/test_equity_golden_run.py -x -q
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/backtest/test_option_golden_run.py -x -q
```
Expected: all PASS. Run the guard twice: the second run must also pass (determinism).

**Step 6: Commit.** Message: `test(multi-expert): pin single-expert handler goldens (ED, FactorRanker) before any change`

---

## Task 2: Single-expert timing benchmark (script; not collected by pytest)

**Files:**
- Create: `tools/bench_single_expert_batch.py`

**Step 1: Write the script**

```python
#!/usr/bin/env python
"""Single-expert TIMING benchmark for the multi-expert backtest change (plan 2026-12-10). NOT a pytest test.

ACCEPTANCE: every workload's median on the branch tip is within +-2 % of the base (dev 5acba38f). Paste both JSON
files' "median" lines and the --compare output into the PR.

Workloads (both single-expert, the GA's case):
  * synthetic: tools/perf_sample_bt.py's hermetic order-flow sample (PERF_SYMS x PERF_BARS), --runs times;
  * trial: a STORED optimization row's trial config (--row ID --window START END), rebuilt ONCE through
    rerun_handler.rebuild_config_for_backtest (the GA trial-config path, stored pins included) and run --trials
    times in-process with logging disabled, like a pool worker (first run discarded: memo warm-up).

    cd testplatform/backend
    set PYTHONPATH=<tree>/packages/common;<tree>/packages/providers;<tree>/packages/experts
    python ../../tools/bench_single_expert_batch.py --label tip --out bench-tip.json [--row 1107 --window 2025-01-02 2025-03-31 --trials 5]
    python ../../tools/bench_single_expert_batch.py --compare bench-base.json bench-tip.json

Measure base and tip INTERLEAVED on the same idle machine (base, tip, base, tip, base, tip); the base tree is a
throwaway `git worktree add ..\\BA2-multiexpert-base 5acba38f` with this file copied into its tools/.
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


def _synthetic(runs):
    sys.path.insert(0, str(TOOLS))
    import perf_sample_bt as P  # hermetic; inserts this tree's backend on sys.path
    P._run_once()                                   # warm: imports, seam wiring, first touch
    times, orders = [], 0
    for _ in range(runs):
        dt, orders = P._run_once()
        times.append(dt)
    if not orders:
        raise SystemExit("synthetic sample placed NO orders: the timing would not measure the order path")
    return {"times": times, "median": statistics.median(times), "orders": orders}


def _trial(row, window, trials):
    sys.path.insert(0, str(ROOT / "testplatform"))
    from ba2test_launcher import _enter_backend
    _enter_backend()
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
    return {"times": times, "median": statistics.median(times), "total_trades": trades}


def _compare(base_path, tip_path):
    base, tip = (json.loads(Path(p).read_text()) for p in (base_path, tip_path))
    ok = True
    for name in sorted(set(base["workloads"]) & set(tip["workloads"])):
        b, t = base["workloads"][name]["median"], tip["workloads"][name]["median"]
        delta = (t - b) / b * 100.0
        verdict = "PASS" if abs(delta) <= TOLERANCE_PCT else "FAIL"
        ok &= verdict == "PASS"
        print(f"{name:<10} base {b:.3f}s  tip {t:.3f}s  delta {delta:+.2f}%  {verdict}")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label")
    ap.add_argument("--out")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--row", type=int)
    ap.add_argument("--window", nargs=2)
    ap.add_argument("--trials", type=int, default=5)
    ap.add_argument("--compare", nargs=2)
    ns = ap.parse_args()
    if ns.compare:
        return _compare(*ns.compare)
    if not (ns.label and ns.out):
        ap.error("--label and --out are required to measure")
    if (ns.row is None) != (ns.window is None):
        ap.error("--row and --window go together")
    out = {"label": ns.label, "workloads": {"synthetic": _synthetic(ns.runs)}}
    if ns.row is not None:
        out["workloads"]["trial"] = _trial(ns.row, ns.window, ns.trials)
    Path(ns.out).write_text(json.dumps(out, indent=1))
    for name, w in out["workloads"].items():
        print(f"{ns.label} {name}: median {w['median']:.3f}s over {len(w['times'])} runs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

(`--runs`/`--trials` defaults are CLI conveniences of a measurement script, not run config.)

**Step 2: Smoke-run it on the untouched tree**

From `testplatform/backend` with PYTHONPATH set to this worktree's packages, run
`C:/Users/basti/ba2-venvs/test/Scripts/python.exe ../../tools/bench_single_expert_batch.py --label base0 --out %TEMP%\bench-base0.json --runs 3`.
Expected: a `synthetic: median …s` line, orders > 0. Do not commit the JSON. Task 17 records the real interleaved
figures.

**Step 3: Commit.** Message: `tools: single-expert timing benchmark for the multi-expert change (+-2% acceptance)`

---

## Task 3: FIRST FUNCTIONAL TEST — one member's exit never touches another member's shares

**Files:**
- Create: `testplatform/backend/tests/backtest/_multi_expert_harness.py`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_shared_symbol.py`

**Step 1: Write the harness** (two or more experts on ONE `BacktestAccount`, engine level, hermetic):

```python
# tests/backtest/_multi_expert_harness.py
"""Several experts on ONE BacktestAccount, through the REAL engine (multi-expert plan 2026-12-10).

Each member: instance_id, label, a factory(instance_id, price_source) -> expert, its share/reserve/priority, and
either an entry ruleset built here (entry_actions for TP/SL brackets, exit_rules for an OPEN_POSITIONS ruleset) or
bypass=True (FactorRanker-style). The members are seeded in the order given; ``sort_by_priority`` reproduces the
handler's order (Task 10)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List

STARTING_CASH = 100_000.0


def business_days(start: date, n: int) -> List[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def bar_rows(days, closes):
    rows = []
    for i, (d, c) in enumerate(zip(days, closes)):
        o = closes[i - 1] if i else c
        rows.append({"Date": d, "Open": o, "High": round(max(o, c) * 1.002, 4),
                     "Low": round(min(o, c) * 0.998, 4), "Close": c, "Volume": 1_000_000})
    return rows


def build(members: List[Dict[str, Any]], bars: Dict[str, list], *, start: datetime, end: datetime,
          account_id: int, shared_book: bool, multi_block: bool, sort_by_priority: bool = False):
    from app.services.backtest.backtest_account import BacktestAccount
    from app.services.backtest.backtest_db import (backtest_trading_db, seed_account_definition,
                                                   seed_expert_instance)
    from app.services.backtest.daily_engine import DailyBacktestEngine
    from app.services.backtest.default_rulesets import (seed_enter_long_ruleset,
                                                        seed_open_positions_ruleset,
                                                        seed_ruleset_from_tree)
    from app.services.backtest.price_source import AsOfPriceSource
    from app.services.backtest.seam_wiring import wire_backtest_seams
    from tests.backtest._no_atr import NoAtrIndicatorProvider

    cfg = {"starting_cash": STARTING_CASH, "commission_per_trade": 0.0, "slippage_bps": 0.0,
           "fill_model": "next_bar_open"}
    resolver = wire_backtest_seams()
    ctx = backtest_trading_db(f"multi-expert-{account_id}")
    ctx.__enter__()
    seed_account_definition(account_id, cfg)
    ps = AsOfPriceSource(ohlcv_provider=None)
    for sym, rows in bars.items():
        ps.load_bars(sym, rows)
    account = BacktestAccount(account_id, ps, cfg)
    resolver.register_account(account_id, account)
    if shared_book:
        account.enable_shared_book()            # exists from Task 4
    experts = []
    for m in members:
        iid = m["instance_id"]
        if m.get("bypass"):
            enter_id = seed_enter_long_ruleset(name=f"me-bypass-{iid}")
            open_id = None
        elif m.get("entry_actions"):
            enter_id = seed_ruleset_from_tree(None, name=f"me-enter-{iid}", entry_actions=m["entry_actions"])
            open_id = seed_open_positions_ruleset(m["exit_rules"], name=f"me-exit-{iid}") if m.get("exit_rules") else None
        else:
            enter_id = seed_enter_long_ruleset(name=f"me-enter-{iid}")
            open_id = seed_open_positions_ruleset(m["exit_rules"], name=f"me-exit-{iid}") if m.get("exit_rules") else None
        seed_expert_instance(account_id=account_id, expert_class_name=m["label"], enter_market_ruleset_id=enter_id,
                             open_positions_ruleset_id=open_id, virtual_equity_pct=m["pct"], instance_id=iid,
                             priority=m["priority"])          # `priority` exists from Task 5
        expert = m["factory"](iid, ps)
        settings = {"allow_automated_trade_opening": (True, "bool"), "enable_buy": (True, "bool"),
                    "overalloc_min_res_pct": (float(m["reserve"]), "float")}
        settings.update(m.get("settings", {}))
        expert.save_settings(settings)
        resolver.register_expert(iid, expert)
        experts.append((m, (expert, iid, {}, None if m.get("bypass") else enter_id)))
    if sort_by_priority:
        experts.sort(key=lambda e: (-e[0]["priority"], e[0]["instance_id"]))
    config = {"start_date": start, "end_date": end, "seed": 42,
              "enabled_instruments": sorted({s for m in members for s in m["symbols"]})}
    if multi_block:
        config["multi_expert"] = {"members": [
            {"instance_id": m["instance_id"], "label": m["label"], "symbols": list(m["symbols"]),
             "priority": m["priority"], "virtual_equity_pct": m["pct"],
             "overalloc_min_res_pct": m["reserve"], "member_config": {}} for m in members]}
    engine = DailyBacktestEngine(account=account, experts=[e for _m, e in experts], price_source=ps,
                                 config=config, indicator_provider=NoAtrIndicatorProvider())
    return engine, account, ps, ctx
```

In this task, `shared_book`, the `priority=` keyword and `multi_block` are not yet supported. Write the harness as
above, but the Task-3 tests call it with `shared_book=False, multi_block=False`. Temporarily omit `priority=` from the
`seed_expert_instance` call (Task 5 adds it back). The FactorRanker case sets `account.shared_by_experts = True` by
hand (see below).

**Step 2: Write the tests**

```python
# tests/backtest/test_multi_expert_shared_symbol.py
"""Two experts holding ONE symbol on ONE BacktestAccount: one expert's exit (bracket TP/SL, a ruleset close, a
FactorRanker rebalance sell) never sells the other's shares, and each expert's TP/SL covers only its own quantity.
Design 2026-12-10, "Shared symbols": the FIRST implementation task."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface
from ba2_common.core.types import OrderDirection, OrderRecommendation, Recommendation, TransactionStatus
from tests.backtest import _multi_expert_harness as H

DAYS = H.business_days(date(2024, 1, 2), 12)
START = datetime(DAYS[0].year, DAYS[0].month, DAYS[0].day)
END = datetime(DAYS[-1].year, DAYS[-1].month, DAYS[-1].day)
RISING = [100.0, 100.0, 104.0, 106.0, 108.0, 110.0, 111.0, 112.0, 113.0, 114.0, 115.0, 116.0]


class _BuyOnce(MarketExpertInterface):
    """BUY ``symbol`` on the first bar only; HOLD everything else."""
    def __init__(self, id, ps, symbol):
        super().__init__(id)
        self._ps, self._symbol = ps, symbol

    @classmethod
    def description(cls):
        return "buy-once stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        sym = getattr(self, "_gather_symbol", None)
        close = self._ps.close_at(sym, as_of) if sym else None
        first = as_of.date() == DAYS[0]
        sig = OrderRecommendation.BUY if (sym == self._symbol and first and close) else OrderRecommendation.HOLD
        return Recommendation(signal=sig, confidence=80.0, current_price=float(close or 0.0),
                              details="stub", expected_profit_percent=5.0)


def _txn(expert_id, symbol):
    from ba2_common.core.trade_store import transactions_where
    rows = [t for t in transactions_where(expert_id=expert_id, symbol=symbol)
            if t.status in (TransactionStatus.OPENED, TransactionStatus.CLOSED, TransactionStatus.CLOSING)]
    assert len(rows) == 1, rows
    return rows[0]


def _sells_on(txn_id, account):
    from ba2_common.core.trade_store import orders_where
    return [o for o in orders_where(account_id=account.id, transaction_id=txn_id)
            if o.side == OrderDirection.SELL and o.filled_qty]


def _bracket(tp):
    return [{"id": "tp", "action_type": "adjust_take_profit", "reference_value": "order_open_price", "action_value": tp},
            {"id": "sl", "action_type": "adjust_stop_loss", "reference_value": "order_open_price", "action_value": -50.0}]


def _member(iid, label, entry_actions=None, exit_rules=None):
    return {"instance_id": iid, "label": label, "symbols": ["SYN"], "pct": 50.0, "reserve": 0.0, "priority": 1,
            "factory": lambda i, ps: _BuyOnce(i, ps, "SYN"), "entry_actions": entry_actions,
            "exit_rules": exit_rules}


def _assert_b_untouched(account, a_id, b_id):
    a, b = _txn(a_id, "SYN"), _txn(b_id, "SYN")
    assert a.status == TransactionStatus.CLOSED
    assert b.status == TransactionStatus.OPENED
    b_qty = b.get_current_open_qty()
    assert b_qty > 0
    assert account._positions["SYN"].qty == pytest.approx(b_qty)     # the ledger holds exactly B's shares
    assert _sells_on(b.id, account) == []                             # nothing was sold out of B's transaction
    sold_a = sum(o.filled_qty for o in _sells_on(a.id, account))
    bought_a = a.get_current_open_qty() + sold_a
    assert sold_a == pytest.approx(bought_a)                          # A's exit sold exactly A's quantity


def test_a_bracket_take_profit_sells_only_its_own_transaction():
    members = [_member(301, "A", entry_actions=_bracket(3.0)),      # +3%: crossed on day 2
               _member(302, "B", entry_actions=_bracket(50.0))]     # +50%: never crossed
    engine, account, _ps, ctx = H.build(members, {"SYN": H.bar_rows(DAYS, RISING)}, start=START, end=END,
                                        account_id=301, shared_book=False, multi_block=False)
    try:
        engine.run()
        _assert_b_untouched(account, 301, 302)
    finally:
        ctx.__exit__(None, None, None)


def test_a_ruleset_close_sells_only_its_own_transaction():
    close_a = [{"id": "c", "action_type": "close", "conditions": {"type": "AND", "conditions": [
        {"id": "p", "field": "profit_loss_percent", "op": ">", "value": 2}]}}]
    members = [_member(311, "A", exit_rules=close_a), _member(312, "B")]
    engine, account, _ps, ctx = H.build(members, {"SYN": H.bar_rows(DAYS, RISING)}, start=START, end=END,
                                        account_id=311, shared_book=False, multi_block=False)
    try:
        engine.run()
        _assert_b_untouched(account, 311, 312)
    finally:
        ctx.__exit__(None, None, None)


class _RotateBypass(MarketExpertInterface):
    """FactorRanker-style bypass stub: 30% AAPL on days 0-1, then 30% MSFT (so AAPL is sold on day 2)."""
    bypasses_classic_rm = True

    def __init__(self, id, ps):
        super().__init__(id)

    @classmethod
    def description(cls):
        return "rotate bypass stub"

    def render_market_analysis(self, m):
        return ""

    def run_analysis(self, s, m):
        return None

    def analyze_as_of(self, as_of, context):
        sym = "AAPL" if as_of.date() <= DAYS[1] else "MSFT"
        return Recommendation(signal=OrderRecommendation.OVERWEIGHT, confidence=0.0, current_price=None,
                              details="stub", raw_outputs={"targets": {sym: 0.30}, "book": {"universe_size": 2}})


@pytest.mark.xfail(strict=True, reason="FactorRanker reads the account-wide ledger in a backtest; Task 4 fixes it")
def test_a_factorranker_rebalance_sell_never_sells_another_members_shares():
    flat = [100.0] * len(DAYS)
    members = [
        {"instance_id": 321, "label": "FR", "symbols": ["AAPL", "MSFT"], "pct": 50.0, "reserve": 0.0, "priority": 1,
         "factory": lambda i, ps: _RotateBypass(i, ps), "bypass": True,
         "settings": {"max_virtual_equity_per_instrument_percent": (50.0, "float")}},
        {"instance_id": 322, "label": "B", "symbols": ["AAPL"], "pct": 50.0, "reserve": 0.0, "priority": 1,
         "factory": lambda i, ps: _BuyOnce(i, ps, "AAPL")},
    ]
    engine, account, _ps, ctx = H.build(members, {"AAPL": H.bar_rows(DAYS, flat), "MSFT": H.bar_rows(DAYS, flat)},
                                        start=START, end=END, account_id=321, shared_book=False, multi_block=False)
    account.shared_by_experts = True      # Task 4 replaces this line with shared_book=True
    try:
        engine.run()
        b = _txn(322, "AAPL")
        assert b.status == TransactionStatus.OPENED
        assert account._positions["AAPL"].qty == pytest.approx(b.get_current_open_qty())
        assert _sells_on(b.id, account) == []
    finally:
        ctx.__exit__(None, None, None)
```

**Step 3: Run and inspect**

`C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/backtest/test_multi_expert_shared_symbol.py -x -q`
Expected: the two classic tests PASS (code reading: brackets and `close_transaction` work per transaction), and the
FactorRanker test XFAILs (the ledger read).

If either classic test FAILS: that is the design's "fix the engine before anything else". Debug it with
superpowers:systematic-debugging, add the fix as Task 3b in `backtest_account.py` (bracket/close path), and re-run
until both classic tests pass. Only then continue.

If the FactorRanker test unexpectedly PASSES (strict xfail reports XPASS): the ledger was not shared in this fixture.
Re-check that B's entry filled (`b.get_current_open_qty() > 0`) before concluding.

**Step 4: Commit.** Message: `test(multi-expert): shared-symbol isolation on one account (FactorRanker case xfail: ledger read)`

---

## Task 4: Fix — FactorRanker counts only its own shares on a shared book; `BacktestAccount.enable_shared_book`

**Files:**
- Modify: `packages/experts/ba2_experts/FactorRanker/portfolio.py:219` (in `get_holdings`)
- Modify: `testplatform/backend/app/services/backtest/backtest_account.py`: class attribute plus method near `:616`
  (after the class docstring)
- Modify: `testplatform/backend/tests/backtest/test_multi_expert_shared_symbol.py`: remove the xfail; use
  `shared_book=True`

**Step 1: Make the test strict.** Delete the `@pytest.mark.xfail` line and the `account.shared_by_experts = True`
line, and pass `shared_book=True` to `H.build` in the FactorRanker test. Run it:
`... -m pytest tests/backtest/test_multi_expert_shared_symbol.py -x -q`
Expected: FAIL with `AttributeError: 'BacktestAccount' object has no attribute 'enable_shared_book'`.

**Step 2: Account flag** (in `BacktestAccount`, class level, before `__init__`):

```python
    #: A SHARED book: several experts trade this ONE account (multi-expert backtest, design 2026-12-10). False on
    #: every single-expert run, and every reader below is gated on it, so that run's code path is exactly what it was.
    #: Class-level so engine doubles built with __new__ read False too.
    shared_by_experts: bool = False

    def enable_shared_book(self) -> None:
        """Mark this account as shared by more than one expert (set once, before the first bar)."""
        self.shared_by_experts = True
```

**Step 3: FactorRanker fix** (`portfolio.py`, replace the line `ledger = getattr(self.account, "_positions", None)`):

```python
        ledger = getattr(self.account, "_positions", None)
        if getattr(self.account, "shared_by_experts", False):
            # A SHARED BOOK (multi-expert backtest): the ledger nets EVERY expert's shares per symbol, so it cannot say
            # how many are THIS expert's -- reading it made a rebalance sell another expert's position. Sum this
            # expert's own transactions instead, which is exactly the live rule below. A single-expert account never
            # sets the flag, so its fast ledger path (and its results) are untouched.
            ledger = None
```
The `else` branch already sums `trans.open_qty` from `by_symbol`, which came from `opened_position_snapshot` (the net
filled quantity per transaction).

**Step 4: Run**

- `... -m pytest tests/backtest/test_multi_expert_shared_symbol.py -x -q`. Expected: 3 PASS.
- `... -m pytest tests/backtest/test_daily_engine_bypass.py -x -q`. Expected: PASS.
- `... -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q`. Expected: PASS (FactorRanker unchanged).

**Step 5: Commit.** Message: `fix(FactorRanker): on a shared backtest book count only this expert's shares (ledger nets all experts)`

---

## Task 4b: A bracket whose net contradicts its transaction's side is loud (review finding, DONE)

`BacktestAccount._apply_bracket_exits` picks the close side from the NET fill sign, so an over-sold LONG got a BUY_STOP
that silently bought the oversell back (it masked the Task 3 FactorRanker bug). It now compares the net sign with
`Transaction.side` (BUY = long, SELL = short). On a mismatch `_bracket_side_mismatch` raises `BracketSideMismatch`
(txn, expert, symbol, side, net) on a shared book; a single-expert run logs ERROR once per transaction and keeps the
old net-sign close, so goldens do not move. `net == 0` and a declared side of None are unchanged. Tests:
`tests/backtest/test_bracket_direction_guard.py` (6).

---

## Task 5: Seeding carries priority; extract `_build_one_expert` (pure refactor)

**Files:**
- Modify: `testplatform/backend/app/services/backtest/backtest_db.py:220-264`
- Modify: `testplatform/backend/app/services/backtest/daily_backtest_handler.py:1468-1689`
- Modify: `testplatform/backend/tests/backtest/_multi_expert_harness.py`: restore `priority=m["priority"]`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_seeding.py`

**Step 1: Failing test**

```python
# tests/backtest/test_multi_expert_seeding.py
def test_seed_expert_instance_stores_priority_and_share():
    from app.services.backtest.backtest_db import backtest_trading_db, seed_account_definition, seed_expert_instance
    from app.services.backtest.default_rulesets import seed_enter_long_ruleset
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import ExpertInstance
    with backtest_trading_db("seed-priority"):
        seed_account_definition(7, {})
        rid = seed_enter_long_ruleset(name="seed-priority")
        iid = seed_expert_instance(account_id=7, expert_class_name="X", enter_market_ruleset_id=rid,
                                   virtual_equity_pct=35.0, instance_id=4, priority=3)
        row = get_instance(ExpertInstance, iid)
        assert (row.priority, row.virtual_equity_pct, row.enabled) == (3, 35.0, True)
```
Run `... -m pytest tests/backtest/test_multi_expert_seeding.py -x -q`. Expected: FAIL with
`TypeError: unexpected keyword 'priority'`.

**Step 2: `seed_expert_instance`.** Add the keyword `priority: int = 1` to the signature, after `instance_id`. The
default is the column's own default (`models.py:32`), so every existing caller seeds exactly what it seeded before.
Pass `priority=int(priority)` into `ExpertInstance(...)` and add an Args line.

**Step 3: Extract the per-expert body of `_build_experts`.** Lift, verbatim:
- the closures `_is_trade_rules`/`_seed_enter`/`_seed_exit` (:1515-1584) to module level as
  `_seed_enter_for(config, nm)` and `_seed_exit_for(config, nm)`, which read
  `buy_tree/exit_rules/entry_rules/enable_short/entry_action` from `config` exactly as the closures did;
- the loop body (:1588-1687) to:

```python
def _build_one_expert(config: Dict[str, Any], spec: Any, idx: int, resolver: Any, account_id: int, *,
                      virtual_equity_pct: float, priority: int,
                      extra_overrides: Dict[str, Any]) -> Tuple[Any, int, Dict[str, Any], Optional[int]]:
    """ONE expert of ``config``: seed its row (share, priority), construct it, persist its settings, register it.
    ``config`` is the run config for a single-expert run and the MEMBER's own config view for a multi-expert run
    (its rules, schedule and run facts). ``extra_overrides`` are merged into the spec's settings BEFORE
    ``_expert_decision_settings`` (empty on every single-expert run)."""
```
Inside it, `overrides = {**(spec.get("settings", {}) or {}), **extra_overrides}` replaces the old `overrides = ...`.
Both `seed_expert_instance(...)` calls gain `virtual_equity_pct=virtual_equity_pct, priority=priority`.
`_build_experts` becomes:

```python
    out = []
    for idx, spec in enumerate(config["experts"], start=1):
        out.append(_build_one_expert(config, spec, idx, resolver, account_id,
                                     virtual_equity_pct=100.0, priority=1, extra_overrides={}))
    return out
```
These are the values seeded today: the 100 % default and the column default 1.

**Step 4: Run the refactor guards** (each must PASS, results unchanged):

```
... -m pytest tests/backtest/test_multi_expert_seeding.py -x -q
... -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q
... -m pytest tests/backtest/test_equity_golden_run.py -x -q
... -m pytest tests/backtest/test_option_golden_run.py -x -q
... -m pytest tests/backtest/test_entry_bracket_seeding.py -x -q
... -m pytest tests/backtest/test_traderule_ruleset_through_run_daily_backtest.py -x -q
... -m pytest tests/backtest/test_multi_expert_shared_symbol.py -x -q
```

**Step 5: Commit.** Message: `refactor(backtest): seed priority; extract _build_one_expert (results unchanged, goldens green)`

---

## Task 6: Spec parsing and validation

**Files:**
- Create: `testplatform/backend/app/services/backtest/multi_expert.py`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_spec.py`

**Step 1: Failing tests**

```python
# tests/backtest/test_multi_expert_spec.py
import pytest

RUN = {"execution_interval": "5min", "ohlcv_history_source": "alpaca", "estimates_source": "fmp",
       "account_settings": {"commission_per_trade": 0.0, "slippage_bps": 0.0, "fill_model": "next_bar_open"},
       "seed": 42}


def _spec(**over):
    base = {"start": "2025-01-02", "end": "2025-06-30", "initial_cash": 100000.0, "margin_factor": 1.0, "run": RUN,
            "members": [{"source": {"backtest": {"id": 11}}, "virtual_equity_pct": 60, "overalloc_min_res_pct": 0,
                         "priority": 2},
                        {"source": {"live": {"db": "C:/x/db.sqlite", "instance_id": 5}},
                         "virtual_equity_pct": 60, "overalloc_min_res_pct": 20, "priority": 1, "label": "wheel"}]}
    base.update(over)
    return base


def test_a_valid_spec_reports_its_total_and_oversubscription():
    from app.services.backtest.multi_expert import parse_spec
    spec = parse_spec(_spec())
    assert spec.total_share_pct == 120.0 and spec.oversubscribed is True
    assert [m.label for m in spec.members] == ["member-1", "wheel"]


@pytest.mark.parametrize("field,value", [("virtual_equity_pct", 101), ("virtual_equity_pct", -1),
                                         ("overalloc_min_res_pct", 100.5), ("priority", 0), ("priority", True)])
def test_a_share_reserve_or_priority_out_of_range_refuses(field, value):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["members"][0][field] = value
    with pytest.raises(MultiExpertRefused, match=field):
        parse_spec(raw)


def test_a_levered_account_refuses_with_the_unlevered_rule():
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    with pytest.raises(MultiExpertRefused, match="initial_cash"):
        parse_spec(_spec(margin_factor=2.0))


@pytest.mark.parametrize("missing", ["start", "end", "initial_cash", "margin_factor", "run", "members"])
def test_a_missing_key_refuses_by_name(missing):
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    del raw[missing]
    with pytest.raises(MultiExpertRefused, match=missing):
        parse_spec(raw)


def test_a_source_must_name_exactly_one_kind():
    from app.services.backtest.multi_expert import MultiExpertRefused, parse_spec
    raw = _spec()
    raw["members"][0]["source"] = {"backtest": {"id": 1}, "live": {"db": "x", "instance_id": 1}}
    with pytest.raises(MultiExpertRefused, match="source"):
        parse_spec(raw)
```
Run `... -m pytest tests/backtest/test_multi_expert_spec.py -x -q`. Expected: FAIL (`ModuleNotFoundError`).

**Step 2: Implement** (start of `multi_expert.py`):

```python
"""Multi-expert backtest: several experts on ONE BacktestAccount (design docs/plans/2026-12-10-multi-expert-backtest-design.md).

spec -> members (resolver) -> ONE run config with a ``multi_expert`` block -> run_daily_backtest -> report.
Every behaviour this adds to the engine/account is gated on MORE THAN ONE member; a one-member run is today's run."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


class MultiExpertRefused(ValueError):
    """The run cannot be replayed faithfully; raised before any bar runs. The message names the member and why."""


SPEC_KEYS = ("start", "end", "initial_cash", "margin_factor", "run", "members")
RUN_REQUIRED_KEYS = ("execution_interval", "ohlcv_history_source", "estimates_source", "account_settings", "seed")
#: Option data keys a run block MAY carry; when present they must equal every stored-row member's value.
RUN_OPTIONAL_KEYS = ("options_cache_db", "options_store", "options_parquet_root", "options_risk_free_rate",
                     "option_trade_records", "subtype", "stress_spread_bps", "intraday_basis_exclusions")


@dataclass(frozen=True)
class MemberSpec:
    index: int                       # 1-based spec position = the seeded instance id = the priority tie-break
    source: Dict[str, Any]           # {"backtest": {"id": N}} | {"live": {"db": PATH, "instance_id": N}}
    virtual_equity_pct: float
    overalloc_min_res_pct: float
    priority: int
    label: str


@dataclass(frozen=True)
class MultiExpertSpec:
    start: str
    end: str
    initial_cash: float
    margin_factor: float
    run: Dict[str, Any]
    members: Tuple[MemberSpec, ...]

    @property
    def total_share_pct(self) -> float:
        return float(sum(m.virtual_equity_pct for m in self.members))

    @property
    def oversubscribed(self) -> bool:
        return self.total_share_pct > 100.0


def _pct(raw: Any, what: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        raise MultiExpertRefused(f"{what} must be a number in [0, 100], got {raw!r}")
    if not 0.0 <= float(raw) <= 100.0:
        raise MultiExpertRefused(f"{what} must be in [0, 100], got {raw!r}")
    return float(raw)


def _priority(raw: Any, what: str) -> int:
    # The live rule (ExpertPriority.validate_expert_priority): a positive integer, never a bool.
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or float(raw) != int(raw) or int(raw) < 1:
        raise MultiExpertRefused(f"{what} must be a positive integer, got {raw!r}")
    return int(raw)


def parse_spec(raw: Dict[str, Any]) -> MultiExpertSpec:
    for key in SPEC_KEYS:
        if key not in raw:
            raise MultiExpertRefused(f"the spec has no {key!r}")
    run = raw["run"]
    for key in RUN_REQUIRED_KEYS:
        if key not in run:
            raise MultiExpertRefused(f"the spec's run block has no {key!r}")
    if float(raw["margin_factor"]) != 1.0:
        raise MultiExpertRefused(
            f"margin_factor={raw['margin_factor']!r}: the backtest account is UNLEVERED (operator decision 2026-09-08); "
            f"model a levered live account with initial_cash = its equity x the factor and margin_factor 1.0")
    initial_cash = float(raw["initial_cash"])
    if not (math.isfinite(initial_cash) and initial_cash > 0):
        raise MultiExpertRefused(f"initial_cash must be a positive number, got {raw['initial_cash']!r}")
    if not raw["members"]:
        raise MultiExpertRefused("the spec's members list is empty")
    members = []
    for i, m in enumerate(raw["members"], start=1):
        where = f"member {i}"
        src = m["source"] if "source" in m else None
        if not isinstance(src, dict) or len(src) != 1 or next(iter(src)) not in ("backtest", "live"):
            raise MultiExpertRefused(f"{where}: source must be exactly one of {{backtest: {{id}}}} or "
                                     f"{{live: {{db, instance_id}}}}, got {src!r}")
        for key in ("virtual_equity_pct", "overalloc_min_res_pct", "priority"):
            if key not in m:
                raise MultiExpertRefused(f"{where}: no {key!r}")
        members.append(MemberSpec(
            index=i, source=src,
            virtual_equity_pct=_pct(m["virtual_equity_pct"], f"{where} virtual_equity_pct"),
            overalloc_min_res_pct=_pct(m["overalloc_min_res_pct"], f"{where} overalloc_min_res_pct"),
            priority=_priority(m["priority"], f"{where} priority"),
            label=str(m["label"]) if "label" in m else f"member-{i}"))
    return MultiExpertSpec(start=str(raw["start"]), end=str(raw["end"]), initial_cash=initial_cash,
                           margin_factor=1.0, run=dict(run), members=tuple(members))
```
`ExpertPriority` is live code and is not imported by the test platform. `_priority` mirrors its rule, and the comment
names it.

**Step 3: Run.** `... -m pytest tests/backtest/test_multi_expert_spec.py -x -q`. Expected: all PASS.

**Step 4: Commit.** Message: `feat(multi-expert): run spec parsing and refusals (share/reserve/priority, unlevered rule)`

---

## Task 7: Member resolver — stored backtest row

**Files:**
- Modify: `testplatform/backend/app/services/backtest/multi_expert.py`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_resolver_row.py`

**Step 1: Failing tests.** Use an in-memory test DB: `SessionLocal` from `app.models.database` under the backend
conftest, and insert a standalone `Backtest` row the way `tests/backtest/fixtures/e2e_support.new_backtest_row` does.
Monkeypatch `multi_expert.rebuild_config_for_backtest` to return a canned config, so the test pins only the resolver's
own rules:

```python
# tests/backtest/test_multi_expert_resolver_row.py
import pytest

from tests.backtest.test_multi_expert_spec import RUN, _spec


def _cfg(**over):
    cfg = {"experts": [{"class": "FMPRating", "settings": {"x": 1}}], "enabled_instruments": ["AAPL", "MSFT"],
           "execution_interval": "5min", "ohlcv_history_source": "alpaca", "estimates_source": "fmp",
           "account_settings": {**RUN["account_settings"], "starting_cash": 50000.0, "equity_cap": 40000.0},
           "seed": 42, "warmup_days": 90, "start_date": "2025-01-02", "end_date": "2025-06-30"}
    cfg.update(over)
    return cfg


class _Row:
    def __init__(self, **kw):
        self.__dict__.update(dict(id=11, optimization_id=7, engine_type="daily_expert",
                                  start_date="2025-01-02", end_date="2025-06-30"), **kw)


def _resolve(monkeypatch, cfg, row=None):
    from app.services.backtest import multi_expert as M
    calls = {}

    def fake_rebuild(bt, db, window=None):
        calls["window"] = window
        return cfg
    monkeypatch.setattr(M, "rebuild_config_for_backtest", fake_rebuild)
    spec = M.parse_spec(_spec())
    member = M.resolve_backtest_member(spec, spec.members[0], row or _Row(), db=None)
    return member, calls


def test_an_optimization_row_is_rebuilt_on_the_spec_window_with_its_cap_dropped(monkeypatch):
    member, calls = _resolve(monkeypatch, _cfg())
    assert calls["window"] == ("2025-01-02", "2025-06-30")
    assert member.class_name == "FMPRating" and member.symbols == ("AAPL", "MSFT")
    assert "equity_cap" not in member.config["account_settings"]
    assert any("equity_cap" in n for n in member.notes)


def test_a_standalone_row_on_another_window_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="window"):
        _resolve(monkeypatch, _cfg(), _Row(optimization_id=None, start_date="2024-01-02"))


def test_a_multi_expert_row_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="one expert"):
        _resolve(monkeypatch, _cfg(experts=[{"class": "FMPRating"}, {"class": "FactorRanker"}]))


def test_an_unknown_class_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="NoSuchExpert"):
        _resolve(monkeypatch, _cfg(experts=[{"class": "NoSuchExpert"}]))


def test_a_ga_trial_config_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="_ga_trial"):
        _resolve(monkeypatch, _cfg(_ga_trial=True))
```
Run `... -m pytest tests/backtest/test_multi_expert_resolver_row.py -x -q`. Expected: FAIL
(`resolve_backtest_member` is missing).

**Step 2: Implement** (append to `multi_expert.py`):

```python
from app.services.backtest.rerun_handler import rebuild_config_for_backtest


@dataclass
class ResolvedMember:
    spec: MemberSpec
    class_name: str
    config: Dict[str, Any]                     # a COMPLETE single-expert run config on the spec window
    symbols: Tuple[str, ...]
    uses_options: bool
    live: Optional[Dict[str, Any]] = None      # LiveMemberRecord as a dict, live sources only
    notes: List[str] = field(default_factory=list)


def _single_expert_class(cfg: Dict[str, Any], where: str) -> str:
    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS
    experts = cfg["experts"]
    if len(experts) != 1:
        raise MultiExpertRefused(f"{where}: a member must be a row with exactly one expert, this one has "
                                 f"{len(experts)}")
    spec = experts[0]
    name = spec["class"] if isinstance(spec, dict) else spec
    if name not in _SUPPORTED_EXPERTS:
        raise MultiExpertRefused(f"{where}: expert class {name!r} is not backtestable "
                                 f"(supported: {sorted(_SUPPORTED_EXPERTS)})")
    return name


def resolve_backtest_member(spec: MultiExpertSpec, member: MemberSpec, bt: Any, *, db: Any) -> ResolvedMember:
    """Rebuild a stored row through the SAME reconstruction /rerun uses (stored row pins included)."""
    from app.services.backtest.daily_backtest_handler import strategy_uses_options
    where = f"{member.label} (backtest {bt.id})"
    if bt.optimization_id:
        cfg = rebuild_config_for_backtest(bt, db, window=(spec.start, spec.end))
    else:
        stored = (str(bt.start_date)[:10], str(bt.end_date)[:10])
        if stored != (spec.start, spec.end):
            raise MultiExpertRefused(f"{where}: a standalone row can only be re-run on its own window {stored}, "
                                     f"the spec asks {(spec.start, spec.end)}")
        cfg = rebuild_config_for_backtest(bt, db)
    if cfg.get("_ga_trial"):      # optional flag: absent on every stored-row rebuild
        raise MultiExpertRefused(f"{where}: the rebuilt config is a GA trial (_ga_trial); not a replayable row")
    name = _single_expert_class(cfg, where)
    notes = []
    acct = dict(cfg["account_settings"])
    if acct.pop("equity_cap", None) is not None:
        notes.append(f"{where}: its equity_cap was dropped (multi-expert runs have no cap; design 'Parity with live')")
    cfg["account_settings"] = acct
    return ResolvedMember(spec=member, class_name=name, config=cfg, symbols=tuple(cfg["enabled_instruments"]),
                          uses_options=bool(cfg.get("options_cache_db")) or strategy_uses_options(cfg), notes=notes)
```

**Step 3: Run.** `... -m pytest tests/backtest/test_multi_expert_resolver_row.py -x -q`. Expected: PASS.

**Step 4: Commit.** Message: `feat(multi-expert): resolve a stored backtest row via rebuild_config_for_backtest (pins kept, cap dropped)`

---

## Task 8: Member resolver — live instance, read-only

**Files:**
- Modify: `testplatform/backend/app/services/backtest/multi_expert.py`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_resolver_live.py`

**Step 1: Failing tests.** Build a tiny "live" trade DB file in `tmp_path` with `SQLModel.metadata.create_all` over a
file engine. Add an `AccountDefinition`, an `ExpertInstance` (`expert="FMPRating"`, `priority=4`,
`virtual_equity_pct=30`), a few `ExpertSetting` rows (one `enabled_instruments` JSON with AAPL and MSFT, one float,
one bool `"1"`), and an enter `Ruleset` with two linked `EventAction`s at `order_index` 1 and 0.

```python
# tests/backtest/test_multi_expert_resolver_live.py
import os
import stat

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel

from ba2_common.core.models import (AccountDefinition, EventAction, ExpertInstance, ExpertSetting, Ruleset,
                                    RulesetEventActionLink)
from ba2_common.core.types import AnalysisUseCase, ExpertEventRuleType


def _live_db(tmp_path, *, with_ruleset=True, cls="FMPRating", extra_settings=()):
    path = tmp_path / "live.sqlite"
    eng = create_engine(f"sqlite:///{path.as_posix()}")
    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        s.add(AccountDefinition(id=1, name="acct", provider="alpaca", description=None))
        rid = None
        if with_ruleset:
            rs = Ruleset(name="live-enter", subtype=AnalysisUseCase.ENTER_MARKET)
            s.add(rs)
            s.flush()
            rid = rs.id
            for order_index, name in ((1, "second"), (0, "first")):
                ea = EventAction(type=ExpertEventRuleType.TRADING_RECOMMENDATION_RULE,
                                 subtype=AnalysisUseCase.ENTER_MARKET, name=name,
                                 triggers={"b": {"event_type": "bullish"}}, actions={"a": {"action_type": "buy"}})
                s.add(ea)
                s.flush()
                s.add(RulesetEventActionLink(ruleset_id=rid, eventaction_id=ea.id, order_index=order_index))
        s.add(ExpertInstance(id=5, account_id=1, expert=cls, enabled=True, priority=4, virtual_equity_pct=30.0,
                             enter_market_ruleset_id=rid))
        s.add(ExpertSetting(instance_id=5, key="enabled_instruments", value_json={"AAPL": {}, "MSFT": {}},
                            value_str=None, value_float=None))
        s.add(ExpertSetting(instance_id=5, key="max_virtual_equity_per_instrument_percent", value_float=12.5,
                            value_str=None))
        for row in extra_settings:
            s.add(ExpertSetting(instance_id=5, **row))
        s.commit()
    eng.dispose()
    return str(path)


def test_a_live_instance_is_read_with_its_rows_and_ordered_rules(tmp_path):
    from app.services.backtest.multi_expert import read_live_instance
    db = _live_db(tmp_path)
    os.chmod(db, stat.S_IREAD)                      # the read must never need write access
    try:
        rec = read_live_instance(db, 5)
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    assert rec["class_name"] == "FMPRating" and rec["live_priority"] == 4
    assert [r["name"] for r in rec["enter_ruleset"]["rules"]] == ["first", "second"]
    assert {r["key"] for r in rec["setting_rows"]} == {"enabled_instruments",
                                                       "max_virtual_equity_per_instrument_percent"}


def test_a_missing_instance_or_ruleset_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    with pytest.raises(MultiExpertRefused, match="instance 6"):
        read_live_instance(_live_db(tmp_path), 6)
    with pytest.raises(MultiExpertRefused, match="enter"):
        read_live_instance(_live_db(tmp_path / "b", with_ruleset=False), 5)


def test_a_live_screener_factorranker_refuses(tmp_path):
    from app.services.backtest.multi_expert import MultiExpertRefused, read_live_instance
    db = _live_db(tmp_path, cls="FactorRanker",
                  extra_settings=[{"key": "universe_source", "value_str": "screener"}])
    with pytest.raises(MultiExpertRefused, match="screener"):
        read_live_instance(db, 5)
```
(Create `tmp_path / "b"` with `mkdir()` before the second DB. **VERIFY** that `FactorRanker`'s merged settings define
`universe_source` as `str`.)

Run `... -m pytest tests/backtest/test_multi_expert_resolver_live.py -x -q`. Expected: FAIL (`read_live_instance` is
missing).

**Step 2: Implement**

```python
def read_live_instance(db_path: str, instance_id: int) -> Dict[str, Any]:
    """One live ExpertInstance, its RAW setting rows and its rule bodies, read READ-ONLY from a trade DB file.

    Rows are copied verbatim (the backtest decodes them with the expert's own reader, as live does); rules travel
    as ``ruleset_export_body`` dicts (the shape RulesImporter consumes). Refuses anything that cannot be rebuilt."""
    import importlib
    from pathlib import Path
    from sqlalchemy import create_engine
    from sqlmodel import Session, select
    from ba2_common.core.interfaces.ExtendableSettingsInterface import decode_setting_rows
    from ba2_common.core.models import EventAction, ExpertInstance, ExpertSetting, Ruleset, RulesetEventActionLink
    from ba2_common.core.rules_export_import import ruleset_export_body
    from app.services.backtest.daily_backtest_handler import _SUPPORTED_EXPERTS

    src = Path(db_path).resolve()
    where = f"live instance {instance_id} ({src})"
    if not src.is_file():
        raise MultiExpertRefused(f"{where}: no such trade DB file")
    engine = create_engine(f"sqlite:///file:{src.as_posix()}?mode=ro&uri=true")
    try:
        with Session(engine) as s:
            inst = s.get(ExpertInstance, instance_id)
            if inst is None:
                raise MultiExpertRefused(f"{where}: no such instance in that DB")
            if inst.expert not in _SUPPORTED_EXPERTS:
                raise MultiExpertRefused(f"{where}: expert class {inst.expert!r} is not backtestable")
            cls = getattr(importlib.import_module(_SUPPORTED_EXPERTS[inst.expert]), inst.expert)
            rows = s.exec(select(ExpertSetting).where(ExpertSetting.instance_id == instance_id)).all()
            raw_rows = [{"key": r.key, "value_str": r.value_str, "value_json": r.value_json,
                         "value_float": r.value_float} for r in rows]
            try:
                decoded = decode_setting_rows(rows, cls.get_merged_settings_definitions())
            except Exception as e:  # noqa: BLE001 -- any decode failure is "unreadable settings": refuse loudly
                raise MultiExpertRefused(f"{where}: its settings cannot be read ({type(e).__name__}: {e})") from e

            def body(rid, slot):
                if rid is None:
                    return None
                rs = s.get(Ruleset, rid)
                if rs is None:
                    raise MultiExpertRefused(f"{where}: its {slot} ruleset {rid} is missing")
                links = s.exec(select(RulesetEventActionLink, EventAction)
                               .join(EventAction, RulesetEventActionLink.eventaction_id == EventAction.id)
                               .where(RulesetEventActionLink.ruleset_id == rid)
                               .order_by(RulesetEventActionLink.order_index)).all()
                return ruleset_export_body(rs, [(link.order_index, rule) for link, rule in links])

            bypass = bool(getattr(cls, "bypasses_classic_rm", False))
            enter = body(inst.enter_market_ruleset_id, "enter")
            if enter is None and not bypass:
                raise MultiExpertRefused(f"{where}: no enter ruleset; a classic expert cannot enter without one")
            record = {"instance_id": inst.id, "class_name": inst.expert, "alias": inst.alias,
                      "live_enabled": bool(inst.enabled), "live_priority": int(inst.priority),
                      "live_virtual_equity_pct": float(inst.virtual_equity_pct),
                      "setting_rows": raw_rows, "enter_ruleset": enter,
                      "open_positions_ruleset": body(inst.open_positions_ruleset_id, "open-positions")}
    finally:
        engine.dispose()
    if bypass and decoded["universe_source"] == "screener":
        raise MultiExpertRefused(f"{where}: a screener-universe FactorRanker cannot be rebuilt in v1 (its universe "
                                 f"comes from the live screener, not from a stored list)")
    record["decoded"] = decoded
    return record
```
`decoded["universe_source"]` is a decoded settings dict that holds every defined key (`decode_setting_rows`), so
indexing is safe for a class that defines it. For a class without the key, guard the check with `if bypass`. Only
FactorRanker is bypass today; **VERIFY** that it defines `universe_source`.

Then add `resolve_live_member(spec, member) -> ResolvedMember`:
- Call `read_live_instance`.
- Symbols: `tuple(sorted(enabled_instruments_config(decoded)))`, from `MarketExpertInterface.enabled_instruments_config`
  :140. Refuse if it is empty.
- Option detection: does any live action name an option? Use `is_option_action` from `ba2_common.core.types` over
  `rule["actions"][*]["action_type"]` of both bodies. If it does and `spec.run` has no `options_cache_db`, refuse
  ("an option member needs the run block's option data keys").
- Build the member's single-expert `config`:

```python
    cfg = {"start_date": spec.start, "end_date": spec.end, "enabled_instruments": list(symbols),
           "experts": [{"class": rec["class_name"], "settings": {}}],
           "warmup_days": derive_warmup_days([{"class": rec["class_name"]}]),
           "account_settings": dict(spec.run["account_settings"]), "seed": spec.run["seed"],
           "execution_interval": spec.run["execution_interval"],
           OHLCV_HISTORY_SOURCE_KEY: spec.run["ohlcv_history_source"],
           ESTIMATES_SOURCE_KEY: spec.run["estimates_source"],
           **{k: spec.run[k] for k in RUN_OPTIONAL_KEYS if k in spec.run}}
```
- Notes: "live member runs with TODAY's settings for the whole window". Add "the instance is DISABLED in its DB" when
  `live_enabled` is False, and "live priority/share differ from the spec" when they differ.

Add a test that `resolve_live_member` produces those symbols and that an option rule without option data refuses.

**Step 3: Run.** `... -m pytest tests/backtest/test_multi_expert_resolver_live.py -x -q`. Expected: PASS.

**Step 4: Commit.** Message: `feat(multi-expert): read a live instance read-only (raw settings, ordered rules); refusals`

---

## Task 8b: Live read from a snapshot; credentials dropped; golden-guard seam leak (review findings, DONE)

- **WAL-safe read.** A `mode=ro` open of a cleanly closed WAL DB CREATES `-wal`/`-shm` next to it (measured, SQLite
  3.49). `read_live_instance` now reads a temp copy (`_live_snapshot`, removed afterwards, refusal or not). When a
  `-wal` AND `-shm` exist (an app has the DB open) the copy is the online backup API from a `mode=ro` + `query_only`
  source in ONE step (one read transaction = one committed snapshot; creates nothing). Otherwise the main file (plus a
  leftover `-wal`/`-journal`) is copied raw and kept only if every sibling's size + mtime is unchanged across the copy
  (5 attempts, then refused). A raw copy of an OPEN WAL DB is never used: a checkpoint between the main-file and
  `-wal` copies gives a pair from two moments. `-shm` is never copied (rebuilt from the `-wal`).
- **Credentials.** Setting rows whose key matches `api_key|apikey|token|secret|password|passwd|credential`
  (case-insensitive) are dropped before decoding, with a note naming the keys (never values). No backtestable expert
  defines such a key (credentials are app settings).
- **Test pollution.** `wire_backtest_seams` wires once per process and binds `ba2_providers.get_provider` at wiring time;
  the golden guard wired first inside `hermetic_providers()`, leaving the fixture OHLCV provider in the process-wide
  resolver. The guard now wires the seams before any hermetic block (autouse fixture), as the other backtest tests do.
  Golden unchanged.

---

## Task 9: Run-config builder (key classes, data-source refusals, one-member passthrough)

**Files:**
- Modify: `testplatform/backend/app/services/backtest/multi_expert.py`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_config.py`

**Step 1: Failing tests**

```python
# tests/backtest/test_multi_expert_config.py
import re
from pathlib import Path

import pytest

from tests.backtest.test_multi_expert_resolver_row import _cfg
from tests.backtest.test_multi_expert_spec import _spec


def _members(*cfgs):
    from app.services.backtest.multi_expert import ResolvedMember, parse_spec
    spec = parse_spec(_spec())
    out = []
    for m, cfg in zip(spec.members, cfgs):
        cfg = dict(cfg)
        cfg["account_settings"] = {k: v for k, v in cfg["account_settings"].items() if k != "equity_cap"}
        out.append(ResolvedMember(spec=m, class_name=cfg["experts"][0]["class"], config=cfg,
                                  symbols=tuple(cfg["enabled_instruments"]), uses_options=False))
    return spec, out


def test_two_members_merge_into_one_run_with_member_blocks():
    from app.services.backtest.multi_expert import build_run_config
    a = _cfg(run_schedule_override={"days": {"monday": True}, "times": ["10:00"]}, entry_rules=[{"id": "a"}])
    b = _cfg(enabled_instruments=["NVDA"], warmup_days=300, experts=[{"class": "FactorRanker", "settings": {}}])
    spec, members = _members(a, b)
    cfg = build_run_config(spec, members, backtest_id=1)
    assert cfg["enabled_instruments"] == ["AAPL", "MSFT", "NVDA"] and cfg["warmup_days"] == 300
    assert "run_schedule_override" not in cfg and "entry_rules" not in cfg       # per-member keys left the run level
    blocks = cfg["multi_expert"]["members"]
    assert blocks[0]["member_config"]["run_schedule_override"]["times"] == ["10:00"]
    assert [e["class"] for e in cfg["experts"]] == ["FMPRating", "FactorRanker"]
    assert cfg["account_settings"]["starting_cash"] == 100000.0 and cfg["initial_capital"] == 100000.0


@pytest.mark.parametrize("key,value", [("execution_interval", "1d"), ("ohlcv_history_source", "fmp"),
                                       ("estimates_source", "alphavantage")])
def test_a_member_on_another_data_source_refuses(key, value):
    from app.services.backtest.multi_expert import MultiExpertRefused, build_run_config
    spec, members = _members(_cfg(), _cfg(**{key: value}))
    with pytest.raises(MultiExpertRefused, match=key):
        build_run_config(spec, members, backtest_id=1)


def test_one_member_passes_its_own_config_through():
    from app.services.backtest.multi_expert import build_run_config
    a = _cfg(run_schedule_override={"days": {"monday": True}})
    spec, members = _members(a)
    cfg = build_run_config(spec, members[:1], backtest_id=1)
    assert cfg["run_schedule_override"] == {"days": {"monday": True}}      # unchanged single-expert shape
    assert len(cfg["multi_expert"]["members"]) == 1


def test_every_run_config_key_the_engine_reads_is_classified():
    """Fail-loud guard: a NEW run-level key must be classified (agree / union / per-member / fixed / dropped) before
    a multi-expert run can carry it, or it would silently fall off the run level."""
    from app.services.backtest import multi_expert as M
    root = Path(M.__file__).parent
    keys = set()
    for name in ("daily_engine.py", "daily_backtest_handler.py", "results.py", "options_store.py",
                 "seam_wiring.py", "intraday_basis_preflight.py", "backtest_account.py"):
        keys |= set(re.findall(r'config(?:\.get\(|\[)"([A-Za-z_0-9]+)"', (root / name).read_text(encoding="utf-8")))
    assert not (keys - M.CLASSIFIED_RUN_KEYS), sorted(keys - M.CLASSIFIED_RUN_KEYS)
```
Run `... -m pytest tests/backtest/test_multi_expert_config.py -x -q`. Expected: FAIL (`build_run_config` is missing).

**Step 2: Implement**

```python
from ba2_common.core.estimates_source import ESTIMATES_SOURCE_KEY
from ba2_common.core.ohlcv_history import OHLCV_HISTORY_SOURCE_KEY, resolve_job_history_source

#: Set from the SPEC for every run (never taken from a member).
FIXED_KEYS = frozenset({"start_date", "end_date", "backtest_id", "seed", "initial_capital", "persist_trading_db",
                        "name", "multi_expert"})
#: Every member must equal the spec's run block (the design's data-source refusal).
MUST_MATCH_KEYS = ("execution_interval", OHLCV_HISTORY_SOURCE_KEY, ESTIMATES_SOURCE_KEY) + RUN_OPTIONAL_KEYS
#: Merged across members.
UNION_KEYS = frozenset({"enabled_instruments", "warmup_days", "market_condition_profiles",
                        "market_condition_manifests", "market_condition_profile", "market_condition_manifest",
                        "benchmark_regime_gates", "screener_universe_guard", "screener_static_universe"})
#: Belong to ONE member (its rules, schedule, screener, run facts); moved into its block on a >1-member run.
PER_MEMBER_KEYS = ("experts", "entry_rules", "exit_rules", "buy_tree", "entry_action", "enable_short",
                   "run_schedule_override", "manage_schedule_override", "screener_runtime", "option_style")
#: Scoring-only (fitness) keys a run never reads; dropped from a multi-expert run.
DROPPED_KEYS = frozenset({"robust_fitness", "fitness_win_rate_factor", "fitness_trade_scale_target",
                          "fitness_trade_scale_cap", "fitness_trade_scale", "profit_share_cap_pct",
                          "profit_cap_pct", "_ga_trial"})
CLASSIFIED_RUN_KEYS = (FIXED_KEYS | set(MUST_MATCH_KEYS) | UNION_KEYS | set(PER_MEMBER_KEYS) | DROPPED_KEYS
                       | {"account_settings", "commission_per_trade"})


def _resolved(key: str, cfg: Dict[str, Any]) -> Any:
    from ba2_common.core import estimates_source as es
    if key == OHLCV_HISTORY_SOURCE_KEY:
        return resolve_job_history_source(cfg)
    if key == ESTIMATES_SOURCE_KEY:
        return es.resolve_job_estimates_source(cfg)
    return cfg[key] if key in cfg else None        # absent == "this run has none" (option keys on an equity row)


def _check_member_matches_run(spec: MultiExpertSpec, m: ResolvedMember) -> None:
    run_view = {**spec.run, OHLCV_HISTORY_SOURCE_KEY: spec.run["ohlcv_history_source"],
                ESTIMATES_SOURCE_KEY: spec.run["estimates_source"]}
    for key in MUST_MATCH_KEYS:
        mine, run = _resolved(key, m.config), _resolved(key, run_view)
        if mine != run:
            raise MultiExpertRefused(f"{m.spec.label}: {key} is {mine!r}, the run's is {run!r}; members on "
                                     f"different data sources cannot share one account")
    acct = {k: v for k, v in m.config["account_settings"].items() if k != "starting_cash"}
    want = {k: v for k, v in spec.run["account_settings"].items() if k != "starting_cash"}
    if acct != want:
        diff = sorted(k for k in set(acct) | set(want) if acct.get(k) != want.get(k))
        raise MultiExpertRefused(f"{m.spec.label}: account settings differ from the run's on {diff}")


def build_run_config(spec: MultiExpertSpec, members: List[ResolvedMember], *, backtest_id: int) -> Dict[str, Any]:
    for m in members:
        _check_member_matches_run(spec, m)
    fixed = {"start_date": spec.start, "end_date": spec.end, "backtest_id": backtest_id, "seed": spec.run["seed"],
             "initial_capital": spec.initial_cash, "persist_trading_db": False,
             "account_settings": {**spec.run["account_settings"], "starting_cash": spec.initial_cash}}
    blocks = [_member_block(m) for m in members]
    if len(members) == 1:
        cfg = {k: v for k, v in members[0].config.items() if k not in DROPPED_KEYS}
        cfg.update(fixed)
        cfg["multi_expert"] = {"members": blocks}
        return cfg
    from app.services.backtest.seam_wiring import normalize_market_condition_keys
    cfg = {**fixed, **{k: _resolved(k, members[0].config) for k in MUST_MATCH_KEYS}}
    cfg["enabled_instruments"] = sorted({s for m in members for s in m.config["enabled_instruments"]})
    cfg["warmup_days"] = max(int(m.config["warmup_days"]) for m in members)
    cfg["experts"] = [m.config["experts"][0] for m in members]
    profiles, manifests = _union_market_conditions([normalize_market_condition_keys(m.config) for m in members])
    cfg.update(market_condition_profiles=profiles, market_condition_manifests=manifests)
    if any(m.config.get("benchmark_regime_gates") for m in members):    # optional launcher flag
        cfg["benchmark_regime_gates"] = True
    guards = {m.config["screener_universe_guard"] for m in members if "screener_universe_guard" in m.config}
    if guards:
        cfg["screener_universe_guard"] = "refuse" if "refuse" in guards else "warn"
    cfg["multi_expert"] = {"members": blocks}
    return cfg


def _member_block(m: ResolvedMember) -> Dict[str, Any]:
    return {"instance_id": m.spec.index, "label": m.spec.label, "class": m.class_name, "source": m.spec.source,
            "virtual_equity_pct": m.spec.virtual_equity_pct, "overalloc_min_res_pct": m.spec.overalloc_min_res_pct,
            "priority": m.spec.priority, "symbols": list(m.symbols), "uses_options": m.uses_options,
            "member_config": {k: m.config[k] for k in PER_MEMBER_KEYS if k in m.config},
            "live": m.live}
```
`_union_market_conditions(pins)` merges the profile lists, preserving order and removing duplicates. It refuses when
one profile carries two different manifests. **VERIFY** the plural shape returned by
`seam_wiring.market_condition_pins` (list vs dict for manifests) and write the union for that shape.

**Step 3: Run.** `... -m pytest tests/backtest/test_multi_expert_config.py -x -q`. Expected: PASS. If the
key-classification guard lists unknown keys, classify each one deliberately: read its reader and add it to one class.

**Step 4: Commit.** Message: `feat(multi-expert): merge members into one run config; data-source and account refusals; key guard`

---

## Task 10: Handler — seed the members, priority order, shared book; one-member parity

**Files:**
- Modify: `testplatform/backend/app/services/backtest/daily_backtest_handler.py`: `run_daily_backtest` :1215, new
  `_build_member_experts`/`_build_live_member_expert`/`member_order`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_handler.py`

**Step 1: Failing tests**

```python
# tests/backtest/test_multi_expert_handler.py
from tests.backtest._results_fingerprint import results_fingerprint


def test_member_order_is_descending_priority_then_spec_position():
    from app.services.backtest.daily_backtest_handler import member_order
    blocks = [{"instance_id": 1, "priority": 1}, {"instance_id": 2, "priority": 3},
              {"instance_id": 3, "priority": 3}, {"instance_id": 4, "priority": 2}]
    assert member_order(blocks) == [2, 3, 4, 1]


def _ed_config():
    from app.services.backtest import daily_backtest_handler as H
    from tests.backtest.fixtures.e2e_support import earnings_drift_payload, new_backtest_row
    return H._build_config(earnings_drift_payload(new_backtest_row("me-parity"), seed=42))


def _one_member_spec(cfg, pct):
    from app.services.backtest.multi_expert import ResolvedMember, build_run_config, parse_spec
    from ba2_common.core.ohlcv_history import resolve_job_history_source
    from ba2_common.core import estimates_source as es
    run = {"execution_interval": cfg["execution_interval"] if "execution_interval" in cfg else "1d",
           "ohlcv_history_source": resolve_job_history_source(cfg),
           "estimates_source": es.resolve_job_estimates_source(cfg),
           "account_settings": dict(cfg["account_settings"]), "seed": cfg["seed"]}
    spec = parse_spec({"start": str(cfg["start_date"])[:10], "end": str(cfg["end_date"])[:10],
                       "initial_cash": cfg["account_settings"]["starting_cash"], "margin_factor": 1.0, "run": run,
                       "members": [{"source": {"backtest": {"id": 1}}, "virtual_equity_pct": pct,
                                    "overalloc_min_res_pct": 0, "priority": 1}]})
    member = ResolvedMember(spec=spec.members[0], class_name=cfg["experts"][0]["class"], config=cfg,
                            symbols=tuple(cfg["enabled_instruments"]), uses_options=False)
    return build_run_config(spec, [member], backtest_id=cfg["backtest_id"])


def test_a_one_member_multi_run_equals_the_plain_single_expert_run():
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    from tests.backtest.fixtures.e2e_support import hermetic_providers
    cfg = _ed_config()
    with hermetic_providers():
        plain = run_daily_backtest(dict(cfg))
        multi = run_daily_backtest(_one_member_spec(cfg, 100.0))
    assert results_fingerprint(multi) == results_fingerprint(plain)


def test_two_real_members_are_seeded_with_their_share_reserve_and_priority(monkeypatch):
    """ED (priority 1, 40 %) + InsiderCluster (priority 2, 70 %, reserve 20) through the REAL handler."""
    # Build both member configs from e2e payloads (_build_config), ResolvedMember them as above with a
    # 2-member spec, run under hermetic_providers(), and spy on the engine constructor
    # (monkeypatch DailyBacktestEngine.__init__) to capture the `experts` list and the account:
    #   * order of instance ids == [2, 1] (priority 2 first);
    #   * ExpertInstance rows: (virtual_equity_pct, priority) == (40, 1) and (70, 2);
    #   * expert 2's settings["overalloc_min_res_pct"] == 20.0;
    #   * account.shared_by_experts is True.
```
Write the last test fully, following the pattern of the parity test. **VERIFY** whether
`_build_config(payload)` sets `execution_interval` (it may leave it absent, meaning 1d); the helper above covers
both.

Run `... -m pytest tests/backtest/test_multi_expert_handler.py -x -q`. Expected: FAIL (`member_order` is missing).

**Step 2: Implement** (handler):

```python
def member_order(blocks: List[Dict[str, Any]]) -> List[int]:
    """Instance ids in the order members run on each bar: descending priority (live ExpertPriority), ties by spec
    position = instance id. Live has NO tie-break (equal priorities process concurrently); spec order is the
    deterministic stand-in and the report says so."""
    return [b["instance_id"] for b in sorted(blocks, key=lambda b: (-int(b["priority"]), int(b["instance_id"])))]


def _build_member_experts(config: Dict[str, Any], resolver: Any, account_id: int):
    """The multi-expert counterpart of _build_experts: one seeded instance per member (share, reserve, priority,
    enabled), in member_order. A one-member run seeds exactly what _build_experts would, plus the member's share."""
    from ba2_common.core.interfaces.MarketExpertInterface import OVERALLOC_MIN_RES_PCT
    blocks = config["multi_expert"]["members"]
    multi = len(blocks) > 1
    built = {}
    for b in blocks:
        if b["live"] is not None:
            t = _build_live_member_expert(b, resolver, account_id)
        else:
            member_cfg = {**config, **b["member_config"]} if multi else config
            extra = {}
            if multi:
                # The run level carries no schedule on a >1-member run: each member's own goes into its settings,
                # where the engine's _entry_schedule/_manage_schedule read it (the same keys a deploy writes).
                if member_cfg.get("run_schedule_override"):
                    extra["execution_schedule_enter_market"] = member_cfg["run_schedule_override"]
                if member_cfg.get("manage_schedule_override"):
                    extra["execution_schedule_open_positions"] = member_cfg["manage_schedule_override"]
            t = _build_one_expert(member_cfg, member_cfg["experts"][0], b["instance_id"], resolver, account_id,
                                  virtual_equity_pct=b["virtual_equity_pct"], priority=b["priority"],
                                  extra_overrides=extra)
        t[0].save_settings({OVERALLOC_MIN_RES_PCT: (float(b["overalloc_min_res_pct"]), "float")})
        built[b["instance_id"]] = t
    return [built[iid] for iid in member_order(blocks)]


def _build_live_member_expert(block, resolver, account_id):
    """A LIVE member: its rules imported as-is, its setting rows copied verbatim, its settings resolved by its own
    reader exactly as live resolves them (resolve_all_settings). No backtest-forced settings: live values stand."""
    import importlib
    from app.services.backtest.backtest_db import seed_expert_instance
    from app.services.backtest.default_rulesets import seed_enter_long_ruleset
    from ba2_common.core.db import add_instance
    from ba2_common.core.models import ExpertSetting
    from ba2_common.core.rules_export_import import RulesImporter
    live = block["live"]
    name = live["class_name"]
    cls = getattr(importlib.import_module(_SUPPORTED_EXPERTS[name]), name)
    bypass = bool(getattr(cls, "bypasses_classic_rm", False))
    enter_id = (RulesImporter.import_ruleset({"ruleset": live["enter_ruleset"]})[0] if live["enter_ruleset"]
                else seed_enter_long_ruleset(name=f"live-{block['instance_id']}-bypass-fk"))
    open_id = (RulesImporter.import_ruleset({"ruleset": live["open_positions_ruleset"]})[0]
               if live["open_positions_ruleset"] else None)
    iid = seed_expert_instance(account_id=account_id, expert_class_name=name, enter_market_ruleset_id=enter_id,
                               open_positions_ruleset_id=open_id, virtual_equity_pct=block["virtual_equity_pct"],
                               instance_id=block["instance_id"], priority=block["priority"])
    for row in live["setting_rows"]:
        add_instance(ExpertSetting(instance_id=iid, **row))
    expert = cls(iid)
    settings = expert.resolve_all_settings()
    if not bypass:
        assert_backtestable_risk_mode(name, settings)
    resolver.register_expert(iid, expert)
    return (expert, iid, settings, None if bypass else enter_id)
```
In `run_daily_backtest` at :1215:

```python
        if "multi_expert" in config:   # optional block: present only on a multi-expert run (any member count)
            experts = _build_member_experts(config, resolver, account_id)
            if len(config["multi_expert"]["members"]) > 1:
                account.enable_shared_book()
        else:
            experts = _build_experts(config, resolver, account_id)
```
The block deliberately does not check that `config` lacks `run_schedule_override` on a >1-member run: the builder
removed it, and the Task 9 tests pin that.

**Step 3: Run**

```
... -m pytest tests/backtest/test_multi_expert_handler.py -x -q
... -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q
```
Expected: PASS. The parity test passes because a one-member run is the plain path plus one reserve row (0.0, which
excludes itself) and the same share (100) and ids.

**Step 4: Commit.** Message: `feat(multi-expert): seed members (share/reserve/priority, live rules + rows) in priority order; 1-member parity`

---

## Task 11: Engine — per-member universe and screener gate (more than one member only)

**Files:**
- Modify: `testplatform/backend/app/services/backtest/daily_engine.py`: imports, a new `_MemberRuntime` near :531,
  `__init__` after :690, the loop at :1022-1028, a new `_member_entry_universe` after `_bar_universes` :1198
- Create: `testplatform/backend/tests/backtest/test_multi_expert_engine_universe.py`

**Step 1: Failing test.** Use the Task 3 harness (now with `priority`, `multi_block=True`). Use two classic `_BuyOnce`
style stubs that record every `_gather_symbol` they are asked about: member A has symbols `["SYN"]`, member B has
`["ALT"]`, and the run universe is the union. Assert that A was only asked about SYN and B only about ALT. Add a second
case with `multi_block=False` (one block absent): both are asked about both symbols. That pins today's single-config
behaviour for an engine without members.

Run `... -m pytest tests/backtest/test_multi_expert_engine_universe.py -x -q`. Expected: FAIL (both are asked about
both).

**Step 2: Implement**

```python
from dataclasses import dataclass, field


@dataclass
class _MemberRuntime:
    """One member of a >1-member multi-expert run (design 2026-12-10): its own symbols and screener gate."""
    instance_id: int
    label: str
    symbols: frozenset
    screener_runtime: Optional[Dict[str, Any]]
    screen_gate: Any = None
    wheel_gate: Any = None
    screened_cache: Dict[str, List[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, block: Dict[str, Any], price_source: Any, config: Dict[str, Any]) -> "_MemberRuntime":
        rt = block["member_config"].get("screener_runtime")     # optional, exactly as config.get at :591
        gate = wheel = None
        if rt and rt.get("criteria_version"):
            from app.services.backtest.screener_gate import PanelGate
            gate = PanelGate(rt, price_source, intraday=price_source.is_intraday,
                             history_source=resolve_job_history_source(config))
        if rt and rt.get("wheel_panel"):
            from app.services.backtest.screener_gate import WheelGate
            wheel = WheelGate(rt, intraday=price_source.is_intraday,
                              history_source=resolve_job_history_source(config))
        if rt and rt.get("store"):
            from ba2_providers.screener import metric_store as _ms
            _ms.require_store_history_source(rt["store"], resolve_job_history_source(config))
        return cls(block["instance_id"], block["label"], frozenset(block["symbols"]), rt, gate, wheel)
```
`__init__` (after `self._eg = EntryGateRecord()`):

```python
        # MULTI-EXPERT (design 2026-12-10): None on every run with fewer than two members -- that run takes exactly the
        # code path it always took; every use below is one ``is None`` test, never inside a per-symbol loop.
        self._members: Optional[Dict[int, _MemberRuntime]] = None
        self.conflicts: List[Dict[str, Any]] = []
        self.capital_samples: Dict[int, List[float]] = {}
        self._lock_seen: Dict[int, datetime] = {}
        self._current_clamp: Optional[Dict[str, Any]] = None
        _multi = config.get("multi_expert")      # optional block (absent = single-expert run)
        if _multi is not None and len(_multi["members"]) > 1:
            self._members = {b["instance_id"]: _MemberRuntime.build(b, price_source, config)
                             for b in _multi["members"]}
            self.capital_samples = {iid: [] for iid in self._members}
```
Loop (:1022-1028):

```python
                elif entry_ok:
                    member_universe = (entry_universe if self._members is None
                                       else self._member_entry_universe(expert_id, universe, as_of_dt))
                    self._run_expert_bar(expert, expert_id, settings, ruleset_id, member_universe, as_of_dt)
```

```python
    def _member_entry_universe(self, expert_id: int, universe: List[str], as_of_dt: datetime) -> List[str]:
        """A >1-member run: the bar's decidable universe cut to THIS member's symbols, then its own screener gate."""
        m = self._members[expert_id]
        mine = [s for s in universe if s in m.symbols]
        allowed = _screened_symbols_for_bar(m.screener_runtime, as_of_dt, m.screened_cache,
                                            intraday=self.price.is_intraday, gate=m.screen_gate, wheel=m.wheel_gate)
        if allowed is None:
            return mine
        if self._su_mode:
            self._note_screener_selection(allowed, as_of_dt)
        allowed_set = set(allowed)
        return [s for s in mine if s in allowed_set]
```
Basket experts analyse their own universe. Bypass experts resolve theirs from their `enabled_instruments` setting,
which comes from their own member config through `_build_one_expert`.

**Step 3: Run**

```
... -m pytest tests/backtest/test_multi_expert_engine_universe.py -x -q
... -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q
... -m pytest tests/backtest/test_equity_golden_run.py -x -q
... -m pytest tests/backtest/test_screener_genes.py -x -q
```
Expected: PASS.

**Step 4: Commit.** Message: `feat(multi-expert): per-member universe and screener gate in the engine (>1 member only)`

---

## Task 11 review fix (DONE)

- On a >1-member run each member's screener gate and guard is evaluated (and counted) on every bar the member runs a
  pass, ENTRY or MANAGE, and for every expert type (classic, bypass, basket): exactly the bars and experts on which a
  single-expert run evaluates its run-level gate in `_bar_universes`. Only a classic member's entry pass reads the
  result.
- A >1-member config that still carries a run-level `screener_runtime`, `screener_universe_guard` or
  `screener_static_universe` is refused by the engine (they are per member there and would be silently ignored).
- `results["screener_gate"]` is per member on a >1-member run (`{"members": {id: {"label", ...}}}`),
  through `daily_backtest_handler.screener_gate_results` (the single-expert shape is unchanged).
- A stored FactorRanker member seeds its OWN symbols as `enabled_instruments` (its static universe), not the run's union.

---

## Task 11b: Live screener members and live gated members (owner decision 2026-12-11, DONE)

A whole live account can now be replayed: v1 refused both of these.

**Live screener members.** `read_live_instance` records `universe_method` (`static` | `screener`): a classic expert with
`instrument_selection_method = screener`, or a FactorRanker whose own `_resolve_universe_source` says `screener`.
Still refused, with the reason: `dynamic` (an LLM picks the symbols at each run; no record, no point-in-time
reproduction) and `expert` (Senate Copy/Weight surface their own names from their feed; the backtest trades a
PRELOADED universe and has no rule for the superset live could reach).

`resolve_live_member` -> `_resolve_live_screener` builds the member exactly as a stored screener row is built, with
no second mapping:
1. The live screen, read the way live reads it. Classic: `StockScreener(expert.settings)` (what
   `JobManager._execute_screener_analysis` constructs), its resolved `_settings` mapped onto the metric-store
   vocabulary by `metric_store.normalize_screener_settings` (the inverse of the deploy's
   `deploy_parity.live_settings_from_universe` prefixing). FactorRanker: its own `_metric_store_settings` translator.
2. `screener_launch.build_screener_launch` with those as the BASE settings and no genes (classic: the live-simulation
   daily panel, `live-daily-v2`; FactorRanker: its weekly store gate), i.e. base completeness, panel coverage of the
   window + 260-day warm-up, the static universe, the hermetic OHLCV cache check.
3. `_build_hoisted_state` + `_build_daily_trial_config` (the re-run path's assembly) give the member its
   `screener_runtime`, its candidate-bounded `enabled_instruments`, `screener_universe_guard` ("refuse") and
   `screener_static_universe`. Only those keys are taken (`_SCREENER_TRIAL_KEYS`); the live rules, rows and run
   facts are unchanged.
4. FactorRanker: its `screener_store` row is pointed at the run's store (a backtest FactorRanker screens off that
   setting; live never reads it, it screens through StockScreener) and the notes say so.

Data: the spec's run block may name `screener_store` and `screener_panel` (`RUN_SCREENER_KEYS`, resolver-only, never
copied into a member config). Absent: `SCREENER_STORE_DIR` and this machine's newest complete panel (the launcher's
rule); the member's notes name the panel fingerprint. Coverage is checked up front and refused naming the member:
the panel (`panel_problems`, with the `ba2-test prewarm --screener-panel` command), the OHLCV cache (the uncached
symbols), and for FactorRanker the weekly store (`_require_store_covers`: a scan on/before the start and a fresh
one at the end, naming the store, its history source and its scan range).

Keys that do NOT round-trip between the deploy (BT -> live) and this reverse mapping (none changes what live does):

| Key | Forward (deploy) | Reverse (replay) |
|---|---|---|
| `screener_provider` | not written (FMP default) | not `fmp` refuses (the simulation is of the FMP screener) |
| `universe_restriction` / `screener_symbol_universe` | never exported (deploy clears the live list) | a live list becomes the restriction (live reads it) |
| `dollar_volume_min` | carried as `screener_dollar_volume_min` | live StockScreener never reads it: not applied (noted when > 0); FactorRanker's store gate does apply it in the backtest (noted) |
| `screener_cadence_days` | exported in the universe block, no live setting | unused: neither the panel gate nor FactorRanker's store read reads it (the request states the launcher's 7) |
| store / panel / criteria version / `excluded_instruments` | backtest data only | from the spec run block or this machine |
| StockScreener `universe_mode` | n/a | read only on its historical path, never live |

Known approximations, unchanged from stored rows: a live FactorRanker screens through the live StockScreener, its
backtest through the weekly store; live drops broker-unsupported symbols after the screen (`filter_supported_symbols`),
the backtest does not.

**Live members gated on a market-condition profile.** `_union_market_conditions` no longer refuses a profile only
live members name: it returns it, and `_pin_live_profiles` pins the NEWEST manifest of this machine's store
(`MarketConditionStore.list_manifests`) that the run's seam will accept: same source profile as the run's history,
calculator accepted, every symbol of the RUN's universe covered (the seam checks the union) and the spec window
served (`missing_coverage` / `window_coverage_problems`). Each live member's notes name the digest. A profile another
member pins is still inherited (with a note). None covering refuses, listing why each local manifest was rejected
and the exact `tools/warm_market_conditions.py plan / build / prepare-host` commands (nothing is built in the run).
A stored row naming a profile it does not pin is still refused, also when a live member's resolved snapshot exists.
A one-member live run states the resolved pins in its config.

Tests: `tests/backtest/test_multi_expert_live_screener.py` (per-bar parity with a stored row through `PanelGate`, the
member block and engine runtime, panel / provider / store-coverage refusals, the restriction, a FactorRanker member
screening its own universe off the run's store, a pinned and a refused gated live member), plus the updated refusal
tests in `test_multi_expert_resolver_live.py` and `test_multi_expert_config.py`.

## Task 11c: Review fixes for Task 11b (DONE)

- **Notes in the results.** `run_daily_backtest` sets `results["multi_expert"] = multi_expert.member_results(config)`
  on any run carrying the block: one row per member (`instance_id`, `label`, `class`, `source`, `notes`), so the
  pinned manifest digest and the screener panel (relative path + fingerprint) are in what the run returns. The
  per-member `results["screener_gate"]` record also names the `panel` (the run-level single-expert record is
  unchanged). Task 14's `member_attribution` EXTENDS these rows; it never replaces the notes.
- **Broker filter.** Live drops the screen's symbols the broker cannot trade (`JobManager` ->
  `account.filter_supported_symbols` -> the broker's `symbols_exist`, Alpaca `get_asset(...).tradable` TODAY). The
  backtest has no point-in-time tradability list (`BacktestAccount.symbols_exist` = has bars), so nothing is
  reproduced: a classic live screener member's notes say so (`BROKER_FILTER_NOTE`). Live FactorRanker never calls
  the filter, so its notes do not carry it.
- **Public StockScreener accessors** (`ba2_providers`): `resolved_settings` (a copy) and `symbol_universe`, read by
  `_live_classic_screen` instead of `_settings` / `_symbol_universe`. Read-only; no selection changes.
- **Key guard.** `LIVE_SCREEN_UNMAPPED` lists the `StockScreener._DEFAULTS` keys the mapping does not carry, with the
  reason (`screener_provider`, `universe_mode`). `_live_classic_screen` refuses a resolved key that is neither mapped
  nor listed; `test_every_stockscreener_default_key_is_mapped_or_known_unmapped` fails on a new `_DEFAULTS` key.
- **FactorRanker cadence.** Its notes state that live screens through StockScreener at its own live cadence while the
  replay reads the newest weekly metric-store scan visible at each decision.

---

## Task 12: Shared wash-trade retry (one function, live and backtest)

**Files:**
- Modify: `packages/common/ba2_common/core/washtrade.py`: append `WASHTRADE_LOCK_MAX_AGE_HOURS`,
  `WASHTRADE_LOCK_WARN_AGE_HOURS`, `RETRY_*`, `washtrade_expiry_reason`, `is_closing_order`, `retry_locked_order`
- Modify: `packages/common/ba2_common/core/interfaces/AccountInterface.py:619-647` (`_find_opposing_working_order`
  reads through `trade_store`)
- Modify: `ba2_trade_platform/core/TradeManager.py:104-107, 1521-1698` (delegate; keep method names)

**Step 1: The guards are the existing live tests.** Run them first to record green on the base:

```
(cwd worktree root)
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/test_washtrade_lock.py -x -q
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/test_reductions_survive_the_ceiling.py -x -q
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/test_live_entry_stop_reconciliation.py -x -q
C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m pytest tests/test_funded_entry_loop.py -x -q
```
Expected: PASS. Then add a failing package test, `packages/common/tests/test_washtrade_retry.py`. It uses a fake
account whose `_find_opposing_working_order` returns a blocker or None, plus a fake order. It asserts:
- blocked and young: `RETRY_STILL_LOCKED`;
- blocked at 24 h: `expire` is called with `(order, blocker, 24.0)` and the result is `RETRY_EXPIRED`;
- clear: the status is PENDING and `submit_order` is called with `sl_price=entry_submit_stop(...)` for a MARKET entry,
  and with `is_closing_order=True` for an opposite-side transaction order.

Run `... -m pytest packages/common/tests/test_washtrade_retry.py -x -q`. Expected: FAIL (`ImportError`).

**Step 2: Implement** (`washtrade.py`, appended):

```python
#: Past this a lock is given up (cancelled, its transaction failed): a market entry a day stale must not fill.
WASHTRADE_LOCK_MAX_AGE_HOURS = 24.0
#: Below the max age but past this, a still-blocked order logs at WARNING (the 2026-08-05 9-day silent deadlock).
WASHTRADE_LOCK_WARN_AGE_HOURS = 1.0
RETRY_STILL_LOCKED, RETRY_RESUBMITTED, RETRY_EXPIRED = "still_locked", "resubmitted", "expired"


def washtrade_expiry_reason(blocker, age_hours: float) -> str:
    return (f"locked {age_hours:.1f}h (limit {WASHTRADE_LOCK_MAX_AGE_HOURS}h) behind opposite-side order "
            f"{blocker.id} ({blocker.order_type.value}, still working); the entry signal is stale and this blocker "
            f"may never clear")


def is_closing_order(order) -> bool:
    """Does this order REDUCE a position? (Moved verbatim from TradeManager._is_closing_order; see its history.)"""
    # ... body of TradeManager._is_closing_order :1649-1667, verbatim, with get_instance/Transaction/OrderType
    #     imported lazily and `logger` from ba2_common.logger ...


def retry_locked_order(account, order, *, age_hours, expire, log) -> str:
    """ONE wash-trade-locked order: re-submit it when the symbol is clear, expire it past the max age, else leave it.

    THE shared body of the live TradeManager._check_all_washtrade_locked_orders loop and the backtest's per-bar
    retry (DailyBacktestEngine._retry_washtrade_locks): one rule, two callers. ``age_hours`` is wall-clock live and
    simulated-clock in a backtest (None = unknown, never expired). ``expire(order, blocker, age_hours)`` is the
    caller's give-up (live: TradeManager._expire_washtrade_locked_order)."""
    from ba2_common.core.db import update_instance
    from ba2_common.core.trade_cycle import entry_submit_stop
    from ba2_common.core.types import OrderStatus, OrderType

    blocker = account._find_opposing_working_order(order.symbol, order.side,
                                                   exclude_order_id=getattr(order, "depends_on_order", None))
    if blocker is not None:
        if age_hours is not None and age_hours >= WASHTRADE_LOCK_MAX_AGE_HOURS:
            expire(order, blocker, age_hours)
            return RETRY_EXPIRED
        msg = (f"Order {order.id} ({order.symbol} {order.side.value}) still locked"
               + (f" after {age_hours:.1f}h" if age_hours is not None else "")
               + f": opposite-side order {blocker.id} ({blocker.order_type.value}) working at broker")
        (log.warning if age_hours is not None and age_hours >= WASHTRADE_LOCK_WARN_AGE_HOURS else log.debug)(msg)
        return RETRY_STILL_LOCKED
    is_closing = is_closing_order(order)
    log.info(f"Symbol {order.symbol} clear -- re-submitting WASHTRADE_LOCKED order {order.id} "
             f"(is_closing_order={is_closing})")
    order.status = OrderStatus.PENDING
    update_instance(order)
    sl_price = None
    if order.order_type == OrderType.MARKET and not is_closing and not order.depends_on_order:
        sl_price = entry_submit_stop(order, order.stop_price or None)
    account.submit_order(order, sl_price=sl_price, is_closing_order=is_closing)
    return RETRY_RESUBMITTED
```
Keep the existing live log texts word for word, because tests may assert on them. Diff against :1579-1612 while
porting.

`AccountInterface._find_opposing_working_order` keeps its signature and docstring. The body becomes:

```python
        from ba2_common.core.trade_store import orders_where
        # Through the trade store, not a raw session: the SAME function then answers in the backtest's in-memory
        # book (a raw select there sees an empty table) and live (the store's flag-off path is this query).
        for o in orders_where(account_id=self.id, statuses=WORKING_ORDER_STATUSES):
            if (o.symbol == symbol and o.side != side and o.order_type in self._WASHTRADE_BLOCKING_ORDER_TYPES
                    and (exclude_order_id is None or o.id != exclude_order_id)):
                return o
        return None
```
**VERIFY** that `orders_where` keeps the first-match order (the old query returned `.first()` without `order_by`; any
blocker suffices for every caller).

`TradeManager`:
- import `WASHTRADE_LOCK_MAX_AGE_HOURS as _WASHTRADE_LOCK_MAX_AGE_HOURS` (and the WARN one) from `washtrade`, in
  place of the two literals;
- `_is_closing_order` becomes `return is_closing_order(order)`; keep the staticmethod and its docstring pointer;
- `_expire_washtrade_locked_order` becomes `self._fail_unsent_entry(order, washtrade_expiry_reason(blocker, age_hours))`;
- in `_check_all_washtrade_locked_orders`, the per-order body after the account lookup becomes
  `retry_locked_order(account, order, age_hours=self._washtrade_lock_age_hours(order), expire=self._expire_washtrade_locked_order, log=self.logger)`,
  still inside the existing per-order `try/except`.

**Step 3: Run** the four live tests above, the new package test, and
`... -m pytest packages/common/tests -x -q -k washtrade`. Expected: all PASS.

**Step 4: Commit.** Message: `refactor(washtrade): one retry function for live and backtest; blocker lookup through trade_store (live unchanged)`

State the production effect in the PR: none intended. The live wash-trade tests are the proof.

---

## Task 13: Wash-trade gate and buying power on the shared book (backtest)

**Files:**
- Modify: `testplatform/backend/app/services/backtest/backtest_account.py`:
  - `_is_washtrade_lock_candidate` :3275;
  - `refresh_orders` :3353;
  - `get_account_info` :3051;
  - `_submit_order_impl` :7546;
  - a new `_working_buy_notional`.
- Modify: `testplatform/backend/app/services/backtest/daily_engine.py`: `_fills_and_settlements` after :2171; new
  `_retry_washtrade_locks`, `_expire_lock`, `_order_member`, `_note_conflict`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_washtrade.py`
- Modify: `testplatform/backend/tests/backtest/test_multi_expert_shared_symbol.py`: parametrize the two classic tests
  over `shared_book in (False, True)`

**Step 1: Failing tests** (harness with `shared_book=True, multi_block=True`, 2 members on SYN):
1. **Lock and retry.** Run the engine up to a bar where B holds SYN. Then, on the account at that clock:
   `account.submit_order(<A MARKET BUY SYN, own transaction>)`, then `account.close_transaction(b_txn.id)`.
   Assert B's close order status is `WASHTRADE_LOCKED`. Call `engine._fills_and_settlements(as_of)`: A's buy fills,
   B's order is re-submitted (`ACCEPTED`), and `engine.conflicts` holds `washtrade_locked` then
   `washtrade_resubmitted` for member B. On the next bar's `_fills_and_settlements`, B's close fills and B's
   transaction is CLOSED. A's position is untouched.
2. **Complex submission keeps its bracket.** While B's MARKET SELL is working, A submits an entry with
   `sl_price=90.0`. Assert A's order is not locked, its `data` carries `washtrade_complex_submit`, and A's
   transaction `stop_loss == 90.0` (the simulated broker built the leg).
3. **Expiry.** Keep a blocker working for more than 24 simulated hours (a far limit-less SELL_STOP that never
   triggers). The locked order is CANCELED and its WAITING transaction FAILED, with conflict `washtrade_expired`.
4. **Buying power.** On a shared book, after A submits a $40k MARKET BUY, `account.get_account_info().buying_power`
   is 60k (cash 100k, no fill yet). With `shared_book=False` it stays 100k.

Run `... -m pytest tests/backtest/test_multi_expert_washtrade.py -x -q`. Expected: FAIL.

**Step 2: Implement** (account):

```python
    def _is_washtrade_lock_candidate(self, trading_order) -> bool:
        """[keep the existing docstring] ... SHARED BOOK (multi-expert backtest): ON, with live's rule -- one expert
        may sell a symbol while another has a buy working (design 2026-12-10); the engine runs the shared retry."""
        if not self.shared_by_experts:
            return False
        return super()._is_washtrade_lock_candidate(trading_order)
```
In `refresh_orders` after `working = list(...)`:

```python
        if self.shared_by_experts:
            # A WASHTRADE_LOCKED order is UNSENT (not at the broker): it never fills; the engine re-submits it.
            working = [o for o in working if o.status != OrderStatus.WASHTRADE_LOCKED]
```
In `get_account_info`:

```python
        # SHARED BOOK: a broker deducts open BUY orders from buying power at once (Alpaca), so another expert's
        # same-bar entry is visible to the next expert's sizing; a single-expert run keeps cash, as always.
        bp = cash - self._working_buy_notional() if self.shared_by_experts else cash
        ...
                "buying_power": max(bp, 0.0),
```

```python
    def _working_buy_notional(self) -> float:
        """Cash the account's WORKING equity BUY orders still have to pay (shared book only)."""
        from ba2_common.core.interfaces.ReadOnlyAccountInterface import WORKING_ORDER_STATUSES
        total = 0.0
        for o in self._orders_filtered(statuses=WORKING_ORDER_STATUSES):
            if (o.side != OrderDirection.BUY or o.depends_on_order
                    or getattr(o, "asset_class", None) == AssetClass.OPTION):
                continue
            remaining = float(o.quantity or 0.0) - float(o.filled_qty or 0.0)
            if remaining <= 0:
                continue
            px = o.limit_price or self.get_instrument_current_price(o.symbol)
            if px is None:
                raise ValueError(f"working BUY order {o.id} on {o.symbol} has no price to hold buying power at")
            total += remaining * float(px)
        return total
```
In `_submit_order_impl`, before `update_instance(trading_order)`:

```python
        if use_complex_order and trading_order.transaction_id and (tp_price or sl_price):
            # A COMPLEX submission (the wash-trade exemption): AccountInterface.submit_order skips its adjust block
            # because the BROKER builds the legs -- here the simulated broker records them on the transaction,
            # exactly what that block would have done. Reachable only on a shared book (the gate is off otherwise).
            txn = get_instance(Transaction, trading_order.transaction_id)
            if txn is not None:
                self.adjust_tp_sl(txn, tp_price, sl_price, source="complex_submit")
```
Update the `_submit_order_impl` docstring sentence that says `use_complex_order` "can never be set here".

Engine, in `_fills_and_settlements` right after `if filled: self.account.refresh_transactions()`:

```python
        if self._members is not None and self._retry_washtrade_locks(as_of_dt):
            self.account.invalidate_order_cache()
```

```python
    def _retry_washtrade_locks(self, as_of_dt: datetime) -> bool:
        """The live TradeManager retry, per bar, on a shared book: the SAME ba2_common function. A re-submitted
        order fills on the next fill pass (live: within the next refresh cycle). Age is SIMULATED time since the
        engine first saw the lock."""
        from ba2_common.core.types import OrderStatus
        from ba2_common.core.washtrade import RETRY_STILL_LOCKED, retry_locked_order
        changed = False
        for o in list(self.account._orders_filtered(statuses={OrderStatus.WASHTRADE_LOCKED})):
            first = self._lock_seen.setdefault(o.id, as_of_dt)
            if first == as_of_dt:
                self._note_conflict(as_of_dt, "washtrade_locked", self._order_member(o), symbol=o.symbol,
                                    order_id=o.id)
            outcome = retry_locked_order(self.account, o, age_hours=(as_of_dt - first).total_seconds() / 3600.0,
                                         expire=self._expire_lock, log=logger)
            if outcome != RETRY_STILL_LOCKED:
                changed = True
                self._lock_seen.pop(o.id, None)
                self._note_conflict(as_of_dt, f"washtrade_{outcome}", self._order_member(o), symbol=o.symbol,
                                    order_id=o.id)
        return changed

    @staticmethod
    def _expire_lock(order, blocker, age_hours):
        from ba2_common.core.trade_cycle import fail_unsent_entry
        from ba2_common.core.washtrade import washtrade_expiry_reason
        fail_unsent_entry(order, washtrade_expiry_reason(blocker, age_hours))

    def _order_member(self, order) -> Optional[int]:
        txn = get_instance(Transaction, order.transaction_id) if order.transaction_id else None
        return txn.expert_id if txn is not None else None

    def _note_conflict(self, as_of_dt, kind: str, instance_id: Optional[int], **detail) -> None:
        m = self._members.get(instance_id) if instance_id is not None else None
        self.conflicts.append({"at": as_of_dt.isoformat(), "kind": kind, "instance_id": instance_id,
                               "member": m.label if m else None, **detail})
```
**VERIFY** that `get_instance`, `Transaction` and `logger` are imported at module level in `daily_engine.py`
(`get_instance(Transaction, …)` is used at :2448). Add the imports if they are missing.

**Step 3: Run**

```
... -m pytest tests/backtest/test_multi_expert_washtrade.py -x -q
... -m pytest tests/backtest/test_multi_expert_shared_symbol.py -x -q
... -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q
... -m pytest tests/backtest/test_equity_golden_run.py -x -q
... -m pytest tests/backtest/test_option_golden_run.py -x -q
... -m pytest tests/backtest/test_backtest_account_contract.py -x -q
```
Expected: all PASS.

**Step 4: Commit.** Message: `feat(multi-expert): wash-trade gate + shared retry, complex bracket, buying power net of working buys (shared book)`

---

## Task 13b: Review fixes for the wash-trade gate (DONE)

1. **Resting TP/SL legs block, as live.** Live holds a transaction's TP/SL as broker order rows (SL a plain
   `SELL_STOP`/`BUY_STOP`, TP a `SELL_LIMIT`/`BUY_LIMIT`); another expert's resting stop is the most common real
   blocker (2026-08-03, 2026-09-22). The lean simulator keeps them on the transaction. On a shared book,
   `BacktestAccount._find_opposing_working_order` now calls live's finder unchanged and, when it finds nothing, scans
   `resting_bracket_legs(symbol)`: one `RestingBracketLeg` per level of every OPENED transaction, derived with the
   bracket pass's own (entry, net) helper (`_bracket_entry_and_net`, extracted from `_apply_bracket_exits`; the pass
   is otherwise unchanged). The legs face live's predicates: opposite side, `WORKING_ORDER_STATUSES`,
   `_WASHTRADE_BLOCKING_ORDER_TYPES` (so an SL blocks and a lone TP never does), and `exclude_order_id`. A CLOSING
   transaction has no legs (live cancels them before the close). A leg's id is the label `bracket-SL:txn<id>`, which
   the lock log and the complex stamp name. **As live, a transaction's own stop is NOT excused:** the broker nets one
   position, so a top-up WITH a stop goes out complex (the 2026-11-16 SOLS/VRT case, 4a28bd16) and a top-up without
   TP/SL is locked. The shared finder in `ba2_common` is untouched.
2. **Task 4b interplay:** a complex entry whose TP/SL come from `adjust_tp_sl(source="complex_submit")`, long and
   short, and a complex top-up (not the opener) both close through `_apply_bracket_exits` on the declared side,
   with no `BracketSideMismatch`. The top-up's bracket keys on the opener and closes the whole net.
3. **Lock age from creation.** `BacktestAccount.submit_order` records each order's SIMULATED first-submit time on a
   shared book (`order_sim_created_at`; the ORM's `created_at` is wall clock). The retry ages a lock from it, as live
   ages it from `created_at`, so a lock first retried on a later bar, or re-locked, keeps its age. A lock with no
   record raises.
4. **`_lock_seen`** is now a set of the ids already logged as locked, pruned to the current locked set every pass.

Tests: `tests/backtest/test_multi_expert_washtrade.py`, 12 new. The Task 13 close/retry test now strips B's
ruleset stop, because that stop would now lock A's plain BUY. The single-expert path is unchanged: the gate is off,
and the override returns live's answer. The three goldens and the bracket tests are green.

---

## Task 14: Conflict log, margin events, capital samples, per-member attribution

**Files:**
- Modify: `daily_engine.py`:
  - the loop around :986-1034 (`_current_clamp`);
  - `_size_and_submit_candidates` :2499-2510;
  - the option route :1709-1710;
  - `_run_bypass_expert_bar` :2146-2149;
  - the margin call :2239-2241;
  - after the snapshot :1087;
  - new `_capital_clamp`, `_note_entry_under_clamp`, `_sample_member_capital`.
- Modify: `daily_backtest_handler.py`: in `run_daily_backtest` after :1312, the `results["multi_expert"]` block.
- Modify: `multi_expert.py`: `member_attribution`, `shared_symbols`.
- Create: `testplatform/backend/tests/backtest/test_multi_expert_conflicts.py`

**Step 1: Failing tests** (harness `shared_book=True, multi_block=True, sort_by_priority=True`; classic stubs that
BUY their own symbol on bar 0; `max_virtual_equity_per_instrument_percent=100` in settings):
1. **Slices.** A=30 %, B=50 %. Right after seeding, `expert_a.get_virtual_balance() == 0.3 * 100_000` and
   `expert_b... == 0.5 * 100_000`.
2. **Priority uses cash first.** A=80 %/prio 2 on SYNA and B=80 %/prio 1 on SYNB, with $100k. After bar 0, A's entry
   notional is greater than B's. `engine.conflicts` contains an `entry_clamped` or `entry_refused` record for member
   B with reason `"shared cash / buying power"`, and none for A. Swapping the priorities swaps the roles.
3. **Reserve.** A=80 %/prio 2, no reserve; B=80 %/prio 1 with reserve 50. A's entry notional is at most
   $50k + one share (B's unspent reserve held back). A's conflict reason is `"other members' reserve"`.
4. **Refused entry logged.** A=100 %/prio 2 spends everything; B's candidate gets qty 0. There is a record
   `{"kind": "entry_refused", "member": "B", "symbol": "SYNB", "reason": …}`.
5. **Capital samples.** `engine.capital_samples[A]` has one sample per session and is greater than 0 while A holds.
6. **Attribution.** Through the handler (two hermetic real members, Task 10's setup):
   `results["multi_expert"]["members"]` has one row per member with `pnl`, `trades`, `avg_capital_in_use`,
   `peak_capital_in_use`. The member P&L sum equals the sum of all trade P&L (`pytest.approx`).

Exact notionals depend on RM sizing. Assert orderings and conflict records, not dollar figures, except the reserve
ceiling. **VERIFY** the no-ATR sizing path funds the entries in the harness; if it does not, set the stubs'
`risk_per_trade_pct`/sizing settings the way `test_equity_golden_run` gets fills.

Run `... -m pytest tests/backtest/test_multi_expert_conflicts.py -x -q`. Expected: FAIL.

**Step 2: Implement** (engine):

```python
    def _capital_clamp(self, expert: Any, expert_id: int) -> Optional[Dict[str, Any]]:
        """When the ACCOUNT (shared cash / buying power, another member's reserve, the margin ceiling) cuts this
        member below its own room (virtual - used), say by how much and why; None when it does not. Asked once per
        member entry pass on a >1-member run."""
        from ba2_common.core.interfaces.MarketExpertInterface import overalloc_reserved_by_others
        equity_base = expert_id in self._option_member_ids
        b = expert._available_balance_breakdown(equity_base=equity_base)
        if b is None:
            raise RuntimeError(f"multi-expert: member {expert_id}'s available balance is unreadable (see log)")
        own_room = b.virtual - b.used
        if b.available >= own_room - 0.01:
            return None
        cash = expert._get_actual_available_balance(self.account, expert_id=expert_id)
        reserved = overalloc_reserved_by_others(self.account, exclude_expert_id=expert_id, equity_base=equity_base)
        if cash is not None and cash < own_room:
            reason = "shared cash / buying power" + (" and other members' reserve" if reserved > 0 else "")
        elif reserved > 0 and cash is not None and cash - reserved < own_room:
            reason = "other members' reserve"
        else:
            reason = "account margin ceiling"
        return {"own_room": own_room, "available": b.available, "cash": cash, "reserved_by_others": reserved,
                "reason": reason}

    def _note_entry_under_clamp(self, as_of, expert_id: int, symbol: str, quantity: float) -> None:
        c = self._current_clamp
        self._note_conflict(as_of, "entry_clamped" if quantity > 0 else "entry_refused", expert_id,
                            symbol=symbol, quantity=quantity, **c)
```
In `run()`, after `self._option_sleeves = [...]`, add `self._option_member_ids = {eid for _e, eid in self._option_sleeves}`.
In the loop, right after `if entry_ok:` adds the day key (:989):

```python
                    if self._members is not None:
                        self._current_clamp = self._capital_clamp(expert, expert_id)
```
At the end of each expert iteration (before the next one), set `self._current_clamp = None`, also on the manage-only
path.

In `_size_and_submit_candidates`, after `funded = ...`:

```python
        if self._members is not None and self._current_clamp is not None:
            got = {c.symbol: (c.quantity or 0.0) for c in funded}
            for _cand, _ev, sym, _rec in candidates:
                self._note_entry_under_clamp(as_of, expert_id, sym, float(got.get(sym, 0.0)))
```
In the option route, after `results = evaluator.execute(...)`: when `self._members is not None` and a clamp is
active, call `_note_entry_under_clamp(as_of, expert_id, symbol, 1.0 if any order_id else 0.0)`. The 1.0 is "an order
was placed", and the option record carries no share quantity; say so in a comment.

In `_run_bypass_expert_bar`, after `pm.rebalance(targets)`, when multi and clamped, call
`self._note_conflict(as_of, "rebalance_under_clamp", expert_id, refused_adds=list(pm.last_refused_adds), **self._current_clamp)`.

Margin call (:2239): when `self._members is not None`, add
`self._note_conflict(as_of_dt, "margin_call_liquidation", None)`.

After `self.account.snapshot_equity(as_of_dt)`:

```python
            if self._members is not None and _is_session_close(days, i):
                self._sample_member_capital()
```

```python
    def _sample_member_capital(self) -> None:
        """Each member's capital in use at the session close: the SAME used-balance function live sizing reads
        (WAITING/OPENED/CLOSING transactions), unadjusted for losses."""
        from ba2_common.core.interfaces.MarketExpertInterface import (capital_transactions,
                                                                      used_balance_for_transactions)
        for iid in self._members:
            self.capital_samples[iid].append(
                used_balance_for_transactions(self.account, capital_transactions(iid), loss_adjusted=False))
```
Handler (inside the `with` block, after `results["analysis_failures"] = ...`):

```python
            if "multi_expert" in config:
                from app.services.backtest.multi_expert import member_attribution
                # EXTENDS the Task 11c rows (member_results: id, label, class, source, notes); never drops the notes
                results["multi_expert"] = member_attribution(engine, account, config)
```
`member_attribution(engine, account, config)` in `multi_expert.py`:
- Rows come from `account.get_round_trip_trades(option_records=False)`. Map `transaction_id` to `expert_id` through
  `transactions_where()` (all statuses).
- Per member: `pnl` (sum), `trades` (count), and the average and peak of `engine.capital_samples[iid]` (None with a
  note when there are no samples, i.e. a one-member run).
- `conflicts: engine.conflicts`.
- `shared_symbols: shared_symbols(transactions, labels)`: per symbol, pairs of members whose `[open_date, close_date
  or run end]` intervals overlap, with the first overlap date.
- `margin_events`: the `margin_call_liquidation` records, plus `account._wiped_out` if it is set.

**Step 3: Run**

```
... -m pytest tests/backtest/test_multi_expert_conflicts.py -x -q
... -m pytest tests/backtest/test_multi_expert_handler.py -x -q
... -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q
```
Expected: PASS.

**Step 4: Commit.** Message: `feat(multi-expert): conflict log (clamped/refused entries, wash trades, margin), capital samples, member attribution`

---

## Task 14b: Review fixes for the conflict log (DONE)

- **Observation only.** `_capital_clamp` never raises: an unreadable breakdown, or a `CapitalUnmeasurable` from the
  direct `overalloc_reserved_by_others` call, is logged at ERROR and returned as `{"reason": "unreadable"}`;
  `_observed_clamp` records it as `clamp_unreadable` (with the stage) and attributes nothing to it. Live sizing
  treats that state as a refusal of the entry and carries on; so does the run.
- **Logged only when cut.** The pass-start clamp (`_current_clamp`) is gone; the clamp is read at each decision point.
  - RM sizing (`_note_sizing_cuts`): while a clamp is in force, the SAME candidates are sized again by the live RM
    with the balance read through `_own_room` (the breakdown with `available = virtual - used`, i.e. the account's
    clamps lifted), on fresh transient candidates (`_entry_candidate`, the one builder the staging also uses).
    `entry_clamped` = funded below that, `entry_refused` = nothing where the own room funds it. A candidate its
    own room does not fund either is the member's own rules: not logged.
  - Equity gate (`_note_gate_refusal`): `entry_refused` only when the same gate passes on the own room.
  - Option route (`_note_option_entry`): the clamp is read before `execute`; logged only when the action reports a
    capital-headroom cut (`data["capital_headroom_cut"]`) or a capital refusal. The entry cannot be sized twice
    (it submits), so the record cannot say whether the own room alone would also have cut it.
  - Bypass: a rebalance sizes off its equity slice, never the spendable balance, so the shared cash binds only at
    the fill. The account's cash-secured guards record each cut on a shared book (`BacktestAccount.fill_cuts`);
    the engine drains them every bar into `rebalance_under_clamp` (bypass member) or `fill_clamped` (others).
- **Reconciliation.** `member_attribution` adds `account_pnl` (last equity point less the initial capital),
  `sum_member_pnl`, `unattributed_pnl_residual`, `residual_components` (`short_borrow_cost`,
  `unattributed_trades_pnl`) and `residual_note` (the account charges no margin interest, pays no idle-cash interest,
  simulates no dividends).

---

## Task 15: Report and standalone sum (`run_multi_expert`)

**Files:**
- Modify: `testplatform/backend/app/services/backtest/multi_expert.py`: `resolve_members`, `standalone_sum`,
  `run_multi_expert`
- Create: `testplatform/backend/tests/backtest/test_multi_expert_report.py`

**Step 1: Failing tests**
1. `standalone_sum(initial=100.0, curves=[[{"date": "d1", "equity": 100}, {"date": "d3", "equity": 110}],
   [{"date": "d2", "equity": 95}]])`. The union of dates is d1, d2, d3; each curve forward-fills, and before its first
   point a curve is `initial`. Expect `[100, 95, 105]` as `{"date", "equity"}` points, plus `total_return == 5.0` and
   a `max_drawdown` from `results._drawdown_curve` (negative; the most negative point).
2. **Members that never interact.** Two hermetic real members: ED and a second ED member whose `entry_rules` is `[]`,
   i.e. it never trades. Any two TRADING members interact through the shared equity base of their slices, which is
   live behaviour. Assert:
   - the combined `total_return`/`final_equity`/trades (fingerprint without curve, `with_curve=False`) equal the
     standalone sum's;
   - the report's `gap` figures are 0.0.
3. **Report shape** (from `run_multi_expert` with monkeypatched resolvers): the keys are `spec` (with `total_share_pct`
   and `oversubscribed`), `combined` {`total_return`, `max_drawdown`, `annualized_return`, `profit`, `final_equity`,
   `total_trades`}, `members`, `conflicts`, `standalone` {`members`, `sum`, `gap`} and `notes`. The notes include
   "live members run with today's settings for the whole window", "option rails measure the whole account", the
   tie-break sentence, and every resolver note.

Run `... -m pytest tests/backtest/test_multi_expert_report.py -x -q`. Expected: FAIL.

**Step 2: Implement**

```python
STANDING_NOTES = (
    "Live members run with TODAY's settings for the whole window (no settings history).",
    "Option rails (max_deployment_pct, ...) measure the WHOLE account, not a member's slice (live behaviour).",
    "Equal priorities: live processes them concurrently; this run orders them by spec position.",
    "No equity cap: slices are a percent of the real, compounding account equity; per-member figures are attribution.",
    "Leverage is not simulated (margin_factor 1.0); a levered live account is modelled by initial_cash.",
)


def resolve_members(spec: MultiExpertSpec, db: Any) -> List[ResolvedMember]:
    from app.models.backtest import Backtest
    out = []
    for m in spec.members:
        if "backtest" in m.source:
            bt = db.query(Backtest).filter(Backtest.id == int(m.source["backtest"]["id"])).first()
            if bt is None:
                raise MultiExpertRefused(f"{m.label}: backtest {m.source['backtest']['id']} not found")
            out.append(resolve_backtest_member(spec, m, bt, db=db))
        else:
            out.append(resolve_live_member(spec, m))
    return out


def run_multi_expert(raw_spec: Dict[str, Any], *, db: Any) -> Dict[str, Any]:
    """Resolve, run the combined account, run each member alone at its slice, and assemble the report."""
    import logging
    from dataclasses import replace
    from app.services.backtest.daily_backtest_handler import run_daily_backtest
    spec = parse_spec(raw_spec)
    members = resolve_members(spec, db)
    prior = logging.root.manager.disable
    logging.disable(logging.INFO)
    try:
        combined = run_daily_backtest(build_run_config(spec, members, backtest_id=MULTI_EXPERT_BACKTEST_ID))
        solo = []
        for k, m in enumerate(members, start=1):
            alone = replace(spec, members=(m.spec,))
            solo.append(run_daily_backtest(build_run_config(alone, [m], backtest_id=MULTI_EXPERT_BACKTEST_ID + k)))
    finally:
        logging.disable(prior)
    return assemble_report(spec, members, combined, solo)
```
`MULTI_EXPERT_BACKTEST_ID = 970_000_000` is a synthetic id, as `rerun_stored_row.py` uses 900_000_000 + row. No
Backtest row is written, and `persist_trading_db` is False (set in `build_run_config`).

`assemble_report`:
- `combined`: copied from the results keys. `profit = final_equity - initial_cash`.
- `members`: `results["multi_expert"]["members"]` joined with each spec's share, reserve and priority.
- `standalone.members[i]` holds each solo run's summary.
- `standalone.sum = standalone_sum(spec.initial_cash, [r["equity_curve"] for r in solo])`, with
  `annualized_return = results._annualized_return(initial, final, results._years_spanned(curve))`.
- `gap` = combined minus standalone sum, for each of `total_return`, `profit`, `max_drawdown`, `annualized_return`.
- `notes` = `STANDING_NOTES` + all resolver notes.

**Step 3: Run.** `... -m pytest tests/backtest/test_multi_expert_report.py -x -q`. Expected: PASS.

**Step 4: Commit.** Message: `feat(multi-expert): run_multi_expert report with standalone-sum diagnostic`

---

## Task 16: CLI — `ba2-test multi-expert run --spec spec.json --out report.json`

**Files:**
- Modify: `testplatform/ba2test_launcher.py`: a parser block after `sync-cache` (:13998-14003), the dispatch dict
  (:14010-14030), and a new `_cmd_multi_expert` near `_cmd_report` (:1018)
- Create: `testplatform/backend/tests/test_launcher_multi_expert.py`

**Step 1: Failing test**

```python
# tests/test_launcher_multi_expert.py
import json


def test_multi_expert_run_writes_the_report(tmp_path, monkeypatch):
    import ba2test_launcher as L
    from app.services.backtest import multi_expert as M
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"members": []}))
    monkeypatch.setattr(M, "run_multi_expert", lambda raw, db: {"combined": {"total_return": 1.5}, "notes": []})
    out = tmp_path / "report.json"
    assert L.main(["multi-expert", "run", "--spec", str(spec), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["combined"]["total_return"] == 1.5


def test_a_refused_spec_exits_2_without_a_report(tmp_path, monkeypatch, capsys):
    import ba2test_launcher as L
    from app.services.backtest import multi_expert as M

    def refuse(raw, db):
        raise M.MultiExpertRefused("member 1: margin_factor")
    monkeypatch.setattr(M, "run_multi_expert", refuse)
    spec = tmp_path / "spec.json"
    spec.write_text("{}")
    out = tmp_path / "report.json"
    assert L.main(["multi-expert", "run", "--spec", str(spec), "--out", str(out)]) == 2
    assert not out.exists() and "REFUSED" in capsys.readouterr().err
```
Run `... -m pytest tests/test_launcher_multi_expert.py -x -q`. Expected: FAIL (an argparse error for the unknown
command).

**Step 2: Implement**

```python
    me = sub.add_parser("multi-expert",
                        help="Replay several experts on ONE shared account (docs/plans/2026-12-10-multi-expert-backtest-design.md).")
    mesub = me.add_subparsers(dest="multi_expert_cmd", required=True)
    mer = mesub.add_parser("run", help="Run a multi-expert spec and write the report JSON.")
    mer.add_argument("--spec", required=True, help="the run spec (JSON)")
    mer.add_argument("--out", required=True, help="where to write the report (JSON)")
```
Dispatch: `"multi-expert": lambda: _cmd_multi_expert(args),`

```python
def _cmd_multi_expert(args) -> int:
    """``multi-expert run``: resolve the members, run the shared account and each member alone, write the report."""
    from app.models.database import SessionLocal
    from app.services.backtest import multi_expert as M

    with open(_caller_path(args.spec), encoding="utf-8") as f:
        raw = json.load(f)
    out = _caller_path(args.out)
    db = SessionLocal()
    try:
        report = M.run_multi_expert(raw, db=db)
    except M.MultiExpertRefused as e:
        print(f"ba2-test multi-expert: REFUSED: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1, default=str)
    c = report["combined"]
    print(f"combined: total_return {c['total_return']}%  max_drawdown {c.get('max_drawdown')}%  "
          f"CAR {c.get('annualized_return')}%  -> {out}")
    return 0
```
**VERIFY** that `json` is imported at the top of the launcher (add the import if not). In `print`, `c.get` is display
code, not config.

**Step 3: Run.** `... -m pytest tests/test_launcher_multi_expert.py -x -q`. Expected: PASS. Then run a manual smoke
test. Write a two-member spec of two goal-grid rows on a short window, then run
`C:/Users/basti/ba2-venvs/test/Scripts/python.exe -m ba2test_launcher multi-expert run --spec spec.json --out report.json`
from `testplatform/` (or the installed `ba2-test`). The report must be written. Do not commit the spec or the report.

**Step 4: Commit.** Message: `feat(ba2-test): multi-expert run --spec --out`

---

## Task 16b: Review follow-ups before final verification (done 2026-12-11)

Collected from the Task 14-16 reviews and the first real CLI run. No version bumps; single-expert/GA paths unchanged
(every change is gated on a multi-expert block or lives in `multi_expert.py` / the tests).

1. **Refusal text.** Every run-block refusal names the member (label + source), the key, both values and what to set
   (`_check_member_matches_run`; account settings list member vs run per key). **Derived keys**
   (`derive_run_keys`, called by `run_multi_expert` after resolving): `subtype`, `stress_spread_bps`,
   `intraday_basis_exclusions` (and, for option members, `options_parquet_root`, `options_risk_free_rate`) absent
   from the run block are taken from the stored-row members when ALL agree; a live member gets the value too; the
   report states them in `spec.derived_run_keys` and `notes`. Disagreement refuses with every member's value. A key
   the run block sets is compared, never overridden. Doc example updated to the minimal run block.
2. **Logging.** `_quiet_info_logging`: a module lock + refcount around `logging.disable`; the prior level comes back
   when the LAST overlapping run ends (test: two threads, A starts, B starts, A ends, B ends).
3. **`_capital_clamp`.** `_get_actual_available_balance` is inside a try: any error is `clamp_unreadable`.
4. **Fill cuts.** Drained once more after the bar loop (every exit path); a cut with no owning member is labelled
   `member: "(unattributed)"` with an `unattributed` reason and a WARNING.
5. **Notes.** Option conflict records carry no own-room comparison (when a member trades options); solo runs use each
   member's own warm-up/universe (combined: max/union); `undecidable_symbol_days` overcounts per member.
6. **One member.** The standalone run is the combined run: run once, stated in the report and the standalone note.
7. **Config-key guard.** The AST scanner follows aliases (locals assigned from the config, copies, `**` spreads, and
   parameters of scanned functions a config is passed to) to a fixed point; documented as best-effort. It found no
   new key (one false alias, `seam_wiring.named_field_leaves_in.walk`, listed with its reason).
8. **Live members.** `RulesImporter` warnings go to the member's notes (WARNING), on the run's own copy of the block
   (`run_daily_backtest` deep-copies the `multi_expert` block).
9. **TradeManager.** The second `ba2_common.core.washtrade` import folded into the top block (pure move).

---

## Task 17: Final verification, benchmark, versions

**Step 1: Golden and regression set** (one at a time; all PASS):

```
(testplatform/backend)
... -m pytest tests/backtest/test_single_expert_golden_guard.py -x -q
... -m pytest tests/backtest/test_equity_golden_run.py -x -q
... -m pytest tests/backtest/test_option_golden_run.py -x -q
... -m pytest tests/test_flag_off_golden_names.py -x -q
... -m pytest tests/backtest -x -q -k multi_expert
... -m pytest tests/backtest/test_daily_engine_bypass.py -x -q
... -m pytest tests/backtest/test_factorranker_rebalance_equity.py -x -q
... -m pytest tests/backtest/test_daily_engine_reproducible.py -x -q
(worktree root)
... -m pytest tests/test_washtrade_lock.py -x -q
... -m pytest tests/test_reductions_survive_the_ceiling.py -x -q
... -m pytest packages/common/tests/test_washtrade_retry.py -x -q
```
Then run the full backend suite once (`... -m pytest -x -q` from `testplatform/backend`), as its own single pytest
process.

**Step 2: Timing (acceptance within ±2 %).** Create a throwaway base tree:
`git worktree add C:/Users/basti/Documents/dev/BA2-multiexpert-base 5acba38f`. Copy
`tools/bench_single_expert_batch.py` into its `tools/`. Then, from each tree's `testplatform/backend` with
PYTHONPATH set to that tree's `packages/*`, run interleaved (base, tip, base, tip, base, tip):
- `bench_single_expert_batch.py --label base|tip --out bench-<label>-<n>.json --runs 5 --row <a goal2027 row> --window <3-month window> --trials 3`.
- For each pair, run `--compare`. **Acceptance: every workload within ±2 %.**

Paste the medians and the compare output into the PR. Remove the base worktree afterwards (`git worktree remove`).
If a workload exceeds 2 %, profile the tip (`tools/perf_run.py`, cProfile) and remove the overhead before going on.

**Step 3: Version bumps** (see "Versions for the final push"). Re-read each file for its current value, add 1, and
keep the month 2026.12:
- `testplatform/version.py`;
- `packages/common/ba2_common/version.py` and `packages/common/pyproject.toml`;
- `packages/experts/ba2_experts/version.py` and `packages/experts/pyproject.toml`;
- `ba2_trade_platform/version.py`.

Do NOT touch `required_package_versions.py` or `ga_neutral_package_paths.py`. Then:

```
C:/Users/basti/ba2-venvs/test/Scripts/python.exe tools/check_package_versions.py --base origin/dev --include-worktree
```
Expected: exit 0 (rule 2 passes on the TEST_APP_VERSION bump).

**Step 4: Commit.** Message: `chore(versions): TEST 0213, ba2_common 00059, ba2_experts 00027, APP 1322 (multi-expert backtest)`

**Step 5: PR notes** (the executor writes them; the user decides on pushing). Include:
- golden set unchanged;
- benchmark table;
- the "Decisions where the design is silent" list;
- the production effect of Task 12 (none intended; live wash-trade tests green);
- the boundary-checklist reminder (push between jobs; the TEST bump re-syncs workers when a master on the new code
  serves them).

### Task 17 results (2026-12-11)

**Benchmark** (synthetic workload, `tools/bench_single_expert_batch.py`, 15 runs per invocation, each tree's own
copy of the script with its own `packages/*` on PYTHONPATH; 598 orders per run on both sides; the machine was in its
slow state, ~1.7-1.9 s/run). Base = throwaway detached worktree of 5acba38f.

| Invocation | base median (min) | tip median (min) |
|---|---|---|
| round 1 (base first): 1 | 1.753 (1.662) | 1.852 (1.706) |
| round 1: 2 | 1.802 (1.722) | 1.873 (1.740) |
| round 1: 3 | 1.883 (1.821) | 1.839 (1.725) |
| round 2 (tip first): 4 | 1.692 (1.672) | 1.711 (1.691) |
| round 2: 5 | 1.715 (1.681) | 1.708 (1.681) |
| round 2: 6 | 1.694 (1.680) | 1.702 (1.684) |

`--compare` output:
```
round 1 (1-3):  synthetic  base 1.813s (3 files, 45 runs)  tip 1.849s (3 files, 45 runs)  median delta +2.00%  FAIL  (min delta +2.64%)
round 2 (4-6):  synthetic  base 1.704s (3 files, 45 runs)  tip 1.708s (3 files, 45 runs)  median delta +0.24%  PASS  (min delta +0.50%)
pooled (1-6):   synthetic  base 1.754s (6 files, 90 runs)  tip 1.771s (6 files, 90 runs)  median delta +0.96%  PASS  (min delta +1.13%)
```
Round 1 is the drift case the script's NOISE note describes: the base alone drifted 1.75 -> 1.80 -> 1.88 s across
the round (+7 %), so its verdict at the 2.00 % edge is not a measurement of the code. Round 2 (order reversed) and the
pooled 6+6 pass. Cross-check by cProfile (5 synthetic runs per tree, same process shape): total tottime 19.52 s base
vs 19.65 s tip (+0.66 %), no function exists only on the tip's hot path, and the largest single increase is +0.03 s of
SQLAlchemy attribute reads (+17k of 4.06M calls: the new `shared_by_experts` / multi-expert `None` checks). Verdict:
within +-2 %; the single-expert path pays only the attribute checks. The trial (stored-row) workload was not run: it
needs a goal2027 row from the test-platform host DB plus its data cache, and tests/benchmarks here never open a real DB.

**Determinism.** `test_multi_expert_report.py::test_the_same_two_member_spec_twice_gives_a_byte_identical_report`:
ED (40 %, priority 1) + InsiderCluster (50 %, reserve 10, priority 2), both trading, through `run_multi_expert`
twice; the `json.dumps(sort_keys=True)` bytes are equal. PASS.

**Suites** (one pytest process at a time; every failure re-run on the base tree):
- `testplatform/backend tests/backtest/` (test venv): 3325 passed, 29 skipped, 2 failed. NEW: one.
  `test_basket_undecidable_member.py::test_every_named_broad_handler_in_the_engine_reraises_the_run_ending_refusals`
  flagged the Task 16b `_capital_clamp` handler (`except Exception` around `_get_actual_available_balance`), which
  swallowed run-ending refusals into `clamp_unreadable`. FIXED: the handler calls `_reraise_option_basis_refusal(e)`
  first, as every broad handler in the engine does; new test
  `test_multi_expert_conflicts.py::test_a_run_ending_refusal_from_the_actual_balance_still_ends_the_run`. The other
  failure (`test_schedule_weekday_shared.py::test_the_ui_saves_real_booleans`, no `langgraph`) fails on base too.
  `tests/test_flag_off_golden_names.py` + `tests/test_launcher_multi_expert.py`: 7 passed.
- Repo-root live tests that import `TradeManager` / `AccountInterface` / `washtrade` (63 files, main clone's
  `.venv`, this worktree's `pytest.ini` pins its packages): 2430 passed, 0 failed.
- `packages/common/tests`: 7060 passed, 7 failed. All pre-existing (fail on base): `test_replay_retention` x4
  (clock), `test_split_basis_*` local-FMP-cache x2. Plus
  `test_replay_service_decision_drops.py` (a writer-thread timing race on `queue_maxsize=1`): failed in the full run
  and in 1 of 7 isolated tip runs, passed 6/6 on base; `core/replay` and every module the test imports are
  identical in both trees, so this is a flake, not a change.
- `packages/experts/tests -k factorranker`: 216 passed.
- `packages/providers/tests`: 2350 passed, 3 failed, all failing on base too
  (`test_metric_store_read_staleness::test_daily_engine_reader_shares_the_rule` x2,
  `test_split_basis_refetch::test_a_drifted_file_is_REPORTED_by_the_live_refresh_and_not_refetched`).

**Versions:** TEST_APP_VERSION 2026.12.0212 -> 0213; ba2_common 2026.12.00058 -> 00059; ba2_experts 2026.12.00026 ->
00027; ba2_providers 2026.12.00030 -> 00031 (Task 11c's StockScreener accessors); APP_VERSION 2026.12.1321 -> 1322.
`required_package_versions.py` and `ga_neutral_package_paths.py` unchanged. `tools/check_package_versions.py --base
origin/dev`: OK. Rule 0: each version.py equals its pyproject and every minimum stays below its package version.
Rule 1: all three changed packages bump `PACKAGE_VERSION`. Rule 2: the shipped changes are non-neutral, and
`TEST_APP_VERSION` is bumped in the same diff. Rule 3: the neutral allowlist is not edited.

**Follow-up (out of scope):** a test-platform UI backtest type over `run_multi_expert` (design "Where it runs"),
followed by the share optimizer.
