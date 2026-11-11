"""Map StrategyOptimization.fitness_metric -> a scalar from the BACKTEST results dict.

GA is maximize-only (FitnessMax weights=(1.0,)), so max_drawdown is negated.
0-trade configs return a sentinel LARGE-NEGATIVE fitness distinct from the 0.0
exception fallback in GeneticOptimizer.optimize (genetic.py: the evaluate wrapper
returns (0.0,) when fitness_function raises). Keeping the no-trade sentinel
distinct from 0.0 means a no-trade config is never confused with a crashed trial,
and is always worse than any real config.

The results-dict keys are those produced by the Phase-2 daily backtest runner
(results.build_results / _compute_metrics) which are byte-compatible with
_convert_bt_results: total_trades, sharpe_ratio, total_return, profit_factor,
win_rate, sortino_ratio, calmar_ratio, sqn, max_drawdown (all confirmed present).
"""
import math
from datetime import date, datetime, timezone
import os as _os
from typing import Any, Optional

# Distinct from 0.0 (the exception fallback) so a no-trade config is never
# confused with a crashed trial, and is always worse than any real config.
ZERO_TRADE_SENTINEL = -1.0e9

# consistent_annual_return: returned when avg_trades_per_year is genuinely UNDERIVABLE (no
# avg_trades_per_year key AND no equity-curve-derivable years) — a data problem, not a thin-trading
# config (those are now scored via a proportional ramp, not disqualified; see _consistent_annual_return).
# Distinct from ZERO_TRADE_SENTINEL so it's distinguishable from a no-trade config in logs/all_results,
# and (deliberately) ranks ABOVE a no-trade config. Both are always worse than any real fitness.
LOW_TRADE_SENTINEL = -1.0e8

# A trial whose account hit net_liquidating_value <= 0 (results["account_wiped_out"], set by
# BacktestAccount.snapshot_equity / DailyBacktestEngine.run — the sim stops the moment this
# happens, since real capital can't go negative). Blowing up the account is a WORSE outcome
# than never having traded at all, so this must rank BELOW ZERO_TRADE_SENTINEL, not just
# alongside it.
WIPED_OUT_SENTINEL = -2.0e9

# A trial whose WORKER WEDGED. The local pool's stall guard saw no completion for
# BT_LOCAL_STALL_TIMEOUT_S (default 5400s) and now ABANDONS that individual instead of failing the
# whole job (2026-09-21: one wedged genome killed a 16-job matrix and cost 7.5h of downtime).
# Distinct from every sentinel above so the frequency is COUNTABLE in all_results -- the operator
# asked to see how often it happens -- and ranked BELOW WIPED_OUT_SENTINEL because it is the only
# value here that is not a measurement of the genome at all, and the documented invariant is that
# a real outcome outranks a non-measurement:
#   STALLED_SENTINEL < WIPED_OUT_SENTINEL < ZERO_TRADE_SENTINEL < LOW_TRADE_SENTINEL < 0
STALLED_SENTINEL = -3.0e9


def is_measured_result(result: Any) -> bool:
    """True when a trial/checkpoint record carries a REAL measurement of its genome.

    ONE predicate, used by BOTH the count that decides the run's final status and the Top-N
    ranking that decides what to export (2026-09-21 recheck, H2). They disagreed: the count only
    tested ``status``, but the patch immediately before this one wrote the sentinel WITHOUT a
    status field, so an old-format stalled record counted as a measurement, ``_final_status``
    reported ``completed``, finalization cleared an all-stalled checkpoint and the matrix skipped
    the job -- while Top-N correctly excluded the same record. Two tests, two answers, one record.

    Both markers are recognised, and an ordinary historical record (a numeric fitness and no
    status at all) stays measured, which is what the older checkpoints contain.

    A MISSING or non-numeric fitness is NOT a measurement (2026-09-21 recheck, H5): it cannot be
    ranked, and treating it as one made the ranking helper raise while formatting its dedup key.
    Deciding it here keeps that decision in one place instead of in an exception handler.
    """
    if not isinstance(result, dict):
        return False
    if result.get("status") == "stalled":
        return False
    fitness = result.get("fitness")
    if not isinstance(fitness, (int, float)) or isinstance(fitness, bool):
        return False
    try:
        return math.isfinite(fitness) and fitness != STALLED_SENTINEL
    except OverflowError:
        return False

# --- consistent_annual_return metric constants -------------------------------------------------
# Goal: ~30% return EVERY year — not 50% one year / 10% the next.
_CAR_MIN_TRADES_PER_YEAR = 30.0   # trade_gate ramp target: full credit at/above this, linear below
# These two are the DEFAULT trade-frequency objective, applied to every expert that does not
# state its own. An expert whose natural cadence differs can override BOTH per run by declaring
# ``car_min_trades_per_year`` / ``car_hard_min_trades_per_year`` as class attributes; the backtest
# handler resolves them and puts them in ``results``, and the reader below prefers them. That keeps
# a new expert's objective from silently re-scaling every existing result -- changing these two
# constants moves the fitness of EVERY config between the floor and the ramp, so a grid that mixes
# the two scales cannot be ranked against itself.

# HARD trade-frequency floor: below this a config is DISQUALIFIED, not merely scaled down. The
# proportional ramp alone was not enough -- on the mid band a 4.2 trades/yr genome won its job
# outright (17 trades over 4 years), because a 0.14 gate multiplied against a huge low-drawdown
# dd_guard still beat every richer config. A handful of trades cannot evidence an edge whatever
# its ratios, so it is excluded rather than ranked.
_CAR_HARD_MIN_TRADES_PER_YEAR = 12.0

# PER-CALENDAR-YEAR trade floor (design 2026-11-10-goal2027-pullback-downmarket, section 1). The two
# per-year-AVERAGE thresholds above let a genome that trades 40 times in one year and not at all in
# the next score as "20 a year". year_gate = clamp(min over calendar-year buckets of
# structures_opened_in_bucket / (floor x fraction_of_a_year_the_bucket_covers), 0, 1), a SOFT factor on
# a positive base only. Per-run override: ``car_min_trades_each_year`` in results (same resolution as
# ``car_min_trades_per_year``).
_CAR_MIN_TRADES_EACH_YEAR = 12.0

# Ceiling on the drawdown reward. dd_guard is 20/dd, i.e. base x dd_guard IS 20 x Calmar, so an
# unbounded guard lets a tiny-drawdown config buy its way past a materially better one: measured
# at dd 3.86% it collected 5.18x. Capping at 2.0 keeps the full Calmar gradient down to a 10%
# drawdown -- which is where real configs live (the goal2020 large winner sits at 9.1%, barely
# touched) -- and stops paying for drawdowns below that, where the number is usually thinness
# rather than skill.
_CAR_DD_GUARD_MAX = 2.0
_CAR_DD_REFERENCE = 20.0          # % drawdown scoring exactly 1.0; below scores >1, above <1
_CAR_DD_FLOOR = 1.0               # % floor on dd before dividing -- divide-by-zero rail only
_CAR_CONSISTENCY_FLOOR = 0.25     # worst_year/mean_year clamp lower bound
_CAR_PARTIAL_YEAR_MIN_DAYS = 182.62  # ~6 months: shorter partial start/end years merge into neighbor
_CAR_ALIASES = ("consistent_annual_return", "car", "goal")

# --- option_consistent_annual_return metric constants ------------------------------------------
# An OPTION-ONLY variant of consistent_annual_return. Every term is identical EXCEPT the drawdown
# factor, which is SUPERLINEAR here.
#
# WHY A SEPARATE METRIC AND NOT A FLAG ON THE EXISTING ONE. Non-option grids were mid-run when
# this landed, and re-ranking a search already in progress silently invalidates every result
# already banked. A flag that must be read correctly is a flag that can be read wrongly; a metric
# that an equity run never NAMES is a code path an equity run cannot reach. The equity path is
# frozen bit-for-bit by tests/test_strategy_fitness_equity_frozen.py, and
# _consistent_annual_return below is deliberately untouched -- not one line.
#
# THE DEFECT. Under the equity cap, doubling contract count doubles the annualised return AND the
# max drawdown. The linear guard (20/dd, capped at 2.0) shrinks as 1/dd, so the two cancel
# EXACTLY. Measured on the live metric at base 7.5%/yr and 5% dd for one unit of size:
#
#     size    1s      2s      4s      8s     16s
#     dd      5%     10%     20%     40%     80%
#     score  15.0    30.0    30.0    30.0    30.0
#
# i.e. leverage was REWARDED below a 10% drawdown and FREE above it. No amount of risk-taking
# ever made a genome score worse, which is the opposite of what the metric is for.
#
# THE SHAPE. penalty = (REFERENCE / max(|dd|, FLOOR)) ** 2. Squaring is the minimum that works:
# the score at k times the size is k * base * P(k*dd), so P must decay strictly FASTER than 1/dd
# or leverage keeps paying. At exponent 2 the same table becomes 120 / 60 / 30 / 15 / 7.5 --
# every doubling of size at double the drawdown now halves the score exactly.
#
# A closed form on the measured drawdown, NOT a sampled tail statistic (CVaR and friends). At
# realistic option trade counts -- tens per year -- a 5% quantile is estimated from about two
# observations, so a tail measure would contribute mostly estimator noise to the ranking. This
# term is deterministic and zero-variance.
_OCAR_DD_REFERENCE = 20.0   # % drawdown scoring exactly 1.0 -- the same risk budget as CAR
_OCAR_DD_EXPONENT = 2.0     # > 1 is what breaks the cancellation; 2 makes each doubling halve
# THE FLOOR IS THE ONLY BOUND, AND IT REPLACES THE 2.0 MULTIPLICATIVE CAP.
#
# Any bounded penalty is flat somewhere, and inside a flat region doubling size doubles the score
# outright -- worse than the indifference being fixed. So the flat region cannot be removed, only
# MOVED, and the whole design question is where to put it. The equity metric's 2.0 cap put it at
# 0-10%, INSIDE the observed 8.5-34% drawdown range, which is precisely why its table above shows
# 5% -> 10% doubling. Keeping a 2.0 cap here would be worse still: under the square it binds at
# 20/sqrt(2) = 14.1%, even further inside the range.
#
# So the cap is REMOVED and the floor is raised from CAR's 1.0 to 5.0, which bounds the reward at
# (20/5)^2 = 16x while sitting below the observed range, where it should not bind on a real
# config. CAR's 1% rail cannot be reused: squared, it would pay 400x, and the search would be
# a drawdown-minimisation contest with return as a tiebreaker.
#
# The residual, stated plainly: below 5% drawdown this metric stops rewarding safety and leverage
# pays again. That region is unreachable for a genome trading enough to clear the 12/yr floor.
_OCAR_DD_FLOOR = 5.0
# A measured total loss is a DISQUALIFICATION, not a penalty. Added 2026-08-29 after a stage-1
# long-call genome printed total_return +3189% on max_drawdown -100% and still scored fitness
# +1.6 under the squared penalty ((20/100)^2 = 0.04 on an enormous base stays positive): a
# wiped-out account kept breeding into the population. The account_wiped_out flag is the
# primary detector (entry guard in compute_fitness), but it only fires when the engine stops
# the sim at NLV <= 0 -- a curve that asymptotes to zero (or ends exactly at it on the last
# bar) measures dd = -100% WITHOUT the flag. So the measured drawdown itself must disqualify.
# NOTE: lives in this metric only, not in compute_fitness, because the equity fleet is
# mid-run and re-ranking its population mid-search invalidates banked results. Lift it into
# the entry guard when no grid is running.
#
# ORDERING (F9(a), 2026-08-30, option-program-review-findings.md): the dd>=100 check inside
# the function body runs FIRST -- before the trade-count gate and before the `base <= 0` early
# return -- and this is a deliberate ranking decision, not just a bugfix. Checking it later let
# a wiped genome escape through either of those returns: a losing return hit `base <= 0` and
# scored an ordinary small negative (ABOVE both sentinels); a thin-trade wipeout hit
# LOW_TRADE_SENTINEL (-1e8), which is numerically ABOVE WIPED_OUT_SENTINEL (-2e9) and even
# ABOVE ZERO_TRADE_SENTINEL (-1e9) -- "a 3-trade blow-up outranks never trading". The decided
# invariant is that a measured wipeout ranks WORST of every other disqualification the metric
# produces, full stop: WIPED_OUT_SENTINEL < ZERO_TRADE_SENTINEL < LOW_TRADE_SENTINEL < 0 (with
# STALLED_SENTINEL below all three: a wedged worker is not a measurement of the genome). A
# wiped account teaches the GA nothing a losing-but-alive or merely-thin-data genome would, and
# collapsing it into either of those buckets would let the search read it as "somewhat bad"
# instead of "never do this again".
_OCAR_WIPED_OUT_DD_PCT = 100.0
_OCAR_ALIASES = ("option_consistent_annual_return", "option_car", "ocar")

# --- option_car_over_risk metric constants ------------------------------------------------------
# THE OBJECTIVE THIS METRIC EXISTS FOR (operator, 2026-09-17): ~50% CAR on the option book, WITH
# a real tolerance for a larger drawdown. ``option_consistent_annual_return`` above cannot express
# that, and the first gated stage-1 job is the proof: its superlinear ``_option_dd_penalty``
# ((20/max(dd,5))**2) pays up to 16x for a tiny drawdown, so a 10.6%-CAR / 8.9%-DD grinder scored
# fitness 13.5 -- about 2.4x ABOVE a 50%-CAR / 30%-DD genome. The search converged on exactly those
# grinders and was stopped. A search cannot find what its objective punishes.
#
# A SEPARATE METRIC, NOT A KNOB ON THE OLD ONE -- for the same reason ``option_car`` was separate
# from ``consistent_annual_return``: a metric a run never NAMES is a code path that run cannot
# reach, so every banked ``option_car`` score keeps its meaning and ``_option_dd_penalty`` /
# ``_option_consistent_annual_return`` stay bit-identical (there are frozen tests).
#
# THE SHAPE.
#
#     score = base / sqrt(max(|dd|, FLOOR)) x high_dd_penalty(|dd|) x consistency x trade_gate
#     high_dd_penalty(dd) = 1.0                       if dd <= TOLERANCE
#                           (TOLERANCE / dd) ** 1.5   if dd >  TOLERANCE
#
# WHY sqrt AND NOT A RATIO. A pure ratio (base/dd, i.e. Calmar) is scale-free: 25%@10% and
# 50%@20% and 100%@40% all tie, so the metric is indifferent to how much return is actually on
# the table and the GA has no reason to climb toward 50%. Dividing by sqrt(dd) keeps risk priced
# but makes RETURN the stronger term: doubling return multiplies the score by 2, doubling the
# risk that bought it only divides it by 1.41. That is what puts the 25%@10% "safe-moderate trap"
# BELOW the 50%@30% target (7.91 vs 9.13) where a ratio metric would have put it well above.
#
# THE APPROVED RANKING (simulated and signed off 2026-09-17; pinned in
# tests/test_strategy_fitness_car_over_risk.py). CAR%, DD% -> score:
#
#     50/12 -> 14.43   80/40 -> 12.65   100/50 -> 10.12   50/30 -> 9.13 (TARGET)   50/40 -> 7.91
#     25/10 ->  7.91   120/70 -> 6.20   20/15 ->  5.16   10.6/8.9 -> 3.35        5/2  -> 1.58
#
# The four properties the operator asked for, and which the tests assert as ORDERINGS rather than
# numbers: 80%@40% ranks ABOVE the 50%@30% target (more return for a drawdown still inside the
# tolerance is "interesting", not a disqualification); 120%@70% ranks BELOW it (reckless is
# DEMOTED, not banned -- the GA still gets a gradient out of that region); 25%@10% does NOT
# outrank the target; and today's 10.6/8.9 stage-1 winner lands near LAST.
_OCR_DD_FLOOR = 10.0
# % -- below this a smaller drawdown buys NO further reward. It is what kills the micro-grinder:
# without it a 5%@2% genome scores 3.54, ABOVE the 10.6%@8.9% row (3.35), and since 1/sqrt(dd) is
# unbounded as dd -> 0 a 5%@0.5% one would score 7.07 -- ahead of 20%@15% and of every other real
# strategy in the table below 25%@10%. Set at 10 because that is the bottom of where real option
# genomes live (the stopped job's winner sat at 8.9%), so
# anything under it is thinness rather than skill. Same role as _OCAR_DD_FLOOR, moved up: under a
# sqrt the CAR-family 5% rail would still pay 1.41x over this one for a drawdown nobody can trust.
_OCR_DD_TOLERANCE = 40.0
# % -- full credit up to here, penalised beyond. This number IS the operator's stated tolerance:
# "80% CAR at 40% DD is interesting" sits exactly at the knee, scoring full credit and ranking
# above the 50%@30% target. Raising it would make 70-80% drawdowns free; lowering it would start
# charging the aggressive-but-wanted 100%@50% region twice (once through sqrt, once here).
_OCR_DD_EXPONENT = 1.5
# The high-DD penalty exponent. > 1 so that past the tolerance the penalty decays FASTER than the
# sqrt term grows the score, which is what makes 120%@70% (6.20) rank below 50%@30% (9.13) even
# though it earns 2.4x the return. 1.5 rather than 2.0: at 2.0 the 100%@50% "aggressive" genome
# would fall to 9.05, below the 50%@30% target, and the operator wants that region ranked above
# it, not below.
_OCR_ALIASES = ("option_car_over_risk",)
# ONE name on purpose, exactly as for ``option_convex``. ``option_car``'s short aliases exist for
# history; a metric landing today gets a single unambiguous spelling, because a short alias
# ("ocr") next to an existing "ocar" is a one-character typo away from silently ranking a grid
# under the metric this one was written to replace.

