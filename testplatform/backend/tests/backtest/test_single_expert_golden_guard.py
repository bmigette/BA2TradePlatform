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
    from tests.backtest.fixtures.e2e_support import (earnings_drift_payload, ensure_host_schema,
                                                     hermetic_providers, new_backtest_row)
    ensure_host_schema()   # the host ``backtests`` table new_backtest_row inserts into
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
