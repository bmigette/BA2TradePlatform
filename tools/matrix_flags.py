"""Shared ``ba2-test optimize`` flag passthrough for the GA matrix drivers.

The three matrix drivers (``run_options_matrix.py``, ``run_senate_matrix.py``,
``run_screener_capband_matrix.py``) each forward the same profit-cap knobs to every job they
launch. Keeping ONE implementation here is what stops the falsy-zero bug from being fixed in
one driver and left in the other two.

Imported as a plain sibling module (``import matrix_flags``): every driver is run as
``python tools/<driver>.py``, so ``tools/`` is already ``sys.path[0]``.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any, List


def cap_passthrough(args: Any) -> List[str]:
    """``--profit-cap-pct`` / ``--profit-share-cap-pct`` tokens for an ``optimize`` command.

    **``0`` must be FORWARDED, not omitted.** Every driver's help says "Pass 0 to disable",
    and ``ba2test_launcher`` maps a falsy value to ``None`` (= no cap) — but only if it
    actually receives the flag. Omitting it (the old ``if args.profit_cap_pct and ... > 0``
    guard, which treats ``0.0`` as "unset") makes the launcher re-apply its OWN default of
    2000.0 / 25.0, i.e. the exact opposite of what the user asked for.

    ``None`` is the only value that means "not configured at all" and is omitted.
    """
    out: List[str] = []
    if args.profit_cap_pct is not None:
        out += ["--profit-cap-pct", str(args.profit_cap_pct)]
    if args.profit_share_cap_pct is not None:
        out += ["--profit-share-cap-pct", str(args.profit_share_cap_pct)]
    return out


#: Appended to the base name of every job that carries the decision-time gene (the launcher
#: REQUIRES it in a ``--decision-times`` job's name; see ``ba2test_launcher._resolve_decision_times``).
DECISION_TIMES_NAME_TOKEN = "-timegene"
#: ``--decision-times split`` (goal2027 2.4): entry and manage time as two genes -- a different job identity.
DECISION_TIMES_SPLIT_NAME_TOKEN = "-timesplit"


def decision_times_split(raw: Any) -> bool:
    """True when a driver's ``--decision-times`` is ``split`` (the default seven values as TWO genes)."""
    return raw is not None and str(raw).strip() == "split"


def decision_times_plan(raw: Any, interval: str) -> "tuple[list | None, str]":
    """``(times, header)`` for a GRID DRIVER's ``--decision-times`` flag.

    Drivers default to the gene ON (``when_unset="default"``: the shared
    ``DEFAULT_DECISION_TIME_CHOICES``); ``fixed`` turns it off; a comma list overrides. On a daily
    clock an UNSET flag resolves to "not optimizable" (an explicit one is refused). ``header`` is
    the line the driver prints once, stating the EFFECTIVE choice."""
    from ba2_common.core.knowability import DEFAULT_DECISION_TIME
    from ba2_common.core.schedule_genes import interval_minutes, parse_decision_times_arg

    split = decision_times_split(raw)
    times = parse_decision_times_arg("default" if split else raw, interval, when_unset="default")
    if times and split:
        return times, (f"decision times (GA genes schedule:entry_time + schedule:manage_time, split): "
                       f"{','.join(times)}")
    if times:
        return times, f"decision times (GA gene schedule:time): {','.join(times)}"
    try:
        interval_minutes(interval)
    except ValueError:
        return None, "decision time: daily clock (not optimizable)"
    return None, (f"decision time: fixed {DEFAULT_DECISION_TIME} "
                  f"(DEFAULT_DECISION_TIME; --decision-times fixed)")


def decision_times_tokens(times: "list | None", *, split: bool = False) -> List[str]:
    """``--decision-times`` tokens for one job's argv ([] when the gene is off)."""
    if not times:
        return []
    return ["--decision-times", "split" if split else ",".join(times)]


def refuse_split_decision_times(args: Any, driver: str) -> None:
    """Exit loudly if a driver that has no split-gene support was given ``--decision-times split``."""
    if decision_times_split(getattr(args, "decision_times", None)):
        raise SystemExit(f"{driver}: --decision-times split is not supported by this driver (it would "
                         f"silently run the single shared gene); use run_screener_capband_matrix.py")


OPTION_DRIVER_DT_HEADER = "decision time: daily clock (not optimizable)"