# --- option_car_target metric constants ---------------------------------------------------------
# THE OBJECTIVE THIS METRIC EXISTS FOR (operator, 2026-09-17, stated precisely after watching the
# first two try): "a fitness calibrated for CAR > 35 and CAR > DD". Two TARGETS, not a risk
# preference -- and neither existing option metric aims at them:
#
#   * ``option_consistent_annual_return`` pays up to 16x for a tiny drawdown ((20/max(dd,5))**2)
#     and converged a real grid onto 10.6%-CAR / 8.9%-DD grinders. It rewards the wrong thing.
#   * ``option_car_over_risk`` divides by sqrt(dd), which is scale-FREE in the ratio: a
#     40%-CAR / 40%-DD genome (CAR/DD = 1.00, the target met exactly) and a 20%-CAR / 10%-DD one
#     (ratio 2.00, half the return) both score 6.32. It cannot express "CAR > DD" at all, and the
#     live run's whole elite sits at ratios 0.18-0.53 where it hands out no signal about the
#     ratio whatsoever.
#
# A THIRD METRIC, NOT A KNOB ON EITHER -- the same decision, for the same reason, as the two
# before it: a metric a run never NAMES is a code path that run cannot reach, so every banked
# score under the other two keeps its meaning and both of their implementations stay bit-for-bit
# frozen (there are frozen tests over each).
#
# THE SHAPE.
#
#     score = base
#           x min(base / CAR_TARGET, 1.0)          # ramp to the 35% CAR target, neutral above
#           x min((base / dd) / MAR_TARGET, 1.0)   # ramp to CAR == DD, neutral above
#           x high_dd_penalty(dd)                  # 1.0 to 40% dd, then (40/dd)**1.5
#           x consistency x trade_gate
#
# BOTH RAMPS ARE SOFT, DELIBERATELY. A hard gate ("score 0 unless CAR >= 35 and CAR >= DD") would
# zero EVERY genome in a fresh population -- nothing in the live run meets either target today --
# leaving the GA a flat landscape with no gradient to climb and reducing the search to a random
# walk until something stumbles over both thresholds at once. The linear ramps mean a genome at
# half the CAR target still scores half-credit, so "closer to the target" is always measurably
# better than "further from it", which is the only thing that makes the target reachable.
#
# NEITHER RAMP PAYS ABOVE ITS TARGET (``min(..., 1.0)``): this metric asks for 35%+ CAR at
# CAR >= DD and is INDIFFERENT to more. Over-safety earns nothing -- that is what puts a
# 25%-CAR / 10%-DD genome (ratio 2.5, both terms "better than asked" on the ratio but only 71% of
# the CAR target) BELOW a 35/35 one sitting exactly on both thresholds.
_OCT_CAR_TARGET = 35.0
# % annualised -- the operator's stated CAR target, and the denominator of the first ramp. What it
# buys: a genome earning less than 35%/yr is scaled by exactly the fraction of the target it
# reached, so CAR is priced twice below the target (once as ``base``, once through the ramp) and
# only once above it. That quadratic-below/linear-above shape is what makes the search climb
# toward 35 rather than settle for a comfortable 15.
_OCT_MAR_TARGET = 1.0
# CAR/DD -- "CAR > DD", stated as a ratio. What it buys: the term the other two option metrics
# cannot express. At CAR == DD it is satisfied (1.0) and stops paying, so the metric never rewards
# buying the ratio with less return. Below it the score is scaled by the ratio itself, which is
# what demotes the live run's elite (ratios 0.18-0.53) without zeroing them.
_OCT_DD_TOLERANCE = 40.0
# % -- the knee of the high-drawdown penalty, and LOAD-BEARING, not cosmetic. It is the ONLY term
# that still discriminates on drawdown once the ratio term is satisfied: 50%-CAR / 30%-DD and
# 50%-CAR / 45%-DD both clear both targets, and without a knee BELOW 45 they would tie at 50.00.
# At 40 the second is charged (40/45)**1.5 = 0.838 and scores 41.90, so the safer genome wins.
# Set at 40 rather than 50 for exactly that reason (a 50 knee would tie them), and the same value
# as ``_OCR_DD_TOLERANCE`` because "drawdown past 40% is no longer ordinary risk" is a property of
# the option book, not of the objective -- the two metrics agreeing here is deliberate.
_OCT_DD_EXPONENT = 1.5
# The high-DD penalty exponent, same as the other metric's. > 1 so that past the knee the penalty
# decays faster than ``base`` can grow: it is what crushes a 100%-CAR / 90%-DD genome to 29.63
# (below the 50/30 target's 50.00) even though its CAR/DD ratio of 1.11 passes the ratio term
# outright. A ratio test alone would rank that genome as a full success.
_OCT_ALIASES = ("option_car_target",)
# ONE name, same reasoning as ``option_car_over_risk`` above: there are now three option metrics
# whose names all begin "option_car", so a short alias would be a typo away from silently ranking
# a grid under a different objective. The full spelling is the whole safety margin.
_OCT_SOFT30_KEY = "option_car_target_soft30"
# Explicit research objective: full credit at 30 completed structures over the
# WHOLE window, with a linear penalty below it and no positive-count hard floor.
# Keep a separate metric name so stored scores and discovery identities retain
# their original meaning. The legacy CAR objectives are unchanged.

# --- option_convex metric constants (CONFIG, not genes) ----------------------------------------
# The CONVEX-HARVEST fitness (docs/superpowers/specs/2026-08-31-convex-harvest-grid-design.md
# §3). A book of cheap far-OTM medium/long-dated calls across many names: most tickets expire
# worthless (expected, not failure) and the few large winners must pay for the graveyard.
#
# WHY THE CAR FAMILY CANNOT JUDGE IT. ``consistent_annual_return`` and its option twin rank on
# a year-by-year consistency factor times a drawdown guard. Convex harvesting bleeds premium
# steadily and wins lumpily, so a genuinely profitable convex book scores like a bad strategy
# under either -- and the GA would "learn" to gut the convexity (tight stops, near-dated, low
# delta) to fake smoothness. The metric has to match the payoff shape, so it is a SEPARATE
# metric rather than a flag: a metric an existing grid never NAMES is a code path it cannot
# reach, and the equity path stays frozen bit-for-bit
# (tests/test_strategy_fitness_equity_frozen.py). Scores from this metric are NOT comparable
# with any CAR-family score.
#
# THE THRESHOLDS BELOW ARE CONFIG, NOT SEARCHABLE. Exposing them to the GA would let a genome
# buy its way past the floors it exists to be held to.
_CONVEX_DD_FREE_PCT = 50.0    # % peak-to-trough drawdown penalised not at all -- the premium
#                               bleed IS the cost of the book, so charging for it would price
#                               the strategy's own mechanism as a defect.
_CONVEX_DD_DEAD_PCT = 90.0    # % at which the penalty factor reaches 0.0. Linear between the
#                               two: factor = 1 - (dd - FREE) / (DEAD - FREE).
# Between DEAD and the wipeout the factor stays 0.0: a winning book that gave back nine tenths
# of its peak keeps NOTHING of its return, but it is still a scored run (0.0), ranked above
# every disqualification. That band is deliberately explicit rather than folded into the
# sentinel -- a 92% drawdown is a survivable catastrophe, a 100% one is a dead account.
_CONVEX_WIPED_OUT_DD_PCT = 100.0  # >= this is terminal: WIPED_OUT_SENTINEL, checked FIRST.
#
# BREADTH replaces the CAR trade floor (design §3.4). A convex result built on five tickets is
# a coin flip, not a strategy; rare-win strategies need many independent draws. BOTH conditions
# must hold -- ticket COUNT alone can be met by pyramiding a handful of names, and underlying
# count alone can be met by one ticket each. The conjunction is the floor.
_CONVEX_MIN_TICKETS_PER_YEAR = 30.0   # STRUCTURES per year (see _trades_per_year), not legs
_CONVEX_MIN_UNDERLYINGS = 20          # distinct underlyings traded over the whole window
_CONVEX_ALIASES = ("option_convex",)

# --- option_long metric constants (CONFIG, not genes) ------------------------------------------
# The LONG-HORIZON option-book fitness (owner-approved 2026-11-07), for stage-2 ``O_STYLE``
# "long" styles (O_CBS call backspread, O_LEAP deep-ITM LEAPS, O_PMCC, O_CONVEX). The CAR family
# scores year-by-year consistency and would teach the GA to gut long-dated convex payoffs;
# ``option_convex`` is too lax for LEAPS/CBS (free to 50% drawdown, no negative-year charge) and
# is tied to ``--strategy O_CONVEX``. Scores are NOT comparable with any CAR-family or convex
# score. Like the convex thresholds these are CONFIG, never searchable genes.
_LONG_DD_FREE_PCT = 25.0   # |drawdown| (%) charged not at all
_LONG_DD_DEAD_PCT = 60.0   # factor reaches 0.0 here; linear between, 0.0 beyond
_LONG_NEG_YEAR_FLOOR = 0.5  # a negative calendar year costs at most half: max(0.5, 1 + r/100)
_LONG_MIN_STRUCTURES_PER_YEAR = 5.0   # option STRUCTURES per year (not legs); owner 2026-11-07:
#   12 refused every LEAPS seed at $20k (~10/yr: one-year holds), so 5
_LONG_MIN_UNDERLYINGS = 8             # distinct underlyings over the whole window (owner 2026-11-07)
_LONG_ALIASES = ("option_long",)
# Same metric with a WIDER drawdown tolerance (owner 2026-11-08, $10k LC/BULLCS/CONVEX/LEAP job):
# free to 40%, zero at 50%. Its OWN canonical key, not an alias -- an alias promises identical
# scores, and these differ for every run with 25% < |dd| < 60%. Never compare the two.
_LONG_DD4050_KEY = "option_long_dd40_50"
#: metric -> (dd free %, dd dead %). Every option_long variant scores through ``_option_long``.
_LONG_DD_BANDS = {"option_long": (_LONG_DD_FREE_PCT, _LONG_DD_DEAD_PCT),
                  _LONG_DD4050_KEY: (40.0, 50.0)}
_LONG_METRICS = frozenset(_LONG_DD_BANDS)
# One name on purpose. ``option_car``'s aliases exist because the CAR family predates the
# fitness catalog; a new metric with three spellings is three strings a routing rail has to
# know about. TASK 13 SEAM: the O_CONVEX strategy key and the mutual refusal (an O_CONVEX job
# must refuse ``option_car`` and an option_car job must refuse O_CONVEX -- never silently
# cross-score) land in the LAUNCHER's ``_resolve_fitness`` / ``_OPTION_CAR_STRATEGIES``
# routing, not here: this module scores what it is handed and does not know strategy kinds.

# fitness_metric (lower-cased) -> results-dict key. max_drawdown is handled
# specially (negated) and is therefore NOT in this map.
_FITNESS_KEYS = {
    "sharpe": "sharpe_ratio",
    "sharpe_ratio": "sharpe_ratio",
    "return": "total_return",
    "total_return": "total_return",
    "profit_factor": "profit_factor",
    "win_rate": "win_rate",
    "sortino": "sortino_ratio",
    "sortino_ratio": "sortino_ratio",
    "calmar": "calmar_ratio",
    "calmar_ratio": "calmar_ratio",
    "sqn": "sqn",
    # max_drawdown handled specially (negated)
}


# --- UI single source of truth: fitness-metrics catalog ---------------------------------------
# One entry per SELECTABLE fitness metric. The optimization UI reads this (via
# GET /api/optimization/fitness-options) so its metric list, tooltips and trade-scale gating can
# never drift from this module. Metrics that share a results-dict key but differ only in spelling
# (e.g. "sharpe" / "sharpe_ratio") are collapsed to ONE canonical entry — but every alias is still
# an accepted compute_fitness input.
#
# Fields:
#   key                       canonical metric name accepted by compute_fitness (lower-case)
#   label                     human-friendly UI label
#   description               one-line tooltip
#   supports_trade_scale      whether the fitness_trade_scale multiplier applies to this metric.
#                             False for max_drawdown (negated, not return-based) and for
#                             consistent_annual_return (compute_fitness returns before the scale
#                             block — the hard >=30/yr gate replaces it).
#   uses_adjusted_under_caps  whether an ADJUSTED (cap-aware) variant of the metric is ranked when a
#                             profit cap is active (only return-based metrics have one).

