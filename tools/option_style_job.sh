#!/usr/bin/env bash
# Stage-2 option STYLE job (O_STYLE x DeterministicScorer): ONE job, the launch every stage-2 run used.
#
#   bash tools/option_style_job.sh <style> <name-suffix> <seed bundle> [extra optimize args ...]
#
# What it pins (the stage-2 recipe; change one and the job is a different experiment, so give it a new suffix):
#   O_STYLE <style> from tools/option_styles.stage2.json, DeterministicScorer, 2020-01-02..2025-12-31 on the daily
#   clock, $20k initial capital + $20k equity cap, population 200 x 30 generations (patience 5, min gain 1%),
#   seed 42, fitness option_car_target_soft30, the ThetaData options store (OPTION_HISTORY_SOURCE below) with the
#   pow-2026-09-22 spread model,
#   Alpaca OHLCV history, SPY regime gates, the screener's LARGE band restricted (backtest only) to the
#   tools/options_universe_stage2.txt names, both market-condition profiles on the pinned digests below (and, on the
#   Alpha Vantage store, the iv-v1 profile too: IV_GATES below),
#   trials on one remote worker (--parallel 0), generation 0 seeded from <seed bundle>.
# Extra args go LAST, so they override the defaults above (argparse keeps the last value):
#   --fitness option_long --estimates-source fmp                 job C (style long)
#   --fitness option_long_dd40_50 --estimates-source fmp --initial-capital 10000 --equity-cap 10000   job L10 (long10k)
#                                                                 and job Burst (burst10k), same flags
#   --estimates-source fmp --initial-capital 10000 --equity-cap 10000   job 7 (cheap10k; default fitness, SCREEN below)
#   --seed-check-only                                            assemble + check the seeds, write nothing
#   --print-universe                                             (optimize flag) print the resolved universe
# `optimize` REFUSES a run that does not state --estimates-source (no default): jobs launched after
# 2026-11-07 must pass it in the extra args (fmp for every option style job so far).
#
# Host settings, all overridable by environment variables (the defaults are the remote227 values of the
# 2026-11-05..08 jobs):
#   REPO          the checkout the master runs from (a DETACHED checkout at the dev commit of record; never the
#                 fleet worker's own tree: a worker re-sync git-pulls it, never the owner PC's live clone)
#   PY            the interpreter: the fleet venv's python (no venv of its own on that host)
#   BA2_HOME      the master's own data home (own test DB: never share one DB between two masters);
#                 $BA2_HOME/common/cache must be the cache the workers share
#   WORKER        the registered remote worker's name (Settings -> Workers)
#   BA2_MAX_REMOTE_SLOTS  worker slots the master may use (default 24)
#   MC_OHLCV, MC_TA       the two market-condition manifest digests (default: the Alpaca build
#                 20261104T193527Z-5773e25c digests of record, docs/REPRODUCE-BACKTESTS.md 4.3)
#   SCREENER_STORE, SCREENER_PANEL   the metric store and daily-panel directory NAMES under
#                 $BA2_HOME/common/cache/screener (default metric_store_alpaca_20261022 and 03d21a4a2f176c69)
#   UFILE         the option universe file (default $REPO/tools/options_universe_stage2.txt): the --universe AND the
#                 --screener-universe-file restriction; '#' comments (whole-line or trailing) and blank lines skipped
#   OPTION_HISTORY_SOURCE  whose option history the job reads: thetadata (default: `--options-store thetadata`, the
#                 name and every flag exactly as the stage-2 jobs had them) or alphavantage (the Alpha Vantage store,
#                 docs/REPRODUCE-BACKTESTS.md 4.6: `--options-store alphavantage --option-history-source alphavantage`,
#                 BACKTEST_OPTIONS_STORE=alphavantage and an -optalphavantage name suffix, like the matrix drivers);
#                 the small-account chain sets alphavantage (owner 2026-11-12)
#   SCREEN        the screen (default "--screener-cap-band large": searched screener genes on the large band);
#                 job 6 passes "--screen-preset ndx30" (a FIXED screen: the 30 largest by market cap, no genes)
#                 and job 7 "--screen-preset cheap50" (FIXED: the 50 largest priced $10..$50 at each scan)
#   WHEEL_GENES   unset or empty (DEFAULT, owner 2026-12-04) or 1 = also search the wheel / cash-secured-put screener genes
#                 (`optimize --screener-wheel-genes`: screener_trend_filter {0,1}, screener_quality_filter {0,1},
#                 volatility_1m as the last sort choice) and tag the job name -whl; 0 = the command of before
#                 2026-12-04, byte for byte. A fixed screen (--screen-preset in SCREEN or the extra args) has no genes:
#                 unset -> the genes are SKIPPED for that job, said on stderr; 1 -> REFUSED (exit 2). Walk-forward: the
#                 flag rides in the recipe, so it is part of the cell's digest (a cell with the genes never resumes
#                 one without them)
#   IV_GATES      the implied-volatility gates (profile iv-v1, docs/plans/2026-11-15-option-iv-conditions.md; owner
#                 2026-11-15: IV30/RV20 and IV30/IV60 searchable in the option reruns, which read the Alpha Vantage
#                 store). Unset or empty (DEFAULT) or 1 on an OPTION_HISTORY_SOURCE=alphavantage job = the market-condition
#                 profiles become ohlcv-v1,ta-structure-v1,iv-v1 with the iv-v1 manifest pinned next to the other two
#                 and the name tagged -iv; 0 = the command of before, byte for byte. A thetadata job has no AV-built
#                 snapshot: unset -> nothing changes; 1 -> REFUSED (exit 2). Walk-forward: the profile and the manifest
#                 ride in the recipe into every fold and out-of-sample re-run (the profile is part of the cell digest;
#                 the manifest is masked under --wf-defer-last-test, so phase B passes its 2026 build like MC_OHLCV).
#   IV_MANIFEST   the iv-v1 manifest digest (64 hex). Default: the digest pinned below for the universe file
#                 (options_universe_stage2.txt, options_universe_nasdaq.txt or options_universe_top100.txt; any other
#                 UFILE must set it). Pinned 2026-12-07: built on the Alpha Vantage store over 2020-01-02..2025-12-31
#                 (build/verify/prepare-host commands: tools/grid_option_small_accounts.sh, "IV GATES"). A pin still
#                 at the placeholder PENDING_IV_V1_BUILD REFUSES (exit 2) an alphavantage job with IV gates on rather
#                 than launching it without them.
#   IV_QUALITY_ACCEPT  SYM[,SYM...]: symbols whose iv-v1 CHAIN-QUALITY breach the job accepts (`optimize
#                 --iv-quality-accept`). The launcher re-judges chain quality over EACH run's own window (every
#                 walk-forward fold's training window and, through the current command, every deferred test), so a
#                 `warm_market_conditions.py verify --iv-accept-symbols` acceptance does NOT carry over: name the
#                 same symbols here. Part of the recipe (folds, deferred tests); under --wf-defer-last-test its value
#                 is masked in the cell name like the manifests. Refused when the job has no iv-v1 gates.
#                 Default with the PINNED manifest: tools/iv_quality_accept/<universe file> (owner 2026-12-07 "accept
#                 all": every symbol breaching the default thresholds over the whole window, any fold training window
#                 or any single year 2020-2025, daily or intraday clock; mostly illiquid names and ADRs whose AV chain
#                 has no usable ATM quote; an iv gate then simply takes no entry there). none = accept nothing.
#                 A non-pinned IV_MANIFEST gets no default list.
# The FMP key is read from the master's test DB (appsetting FMP_API_KEY) into the environment of the job; it is
# never written to a file, an argument or a log. Needs `refresh_fred_cache.py --check-rate-window` to pass
# (DGS3MO cached for the window) or the job does not start.
#
# Run it detached: a systemd transient unit (systemd-run --unit <name> -p MemoryMax=... ) or nohup + setsid, as
# tools/grid_goal2027.sh does for its `start`. Tools/grid_option_small_accounts.sh chains seven of these.
#
# WALK-FORWARD (--walk-forward among the extra args; docs/plans/2026-11-02-goal2027-two-phase-walk-forward.md,
# "Option style cells"): the SAME recipe runs as a walk-forward CELL optwf-...-d<digest> through
# tools/run_option_style_wf.py (wf1/wf2/wf3 train 2020..2023/2024/2025, tested 2024/2025/2026, refit if it passes),
# on the stock grid's engine. The seed bundle must then be the word none: walk-forward folds are UNSEEDED (owner
# 2026-11-15; fold 1 is a cold start, each fold seeds only the next). Any other bundle is handed on and refused there
# with the reason. The walk-forward flags (--wf-*, --pass-*, --dry-run) and the optimize overrides share the extra
# args, e.g. phase A:
#   bash tools/option_style_job.sh long10k s3L10 none --fitness option_long_dd40_50 --estimates-source fmp \
#       --initial-capital 10000 --equity-cap 10000 --walk-forward --wf-defer-last-test --wf-data-end 2025-12-31 \
#       --wf-top-n 3 --wf-report-dir $BA2_HOME/reports/option_style_wf \
#       --pass-min-oos-return 0 --pass-max-dd-mult 2.5 --pass-max-oos-dd 35 --pass-min-folds 2
# Without --walk-forward the job is exactly the plain one above (same command, byte for byte).
set -u
STYLE="$1"; SUFFIX="$2"; BUNDLE="$3"; shift 3
WF=0                                   # --walk-forward among the extra args: a walk-forward cell (see above)
for a in "$@"; do [ "$a" = "--walk-forward" ] && { WF=1; break; }; done
SCREEN="${SCREEN:---screener-cap-band large}"
WHEEL_ARGS=(); WHEEL_NAME_TAG=""
PRESET=0
case " $SCREEN $* " in *" --screen-preset "*|*" --screen-preset="*) PRESET=1 ;; esac
case "${WHEEL_GENES:-default}" in
  0) ;;
  1) if [ "$PRESET" = 1 ]; then
       echo "WHEEL_GENES=1 refused: a fixed screen (--screen-preset) has no screener genes to add the wheel genes" \
            "to; drop the preset or WHEEL_GENES" >&2; exit 2
     fi
     WHEEL_ARGS=(--screener-wheel-genes); WHEEL_NAME_TAG="-whl" ;;
  default)                             # unset: ON (owner 2026-12-04), except a fixed screen, which has none to search
     if [ "$PRESET" = 1 ]; then
       echo "option_style_job.sh: WHEEL GENES SKIPPED for this job: its screen is FIXED (--screen-preset), so there are" \
            "no screener genes to add them to; the job runs exactly as before (set WHEEL_GENES=0 to silence this)" >&2
     else
       WHEEL_ARGS=(--screener-wheel-genes); WHEEL_NAME_TAG="-whl"
     fi ;;
  *) echo "WHEEL_GENES must be 0 or 1 (or unset = on), got '${WHEEL_GENES}'" >&2; exit 2 ;;