def add_refused_decision_times_flag(ap: Any) -> None:
    """Declare ``--decision-times`` on an OPTION driver's parser purely to REFUSE it with a reason.

    Option backtests run on a DAILY clock (the option price data are daily bars), so there is no
    decision time to search; see docs/plans/2026-10-07-decision-time-gene.md section on options."""
    ap.add_argument("--decision-times", default=None, help="REFUSED: option jobs run on a daily "
                    "clock, the decision time is not optimizable.")


def refuse_decision_times_and_announce(args: Any) -> None:
    """Exit loudly if an option driver was given ``--decision-times``; else print the header."""
    if getattr(args, "decision_times", None) is not None:
        raise SystemExit(
            f"--decision-times {args.decision_times!r} is refused by this option driver: option "
            f"backtests run on a DAILY clock (one bar per session; option prices are daily "
            f"bars), so the decision time is not optimizable.")
    print(OPTION_DRIVER_DT_HEADER, flush=True)


def with_decision_times_name(name: str, times: "list | None", *, split: bool = False) -> str:
    """``name`` with the gene's name token appended when the job carries the gene(s)."""
    token = DECISION_TIMES_SPLIT_NAME_TOKEN if split else DECISION_TIMES_NAME_TOKEN
    return name + token if times and token not in name else name


#: Appended to the name of every job whose OHLCV history is not the legacy ``fmp`` (a job name WITHOUT it ran on
#: FMP history). The source is part of a job's identity: an ``alpaca`` job must never be skipped as "completed",
#: nor resume the GA checkpoint of, an ``fmp`` job of the same expert/strategy/band (plan 2026-10-20 Task 7).
HISTORY_SOURCE_NAME_TOKENS = {"alpaca": "-hsalpaca"}


def add_history_source_flag(ap: Any) -> None:
    """``--ohlcv-history-source`` on a GRID DRIVER's parser (EQUITY drivers only: option jobs stay on fmp)."""
    from ba2_common.core.ohlcv_history import DEFAULT_BT_HISTORY_SOURCE, HISTORY_SOURCES
    ap.add_argument("--ohlcv-history-source", choices=sorted(HISTORY_SOURCES), default=DEFAULT_BT_HISTORY_SOURCE,
                    help=f"OHLCV history of every job (default {DEFAULT_BT_HISTORY_SOURCE}): forwarded to "
                         "`ba2-test optimize` (stamped on the run config and its checkpoint fingerprint) and "
                         "part of the job NAME (and so of its digest) unless fmp, so the two histories never "
                         "share a name, a skip-if-completed check or a checkpoint.")


def add_estimates_source_flag(ap: Any) -> None:
    """``--estimates-source`` on a GRID DRIVER's parser: REQUIRED (``estimates_source_of`` refuses when absent), no default (a job must name where its
    analyst estimates come from; fmp has no revision history, alphavantage is point-in-time)."""
    from ba2_common.core.estimates_source import ESTIMATES_SOURCES
    ap.add_argument("--estimates-source", choices=list(ESTIMATES_SOURCES), default=None,
                    help="Analyst-estimates source of every job: forwarded to `ba2-test optimize` (stamped on the "
                         "run config and its checkpoint fingerprint), part of the job NAME for alphavantage and "
                         "of the digest (it is in the argv), so two sources never share a name or a checkpoint.")


def estimates_source_of(args: Any, driver: str) -> "str | None":
    """The driver's stated ``--estimates-source``; absent -> exit with a refusal (no default).

    A ``--dry-run`` only PRINTS the plan and creates nothing: it may omit the flag (returns None, and the job
    names / argv then carry no estimates token). A real run never gets None."""
    from ba2_common.core import estimates_source as es
    if getattr(args, "estimates_source", None) in (None, "") and getattr(args, "dry_run", False):
        return None
    try:
        return es.require_stated_estimates_source(getattr(args, "estimates_source", None), driver)
    except es.EstimatesSourceMissing as e:
        raise SystemExit(f"{driver}: REFUSED: --estimates-source {{fmp,alphavantage}} is required ({e})")


def estimates_source_tokens(source: "str | None") -> List[str]:
    """``--estimates-source`` tokens for one job's argv (none for a dry run that did not state it)."""
    return [] if source is None else ["--estimates-source", source]


def with_estimates_source_name(name: str, source: str) -> str:
    """``name`` with the estimates-source token for a non-fmp source (idempotent); fmp keeps the plain name."""
    from ba2_common.core.estimates_source import check_estimates_source
    return name if source is None or check_estimates_source(source) == "fmp" or "-estalphavantage" in name         else name + "-estalphavantage"


