#!/usr/bin/env bash
# Small-account option grid: stage-2 style jobs at $10k, $20k and $50k, run one after the other on the grid host.
# PREPARED 2026-11-11 (owner decisions 2026-11-11), NOT LAUNCHED: needs the owner's go.
#
#   bash tools/grid_option_small_accounts.sh            (detached: systemd-run --unit ba2-s3small ... bash <this file>)
#
# One job per step, each through tools/option_style_job.sh (the recipe is pinned there; host paths, worker name,
# digests are its environment variables):
#   1. $10k  long10k      s3L10   bundle_jobL10.json     --fitness option_long_dd40_50   redo of job L10 (opt 44)
#   2. $20k  premium_stop s3P20   bundle_jobPstop.json   (default fitness soft30)
#   3. $20k  mid_share    s3A20   bundle_jobAshare.json  (default fitness soft30)
#   4. $20k  long         s3C20   bundle_jobC.json       --fitness option_long           redo of job C (opt 43)
#   5. $10k  burst10k     s3B10   bundle_jobBurst.json   --fitness option_long_dd40_50   new (owner idea 2026-11-12)
#   6. $50k  wheel50k_ndx s3N50   bundle_jobNdx.json     (default fitness soft30)        new (owner 2026-11-12);
#            UFILE=tools/options_universe_nasdaq.txt SCREEN="--screen-preset ndx30"
#   7. $10k  cheap10k     s3W10   bundle_jobCheap.json   (default fitness soft30)        new (owner 2026-11-13);
#            SCREEN="--screen-preset cheap50" (the stage-2 list, large caps priced $10..$50 at each scan)
# EVERY job reads the ALPHA VANTAGE option store (owner 2026-11-12, "Use alpha for opt data"): OPTION_HISTORY_SOURCE=
# alphavantage gives each job `--options-store alphavantage --option-history-source alphavantage` and the name suffix
# -optalphavantage (optm-DeterministicScorer-O_STYLE-<style>-<suffix>-optalphavantage). A NEW RESULT FAMILY: not
# comparable with any ThetaData run (stage 1, stage 2, the 2026-11-05..09 small-account runs); the stage-1 seeds were
# optimised on ThetaData and are starting points only (docs/REPRODUCE-BACKTESTS.md 6.3).
# Differences from the 2026-11-05..08 stage-2 jobs (A, P, P50k, C, L10):
#   - the option store (above);
#   - the 1-contract floor is OFF (TEST >= 0187): those jobs still carried it;
#   - a capped run that gives back the whole cap is stopped and scored as wiped out (TEST >= 0200,
#     account_wiped_out_reason = equity_cap_drawdown): results before and after are not comparable;
#   - premium_stop (owner 2026-11-11): the premium-based loss exit is ALWAYS ON for WHEEL/CSP/RS/JL (level still
#     searched, 0.5x..2x the credit); the wheel entry is always on with a capital-share gene 30..60%; every other
#     member 10..60% (O_CC / O_PP included, enforced where their stock is sized: ba2_common 2026.11.00051);
#   - mid_share = mid + a 10..60% structure_share gene on every member;
#   - burst10k (owner idea 2026-11-12, added as job 5 the same day): O_LC > O_BULLCS at 7..25 DTE (never below 7),
#     3..5% per structure, take-profit 60..200% / loss exit 30..70% of the premium / time stop 3..7 days ALWAYS ON
#     (levels searched), at most 10 structures; the $10k flags of job 1;
#   - wheel50k_ndx (owner 2026-11-12, job 6): premium_stop reduced to WHEEL > CSP (same mandatory loss exit, same
#     always-on wheel entry and 30..60% wheel share, a 10..60% CSP share), $50k, the 30 largest names by market cap of
#     the 201 NASDAQ-listed large caps of tools/options_universe_nasdaq.txt (a Nasdaq-100 PROXY; caveats in its header);
#   - cheap10k (owner 2026-11-13, job 7): the wheel at $10k. WHEEL > CSP (wheel50k_ndx's members verbatim) > BULLPS
#     (premium_stop's) > LC (long10k's DTE, a 20..80% share), per-instrument cap 50..100 and deployment 50..100 so one
#     $50 put ($5,000 = 50% of $10k) always fits and two fit at the top; the stage-2 list under the FIXED screen
#     --screen-preset cheap50 (the xl floors + a $50 share-price CEILING evaluated at each weekly scan on the price
#     knowable then, the 50 largest by market cap that pass); the $10k flags without job 1's long-book fitness.
#
# PRE-LAUNCH CHECKLIST (do not skip):
#   1. $REPO is DETACHED at the dev commit that carries the points above (TEST >= 0200, ba2_common >= 00051) and
#      the fleet worker is on the same commit (the master's pre-flight syncs it; check GET /version).
#   2. No other master uses the fleet worker on another TEST version: the goal2027 grid must have ended or be on
#      this same commit, otherwise the worker re-syncs back and forth.
#   3. The Alpha Vantage download is COMPLETE for both universes, 2020-01-02..2025-12-31 (on 2026-11-12 the owner-PC
#      download of the 856-name owner universe was at symbol 247, about 12 more days at 62 calls/min). Jobs 1-5 read
#      tools/options_universe_stage2.txt (750 names, all in the owner universe). Job 6 reads
#      tools/options_universe_nasdaq.txt: 191 names are in the owner universe, the other ten (ADBE ADP ATVI CDNS CHTR
#      INTU ISRG REGN SNPS VRTX, tools/options_universe_nasdaq_av_extra.txt) are downloaded SEPARATELY into the same
#      store, with a share of the key's 75 calls/min while the main download runs (the budget file keeps the sum under
#      --key-limit 75):
#        python tools/download_av_option_chains.py --symbols-file tools/options_universe_nasdaq_av_extra.txt \
#            --start 2020-01-01 --db ~/Documents/ba2/test/dl_forecasting.db --calls-per-minute 13 \
#            --report av_options_nasdaq_extra_report.json
#      Check (read-only, no network; exit 0 = complete, 3 = sessions still owed, the names listed):
#        python tools/download_av_option_chains.py --symbols-file <universe file> --start 2020-01-02 --end 2025-12-31 \
#            --require-complete --db <the test DB>
#      This chain runs that check on the grid host before jobs 1-5, before job 6 and before job 7 (the stage-2 list
#      again), and SKIPS a job whose universe is incomplete (reason in the status file). `ba2-test prewarm
#      --option-history-source alphavantage ...` prints the same coverage as a report.
#      (tools/option_universe_preflight.py reads only the ThetaData tree: not this check.)
#   4. The AV store is on the grid host, in the cache the master and the worker share ($BA2_HOME/common/cache/
#      AlphaVantageOptionsProvider/): from the machine holding the complete store,
#        ba2-test sync-cache --worker remote227 --ohlcv-history-source alpaca
#      (it copies every missing file and PRUNES worker files that machine's cache does not list; check the drift first,
#      docs/REPRODUCE-BACKTESTS.md 5.4 / 5.8). Then the host-local shared arrays of the AV store, run TWICE per
#      universe on the grid host (the second run must report 0 built):
#        python tools/build_shared_arrays.py --options-store alphavantage --universe-file tools/options_universe_stage2.txt \
#            --ohlcv-provider AlpacaHistoryOHLCVProvider --interval 1d --start 2020-01-02 --end 2025-12-31 --jobs 4
#        python tools/build_shared_arrays.py --options-store alphavantage --universe-file tools/options_universe_nasdaq.txt \
#            --ohlcv-provider AlpacaHistoryOHLCVProvider --interval 1d --start 2020-01-02 --end 2025-12-31 --jobs 4
#   5. The seed bundles are in $GRID_DIR: build them from the test DB with tools/build_style_seed_bundle.py
#      (docs/REPRODUCE-BACKTESTS.md 5.7) and upload them (jobL10 jobPstop jobAshare jobC jobBurst jobNdx jobCheap).
#   6. Every job passes its seed check first (writes nothing), with the chain's environment -- IV gates ON, as the job
#      will run (the check assembles the seeds against the job's real gene space, iv-v1 genes included, and reads the
#      pinned manifests): so run it only AFTER the iv-v1 digests are pinned and prepare-host ran on this host (IV GATES
#      below). While a pin is PENDING_IV_V1_BUILD the check exits 2 (IV GATES REFUSED), as the job would; IV_GATES=0
#      checks a different gene space (no iv genes), so it does not stand in for it. The bundles (built from stage-1
#      sources, which carry no iv gene) need NO rebuild: a seeded member's iv gate starts OFF at its authored threshold
#      (the policy's own cond:*-market-* fill for jobL10/jobC/jobBurst, the launcher's iv-v1 seed fill for the others).
#        OPTION_HISTORY_SOURCE=alphavantage bash tools/option_style_job.sh <style> <suffix> <bundle> [the job's extra args] \
#            --seed-check-only
#      (job 6 also with its UFILE / SCREEN environment as below; its `--print-universe` dry run with the same arguments
#      shows the restriction resolved against the screener panel: a listed name the panel cannot select refuses).
#      Job 7 with its SCREEN, e.g.
#        OPTION_HISTORY_SOURCE=alphavantage SCREEN="--screen-preset cheap50" bash tools/option_style_job.sh cheap10k s3W10 \
#            bundle_jobCheap.json --estimates-source fmp --initial-capital 10000 --equity-cap 10000 --seed-check-only
#      and its `--print-universe` dry run (same arguments) shows how many listed names the $10..$50 screen can ever select.
# Every job continues after a failed one (the exit codes are appended to $GRID_DIR/s3chain_small.status).
#
# WALK-FORWARD (owner 2026-11-15; docs/plans/2026-11-02-goal2027-two-phase-walk-forward.md, "Option style cells"):
#   WF_ARGS="--walk-forward --wf-defer-last-test --wf-data-end 2025-12-31 --wf-top-n 3 --wf-report-dir <dir>
#            --pass-min-oos-return 0 --pass-max-dd-mult 2.5 --pass-max-oos-dd 35 --pass-min-folds 2"
#       bash tools/grid_option_small_accounts.sh                (one environment assignment, one line or quoted)
# runs every job as a walk-forward CELL (option_style_job.sh --walk-forward): the seed bundle of every job is the
# word none (walk-forward folds are UNSEEDED: no stage-1 seeds, no bundle files needed), WF_ARGS (no spaces inside
# a value) go after each job's own flags, and the logs and the status file carry -wf (s3L10-wf_run.log,
# s3chain_small-wf.status), so a plain chain's files are never overwritten. Each job first runs its own --dry-run as a
# PREFLIGHT (a style or universe file missing from this checkout, a refused flag, the holdout rail, a changed data
# identity): a refusal is recorded with the driver's reason and that job is skipped. The status line of a job records
# its cell VERDICT (PASS / FAIL / PENDING / ERROR). Jobs 6 and 7 (fixed screens, --screen-preset) are NOT launched in
# this mode, by OWNER DECISION: the driver itself accepts a fixed screen since fix/audit-bt (its out-of-sample re-run
# recomputes the preset's universe), but those two jobs stay out of the walk-forward chain; run one by hand as
# option_style_job.sh ... --walk-forward to test it. The chain prints which mode it runs in at start: an exported
# WF_ARGS left in the environment turns the plain chain into walk-forward.
# Phase B (January 2027, after _OPTION_HOLDOUT_START moved): the same WF_ARGS without --wf-data-end, with
# AV_END=2026-12-31 so the Alpha Vantage completeness check covers the 2026 test year, and the 2026 panel and
# manifests in the job environment (SCREENER_PANEL, MC_OHLCV, MC_TA, SCREENER_STORE).
# Without WF_ARGS the chain launches the same job-script commands as the plain chain before WF_ARGS existed (byte for
# byte); what each job then runs also follows option_style_job.sh's default-on switches (WHEEL_GENES, and IV_GATES on
# this AV chain): WHEEL_GENES=0 IV_GATES=0 give the optimize commands of before 2026-12-04, byte for byte.
#
# IV GATES (owner 2026-11-15; docs/plans/2026-11-15-option-iv-conditions.md): every job of this chain reads the AV
# store, so option_style_job.sh adds the iv-v1 profile (IV30/RV20 and IV30/IV60 gates, searched per member) with the
# iv-v1 manifest pinned there per universe file, and tags the names -iv. Pinned 2026-12-07 (stage2 8b6770e7...,
# nasdaq a8a4b845..., top100 3fc56a2d...; AV store 2020-01-02..2025-12-31), each with its chain-quality accept list
# tools/iv_quality_accept/<universe file> (owner 2026-12-07: accept every breaching name; IV_QUALITY_ACCEPT overrides,
# none accepts nothing). A pin set back to the placeholder PENDING_IV_V1_BUILD makes EVERY job REFUSE (exit 2; in
# walk-forward mode its preflight records the refusal) rather than run without the gates. IV_GATES=0 in the chain's
# environment runs the chain as before, byte for
# byte. IV_MANIFEST=<digest> in the chain's environment overrides the pin of EVERY job (job 6's NASDAQ list
# included): use it only where all launched jobs read one list (the walk-forward chain: jobs 1-5, the stage-2 list).
# Build the snapshot on the machine holding the COMPLETE AV store (checklist 3), from the repo root with the test venv,
# per universe (the plan reads the AV tree read-only; iv-v1 refuses --gap-fill; ~1.5-2 h per 800 names, one builder):
#   python tools/warm_market_conditions.py plan --profile iv-v1 --option-source alphavantage \
#       --universe-file tools/options_universe_stage2.txt --start 2020-01-02 --end 2025-12-31 \
#       --ohlcv-history-source alpaca --out iv_plan_stage2.json
#   python tools/warm_market_conditions.py build --plan iv_plan_stage2.json --cache-only --concurrency 1 \
#       --ohlcv-history-source alpaca --print-digest                      (stdout: the digest; the report on stderr)
#   python tools/warm_market_conditions.py verify --manifest <stage2 digest> --ohlcv-history-source alpaca
#   python tools/warm_market_conditions.py plan --profile iv-v1 --option-source alphavantage \
#       --universe-file tools/options_universe_nasdaq.txt --start 2020-01-02 --end 2025-12-31 \
#       --ohlcv-history-source alpaca --out iv_plan_nasdaq.json
#   python tools/warm_market_conditions.py build --plan iv_plan_nasdaq.json --cache-only --concurrency 1 \
#       --ohlcv-history-source alpaca --print-digest
#   python tools/warm_market_conditions.py verify --manifest <nasdaq digest> --ohlcv-history-source alpaca
# (verify also judges chain quality: a symbol whose IV30/IV60 is unknown > 20 sessions running or > 40% of its
# trading sessions refuses, overridable only by name with --iv-accept-symbols; a name with no chain at all blocks the
# build unless --allow-exclusions records it. Each such name is an owner decision, not a default.)
# An acceptance at verify does NOT carry to the jobs: the launcher re-judges chain quality over each run's own window
# (every walk-forward fold's training window, each deferred test) and refuses unless the optimize command accepts the
# symbol. Pass the accepted names as IV_QUALITY_ACCEPT=SYM[,SYM...] in the chain's environment (option_style_job.sh ->
# --iv-quality-accept, carried into every fold and deferred test). A fold window can breach where the whole 2020-2025
# window passed verify (a run concentrated in fewer sessions), and the walk-forward PREFLIGHT (--dry-run) does not read
# the snapshot, so it cannot catch that: such a cell stops at that fold's launch with the symbol named.
# Pin the two digests in tools/option_style_job.sh (the IV_PINNED lines), commit, then copy the store to the grid host
# (`ba2-test sync-cache --worker remote227 ...`, checklist 4) and on the grid host's master AND every worker:
#   python tools/warm_market_conditions.py prepare-host --manifest <stage2 digest> --jobs 4 --ohlcv-history-source alpaca
#   python tools/warm_market_conditions.py prepare-host --manifest <nasdaq digest> --jobs 4 --ohlcv-history-source alpaca
# Phase B (walk-forward, 2026 test year): the deferred tests read the CURRENT command's manifests, so build the
# stage-2 snapshot again with --end 2026-12-31 once the AV store holds every 2026 session (the local store stops
# around 2026-05-14: download through 2026-12-31 first, AV_END=2026-12-31 checks it) and pass it as IV_MANIFEST next
# to the 2026 MC_OHLCV / MC_TA. Under --wf-defer-last-test the manifest is masked in the cell name, so phase B
# resumes phase A's cells; the profile list is not masked (a cell with the gates never resumes one without them).
REPO="${REPO:-/home/debian/ba2-grid/repo}"
GRID_DIR="${GRID_DIR:-/home/debian/ba2-grid}"
JOB="$REPO/tools/option_style_job.sh"
cd "$GRID_DIR" || exit 1
B="$GRID_DIR"
export OPTION_HISTORY_SOURCE=alphavantage            # owner 2026-11-12: every job of this chain reads the AV store
WF_ARGS="${WF_ARGS:-}"                                # empty: the plain chain; else every job is a walk-forward cell
WFT=""
if [ -n "$WF_ARGS" ]; then
    case " $WF_ARGS " in
        *" --walk-forward "*) WFT=-wf ;;
        *) echo "WF_ARGS must contain --walk-forward, got: $WF_ARGS" >&2; exit 2 ;;
    esac