esac
REPO="${REPO:-/home/debian/ba2-grid/repo}"
cd "$REPO" || exit 1
PY="${PY:-/opt/ba2worker/ba2-venvs/test/bin/python}"
export BA2_HOME="${BA2_HOME:-/home/debian/ba2-grid/home}"
export DB_FILE=$BA2_HOME/test/dl_forecasting.db
export DATABASE_URL="sqlite:///$DB_FILE"
FMP_API_KEY="$($PY -c 'import sqlite3, sys
r = sqlite3.connect(sys.argv[1]).execute("SELECT value_str FROM appsetting WHERE key=?", ("FMP_API_KEY",)).fetchone()
print(r[0] if r and r[0] else "")' "$DB_FILE")"
[ -n "$FMP_API_KEY" ] || { echo "no FMP key in $DB_FILE" >&2; exit 1; }
export FMP_API_KEY
OPTION_HISTORY_SOURCE="${OPTION_HISTORY_SOURCE:-thetadata}"
case "$OPTION_HISTORY_SOURCE" in
  thetadata)    OPT_STORE_ARGS="--options-store thetadata"; OPT_NAME_TAG="" ;;
  alphavantage) OPT_STORE_ARGS="--options-store alphavantage --option-history-source alphavantage"
                OPT_NAME_TAG="-optalphavantage" ;;
  *) echo "OPTION_HISTORY_SOURCE must be thetadata or alphavantage, got '$OPTION_HISTORY_SOURCE'" >&2; exit 2 ;;
