#!/usr/bin/env bash
# Small-account option grid: stage-2 style jobs at $10k and $20k, run one after the other on the grid host.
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
# Differences from the 2026-11-05..08 stage-2 jobs (A, P, P50k, C, L10):
#   - the 1-contract floor is OFF (TEST >= 0187): those jobs still carried it;
#   - a capped run that gives back the whole cap is stopped and scored as wiped out (TEST >= 0199,
#     account_wiped_out_reason = equity_cap_drawdown): results before and after are not comparable;
#   - premium_stop (owner 2026-11-11): the premium-based loss exit is ALWAYS ON for WHEEL/CSP/RS/JL (level still
#     searched, 0.5x..2x the credit); the wheel entry is always on with a capital-share gene 30..60%; every other
#     member 10..60% (O_CC / O_PP included, enforced where their stock is sized: ba2_common 2026.11.00050);
#   - mid_share = mid + a 10..60% structure_share gene on every member;
#   - burst10k (owner idea 2026-11-12, added as job 5 the same day): O_LC > O_BULLCS at 7..25 DTE (never below 7),
#     3..5% per structure, take-profit 60..200% / loss exit 30..70% of the premium / time stop 3..7 days ALWAYS ON
#     (levels searched), at most 10 structures; the $10k flags of job 1.
#
# PRE-LAUNCH CHECKLIST (do not skip):
#   1. $REPO is DETACHED at the dev commit that carries the points above (TEST >= 0199, ba2_common >= 00050) and
#      the fleet worker is on the same commit (the master's pre-flight syncs it; check GET /version).
#   2. No other master uses the fleet worker on another TEST version: the goal2027 grid must have ended or be on
#      this same commit, otherwise the worker re-syncs back and forth.
#   3. The seed bundles are in $GRID_DIR: build them from the test DB with tools/build_style_seed_bundle.py
#      (docs/REPRODUCE-BACKTESTS.md 5.4) and upload them.
#   4. Every job passes its seed check first (writes nothing):
#        bash tools/option_style_job.sh <style> <suffix> <bundle> [the job's extra args] --seed-check-only
# Every job continues after a failed one (the exit codes are appended to $GRID_DIR/s3chain_small.status).
REPO="${REPO:-/home/debian/ba2-grid/repo}"
GRID_DIR="${GRID_DIR:-/home/debian/ba2-grid}"
JOB="$REPO/tools/option_style_job.sh"
cd "$GRID_DIR" || exit 1
B="$GRID_DIR"

# 1. $10k: long calls / call spreads / convex / LEAPS. Redo of job L10 (opt 44).
bash "$JOB" long10k s3L10 "$B/bundle_jobL10.json" --fitness option_long_dd40_50 --estimates-source fmp \
    --initial-capital 10000 --equity-cap 10000 > s3L10_run.log 2>&1
echo "jobL10 exit $? $(date -Is)" >> s3chain_small.status

# 2. $20k: premium with the wheel first (WHEEL > CSP > BULLPS > JL > RS > CC > PP > IC), style premium_stop.
bash "$JOB" premium_stop s3P20 "$B/bundle_jobPstop.json" --estimates-source fmp > s3P20_run.log 2>&1
echo "jobP20 exit $? $(date -Is)" >> s3chain_small.status

# 3. $20k: mid-term mix (STRG/STRD > BULLCS > BF > LC), style mid_share.
bash "$JOB" mid_share s3A20 "$B/bundle_jobAshare.json" --estimates-source fmp > s3A20_run.log 2>&1
echo "jobA20 exit $? $(date -Is)" >> s3chain_small.status

# 4. $20k: long-dated (CBS > LEAP > PMCC > CONVEX). Redo of job C (opt 43).
bash "$JOB" long s3C20 "$B/bundle_jobC.json" --fitness option_long --estimates-source fmp > s3C20_run.log 2>&1
echo "jobC20 exit $? $(date -Is)" >> s3chain_small.status

# 5. $10k: momentum burst (LC > BULLCS, short-dated, exits always on), style burst10k. Same account flags as job 1.
bash "$JOB" burst10k s3B10 "$B/bundle_jobBurst.json" --fitness option_long_dd40_50 --estimates-source fmp \
    --initial-capital 10000 --equity-cap 10000 > s3B10_run.log 2>&1
echo "jobB10 exit $? $(date -Is)" >> s3chain_small.status