# Per-canonical-key metadata. compute_fitness collapses aliases onto these canonical keys, so the
# catalog carries one entry per DISTINCT metric behaviour, not one per alias.
_CATALOG_META = {
    "sharpe_ratio": {
        "label": "Sharpe Ratio",
        "description": "Risk-adjusted return (mean/stdev). No adjusted variant under caps.",
        "supports_trade_scale": True,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": False,
    },
    "total_return": {
        "label": "Total Return",
        "description": "Total return over the run. Ranks on the capped (adjusted) return when a "
                       "profit cap is active.",
        "supports_trade_scale": True,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    "profit_factor": {
        "label": "Profit Factor",
        "description": "Gross profit / gross loss. Cap-aware (adjusted) variant used under caps.",
        "supports_trade_scale": True,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    "win_rate": {
        "label": "Win Rate",
        "description": "Share of winning trades. No adjusted variant under caps.",
        "supports_trade_scale": True,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": False,
    },
    "sortino_ratio": {
        "label": "Sortino Ratio",
        "description": "Downside-risk-adjusted return. No adjusted variant under caps.",
        "supports_trade_scale": True,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": False,
    },
    "calmar_ratio": {
        "label": "Calmar Ratio",
        "description": "Annualized return / max drawdown. Cap-aware (adjusted) variant under caps.",
        "supports_trade_scale": True,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    "sqn": {
        "label": "System Quality Number",
        "description": "Van Tharp SQN (expectancy x sqrt(N)). Cap-aware (adjusted) variant under caps.",
        "supports_trade_scale": True,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
}

# Canonical key for the specials (handled outside _FITNESS_KEYS in compute_fitness).
_MAX_DRAWDOWN_KEY = "max_drawdown"
_CAR_KEY = _CAR_ALIASES[0]  # "consistent_annual_return"
_OCAR_KEY = _OCAR_ALIASES[0]  # "option_consistent_annual_return"
_OCR_KEY = _OCR_ALIASES[0]  # "option_car_over_risk"
_OCT_KEY = _OCT_ALIASES[0]  # "option_car_target"
_CONVEX_KEY = _CONVEX_ALIASES[0]  # "option_convex"
_LONG_KEY = _LONG_ALIASES[0]  # "option_long"

_SPECIAL_META = {
    _MAX_DRAWDOWN_KEY: {
        "label": "Max Drawdown",
        "description": "Largest peak-to-trough equity drop (minimized: fitness is the negated dd).",
        # Negated, not return-based: neither multiplicative factor applies.
        "supports_trade_scale": False,
        "supports_win_rate_factor": False,
        "uses_adjusted_under_caps": False,
    },
    _CAR_KEY: {
        "label": "Consistent Annual Return",
        "description": "Goal metric: ~30%/yr EVERY year, >=30 trades/yr, dd<=20% ok. The hard "
                       "trade-rate gate replaces the trade-scale multiplier; win rate isn't part "
                       "of the CAR formula, so the optional win-rate factor still applies.",
        # Early-return in compute_fitness: fitness_trade_scale is a structural no-op here.
        "supports_trade_scale": False,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    _OCAR_KEY: {
        "label": "Consistent Annual Return (Option)",
        "description": "Consistent Annual Return with a SUPERLINEAR drawdown penalty "
                       "((20/dd)^2 instead of 20/dd), so doubling position size at double the "
                       "drawdown scores strictly WORSE instead of scoring the same. For OPTION "
                       "grids: scores are NOT comparable with the plain metric.",
        "supports_trade_scale": False,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    _OCR_KEY: {
        "label": "CAR over Risk (Option)",
        "description": "The ~50%/yr option objective WITH a drawdown tolerance: annualized "
                       "return / sqrt(max(dd,10%)), full credit up to a 40% drawdown and a "
                       "(40/dd)^1.5 penalty beyond it, x consistency x trade gate. Ranks a "
                       "50%/30% genome ABOVE a 25%/10% one -- which "
                       "option_consistent_annual_return ranks the other way round, so scores "
                       "are NOT comparable with it, with the plain metric, or with "
                       "option_convex.",
        # Same wrappers as the CAR family: the trade gate replaces the trade-scale multiplier,
        # and win rate is no part of this formula either, so the optional factor still applies.
        "supports_trade_scale": False,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    _OCT_KEY: {
        "label": "CAR Target (Option)",
        "description": "The CAR > 35%/yr AND CAR > drawdown objective: annualized return x a "
                       "soft ramp to a 35% CAR target x a soft ramp to CAR/DD = 1.0 (neither "
                       "pays anything above its target) x a (40/dd)^1.5 penalty past a 40% "
                       "drawdown, x consistency x trade gate. Both ramps are SOFT so a fresh "
                       "population, which meets neither target, still has a gradient. Scores "
                       "are NOT comparable with option_car_over_risk, with "
                       "option_consistent_annual_return, with the plain metric, or with "
                       "option_convex.",
        # Same wrappers as the rest of the CAR family: the trade gate replaces the trade-scale
        # multiplier, and win rate is no part of this formula, so the optional factor applies.
        "supports_trade_scale": False,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    _OCT_SOFT30_KEY: {
        "label": "CAR Target, Soft 30 Trades (Option)",
        "description": "CAR Target with a linear completed-structure count penalty: "
                       "min(structures / 30, 1) over the whole backtest, replacing the "
                       "annual trade floor and ramp. Positive-count runs remain scoreable. "
                       "Zero trades, wipeout, concentration and other robustness checks "
                       "still apply. Scores are not comparable with option_car_target.",
        "supports_trade_scale": False,
        "supports_win_rate_factor": True,
        "uses_adjusted_under_caps": True,
    },
    _CONVEX_KEY: {
        "label": "Convex Harvest (Option)",
        "description": "For a CONVEX option book (many cheap far-OTM long-dated tickets): "
                       "end-of-window total return, penalised only past a 50% drawdown, "
                       "behind a breadth floor of >=30 tickets/yr AND >=20 underlyings. "
                       "Hit rate and top-1/top-5 concentration are RECORDED, never scored. "
                       "Scores are NOT comparable with any CAR-family metric.",
        # The breadth floor replaces the trade scale (compute_fitness returns before that
        # block). The win-rate factor would SCORE the hit rate, which this metric records and
        # must never rank on -- a convex book's low hit rate is the design, not a defect. The
        # adjusted-under-caps switch clips exactly the mega-winners the thesis is about.
        "supports_trade_scale": False,
        "supports_win_rate_factor": False,
        "uses_adjusted_under_caps": False,
    },
    _LONG_KEY: {
        "label": "Long-Horizon Option Book (Option)",
        "description": "For LONG-dated option books (LEAPS, call backspreads, PMCC, convex): "
                       "end-of-window total return x a drawdown factor (free to 25%, linear "
                       "to 0 at 60%) x a negative-calendar-year factor (each losing year "
                       "costs max(0.5, 1 + r)), behind a breadth floor of >=12 structures/yr "
                       "AND >=10 underlyings; robustness factors apply under "
                       "--robust-fitness. Scores are NOT comparable with any CAR-family or "
                       "option_convex score.",
        # Breadth floor replaces the trade scale; the win-rate factor would score hit rate,
        # which a long convex-leaning book must not be ranked on; no adjusted-return switch
        # (it would clip the winners the book exists to catch), exactly as option_convex.
        "supports_trade_scale": False,
        "supports_win_rate_factor": False,
        "uses_adjusted_under_caps": False,
    },
    _LONG_DD4050_KEY: {
        "label": "Long-Horizon Option Book, DD 40/50 (Option)",
        "description": "option_long with a wider drawdown band: drawdown free to 40%, linear "
                       "to 0 at 50%. Same return, negative-year, breadth and robustness terms. "
                       "Scores are NOT comparable with option_long or any other metric.",
        "supports_trade_scale": False,
        "supports_win_rate_factor": False,
        "uses_adjusted_under_caps": False,
    },
}


def _build_metrics_catalog() -> list:
    """Build the catalog by iterating the canonical metrics + specials, REQUIRING metadata for each.

    Because the catalog is DERIVED from _FITNESS_KEYS (+ specials) and demands a metadata row for
    every canonical key, a new metric added to _FITNESS_KEYS without a matching _CATALOG_META entry
    raises here at import time (and via assert_catalog_complete in tests) — the drift guard.

    Each entry's ``key`` is the canonical metric name; ``aliases`` lists every additional
    compute_fitness input that maps to it (e.g. "sharpe" -> "sharpe_ratio"). The union of every
    entry's {key} + aliases is exactly the set of accepted fitness_metric strings.
    """
    catalog = []
    # Canonical return/ratio metrics: collapse _FITNESS_KEYS aliases to their distinct target keys,
    # then require metadata per canonical key. Aliases are every _FITNESS_KEYS name (other than the
    # canonical itself) that maps to the same target.
    seen_canonical = []
    for canonical in _FITNESS_KEYS.values():
        if canonical not in seen_canonical:
            seen_canonical.append(canonical)
    for canonical in seen_canonical:
        meta = _CATALOG_META.get(canonical)
        if meta is None:
            raise KeyError(
                f"strategy_fitness METRICS_CATALOG drift: _FITNESS_KEYS maps to {canonical!r} but "
                f"_CATALOG_META has no metadata for it. Add a _CATALOG_META entry."
            )
        aliases = sorted(a for a, tgt in _FITNESS_KEYS.items() if tgt == canonical and a != canonical)
        catalog.append({"key": canonical, "aliases": aliases, **meta})
    # Specials (max_drawdown + consistent_annual_return). max_drawdown's aliases mirror the
    # compute_fitness special-case list; CAR carries its _CAR_ALIASES.
    special_aliases = {
        _MAX_DRAWDOWN_KEY: ["drawdown", "max_dd"],
        _CAR_KEY: sorted(a for a in _CAR_ALIASES if a != _CAR_KEY),
        _OCAR_KEY: sorted(a for a in _OCAR_ALIASES if a != _OCAR_KEY),
        _OCR_KEY: sorted(a for a in _OCR_ALIASES if a != _OCR_KEY),
        _OCT_KEY: sorted(a for a in _OCT_ALIASES if a != _OCT_KEY),
        _OCT_SOFT30_KEY: [],
        _CONVEX_KEY: sorted(a for a in _CONVEX_ALIASES if a != _CONVEX_KEY),
        _LONG_KEY: [],
        _LONG_DD4050_KEY: [],
    }
    for special in (_MAX_DRAWDOWN_KEY, _CAR_KEY, _OCAR_KEY, _OCR_KEY, _OCT_KEY,
                    _OCT_SOFT30_KEY, _CONVEX_KEY, _LONG_KEY, _LONG_DD4050_KEY):
        meta = _SPECIAL_META.get(special)
        if meta is None:
            raise KeyError(f"strategy_fitness METRICS_CATALOG drift: no metadata for {special!r}.")
        catalog.append({"key": special, "aliases": special_aliases[special], **meta})
    return catalog


METRICS_CATALOG = _build_metrics_catalog()


def catalog_accepted_metrics() -> set:
    """Every fitness_metric string the catalog claims to cover (canonical keys + all aliases)."""
    accepted = set()
    for m in _build_metrics_catalog():
        accepted.add(m["key"])
        accepted.update(m.get("aliases", ()))
    return accepted


def assert_catalog_complete() -> None:
    """Drift guard: rebuild the catalog and assert it covers EVERY _FITNESS_KEYS entry + specials.

    Rebuilding (rather than reading the module-level list) means a metric added to _FITNESS_KEYS at
    runtime — or, in practice, in source — without metadata raises here (via _build_metrics_catalog
    when the new metric's canonical target lacks _CATALOG_META, or here when a new alias/target is
    not covered). Called from the unit test; safe to call anywhere.
    """
    accepted = catalog_accepted_metrics()  # raises if any canonical/special lacks metadata
    expected = (set(_FITNESS_KEYS) | {_MAX_DRAWDOWN_KEY} | set(_CAR_ALIASES)
                | set(_OCAR_ALIASES) | set(_OCR_ALIASES) | set(_OCT_ALIASES)
                | {_OCT_SOFT30_KEY} | set(_CONVEX_ALIASES) | set(_LONG_METRICS))
    missing = expected - accepted
    if missing:
        raise AssertionError(f"METRICS_CATALOG does not cover fitness inputs: {sorted(missing)}")


def scores_option_structures(fitness_metric: str) -> bool:
    """Whether ``compute_fitness`` scores this metric on the OPTION-STRUCTURE partition
    (``_option_structure_groups``) rather than on raw rows -- i.e. whether it is one of the
    three option CAR-family branches (and ``option_long``) that pass ``option_structures=True``.

    For callers OUTSIDE the fitness (the deploy-time concentration check) that must group trades
    exactly as the GA did. ``compute_fitness`` itself does not read this: each branch passes the
    flag explicitly. The two are pinned equal by
    tests/test_strategy_fitness_soft30.py::test_scores_option_structures_matches_compute_fitness.
    """
    metric = str(fitness_metric).lower()
    return (metric in _OCAR_ALIASES or metric in _OCR_ALIASES or metric in _OCT_ALIASES
            or metric == _OCT_SOFT30_KEY or metric in _LONG_METRICS)


def compute_fitness(fitness_metric: str, results: dict,
                    stress_spread_bps: float = 0.0,
                    robust: Optional[bool] = None) -> float:
    """Return the scalar fitness for a metric from a backtest results dict.

    ``stress_spread_bps`` > 0 additionally scores the run as if the spread were that many bps
    WIDER (see ``stressed_results``) and returns the MINIMUM of the two. Default 0.0 is exactly
    the previous behaviour, byte for byte -- this is opt-in because it RESCALES every fitness,
    so scores either side of it are not comparable (same trap as the 2026-08-04 dd_guard
    change). The min() rather than the stressed value alone: stressing can only be a penalty,
    never a way for a genome to score higher than it did at the real modelled cost.

    - None results or 0-trade runs return ZERO_TRADE_SENTINEL (distinct from 0.0).
    - A wiped-out account (results["account_wiped_out"]) returns WIPED_OUT_SENTINEL, ranked
      WORSE than ZERO_TRADE_SENTINEL — blowing up the account is worse than never trading.
    - max_drawdown/max_dd/drawdown is NEGATED (smaller drawdown -> larger fitness).
    - NaN/inf metric values collapse to ZERO_TRADE_SENTINEL (degenerate trial).
    - An unknown fitness_metric raises ValueError (no-defaults, fail-early).
    """
    if results is None:
        return ZERO_TRADE_SENTINEL
    if results.get("account_wiped_out"):
        return WIPED_OUT_SENTINEL
    if int(results.get("total_trades", 0) or 0) == 0:
        return ZERO_TRADE_SENTINEL

    metric = fitness_metric.lower()
    if metric in ("max_drawdown", "max_dd", "drawdown"):
        dd = results.get("max_drawdown")
        if dd is None:
            return ZERO_TRADE_SENTINEL
        return -float(dd)  # smaller drawdown -> larger (less negative) fitness; not win-rate-scaled
        # (negated distance metric, not a return — same reasoning as supports_trade_scale=False).

    if metric in _CAR_ALIASES:
        # Early return for the trade-frequency scale ONLY (see its own comment): its linear
        # ramp-to-100/yr would penalize the 30-40 trades/yr target zone ~3x, and the hard >=30/yr
        # gate inside the metric already replaces it. The win-rate factor is NOT similarly
        # exclusive with CAR's own machinery (win rate isn't part of the CAR formula at all), so
        # it still applies via the shared _apply_win_rate_factor call below.
        _fit = _apply_win_rate_factor(_consistent_annual_return(results), results)
        return _maybe_robust(
            _min_with_stressed(_fit, fitness_metric, results, stress_spread_bps),
            fitness_metric, results, stress_spread_bps, robust)

    if metric in _OCAR_ALIASES:
        # OPTION-ONLY variant. Same wrappers as CAR above (win-rate factor, spread stress,
        # robustness) so --robust-fitness / --stress-spread behave identically on an option
        # grid; only the drawdown term inside differs. Reached ONLY by an explicit option
        # metric name, which is what keeps a running equity grid out of this code path.
        _fit = _apply_win_rate_factor(_option_consistent_annual_return(results), results)
        return _maybe_robust(
            _min_with_stressed(_fit, fitness_metric, results, stress_spread_bps),
            fitness_metric, results, stress_spread_bps, robust, option_structures=True)

    if metric in _OCR_ALIASES:
        # OPTION-ONLY, and a DIFFERENT OBJECTIVE from the branch above rather than a rescaling
        # of it (see _option_car_over_risk): ~50%/yr with a drawdown tolerance. Same three
        # wrappers as CAR and option_car -- win-rate factor, spread stress, robustness -- so
        # --robust-fitness / --stress-spread behave identically whichever option metric a grid
        # names; only the drawdown factor inside differs. Reached ONLY by an explicit
        # "option_car_over_risk", which is what keeps every running grid out of this path.
        _fit = _apply_win_rate_factor(_option_car_over_risk(results), results)
        return _maybe_robust(
            _min_with_stressed(_fit, fitness_metric, results, stress_spread_bps),
            fitness_metric, results, stress_spread_bps, robust, option_structures=True)

    if metric in _OCT_ALIASES or metric == _OCT_SOFT30_KEY:
        # OPTION-ONLY, and a THIRD DISTINCT OBJECTIVE rather than a rescaling of either branch
        # above (see _option_car_target): CAR > 35%/yr AND CAR > drawdown. The branch above is
        # indifferent to the CAR/DD ratio (it divides by sqrt(dd), so 40%/40% and 20%/10% score
        # identically); this one ramps on it. Same three wrappers as CAR, option_car and
        # option_car_over_risk -- win-rate factor, spread stress, robustness -- so
        # --robust-fitness / --stress-spread behave identically whichever option metric a grid
        # names; only the factor product inside differs. The explicitly named soft30
        # variant replaces only the trade gate, preserving the legacy metric's results.
        _fit = _apply_win_rate_factor(
            _option_car_target(results, soft_total_trades=(metric == _OCT_SOFT30_KEY)), results)
        return _maybe_robust(
            _min_with_stressed(_fit, fitness_metric, results, stress_spread_bps),
            fitness_metric, results, stress_spread_bps, robust, option_structures=True)

    if metric in _CONVEX_ALIASES:
        # CONVEX-HARVEST-ONLY. Reached only by an explicit ``option_convex``, which is what
        # keeps every running equity and option_car grid out of this code path entirely (no
        # branch, no cost). Two of the three shared wrappers are STILL omitted, and each
        # omission is a decision, not an oversight -- see _option_convex's docstring:
        #   * _apply_win_rate_factor would SCORE the hit rate this metric only records;
        #   * robust_fitness's concentration screen would score top-5 share, the exact skew the
        #     design keeps as telemetry (standing decision, 2026-08-06).
        # THE THIRD IS NOW APPLIED (2026-09-02, plan Task 14b item 6). It was omitted because
        # ``stressed_results`` restated ``annualized_return`` and ``max_drawdown`` but NOT
        # ``total_return``, which is what this metric ranks on -- so wiring it would have
        # produced a stress that looked applied and moved only the drawdown term. That gap is
        # closed (``stressed_results`` restates total_return and calmar_ratio from the same
        # stressed path; the six equity literals it moves are re-frozen with the arithmetic in
        # tests/test_strategy_fitness_equity_frozen.py's header), so the stress is now honest
        # here and ``tools/run_convex_matrix.py``'s interim refusal of a non-zero
        # --stress-spread-bps is removed in the same commit.
        _fit = _min_with_stressed(_option_convex(results), fitness_metric, results,
                                  stress_spread_bps)
        if isinstance(results, dict):
            # Same two keys _maybe_robust records on its non-robust path, so downstream
            # readers (reports, top-N re-scores) find what they expect.
            results["fitness_raw"] = _fit
            results["fitness_robust"] = None
        return _fit

    if metric in _LONG_METRICS:
        # OPTION-ONLY, never a default. Reached only by an explicit ``option_long``. Wrappers:
        # spread stress and robustness (concentration x MC x spread, per-STRUCTURE P&L) apply
        # exactly as for the option CAR family; the win-rate factor is omitted (hit rate is
        # not a ranking quantity for a long convex-leaning book) -- see _option_long.
        _fit = _option_long(results, *_LONG_DD_BANDS[metric])
        return _maybe_robust(
            _min_with_stressed(_fit, fitness_metric, results, stress_spread_bps),
            fitness_metric, results, stress_spread_bps, robust, option_structures=True)

    key = _FITNESS_KEYS.get(metric)
    if key is None:
        raise ValueError(
            f"Unknown fitness_metric: {fitness_metric!r}. "
            f"Valid: {sorted(catalog_accepted_metrics())}"
        )
    # Profit-cap-aware: when EITHER cap was applied (per-trade basis cap ``profit_cap_pct`` or
    # portfolio-share cap ``profit_share_cap_pct``), the GA must rank on the ADJUSTED return-based
    # metric so one lucky, non-reproducible mega-winner (or one trade dominating total return) can't
    # win the search. Only return-based metrics have an adjusted variant; the rest fall back to raw.
    if results.get("profit_cap_pct") or results.get("profit_share_cap_pct"):
        adj_key = {"calmar_ratio": "adjusted_calmar_ratio",
                   "total_return": "adjusted_total_return",
                   "profit_factor": "adjusted_profit_factor",
                   "sqn": "adjusted_sqn"}.get(key)
        if adj_key is not None and results.get(adj_key) is not None:
            key = adj_key
    # NOTE: sharpe_ratio / sortino_ratio have no adjusted variant yet (they need an adjusted equity
    # curve, not just capped trade pnls), so they fall back to raw even under a cap.
    val = results.get(key)
    if val is None or (isinstance(val, float) and (math.isnan(val) or math.isinf(val))):
        return ZERO_TRADE_SENTINEL
    val = float(val)
    # Optional TRADE-FREQUENCY scale (``fitness_trade_scale``): multiply the fitness by
    # min(avg_trades_per_year, cap) / target, so a statistically thin config (few trades over the
    # run) is down-weighted. ~target trades/yr is the break-even (factor 1.0); a 16-trade/3yr
    # config (~5/yr) against the default target=100 is scaled x0.05, crushing lottery winners. The
    # TARGET (``fitness_trade_scale_target``, default 100) is the trades/yr rate that earns full
    # credit -- lower it (e.g. 50) for an asset class/cadence where 100/yr is an unrealistic bar
    # (options strategies trade far less often than equities). The CAP (``fitness_trade_scale_cap``,
    # default 100) separately clamps avg_trades_per_year BEFORE dividing by the target, so the GA is
    # NOT rewarded for over-trading (a scalper aiming for the multiplier) even if target is lowered.
    # Applied only to a POSITIVE fitness — scaling a losing (<=0) fitness toward 0 would wrongly
    # FAVOUR a thin loser, so those are left unchanged.
    if results.get("fitness_trade_scale") and val > 0:
        cap = float(results.get("fitness_trade_scale_cap") or 100.0)
        target = float(results.get("fitness_trade_scale_target") or 100.0)
        # STRUCTURES per year, for the same reason the CAR trade_gate uses it: on the leg rate
        # a 4-leg structure bought 4x the frequency credit it earned.
        tpy = _trades_per_year(results) or 0.0
        val *= min(float(tpy), cap) / target
    return _maybe_robust(
        _min_with_stressed(_apply_win_rate_factor(val, results),
                           fitness_metric, results, stress_spread_bps),
        fitness_metric, results, stress_spread_bps, robust)


def _maybe_robust(val: float, fitness_metric: str, results: dict,
                  stress_spread_bps: float, robust: Optional[bool],
                  option_structures: bool = False) -> float:
    """Apply the robustness adjustment and RECORD BOTH VIEWS on the results dict.

    Opt-in, exactly like the spread stress: `robust` None falls back to the level the RUN was
    configured with (echoed into results by build_results), so the flag reaches remote workers and
    top-N re-runs through the config that already crosses all of them, with no new argument in the
    worker protocol.

    Both numbers are stored -- fitness_raw and fitness_robust, plus every component -- because a
    single blended score that cannot be decomposed is not auditable, and because scores either
    side of this flag are NOT comparable (same trap as the 2026-08-04 dd_guard rescale).

    ``option_structures`` is passed True by the three option CAR-family branches of
    ``compute_fitness`` and by nothing else, so the screen reads per-STRUCTURE P&L for them only
    (see ``robustness_metrics``). Every equity metric leaves it False and is byte-identical.
    """
    if robust is None:
        robust = bool(results.get("robust_fitness") or False)
    try:
        results["fitness_raw"] = val
    except Exception:  # noqa: BLE001 -- results may be a non-dict in odd callers
        return val
    if not robust:
        results["fitness_robust"] = None
        return val
    adj, comp = robust_fitness(val, results, stress_spread_bps
                               or float(results.get("stress_spread_bps") or 0.0),
                               option_structures=option_structures)
    results["fitness_robust"] = adj
    results["robustness"] = comp
    return adj


def _apply_win_rate_factor(val: float, results: dict) -> float:
    """Optional multiplicative win-rate factor (``fitness_win_rate_factor``): rewards a higher
    share of winning trades, penalizes a lower one. factor = 2 * win_rate_fraction, so 0% win ->
    0.0x, 50% win -> 1.0x (break-even, no change), 100% win -> 2.0x. Mirrors fitness_trade_scale's
    guard: applied only to a POSITIVE fitness, since scaling a losing (<=0) value by a <1.0 factor
    would IMPROVE it, wrongly rewarding a low-win-rate loser."""
    if not results.get("fitness_win_rate_factor") or val <= 0:
        return val
    win_rate = results.get("win_rate")
    if win_rate is None:
        return val
    return val * (2.0 * (float(win_rate) / 100.0))


# ---------------------------------------------------------------------------
# Trade FREQUENCY: structures, not legs
# ---------------------------------------------------------------------------
def _structure_count(trades, option_structures: bool = False) -> Optional[int]:
    """How many independent BETS a trade list represents, or None when it is absent.

    ``BacktestAccount.get_round_trip_trades`` keys on ``(transaction_id, contract_symbol)`` --
    ONE ROW PER LEG -- so an iron condor is 4 rows and a vertical is 2. Every count-based
    quantity built on that row count is inflated by the structure's leg count, and the
    inflation lands hardest on exactly the multi-leg credit structures whose per-bet means are
    least estimable.

    The default partition is the one ``results._cap_groups`` already uses for the profit cap:
    option legs (marked by ``contract_symbol``) that share a ``transaction_id`` are ONE bet;
    everything else -- equity, and any option leg with no transaction id -- is its own. That
    keeps a share lot apart from its covered-call / protective-put overlay: the overlay is
    submitted as its OWN transaction and assigned stock opens a NEW equity transaction, so the
    two never share an id (this docstring used to claim they did).

    ``option_structures=True`` (the option CAR-family metrics only) uses
    ``_option_structure_groups`` instead, which additionally joins a share lot with the option
    structures written against it -- see there. The default is the historical partition, byte
    for byte, and is what every equity metric and ``option_convex`` read.

    A missing ``transaction_id`` is UNKNOWN structure identity, not a shared one. Merging on
    ``None`` would join unrelated legs into a single fabricated bet and could disqualify an
    active genome outright, so unknowns stay separate.

    Returns None (never 0) when there is no trade list at all -- the caller must fall back to
    the published rate rather than read "no data" as "no trades".
    """
    if trades is None:
        return None
    if option_structures:
        return len(_option_structure_groups(trades))
    slots = set()
    n = 0
    for t in trades:
        if not isinstance(t, dict):
            n += 1
            continue
        txn = t.get("transaction_id")
        if t.get("contract_symbol") and txn is not None:
            if txn in slots:
                continue
            slots.add(txn)
        n += 1
    return n


def _structure_pnls(trades, field: str = "pnl", option_structures: bool = False) -> list:
    """Net P&L per independent BET, in first-appearance order -- the same partition
    ``_structure_count`` counts, but carrying each structure's SUMMED P&L rather than a tally.

    Option legs (marked by ``contract_symbol``) sharing a ``transaction_id`` are ONE bet and
    their P&Ls are added; everything else -- equity, and any option leg with no transaction id
    -- is its own. A missing ``transaction_id`` is UNKNOWN structure identity, not a shared
    one, exactly as in ``_structure_count``: merging on ``None`` would fabricate one giant bet
    out of unrelated legs.

    WHY THIS EXISTS SEPARATELY FROM THE ROW LIST. Any per-BET statistic computed on the raw
    rows is wrong for multi-leg structures, and wrong in a direction that hides risk: a
    vertical that netted $5,000 as +3,000 / +2,000 shows a largest bet of 3,000, so a
    concentration reading built on rows UNDERSTATES how much of the book one bet was. The
    round-trip recorder emits one row per leg (``get_round_trip_trades`` keys on
    ``(transaction_id, contract_symbol)``), so this is the whole population on an option grid,
    not an edge case.

    ``len(_structure_pnls(t)) == _structure_count(t)`` for every non-None trade list, and
    ``test_strategy_fitness_convex_frozen`` pins that so the two partitions cannot drift.
    Non-dict rows are counted as their own zero-P&L bet, which is what keeps that identity true
    (``_structure_count`` counts them individually too).

    ``field`` selects which per-row number is summed (default ``pnl``). ``pnl_pct`` is summed
    too, as an approximation: each row's pnl_pct is its P&L over account equity AT ITS OWN
    ENTRY (``BacktestAccount.get_round_trip_trades``). Legs that open together share that
    equity, so their sum is exact; rows that open later -- a rolled PMCC short, an overlay
    written on a lot already held, a call written on assigned stock -- are measured against a
    slightly different equity, so the sum is close but not exact.

    ``option_structures=True`` sums over ``_option_structure_groups`` (share lots joined with
    their overlays) instead of the transaction partition; see ``_structure_count``.
    """
    if option_structures:
        out = []
        for rows in _option_structure_groups(trades):
            total = 0.0
            for i in rows:
                t = trades[i]
                if isinstance(t, dict):
                    total += float(t.get(field) or 0.0)
            out.append(total)
        return out
    pnls: list = []
    slots: dict = {}          # transaction_id -> index into pnls
    for t in trades:
        if not isinstance(t, dict):
            pnls.append(0.0)
            continue
        pnl = float(t.get(field) or 0.0)
        txn = t.get("transaction_id")
        if t.get("contract_symbol") and txn is not None:
            if txn in slots:
                pnls[slots[txn]] += pnl
                continue
            slots[txn] = len(pnls)
        pnls.append(pnl)
    return pnls


# Option exit triggers under which the SETTLEMENT itself delivered shares (the share lot opens at
# the strike, on the bar the leg closes). Values of ``OptionCloseReason``; see
# ``BacktestAccount.settle_single_leg_expiry``.
_DELIVERY_TRIGGERS = ("assigned", "exercised")


def _row_dt(value):
    """A trade timestamp as a NAIVE UTC datetime, or None. Rows of one run share a format, but
    an aware and a naive datetime do not compare at all, so normalise rather than trust it."""
    dt = _parse_dt(value)
    if dt is not None and dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _option_structure_groups(trades) -> list:
    """The OPTION-METRIC partition of a trade list into independent bets: lists of row indices,
    ordered by each bet's first row.

    Step 1 is the default partition (``_structure_count``): option legs sharing a
    ``transaction_id`` are one bet, every other row its own.

    Step 2 joins a SHARE LOT with the option structures written against it. The order code
    books them apart -- a covered-call / protective-put overlay is its own transaction, and
    assigned stock opens a new equity transaction -- but they are one position whose legs
    offset each other: O_PP's shares make +1000 while its put costs -600, so scoring them as two
    bets read top5 = 104% of net (concentration factor 0) where 12 combined bets are ~42%. A
    share lot (an equity row, no ``contract_symbol``) and an option structure on the SAME
    underlying are joined when
      * their holding windows overlap for a positive length (entry < other's exit, both ways):
        the overlay was open while the shares were held; or
      * the option was SETTLED INTO the lot: a leg's exit trigger is assigned/exercised, it
        closed on the bar the lot opened, and the lot opened at that leg's strike (a CSP
        assigned into a wheel's shares).
    Joins are transitive (union-find), so shares held across several call cycles, and a wheel's
    CSP -> assigned stock -> covered calls -> called away, are each ONE bet per share-holding
    window. Pure-option structures keep their transaction grouping; two share lots are never
    joined directly (an equity-only list is therefore partitioned exactly as by default).

    WHY NOT A TOUCHING WINDOW. Closing one cycle and opening the next on the same bar is
    ordinary (sell the shares and the put at T, buy both again at T); an inclusive overlap would
    chain every cycle of a run into one bet. Only a settlement at the strike hands one
    position to the next, which is what the second rule matches.

    A row without a parseable entry or exit time cannot be placed in time and is never joined.
    This is the FITNESS grouping only; order and ledger code are unchanged.
    """
    groups: list = []
    slots: dict = {}
    for i, t in enumerate(trades):
        if isinstance(t, dict):
            txn = t.get("transaction_id")
            if t.get("contract_symbol") and txn is not None:
                if txn in slots:
                    groups[slots[txn]].append(i)
                    continue
                slots[txn] = len(groups)
        groups.append([i])

    shares: dict = {}     # underlying -> [(group, entry, exit, row)]
    options: dict = {}    # underlying -> [(group, entry, exit, rows)]
    for g, rows in enumerate(groups):
        first = trades[rows[0]]
        if not isinstance(first, dict):
            continue
        entries = [_row_dt(trades[i].get("entry_time")) for i in rows]
        exits = [_row_dt(trades[i].get("exit_time")) for i in rows]
        if any(d is None for d in entries) or any(d is None for d in exits):
            continue
        if first.get("contract_symbol"):
            name = first.get("underlying_symbol") or first.get("symbol")
            if name:
                options.setdefault(str(name), []).append(
                    (g, min(entries), max(exits), [trades[i] for i in rows]))
        else:
            name = first.get("symbol")
            if name:
                shares.setdefault(str(name), []).append((g, entries[0], exits[0], first))

    parent = list(range(len(groups)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def settled_into(legs, lot_entry, lot_row) -> bool:
        lot_px = lot_row.get("entry_price")
        for leg in legs:
            strike = leg.get("strike")
            if (str(leg.get("exit_reason") or "").lower() in _DELIVERY_TRIGGERS
                    and _row_dt(leg.get("exit_time")) == lot_entry
                    and strike is not None and lot_px is not None
                    and math.isclose(float(strike), float(lot_px), rel_tol=1e-9, abs_tol=1e-9)):
                return True
        return False

    for name, lots in shares.items():
        for g_s, s_in, s_out, lot_row in lots:
            for g_o, o_in, o_out, legs in options.get(name, ()):
                if (s_in < o_out and o_in < s_out) or settled_into(legs, s_in, lot_row):
                    ra, rb = find(g_s), find(g_o)
                    if ra != rb:
                        parent[max(ra, rb)] = min(ra, rb)

    merged: dict = {}
    for g, rows in enumerate(groups):
        merged.setdefault(find(g), []).extend(rows)
    return sorted((sorted(rows) for rows in merged.values()), key=lambda rows: rows[0])


def _trades_per_year(results: dict, option_structures: bool = False) -> Optional[float]:
    """The run's trade frequency in STRUCTURES per year, or None when underivable.

    ``results["avg_trades_per_year"]`` is ``len(trades) / years`` computed in
    ``services/backtest/results.py`` -- the LEG rate. Rather than re-deriving a calendar
    denominator here (which would silently disagree with the equity cap's year span), the leg
    rate is rescaled by the structures/legs ratio, so the denominator is untouched and an
    equity-only run is bit-for-bit unchanged (every equity trade is its own structure).

    Falls back to the published leg rate when ``results`` carries no ``trades`` list -- the
    signature of a re-scored DB row, since ``backtests.results`` stores the trade list in its
    own column. Degraded (today's inflated behaviour), not broken.

    ``option_structures`` counts on the option-metric partition (``_option_structure_groups``),
    so an option CAR-family metric's trade gate counts the same bets its concentration screen
    scores. Default False: the historical partition, which every equity metric reads.
    """
    tpy = results.get("avg_trades_per_year")
    if tpy is None:
        years = _years_spanned_by_curve(results.get("equity_curve"))
        total = int(results.get("total_trades", 0) or 0)
        tpy = (total / years) if years > 0 else None
    if tpy is None:
        return None
    tpy = float(tpy)
    trades = results.get("trades")
    structures = _structure_count(trades, option_structures)
    if structures is None or not trades:
        return tpy
    return tpy * (float(structures) / float(len(trades)))


# ---------------------------------------------------------------------------
# consistent_annual_return ("car" / "goal")
# ---------------------------------------------------------------------------
def _min_with_stressed(base_fitness: float, fitness_metric: str, results: dict,
                       stress_spread_bps: float) -> float:
    """Re-score under a wider spread and keep the WORSE of the two.

    A no-op (returns ``base_fitness`` unchanged) when the stress is off, when the run has no
    usable trades, or when the base is already a sentinel -- a disqualified or wiped-out genome
    must keep its sentinel rank rather than be swapped for an ordinary negative number.

    Recurses ONCE with the stress disabled, so the stressed pass runs the identical metric code
    (win-rate factor, trade scale, cap-awareness and all) rather than a parallel reimplementation
    that could drift from it.
    """
    if stress_spread_bps <= 0:
        # Fall back to the level the RUN was configured with (echoed into results by
        # build_results). This is what makes the flag work everywhere without threading a new
        # argument through the worker protocol, the remote client and the top-N re-run path:
        # the config already crosses all of them.
        stress_spread_bps = float(results.get("stress_spread_bps") or 0.0)
    if stress_spread_bps <= 0:
        return base_fitness
    if base_fitness in (STALLED_SENTINEL, ZERO_TRADE_SENTINEL, LOW_TRADE_SENTINEL, WIPED_OUT_SENTINEL):
        return base_fitness
    stressed = stressed_results(results, stress_spread_bps)
    if stressed is None:
        return base_fitness
    return min(base_fitness, compute_fitness(fitness_metric, stressed, 0.0))


# ---------------------------------------------------------------------------------------------
# ROBUSTNESS-ADJUSTED FITNESS
# ---------------------------------------------------------------------------------------------
# REVERSAL, DELIBERATE, RECORDED. A concentration penalty in fitness was DECLINED 2026-08-06 on
# the grounds that skew is a legitimate profile and concentration belongs at deploy time. The
# 2026-08-16 robustness sweep over 84 FMPRating goal2020 results is what changed the call:
#   * 81 of 84 had top-5 trades > 40% of net P&L;
#   * 23 had top-5 > 100% -- the five best trades outweighed the ENTIRE net result, so every
#     other trade combined lost money;
#   * the headline small-band results (CAR 54-64%) were ONE position: top-1 alone was 76-79%.
# Those genomes are what an unpenalised CAR search selects for. Keeping concentration purely as a
# deploy-time check meant the GA spent its whole budget finding them and a human threw them away
# afterwards. Scoring it moves the filter INTO the search.
#
# The three screens are deliberately different in kind, because they fail differently:
#   spread        -- is the edge bigger than its transaction cost?      (re-scores finished trades)
#   monte carlo   -- does the result survive reordering the trades?     (bootstrap on the pnl list)
#   concentration -- is the result CARRIED by a handful of trades?      (share of net P&L)
# All three are POST-HOC on the finished trade list: no re-simulation, a few ms per trial. That is
# also their limit -- none can see the trades a different genome WOULD have taken.
#
# MEASURED CAVEAT (2026-08-16): the spread screen barely discriminates on these runs -- 81 of 84
# kept >80% of CAR -- because per-trade notional is only 0.8-15% of equity, so even 80bps costs a
# few points over 4 years. Expect concentration and MC to do nearly all the work here; spread only
# bites at live deployment size.

_ROBUST_MC_PATHS = int(_os.getenv("BT_ROBUST_MC_PATHS", "1000")) if False else 1000
_ROBUST_MC_SEED = 42
# top-5 share at/below which no concentration penalty applies, and the share at which it reaches
# zero. 40% is the deploy-time bar already in use; 100% is where the five best trades ARE the
# entire result.
# CONCENTRATION penalty shape: CONTINUOUS, and tending to zero as the top-5 share tends to 100%.
#
#   headroom = (DEAD - top5) / (DEAD - FREE)          # 1.0 at FREE, 0.0 at DEAD
#   factor   = clamp(headroom, 0, 1) ** EXP
#
# WHY THIS SHAPE, after two rejected ones:
#   * a LINEAR fall to a hard 0 at 100% (the original) deleted the gradient over a large region:
#     measured on opt 330, 111 of 276 trials hit it and 61 scored exactly 0.00, so selection could
#     not tell "slightly too concentrated" from "catastrophic".
#   * a FLOORED decay (floor 0.25) fixed the gradient but was too soft at the top: bt 918 -- whose
#     book is NEGATIVE without its five best trades (-1,777) -- won its band anyway, because its
#     raw fitness was 37% higher than the cleaner bt 930's.
#   * a hard GATE at 90% worked but reintroduced a cliff.
# The power curve gives all three: continuous everywhere, a real gradient across the whole 40-100
# range, and a tail that rips the score off near 100 without any discontinuity.
#
# EXP=1.5 reference points: 40% -> 1.00   55% -> 0.68   65% -> 0.50   72% -> 0.36
#                          80% -> 0.24   90% -> 0.068  95% -> 0.024  100%+ -> 0.00
#
# 100% is not an arbitrary end point: top5 >= 100% of net P&L means the book is net NEGATIVE
# without those five trades -- a sign change, not a degree. Note the Monte Carlo does NOT catch
# this (measured: bt 918 scored mc 0.95 while being negative ex-top-5), because the bootstrap
# resamples the empirical distribution and so treats the mega-winners as a repeatable feature.
# Concentration is the only screen that asks whether the edge survives REMOVING them.
_CONC_FREE_PCT = float(_os.getenv("BT_CONC_FREE_PCT", "40"))    # no penalty at or below this
_CONC_DEAD_PCT = float(_os.getenv("BT_CONC_DEAD_PCT", "100"))   # factor reaches 0 here
_CONC_EXP = float(_os.getenv("BT_CONC_EXP", "1.5"))             # >1 bites harder near DEAD
# 1.5, not 2: measured on the goal2020 corpus, EXP=2 gave the concentration factor sd(log)=2.21
# against the return metric's 0.59 -- 3.7x, i.e. the GA would optimise diversification with return
# as a tiebreaker. The factor self-attenuates as the population cleans up (opt 330: median top5
# fell 137.9% -> 50.9%, sd 2.21 -> 1.09), but at EXP=2 it still led the ranking AMONG FINALISTS,
# which is where return should decide. EXP=1.5 keeps the top-end bite (90% -> 0.068, 95% -> 0.024)
# while dropping converged influence to ~1.4x return.

#
# OPTION METRICS SCORE CONCENTRATION ON STRUCTURES (2026-09-24/25, plan Task 4).
#
# WHY STRUCTURES. The round-trip recorder emits ONE ROW PER LEG, so on the row list an iron
# condor is 4 "trades" and any run with <= 5 rows reads top5 = 100% whatever its bets were;
# offsetting legs also distort top1 (a condor's winning short leg can exceed 100% of the net).
# The soft30 trade ramp and every other count on the option metrics already use STRUCTURES
# (_trades_per_year / _structure_count); the concentration screen now reads the same partition
# (_structure_pnls), so "one bet carried the book" means one BET, not one leg. On these metrics
# the partition also joins a share lot with the overlays written against it (O_CC / O_PP /
# O_WHEEL) -- see _option_structure_groups -- and the trade gates count the same partition.
#
# A SINGLE WINNING STRUCTURE IS 100% CONCENTRATED. The screen used to return every factor 1.0
# below two rows, so one winning trade scored as PERFECTLY diversified while a 2-5-trade book
# got conc_factor 0. Under option_car_target_soft30 -- no count floor, only a linear ramp per
# bet -- that inversion made every top O_LP genome a 1-trade genome. Decided design (user,
# 2026-09-23): thin trading is PENALISED through the same concentration formula, not zeroed by a
# new hard trade floor.
#
# OPTION METRICS ONLY. ``compute_fitness``'s three option CAR-family branches pass
# ``option_structures=True``; nothing else does. The generic metrics (calmar, sharpe,
# total_return, ...) have NO trade floor, so a 1-trade equity run DOES reach this screen, and
# the equity path is frozen bit-for-bit (test_strategy_fitness_equity_frozen pins single_trade
# -> all factors 1.0). option_convex never calls the screen (see compute_fitness).


def robustness_metrics(results: dict, spread_bps: float = 0.0,
                       option_structures: bool = False) -> dict:
    """The three robustness screens for one finished run. Pure post-hoc, no re-simulation.

    Returns a dict with every component so BOTH the raw and the adjusted view are inspectable
    afterwards -- a single blended number that cannot be decomposed is not auditable.

    ``option_structures`` (the option CAR-family metrics only; see the block comment above):
    concentration and the monte-carlo resample read per-STRUCTURE P&L instead of per-row (leg)
    P&L, and a book of exactly one winning structure is scored as 100% concentrated instead of
    being skipped. False keeps the historical row-level behaviour byte for byte.
    """
    out = {"top1_pct": None, "top5_pct": None, "mc_p5": None, "mc_prob_neg": None,
           "spread_keep_pct": None, "conc_factor": 1.0, "mc_factor": 1.0, "spread_factor": 1.0}
    trades = results.get("trades") or []
    if option_structures:
        pnl = _structure_pnls(trades, option_structures=True)
    else:
        pnl = [float(t.get("pnl") or 0.0) for t in trades]
    net = sum(pnl)
    # 0 trades or a non-positive book: there is no profit to be concentrated in, and scaling a
    # loser's fitness by a <1 factor would promote it (robust_fitness leaves negatives alone).
    if net <= 0 or len(pnl) == 0:
        return out
    # One winning row on an equity metric: the historical skip, kept (frozen). On an option
    # metric one winning STRUCTURE falls through: it IS the whole result.
    if len(pnl) < 2 and not option_structures:
        return out

    # --- concentration -------------------------------------------------------------------
    srt = sorted(pnl, reverse=True)
    out["top1_pct"] = 100.0 * srt[0] / net
    out["top5_pct"] = 100.0 * sum(srt[:5]) / net
    if option_structures:
        # EXACT 100.0 where the share is 100% by definition. Float division does not guarantee
        # it: sum(srt[:5]) adds in sorted order while net added in trade order, so a book of
        # <= 5 structures can read 99.99999999999999 -- factor ~3.6e-24 instead of 0.0, which
        # ranks a 1-trade genome ABOVE an exact-0 one. Option path only (the equity path is
        # frozen, rounding and all).
        if len(pnl) <= 5:
            out["top5_pct"] = 100.0      # the five best ARE the whole book
        if len(pnl) == 1:
            out["top1_pct"] = 100.0
    t5 = out["top5_pct"]
    if t5 <= _CONC_FREE_PCT:
        out["conc_factor"] = 1.0
    else:
        headroom = (_CONC_DEAD_PCT - t5) / max(1e-9, _CONC_DEAD_PCT - _CONC_FREE_PCT)
        out["conc_factor"] = max(0.0, min(1.0, headroom)) ** _CONC_EXP

    # --- monte carlo: resample the TRADE ORDER ------------------------------------------
    # Bootstrap the pnl_pct sequence. This asks "was the equity path luck of ordering?" -- it
    # CANNOT see that one huge winner is a single position (resampling redraws it), which is
    # exactly why the concentration screen above exists alongside it.
    # Under ``option_structures`` the resample draws STRUCTURES (legs' equity-relative pnl_pct
    # summed per transaction), not legs: the legs of one structure are one bet, and drawing them
    # independently would split a hedge -- a condor's winning short leg without the wing that
    # capped it -- inventing paths the strategy cannot produce. One structure leaves size 1, so
    # the resample skips itself below: a trade-ORDER shuffle of one bet has nothing to reorder,
    # and mc_factor stays a neutral 1.0 rather than a fabricated verdict -- concentration is the
    # screen that speaks for a single bet.
    try:
        import numpy as _np
        if option_structures:
            pct = _np.array(_structure_pnls(trades, "pnl_pct", option_structures=True),
                            dtype=float) / 100.0
        else:
            pct = _np.array([float(t.get("pnl_pct") or 0.0) for t in trades], dtype=float) / 100.0
        if pct.size >= 2 and _np.isfinite(pct).all():
            rng = _np.random.default_rng(_ROBUST_MC_SEED)
            idx = rng.integers(0, pct.size, size=(_ROBUST_MC_PATHS, pct.size))
            finals = _np.prod(1.0 + pct[idx], axis=1)
            out["mc_p5"] = float(_np.percentile(finals, 5) - 1.0) * 100.0
            out["mc_prob_neg"] = float((finals < 1.0).mean())
            # full credit when the 5th percentile is still positive; zero when a majority of
            # reorderings lose money.
            pn = out["mc_prob_neg"]
            out["mc_factor"] = 0.0 if pn >= 0.5 else (1.0 - pn / 0.5)
            if out["mc_p5"] is not None and out["mc_p5"] <= 0:
                out["mc_factor"] *= 0.5      # a negative left tail is a real demerit, not fatal
    except Exception:  # noqa: BLE001 -- a degenerate trade list must not kill a trial
        pass

    # --- spread --------------------------------------------------------------------------
    if spread_bps and spread_bps > 0:
        st = stressed_results(results, spread_bps)
        if st is not None:
            base_car = float(results.get("annualized_return") or 0.0)
            st_car = float(st.get("annualized_return") or 0.0)
            if base_car > 0:
                keep = 100.0 * st_car / base_car
                out["spread_keep_pct"] = keep
                out["spread_factor"] = max(0.0, min(1.0, keep / 100.0))
    return out


def robust_fitness(base_fitness: float, results: dict, spread_bps: float = 0.0,
                   option_structures: bool = False) -> tuple:
    """(adjusted_fitness, components). Multiplicative, so a genome must clear ALL THREE screens.

    Sentinels pass through untouched: a disqualified or wiped-out genome keeps its sentinel RANK
    rather than being replaced by an ordinary small number that would sort above a real loser.
    A NEGATIVE base is returned unchanged too -- multiplying a negative by a <1 factor would make
    a bad genome look BETTER, which is the classic sign-flip bug in penalty schemes.
    """
    comp = robustness_metrics(results, spread_bps, option_structures)
    if base_fitness in (STALLED_SENTINEL, ZERO_TRADE_SENTINEL, LOW_TRADE_SENTINEL, WIPED_OUT_SENTINEL):
        return base_fitness, comp
    if base_fitness <= 0:
        return base_fitness, comp
    factor = comp["conc_factor"] * comp["mc_factor"] * comp["spread_factor"]
    return base_fitness * factor, comp


def stressed_results(results: dict, stress_spread_bps: float) -> Optional[dict]:
    """A shallow copy of ``results`` re-scored as if the spread were ``stress_spread_bps`` WIDER.

    WHY. A genome whose per-trade edge barely clears the assumed spread looks excellent at the
    modelled cost and collapses at a slightly higher one. Measured across 90 top-N runs, the
    worst offender went from +43.7%/yr to -12.4%/yr on +40bps while a low-turnover run moved
    11.4 -> 8.3. Ranking on the stressed score selects against that fragility directly, instead
    of via a proxy like average win size (which correlates at -0.85 but misses turnover).

    WHAT IT IS NOT. This does NOT re-simulate. ``apply_spread_cost`` deducts a round-trip cost
    from each trade's equity-relative pnl_pct and the equity path is rebuilt from those; WHICH
    trades happened is unchanged. At a genuinely wider spread some marginal winners would have
    stopped out instead and sizing would have shifted, so this UNDERSTATES the damage. That is
    the conservative direction for a robustness screen, and it is what makes it cost ~1ms rather
    than another full backtest -- but it is not a substitute for re-running a finalist for real.

    Returns None when the run has no usable trades, so the caller can fall back to the
    unstressed fitness rather than score a genome on an empty path.
    """
    trades = results.get("trades") or []
    if not trades or stress_spread_bps <= 0:
        return None
    from app.services.backtest.monte_carlo import (
        _path_metrics, apply_spread_cost, equity_path_from_trade_pcts,
    )

    initial = float(results.get("initial_capital") or 0.0)
    if initial <= 0:
        eq = results.get("equity_curve") or []
        initial = float(eq[0].get("equity")) if eq and eq[0].get("equity") else 0.0
    if initial <= 0:
        return None

    years = _years_spanned_by_curve(results.get("equity_curve"))
    adjusted = apply_spread_cost(trades, initial, float(stress_spread_bps))
    path = equity_path_from_trade_pcts(adjusted, initial)
    metrics = _path_metrics(path, initial, years) if years > 0 else None
    if not metrics:
        return None

    out = dict(results)
    # MUST clear the request, or the inner compute_fitness reads it back off this copy and
    # stresses again -- unbounded recursion. Passing 0.0 explicitly is not enough, because the
    # config-echo fallback in _min_with_stressed consults the dict when the argument is 0.
    out["stress_spread_bps"] = 0.0
    # MUST clear the robustness request too, for the same config-echo reason: _min_with_stressed
    # re-scores this copy with robust=None, so _maybe_robust would read robust_fitness=True back
    # off it and multiply the STRESSED score by concentration x Monte Carlo, and the outer
    # _maybe_robust then multiplies the min by them again (both applied twice whenever the
    # adjusted stressed score undercut the base -- nearly always once conc x mc < 1, even for a
    # metric this function does not restate; fixed 2026-11-09). The factors belong once, outside:
    # min(base, stressed) x conc x mc x spread. robustness_metrics' spread screen reads only
    # annualized_return off this copy, so it is unaffected.
    out["robust_fitness"] = False
    car = metrics.get("annualized_return")
    out["annualized_return"] = car
    # Overwrite BOTH: _consistent_annual_return prefers the adjusted figure whenever a profit
    # cap is active, so leaving the adjusted key at its unstressed value would silently ignore
    # the stress on every capped run -- i.e. on the whole grid.
    if "adjusted_annualized_return" in out:
        out["adjusted_annualized_return"] = car
    out["max_drawdown"] = metrics.get("max_drawdown")

    # TOTAL RETURN AND CALMAR, restated from the SAME stressed path (2026-09-02, plan Task 14b
    # item 6). Until now this function restated only the annualised return and the drawdown, so
    # a stressed pass for ``total_return``/``return``/``calmar_ratio`` re-read the COPIED,
    # UNSTRESSED value off ``dict(results)`` and ``min(base, stressed)`` was inert -- the flag
    # looked applied and changed nothing. Measured, not assumed: it moves six equity frozen
    # literals (see that file's header), all of them stress cases that were freezing the inert
    # 119.7.
    #
    # THE ARITHMETIC IS THE UNSTRESSED ONE, not ``_path_metrics``'s convenience calmar.
    # ``results.py`` divides by ``max(|dd|, _MIN_DRAWDOWN_FLOOR_PCT)`` -- a floor that stops a
    # never-dipping curve producing an absurd ratio -- while ``_path_metrics`` divides by the
    # raw |dd|. Taking its ``calmar`` verbatim would compare a floored number against an
    # unfloored one inside ``min()``, which is not a stress, it is a units mismatch. The floor
    # constant is IMPORTED rather than copied so the two can never drift.
    from app.services.backtest.results import _MIN_DRAWDOWN_FLOOR_PCT

    final_equity = float(metrics["final_equity"])
    dd = metrics["max_drawdown"]
    out["total_return"] = (final_equity - initial) / initial * 100.0
    # No ``if dd else 0.0`` here, and that is the faithful half: ``results.py`` guards on
    # ``dd_values`` -- whether a drawdown SERIES exists at all -- not on the drawdown being
    # non-zero, and we have just computed a path, so the series exists. A never-dipping stressed
    # path is calmar = car / the 1% floor, exactly as the unstressed pass would score it;
    # returning 0.0 there would be ``_path_metrics``'s convenience convention, not this metric's.
    out["calmar_ratio"] = car / max(abs(float(dd)), _MIN_DRAWDOWN_FLOOR_PCT)
    # Same adjusted-key reasoning as ``adjusted_annualized_return`` above: the return-based
    # metrics prefer the adjusted figure whenever a profit cap is active, so leaving these at
    # their unstressed values would silently ignore the stress on every capped run.
    if "adjusted_total_return" in out:
        out["adjusted_total_return"] = out["total_return"]
    if "adjusted_calmar_ratio" in out:
        out["adjusted_calmar_ratio"] = out["calmar_ratio"]

    # Synthesize a dated curve at trade exits so the CONSISTENCY term is measured on the
    # stressed path too. Sparser than the real per-bar curve, but _calendar_year_returns only
    # reads the last point of each calendar year, which this preserves. Falls back to the
    # unstressed curve if exit times are unavailable.
    pts = []
    for t, equity in zip(trades, path[1:]):
        ts = t.get("exit_time") or t.get("entry_time")
        if ts is None:
            pts = []
            break
        pts.append({"date": ts, "equity": equity})
    if pts:
        out["equity_curve"] = pts
    # The per-year trade floor counts WHICH trades were opened in each calendar year, and a wider
    # spread changes none of them. Pin the buckets of the REAL curve: the synthesized curve above
    # starts at the first exit and ends at the last, so a silent year vanishes from it and two
    # exits minutes apart make a zero-length bucket (ZeroDivisionError in _year_gate, 56 trials of
    # the goal2027 run on 2026-11-11).
    out[_PINNED_YEAR_BUCKETS] = _year_trade_buckets(results)
    return out


def _consistent_annual_return(results: dict) -> float:
    """Fitness aligned with the trading goal: ~30%/yr EVERY year, ~30 trades/yr, dd <= 20% ok.

    fitness = base x dd_guard x consistency x trade_gate, where:

    * year_gate -- ``_year_gate``: weakest calendar-year bucket's structures opened / floor (12, pro-rated
      for a partial bucket), clamped to [0, 1]; a silent year is 0. 1.0 when no trade list / curve.

    * base — ``adjusted_annualized_return`` when a profit cap is active (same adjusted-metric
      switch as the other return metrics: a lucky mega-winner must not win the search), else
      ``annualized_return``. Both are %/yr.
    * trade_gate — a PROPORTIONAL ramp, ``clamp(avg_trades_per_year / 30, 0.0, 1.0)``, not a hard
      cliff: a 15-trades/yr config scores at 0.5x, a 3-trades/yr config at 0.1x, full credit only
      at >=30/yr. This gives the GA a gradient to climb toward the trade-frequency target instead
      of a flat disqualification, where every below-floor config (29/yr or 0.3/yr alike) scored
      identically and crossover/mutation had no signal to distinguish "close" from "nowhere
      close". ``avg_trades_per_year`` missing is derived as total_trades / calendar-years spanned
      by the equity curve; if that too is underivable, the config is disqualified with
      ``LOW_TRADE_SENTINEL`` (a genuine data problem, not a thin-trading config).
    * dd_guard — 20/max(|max_drawdown|, 1%): CONTINUOUS in drawdown, exactly 1.0 at 20%, >1
      below it (10% dd -> x2.0) and <1 above it (30% dd -> x0.667, unchanged from before
      2026-08-04). 20% is the reference risk budget, not a cliff — lower drawdown scores
      strictly better, which the previous "flat 1.0 below 20%" form did not do.
    * consistency — clamp(worst_year / mean_year, 0.25, 1.0) over CALENDAR-YEAR returns from
      the equity curve. Equal years (30, 30, 30) -> 1.0 (no penalty); an uneven (50, 10, 50)
      -> 10 / 36.67 = 0.27 (a 50/10 profile is worth ~a quarter of its headline return); a
      negative year while the mean is positive drives worst/mean negative -> clamps to the
      0.25 floor (penalized hard, but the return signal still orders configs). When
      mean_year <= 0 the factor is 1.0 — the low/negative base already sinks the config, and
      scaling a negative would wrongly reward inconsistency. Partial calendar years at the
      run's start/end shorter than ~6 months are merged into their neighbor year so a 2-week
      stub can't fake a "bad year".

    A NEGATIVE base is returned unfactored: multiplying a negative by <1.0 factors (dd_guard,
    consistency, OR trade_gate) would IMPROVE a losing config, flipping the penalty's sign.

    NOTE: the external ``fitness_trade_scale`` multiplier is intentionally NOT applied to this
    metric (compute_fitness returns before that block) — trade_gate replaces it.
    """
    # --- wipe-out: a measured drawdown of 100% or more is terminal, checked FIRST ----------------
    # Mirrors the option metrics. The engine's own stop (net liquidation <= 0, or a capped run
    # losing the whole cap) sets account_wiped_out and compute_fitness returns before this, but
    # the intraday drawdown refinement can measure a deeper drawdown than the daily snapshots
    # did, so the measured figure is checked here too. Before 2026-11 this only cost dd_guard
    # (x0.2 at 100%) instead of disqualifying.
    dd = abs(float(results.get("max_drawdown") or 0.0))
    if dd >= _CONVEX_WIPED_OUT_DD_PCT:
        return WIPED_OUT_SENTINEL

    # --- base: (adjusted) annualized return, %/yr ---------------------------------------------
    if results.get("profit_cap_pct") or results.get("profit_share_cap_pct"):
        base = results.get("adjusted_annualized_return")
        if base is None:
            base = results.get("annualized_return")
    else:
        base = results.get("annualized_return")
    if base is None or (isinstance(base, float) and (math.isnan(base) or math.isinf(base))):
        return ZERO_TRADE_SENTINEL
    base = float(base)

    # --- trade gate: proportional ramp toward 30 trades/yr (no hard cliff) --------------------
    # STRUCTURES per year, not legs (see _trades_per_year): an iron condor is one bet the
    # round-trip recorder emits as four rows, so the leg rate let three condors a year clear
    # the 12/yr disqualification floor and 7.5 a year earn full credit.
    tpy = _trades_per_year(results)
    if tpy is None:
        return LOW_TRADE_SENTINEL  # genuinely no trade-frequency data to score against
    # Per-run objective, defaulting to the module constants. run_daily_backtest stamps these from
    # the expert's own class attributes when it declares them, so one expert's cadence cannot
    # re-scale another's fitness (see _car_trade_thresholds_for_experts).
    _floor = float(results.get("car_hard_min_trades_per_year") or _CAR_HARD_MIN_TRADES_PER_YEAR)
    _ramp = float(results.get("car_min_trades_per_year") or _CAR_MIN_TRADES_PER_YEAR)
    if float(tpy) < _floor:
        return LOW_TRADE_SENTINEL          # disqualified: too few trades to evidence anything
    trade_gate = min(max(float(tpy) / _ramp, 0.0), 1.0)

    # Per-calendar-year floor: recorded for every run that reaches here, APPLIED to a positive base only.
    year_gate = _year_gate(results)

    if base <= 0:
        return base  # unfactored: penalty factors on a negative would flip its sign

    # --- drawdown guard -------------------------------------------------------------------------
    # CONTINUOUS, not a cliff (changed 2026-08-04). The old form was
    #     1.0 if dd <= 20 else 20/dd
    # which read "20% drawdown is acceptable" but IMPLEMENTED "everything below 20% is equally
    # good" -- a different claim. It left the search indifferent between a 4% and a 19% drawdown,
    # and because higher drawdown usually carries higher return (which ``base`` rewards in full
    # while the guard stayed silent), it actively PREFERRED the riskier genome as long as it kept
    # under the cap. Measured on the aborted goal2020 pass: S2 scored 2.86 on 32% drawdowns while
    # LOSING money in two of five years, while S1 at a third of the drawdown earned nothing for
    # being safer.
    #
    # Identical to the old formula above the reference; only the blind region below it changes,
    # and it is still exactly 1.0 AT the reference so "20% is the risk budget" survives as a
    # reference point instead of a cliff.
    #
    # The floor is a DIVIDE-BY-ZERO RAIL, not a policy knob: without it dd -> 0 sends fitness to
    # infinity. It is deliberately small (1%) because a larger floor would simply relocate the
    # flaw being fixed -- every drawdown below it flattened to one value. At 1% it effectively
    # never binds (observed drawdowns run 8.5-34%), so the metric stays continuous across the
    # whole realistic range.
    #
    # NOTE: this makes CAR risk-ADJUSTED rather than risk-capped, so it now behaves much like the
    # `consistent_calmar` proposed in docs/plans/2026-07-29-regime-risk-scaling-overlay.md -- one
    # fix serves both and no second metric is needed. CAR fitness numbers from BEFORE this change
    # are NOT comparable with numbers after it; rankings within a single run still are.
    dd_guard = min(_CAR_DD_REFERENCE / max(dd, _CAR_DD_FLOOR), _CAR_DD_GUARD_MAX)

    # --- yearly consistency ----------------------------------------------------------------------
    # LOUD on a MISSING curve. `consistency` is measured from calendar-year returns off the
    # equity curve; with no curve _calendar_year_returns returns [] and _consistency_factor
    # falls back to 1.0 -- a silent no-penalty default that INFLATES fitness. Measured
    # 2026-08-16 while re-scoring stored rows: 19.04 against the true 4.76, a 4x overstatement,
    # and it looked entirely plausible. The trap is specific to re-scoring from the DB, because
    # `backtests.results` deliberately EXCLUDES the curve (it lives in its own column), so a
    # caller that passes the blob straight back in gets no curve and no warning.
    # An ABSENT KEY is a caller error and raises; a curve that is present but too short to
    # measure (a sub-year run) keeps the documented 1.0 -- that case carries no consistency
    # information and is not a mistake.
    # Narrowed 2026-08-17: fire ONLY when the caller supplied a TRADES LIST but no curve. That is
    # exactly the half-restored-DB-row signature (both live in their own columns; restoring one and
    # not the other is the mistake). A synthetic fixture that carries neither is a legitimate
    # caller asking for the base metric, and the "no curve -> consistency 1.0" fallback is its
    # DOCUMENTED behaviour -- 20 existing tests assert it, and the first version of this guard
    # broke every one of them.
    if results.get("trades") and "equity_curve" not in results:
        raise ValueError(
            "consistent_annual_return requires results['equity_curve'] to measure the "
            "consistency factor, and the key is absent. If you are re-scoring a stored "
            "Backtest, note that `results` excludes the curve -- restore it from the "
            "equity_curve column first, or the score is silently inflated (~4x when the run "
            "has an uneven year)."
        )
    consistency = _consistency_factor(_calendar_year_returns(results.get("equity_curve")))
    return base * dd_guard * consistency * trade_gate * (1.0 if year_gate is None else year_gate)


def _option_dd_penalty(dd: float) -> float:
    """The SUPERLINEAR drawdown factor: ``(REFERENCE / max(|dd|, FLOOR)) ** EXPONENT``.

    Reads the MAGNITUDE: ``max_drawdown`` is recorded negative (``results._drawdown_curve``),
    but a positive spelling must score identically rather than inverting the penalty.

    Exactly 1.0 at the 20% reference, 16.0 at or below the 5% floor, 0.444 at 30%, 0.25 at 40%.
    Non-increasing everywhere and strictly decreasing above the floor. See the constants above
    for why the shape is a closed form on the measured drawdown and why the floor, not a
    multiplicative cap, is what bounds it.
    """
    return (_OCAR_DD_REFERENCE / max(abs(float(dd)), _OCAR_DD_FLOOR)) ** _OCAR_DD_EXPONENT


def _option_consistent_annual_return(results: dict) -> float:
    """OPTION-ONLY goal metric: ``base x dd_penalty x consistency x trade_gate``.

    A near-copy of ``_consistent_annual_return`` differing in TWO terms -- the drawdown
    factor is ``_option_dd_penalty`` (superlinear) rather than the linear, capped ``dd_guard``,
    and a measured drawdown >= 100% returns WIPED_OUT_SENTINEL outright (2026-08-29: the
    squared penalty alone still scored a bust genome +1.6).
    Every other term (the adjusted-base switch under profit caps, the proportional trade gate
    and its hard floor, the per-run cadence overrides, the calendar-year consistency factor and
    its missing-curve guard, the unfactored negative-base early return) is intentionally
    identical, and ``test_strategy_fitness_option_car.py`` pins that with a ratio test so the
    two cannot drift apart on a term nobody meant to touch.

    IT IS A COPY, NOT A REFACTOR, ON PURPOSE. Factoring the shared body out would have edited
    ``_consistent_annual_return`` while non-option grids were mid-run, and the equity path had
    to stay bit-identical -- see tests/test_strategy_fitness_equity_frozen.py. Fold the two
    together when no grid is running.

    AND HERE IS WHAT THAT COSTS, so the next person can price it. The two were written in
    different worktrees and the copy silently missed a fix: the trade gate read
    ``avg_trades_per_year`` (the LEG rate) for weeks after its twin had been switched to
    ``_trades_per_year`` (STRUCTURES), so three iron condors a year cleared the 12/yr floor on
    the one metric whose whole population is multi-leg. The ratio test in
    ``test_strategy_fitness_option_car.py`` did not catch it because it varies the drawdown,
    and ``test_strategy_fitness_structure_count.py`` only exercised the equity twin. Both gaps
    are now closed -- the latter asserts the two metrics agree on the trade gate, and a drift
    guard there refuses ANY read of ``avg_trades_per_year`` outside ``_trades_per_year``.

    Scores from this metric are NOT comparable with plain ``consistent_annual_return`` scores.

    NOTE ON THE DRAWDOWN READ. ``_consistent_annual_return`` uses
    ``abs(float(results.get("max_drawdown") or 0.0))``, whose ``or 0.0`` would turn an
    unmeasurable drawdown into the MAXIMUM reward. That branch was traced and is unreachable:
    ``results._compute_metrics`` emits ``max_drawdown`` unconditionally through ``_finite``,
    which RAISES on None/NaN rather than coercing, and every path into ``compute_fitness``
    (the GA trial worker, the in-process fitness_function, the launcher top-N re-score, the
    remote /submit-trial-full round trip, and ``stressed_results``, whose
    ``monte_carlo._path_metrics`` always returns the key) goes through it. So the equity metric
    is not silently defective and no guard was added there. This metric nonetheless RAISES
    rather than defaulting, because a caller that manages to produce an absent, None or
    non-finite drawdown is passing something no live producer emits and that this metric --
    whose whole purpose is pricing drawdown -- cannot honestly score. A measured 0.0 is a real
    value and is scored via the floor, not treated as missing.
    """
    # --- superlinear drawdown penalty: READ AND DISQUALIFY FIRST, LITERALLY FIRST --------------
    # F9(a), 2026-08-30 (option-program-review-findings.md): originally this sat AFTER the
    # trade gate and the `base <= 0` early return below it, which let a wiped-out genome escape
    # WIPED_OUT_SENTINEL through either of them -- a dd>=100 genome with a losing return hit
    # `base <= 0` and returned an ordinary small negative (ranking ABOVE both sentinels), and a
    # dd>=100 genome under the trade floor hit LOW_TRADE_SENTINEL (-1e8), which numerically
    # OUTRANKS WIPED_OUT_SENTINEL (-2e9) and even ZERO_TRADE_SENTINEL (-1e9) -- "a 3-trade
    # blow-up outranks never trading". A first fix moved it ahead of both, but left it AFTER
    # the `base` derivation's own ZERO_TRADE_SENTINEL return -- unreachable from any live
    # producer (results._compute_metrics always emits max_drawdown, so an absent/NaN base
    # combined with a valid, wiped drawdown cannot occur in practice), but it made the stated
    # invariant -- a wiped account ranks WORST of all, ahead of every other early return in this
    # function -- true only for the returns that happen to come after it, not literally. Review
    # fix, 2026-08-30: moved to the top of the function body, ahead of `base` too, so the
    # invariant holds unconditionally rather than by scope. The not-finite/absent guards are
    # unchanged.
    dd_raw = results.get("max_drawdown")
    if dd_raw is None:
        raise ValueError(
            "option_consistent_annual_return requires results['max_drawdown'] and it is "
            "absent or None. An unmeasurable drawdown is not a zero drawdown: defaulting it "
            "would hand this genome the largest multiplier the metric can produce."
        )
    try:
        dd = abs(float(dd_raw))
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"option_consistent_annual_return: max_drawdown is not numeric: {dd_raw!r}"
        ) from e
    if not math.isfinite(dd):
        raise ValueError(
            f"option_consistent_annual_return: max_drawdown is not finite ({dd_raw!r}). The "
            f"run produced nonsense and is rejected rather than scored as risk-free."
        )
    if dd >= _OCAR_WIPED_OUT_DD_PCT:
        # Total loss is terminal. Ranked WORSE than never trading (ZERO_TRADE_SENTINEL) and
        # worse than a data-thin disqualification (LOW_TRADE_SENTINEL), same as an
        # engine-flagged wipeout. See _OCAR_WIPED_OUT_DD_PCT for why the flag alone does not
        # catch this, and the block comment above for why this check must run before both
        # early returns below it.
        return WIPED_OUT_SENTINEL

    # --- base: (adjusted) annualized return, %/yr ---------------------------------------------
    if results.get("profit_cap_pct") or results.get("profit_share_cap_pct"):
        base = results.get("adjusted_annualized_return")
        if base is None:
            base = results.get("annualized_return")
    else:
        base = results.get("annualized_return")
    if base is None or (isinstance(base, float) and (math.isnan(base) or math.isinf(base))):
        return ZERO_TRADE_SENTINEL
    base = float(base)

    # --- trade gate: proportional ramp, hard floor below it -----------------------------------
    # STRUCTURES per year, not legs (see _trades_per_year, which also carries the fallback to
    # the equity-curve-derived rate this used to inline). Until 2026-08-26 this read
    # ``avg_trades_per_year`` directly -- the LEG rate, since the round-trip recorder emits one
    # row per leg and an iron condor is four. Three condors a year therefore cleared the 12/yr
    # disqualification floor and 7.5 a year earned full credit: the same defect Track C fixed
    # in ``_consistent_annual_return``, still live here only because this near-copy was written
    # in a different worktree and never got the substitution.
    #
    # It matters MORE here than there. This is the DEFAULT metric for pure-option grids
    # (``_resolve_fitness``), where multi-leg structures are not an edge case but the entire
    # population, so the inflation applied to essentially every genome being ranked.
    tpy = _trades_per_year(results, option_structures=True)
    if tpy is None:
        return LOW_TRADE_SENTINEL  # genuinely no trade-frequency data to score against
    _floor = float(results.get("car_hard_min_trades_per_year") or _CAR_HARD_MIN_TRADES_PER_YEAR)
    _ramp = float(results.get("car_min_trades_per_year") or _CAR_MIN_TRADES_PER_YEAR)
    if float(tpy) < _floor:
        return LOW_TRADE_SENTINEL          # disqualified: too few trades to evidence anything
    trade_gate = min(max(float(tpy) / _ramp, 0.0), 1.0)

    if base <= 0:
        return base  # unfactored: penalty factors on a negative would flip its sign

    dd_penalty = _option_dd_penalty(dd)

    # --- yearly consistency -------------------------------------------------------------------
    # Same loud guard as CAR: re-scoring a stored Backtest whose equity_curve column was not
    # restored silently inflates this factor to 1.0 (measured 4x overstatement).
    if results.get("trades") and "equity_curve" not in results:
        raise ValueError(
            "option_consistent_annual_return requires results['equity_curve'] to measure the "
            "consistency factor, and the key is absent. If you are re-scoring a stored "
            "Backtest, note that `results` excludes the curve -- restore it from the "
            "equity_curve column first, or the score is silently inflated (~4x when the run "
            "has an uneven year)."
        )
    consistency = _consistency_factor(_calendar_year_returns(results.get("equity_curve")))
    return base * dd_penalty * consistency * trade_gate




# ---------------------------------------------------------------------------
# option_car_over_risk: the ~50%-CAR-with-drawdown-tolerance metric
# ---------------------------------------------------------------------------
def _option_car_over_risk_dd_factor(dd: float) -> float:
    """The drawdown factor: ``1/sqrt(max(|dd|, FLOOR))`` times the high-drawdown penalty.

    Reads the MAGNITUDE (``max_drawdown`` is recorded negative by ``results._drawdown_curve``,
    but a positive spelling must score identically rather than inverting the shape), exactly as
    ``_option_dd_penalty`` and ``_convex_dd_factor`` do.

    Flat at ``1/sqrt(10) = 0.3162`` for every drawdown at or below the 10% floor, strictly
    decreasing above it, exactly ``1/sqrt(40) = 0.1581`` at the 40% tolerance (the penalty is
    1.0 there, so the factor is continuous through the knee), and decaying faster than
    ``1/sqrt(dd)`` beyond it -- 0.1005 at 50%, 0.0516 at 70%.

    Lives as its own function so the SHAPE is testable without constructing a results dict.
    """
    _dd = max(abs(float(dd)), _OCR_DD_FLOOR)
    factor = 1.0 / math.sqrt(_dd)
    if _dd > _OCR_DD_TOLERANCE:
        factor *= (_OCR_DD_TOLERANCE / _dd) ** _OCR_DD_EXPONENT
    return factor


def _option_car_over_risk(results: dict) -> float:
    """OPTION-ONLY goal metric: ``base / sqrt(dd) x high_dd_penalty x consistency x trade_gate``.

    THE OBJECTIVE. ~50% annualised return on the option book, with a genuine tolerance for a
    larger drawdown (operator, 2026-09-17). See the ``_OCR_*`` constants above for the measured
    reason ``option_consistent_annual_return`` could not express it: its squared penalty pays up
    to 16x for a tiny drawdown, which ranked a 10.6%-CAR / 8.9%-DD grinder ~2.4x ABOVE a
    50%-CAR / 30%-DD genome, and the first gated stage-1 job duly converged on the grinders.

    THE PROPERTIES THIS METRIC IS FOR, each pinned by its own test in
    ``tests/test_strategy_fitness_car_over_risk.py``:

      * 80% CAR at 40% DD ranks ABOVE the 50%/30% target (12.65 vs 9.13). More return bought at
        a drawdown still inside the tolerance is "interesting", not a disqualification.
      * 120% CAR at 70% DD ranks BELOW the target (6.20). Reckless is DEMOTED, not banned: the
        region still scores, so the GA has a gradient leading out of it rather than a cliff.
      * 25% CAR at 10% DD does NOT outrank the target (7.91 vs 9.13). A pure ratio metric would
        have tied them -- Calmar is scale-free and therefore indifferent to how much return is
        on the table. The ``sqrt`` is what makes return the stronger term and breaks that tie
        in favour of the genome that actually earns 50%.
      * The stopped job's winner (10.6% CAR at 8.9% DD) lands near LAST (3.35).

    EVERYTHING ELSE IS ``_option_consistent_annual_return``'s BEHAVIOUR, TERM FOR TERM, IN THE
    SAME ORDER: the read-and-disqualify drawdown guard FIRST (absent/None/non-numeric/non-finite
    raise; >= 100% returns WIPED_OUT_SENTINEL), the profit-cap-aware base switch, the
    STRUCTURES-per-year trade gate with its hard floor and per-run cadence overrides, the
    unfactored negative-base early return, and the loud missing-equity_curve guard before the
    consistency factor. Only the drawdown factor differs.

    IT IS A COPY, NOT A REFACTOR, ON PURPOSE -- the same decision, for the same reason, as the
    copy it was made from: factoring the shared body out would edit
    ``_option_consistent_annual_return`` and ``_consistent_annual_return``, both of which are
    frozen bit-for-bit by tests (``test_strategy_fitness_option_car.py``,
    ``test_strategy_fitness_equity_frozen.py``) because grids ranked under them are banked.
    Fold all three together when nothing is running. AND HERE IS WHAT THAT COSTS, so the next
    person can price it: the previous copy silently missed the ``avg_trades_per_year`` ->
    ``_trades_per_year`` (legs -> STRUCTURES) fix for weeks. This copy takes
    ``_trades_per_year`` from the start, and ``test_strategy_fitness_structure_count.py``'s
    drift guard refuses any read of ``avg_trades_per_year`` outside that helper.

    Scores from this metric are NOT comparable with ``consistent_annual_return`` scores, NOT
    comparable with ``option_consistent_annual_return`` scores, and NOT comparable with
    ``option_convex`` scores. It is a different objective, not a rescaling of the same one: it
    ranks a 50%/30% genome above a 25%/10% one, which the option CAR metric ranks the other way.
    Never put two of these side by side in one table.
    """
    # --- drawdown: READ AND DISQUALIFY FIRST, LITERALLY FIRST ---------------------------------
    # Same placement and the same reasoning as _option_consistent_annual_return (F9(a),
    # 2026-08-30): ahead of `base` and ahead of the trade gate, so the invariant "a measured
    # wipeout ranks WORST of every disqualification this metric can produce"
    # (WIPED_OUT_SENTINEL < ZERO_TRADE_SENTINEL < LOW_TRADE_SENTINEL < 0) holds unconditionally
    # rather than by scope. A losing wiped genome must not escape through `base <= 0`, and a
    # thin-trading wiped genome must not escape through LOW_TRADE_SENTINEL (-1e8), which is
    # numerically ABOVE WIPED_OUT_SENTINEL (-2e9).
    dd_raw = results.get("max_drawdown")
    if dd_raw is None:
        raise ValueError(
            "option_car_over_risk requires results['max_drawdown'] and it is "
            "absent or None. An unmeasurable drawdown is not a zero drawdown: defaulting it "
            "would hand this genome the largest multiplier the metric can produce."
        )
    try:
        dd = abs(float(dd_raw))
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"option_car_over_risk: max_drawdown is not numeric: {dd_raw!r}"
        ) from e
    if not math.isfinite(dd):
        raise ValueError(
            f"option_car_over_risk: max_drawdown is not finite ({dd_raw!r}). The "
            f"run produced nonsense and is rejected rather than scored as risk-free."
        )
    if dd >= _OCAR_WIPED_OUT_DD_PCT:
        # Total loss is terminal, and it is terminal HERE more than anywhere: this metric
        # deliberately tolerates large drawdowns, so without the cutoff a +3000% genome at
        # -100% would still score positively and keep breeding. Shares _OCAR_WIPED_OUT_DD_PCT
        # because "the account is gone" is a property of the run, not of the objective.
        return WIPED_OUT_SENTINEL

    # --- base: (adjusted) annualized return, %/yr ---------------------------------------------
    if results.get("profit_cap_pct") or results.get("profit_share_cap_pct"):
        base = results.get("adjusted_annualized_return")
        if base is None:
            base = results.get("annualized_return")
    else:
        base = results.get("annualized_return")
    if base is None or (isinstance(base, float) and (math.isnan(base) or math.isinf(base))):
        return ZERO_TRADE_SENTINEL
    base = float(base)

    # --- trade gate: proportional ramp, hard floor below it -----------------------------------
    # STRUCTURES per year, not legs (see _trades_per_year). An iron condor is ONE bet and four
    # rows; reading the published leg rate here would inflate essentially every genome in a
    # pure-option population, which is the exact defect the previous copy shipped with.
    tpy = _trades_per_year(results, option_structures=True)
    if tpy is None:
        return LOW_TRADE_SENTINEL  # genuinely no trade-frequency data to score against
    _floor = float(results.get("car_hard_min_trades_per_year") or _CAR_HARD_MIN_TRADES_PER_YEAR)
    _ramp = float(results.get("car_min_trades_per_year") or _CAR_MIN_TRADES_PER_YEAR)
    if float(tpy) < _floor:
        return LOW_TRADE_SENTINEL          # disqualified: too few trades to evidence anything
    trade_gate = min(max(float(tpy) / _ramp, 0.0), 1.0)

    if base <= 0:
        return base  # unfactored: penalty factors on a negative would flip its sign

    dd_factor = _option_car_over_risk_dd_factor(dd)

    # --- yearly consistency -------------------------------------------------------------------
    # Same loud guard as CAR and option_car: re-scoring a stored Backtest whose equity_curve
    # column was not restored silently inflates this factor to 1.0 (measured 4x overstatement).
    if results.get("trades") and "equity_curve" not in results:
        raise ValueError(
            "option_car_over_risk requires results['equity_curve'] to measure the "
            "consistency factor, and the key is absent. If you are re-scoring a stored "
            "Backtest, note that `results` excludes the curve -- restore it from the "
            "equity_curve column first, or the score is silently inflated (~4x when the run "
            "has an uneven year)."
        )
    consistency = _consistency_factor(_calendar_year_returns(results.get("equity_curve")))
    return base * dd_factor * consistency * trade_gate


# ---------------------------------------------------------------------------
# option_car_target: the "CAR > 35 AND CAR > DD" metric
# ---------------------------------------------------------------------------
def _option_car_target_dd_penalty(dd: float) -> float:
    """The high-drawdown penalty: 1.0 up to the 40% tolerance, ``(40/dd)**1.5`` beyond it.

    Reads the MAGNITUDE (``max_drawdown`` is recorded negative by ``results._drawdown_curve``,
    but a positive spelling must score identically rather than inverting the shape), exactly as
    ``_option_dd_penalty``, ``_option_car_over_risk_dd_factor`` and ``_convex_dd_factor`` do.

    Exactly 1.0 at and below 40% and CONTINUOUS through the knee ((40/40)**1.5 == 1.0), then
    strictly decreasing: 0.838 at 45%, 0.716 at 50%, 0.296 at 90%.

    Lives as its own function so the SHAPE is testable without constructing a results dict.
    """
    d = abs(float(dd))
    if d <= _OCT_DD_TOLERANCE:
        return 1.0
    return (_OCT_DD_TOLERANCE / d) ** _OCT_DD_EXPONENT


def _option_car_target_factor(base: float, dd: float) -> float:
    """The full factor product applied to ``base``: CAR ramp x MAR ramp x high-dd penalty.

    Split out for the same reason ``_option_car_over_risk_dd_factor`` is: the SHAPE is then
    testable directly, without building a results dict and without the consistency/trade-gate
    terms in the way. Unlike that one it takes BOTH arguments, because the middle term is a
    ratio -- which is the whole point of this metric.

      * CAR ramp ``min(base / 35, 1.0)``: linear up to the 35%/yr target, flat 1.0 above it.
      * MAR ramp ``min((base / dd) / 1.0, 1.0)``: linear in the CAR/DD ratio up to CAR == DD,
        flat 1.0 above it -- over-safety earns NOTHING.
      * ``_option_car_target_dd_penalty(dd)``: the only term that still discriminates on
        drawdown once the ratio is satisfied.

    A dd of ZERO (or negative-zero, or any dd <= 0) makes the ratio undefined, and a measured
    zero drawdown must NOT divide by zero. The ratio term is then treated as 1.0, i.e. FULLY
    SATISFIED: a run that never gave anything back has met "CAR > DD" as completely as a run
    can, and the alternative readings are both wrong -- 0.0 would rank a flawless curve worst,
    and an infinite ratio is the same 1.0 after the ``min``. The CAR ramp still applies, so a
    thin 2%-CAR / 0%-DD genome is still scaled to 2/35 of its base rather than promoted.

    Assumes a POSITIVE ``base``: the caller returns a negative base unfactored (multiplying a
    loss by a factor <= 1.0 would IMPROVE it), so this is never reached with one.
    """
    d = abs(float(dd))
    car_ramp = min(float(base) / _OCT_CAR_TARGET, 1.0)
    if d <= 0.0:
        mar_ramp = 1.0
    else:
        mar_ramp = min((float(base) / d) / _OCT_MAR_TARGET, 1.0)
    return car_ramp * mar_ramp * _option_car_target_dd_penalty(d)


def _option_car_target(results: dict, *, soft_total_trades: bool = False) -> float:
    """OPTION-ONLY goal metric: ``base x CAR-ramp x MAR-ramp x high_dd_penalty x consistency x
    trade_gate``.

    ``soft_total_trades=True`` is used exclusively by ``option_car_target_soft30``:
    replace the annual trade gate below with min(completed structures / 30, 1).
    The default path retains the legacy objective and all of its scores.

    THE OBJECTIVE, stated by the operator on 2026-09-17 after watching the other two option
    metrics rank a real population: "a fitness calibrated for CAR > 35 and CAR > DD". TWO
    targets, and neither existing metric aims at them:

      * ``option_consistent_annual_return`` pays up to 16x for a tiny drawdown and converged a
        gated stage-1 job onto 10.6%-CAR / 8.9%-DD grinders.
      * ``option_car_over_risk`` divides by ``sqrt(dd)``, which is indifferent to the CAR/DD
        RATIO: a 40%/40% genome (ratio 1.00, the target met exactly) and a 20%/10% one (ratio
        2.00, half the return) both score 6.32 under it. The live run's entire elite sits at
        ratios 0.18-0.53, a region that metric says nothing about.

    THE PROPERTIES THIS METRIC IS FOR, each pinned by its own test in
    ``tests/test_strategy_fitness_car_target.py`` as a COMPARISON rather than a number:

      * Every genome meeting BOTH targets outranks every genome meeting neither.
      * Above both targets the ranking follows CAR alone: 80/40 (80.00) > 60/45 (50.28) >
        50/30 (50.00).
      * Drawdown STILL discriminates above the ratio threshold: 50/30 (50.00) > 50/45 (41.90).
        That is what the 40% knee is for, and why it is not 50 -- at 50 those two would tie.
      * Over-safety earns nothing: 25/10 (ratio 2.5) ranks BELOW 35/35 (ratio 1.0), 17.86 vs
        35.00, because neither ramp pays above its target and 25 is only 71% of the CAR one.
      * A 90% drawdown is crushed even though its ratio passes: 100/90 -> 29.63, below 50/30.
      * The ramps are SOFT: today's leader (23.7/44.4, meeting neither target) still scores
        7.33 rather than 0, so the GA has a gradient to climb.

    WHY SOFT RAMPS AND NOT HARD GATES. Nothing in the live run meets either target yet. A hard
    gate would score the ENTIRE population 0, leaving a flat landscape with no gradient -- the
    search would be a random walk until some genome stumbled across both thresholds at once.
    The linear ramps make "closer to the target" always measurably better than "further away",
    which is the only thing that makes the target reachable by a search at all.

    EVERYTHING ELSE IS ``_option_car_over_risk``'s BEHAVIOUR, TERM FOR TERM, IN THE SAME ORDER:
    the read-and-disqualify drawdown guard FIRST (absent/None/non-numeric/non-finite raise;
    >= 100% returns WIPED_OUT_SENTINEL), the profit-cap-aware base switch, the STRUCTURES-per-
    year trade gate with its hard floor and per-run cadence overrides, the unfactored
    negative-base early return, and the loud missing-equity_curve guard before the consistency
    factor. Only the factor applied to ``base`` differs.

    IT IS A COPY, NOT A REFACTOR, ON PURPOSE -- the same decision, for the same reason, as the
    two copies before it: factoring the shared body out would edit ``_option_car_over_risk``,
    ``_option_consistent_annual_return`` and ``_consistent_annual_return``, all of which are
    frozen bit-for-bit by tests (``test_strategy_fitness_car_over_risk.py``,
    ``test_strategy_fitness_option_car.py``, ``test_strategy_fitness_equity_frozen.py``)
    because grids ranked under them are banked. Fold all four together when nothing is running.
    This copy takes ``_trades_per_year`` (STRUCTURES, not legs) from the start, and
    ``test_strategy_fitness_structure_count.py``'s drift guard refuses any read of
    ``avg_trades_per_year`` outside that helper.

    Scores from this metric are NOT comparable with ``option_car_over_risk`` scores, NOT
    comparable with ``option_consistent_annual_return`` scores, NOT comparable with
    ``consistent_annual_return`` scores, and NOT comparable with ``option_convex`` scores. It
    is a different objective, not a rescaling of any of them -- it is the only one of the four
    that prices the CAR/DD ratio at all. Never put two of them side by side in one table.
    """
    # --- drawdown: READ AND DISQUALIFY FIRST, LITERALLY FIRST ---------------------------------
    # Same placement and the same reasoning as _option_consistent_annual_return (F9(a),
    # 2026-08-30) and _option_car_over_risk: ahead of `base` and ahead of the trade gate, so the
    # invariant "a measured wipeout ranks WORST of every disqualification this metric can
    # produce" (WIPED_OUT_SENTINEL < ZERO_TRADE_SENTINEL < LOW_TRADE_SENTINEL < 0) holds
    # unconditionally rather than by scope. A losing wiped genome must not escape through
    # `base <= 0`, and a thin-trading wiped genome must not escape through LOW_TRADE_SENTINEL
    # (-1e8), which is numerically ABOVE WIPED_OUT_SENTINEL (-2e9).
    dd_raw = results.get("max_drawdown")
    if dd_raw is None:
        raise ValueError(
            "option_car_target requires results['max_drawdown'] and it is "
            "absent or None. An unmeasurable drawdown is not a zero drawdown: defaulting it "
            "would hand this genome the largest multiplier the metric can produce."
        )
    try:
        dd = abs(float(dd_raw))
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"option_car_target: max_drawdown is not numeric: {dd_raw!r}"
        ) from e
    if not math.isfinite(dd):
        raise ValueError(
            f"option_car_target: max_drawdown is not finite ({dd_raw!r}). The "
            f"run produced nonsense and is rejected rather than scored as risk-free."
        )
    if dd >= _OCAR_WIPED_OUT_DD_PCT:
        # Total loss is terminal. It is terminal HERE for the same reason as in the metric this
        # was copied from: both ramps saturate at 1.0, so a +3000% genome at -100% would clear
        # every target this metric has and score its full base. Shares _OCAR_WIPED_OUT_DD_PCT
        # because "the account is gone" is a property of the run, not of the objective.
        return WIPED_OUT_SENTINEL

    # --- base: (adjusted) annualized return, %/yr ---------------------------------------------
    if results.get("profit_cap_pct") or results.get("profit_share_cap_pct"):
        base = results.get("adjusted_annualized_return")
        if base is None:
            base = results.get("annualized_return")
    else:
        base = results.get("annualized_return")
    if base is None or (isinstance(base, float) and (math.isnan(base) or math.isinf(base))):
        return ZERO_TRADE_SENTINEL
    base = float(base)

    # Only the explicitly named soft30 objective replaces the legacy annual gate.
    if soft_total_trades:
        trades = results.get("trades")
        if not isinstance(trades, list):
            raise ValueError(
                "option_car_target_soft30 requires results['trades'] to count completed "
                "structures, not legs. Restore the trades column when re-scoring a backtest."
            )
        structures = _structure_count(trades, option_structures=True)
        if structures == 0:
            return ZERO_TRADE_SENTINEL
        trade_gate = min(structures / 30.0, 1.0)
    else:
        # Legacy objective, including explicit per-run/expert cadence overrides.
        tpy = _trades_per_year(results, option_structures=True)
        if tpy is None:
            return LOW_TRADE_SENTINEL
        _floor = float(results.get("car_hard_min_trades_per_year") or _CAR_HARD_MIN_TRADES_PER_YEAR)
        _ramp = float(results.get("car_min_trades_per_year") or _CAR_MIN_TRADES_PER_YEAR)
        if float(tpy) < _floor:
            return LOW_TRADE_SENTINEL
        trade_gate = min(max(float(tpy) / _ramp, 0.0), 1.0)

    if base <= 0:
        return base  # unfactored: penalty factors on a negative would flip its sign

    target_factor = _option_car_target_factor(base, dd)

    # --- yearly consistency -------------------------------------------------------------------
    # Same loud guard as CAR, option_car and option_car_over_risk: re-scoring a stored Backtest
    # whose equity_curve column was not restored silently inflates this factor to 1.0 (measured
    # 4x overstatement).
    if results.get("trades") and "equity_curve" not in results:
        raise ValueError(
            "option_car_target requires results['equity_curve'] to measure the "
            "consistency factor, and the key is absent. If you are re-scoring a stored "
            "Backtest, note that `results` excludes the curve -- restore it from the "
            "equity_curve column first, or the score is silently inflated (~4x when the run "
            "has an uneven year)."
        )
    consistency = _consistency_factor(_calendar_year_returns(results.get("equity_curve")))
    return base * target_factor * consistency * trade_gate


# ---------------------------------------------------------------------------
# option_convex: the CONVEX-HARVEST metric
# ---------------------------------------------------------------------------
def _convex_dd_factor(dd: float) -> float:
    """The drawdown factor: 1.0 below the FREE threshold, linear to 0.0 at the DEAD one.

    Reads the MAGNITUDE (``max_drawdown`` is recorded negative by ``results._drawdown_curve``
    and by ``equity_cap.capped_drawdown_curve``, but a positive spelling must score the same
    rather than inverting the shape).

    Exactly 1.0 at and below 50%, 0.5 at 70%, 0.0 at and above 90%. Non-increasing everywhere
    and strictly decreasing between the two thresholds. Deliberately NOT the CAR family's
    ``REFERENCE / dd`` shape: that prices EVERY drawdown, and a convex book's steady premium
    bleed would be charged for as if it were a defect rather than the mechanism.
    """
    d = abs(float(dd))
    if d <= _CONVEX_DD_FREE_PCT:
        return 1.0
    if d >= _CONVEX_DD_DEAD_PCT:
        return 0.0
    return 1.0 - (d - _CONVEX_DD_FREE_PCT) / (_CONVEX_DD_DEAD_PCT - _CONVEX_DD_FREE_PCT)


def _distinct_underlyings(trades) -> int:
    """How many distinct UNDERLYINGS a trade list touched.

    ``underlying_symbol`` is set on option legs (``results._trade_row``) and ``symbol`` on
    equity rows, so the union of the two is the name the bet was on either way. A set is
    insensitive to a structure's leg count, so no structures-vs-legs correction is needed here
    (unlike the ticket RATE, which needs ``_trades_per_year``).
    """
    names = set()
    for t in trades:
        if not isinstance(t, dict):
            continue
        name = t.get("underlying_symbol") or t.get("symbol")
        if name:
            names.add(str(name))
    return len(names)


def _convex_telemetry(trades, tickets_per_year: float, underlyings: int) -> dict:
    """Diagnostics RECORDED alongside the score and never folded into it.

    Hit rate and top-1/top-5 share of net P&L are the two numbers a reader will want first on a
    convex result, and both are things this metric must not rank on: a low hit rate is the
    design (design §1), and the concentration deploy-check will light up BY DESIGN (standing
    decision, 2026-08-06 -- skew is a legitimate profile and stays a deploy-time check, not a
    GA signal). Recording them here is what makes that checkable after the fact.

    EVERY FIGURE IS PER TICKET (STRUCTURE), NOT PER LEG -- the same unit ``tickets_per_year``
    is measured in (``_trades_per_year`` -> ``_structure_count``). Mixing the two units inside
    one telemetry block is the defect this signature exists to avoid: on a leg count a
    four-leg structure is four tickets, so a book of 22 verticals would report a 12% hit rate
    where it earned 24%, and a multi-leg winner's P&L is split across its legs so the
    concentration shares come out SMALLER than the book actually was -- understating exactly
    the risk this telemetry is recorded to expose. ``_structure_pnls`` does the grouping.

    Computed directly rather than through ``robustness_metrics`` on purpose: that function also
    runs a 1000-path Monte Carlo (cost this metric has no use for). Its per-leg gap is closed
    for the option CAR-family metrics only (``option_structures``, 2026-09-25); this metric
    keeps the default transaction partition, which does not join a share lot with its
    overlays -- a convex book writes no overlays, so the two partitions coincide on it. The
    net-negative convention is kept identical: a share of a negative or zero net is not a
    share, so those stay None.
    """
    pnl = _structure_pnls(trades)
    n = len(pnl)
    out = {"hit_rate_pct": None, "top1_pct": None, "top5_pct": None,
           "tickets_per_year": float(tickets_per_year), "distinct_underlyings": int(underlyings),
           "tickets_scored": n}
    if n == 0:
        return out
    out["hit_rate_pct"] = 100.0 * sum(1 for p in pnl if p > 0) / n
    net = sum(pnl)
    if net <= 0:
        return out
    srt = sorted(pnl, reverse=True)
    out["top1_pct"] = 100.0 * srt[0] / net
    out["top5_pct"] = 100.0 * sum(srt[:5]) / net
    return out


def _option_convex(results: dict) -> float:
    """CONVEX-HARVEST goal metric: ``total_return x drawdown_factor``, behind a breadth floor.

    THE ORDER OF THIS FUNCTION BODY IS THE CONTRACT (F9(a) discipline, the same literal-ordering
    rule ``_option_consistent_annual_return`` carries). Steps run in exactly this sequence and
    ``tests/test_strategy_fitness_convex_frozen.py`` pins each boundary:

      1. WIPEOUT SENTINEL, literally first. A measured drawdown >= 100% is terminal and must
         rank WORST of every disqualification this metric can produce
         (WIPED_OUT_SENTINEL < ZERO_TRADE_SENTINEL < LOW_TRADE_SENTINEL < 0). Checked after
         ANY other early return, a wiped genome escapes through it: an unreadable return would
         hand it ZERO_TRADE_SENTINEL (-1e9) and a thin book LOW_TRADE_SENTINEL (-1e8), both
         numerically ABOVE -2e9 -- "a 3-ticket blow-up outranks never trading".
      2. RETURN TERM -- the end-of-window total return, net of costs. ONE number: did the
         winners beat the graveyard. Not year-by-year consistency, which a convex book cannot
         have and should not be asked for.
      3. DRAWDOWN PENALTY -- ``_convex_dd_factor``: free below 50%, linear 50 -> 90, dead above.
      4. BREADTH FLOOR -- >= 30 tickets/yr AND >= 20 distinct underlyings, else
         LOW_TRADE_SENTINEL. The CAR family's 12/yr floor is the wrong shape here: a convex
         book's evidence comes from the NUMBER OF INDEPENDENT DRAWS, so both the rate and the
         spread across names have to clear, and either alone can be gamed (pyramid a handful
         of names for the rate; one ticket each for the spread).
      5. TELEMETRY -- recorded on ``results``, never scored.

    WHERE THE RETURN COMES FROM, AND WHY IT IS NOT THE CAPPED SERIES. Option grids run under
    ``equity_cap``. Three different series exist and conflating them is the whole trap
    (``services/backtest/equity_cap.py``):

      * DEPLOYED equity, ``min(cap, real_equity)`` -- what the SIZER sees. It reports ZERO P&L
        for every period spent above the cap, so a 5x convex winner reads as nothing. It never
        reaches a results dict, and this metric must never reconstruct it.
      * the SCORING curve, ``scoring_curve`` -- the REAL recorded equity restated with every
        period's P&L divided by the FIXED cap and compounded. No P&L is dropped. Under a cap
        ``build_results`` puts this in ``results["equity_curve"]`` and sets ``initial`` to the
        cap, so ``results["total_return"]`` IS the run's uncapped cumulative P&L expressed
        against the starting capital -- which is what this reads.
      * the CAPPED DRAWDOWN curve, ``capped_drawdown_curve`` -- peak-to-trough on cumulative
        P&L divided by the cap. Under a cap ``build_results`` derives
        ``results["max_drawdown"]`` from exactly this, which is what this reads. Peak-to-trough
        on the deployed series would report a flat, risk-free run.

    ``test_a_capped_run_ranks_on_uncapped_pnl_not_on_the_capped_equity_series`` pins it with a
    binding cap: +400% of the cap must outrank +40%, and it does not if the deployed series is
    ranked on (both read as zero).

    AND IT IS THE COMPOUNDED FIGURE, NOT ``sum(pnl) / cap``. Be precise about what
    ``total_return`` is under a cap: ``scoring_curve`` COMPOUNDS the periods
    (``level *= 1 + pnl_i / cap``), so the number is the PRODUCT of the periodic returns, not
    their sum. On a cap of 100, two periods of +50 read 1.5 x 1.5 = 2.25, i.e. +125%, where the
    simple cumulative reading is +100%; a single period of +110 reads +110% either way. So the
    two orderings genuinely differ -- the compounded reading ranks the two-period +50/+50 book
    ABOVE the one-shot +110, and the simple reading ranks it below.

    We keep the PLATFORM convention (the compounded one) for two reasons. First, there is
    exactly one ``total_return`` in this codebase and it means one thing: re-deriving a private
    "simple" variant here would put two numbers with the same name in the same results dict,
    which is the failure mode the three-series trap above already demonstrates. Second, where
    the two disagree the compounded reading favours the convex thesis rather than fighting it
    -- it pays a book that CONVERTED a win into more size for the next draw, which is what
    "the winners must pay for the graveyard" means over a multi-year window. Neither reading
    truncates any P&L, which is the property the equity-cap amendment actually requires.

    NO ADJUSTED-RETURN SWITCH UNDER PROFIT CAPS, deliberately, and unlike every other
    return-based metric here. ``--profit-cap-pct`` is default-ON in the launcher and clips a
    bet's gain at a multiple of its cost basis -- i.e. it clips precisely the mega-winners a
    convex book exists to catch. Ranking the adjusted figure would re-introduce, one layer up,
    the same masking the equity-cap amendment removes. The raw figure is the honest one for
    THIS thesis; the concentration it implies is reported in the telemetry instead.

    NO WIN-RATE FACTOR AND NO ROBUSTNESS ADJUSTMENT either -- see the branch in
    ``compute_fitness`` for the reasoning on each.

    A NEGATIVE return is returned UNFACTORED: multiplying it by a <1 drawdown factor would
    IMPROVE a losing book, flipping the penalty's sign (the same guard the CAR family carries).
    """
    # --- 1. WIPEOUT SENTINEL -- LITERALLY FIRST, ahead of every other read -------------------
    # Same guards and same reasoning as _option_consistent_annual_return: an unmeasurable
    # drawdown is NOT a zero drawdown, and defaulting it would hand the genome the largest
    # factor this metric can produce. A measured 0.0 is a real value and is scored.
    dd_raw = results.get("max_drawdown")
    if dd_raw is None:
        raise ValueError(
            "option_convex requires results['max_drawdown'] and it is absent or None. An "
            "unmeasurable drawdown is not a zero drawdown: defaulting it would hand this "
            "genome the largest multiplier the metric can produce."
        )
    try:
        dd = abs(float(dd_raw))
    except (TypeError, ValueError) as e:
        raise ValueError(f"option_convex: max_drawdown is not numeric: {dd_raw!r}") from e
    if not math.isfinite(dd):
        raise ValueError(
            f"option_convex: max_drawdown is not finite ({dd_raw!r}). The run produced nonsense "
            f"and is rejected rather than scored as risk-free."
        )
    if dd >= _CONVEX_WIPED_OUT_DD_PCT:
        return WIPED_OUT_SENTINEL

    # --- 2. RETURN TERM: end-of-window total return, net of costs, on UNCAPPED P&L -----------
    ret = results.get("total_return")
    if ret is None or (isinstance(ret, float) and (math.isnan(ret) or math.isinf(ret))):
        return ZERO_TRADE_SENTINEL
    ret = float(ret)

    # --- 3. DRAWDOWN PENALTY ------------------------------------------------------------------
    dd_factor = _convex_dd_factor(dd)

    # --- 4. BREADTH FLOOR: tickets/yr AND distinct underlyings, both --------------------------
    # LOUD on an absent trade list. Breadth is unmeasurable without it, and silently
    # disqualifying every genome would read as "the strategy never traded". The signature is
    # re-scoring a stored Backtest: ``backtests.results`` keeps the trade list in its OWN
    # column, so a caller that passes the blob straight back in has no ``trades`` key. An
    # EMPTY list is a real (if degenerate) measurement and is scored, not raised on.
    if "trades" not in results:
        raise ValueError(
            "option_convex requires results['trades'] to measure the breadth floor (>= "
            f"{_CONVEX_MIN_UNDERLYINGS} distinct underlyings), and the key is absent. If you "
            "are re-scoring a stored Backtest, note that `results` excludes the trade list -- "
            "restore it from the trades column first, or every genome is disqualified."
        )
    trades = results["trades"] or []
    tpy = _trades_per_year(results)
    if tpy is None:
        return LOW_TRADE_SENTINEL  # genuinely no trade-frequency data to score against
    tpy = float(tpy)
    underlyings = _distinct_underlyings(trades)
    # AND, not OR: both floors must clear. See the constants block.
    if tpy < _CONVEX_MIN_TICKETS_PER_YEAR or underlyings < _CONVEX_MIN_UNDERLYINGS:
        return LOW_TRADE_SENTINEL

    # --- 5. TELEMETRY: recorded, NEVER scored -------------------------------------------------
    # Written unguarded, deliberately. The ``try/except Exception: pass`` this used to carry was
    # an unnamed broad swallow (BA2_ERROR_MODE=enforce) AND dead: ``compute_fitness`` only
    # reaches this function through a branch that has already indexed ``results`` half a dozen
    # times, and its own recording of ``fitness_raw`` is isinstance-guarded, so a non-dict
    # caller raises long before here. A caller that somehow gets this far with an unwritable
    # results object should hear about it rather than lose its telemetry silently.
    results["convex_telemetry"] = _convex_telemetry(trades, tpy, underlyings)

    if ret <= 0:
        return ret  # unfactored: a penalty factor on a negative would flip its sign
    return ret * dd_factor


def _long_neg_year_factor(year_returns: list) -> float:
    """Product over losing calendar years of ``max(_LONG_NEG_YEAR_FLOOR, 1 + r/100)``.

    ``year_returns`` are percentages from ``_calendar_year_returns``. Positive and zero years
    contribute 1.0. An empty list (curve missing/too short to form a year) is NO information and
    gives 1.0 -- the same stance ``_consistency_factor`` takes for fewer than two years; no
    value is invented.
    """
    factor = 1.0
    for r in year_returns:
        if r < 0:
            factor *= max(_LONG_NEG_YEAR_FLOOR, 1.0 + float(r) / 100.0)
    return factor


def _long_dd_factor(dd: float, free_pct: float = _LONG_DD_FREE_PCT,
                    dead_pct: float = _LONG_DD_DEAD_PCT) -> float:
    """1.0 at |dd| <= free_pct (25%), linear to 0.0 at dead_pct (60%), 0.0 beyond."""
    d = abs(float(dd))
    if d <= free_pct:
        return 1.0
    if d >= dead_pct:
        return 0.0
    return 1.0 - (d - free_pct) / (dead_pct - free_pct)


def _option_long(results: dict, dd_free_pct: float = _LONG_DD_FREE_PCT,
                 dd_dead_pct: float = _LONG_DD_DEAD_PCT) -> float:
    """LONG-HORIZON option-book metric (owner-approved 2026-11-07).

    ``total_return x dd_factor x neg_year_factor``, behind a breadth floor. THE ORDER IS THE
    CONTRACT (same discipline as ``_option_convex``):

      1. WIPEOUT: measured max drawdown >= 100% -> WIPED_OUT_SENTINEL, literally first. A
         missing / non-numeric / non-finite drawdown raises (never a defaulted zero).
      2. No/unreadable ``total_return`` -> ZERO_TRADE_SENTINEL (as ``_option_convex``); zero
         trades are caught earlier by ``compute_fitness`` (ZERO_TRADE_SENTINEL).
      3. RETURN TERM: ``results["total_return"]`` (end of window, %), and drawdown from
         ``results["max_drawdown"]`` -- exactly the series ``_option_convex`` reads under an
         equity cap (the uncapped-P&L scoring curve and the capped drawdown curve; see its
         docstring). Never the profit-capped/adjusted figure.
      4. DD FACTOR: 1.0 at |dd| <= dd_free_pct, linear to 0.0 at dd_dead_pct, 0.0 beyond
         (25/60 for option_long, 40/50 for option_long_dd40_50; ``_LONG_DD_BANDS``).
      5. NEGATIVE-YEAR FACTOR: calendar-year returns of ``results["equity_curve"]`` (the scoring
         curve) via ``_calendar_year_returns`` (same partial-year merging as the CAR family);
         each year with r < 0 contributes ``max(0.5, 1 + r/100)``; the factor is the product.
         If no yearly series can be formed the factor is 1.0 (no invented value; same stance as
         ``_consistency_factor`` for < 2 years).
      6. BREADTH FLOOR: >= 5 option STRUCTURES per year (``_trades_per_year(...,
         option_structures=True)``) AND >= 8 distinct underlyings, else LOW_TRADE_SENTINEL.
      7. A return <= 0 is returned RAW (a <1 factor on a negative would raise it toward 0), so a
         losing book stays negative and ranks below any positive one. Otherwise
         ``ret x dd_factor x neg_year_factor``.
      8. ROBUSTNESS (concentration x MC x spread, on STRUCTURE P&L) is applied by
         ``compute_fitness`` when robust fitness is on, as for the option CAR metrics.
      9. TELEMETRY on ``results["option_long_telemetry"]``, never scored.

    Scores are NOT comparable with CAR-family or ``option_convex`` scores.
    """
    # --- 1. WIPEOUT, literally first ---------------------------------------------------------
    dd_raw = results.get("max_drawdown")
    if dd_raw is None:
        raise ValueError(
            "option_long requires results['max_drawdown'] and it is absent or None. An "
            "unmeasurable drawdown is not a zero drawdown.")
    try:
        dd = abs(float(dd_raw))
    except (TypeError, ValueError) as e:
        raise ValueError(f"option_long: max_drawdown is not numeric: {dd_raw!r}") from e
    if not math.isfinite(dd):
        raise ValueError(f"option_long: max_drawdown is not finite ({dd_raw!r}).")
    if dd >= 100.0:
        return WIPED_OUT_SENTINEL

    # --- 2/3. RETURN TERM --------------------------------------------------------------------
    ret = results.get("total_return")
    if ret is None or (isinstance(ret, float) and (math.isnan(ret) or math.isinf(ret))):
        return ZERO_TRADE_SENTINEL
    ret = float(ret)

    # --- 4. DD FACTOR / 5. NEGATIVE-YEAR FACTOR ----------------------------------------------
    dd_factor = _long_dd_factor(dd, dd_free_pct, dd_dead_pct)
    year_returns = _calendar_year_returns(results.get("equity_curve"))
    neg_year_factor = _long_neg_year_factor(year_returns)

    # --- 6. BREADTH FLOOR --------------------------------------------------------------------
    if "trades" not in results:
        raise ValueError(
            "option_long requires results['trades'] to measure the breadth floor (>= "
            f"{_LONG_MIN_UNDERLYINGS} distinct underlyings), and the key is absent. If you are "
            "re-scoring a stored Backtest, restore the trade list from its column first.")
    trades = results["trades"] or []
    tpy = _trades_per_year(results, option_structures=True)
    if tpy is None:
        return LOW_TRADE_SENTINEL
    tpy = float(tpy)
    underlyings = _distinct_underlyings(trades)
    if tpy < _LONG_MIN_STRUCTURES_PER_YEAR or underlyings < _LONG_MIN_UNDERLYINGS:
        return LOW_TRADE_SENTINEL

    # --- 9. TELEMETRY: recorded, NEVER scored ------------------------------------------------
    tele = _convex_telemetry(trades, tpy, underlyings)
    tele.update({"structures_per_year": tpy, "total_return": ret, "max_drawdown_abs": dd,
                 "dd_factor": dd_factor, "neg_year_factor": neg_year_factor,
                 "year_returns": list(year_returns)})
    results["option_long_telemetry"] = tele

    # --- 7. a negative return passes through raw ---------------------------------------------
    if ret <= 0:
        return ret
    return ret * dd_factor * neg_year_factor


def _consistency_factor(year_returns: list) -> float:
    """clamp(worst_year / mean_year, 0.25, 1.0); 1.0 when mean <= 0 or < 2 measurable years."""
    if len(year_returns) < 2:
        return 1.0  # a single (or unmeasurable) year carries no consistency information
    mean = sum(year_returns) / len(year_returns)
    if mean <= 0:
        return 1.0  # the low base already sinks it; don't reward inconsistency on negatives
    worst = min(year_returns)
    return min(max(worst / mean, _CAR_CONSISTENCY_FLOOR), 1.0)


def _calendar_year_segments(equity_curve) -> list:
    """The calendar-year buckets of an equity curve: ``[start_dt, end_dt, start_eq, end_eq]`` each.

    Year boundaries are calendar (Dec 31 close -> Dec 31 close, measured at the LAST equity
    point of each year). A partial year at the start/end of the run counts as its own bucket
    only if it spans >= ~6 months; shorter stubs are merged into their neighbor bucket. ``[]``
    when the curve has fewer than two usable points. ONE bucketing, shared by
    ``_calendar_year_returns`` (consistency) and ``_year_trade_buckets`` (per-year trade floor).
    """
    pts = []
    for p in equity_curve or []:
        d = _parse_dt(p.get("date"))
        e = p.get("equity")
        if d is None or e is None:
            continue
        e = float(e)
        if e <= 0 or math.isnan(e) or math.isinf(e):
            continue
        pts.append((d, e))
    if len(pts) < 2:
        return []

    # Anchor points: the first point (opening) + the last point of every calendar year.
    anchors = [pts[0]]
    for i in range(1, len(pts)):
        if pts[i][0].year != pts[i - 1][0].year:
            anchors.append(pts[i - 1])  # close of the year that just ended
    anchors.append(pts[-1])
    anchors = [a for i, a in enumerate(anchors) if i == 0 or a[0] != anchors[i - 1][0]]
    if len(anchors) < 2:
        return []

    # Segments between consecutive anchors: middle segments are exact calendar years; the first
    # and last may be partial. [start_dt, end_dt, start_eq, end_eq]
    segs = [[anchors[i - 1][0], anchors[i][0], anchors[i - 1][1], anchors[i][1]]
            for i in range(1, len(anchors))]
    min_secs = _CAR_PARTIAL_YEAR_MIN_DAYS * 86400.0
    # Merge a <6-month partial FIRST year into the following year...
    if len(segs) >= 2 and (segs[0][1] - segs[0][0]).total_seconds() < min_secs:
        segs[1][0], segs[1][2] = segs[0][0], segs[0][2]
        segs.pop(0)
    # ...and a <6-month partial LAST year into the preceding year.
    if len(segs) >= 2 and (segs[-1][1] - segs[-1][0]).total_seconds() < min_secs:
        segs[-2][1], segs[-2][3] = segs[-1][1], segs[-1][3]
        segs.pop()
    return segs


def _calendar_year_returns(equity_curve) -> list:
    """Per-calendar-year returns (%) from an equity curve of ``{date, equity}`` points.

    Buckets come from ``_calendar_year_segments`` (partial years under ~6 months merge into
    their neighbor).
    """
    return [(e_eq / s_eq - 1.0) * 100.0
            for _s_dt, _e_dt, s_eq, e_eq in _calendar_year_segments(equity_curve)]


#: ``stressed_results`` stores the unstressed run's year buckets under this key (None = unmeasurable).
_PINNED_YEAR_BUCKETS = "_year_buckets_of_unstressed_run"


def _year_trade_buckets(results: dict):
    """Per calendar-year bucket: ``[{"label", "years", "structures"}, ...]`` or None.

    Buckets are the equity curve's (``_calendar_year_segments``), so a year with no trades is a
    bucket holding ZERO -- it cannot vanish for lack of trades. ``years`` is the fraction of a year
    the bucket covers (~1.0 for a whole year, snapped within 0.04; a merged stub makes it > 1).
    Structures are counted by ENTRY date with the ``_structure_count`` partition (legs of one
    structure are one bet). Returns the stored ``results["trades_by_year"]`` when the trade list is
    absent (a re-scored DB row), and None when neither is available (nothing to measure).
    """
    if _PINNED_YEAR_BUCKETS in results:
        return results[_PINNED_YEAR_BUCKETS]  # a stressed copy: the buckets of the run it restates
    trades = results.get("trades")
    segs = _calendar_year_segments(results.get("equity_curve"))
    if trades is None:
        stored = results.get("trades_by_year")
        return stored if isinstance(stored, list) and stored else None
    if not segs:
        return None
    if trades and not any(isinstance(t, dict) and (t.get("entry_time") or t.get("date")) for t in trades):
        # Rows with no entry date at all are not a trade LOG (the engine's rows always carry
        # entry_time); there is nothing to bucket, so the year gate is unmeasurable. A list where only
        # SOME rows lack a date is corrupt and raises below.
        return None
    # calendar-year range of each bucket: from the year after the previous bucket's last year
    ranges = []
    prev_end = None
    for s_dt, e_dt, _s, _e in segs:
        ys = s_dt.year if prev_end is None else prev_end + 1
        ranges.append((ys, e_dt.year))
        prev_end = e_dt.year
    members = [[] for _ in segs]
    for t in trades:
        if not isinstance(t, dict):
            raise ValueError(f"year gate: trade row is not a dict: {t!r}")
        raw = t.get("entry_time", t.get("date"))
        d = _parse_dt(raw)
        if d is None:
            raise ValueError(f"year gate: trade has no parseable entry_time ({raw!r})")
        idx = len(segs) - 1
        for i, (_ys, ye) in enumerate(ranges):
            if d.year <= ye:
                idx = i
                break
        members[idx].append(t)
    out = []
    for (s_dt, e_dt, _s, _e), (ys, ye), mem in zip(segs, ranges, members):
        frac = (e_dt - s_dt).total_seconds() / (365.25 * 86400.0)
        n = round(frac)
        if n >= 1 and abs(frac - n) <= 0.04:
            frac = float(n)
        out.append({"label": str(ys) if ys == ye else f"{ys}-{ye}",
                    "years": round(frac, 4),
                    "structures": int(_structure_count(mem) or 0)})
    return out


def _year_gate(results: dict) -> Optional[float]:
    """clamp(min over buckets of structures / (floor x bucket years), 0, 1); None = unmeasurable.

    Records ``fitness_year_gate`` and ``trades_by_year`` in ``results`` (as the other fitness
    components are recorded) so a persisted row can be decomposed.
    """
    buckets = _year_trade_buckets(results)
    if not buckets:
        results["fitness_year_gate"] = None
        results["trades_by_year"] = None
        return None
    floor = float(results.get("car_min_trades_each_year") or _CAR_MIN_TRADES_EACH_YEAR)
    gate = min(min(max(b["structures"] / (floor * b["years"]), 0.0), 1.0) for b in buckets)
    results["fitness_year_gate"] = gate
    results["trades_by_year"] = buckets
    return gate


def _years_spanned_by_curve(equity_curve) -> float:
    """Calendar years between the first and last equity-curve timestamps (0.0 if unknown)."""
    if not equity_curve or len(equity_curve) < 2:
        return 0.0
    first = _parse_dt(equity_curve[0].get("date"))
    last = _parse_dt(equity_curve[-1].get("date"))
    if first is None or last is None:
        return 0.0
    secs = (last - first).total_seconds()
    return secs / (365.25 * 86400.0) if secs > 0 else 0.0


def _parse_dt(value):
    """ISO string / date / datetime -> datetime (None when unparseable)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