esac
export BACKTEST_OPTIONS_STORE=$OPTION_HISTORY_SOURCE BT_MAX_TASKS_PER_CHILD=32 PYTHONUNBUFFERED=1
export BA2_MAX_REMOTE_SLOTS="${BA2_MAX_REMOTE_SLOTS:-24}"
export PYTHONPATH=$REPO/packages/common:$REPO/packages/providers:$REPO/packages/experts:$REPO/testplatform/backend:$REPO/testplatform
# (a walk-forward cell checks the rate window itself, over its real span: through 2026 in phase B)
[ "$WF" = 1 ] || $PY tools/refresh_fred_cache.py --check-rate-window 2020-01-02 2025-12-31 || exit 1
CACHE=$BA2_HOME/common/cache
UFILE="${UFILE:-$REPO/tools/options_universe_stage2.txt}"
WORKER="${WORKER:-remote227}"
MC_OHLCV="${MC_OHLCV:-f0fe573aa4c92ca0f3a6cb88553c085f43b6dfe93b4994ab6c0a8d21e5db337a}"
MC_TA="${MC_TA:-e2ff85f617671c4b5ff8fde1e0375ecf7a4424b13ed9a12918c69df7624d1be4}"
SCREENER_STORE="${SCREENER_STORE:-metric_store_alpaca_20261022}"
SCREENER_PANEL="${SCREENER_PANEL:-03d21a4a2f176c69}"
# The iv-v1 snapshot per universe file, built on the Alpha Vantage store over 2020-01-02..2025-12-31 (see IV_GATES).
IV_PENDING=PENDING_IV_V1_BUILD
case "$(basename "$UFILE")" in
  options_universe_stage2.txt) IV_PINNED=8b6770e7d4eec4d86a897e98d26f69b16fa8930aecd38a3e95c73d33ab73cb12 ;;
  options_universe_nasdaq.txt) IV_PINNED=a8a4b845d1458ed78928cf135864ffbed96555a524988e83fe2fe532e79c71ec ;;
  options_universe_top100.txt) IV_PINNED=3fc56a2d20198c8c48d4e4514d2ace1c0838fd7a1a5492afe5e843ec6bb72260 ;;
  *)                           IV_PINNED="" ;;