def add_option_history_source_flag(ap: Any) -> None:
    """``--option-history-source`` on an OPTION grid driver's parser. Default ``thetadata``: that is what every
    option driver already did implicitly (``--options-store`` defaulted to thetadata), so the default adds no
    token anywhere and every existing job keeps its name, digest and checkpoint."""
    ap.add_argument("--option-history-source", choices=("thetadata", "alphavantage"), default="thetadata",
                    help="Whose option history every job reads (default thetadata, the legacy store). alphavantage "
                         "reads AlphaVantageOptionsProvider/ (tools/download_av_option_chains.py): the jobs get "
                         "`--options-store alphavantage --option-history-source alphavantage` and an -optalphavantage "
                         "name suffix, so the two vendors never share a name, a digest or a checkpoint.")


def option_store_tokens(args: Any) -> List[str]:
    """The store tokens of one job's argv. Legacy (thetadata, or any explicit ``--options-store``): exactly the
    old ``--options-store X`` pair (argv byte-identical, so digests are unchanged). alphavantage: the store and the
    vendor, both explicit. A ``--options-store`` naming another vendor alongside alphavantage is refused."""
    source = getattr(args, "option_history_source", None) or "thetadata"
    store = getattr(args, "options_store")
    if source == "thetadata":
        return ["--options-store", store]
    if store not in ("thetadata", source):       # thetadata is merely the parser default
        raise SystemExit(f"REFUSED: --option-history-source {source} contradicts --options-store {store}")
    return ["--options-store", source, "--option-history-source", source]


def with_option_history_source_name(name: str, args: Any) -> str:
    """``name`` + ``-optalphavantage`` for the AV store (idempotent); the legacy thetadata keeps the plain name."""
    source = getattr(args, "option_history_source", None) or "thetadata"
    return name if source == "thetadata" or name.endswith(f"-opt{source}") else f"{name}-opt{source}"


def history_source_tokens(source: str) -> List[str]:
    """``--ohlcv-history-source`` tokens for one job's argv (always stated: a job's source is never implicit)."""
    return ["--ohlcv-history-source", source]


def with_history_source_name(name: str, source: str) -> str:
    """``name`` with the history-source token appended for a non-fmp source (idempotent); fmp keeps the legacy name."""
    from ba2_common.core.ohlcv_history import check_history_source
    token = HISTORY_SOURCE_NAME_TOKENS.get(check_history_source(source))
    return name if token is None or token in name else name + token


#: The STATIC-UNIVERSE rule of a ``--screener`` job is part of its identity (the launcher builds the
#: true superset, ``ba2_providers.screener.universe_superset.RULE_ID``). A job name WITHOUT this token was
#: launched under the old cap-ranked top-50 rule: its completed row, its skip-completed check and its
#: checkpoint (also fingerprinted, see ``checkpoint_fingerprint``) must never be taken for a superset-
#: universe job's. Appended to EVERY screener job name by the cap-band driver.
UNIVERSE_RULE_NAME_TOKEN = "-sup1"


#: The CRITERIA the screener gate simulates (``ba2_providers.screener.live_sim.CRITERIA_VERSION``, daily live
#: simulation) are part of the identity of every CLASSIC screener job: a name without the token was gated by the
#: old weekly store gate and must never be skipped as "completed" or resumed as this job.  Placed right after
#: ``-sup1`` and before the digest: ``<base>-timegene-sup1-lds2-d<digest>``.  The FactorRanker (bypass) job does not
#: use the gate and keeps ``<base>-sup1``.  Pinned equal to ``live_sim.CRITERIA_NAME_TOKEN`` by a test.
SCREENER_CRITERIA_NAME_TOKEN = "-lds2"


def with_universe_rule_name(name: str, *, simulated: bool = True) -> str:
    """``name`` with the superset-universe-rule token appended and, for a job that runs through the live-
    simulation gate (``simulated``, every classic screener job), the criteria token (idempotent)."""
    out = name if UNIVERSE_RULE_NAME_TOKEN in name else name + UNIVERSE_RULE_NAME_TOKEN
    if simulated and SCREENER_CRITERIA_NAME_TOKEN not in out:
        out += SCREENER_CRITERIA_NAME_TOKEN
    return out