fi
AV_END="${AV_END:-2025-12-31}"                        # last day the AV completeness check requires
if [ -n "$WF_ARGS" ]; then
    echo "grid_option_small_accounts.sh: WALK-FORWARD mode, because WF_ARGS is set ($WF_ARGS): jobs 1-5 run as unseeded walk-forward cells after a dry-run preflight each, jobs 6-7 are skipped (owner decision); status in $GRID_DIR/s3chain_small-wf.status"
else
    echo "grid_option_small_accounts.sh: PLAIN mode, because WF_ARGS is empty or unset: seven seeded optimize jobs; status in $GRID_DIR/s3chain_small.status"
fi

# av_complete <universe file> <tag>: exit 0 when the AV store holds every session of 2020-01-02..2025-12-31 for every
# listed name (read-only, no network), with the job script's own host defaults; the log names what is owed.
av_complete() {
    local home="${BA2_HOME:-/home/debian/ba2-grid/home}"
    (cd "$REPO" && BA2_HOME="$home" \
        PYTHONPATH="$REPO/packages/common:$REPO/packages/providers:$REPO/packages/experts:$REPO/testplatform/backend:$REPO/testplatform" \
        "${PY:-/opt/ba2worker/ba2-venvs/test/bin/python}" tools/download_av_option_chains.py --symbols-file "$1" \
        --start 2020-01-02 --end "$AV_END" --require-complete --db "$home/test/dl_forecasting.db") > "$2_avcheck.log" 2>&1
}