esac
IV_PROFILE=""; IV_MANIFEST_ARG=""; IV_NAME_TAG=""; IV_ACCEPT_ARGS=()
case "${IV_GATES:-default}" in
  0) ;;
  1|default)
     if [ "$OPTION_HISTORY_SOURCE" = alphavantage ]; then
       IV_MANIFEST="${IV_MANIFEST:-$IV_PINNED}"
       if [ -z "$IV_MANIFEST" ]; then
         echo "option_style_job.sh: IV GATES REFUSED: no iv-v1 manifest is pinned for the universe file $UFILE;" \
              "set IV_MANIFEST=<digest> (built on the Alpha Vantage store over this list), or IV_GATES=0 for the" \
              "job without IV gates" >&2; exit 2
       fi
       if [ "$IV_MANIFEST" = "$IV_PENDING" ]; then
         echo "option_style_job.sh: IV GATES REFUSED: the iv-v1 manifest for $(basename "$UFILE") is not built yet" \
              "($IV_PENDING): build it on the Alpha Vantage store (tools/grid_option_small_accounts.sh, IV GATES)," \
              "then pin its digest here or pass IV_MANIFEST=<digest>; IV_GATES=0 runs the job without IV gates" >&2
         exit 2
       fi
       case "$IV_MANIFEST" in
         *[!0-9a-f]*) echo "option_style_job.sh: IV GATES REFUSED: IV_MANIFEST must be a 64-hex digest, got" \
                           "'$IV_MANIFEST'" >&2; exit 2 ;;
       esac
       [ "${#IV_MANIFEST}" = 64 ] || { echo "option_style_job.sh: IV GATES REFUSED: IV_MANIFEST must be a 64-hex" \
                                            "digest, got '$IV_MANIFEST'" >&2; exit 2; }
       IV_PROFILE=",iv-v1"; IV_MANIFEST_ARG=",iv-v1=$IV_MANIFEST"; IV_NAME_TAG="-iv"
       IV_ACCEPT_FILE="$REPO/tools/iv_quality_accept/$(basename "$UFILE")"
       if [ -z "${IV_QUALITY_ACCEPT:-}" ] && [ "$IV_MANIFEST" = "$IV_PINNED" ]; then
         [ -s "$IV_ACCEPT_FILE" ] || { echo "option_style_job.sh: IV GATES REFUSED: the pinned iv-v1 manifest for" \
             "$(basename "$UFILE") has no accept list $IV_ACCEPT_FILE; set IV_QUALITY_ACCEPT=SYM,... or none" >&2; exit 2; }
         IV_QUALITY_ACCEPT=$(tr -d '\r\n' < "$IV_ACCEPT_FILE")
       fi
       [ "${IV_QUALITY_ACCEPT:-}" = none ] && IV_QUALITY_ACCEPT=""
       if [ -n "${IV_QUALITY_ACCEPT:-}" ]; then
         case "$IV_QUALITY_ACCEPT" in
           *[!A-Z0-9.,/-]*|,*|*,|*,,*) echo "option_style_job.sh: IV GATES REFUSED: IV_QUALITY_ACCEPT must be"                 "SYM[,SYM...] (upper case, no spaces), got '$IV_QUALITY_ACCEPT'" >&2; exit 2 ;;
         esac
         IV_ACCEPT_ARGS=(--iv-quality-accept "$IV_QUALITY_ACCEPT")
       fi
     elif [ "${IV_GATES:-default}" = 1 ]; then
       echo "IV_GATES=1 refused: the iv-v1 gates are built on the Alpha Vantage store (owner 2026-11-15), and this" \
            "job reads OPTION_HISTORY_SOURCE=$OPTION_HISTORY_SOURCE; set OPTION_HISTORY_SOURCE=alphavantage or drop" \
            "IV_GATES" >&2; exit 2
     fi ;;
  *) echo "IV_GATES must be 0 or 1 (or unset/empty = on for an alphavantage job), got '${IV_GATES}'" >&2; exit 2 ;;