def screener_dry_run_universe_note(store: str, band: str, start: str, end: str, interval: str,
                                   _memo: dict = {}) -> str:
    """The static-universe size of one screener job for a driver's dry-run line, e.g.
    ``static universe 2135 symbols`` (+ the uncached names that would REFUSE the launch). Memoised per
    (store, band, start, end, interval). Never silent: an error is printed as the note itself."""
    key = (store, band, start, end, interval)
    if key not in _memo:
        try:
            from ba2_providers.screener.universe_superset import preview_static_universe
            r = preview_static_universe(store, band, start, end, interval)
            note = f"static universe {r['size']} symbols"
            if r["uncached"]:
                note += (f"; {len(r['uncached'])} UNCACHED ({', '.join(r['uncached'][:8])}"
                         f"{'...' if len(r['uncached']) > 8 else ''}): launch REFUSES unless "
                         f"--exclude-uncached")
        except Exception as e:  # noqa: BLE001 - dry-run diagnostics must say why, not vanish
            note = f"static universe UNAVAILABLE ({type(e).__name__}: {e})"
        _memo[key] = note
    return _memo[key]


def job_name_with_digest(name: str, cmd: List[str]) -> str:
    """``name``, or ``name-d<digest>`` when ``cmd`` carries any token beyond the driver's base
    invocation (i.e. the caller only invokes this once it has decided a digest is warranted —
    see each driver's own trigger condition, e.g. ``run_screener_capband_matrix.py``'s
    ``mc_tokens or excl_tokens``).

    The digest is a sha256 (first 12 hex chars) of the job's own fully-resolved ``optimize``
    argv, EXCLUDING ``--name``/``--parallel``/``--workers`` (metadata that must not move the job
    identity: a resubmit that only changes concurrency or which workers it runs on must resume
    the SAME row, not mint a new one). Originally ``run_screener_capband_matrix.py:_job_name``
    (goal2027atr market-condition passthrough); pulled out here so
    ``tools/run_senate_matrix.py``'s Senate lane gets byte-identical digest behaviour instead of
    a second hand-copied implementation that could drift from this one.
    """
    tokens = [t for t in cmd if t]
    start = tokens.index("optimize") + 1 if "optimize" in tokens else 0
    tokens = tokens[start:]
    kept: List[str] = []
    skip = False
    for tok in tokens:
        if skip:
            skip = False
            continue
        if tok in ("--name", "--parallel", "--workers"):
            skip = True
            continue
        kept.append(tok)
    # ``--estimates-source fmp`` is the legacy implicit source (every job before the flag read fmp): it stays out of
    # the digest so those jobs keep their names, skip-if-completed rows and checkpoints. A non-fmp source is kept.
    for i in range(len(kept) - 1):
        if kept[i] == "--estimates-source" and kept[i + 1] == "fmp":
            del kept[i:i + 2]
            break
    # ``--option-history-source thetadata`` is likewise the legacy implicit vendor of every option job.
    for i in range(len(kept) - 1):
        if kept[i] == "--option-history-source" and kept[i + 1] == "thetadata":
            del kept[i:i + 2]
            break
    digest = hashlib.sha256(json.dumps(kept, sort_keys=False).encode()).hexdigest()[:12]
    return f"{name}-d{digest}"


#: The four ``optimize`` flags a walk-forward chain sets PER JOB (``walk_forward.train_command`` and
#: ``wf_chain.refit_command``): the cell's own value of each is dropped from its base args.
WF_PER_JOB_FLAGS = ("--start", "--end", "--name", "--generations")


def wf_optimize_args(cmd: list) -> list:
    """A cell's base ``optimize`` args for the walk-forward chain: the command the plain driver
    would run, minus everything up to and including ``optimize`` and the four flags the chain sets
    per job (``WF_PER_JOB_FLAGS``). Everything else rides on every job of the chain. Shared by the
    stock (``run_screener_capband_matrix.py``) and option (``run_options_matrix.py``) drivers."""
    out, skip = [], False
    for tok in cmd[cmd.index("optimize") + 1:]:
        if skip:
            skip = False
            continue
        if tok in WF_PER_JOB_FLAGS:
            skip = True
            continue
        out.append(tok)
    return out


# --------------------------------------------------------------------------------------------------
# Walk-forward REDESIGN flags (2026-11-17), ONE definition for every walk-forward driver: the stock matrix
# (run_screener_capband_matrix.py), the option matrix (run_options_matrix.py) and through it the option style
# driver (run_option_style_wf.py), and tools/run_walk_forward.py. Defaults = the original chain: unset, a
# driver builds exactly the cells (names, commands, stored specs) it built before these flags existed.
# --------------------------------------------------------------------------------------------------
#: Valued redesign flags (argparse dest names): None = not given.
WF_REDESIGN_VALUED = ("wf_restarts", "wf_verdict", "pass_min_oos_score", "pass_min_oos_trades_per_year",
                      "wf_min_train_years")