# run_job <tag> <log> <bundle file> <style> <suffix> [optimize args]: one chain job.
#   plain:         bash $JOB <style> <suffix> $B/<bundle file> [args] > <log>_run.log; status "job<tag> exit N <date>"
#   walk-forward:  only after its preflight passed (wf_preflight); bundle none, WF_ARGS last, <log>-wf_run.log; the
#                  status line records the exit AND the cell VERDICT (PASS/FAIL/PENDING/ERROR) the driver printed
run_job() {
    local tag=$1 log=$2 bfile=$3
    shift 3
    if [ -z "$WF_ARGS" ]; then
        bash "$JOB" "$1" "$2" "$B/$bfile" "${@:3}" > "${log}_run.log" 2>&1
        echo "job$tag exit $? $(date -Is)" >> s3chain_small.status
        return
    fi
    case "$WF_PREFLIGHT_OK" in *" $tag "*) ;; *) return ;; esac
    bash "$JOB" "$1" "$2" none "${@:3}" $WF_ARGS > "${log}-wf_run.log" 2>&1
    local rc=$?
    local verdict
    verdict=$(grep -E '^VERDICT ' "${log}-wf_run.log" | tail -1 | cut -d' ' -f2)
    echo "job$tag exit $rc verdict ${verdict:-NONE (the job stopped before its cell ran: see ${log}-wf_run.log)} $(date -Is)" >> s3chain_small-wf.status
}