esac
if [ -n "${IV_QUALITY_ACCEPT:-}" ] && [ -z "$IV_PROFILE" ]; then
  echo "option_style_job.sh: IV_QUALITY_ACCEPT refused: this job runs without the iv-v1 gates (IV_GATES=0 or a"        "thetadata job), so there is no chain quality to accept; drop IV_QUALITY_ACCEPT" >&2; exit 2
fi
UNIVERSE=$(tr -d '\r' < "$UFILE" | sed 's/#.*//; s/[[:space:]]//g' | grep -v '^$' | paste -sd, -)
# Walk-forward: the driver goes in front of the very command below, the extra args move in front of its '--', and
# the seed bundle is dropped only when it is the word none (a real bundle reaches the driver, which refuses it).
SEED=(--seed-population "$BUNDLE")
WFRUN=()
if [ "$WF" = 1 ]; then
  WFRUN=($PY tools/run_option_style_wf.py "$@" --)
  [ "$BUNDLE" = none ] && SEED=()
  set --
fi
exec ${WFRUN[@]+"${WFRUN[@]}"} $PY testplatform/ba2test_launcher.py optimize --expert DeterministicScorer \
  --universe "$UNIVERSE" --strategy O_STYLE \
  --style-config $REPO/tools/option_styles.stage2.json --style "$STYLE" \
  --start 2020-01-02 --end 2025-12-31 --interval 1d \
  --population 200 --generations 30 --initial-capital 20000.0 --run-schedule daily \
  --name "optm-DeterministicScorer-O_STYLE-$STYLE-$SUFFIX$OPT_NAME_TAG$WHEEL_NAME_TAG$IV_NAME_TAG" \
  --parallel 0 --worker "$WORKER" --seed 42 --elitism-percent 10.0 \
  $OPT_STORE_ARGS --option-spread-model pow-2026-09-22 \
  --fitness option_car_target_soft30 --early-stop 5 --early-stop-min-rel 0.01 --mutation-prob 0.3 \
  --ohlcv-history-source alpaca --profit-cap-pct 2000.0 --profit-share-cap-pct 25.0 \
  --option-size-within-fill-volume --equity-cap 20000 --benchmark-regime-gates \
  --market-condition-profile ohlcv-v1,ta-structure-v1$IV_PROFILE \
  --market-condition-manifest "ohlcv-v1=$MC_OHLCV,ta-structure-v1=$MC_TA$IV_MANIFEST_ARG"   ${IV_ACCEPT_ARGS[@]+"${IV_ACCEPT_ARGS[@]}"} \
  --screener --screener-store $CACHE/screener/$SCREENER_STORE \
  --screener-panel $CACHE/screener/daily_panel/$SCREENER_PANEL $SCREEN ${WHEEL_ARGS[@]+"${WHEEL_ARGS[@]}"} \
  --screener-universe-file "$UFILE" --screener-cadence-days 7 \
  ${SEED[@]+"${SEED[@]}"} "$@"
