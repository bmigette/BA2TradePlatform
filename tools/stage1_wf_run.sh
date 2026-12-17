#!/bin/bash
# Stage-1 option matrix, WALK-FORWARD rerun (owner 2026-11-15; docs/plans/2026-11-02-goal2027-two-phase-walk-forward.md).
#
# What differs from tools/stage1_run.sh (which cannot run walk-forward: it fixes --start/--end/--generations):
#   * DeterministicScorer only (owner 2026-11-15: FMPRating dropped);
#   * walk-forward cells: wf1 train 2020-2023 test 2024, wf2 train 2020-2024 test 2025, wf3 train 2020-2025 with its
#     2026 test DEFERRED (phase A, --wf-defer-last-test --wf-data-end 2025-12-31). Fold 1 is a cold start and each fold
#     seeds only the next: no stage-1 seeds (they were picked on all years);
#   * the Alpha Vantage option store, the Alpaca OHLCV history, the SPY regime gates (so no O_CC / O_PP: their builders
#     emit no SPY leaves) and the wheel screener genes from one pinned daily panel;
#   * market-condition profiles ohlcv-v1 + ta-structure-v1 + iv-v1. The two OHLCV manifests are the Alpaca-built ones
#     that cover all 97 names (the style jobs' f0fe573a / e2ff85f6 miss 36 of them); iv-v1 is the top100 AV build of
#     2026-12-07 with its chain-quality accept list (owner 2026-12-07: accept every breaching name).
#
# Phase B (January 2027, after _OPTION_HOLDOUT_START moved): the same command without --wf-data-end, with 2026 builds
# of every manifest, the panel and the screener store (they are masked in the cell name, so the cells resume).
#
# Usage on remote227, as debian, from the option master checkout (REPO), detached:
#   sudo systemd-run --unit ba2-stage1wf --uid debian -p MemoryMax=80G --setenv=HOME=/home/debian \
#       bash /home/debian/ba2-grid/repo/tools/stage1_wf_run.sh
#   bash tools/stage1_wf_run.sh --dry-run          (prints every cell, fold and command; runs nothing)
# Before the first launch on a host: prepare-host for the three manifests (tools/warm_market_conditions.py
# prepare-host --manifest <digest> --ohlcv-history-source alpaca), and chown the new _derived dirs ba2worker:debian.
# The FMP key is read from the master's test DB into the job environment; it is never printed or written.
set -euo pipefail
REPO="${REPO:-/home/debian/ba2-grid/repo}"
cd "$REPO"
export BA2_HOME="${BA2_HOME:-/home/debian/ba2-grid/home}"
export DB_FILE="$BA2_HOME/test/dl_forecasting.db"
export DATABASE_URL="sqlite:///$DB_FILE"
PY="${PY:-/opt/ba2worker/ba2-venvs/test/bin/python}"
FMP_API_KEY=$("$PY" -c "
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
print(c.execute('SELECT value_str FROM appsetting WHERE key=?', ('FMP_API_KEY',)).fetchone()[0])" "$DB_FILE")
export FMP_API_KEY
export BACKTEST_OPTIONS_STORE=alphavantage BT_MAX_TASKS_PER_CHILD="${BT_MAX_TASKS_PER_CHILD:-32}" PYTHONUNBUFFERED=1
export PYTHONPATH=$REPO/packages/common:$REPO/packages/providers:$REPO/packages/experts:$REPO/testplatform/backend
CACHE=$BA2_HOME/common/cache
UFILE="$REPO/tools/options_universe_top100.txt"
MC_OHLCV="${MC_OHLCV:-e74b41b5b005754733d07d5efb7ecdbaf4c138d759ba1e9976ffe6ffe7ca2f69}"
MC_TA="${MC_TA:-5f99589b0446f055bddbbe3f526bd1a4941823259d23f7812e40ac697f2ad667}"
IV_MANIFEST="${IV_MANIFEST:-3fc56a2d20198c8c48d4e4514d2ace1c0838fd7a1a5492afe5e843ec6bb72260}"
IV_QUALITY_ACCEPT="${IV_QUALITY_ACCEPT:-$(tr -d '\r\n' < "$REPO/tools/iv_quality_accept/options_universe_top100.txt")}"
SCREENER_STORE="${SCREENER_STORE:-metric_store_alpaca_20261022}"
SCREENER_PANEL="${SCREENER_PANEL:-03d21a4a2f176c69}"
REPORT_DIR="${REPORT_DIR:-/home/debian/ba2-grid/stage1wf_reports}"
PARALLEL="${PARALLEL:-24}"
case " $* " in
  *" --dry-run "*) ;;
  *) "$PY" tools/refresh_fred_cache.py --check-rate-window 2020-01-01 2025-12-31 || {
       echo "stage1_wf_run.sh: the FRED DGS3MO cache does not cover 2020-2025; refusing to start" >&2; exit 1; } ;;
esac
exec "$PY" tools/run_options_matrix.py --profile discovery --experts DeterministicScorer \
  --strategies O_LC,O_LP,O_VERT,O_BULLCS,O_BULLPS,O_BEARCS,O_BF,O_IC,O_JL,O_RS,O_CSP,O_STRD,O_STRG,O_WHEEL \
  --launcher "$REPO/testplatform/ba2test_launcher.py" --universe-file "$UFILE" \
  --options-store alphavantage --option-history-source alphavantage --ohlcv-history-source alpaca \
  --population 200 --early-stop 8 --parallel "$PARALLEL" \
  --screener-gate-store "$CACHE/screener/$SCREENER_STORE" --max-stock-price 0 \
  --wheel-panel "$CACHE/screener/daily_panel/$SCREENER_PANEL" \
  --option-size-within-fill-volume --benchmark-regime-gates \
  --market-condition-profile ohlcv-v1,ta-structure-v1,iv-v1 \
  --market-condition-manifest "ohlcv-v1=$MC_OHLCV,ta-structure-v1=$MC_TA,iv-v1=$IV_MANIFEST" \
  --iv-quality-accept "$IV_QUALITY_ACCEPT" \
  --walk-forward --wf-defer-last-test --wf-data-end 2025-12-31 --wf-top-n 3 --wf-report-dir "$REPORT_DIR" \
  --pass-min-oos-return 0 --pass-max-dd-mult 2.5 --pass-max-oos-dd 35 --pass-min-folds 2 \
  --name-suffix=-st1wf "$@"