# wf_preflight <same arguments as run_job>: walk-forward mode only. The job's own dry run (style and universe file
# present, flags, holdout rail, data identity; it writes nothing). A refusal is recorded with the driver's reason and
# the job is not launched; a pass puts its tag in WF_PREFLIGHT_OK.
WF_PREFLIGHT_OK=" "
wf_preflight() {
    local tag=$1 log=$2
    shift 3
    bash "$JOB" "$1" "$2" none "${@:3}" $WF_ARGS --dry-run > "${log}-wf_preflight.log" 2>&1 && {
        WF_PREFLIGHT_OK="$WF_PREFLIGHT_OK$tag "
        return 0
    }
    local rc=$?
    echo "job$tag REFUSED by the walk-forward preflight (exit $rc): $(grep -E 'error:|REFUSED|refused|run_option_style_wf.py:' "${log}-wf_preflight.log" | tail -1) (see ${log}-wf_preflight.log) $(date -Is)" >> s3chain_small-wf.status
    return 1
}

# jobs 1-5 (the stage-2 universe), each as "<function> <tag> <log> <bundle file> <style> <suffix> [optimize args]".
stage2_jobs() {
    # 1. $10k: long calls / call spreads / convex / LEAPS. Redo of job L10 (opt 44).
    "$1" L10 s3L10 bundle_jobL10.json long10k s3L10 --fitness option_long_dd40_50 --estimates-source fmp \
        --initial-capital 10000 --equity-cap 10000
    # 2. $20k: premium with the wheel first (WHEEL > CSP > BULLPS > JL > RS > CC > PP > IC), style premium_stop.
    "$1" P20 s3P20 bundle_jobPstop.json premium_stop s3P20 --estimates-source fmp
    # 3. $20k: mid-term mix (STRG/STRD > BULLCS > BF > LC), style mid_share.
    "$1" A20 s3A20 bundle_jobAshare.json mid_share s3A20 --estimates-source fmp
    # 4. $20k: long-dated (CBS > LEAP > PMCC > CONVEX). Redo of job C (opt 43).
    "$1" C20 s3C20 bundle_jobC.json long s3C20 --fitness option_long --estimates-source fmp
    # 5. $10k: momentum burst (LC > BULLCS, short-dated, exits always on), style burst10k. Same account flags as job 1.
    "$1" B10 s3B10 bundle_jobBurst.json burst10k s3B10 --fitness option_long_dd40_50 --estimates-source fmp \
        --initial-capital 10000 --equity-cap 10000
}