def add_wf_redesign_flags(ap: Any, no_chain_seed_help: str = "") -> None:
    """``--wf-no-chain-seed``, ``--wf-restarts``, ``--wf-verdict``, ``--pass-min-oos-score``,
    ``--pass-min-oos-trades-per-year``, ``--wf-min-train-years``. ``no_chain_seed_help`` replaces the
    ``--wf-no-chain-seed`` help for a driver whose default differs (run_walk_forward.py does not chain)."""
    ap.add_argument("--wf-no-chain-seed", action="store_true",
                    help=no_chain_seed_help or (
                        "Do not seed fold k+1 (or the refit) from fold k's final population: every fold "
                        "and the refit start cold on --wf-first-generations."))
    ap.add_argument("--wf-restarts", type=int, default=None, metavar="K",
                    help="K >= 1 independent searches per fold and per refit (default 1): restart 1 is "
                         "<cell>-wf<k>, restart j <cell>-wf<k>-r<j> with its own GA --seed. All run (one "
                         "at a time, each resumable); the best TRAINING fitness is selected and tested "
                         "(ties: the lowest restart). K > 1 needs --wf-no-chain-seed.")
    ap.add_argument("--wf-verdict", choices=["winner", "set-score"], default=None,
                    help="winner (default): the rank-1 genome of each fold against the --pass-* rule. "
                         "set-score: every tested genome of every fold; score = mean of the folds' median "
                         "OOS returns (annualised for a partial year) x dd_guard x consistency, as the "
                         "consistent_annual_return fitness; PASS iff score > --pass-min-oos-score AND no "
                         "fold under --pass-min-oos-trades-per-year. Every fold runs (no early "
                         "elimination). --pass-min-oos-return / --pass-max-dd-mult / --pass-max-oos-dd / "
                         "--pass-min-folds stay REQUIRED: they label each genome row and the rank-1 tally, "
                         "which is reported but does not decide.")
    ap.add_argument("--pass-min-oos-score", type=float, default=None, metavar="X",
                    help="--wf-verdict set-score only (REQUIRED there, refused otherwise): the cell "
                         "passes when its set score is strictly above X.")
    ap.add_argument("--pass-min-oos-trades-per-year", type=float, default=None, metavar="N",
                    help="--wf-verdict set-score only (REQUIRED there, refused otherwise; no default): a "
                         "test fold whose MEDIAN out-of-sample trade count over its tested genomes is below "
                         "N x the fold's window in years (1.0 for a whole calendar year) FAILS the cell "
                         "(reason oos_trades_below_floor). State the per-calendar-year floor the jobs' "
                         "fitness used (strategy_fitness._CAR_MIN_TRADES_EACH_YEAR, 12, unless the run or "
                         "its expert overrides car_min_trades_each_year). Not part of the cell names: "
                         "stored fold reports are re-judged under it.")
    ap.add_argument("--wf-min-train-years", type=float, default=None, metavar="Y",
                    help="Drop a fold whose training window (from the expert's floor) is shorter than Y "
                         "calendar years (logged; 'skipped_folds' in the cell report). The remaining "
                         "folds are numbered 1..n as for the reduced year list. A cell with no fold left "
                         "is refused. Default: keep every fold.")


def wf_redesign_given(args: Any) -> List[str]:
    """The redesign flags given on the command line (a driver refuses them without --walk-forward)."""
    out = ["--wf-no-chain-seed"] if args.wf_no_chain_seed else []
    return out + [("--" + k.replace("_", "-")) for k in WF_REDESIGN_VALUED if getattr(args, k) is not None]