STAGE2="$REPO/tools/options_universe_stage2.txt"
[ -n "$WF_ARGS" ] && stage2_jobs wf_preflight
if av_complete "$STAGE2" s3stage2; then
    stage2_jobs run_job
else
    rc=$?
    if [ -z "$WF_ARGS" ]; then
        echo "jobs L10 P20 A20 C20 B10 SKIPPED: AV store incomplete for options_universe_stage2.txt, check exit $rc (see s3stage2_avcheck.log) $(date -Is)" >> s3chain_small.status
    elif [ "$rc" = 3 ]; then
        echo "jobs L10 P20 A20 C20 B10 SKIPPED: AV store incomplete for options_universe_stage2.txt through $AV_END (check exit 3, see s3stage2_avcheck.log) $(date -Is)" >> s3chain_small-wf.status
    else
        echo "jobs L10 P20 A20 C20 B10 SKIPPED: the AV completeness check itself FAILED (exit $rc, see s3stage2_avcheck.log; exit 2 = a checkout without download_av_option_chains.py --require-complete: merge feat/premium-mandatory-loss-exit first) -- not a verdict on the store $(date -Is)" >> s3chain_small-wf.status
    fi
fi

# 6. $50k: the wheel family (WHEEL > CSP, covered calls only after an assignment) on the 30 largest NASDAQ-listed
#    names, style wheel50k_ndx (owner 2026-11-12). The screen is FIXED (--screen-preset ndx30: the 30 largest by
#    market cap at each scan, no screener genes) and restricted to tools/options_universe_nasdaq.txt; default fitness.
#    GUARD: the AV store must hold the whole list, the ten names downloaded separately included (checklist 3).
NDX="$REPO/tools/options_universe_nasdaq.txt"
if [ -n "$WF_ARGS" ]; then
    echo "jobN50 SKIPPED in walk-forward mode: owner decision, the fixed-screen jobs (--screen-preset ndx30) stay out of the walk-forward chain (run it by hand with --walk-forward to test it) $(date -Is)" >> s3chain_small${WFT}.status
elif av_complete "$NDX" s3N50; then
    UFILE="$NDX" SCREEN="--screen-preset ndx30" bash "$JOB" wheel50k_ndx s3N50 "$B/bundle_jobNdx.json" \
        --estimates-source fmp --initial-capital 50000 --equity-cap 50000 > s3N50_run.log 2>&1
    echo "jobN50 exit $? $(date -Is)" >> s3chain_small${WFT}.status
else
    echo "jobN50 SKIPPED: AV store incomplete for options_universe_nasdaq.txt, check exit $? (see s3N50_avcheck.log) $(date -Is)" >> s3chain_small${WFT}.status
fi

# 7. $10k: the wheel family on CHEAP large caps (WHEEL > CSP > BULLPS > LC), style cheap10k (owner 2026-11-13). A $10k
#    account cannot secure one put on a $170 stock ($17,000); the FIXED screen --screen-preset cheap50 keeps, at each
#    weekly scan, the 50 largest of the stage-2 names priced $10..$50 on that scan's price (point in time, as-traded
#    basis: the panel's split factor), so one contract reserves at most about $5,000. Default fitness (the premium
#    family's soft30, as jobs 2 and 6). Same universe as jobs 1-5, re-checked here because job 6 ran in between.
if [ -n "$WF_ARGS" ]; then
    echo "jobW10 SKIPPED in walk-forward mode: owner decision, the fixed-screen jobs (--screen-preset cheap50) stay out of the walk-forward chain (run it by hand with --walk-forward to test it) $(date -Is)" >> s3chain_small${WFT}.status
elif av_complete "$STAGE2" s3W10; then
    SCREEN="--screen-preset cheap50" bash "$JOB" cheap10k s3W10 "$B/bundle_jobCheap.json" \
        --estimates-source fmp --initial-capital 10000 --equity-cap 10000 > s3W10_run.log 2>&1
    echo "jobW10 exit $? $(date -Is)" >> s3chain_small${WFT}.status
else
    echo "jobW10 SKIPPED: AV store incomplete for options_universe_stage2.txt, check exit $? (see s3W10_avcheck.log) $(date -Is)" >> s3chain_small${WFT}.status
fi