def resolve_wf_redesign(ap: Any, args: Any, chained: bool) -> None:
    """Fill the defaults (restarts 1, verdict winner) and refuse (``ap.error``) an inconsistent setting.
    ``chained``: whether the driver's plan seeds fold k+1 from fold k (restarts need it off)."""
    args.wf_restarts = 1 if args.wf_restarts is None else args.wf_restarts
    args.wf_verdict = args.wf_verdict or "winner"
    if args.wf_restarts < 1:
        ap.error(f"--wf-restarts must be >= 1, got {args.wf_restarts}")
    if args.wf_restarts > 1 and chained:
        ap.error(f"--wf-restarts {args.wf_restarts} needs --wf-no-chain-seed (with chain seeding, "
                 f"which restart of a fold would seed the next one is undefined)")
    if args.wf_verdict == "set-score" and args.pass_min_oos_score is None:
        ap.error("--wf-verdict set-score requires --pass-min-oos-score (no default)")
    if args.wf_verdict != "set-score" and args.pass_min_oos_score is not None:
        ap.error("--pass-min-oos-score needs --wf-verdict set-score (it is that verdict's minimum)")
    if args.pass_min_oos_score is not None and not math.isfinite(args.pass_min_oos_score):
        ap.error(f"--pass-min-oos-score must be finite, got {args.pass_min_oos_score}")
    floor = args.pass_min_oos_trades_per_year
    if args.wf_verdict == "set-score" and floor is None:
        ap.error("--wf-verdict set-score requires --pass-min-oos-trades-per-year (no default): the per-fold "
                 "trade floor, the per-calendar-year floor the jobs' fitness used (12 unless overridden)")
    if args.wf_verdict != "set-score" and floor is not None:
        ap.error("--pass-min-oos-trades-per-year needs --wf-verdict set-score (it is that verdict's trade floor)")
    if floor is not None and not (math.isfinite(floor) and floor > 0):
        ap.error(f"--pass-min-oos-trades-per-year must be a finite number > 0, got {floor}")
    if args.wf_min_train_years is not None and not (math.isfinite(args.wf_min_train_years)
                                                    and args.wf_min_train_years > 0):
        ap.error(f"--wf-min-train-years must be > 0, got {args.wf_min_train_years}")


def wf_redesign_name_tokens(args: Any) -> List[str]:
    """The cell-name tokens of the redesign settings: one ONLY per non-default setting, so a cell launched
    without them keeps its name and completed jobs. The trade floor is NOT one (it decides no job)."""
    return [*(["no-chain-seed"] if args.wf_no_chain_seed else []),
            *([f"restarts={args.wf_restarts}"] if args.wf_restarts != 1 else []),
            *([f"verdict=set-score>{args.pass_min_oos_score}"] if args.wf_verdict == "set-score" else []),
            *([f"min-train-years={args.wf_min_train_years}"] if args.wf_min_train_years is not None else [])]


def wf_redesign_spec_kwargs(args: Any) -> dict:
    """The ``wf_chain.CellSpec`` keywords of the redesign settings (after ``resolve_wf_redesign``)."""
    return {"chain_seed": not args.wf_no_chain_seed, "restarts": args.wf_restarts,
            "verdict_mode": args.wf_verdict, "min_oos_score": args.pass_min_oos_score,
            "min_oos_trades_per_year": args.pass_min_oos_trades_per_year,
            "min_train_years": args.wf_min_train_years}


# --------------------------------------------------------------------------------------------------
# Failed jobs are REPORTED, never silently dropped (owner decision 2026-10-07: a job whose analyses fail
# en masse "should fail the job for analysis"; the job row is marked failed, so a re-run does NOT skip it
# as completed). The driver goes on to the next job, prints every failed job in its final summary and
# exits non-zero.
# --------------------------------------------------------------------------------------------------
#: A stored failure reason carrying this marker came from a job-fatal error (see
#: ``strategy_optimization_handler.JOB_FATAL_ERROR_TYPES``); the driver prints the reason verbatim.
JOB_FATAL_MARKER = "[job-fatal"
ANALYSIS_REFUSAL_TYPE = "AnalysisFailureRefusal"


def is_analysis_failure_reason(reason: str) -> bool:
    """True when a stored failure reason says the job was refused for failing analysis passes: the one
    job-fatal class that is a property of THAT job (its expert / data), so a campaign carries on to
    the next job instead of stopping."""
    return ANALYSIS_REFUSAL_TYPE in (reason or "") and JOB_FATAL_MARKER in (reason or "")


def note_job_exit(failed: list, job_name: str, rc: int, reason: str = "") -> None:
    """Record a job that exited non-zero (``reason`` = its stored failure text when known)."""
    if rc != 0:
        failed.append((job_name, rc, reason))


def finish_matrix(failed: list, label: str) -> int:
    """Print the final summary of failed jobs and return the driver's exit code (0 only if none
    failed). Clears ``failed`` so a second ``main()`` in one process starts clean."""
    jobs = list(failed)
    failed.clear()
    if not jobs:
        print(f"{label}: done.")
        return 0
    print(f"{label}: done, but {len(jobs)} job(s) FAILED:")
    for name, rc, reason in jobs:
        print(f"  FAILED {name} (exit={rc})" + (f": {reason}" if reason else ""))
    return 1
