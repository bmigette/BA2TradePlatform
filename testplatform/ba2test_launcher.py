"""``ba2-test`` — console CLI for the BA2 Test Platform (ML / backtest).

Installed as the ``ba2-test`` command (``pyproject.toml`` ``[project.scripts]``). It is a
subcommand dispatcher that runs against the ``backend/`` package (added to the path), so it
covers the platform's operations without the API:

  ba2-test serve [--host --port --reload]      launch the FastAPI API (uvicorn app.main:app)
  ba2-test backtest <run_daily_backtest args>  run a daily expert backtest (full passthrough)
  ba2-test fetch-cache --symbols .. [...]       populate the as-of OHLCV cache
  ba2-test build-screener-metrics --store .. [..] build the screener metric_store (parquet)
  ba2-test recompute-screener-drops [--store ..]  cache-only rebuild of price-drop columns (no FMP)
  ba2-test fetch-options --underlyings .. [...]  build the offline options cache from Alpaca
  ba2-test cache-usage                          show cache disk usage per type
  ba2-test cache-clear [--type T] [--before D]  clear cache (all, or one type, optional date)
  ba2-test runs list [--saved-only]             list tracked backtest runs (shared results table)
  ba2-test runs save <id> [--name N]            mark a run saved (survives clear-unsaved)
  ba2-test runs clear-unsaved                    delete all runs not marked saved
  ba2-test runs delete <id>                      delete one run

  (persist a CLI run with: ba2-test backtest ... --track  [or --save to keep it])

Run ``ba2-test <cmd> -h`` for per-command help. Works for an editable/source install (the
repo root is resolved from this module's location).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date as _date, datetime, timedelta, timedelta as _timedelta

# ``backend/`` on the path at IMPORT time (``_enter_backend`` repeats this, plus the chdir and
# the .env/DB wiring, when a command actually runs). Needed this early because the senate grid
# entry in ``_EXPERT_OPT`` below reads its scalper bounds from the shared prewarm module: those
# two numbers are ONE source read by both the GA grid and both prewarm entry points, and the
# dependency only points one way (the launcher may import the backend; the backend must never
# import the launcher).
_BACKEND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
from app.services.prewarm_fetchers import EXPERT_NAMES, SENATE_SCALPER_BOUNDS  # noqa: E402
from ba2_providers.screener import universe_superset as _us  # noqa: E402


def _parse_symbols_arg(raw: str) -> list:
    """Comma list or ``@file`` — the idiom ``fetch-options`` already uses for its
    ``--underlyings`` flag, extended to ``fetch-cache``/``prewarm``'s ``--symbols`` so a large
    pinned universe file (e.g. ``tools/senate_universe.txt``, 498 symbols) doesn't need a giant
    comma line.

    ``@file`` splits on WHITESPACE **and** COMMAS. It used to split on whitespace alone
    ("one symbol per line"), which silently mangled the very file this project keeps its universe
    in: ``~/Documents/ba2/senate_universe.csv`` is ONE comma-separated line with no whitespace, so
    ``.split()`` returned a single 3,000-character "symbol". FMP predictably had no data for it,
    and the fetch reported success having downloaded nothing (2026-07-29). A ticker never contains
    a comma or a space, so accepting both separators cannot be ambiguous.
    """
    if raw.startswith("@"):
        with open(_caller_path(raw[1:]), encoding="utf-8") as f:       # relative to where the user ran, not backend/
            raw = f.read()
    return [s.strip().upper() for s in raw.replace(",", " ").split() if s.strip()]


#: The directory the user actually ran the command from. ``_enter_backend`` chdirs
#: into ``backend/``, so a relative path typed on the command line has to be
#: resolved against this instead of against the process cwd.
_CALLER_CWD = os.getcwd()


def _caller_path(raw: str) -> str:
    """A command-line path, resolved against the directory the user ran from."""
    return os.path.abspath(os.path.join(_CALLER_CWD, os.path.expanduser(raw)))


def _enter_backend() -> str:
    """Put ``backend/`` on the path and chdir into it (the app's import + cwd root)."""
    global _CALLER_CWD
    _CALLER_CWD = os.getcwd()
    repo_root = os.path.dirname(os.path.abspath(__file__))
    backend = os.path.join(repo_root, "backend")
    if not os.path.isdir(backend):
        sys.exit(
            f"ba2-test: backend dir not found at {backend}. The console command requires "
            f"an editable/source install of the test-platform repo."
        )
    if backend not in sys.path:
        sys.path.insert(0, backend)
    os.chdir(backend)
    # Load .env (FMP_API_KEY etc.), mirroring run_daily_backtest.py.
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(backend, ".env"))
        load_dotenv(os.path.join(repo_root, ".env"))
    except Exception:  # noqa: BLE001 — dotenv optional
        pass
    # Point the shared ba2_common engine at the test DB (DATABASE_URL -> test/dl_forecasting.db),
    # exactly like app.main does at serve startup, so get_app_setting (API keys / settings) resolves
    # from the SAME DB for EVERY ba2-test command (worker, build-screener-metrics, ...). Without it a
    # fresh CLI process reads ba2_common's neutral default DB (BA2_HOME/db.sqlite) and keys come back
    # empty — which is why `ba2-test worker` failed with "FMP API key not configured".
    try:
        from app.models.database import DATABASE_URL as _DB_URL
        if _DB_URL.startswith("sqlite:///"):
            from ba2_common.core import db as _ba2_db
            _ba2_db.configure_db(_DB_URL.replace("sqlite:///", "", 1))
    except Exception:  # noqa: BLE001 — non-fatal; key reads would surface their own error later
        pass
    # The test platform's legacy OHLCV providers read FMP_API_KEY from the ENV, but the key is
    # configured in the app-settings DB (ba2_common). Mirror it into the env (in-process
    # only — never written to disk) so fetch-cache/build-screener-metrics resolve it, matching how the
    # backtest path forwards the key. No-op if already set or unavailable.
    if not os.getenv("FMP_API_KEY"):
        try:
            from ba2_common.config import get_app_setting
            _k = get_app_setting("FMP_API_KEY")
            if _k:
                os.environ["FMP_API_KEY"] = _k
        except Exception:  # noqa: BLE001 — best-effort; absence just means env-only resolution
            pass
    return backend


def _find_npm() -> "str | None":
    """Locate npm: PATH first, then the standard Windows nodejs install."""
    import shutil
    for cand in ("npm", "npm.cmd"):
        p = shutil.which(cand)
        if p:
            return p
    for p in (r"C:\Program Files\nodejs\npm.cmd", r"C:\Program Files (x86)\nodejs\npm.cmd"):
        if os.path.isfile(p):
            return p
    return None


def _start_frontend(repo_root: str, port: int):
    """Launch the Vite dev server (npm run dev) as a subprocess. Returns the Popen or None."""
    import subprocess
    fe = os.path.join(repo_root, "frontend")
    if not os.path.isdir(os.path.join(fe, "node_modules")):
        print(f"ba2-test: frontend deps not installed; run `npm install` in {fe} first.")
        return None
    npm = _find_npm()
    if not npm:
        print("ba2-test: npm not found (install Node.js); cannot start the frontend.")
        return None
    env = dict(os.environ)
    # Node on PATH for the child (so vite's own node resolves).
    nodedir = os.path.dirname(npm)
    env["PATH"] = nodedir + os.pathsep + env.get("PATH", "")
    proc = subprocess.Popen([npm, "run", "dev", "--", "--port", str(port)], cwd=fe, env=env)
    print(f"frontend (vite)  -> http://localhost:{port}")
    return proc


def _cmd_serve(args) -> int:
    repo_root = os.path.dirname(os.path.abspath(__file__))
    mode = args.mode
    fe_proc = None
    if mode in ("both", "front"):
        fe_proc = _start_frontend(repo_root, args.frontend_port)

    if mode in ("both", "back"):
        try:
            import uvicorn
        except ImportError:
            if fe_proc:
                fe_proc.terminate()
            sys.exit("ba2-test: uvicorn not installed. Install backend/requirements.txt into this venv.")
        print(f"backend (api)    -> http://localhost:{args.port}  (docs: /docs)")
        try:
            uvicorn.run("app.main:app", host=args.host, port=args.port, reload=args.reload)
        finally:
            if fe_proc:
                fe_proc.terminate()
    elif mode == "front":
        if fe_proc is None:
            return 1
        try:
            fe_proc.wait()
        except KeyboardInterrupt:
            fe_proc.terminate()
    return 0


def _cmd_backtest(rest: list) -> int:
    # Full passthrough to the daily-backtest CLI (every flag it supports: --expert,
    # --universe, --start/--end, --interval, --seed, --initial-capital, --out, ...).
    from scripts.run_daily_backtest import main as bt_main
    return int(bt_main(rest) or 0)


def _cmd_fetch_cache(args) -> int:
    """Populate the as-of OHLCV cache. SYMBOLS are fetched in PARALLEL (a thread per symbol,
    ``--workers`` threads) — each symbol writes its OWN per-symbol cache file under its own
    lock, so concurrent DIFFERENT-symbol fetches are safe and a SAME-symbol race can't occur
    (one thread owns each symbol). The global FMP rate-limit gate (fmp_common) serialises/backs
    off so the extra concurrency never 429-storms. Per-symbol chunk-parallelism is kept small so
    total concurrency stays ~= workers x chunk."""
    from app.services.ohlcv_cache_handler import handle_ohlcv_cache_fetch
    from concurrent.futures import ThreadPoolExecutor, as_completed
    symbols = _parse_symbols_arg(args.symbols)
    timeframes = [t.strip() for t in args.timeframes.split(",") if t.strip()]
    overall = {"fetched": [], "failed": []}
    n_workers = max(1, int(args.workers))
    chunk_workers = max(1, min(3, n_workers))  # per-symbol chunk threads (bounded)

    def _one(sym: str):
        payload = {
            "provider": args.provider, "symbol": sym, "timeframes": timeframes,
            "start_date": args.start, "end_date": args.end, "executor_workers": chunk_workers,
        }
        return sym, handle_ohlcv_cache_fetch(f"cli-fetch-{sym}", payload)

    done = 0
    zero_row = []  # (symbol, timeframe) pairs that "succeeded" with nothing to show for it
    with ThreadPoolExecutor(max_workers=n_workers) as ex:
        for fut in as_completed([ex.submit(_one, s) for s in symbols]):
            sym, res = fut.result()
            (overall["fetched"] if res.get("status") == "completed" else overall["failed"]).append({sym: res})
            # A handler can report status=completed having written ZERO rows. That is a failure
            # wearing a success label, and it is how a 498-symbol fetch once reported
            # "1/1 symbols (0 failed)" after downloading nothing at all (2026-07-29 --
            # a mangled symbol list meant FMP was asked for one 3,000-char ticker).
            for tf, tf_res in (res.get("results") or {}).items():
                if int((tf_res or {}).get("rows") or 0) == 0:
                    zero_row.append(f"{sym}:{tf}")
            done += 1
            if done % 25 == 0 or done == len(symbols):
                print(f"  fetch-cache: {done}/{len(symbols)} symbols "
                      f"({len(overall['failed'])} failed, {len(zero_row)} zero-row)", flush=True)
    print(json.dumps(overall, indent=2, default=str))

    if zero_row:
        # LOUD and non-zero exit: an empty fetch must never look like a completed one. Some
        # symbol/timeframe pairs legitimately have no data (delisted, pre-IPO, a thin ETF over a
        # short window) -- hence a report rather than an exception -- but the operator has to SEE
        # it, because the failure mode this guards is a whole run silently doing nothing.
        shown = ", ".join(zero_row[:15]) + (" ..." if len(zero_row) > 15 else "")
        print(f"\n!! fetch-cache: {len(zero_row)}/{len(symbols) * max(len(timeframes), 1)} "
              f"symbol/timeframe pair(s) returned ZERO rows: {shown}", flush=True)
        if len(zero_row) == len(symbols) * max(len(timeframes), 1):
            print("!! EVERY pair was empty — treat this run as FAILED (bad symbol list, "
                  "bad date range, or an exhausted API plan), not as a completed fetch.",
                  flush=True)
            return 1
    return 0


def _cmd_prewarm(args) -> int:
    """Pre-build the per-symbol FMP history disk cache for the optimization-grid experts
    BEFORE the GA process pool spawns, so the first individuals read it from disk instead
    of each paying a cold network fetch.

    Argument parsing and reporting only: the fetchers AND the run that drives them (freeze
    gate, worker-thread initializer, empty-result sentinel, per-symbol error handling) live in
    app.services.prewarm_fetchers, shared with the API/queue handler
    (app.services.data_build_handler.handle_prewarm) so both entry points warm the same
    surface the same way. Keys resolve as they do everywhere else: env FMP_API_KEY first (also
    mirrored in from the trade app-settings DB by _enter_backend), then the app-settings DB.

    The one step that stays here is the GA-grid-specific trader-SKILL score prewarm
    (_do_senate_scores, --start), which the API handler has no use for.
    """
    import time
    from ba2_providers.fmp_common import (
        frozen_ttl_cache, _fmp_history_cache_dir, persist_empty_sentinel,
    )
    from app.services.prewarm_fetchers import (
        PrewarmConfigError, PrewarmFetchers, prewarm_fractionable, prewarm_fred, resolve_keys,
        run_prewarm,
    )

    # ONE key resolver, shared with the API handler (env first, then the app-settings DB).
    keys = resolve_keys()

    symbols = _parse_symbols_arg(args.symbols) if args.symbols else []
    experts = [e.strip() for e in args.experts.split(",") if e.strip()]
    if not symbols and not args.screener_panel:
        sys.exit("ba2-test prewarm: --symbols is empty (or pass --screener-panel --screener-store ...).")
    _report_option_history_coverage(args, symbols)

    # SCREENER PANEL (criteria live-daily-v2): every input of the screener simulation (the vendor's share table and
    # per-symbol share history, the market-cap / float caches, the daily panel itself) for the universe of
    # --screener-store.  Resumable; an up-to-date panel is a no-op.  Needed by every classic `optimize --screener`
    # job: a job whose panel is missing, stale for its window, or built under another definition REFUSES to launch.
    if args.screener_panel:
        from app.services.prewarm_fetchers import prewarm_screener_panel
        if not args.screener_store:
            sys.exit("ba2-test prewarm --screener-panel: --screener-store is required (it defines the universe)")
        if not args.ohlcv_history_source:
            sys.exit("ba2-test prewarm --screener-panel: --ohlcv-history-source {fmp,alpaca} is required "
                     "(the panel is built from one OHLCV history and records it)")
        try:
            panel_summary = prewarm_screener_panel(
                args.screener_store, args.start, args.end, fmp_key=keys["fmp"], workers=args.workers,
                force=args.force_panel, log=lambda msg: print(msg, flush=True),
                history_source=args.ohlcv_history_source)
        except PrewarmConfigError as e:
            print(f"!! ba2-test prewarm --screener-panel aborted: {e}")
            return 1
        print(f">> screener panel summary: {panel_summary}", flush=True)
        if not symbols:
            return 0

    # end_date bounds only the in-Python filtering (the per-symbol histories are full
    # fetches), but thread it through for correctness. Default = now. Use a tz-aware
    # datetime to match the real cached_get path (datetime.now(timezone.utc)) — the
    # insider provider compares end_date against tz-aware filingDates, so a naive value
    # would raise inside its (post-fetch) filter (the disk cache is written either way).
    from datetime import timezone as _tz
    if args.end:
        end_date = datetime.fromisoformat(args.end)
        if end_date.tzinfo is None:
            end_date = end_date.replace(tzinfo=_tz.utc)
    else:
        end_date = datetime.now(_tz.utc)

    # start_date only drives FMPSenateTraderWeight's post-loop skill-score prewarm below
    # (_do_senate_scores) — no other expert's fetch is date-ranged (they all pull FULL
    # histories and filter in Python at read time). Left None -> that step is skipped
    # (with a printed reminder) rather than guessing a range.
    start_date = None
    if args.start:
        start_date = datetime.fromisoformat(args.start)
        if start_date.tzinfo is None:
            start_date = start_date.replace(tzinfo=_tz.utc)

    try:
        fetchers = PrewarmFetchers(fmp_key=keys["fmp"], end_date=end_date,
                                   finnhub_key=keys["finnhub"],
                                   estimates_source=_resolve_estimates_source(args, "prewarm"),
                                   log=lambda msg: print(msg, flush=True), start_date=start_date)
    except PrewarmConfigError as e:
        print(f"ba2-test prewarm: {e}")
        return 1

    def _do_senate_scores(start: datetime, end: datetime) -> None:
        """Proactively compute FMPSenateTraderWeight's trader-SKILL cache
        (``congress_skill_scores.json``) for every trading day in ``[start, end]``, instead of
        leaving it to lazy per-trial computation.

        Why this is needed: ``_get_trader_skill_cached``'s key includes the exact calendar
        day (backtest mode buckets by day, not month — see its docstring), and a GA trial only
        ever scores the days its OWN schedule genes actually walk. Different individuals walk
        DIFFERENT subsets of days (e.g. "every Monday" vs "every day"), so cache reuse across
        trials is far lower than it looks: a population=4 priming run measured this live and,
        after 2+ hours and multiple full passes, still only covered 550 scattered days versus
        the thousands needed for a multi-year grid — a genuine gap the plain per-symbol fetch
        warming above does nothing to close. Looping every trading day here, once, up front,
        makes every trial's lazy lookup a guaranteed cache hit.

        Scope: only ``horizon_days``/``lookback_months`` are GA-optimized (see
        ``_EXPERT_OPT["FMPSenateTraderWeight"]``) — 3 x 2 = 6 combos. ``min_past_trades``/
        ``max_past_trades`` are fixed (not GA genes), read from the expert's own settings
        defaults so this can't silently desync from what a live/backtest run actually uses.
        Confidence scoring (``_get_trader_confidence_cached``) is intentionally NOT covered
        here: its key additionally depends on the current symbol/trade-type pair and is only
        reachable through real trade-qualification logic in ``_calculate_recommendation`` — a
        far bigger, non-grid-shaped key space that doesn't fit this same day x combo loop.
        """
        if fetchers.senate_expert is None or not fetchers.senate_seen_traders:
            return
        s = fetchers.senate_expert
        from ba2_experts.FMPSenateTraderWeight import FMPSenateTraderWeight
        min_past = int(FMPSenateTraderWeight._setting_or_default(None, "skill_min_past_trades"))
        max_past = int(FMPSenateTraderWeight._setting_or_default(None, "skill_max_past_trades"))

        def _grid_values(param: Dict[str, Any]) -> List[int]:
            return list(range(int(param["min"]), int(param["max"]) + 1, int(param["step"])))

        horizon_values = _grid_values(_EXPERT_OPT["FMPSenateTraderWeight"]["expert_params"]["skill_horizon_days"])
        lookback_values = _grid_values(_EXPERT_OPT["FMPSenateTraderWeight"]["expert_params"]["skill_lookback_months"])

        # Real trading days, not a synthetic weekday calendar: reuse the fullest already-warmed
        # price history above (any gaps in a thin/delisted symbol would silently under-cover).
        price_maps = getattr(s, "_hp_price_map", {}) or {}
        if not price_maps:
            print("!! senate skill prewarm: no warmed price history to derive trading days from "
                  "(did _do_senate run first?) — skipping.")
            return
        calendar_sym = max(price_maps, key=lambda sym: len(price_maps[sym]))
        days = sorted(
            datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=end.tzinfo)
            for d in price_maps[calendar_sym]
            if start <= datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=end.tzinfo) <= end
        )
        if not days:
            print(f"!! senate skill prewarm: {calendar_sym} has no bars in [{start.date()}, "
                  f"{end.date()}] — skipping.")
            return

        # Size the resident-shard cap to PREWARM's working set, not a trial's. The horizon x
        # lookback loops below are the INNERMOST ones, so all combos rotate on every (trader, day)
        # -- at the 3-shard trial default that is continuous eviction, and any shard evicted
        # before the final flush loses its scores entirely.
        from ba2_experts.FMPSenateTraderWeight import set_scoring_cache_max
        set_scoring_cache_max(len(horizon_values) * len(lookback_values))

        total = (len(days) * len(horizon_values) * len(lookback_values)
                 * len(fetchers.senate_seen_traders))
        print(f">> senate skill prewarm: {len(days)} trading days x {len(horizon_values)} horizons "
              f"x {len(lookback_values)} lookbacks x {len(fetchers.senate_seen_traders)} traders "
              f"({total} score computations)", flush=True)
        done_scores = 0
        t_scores = time.time()
        from ba2_experts.FMPSenateTraderWeight import _parse_ymd_utc as _parse_disc_date
        for trader_idx, name in enumerate(fetchers.senate_seen_traders, start=1):
            history = s._fetch_trader_history(name) or []
            # CRITICAL: slice the history to disclosures known as-of EACH day, exactly like
            # _gather does (FMPSenateTraderWeight.py, "Stage 2": ``[h for h in history if
            # _disclosure_date_ok(h, ceiling)]``) — the skill-cache key includes
            # ``len(history)``, so scoring the FULL history under a mid-backtest as-of day
            # writes keys no real trial ever looks up (found live 2026-07-18: 1.4M prewarmed
            # entries all keyed at today's full length, e.g. n=1003 for a trader whose
            # mid-backtest lookups used n=854..895 — near-zero cache-hit rate, and the sen-*
            # grid jobs ground at cold-cache speed as if never prewarmed). Disclosure dates
            # are parsed ONCE per trader here (not per day) — same lru-cached parser +
            # keep-on-unparseable semantics as _disclosure_date_ok.
            parsed_disc_dates = []
            for t in history:
                ds = t.get('disclosureDate', '')
                try:
                    parsed_disc_dates.append(_parse_disc_date(ds) if ds else None)
                except (ValueError, TypeError):
                    parsed_disc_dates.append(None)  # unparseable -> always kept, like _disclosure_date_ok
            for day in days:
                sliced = [t for t, d in zip(history, parsed_disc_dates) if d is None or d <= day]
                for horizon in horizon_values:
                    for lookback in lookback_values:
                        s._get_trader_skill_cached(
                            name, sliced, now=day, horizon_days=horizon,
                            min_past_trades=min_past, max_past_trades=max_past,
                            lookback_months=lookback, is_live=False)
                        done_scores += 1
            if trader_idx % 25 == 0:
                print(f"   senate skill prewarm: {trader_idx}/{len(fetchers.senate_seen_traders)} traders, "
                      f"{done_scores}/{total} scores ({time.time() - t_scores:.0f}s elapsed)", flush=True)
        # Flush EVERY shard this loop touched, each to its OWN path. The loops above walk
        # len(horizon_values) x len(lookback_values) skill shards, and scoring runs with
        # is_live=False (no throttled delta writes), so a single _save_scoring_cache of
        # self._skill_cache would persist only the LAST shard touched -- and to the unsharded
        # _SKILL_CACHE_FILE, which no trial reads. See flush_all_scoring_caches' docstring.
        from ba2_experts.FMPSenateTraderWeight import flush_all_scoring_caches
        n_shards = flush_all_scoring_caches()
        print(f">> senate skill prewarm done: {total} scores in {time.time() - t_scores:.0f}s "
              f"({n_shards} shards flushed)", flush=True)
        expected_shards = len(horizon_values) * len(lookback_values)
        if n_shards < expected_shards:
            # Loud, because the failure mode this replaced was SILENT: a multi-hour prewarm that
            # reported success while persisting a fraction of its work. The usual cause is the
            # scoring LRU evicting shards mid-loop -- prewarm's working set is every combo, so it
            # must run with BA2_SCORING_LRU_MAX >= expected_shards.
            print(f"!! senate skill prewarm: flushed {n_shards} shards but the grid spans "
                  f"{expected_shards}. Shards were evicted before the flush and their scores are "
                  f"LOST. Re-run with BA2_SCORING_LRU_MAX={expected_shards} or higher.", flush=True)

    # The freeze gate, the worker-thread initializer, the empty-result sentinel, the per-symbol
    # error handling and the one-shot senate warm all live in run_prewarm, shared with the API
    # handler — the handler had a subtly different (broken) copy of exactly that block until
    # 2026-09-11. This command contributes argument parsing and the printout below, nothing else.
    # DeterministicScorer's macro series are economy-wide, so they are refreshed ONCE here
    # rather than entering the per-symbol work list. Through the shared module, not a local
    # copy: this command warmed no macro series at all while the only implementation lived
    # inside the API handler, so `ba2-test prewarm --experts DeterministicScorer` produced a
    # cache a hermetic DS trial still aborted on (fred_series.get_series_as_of RAISES on a
    # missing file).
    fred_summary = None
    if "DeterministicScorer" in experts:
        fred_summary = prewarm_fred(args.fred_max_age_hours,
                                    log=lambda msg: print(msg, flush=True))
        print(f">> FRED macro series: {fred_summary}", flush=True)

    # Fractional-share eligibility, for experts that opt in to allow_fractional_shares. ONE
    # bulk broker call for the whole universe, skipped while the file is fresh, and never
    # fatal: without it every symbol sizes in whole shares, the pre-feature behaviour. Run
    # for every expert list rather than gated on one, because the classic risk manager
    # sizes for all of them.
    fractionable_summary = prewarm_fractionable(args.fractionable_max_age_hours,
                                                log=lambda msg: print(msg, flush=True))
    print(f">> fractionable map: {fractionable_summary}", flush=True)

    try:
        summary = run_prewarm(fetchers, experts, symbols, args.workers, end=end_date)
    except PrewarmConfigError as e:
        # A configuration gap, not a data gap: it would repeat for every remaining symbol.
        print(f"!! ba2-test prewarm aborted: {e}")
        return 1

    # Skill-score prewarm runs AFTER run_prewarm (it needs the fully-populated
    # fetchers.senate_seen_traders), and serially — it is CPU-bound in-memory work over
    # already-warmed price history, not network fetches. Its OWN freeze gate: a trader-history /
    # price cache miss here would otherwise fall through to the "live: never persist" branch.
    # Weight-only (not SENATE_EXPERTS): FMPSenateTraderCopy has no trader-skill scoring.
    if "FMPSenateTraderWeight" in experts:
        if start_date is not None:
            with frozen_ttl_cache(), persist_empty_sentinel():
                _do_senate_scores(start_date, end_date)
            summary["senate_skill_scores"] = True
            summary["notes"] = [n for n in summary["notes"] if "trader-skill" not in n]
        else:
            print("!! senate skill prewarm skipped: pass --start to prewarm trader-skill scores "
                  "for the full backtest date range (otherwise they're computed lazily per-trial, "
                  "which under-covers a multi-year grid — see _do_senate_scores docstring).")

    summary["fred"] = fred_summary

    print("\n>> pre-warm summary")
    for expert in experts:
        print(f"   {expert}: {summary['cached'].get(expert, 0)}/{len(symbols)} symbols cached")
    print(f"   errors: {summary['errors']}")
    print(f"   elapsed: {summary['elapsed_seconds']:.1f}s")
    print(f"   cache dir: {_fmp_history_cache_dir()}")
    if fred_summary is not None:
        print(f"   fred: {fred_summary}")
    for note in summary["notes"]:
        print(f"   note: {note}")
    # FactorRanker's momentum/value factors read the 1d OHLCV PARQUET cache (separate from the
    # fmp_history JSON cache warmed above). This prewarm only warmed ~400d of 1d bars ending at
    # end_date; a multi-bar backtest rebalances across [start, end] and needs ~400d ending at EACH
    # bar. If the 1d parquet does not already span the full backtest range, also run:
    if "FactorRanker" in experts:
        print(
            "   note: FactorRanker also needs 1d OHLCV parquet spanning the full backtest range — "
            "if not already cached, run: ba2-test fetch-cache --symbols <universe> --timeframes 1d "
            "--start <backtest_start_minus_~450d> --end <backtest_end>"
        )
    return 0


def _read_symbols_file(path: str) -> list:
    """One symbol per line (blank lines / ``#`` comments ignored); upper-cased, order kept.  A relative ``path`` is resolved against the
    directory the user ran from (``_caller_path``): the command chdirs into backend/ first."""
    with open(_caller_path(path), encoding="utf-8") as f:
        out = [ln.split("#")[0].strip().upper() for ln in f]
    return [x for x in out if x]


def _cmd_build_screener_metrics(args) -> int:
    """Build/extend the screener METRIC store (parquet) from the as-of OHLCV cache.

    Wires ba2_providers.screener.metric_store.build_store to the as-of OHLCV cache
    (get_provider("ohlcv","fmp") + cached_get.ohlcv_get) and a per-symbol shares source.
    The FMP screener row carries no per-symbol method on the fundamentals-details provider
    (no shares_outstanding), so shares are derived from the screener row itself as
    marketCap / price (current-filing-ish), giving a meaningful as-of market_cap = shares ×
    close. If a row lacks usable marketCap/price, shares fall back to None (mcap -> NaN,
    acceptable for v1 per the plan)."""
    import app.models  # noqa: F401 — register ORM models on Base
    import pandas as _pd
    from datetime import datetime as _dt
    from app.models.database import init_db
    from ba2_common.config import get_app_setting
    from ba2_providers.screener import metric_store as ms
    from ba2_providers.cache.cached_get import ohlcv_get  # as-of OHLCV cache accessor
    from ba2_providers import get_provider
    init_db()
    api_key = os.getenv("FMP_API_KEY") or get_app_setting("FMP_API_KEY")
    if not api_key:
        sys.exit("build-screener-metrics: FMP_API_KEY not configured")

    # Shares map derived once from the screener rows (marketCap / price). The fundamentals
    # details provider exposes no shares_outstanding method, so this is the minimal, real
    # source of a latest-filing-ish share count without N extra per-symbol API calls.
    _shares_by_sym = {}
    for _r in ms._fetch_screener_rows(api_key):
        _sym = _r.get("symbol")
        _cap = _r.get("marketCap") or 0
        _px = _r.get("price") or 0
        if _sym and _cap > 0 and _px > 0:
            _shares_by_sym[_sym] = _cap / _px

    from ba2_common.core.ohlcv_history import history_registry_key
    prov = get_provider("ohlcv", history_registry_key(args.ohlcv_history_source))

    def _ohlcv(sym, end):
        # The as-of OHLCV cache returns a DataFrame with a `Date` COLUMN + int index, rows not
        # guaranteed sorted, and `Date` parsed tz-AWARE (UTC). compute_daily_metrics expects a
        # tz-naive, ascending, date-INDEXED frame (and rolling needs ascending order), and the
        # scan grid is tz-naive — so normalize here (verified against the real cache in a perf
        # pass; the synthetic unit-test fixture was already clean so it didn't surface this).
        df = ohlcv_get(prov, sym, as_of=_dt.fromisoformat(end), lookback=4000)
        if df is None or len(df) == 0:
            return df
        idx = _pd.to_datetime(df["Date"])
        if idx.dt.tz is not None:
            idx = idx.dt.tz_localize(None)
        return df.set_index(idx).sort_index()

    def _shares(sym):
        return _shares_by_sym.get(sym)

    # Point-in-time fundamentals — fetched ONCE here, disk-cached by the metric_store helpers, and
    # baked into the store so the optimizer's per-day screen stays a pure in-memory filter:
    #  * market cap: FMP historical-market-capitalization (correct across buybacks/issuance/splits)
    #  * free float: FMP v4 historical/shares_float
    # ``shares_get`` stays only as the legacy mcap fallback for a symbol with no historical series.
    # Fundamentals are read AS-OF each scan date (ffill from the latest row <= that date), so a
    # series that begins exactly ON --start leaves the first scan dates with nothing to fill FROM.
    # Measured 2026-08-01: market_cap was 20.2% NaN in the build's first month (2020-01) and 0.3%
    # in every later month -- purely a boundary artifact, not missing data. Fetch fundamentals from
    # a lead-in before the window so the first scan date already has a prior value.
    _FUND_LEADIN_DAYS = 120
    _fund_start = (datetime.fromisoformat(args.start) - timedelta(days=_FUND_LEADIN_DAYS)).strftime("%Y-%m-%d")

    def _mcap(sym):
        return ms.fetch_historical_market_cap(sym, api_key, _fund_start, args.end)

    def _float(sym):
        return ms.fetch_historical_float(sym, api_key, _fund_start, args.end)

    os.makedirs(args.store, exist_ok=True)
    summary = ms.build_store(
        args.store, api_key, args.start, args.end,
        market_cap_min=args.market_cap_min, price_min=args.price_min, volume_min=args.volume_min,
        ohlcv_get=_ohlcv, ohlcv_history_source=args.ohlcv_history_source, mcap_get=_mcap, float_get=_float, shares_get=_shares,
        cadence_days=args.cadence_days, drop_days=args.drop_days,
        max_lookback=getattr(args, "max_lookback", 30) or 30,
        max_workers=getattr(args, "workers", 8) or 8,
        allow_stale_symbols=_parse_symbols_arg(getattr(args, "allow_stale_symbols", None) or ""),
        universe_symbols=(_read_symbols_file(args.symbols_file)
                          if getattr(args, "symbols_file", None) else None),
        universe_symbols_path=(_caller_path(args.symbols_file) if getattr(args, "symbols_file", None) else None))
    print(f"build-screener-metrics: {summary}")
    if getattr(args, "daily_panel", False):
        # the store's universe is now known: produce the simulation data for it (same function as prewarm)
        from app.services.prewarm_fetchers import prewarm_screener_panel
        ps = prewarm_screener_panel(args.store, args.start, args.end, fmp_key=api_key, workers=args.workers or 4,
                                    log=lambda msg: print(msg, flush=True),
                                    history_source=args.ohlcv_history_source)
        print(f"build-screener-metrics: daily panel {ps}")
    return 0


def _cmd_recompute_screener_drops(args) -> int:
    """CACHE-ONLY rebuild of ONLY the price-drop columns of an existing screener store — no FMP.

    Reads each store symbol's DAILY OHLCV straight from the native parquet cache
    (CACHE_FOLDER/<the store's history folder>/<SYM>_1d.parquet) — NEVER calls the network — recomputes the
    legacy ``price_drop_pct`` (window --drop-days) AND the per-window ``price_drop_pct_2..max``
    columns, and writes them back in place (other metrics untouched). Use it to (1) fix a store
    built with a degenerate window (the old drop_days=1 -> all-zero bug) and (2) add the
    multi-window columns needed to OPTIMIZE the price-drop lookback Y, without re-fetching."""
    import app.models  # noqa: F401 — register ORM models on Base
    import pandas as _pd
    import ba2_common.config as _cfg
    from app.models.database import init_db
    from ba2_providers.screener import metric_store as ms
    init_db()
    store = args.store or _cfg.SCREENER_STORE_DIR
    if not os.path.isdir(store):
        sys.exit(f"recompute-screener-drops: store not found: {store}")
    # the store's OWN history (its build_manifest.json stamp; unstamped = fmp): never the other one's bars
    from ba2_common.core.ohlcv_history import history_cache_dirname
    ohlcv_dir = os.path.join(_cfg.CACHE_FOLDER, history_cache_dirname(ms.store_history_source(store)))

    def _ohlcv_cached(sym):
        # Direct parquet read = guaranteed offline (bypasses the provider's fetch-on-miss). Same
        # normalization the build's _ohlcv applies: tz-naive, ascending, date-indexed.
        p = os.path.join(ohlcv_dir, f"{sym}_1d.parquet")
        if not os.path.isfile(p):
            return None
        df = _pd.read_parquet(p)
        if df is None or len(df) == 0 or "Date" not in df.columns:
            return None
        idx = _pd.to_datetime(df["Date"])
        if idx.dt.tz is not None:
            idx = idx.dt.tz_localize(None)
        return df.set_index(idx).sort_index()

    summary = ms.recompute_price_drop_columns(
        store, _ohlcv_cached,
        max_lookback=getattr(args, "max_lookback", 30) or 30,
        drop_days=getattr(args, "drop_days", 5) or 5)
    print(f"recompute-screener-drops: {summary}")
    return 0


def _cmd_fetch_options(args) -> int:
    # Build the offline options cache from Alpaca. alpaca-py imports lazily inside
    # fetch_options.build_cache, so the editable venv (~/ba2-venvs/test) is required at runtime.
    from app.services.backtest import fetch_options
    from datetime import date
    unders = (open(args.underlyings[1:]).read().split() if args.underlyings.startswith("@")
              else [s.strip() for s in args.underlyings.split(",") if s.strip()])
    _parent = os.path.dirname(args.cache_db)
    if _parent:
        os.makedirs(_parent, exist_ok=True)
    # Resolve Alpaca MARKET-DATA creds from the app-settings DB (stored lowercase, e.g.
    # alpaca_market_api_key) and pass them explicitly, mirroring the FMP_API_KEY mirror in
    # _bootstrap. Without this, build_cache only finds creds if the launching SHELL happened to
    # export ALPACA_MARKET_API_KEY/_SECRET — which a fresh CLI/background relaunch does not.
    _ak = _as = None
    try:
        from ba2_common.config import get_app_setting
        _ak = (get_app_setting("alpaca_market_api_key") or get_app_setting("alpaca_api_key")
               or os.getenv("ALPACA_MARKET_API_KEY") or os.getenv("ALPACA_API_KEY"))
        _as = (get_app_setting("alpaca_market_api_secret") or get_app_setting("alpaca_api_secret")
               or os.getenv("ALPACA_MARKET_API_SECRET") or os.getenv("ALPACA_SECRET_KEY"))
    except Exception:  # noqa: BLE001 — fall back to build_cache's own env-based resolution
        pass
    stats = fetch_options.build_cache(
        args.cache_db, unders, date.fromisoformat(args.start), date.fromisoformat(args.end),
        args.feed, api_key=_ak, api_secret=_as,
        max_workers=args.workers, resume=not args.no_resume, paper=not args.live)
    print(json.dumps(stats, indent=2))
    return 0


def _cmd_cache_usage(_args) -> int:
    from app.services.cache_manager import get_usage
    print(json.dumps(get_usage(), indent=2, default=str))
    return 0


def _cmd_cache_clear(args) -> int:
    from app.services import cache_manager
    before = datetime.fromisoformat(args.before) if args.before else None
    if args.type:
        res = cache_manager.clear_type(args.type, before=before)
    else:
        res = cache_manager.clear_all(before=before)
    print(json.dumps(res, indent=2, default=str))
    return 0


#: How much history ``replay warm-plan`` asks for beyond an adapter's own lookback.
#: Mirrors the live host's ``warm_service.WARM_WINDOW_DAYS`` so a CLI plan and a host
#: plan over the same session agree on what is required.
_WARM_PLAN_WINDOW_DAYS = 730
#: Marks the child process ``replay warm`` re-executes with CACHE_FOLDER set.
_WARM_CHILD_ENV = "BA2_WARM_CHILD"
#: Longest a CLI warm waits for its queue to drain before reporting and stopping.
_WARM_JOIN_TIMEOUT_S = 3600.0


# --- replay (offline replay of a recorded live session) --------------------------------
def _cmd_replay(args) -> int:
    """``inventory`` / ``experts`` / ``gather`` / ``historical`` / ``option-selection`` / ``decision`` over one bundle.

    Everything runs offline: the services enter the replay isolation (hermetic
    FMP, a closed socket layer, refusing instance/provider resolvers) and read
    only the bundle. Nothing here opens the trading database.

    ``historical`` additionally reads a PINNED cache root, and does so in a child
    process with ``CACHE_FOLDER`` set before import -- the only way every cache
    reader points at the same root (see ``app.services.replay.historical``).
    """
    if args.replay_cmd == "warm":
        return _cmd_replay_warm(args)
    if args.replay_cmd in ("checkout", "export", "prune"):
        return _cmd_replay_code_tools(args)

    from app.services.replay import decision_pass, expert_replay, gather_tape, inventory, option_selection

    bundle = _caller_path(args.bundle)
    if not os.path.isdir(bundle):
        sys.exit(f"ba2-test: {bundle} is not a directory")
    out = _caller_path(args.out) if getattr(args, "out", None) else None

    if args.replay_cmd == "warm-plan":
        return _cmd_replay_warm_plan(args, bundle, out)

    if args.replay_cmd == "inventory":
        counted = inventory.run(bundle, out)
        print(inventory.to_markdown(counted))
        if out:
            print(f"-- wrote {os.path.join(out, inventory.INVENTORY_NAME)}")
        return 0

    from ba2_common.core.replay import ReplayStatus

    if args.replay_cmd == "historical":
        from app.services.replay import historical

        cache_root = _caller_path(args.cache_root)
        if not os.path.isdir(cache_root):
            sys.exit(f"ba2-test: {cache_root} is not a directory")
        report = historical.run(bundle, cache_root, out, timeout=args.timeout)
    else:
        module = {"experts": expert_replay, "gather": gather_tape,
                  "option-selection": option_selection, "decision": decision_pass}[args.replay_cmd]
        report = module.run(bundle, out)
    # ONE clear line: which code recorded the session and which code ran this replay.
    if report.code_provenance is not None:
        print(report.code_provenance["line"])
    print(report.to_markdown())
    if out:
        print(f"-- wrote {os.path.join(out, report.capability + '.md')}")
    # A DIFFERENCE is a finding: something reproduced differently, which is what
    # this command exists to surface, so it exits non-zero and a CI step can gate
    # on it. A missing_capture / missing_history / revision_unknown is not a
    # finding about the calculation -- it says the session or the cache root
    # cannot answer for that analysis -- so it does not fail the run; the report
    # and `replay inventory` are where coverage is read.
    #
    # For `historical` a non-zero exit means "read the diffs", NOT "this is a
    # defect": spec section 8 is explicit that a historical comparison "does not
    # assume zero difference is always attainable", and an endpoint/vintage
    # difference is expected evidence. Gate a CI step on it only where the pinned
    # root is meant to reproduce the session exactly.
    counts = report.counts()
    if counts[ReplayStatus.COVERAGE_DIFFERENCE]:
        return 1
    # code_drift is NOT a parity finding, but it is not a clean pass either: the replay ran on
    # other code than the recording, so a green exit would be a lie. Distinct exit code.
    return 2 if counts[ReplayStatus.COVERAGE_CODE_DRIFT] else 0


def _cmd_replay_code_tools(args) -> int:
    """``replay checkout`` (recorded code into a worktree) and ``replay export`` (read-only)."""
    from app.services.replay import provenance

    try:
        if args.replay_cmd == "prune":
            from ba2_common.core.replay import retention

            store = _caller_path(args.store)
            if args.dry_run and args.yes:
                raise ValueError("--dry-run and --yes contradict each other")
            execute = bool(args.yes)                  # deleting needs an explicit --yes
            if execute:
                plan = retention.execute_prune(store, args.keep_days)
            else:
                plan = retention.preview_prune(store, args.keep_days)
            print(retention.format_plan(plan))
            if not execute:
                print("-- dry run: nothing was deleted" + ("" if args.dry_run else
                                                           " (add --yes to delete what is listed above)"))
            # A preview that would refuse is a failure: the operator must see it before running for real.
            return 1 if plan["problems"] else 0
        if args.replay_cmd == "checkout":
            bundle = _caller_path(args.bundle)
            into = _caller_path(args.into)
            repo = _caller_path(args.repo) if args.repo else None
            path = provenance.checkout_recorded_code(
                bundle, into, repo, allow_capped_untracked=args.allow_capped_untracked)
            print(f"-- recorded code checked out at {path}")
            return 0
        store = _caller_path(args.store)
        out = _caller_path(args.out)
        path = provenance.export_session(store, args.session, out)
        print(f"-- exported session {args.session} to {path}")
        return 0
    except Exception as exc:
        sys.exit(f"ba2-test replay {args.replay_cmd}: {exc}")


def _cmd_replay_warm_plan(args, bundle: str, out) -> int:
    """What the analyses in a bundle need that ``--cache-root`` does not already hold.

    NO NETWORK, by construction: the resolver maps settings to typed requirements and
    the planner only stats and reads files. This is lifecycle step 1 ("plan without
    network") and the thing an operator reviews before any bandwidth is spent.

    The roots are inspected READ-ONLY, so pointing this at the production cache is
    safe; ``replay warm`` is the only command that writes, and only into the plan's
    first root.
    """
    from datetime import timezone as _tz

    from ba2_common.core.replay import load_bundle
    from ba2_common.core.replay.dependencies import (
        MissingDependencySetting, Window, required_replay_inputs,
    )
    from ba2_common.core.replay.settings_record import explain_missing_setting
    import ba2_experts.replay_dependencies  # noqa: F401 - registers the per-expert adapters
    from ba2_providers.warm import planner

    roots = [_caller_path(r) for r in args.cache_root]
    if args.as_of_now:
        as_of_now = datetime.fromisoformat(args.as_of_now)
        if as_of_now.tzinfo is None:
            as_of_now = as_of_now.replace(tzinfo=_tz.utc)
    else:
        as_of_now = datetime.now(_tz.utc)

    session = load_bundle(bundle)
    window = Window(start=as_of_now - timedelta(days=_WARM_PLAN_WINDOW_DAYS), end=as_of_now)
    groups = {}
    for record in session.analyses:
        if record.settings_object is None:
            print(f"!! {record.analysis_id} ({record.expert_class}) recorded no settings; "
                  f"its dependencies cannot be resolved")
            continue
        key = (record.expert_class, record.settings_object)
        group = groups.setdefault(
            key, {"settings": session.decode(record.settings_object), "symbols": set(),
                  "schema_version": record.schema_version})
        if record.symbol:
            group["symbols"].add(record.symbol)

    requirements = []
    for (expert_class, _hash), group in sorted(groups.items()):
        try:
            # The RULES are not in the bundle (they are not an expert input), so a CLI plan
            # covers the expert's own declarations only. The rule/RM extras (ATR, earnings,
            # cooldown) come from the live host, which can read the instance's ruleset.
            requirements.extend(required_replay_inputs(
                expert_class, group["settings"], None, sorted(group["symbols"]), window))
        except MissingDependencySetting as e:
            print(f"!! cannot resolve {expert_class}: " + explain_missing_setting(
                e, group["settings"], schema_version=group["schema_version"]))

    plan = planner.plan(requirements, roots, as_of_now=as_of_now)
    print(plan.to_markdown())
    if out:
        os.makedirs(out, exist_ok=True)
        path = os.path.join(out, "warm_plan.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(plan.to_json())
        print(f"-- wrote {path}")
    else:
        print(plan.to_json())
    return 0


def _cmd_replay_warm(args) -> int:
    """Execute a warm plan: download only what it lists as missing or stale.

    THE CACHE ROOT IS SET BEFORE IMPORT, IN A CHILD PROCESS. ``ba2_common.config``,
    ``native_cache`` and ``fred_series`` all read ``CACHE_FOLDER`` at IMPORT time, so a
    warm into an isolated root cannot be arranged by assigning to a module attribute
    afterwards -- half the writers would still target the ambient cache. The child is
    this same launcher with ``CACHE_FOLDER`` in its environment (the pattern
    ``ba2_common.core.replay._spawn_child`` documents), and it verifies on entry that
    the root it imported with is the one the plan names.
    """
    import subprocess

    from ba2_providers.warm import planner

    plan_path = _caller_path(args.plan)
    with open(plan_path, "r", encoding="utf-8") as fh:
        plan = planner.WarmPlan.from_json(fh.read())
    if not plan.roots:
        sys.exit("ba2-test replay warm: the plan names no cache root to write into")
    root = os.path.abspath(plan.roots[0])

    if os.environ.get(_WARM_CHILD_ENV) != "1":
        env = dict(os.environ)
        env["CACHE_FOLDER"] = root
        env[_WARM_CHILD_ENV] = "1"
        print(f">> warming into {root} (child process; CACHE_FOLDER set before import)")
        # IN THE DIRECTORY THE USER RAN FROM, not this process's cwd. ``_enter_backend``
        # has chdir'd into backend/ by now, and the child re-reads the SAME argv: its own
        # ``_CALLER_CWD`` is whatever it starts in, so spawning it here made
        # ``--plan plan.json`` resolve against the backend -- a file the user never named.
        return subprocess.call([sys.executable, os.path.abspath(__file__)] + sys.argv[1:],
                               env=env, cwd=_CALLER_CWD)

    import ba2_common.config as _cfg
    if os.path.abspath(_cfg.CACHE_FOLDER) != root:
        sys.exit(f"ba2-test replay warm: this process imported CACHE_FOLDER="
                 f"{_cfg.CACHE_FOLDER}, but the plan writes into {root}; refusing to warm a "
                 f"root half the cache readers do not point at")

    from ba2_common.core.warm.budget import unknown_reserve_for
    from ba2_experts.warm_fetchers import DefaultWarmFetcher
    from ba2_providers.warm.seams import new_warm_budget, new_warm_queue
    from app.services.prewarm_fetchers import resolve_fred_key, resolve_keys
    import ba2_experts.replay_dependencies  # noqa: F401 - registers the per-expert adapters

    keys = resolve_keys()
    budget = new_warm_budget(allowance_bytes=int(args.allowance_mib * 1024 * 1024),
                             unknown_reserve_bytes=unknown_reserve_for(plan))
    queue = new_warm_queue(
        workers=args.workers, budget=budget,
        fetcher=DefaultWarmFetcher(
            # A timeseries requirement names its OWN provider; this is only the
            # indicator stack's, for an ATR whose underlying series has no provider of
            # its own in the requirement.
            indicator_ohlcv_provider=args.indicator_ohlcv_provider,
            # The PLAN's instant, deliberately fixed: this command executes one
            # reviewed plan, and a window that moved while it ran would ask for
            # something the plan did not price. (The live host passes "now" instead.)
            end_date_provider=lambda: datetime.fromisoformat(plan.created_at),
            fmp_key=keys["fmp"], fred_key=resolve_fred_key()))
    queue.start()
    try:
        enqueued = queue.submit_plan(plan)
        print(f">> {len(enqueued)} requirement(s) enqueued; "
              f"{len(plan.entries) - len(enqueued)} already satisfied")
        if not queue.join(timeout=_WARM_JOIN_TIMEOUT_S):
            print(f"!! warm still running after {_WARM_JOIN_TIMEOUT_S}s; stopping. "
                  f"Re-plan and re-run to continue.")
    finally:
        queue.stop(timeout=10.0)
    stats = queue.stats()
    print(json.dumps(stats, indent=2, default=str))
    # A pause is a FINDING (the allowance ran out, or the provider rate-limited), so it
    # exits non-zero and a script can react; a per-symbol data gap is not.
    return 1 if stats["paused"] else 0


# --- backtest run tracking (the shared `backtests` results table) ----------------------
def _runs_db():
    # Ensure the results schema exists so `runs`/`--track` work even before the API's
    # first start (init_db = Base.metadata.create_all, same call the platform makes).
    import app.models  # noqa: F401 — registers all ORM models on Base
    from app.models.database import SessionLocal, init_db
    init_db()
    return SessionLocal()


# Fitness/sort metric -> Backtest column (higher = better for all of these).
_METRIC_COL = {
    "sharpe": "sharpe_ratio",
    "calmar": "calmar_ratio",
    "return": "total_return",
    "total_return": "total_return",
    "profit_factor": "profit_factor",
    "sortino": "sortino_ratio",
}


def _cmd_report(args) -> int:
    """Write an HTML summary of tracked backtests: per-expert best performer + counts,
    overall leaderboard, and per-optimization-job stats."""
    import html as _html
    from app.models.backtest import Backtest
    db = _runs_db()
    try:
        # Only the expert (daily_expert) optimization runs — the report's subject. Excludes the
        # legacy 'ml' engine fixtures (pytest e2e/repro/perf rows that land in the same DB with
        # degenerate 1-trade metrics and no expert_name), which otherwise drown out real results.
        rows = (db.query(Backtest)
                .filter(Backtest.status == "completed", Backtest.engine_type == "daily_expert")
                .order_by(Backtest.sharpe_ratio.desc()).all())
    finally:
        db.close()

    def esc(v):
        return _html.escape(str(v)) if v is not None else "-"

    def num(v, n=2):
        return f"{v:.{n}f}" if isinstance(v, (int, float)) else "-"

    # Per-expert grouping.
    by_expert: dict = {}
    for r in rows:
        by_expert.setdefault(r.expert_name or "(untagged)", []).append(r)

    parts = [
        "<!doctype html><meta charset='utf-8'><title>BA2 Backtest Report</title>",
        "<style>body{font:14px/1.5 system-ui,Segoe UI,Arial;margin:24px;color:#1e293b}"
        "h1{margin:0 0 4px}h2{margin:24px 0 8px;border-bottom:2px solid #e2e8f0;padding-bottom:4px}"
        "table{border-collapse:collapse;width:100%;margin:8px 0}"
        "th,td{border:1px solid #e2e8f0;padding:6px 10px;text-align:right}"
        "th:first-child,td:first-child,td.l{text-align:left}"
        "th{background:#f1f5f9}tr:nth-child(even){background:#f8fafc}"
        ".pos{color:#16a34a}.neg{color:#dc2626}.muted{color:#64748b}</style>",
        f"<h1>BA2 Backtest Optimization Report</h1>",
        f"<div class='muted'>Generated {datetime.now():%Y-%m-%d %H:%M} · "
        f"{len(rows)} completed run(s) · {len(by_expert)} expert(s)</div>",
    ]

    # Per-expert best performer + counts.
    parts.append("<h2>Per-expert summary (best by Sharpe)</h2>")
    parts.append("<table><tr><th>Expert</th><th>Runs</th><th>Best Sharpe</th>"
                 "<th>Best Return %</th><th>Best run</th><th>Trades</th></tr>")
    for expert, group in sorted(by_expert.items()):
        best = max(group, key=lambda r: (r.sharpe_ratio if r.sharpe_ratio is not None else -1e9))
        rc = "pos" if (best.total_return or 0) >= 0 else "neg"
        parts.append(
            f"<tr><td class='l'>{esc(expert)}</td><td>{len(group)}</td>"
            f"<td>{num(best.sharpe_ratio)}</td><td class='{rc}'>{num(best.total_return)}</td>"
            f"<td class='l'>#{best.id} {esc(best.name)}</td><td>{esc(best.total_trades)}</td></tr>")
    parts.append("</table>")

    # Overall leaderboard (top 20 by Sharpe).
    parts.append("<h2>Leaderboard (top 20 by Sharpe)</h2>")
    parts.append("<table><tr><th>#</th><th>Expert</th><th>Opt</th><th>Sharpe</th><th>Return %</th>"
                 "<th>MaxDD %</th><th>Win %</th><th>PF</th><th>Trades</th><th>Saved</th><th>Name</th></tr>")
    for r in rows[:20]:
        rc = "pos" if (r.total_return or 0) >= 0 else "neg"
        parts.append(
            f"<tr><td>{r.id}</td><td class='l'>{esc(r.expert_name)}</td>"
            f"<td>{esc(r.optimization_id)}</td><td>{num(r.sharpe_ratio)}</td>"
            f"<td class='{rc}'>{num(r.total_return)}</td><td>{num(r.max_drawdown)}</td>"
            f"<td>{num(r.win_rate,1)}</td><td>{num(r.profit_factor)}</td>"
            f"<td>{esc(r.total_trades)}</td><td>{'★' if r.is_saved else ''}</td>"
            f"<td class='l'>{esc(r.name)}</td></tr>")
    parts.append("</table>")

    # Per optimization-job stats.
    by_opt: dict = {}
    for r in rows:
        if r.optimization_id is not None:
            by_opt.setdefault(r.optimization_id, []).append(r)
    if by_opt:
        parts.append("<h2>Per optimization job</h2>")
        parts.append("<table><tr><th>Opt #</th><th>Expert</th><th>Trials</th>"
                     "<th>Best Sharpe</th><th>Avg Sharpe</th><th>Best Return %</th></tr>")
        for oid, group in sorted(by_opt.items()):
            shp = [r.sharpe_ratio for r in group if r.sharpe_ratio is not None]
            ret = [r.total_return for r in group if r.total_return is not None]
            exp = group[0].expert_name
            parts.append(
                f"<tr><td>{oid}</td><td class='l'>{esc(exp)}</td><td>{len(group)}</td>"
                f"<td>{num(max(shp)) if shp else '-'}</td>"
                f"<td>{num(sum(shp)/len(shp)) if shp else '-'}</td>"
                f"<td>{num(max(ret)) if ret else '-'}</td></tr>")
        parts.append("</table>")

    # Default INSIDE the repo (tracked ``reports/``) so the HTML is committed and syncs across
    # machines — not an out-of-tree absolute path. Resolve from this module's location (the
    # repo root), since _enter_backend() has chdir'd into backend/ by now.
    if args.out:
        out = args.out
    else:
        repo_root = os.path.dirname(os.path.abspath(__file__))
        out = os.path.join(repo_root, "reports", "ba2_backtest_report.html")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts))
    print(f"wrote report -> {out} ({len(rows)} runs, {len(by_expert)} experts)")
    return 0


def _daily_manage_schedule() -> dict:
    """Open-positions MANAGEMENT schedule for the backtest: EVERY weekday at the open bar.

    Mirrors live, where ``open_positions`` is scheduled independently of (and far more often than)
    ``enter_market``. Used as ``manage_schedule_override`` so the engine evaluates exit/trailing/
    days_opened rules each trading day even when ENTRY is weekly. (Weekends are off — no session.)"""
    wk = ("monday", "tuesday", "wednesday", "thursday", "friday")
    days = {d: (d in wk) for d in (*wk, "saturday", "sunday")}
    from ba2_common.core.knowability import DEFAULT_DECISION_TIME
    return {"days": days, "times": [DEFAULT_DECISION_TIME]}


#: Two toggles that NEVER took effect in any run to date, pinned OFF so they still don't.
#:
#: Both are bool-declared, and the GA hands its genes over as integers -- which save_settings
#: stored as the JSON string "1", which the reader did not recognise as true (see
#: ba2_common.core.interfaces.ExtendableSettingsInterface.coerce_bool). So every historical run,
#: whatever its genome said, ran with the ATR stop-leg disabled and the regime overlay off.
#:
#: Fixing the encoding means these genes would START working -- silently turning the whole grid
#: into a different experiment, and making new results incomparable with every result on record.
#: Pinning them here keeps the change to what it should be: a bug fix, not a redesign.
#:
#: ``use_atr_stop`` MUST be pinned rather than merely dropped from the search: it DECLARES
#: default True, so removing it from the space alone would flip it on -- the exact opposite of
#: the historical behaviour being preserved.
#:
#: To test them deliberately, pass them through ``overrides`` (they win over this floor) in a
#: run named so it cannot be confused with the pinned-off baseline. That is the experiment; this
#: is the control.
_INERT_RM_TOGGLES = {"use_atr_stop": False, "regime_overlay_enabled": False}

#: Mirrors strategy_param_space.ALLOWED_RM_TOGGLES_UNPINNED. See _pinned_rm_toggles.
_ALLOWED_RM_TOGGLES_UNPINNED = frozenset({"use_atr_stop", "regime_overlay_enabled"})

#: --rm-toggle-policy values (see _cmd_optimize / _cmd_optimize_batch). "pinned" (default) is
#: today's behaviour, byte-identical. "atr-searched" is the 2027 ATR grid's run-level policy
#: (docs/strategy_research/atr_grid/atr_grid_2027_design.md §3.2): it unpins ONLY use_atr_stop,
#: persisted on the run (backtest_block['rm_toggles_unpinned']) so every path that rebuilds a
#: trial from the stored config -- GA trials, top-N persist, re-runs, robustness variants,
#: tools/recover_missing_topn.py, tools/rerun_dev_deployed_on_worker.py -- sees the same policy.
#: "atr-regime-searched" (goal2027, user decision 2026-11-03) is "atr-searched" PLUS the SPY-stress
#: regime overlay: it also unpins regime_overlay_enabled, searched 0/1, and keeps the three
#: regime_*_scale genes (see _RM_OPT_ATR_REGIME_SEARCHED).
_RM_TOGGLE_POLICIES = ("pinned", "atr-searched", "atr-regime-searched")

#: The policies that search use_atr_stop: both get the ATR-searched RM block and weekday-only
#: schedule genes (atr_grid_2027 design §3.2 / D8).
_ATR_SEARCHED_POLICIES = frozenset({"atr-searched", "atr-regime-searched"})


def _policy_searches_atr(policy: str) -> bool:
    return policy in _ATR_SEARCHED_POLICIES


def _policy_searches_regime(policy: str) -> bool:
    return policy == "atr-regime-searched"


def _rm_toggles_unpinned_for_policy(policy: str) -> list:
    """The ``rm_toggles_unpinned`` list a ``--rm-toggle-policy`` value resolves to."""
    if policy == "pinned":
        return []
    if policy == "atr-searched":
        return ["use_atr_stop"]
    if policy == "atr-regime-searched":
        return ["use_atr_stop", "regime_overlay_enabled"]
    raise ValueError(f"unknown --rm-toggle-policy {policy!r}; choices are {_RM_TOGGLE_POLICIES}")


def _pinned_rm_toggles(rm_toggles_unpinned: "list | None" = None) -> dict:
    """``_INERT_RM_TOGGLES`` minus the keys a run policy unpinned. Mirrors
    strategy_param_space.pinned_rm_toggles -- see that function for the full rationale. Refuses
    (raises) any key outside ``_ALLOWED_RM_TOGGLES_UNPINNED``."""
    unpinned = list(rm_toggles_unpinned or [])
    bad = [k for k in unpinned if k not in _ALLOWED_RM_TOGGLES_UNPINNED]
    if bad:
        raise ValueError(
            f"rm_toggles_unpinned may only unpin {sorted(_ALLOWED_RM_TOGGLES_UNPINNED)}; "
            f"refusing to unpin {bad}")
    return {k: v for k, v in _INERT_RM_TOGGLES.items() if k not in unpinned}


def _refuse_atr_policy_without_job_name(policy: str, name: "str | None") -> None:
    """An ``atr-searched`` run must be named so it can never be confused with -- or accidentally
    resume the checkpoint of -- a pinned run of the same expert/strategy. ``atr-regime-searched``
    must ALSO carry ``-rgov``, so it cannot resume an ``atr-searched`` run's checkpoint either.
    ``pinned`` (the default) is unrestricted."""
    if not _policy_searches_atr(policy):
        return
    if not name or "-atr27" not in name:
        sys.exit(
            f"ba2-test: --rm-toggle-policy {policy} requires --name (or --name-prefix) to "
            f"contain '-atr27' (got {name!r}) -- this policy changes what the run scores, and a "
            f"job name that could collide with a pinned run's name risks resuming its checkpoint "
            f"into the wrong search or skipping a policy run as 'already completed'.")
    if _policy_searches_regime(policy) and "-rgov" not in name:
        sys.exit(
            f"ba2-test: --rm-toggle-policy {policy} requires --name (or --name-prefix) to "
            f"contain '-rgov' as well as '-atr27' (got {name!r}) -- it searches the regime "
            f"overlay, so its name must never match an atr-searched run's.")


#: The name token a ``--decision-times`` job must carry (see ``_resolve_decision_times``).
DECISION_TIMES_NAME_TOKEN = "timegene"
#: ``--decision-times split`` (goal2027 2.4): the ENTRY time and the MANAGE time are searched as two genes.
#: A different gene space is a different job, so it carries its own name token.
DECISION_TIMES_SPLIT = "split"
DECISION_TIMES_SPLIT_NAME_TOKEN = "timesplit"


def _decision_times_is_split(raw) -> bool:
    """True for ``--decision-times split`` (the default seven values, as TWO genes)."""
    return raw is not None and str(raw).strip() == DECISION_TIMES_SPLIT


def _resolve_decision_times(raw, command: str, *, interval: str, name: "str | None",
                            bypass_jobs, option_jobs) -> "list | None":
    """``--decision-times 09:35,09:40,...|default|split|fixed`` -> the validated, sorted list, or None
    (flag absent or ``fixed``: no gene, the single shared default time). ``default`` is the shared
    ``DEFAULT_DECISION_TIME_CHOICES``; ``split`` is the same seven values searched as TWO genes
    (``schedule:entry_time`` + ``schedule:manage_time``, goal2027 2.4) and requires ``timesplit`` in the
    name instead of ``timegene``.

    Everything refused HERE, before a row is written, so a bad flag costs nothing:
      * a daily-clock job (``--interval 1d``): a decision time means nothing with one bar a day;
      * an option job (daily clock, the option code paths must stay untouched);
      * a bypass expert (FactorRanker): it gets no schedule genes, the gene would be dead;
      * a value that is not HH:MM on the bar grid, strictly inside the session's first and last
        bar (``ba2_common.core.schedule_genes.validate_decision_times``);
      * a job name without ``timegene`` in it: the flag changes what the run scores, and a name
        that could equal a plain run's name risks skipping as 'already completed' or resuming
        that run's checkpoint (the gene space also differs, so the checkpoint FINGERPRINT would
        refuse the resume, but the name guard stops the skip-by-name first).
    """
    if raw is None or str(raw).strip() == "fixed":
        return None   # plain optimize / explicit `fixed`: the single shared DEFAULT_DECISION_TIME
    from ba2_common.core.schedule_genes import parse_decision_times_arg

    if bypass_jobs:
        sys.exit(f"ba2-test {command}: --decision-times is not supported for a bypass expert "
                 f"({sorted(bypass_jobs)}): its schedule genes are not searched, the gene would "
                 f"be dead")
    if option_jobs:
        sys.exit(f"ba2-test {command}: --decision-times is refused for option jobs "
                 f"({sorted(option_jobs)}): option backtests run on a DAILY clock, one bar per "
                 f"session, so there is no decision time to search")
    split = _decision_times_is_split(raw)
    try:
        times = parse_decision_times_arg("default" if split else raw, interval)
    except ValueError as e:
        sys.exit(f"ba2-test {command}: --decision-times: {e}")
    token = DECISION_TIMES_SPLIT_NAME_TOKEN if split else DECISION_TIMES_NAME_TOKEN
    if not name or token not in name:
        sys.exit(f"ba2-test {command}: --decision-times {'split ' if split else ''}requires --name (or "
                 f"--name-prefix) to contain {token!r} (got {name!r}) -- the run's identity "
                 f"must differ from a plain run of the same expert/strategy")
    return times


def _refuse_reused_timegene_name(name: str, times: "list | None", command: str, *,
                                 split: bool = False) -> None:
    """Refuse (exit) a run whose NAME is already a COMPLETED optimization carrying a DIFFERENT
    decision-time list: the name is the job's identity (skip-by-name, checkpoint key), so reusing
    it for another list would either skip the new run as 'done' or compare unlike results under
    one name. The matrix drivers cannot hit this (the list is in their name digest); a hand-run
    ``optimize --name ...-timegene...`` can."""
    if not times:
        return
    from app.models.database import SessionLocal
    from app.models.strategy_optimization import StrategyOptimization
    db = SessionLocal()
    try:
        rows = (db.query(StrategyOptimization)
                .filter(StrategyOptimization.name == name, StrategyOptimization.status == "completed")
                .all())
        stored = []
        for r in rows:
            params = (r.optimization_config or {}).get("expert_params") or {}
            if split:
                # a split job is the SAME job only when it also searched the split pair over this list
                ent = (params.get("schedule:entry_time") or {}).get("choices")
                man = (params.get("schedule:manage_time") or {}).get("choices")
                stored.append((r.id, ent if ent == man else (ent, man)))
            else:
                if "schedule:entry_time" in params or "schedule:manage_time" in params:
                    stored.append((r.id, "split entry/manage genes"))
                    continue
                spec = params.get("schedule:time") or {}
                stored.append((r.id, spec.get("choices")))
    finally:
        db.close()
    other = [(i, c) for i, c in stored if c != list(times)]
    if other:
        sys.exit(f"ba2-test {command}: name {name!r} is already a COMPLETED optimization "
                 f"#{other[0][0]} with decision times {other[0][1]!r}, not {list(times)!r}. Use a "
                 f"different --name: the name is the job's identity (skip-by-name, checkpoint).")


def _decision_time_gene(times: "list | None", *, split: bool = False) -> dict:
    """The ``expert_params`` entries (pre-namespaced) that declare the decision-time gene(s); {} when
    no ``--decision-times`` was given, so every other job's gene space is untouched. ``split``
    (goal2027 2.4) declares ``schedule:entry_time`` and ``schedule:manage_time`` instead of the single
    ``schedule:time`` (never both)."""
    if not times:
        return {}
    if split:
        return {"schedule:entry_time": {"optimize": True, "choices": list(times)},
                "schedule:manage_time": {"optimize": True, "choices": list(times)}}
    return {"schedule:time": {"optimize": True, "choices": list(times)}}


def _option_fixed_settings_for(spec: dict, strategy_kind: "str | None") -> dict:
    """The spec's ``option_fixed_settings`` when ``strategy_kind`` is an option job, else {}.

    ONE rule, read by ``_expert_run_settings`` (what the job runs) AND by
    ``tools/run_options_matrix.discovery_name`` (what the job is CALLED): a job's identity has
    to change exactly when its settings do, or a "mirror" job would SKIP on, or resume the GA
    checkpoint of, a completed "same" job of the same name. Option kind = ``_OPTION_STRATEGY_KEYS``
    minus ``O_STK``, the plain-equity control arm (same carve-out as ``_rm_opt_for``).
    """
    if strategy_kind in _OPTION_STRATEGY_KEYS and strategy_kind != "O_STK":
        return dict(spec.get("option_fixed_settings") or {})
    return {}


#: Settings a STRATEGY pins for every job that runs it (and the RM genes that would then be dead). SQM's entry stop is
#: a ruleset stop; at entry the RM's safeguard stop is attached instead whenever it is TIGHTER
#: (``position_sizing.reconcile_protective_stop``; ``allow_ruleset_sl_loosen`` does not apply there). With
#: ``use_atr_stop`` off the safeguard distance is ``max(risk_per_trade_pct, min_stop_loss_pct)`` -- 3% to 15% across the
#: RM genes -- so the searched -14..-6% stop would be dead whenever that distance is smaller. Pinning the floor at
#: 15% (above the loosest stop gene, 14%) is enough: ``risk_per_trade_pct`` only ever sets that STOP distance (never the
#: position size: notional sizes by the per-instrument cap, risk_atr by ``atr_risk_budget_pct``), its gene tops out at
#: 10 < 15, and ATR (``min(risk, atr * mult)``) can only shorten the candidate before the floor, so the safeguard
#: distance is exactly 15% for every genome in every sizing mode (regime scaling only widens it). ``risk_per_trade_pct``
#: therefore stays a gene. Only ``min_stop_loss_pct`` is dropped from the SQM gene space (``_rm_opt_for``). The pin
#: reaches live through the export.
_STRATEGY_FIXED_SETTINGS = {"SQM": {"min_stop_loss_pct": 15.0}}


def _expert_run_settings(spec: dict, universe: list, overrides: "dict | None" = None, *,
                         strategy_kind: "str | None" = None,
                         rm_toggles_unpinned: "list | None" = None,
                         sizing_mode_searched: bool = False) -> dict:
    """Expert settings for a run: the spec's fixed_settings, plus the run universe injected into
    the expert's own universe setting when the spec names one (``universe_setting`` — for an
    expert that reads its universe from a setting, not from enabled_instruments; no current
    spec names one since PremiumSeller's removal, 2026-08-31).

    ``overrides`` wins over fixed_settings. Used by ``--sizing-mode`` so the SAME expert spec can
    be run once per sizing mode without editing _EXPERT_OPT. (``--search-sizing-mode`` now offers the
    gene alternative, goal2027 item 2.1: under notional only ``atr_risk_budget_pct`` is dead; the stop
    genes act in both modes since ``_ensure_safeguard_stop`` runs in notional too. Decode drops the
    budget, so a crossover that flips the mode no longer scores it with an unselected budget. The older
    "five ATR genes are inert under notional" argument for two matrices predates that.)

    ``risk_manager_mode`` (review finding M5, 2026-09-01) is plumbed here and NOWHERE ELSE:
    a spec that names one has it written onto the run's expert settings, from which
    ``strategy_optimization_handler._build_daily_trial_config`` carries it into every trial
    (that dict passes expert settings through wholesale, so nothing downstream drops it) and
    ``daily_backtest_handler`` reads it. Until this existed the ``classic_options`` mode was
    selectable by a live expert and by a hand-written config, but by no GRID JOB -- the
    option risk manager could not be searched at all.

    ABSENT IS THE DEFAULT and stays absent: a spec that does not name the key produces the
    same settings dict it always did, byte for byte, so every existing job is unchanged.
    ``test_no_shipped_expert_spec_selects_a_risk_manager_mode`` pins that.

    ``rm_toggles_unpinned`` (the --rm-toggle-policy run policy) relaxes ``_INERT_RM_TOGGLES`` for
    exactly the keys it names -- see ``_pinned_rm_toggles``. ``None``/``[]`` (every call site
    before this policy existed, and every ``pinned``-policy run) pins both toggles off exactly as
    before.

    ``option_fixed_settings`` (optional spec key) is layered over ``fixed_settings`` only when
    ``strategy_kind`` is an option strategy (see ``_option_fixed_settings_for``). It lets ONE expert spec
    serve both the equity grids and the option grids with a setting the option grids need
    (DeterministicScorer's ``macro_short_side``) without moving any equity job. No kind given
    (bypass experts, ad-hoc callers) = not an option job = the plain ``fixed_settings``.

    ``sizing_mode_searched`` (``--search-sizing-mode``, goal2027 item 2.1): the spec's pinned ``sizing_mode``
    is REMOVED, so the ``model:sizing_mode`` gene is the only source (no pin to disagree with it, none
    persisted into ``expertFixedSettings``). Under notional only ``atr_risk_budget_pct`` is dead -- the
    stop-distance genes still act through ``_ensure_safeguard_stop`` -- see
    docs/plans/2026-10-25-goal2027-sizing-gene-plan.md; decode neutralises it
    (``strategy_param_space.neutralise_sizing_genes``).
    """
    settings = dict(spec["fixed_settings"])
    if sizing_mode_searched:
        settings.pop("sizing_mode", None)
    settings.update(_option_fixed_settings_for(spec, strategy_kind))
    settings.update(_STRATEGY_FIXED_SETTINGS.get(strategy_kind, {}))
    # HISTORICALLY INERT, PINNED SO THEY STAY THAT WAY -- unless a run policy unpinned one.
    # See _INERT_RM_TOGGLES / _pinned_rm_toggles.
    settings.update(_pinned_rm_toggles(rm_toggles_unpinned))
    if spec.get("universe_setting"):
        settings[spec["universe_setting"]] = ",".join(universe)
    if spec.get("risk_manager_mode"):
        settings["risk_manager_mode"] = spec["risk_manager_mode"]
    # A style's risk block (stage 2, plan §3 items 8-9) selects the mode and writes its FIXED
    # rails; its searched rails are genes (``_rm_opt_for``). A spec naming another mode is a
    # conflict, refused rather than silently overridden.
    risk = _style_risk(strategy_kind)
    if risk:
        mode = risk["risk_manager_mode"]
        if spec.get("risk_manager_mode") not in (None, mode):
            raise ValueError(f"style risk_manager_mode {mode!r} conflicts with the expert "
                             f"spec's {spec['risk_manager_mode']!r}")
        settings["risk_manager_mode"] = mode
        settings.update(risk.get("fixed", {}))
    if overrides:
        settings.update(overrides)
    return settings


def _new_job_expert_run_settings(expert: str, spec: dict, universe: list,
                                 overrides: "dict | None" = None, **kwargs) -> dict:
    """``_expert_run_settings`` for a job being CREATED: it also states the current default of
    every setting whose default changed after results were produced (DeterministicScorer
    ``yc_scale`` 0.005 -> 0.5, 2026-11-09; see ``ba2_common.core.legacy_setting_defaults``).

    A stored block that does not state such a key resolves the LEGACY value in the backtest engine
    and in the deploy export -- that is what keeps a pre-change row reproducible -- so a new job
    must state the new value or it would run (and later re-run) as a legacy one."""
    from app.services.backtest.daily_backtest_handler import new_job_expert_settings
    return new_job_expert_settings(expert, _expert_run_settings(spec, universe, overrides, **kwargs))


def _sizing_overrides(args) -> "dict | None":
    """``{"sizing_mode": ...}`` when --sizing-mode was given, else None (spec default stands)."""
    mode = getattr(args, "sizing_mode", None)
    return {"sizing_mode": mode} if mode else None


def _apply_options_seam(spec: dict, backtest_block: dict) -> None:
    """Options experts need the offline options-cache seam: a non-None options_cache_db makes
    run_daily_backtest build + inject the HistoricalOptionsProvider (the value is forwarded
    per-trial by strategy_optimization_handler._build_daily_trial_config). No-op for equity
    experts (byte-identical)."""
    if spec.get("options"):
        from app.services.backtest.daily_backtest_handler import default_options_cache_db
        backtest_block["options_cache_db"] = default_options_cache_db()


#: ``--ohlcv-history-source`` help, shared by every subcommand that creates a job.
_HISTORY_SOURCE_HELP = (
    "OHLCV history the job reads and is STAMPED with (ohlcv_history_source on the run config, in the "
    "checkpoint fingerprint, and in a matrix driver's job name): fmp = CACHE_FOLDER/FMPOHLCVProvider, "
    "alpaca = CACHE_FOLDER/AlpacaHistoryOHLCVProvider (raw SIP bars + the verified split table). "
    "Default: alpaca for EQUITY jobs; fmp for OPTION jobs (an option expert or an option strategy) "
    "(unchanged); an option job MAY be stated as alpaca: ThetaData strikes are as-traded and the "
    "split basis then comes from the verified split table of the alpaca cache (a missing symbol or "
    "an uncertified cache refuses, naming it).")


def _add_history_source_arg(parser) -> None:
    """``--ohlcv-history-source {fmp,alpaca}`` (None = not stated; ``_resolve_history_source`` decides)."""
    from ba2_common.core.ohlcv_history import HISTORY_SOURCES
    parser.add_argument("--ohlcv-history-source", choices=sorted(HISTORY_SOURCES), default=None,
                        help=_HISTORY_SOURCE_HELP)


#: ``--estimates-source`` help, shared by every subcommand that creates a job.
_ESTIMATES_SOURCE_HELP = (
    "Where the job's analyst estimates come from; REQUIRED, no default (estimates_source on the run config, "
    "in the checkpoint fingerprint). fmp = FMP /analyst-estimates, which returns ONLY today's consensus: a "
    "historical estimate read then raises EstimatesNotPointInTime. alphavantage = the point-in-time quarterly "
    "consensus (Alpha Vantage EARNINGS_ESTIMATES, split-adjusted), read from the prewarmed cache.")


def _add_estimates_source_arg(parser) -> None:
    """``--estimates-source {fmp,alphavantage}`` (required at job creation: ``_resolve_estimates_source``)."""
    from ba2_common.core.estimates_source import ESTIMATES_SOURCES
    parser.add_argument("--estimates-source", choices=list(ESTIMATES_SOURCES), default=None,
                        help=_ESTIMATES_SOURCE_HELP)


def _resolve_estimates_source(args, command: str) -> str:
    """The job's estimates source: as stated, else the run REFUSES (no default)."""
    from ba2_common.core import estimates_source as _es
    try:
        return _es.require_stated_estimates_source(getattr(args, "estimates_source", None), command)
    except _es.EstimatesSourceMissing:
        sys.exit(f"ba2-test {command}: REFUSED: --estimates-source {{fmp,alphavantage}} is required; a "
                 f"backtest must name where its analyst estimates come from (fmp has no history of "
                 f"revisions, alphavantage is point-in-time). There is no default.")


def _refuse_reused_estimates_source_name(name: str, source: str, command: str) -> None:
    """Refuse (exit) a run whose NAME is a COMPLETED optimization stamped with a DIFFERENT estimates source
    (same reasoning as ``_refuse_reused_history_source_name``). An unstamped stored job read FMP."""
    from ba2_common.core.estimates_source import ESTIMATES_SOURCE_KEY
    from app.models.database import SessionLocal
    from app.models.strategy_optimization import StrategyOptimization

    def _find(node):
        if isinstance(node, dict):
            if ESTIMATES_SOURCE_KEY in node:
                return node[ESTIMATES_SOURCE_KEY]
            node = list(node.values())
        if isinstance(node, list):
            for v in node:
                found = _find(v)
                if found is not None:
                    return found
        return None

    db = SessionLocal()
    try:
        rows = (db.query(StrategyOptimization)
                .filter(StrategyOptimization.name == name, StrategyOptimization.status == "completed").all())
        clashes = []
        for r in rows:
            stored = _find(r.optimization_config or {}) or "fmp"
            if stored != source:
                clashes.append((r.id, stored))
    finally:
        db.close()
    if clashes:
        sys.exit(f"ba2-test {command}: REFUSED: --name {name!r} is already a completed optimization "
                 f"{clashes} (id, estimates source) but this run uses {source!r}. Use a name that differs "
                 f"(matrix_flags.with_estimates_source_name); one name must not stand for two estimate sources.")


def _is_option_job(spec: dict, strategy_kind: "str | None") -> bool:
    """An OPTION job: an options expert, or an option strategy / strategy group (the same test
    ``_resolve_decision_times`` is given)."""
    return bool(spec.get("options")) or bool(strategy_kind) and (
        strategy_kind in _OPTION_STRATEGY_KEYS or strategy_kind in _OPTION_GROUPS_ALL)


def _resolve_history_source(args, command: str, spec: dict, strategy_kind: "str | None") -> str:
    """The OHLCV history source this job runs on.

    Stated -> as stated (an unknown name never gets here: argparse ``choices``). Not stated ->
    ``DEFAULT_BT_HISTORY_SOURCE`` for an equity job and ``fmp`` for an option job, so the option
    grids behave exactly as before. An option job STATED as anything but fmp refuses here, before
    the job row, the strategy or any trial exists (``OptionHistorySourceUnsupported``)."""
    from app.services.backtest.history_source import OptionHistorySourceUnsupported, new_job_history_source
    try:
        return new_job_history_source(getattr(args, "ohlcv_history_source", None),
                                      uses_options=_is_option_job(spec, strategy_kind), where=command)
    except OptionHistorySourceUnsupported as e:
        sys.exit(f"ba2-test {command}: REFUSED: {e}")


def _refuse_reused_history_source_name(name: str, source: str, command: str) -> None:
    """Refuse (exit) a run whose NAME is already a COMPLETED optimization stamped with a DIFFERENT
    history source: the name is the job's identity (skip-by-name, checkpoint key), so reusing it
    would skip the new run as 'done' or compare results of two histories under one name. A stored
    optimization without the stamp ran on the legacy source (fmp). Matrix drivers put the source in
    the name (``matrix_flags.with_history_source_name``) and cannot hit this."""
    from ba2_common.core.ohlcv_history import LEGACY_HISTORY_SOURCE
    from app.models.database import SessionLocal
    from app.models.strategy_optimization import StrategyOptimization
    from app.services.backtest.history_source import find_history_stamp
    db = SessionLocal()
    try:
        rows = (db.query(StrategyOptimization)
                .filter(StrategyOptimization.name == name, StrategyOptimization.status == "completed")
                .all())
        clashes = []
        for r in rows:
            stored = find_history_stamp(r.optimization_config or {})
            stored = LEGACY_HISTORY_SOURCE if stored is None else stored
            if stored != source:
                clashes.append((r.id, stored))
    finally:
        db.close()
    if clashes:
        sys.exit(f"ba2-test {command}: REFUSED: --name {name!r} is already a completed optimization "
                 f"{clashes} (id, history source) but this run is on {source!r}. Use a name that "
                 f"differs (the matrix drivers add the source to the name); one name must not stand "
                 f"for two price histories.")


def _apply_options_store(args, backtest_block: dict) -> None:
    """Write the RESOLVED option store onto the run's backtest block (--options-store, else
    ``BACKTEST_OPTIONS_STORE``, else ``sqlite`` — resolve_options_store owns that order).

    Unconditional, and it stores the DECISION rather than the raw flag, because a grid does not
    run in one process: ``_cmd_optimize_batch`` hands the block to the task queue and the GA
    fans trials out to remote workers, which receive ONLY {config, fitness_metric, cache_root,
    inmem_trades} (worker_client.run_trial). No environment travels with a trial, so a store
    selected by exporting BACKTEST_OPTIONS_STORE reached the master and nothing else: the worker
    re-resolved to the sqlite default and served Alpaca history for a job the master reported as
    parquet. Recording it here also makes the persisted optimization_config replayable
    (rerun_handler feeds the SAME block back through _build_daily_trial_config).

    ``sqlite`` is what an unflagged run already resolved to, so writing it changes nothing for
    existing jobs — it only stops the answer depending on who is asking.
    """
    from app.services.backtest.options_store import (
        OPTION_HISTORY_SOURCE_KEY, resolve_options_store)
    source = getattr(args, "option_history_source", None)
    try:
        backtest_block["options_store"] = resolve_options_store(
            {"options_store": getattr(args, "options_store", None), OPTION_HISTORY_SOURCE_KEY: source})
    except ValueError as e:      # --option-history-source contradicting --options-store
        sys.exit(f"ba2-test: REFUSED: {e}")
    if source:
        # RECORDED when stated (the replayable run config names the vendor); identity-wise only the
        # non-legacy value counts (options_store.non_legacy_option_history_source).
        backtest_block[OPTION_HISTORY_SOURCE_KEY] = source


#: ``--option-history-source`` help, shared by every subcommand that creates an option job.
_OPTION_HISTORY_SOURCE_HELP = (
    "Whose option history the run reads: thetadata (the legacy store, ThetaDataOptionsProvider/) or "
    "alphavantage (AlphaVantageOptionsProvider/, filled by tools/download_av_option_chains.py; close-only "
    "bars, as-traded strikes, vendor NBBO/OI/IV/greeks). A view of --options-store for the two parquet "
    "vendors: stating both with different values is refused. Recorded on the run config as "
    "option_history_source; thetadata is the legacy implicit vendor and stays out of the checkpoint "
    "fingerprint, a non-legacy value joins it.")


def _add_option_history_source_arg(parser) -> None:
    """``--option-history-source {thetadata,alphavantage}`` (None = not stated: the store flag / env decide)."""
    from app.services.backtest.options_store import OPTION_HISTORY_SOURCES
    parser.add_argument("--option-history-source", choices=list(OPTION_HISTORY_SOURCES), default=None,
                        help=_OPTION_HISTORY_SOURCE_HELP)


def _report_option_history_coverage(args, symbols) -> None:
    """``prewarm --option-history-source``: the option store is filled by its own downloader, so prewarm
    only REPORTS (read-only, no network) how much of [--start, --end] the AV store holds per symbol."""
    source = getattr(args, "option_history_source", None)
    if not source:
        return
    if source != "alphavantage":
        print(f">> option history source thetadata: read from the ThetaData store; nothing to prewarm "
              f"(tools/warm_options_history.py fills it).", flush=True)
        return
    from datetime import date as _date
    from ba2_providers.options.alphavantage import AvOptionStore
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
    from download_av_option_chains import latest_session, trading_days
    start = _date.fromisoformat(args.start) if args.start else _date(2020, 1, 1)
    end = _date.fromisoformat(args.end[:10]) if args.end else latest_session()
    days = trading_days(start, end)
    store = AvOptionStore()
    short = {}
    for sym in symbols:
        got, want = store.coverage(sym, days)
        if got < want:
            short[sym] = want - got
    print(f">> option history source alphavantage ({store.root}): {len(symbols) - len(short)}/{len(symbols)} symbols "
          f"fully recorded over {start}..{end} ({len(days)} sessions)", flush=True)
    if short:
        worst = ", ".join(f"{s}:{n}" for s, n in sorted(short.items(), key=lambda kv: -kv[1])[:8])
        print(f"!! {len(short)} symbol(s) incomplete (days owed, worst first: {worst}). Run "
              f"tools/download_av_option_chains.py --start {start} --end {end}; a run on a gap trades nothing there.",
              flush=True)


# --- the LOWER TRADE FLOOR for the long-dated grid-2 keys -----------------------------------
#
# ``option_consistent_annual_return`` disqualifies a config below a hard trades/year floor
# (``strategy_fitness._CAR_HARD_MIN_TRADES_PER_YEAR`` = 12) and ramps credit up to
# ``_CAR_MIN_TRADES_PER_YEAR`` = 30. Those two numbers are a SCREENER expert's cadence. A
# structure that is OPENED at 270-540 DTE (floor lowered from 365, operator decision
# 2026-09-30 -- design §1b) and exited at a 90-240 DTE floor lives 30-450 CALENDAR DAYS by
# construction (270-240 at the fastest, 540-90 at the slowest), so over the grid's 1,095-day
# window ONE underlying supports between 1,095/450 = 2.4 and 1,095/30 = 36.5 sequential
# structures -- 0.8 to 12.2 per underlying per YEAR. Clearing a 12/yr floor therefore needs
# between (rounding up) 1 and 15 underlyings occupied CONTINUOUSLY, and design §1b measured
# that lowering the floor to 270 roughly doubles day-level availability versus the pre-2026-
# 09-30 365 floor -- the eligible slice of the universe is still a fraction of it at the SLOW
# end of this range, which is what the floor below still exists to cover. (The FAST end can
# now clear the platform default alone; the exemption is unconditional per strategy KEY, not
# per decoded window, so it still applies to every O_LEAP/O_PMCC genome, slow or fast --
# a floor of 3/8 stays comfortably below both ends of the new range, so it is still correct,
# just less tightly binding at the fast end than it was pre-2026-09-30.) On the default floor
# the metric would disqualify the long-dated arms for having the holding period the design
# chose for them, and the grid would report that as "LEAPS do not work".
#
# THESE TWO NUMBERS ARE AUTHORED FROM THAT ARITHMETIC, NOT MEASURED -- there is no grid-2 run
# to measure against yet, the same footing as the ARC bands above. 3/yr hard keeps a genuinely
# 1-or-2-trade artifact disqualified (2.4 structures/underlying is the SLOWEST single-name
# rate, so 3/yr still demands more than one name), and 8/yr full credit is about three
# concurrent names at the slow end.
#
# O_ERN IS DELIBERATELY ABSENT, and that is the load-bearing half of this table. Earnings
# events are quarterly per name and the design's own §8 calls O_ERN "the one key whose result
# deserves statistical weight" precisely because it gets hundreds of independent events
# in-window. Handing it a lower floor would remove the only breadth check the fitness applies
# to the key that can actually satisfy it -- and would let a 3-trades-a-year O_ERN genome, the
# clearest possible sign the entry gates are mis-tuned, score as a normal config.
#
# THE BACKSPREADS ARE OUT (corrected 2026-09-02, review of 746d59fd). They were briefly in,
# on a misreading of the plan: Task 10 says "a CONFIG naming the long-dated keys only", and
# design §2's long-dated family is O_LEAPC / O_LEAPP / O_PMCC. O_CBS/O_PBS are the separate
# CONVEXITY-FINANCED family at 60-180 DTE, and their own arithmetic says they never needed the
# exemption: a 60-180 DTE entry exited at a 20-45 DTE floor lives 15-160 days, i.e. 2.3-24
# structures per underlying per year, so the default 12/yr floor is reachable on a handful of
# names and disqualifies only a genuinely thin config -- which is exactly what it is for. A
# lower floor there would not have been "nearly inert", it would have been an unasked-for
# weakening of the only breadth check the fitness applies to them.
#
# THE KEY HERE IS THE LAUNCHED ONE, and after the 2026-09-02 merge that is the GROUP key
# "O_LEAP", not its two members: ``_apply_option_trade_floor`` is called with the strategy
# ``kind`` the CLI was given, and O_LEAPC/O_LEAPP are no longer launchable on their own (they
# are the group's bullish and bearish arms). Listing the members here instead would leave the
# real job -- ``--strategy O_LEAP`` -- on the default 12/yr floor, i.e. exactly the "LEAPS do
# not work" artefact the arithmetic above exists to prevent.
_OPTION_LOW_TRADE_FLOOR_STRATEGIES = {"O_LEAP", "O_PMCC"}
_OPTION_LOW_TRADE_FLOOR = {"car_hard_min_trades_per_year": 3.0,
                           "car_min_trades_per_year": 8.0}


def _apply_option_trade_floor(strategy_key: "str | None", backtest_block: dict) -> None:
    """Write the long-dated keys' trade-frequency objective onto the run's backtest block.

    A no-op for every other strategy, which keeps every existing job's fitness bit-identical:
    absent keys leave ``_car_trade_thresholds_for_experts`` on its expert/default resolution,
    exactly as before.

    A STRATEGY-level floor, not an expert-level one, because the holding period is a property
    of the STRUCTURE: the same expert driving O_LEAPC and O_LC produces cadences an order of
    magnitude apart, and a class attribute on the expert cannot tell them apart.
    """
    if strategy_key in _OPTION_LOW_TRADE_FLOOR_STRATEGIES:
        backtest_block.update(_OPTION_LOW_TRADE_FLOOR)
    elif strategy_key == _STYLE_KEY and any(
            k in _OPTION_LOW_TRADE_FLOOR_STRATEGIES for k in _style_member_keys(strategy_key)):
        # A STYLE with any long-dated member (plan Task 7, the any-member rule): its cadence
        # includes that member's, and the default floor would disqualify the member for the
        # holding period it was designed with. NOTE (Q14): option_car_target_soft30 replaces
        # the annual trade gate with min(structures / 30, 1) and never reads these two keys,
        # so under soft30 this floor is recorded but inert.
        backtest_block.update(_OPTION_LOW_TRADE_FLOOR)


def _bypass_gene_space(spec: dict) -> dict:
    """GA gene space for a BYPASS expert: its expert_params plus the narrow _BYPASS_RM_OPT block
    UNLESS the spec opts out (no_bypass_rm — for a bypass expert whose manager owns its exits,
    leaving risk_per_trade_pct with no reader; no current spec sets it since PremiumSeller's
    removal, 2026-08-31)."""
    return {**spec["expert_params"], **({} if spec.get("no_bypass_rm") else _BYPASS_RM_OPT)}


# Per-expert optimizable numeric decision settings (model:*) + the fixed (non-optimized)
# settings each expert still needs. RM params + TP/SL ranges are set on the Strategy below.
_EXPERT_OPT = {
    "FMPRating": {
        "expert_params": {
            "profit_ratio": {"optimize": True, "min": 0.5, "max": 1.5, "step": 0.1, "type": "float"},
            "min_analysts": {"optimize": True, "min": 5, "max": 25, "step": 5, "type": "int"},
            "price_target_window_days": {"optimize": True, "min": 30, "max": 180, "step": 30, "type": "int"},
            # Min analyst price targets behind the consensus (degenerate-consensus guard). Range
            # INCLUDES 0 ("no check") so the GA compares gating thinly-targeted names (e.g. the ASC
            # 1-analyst $19 consensus) against not gating. Grid searches {0,3,6}.
            "min_price_targets_per_quarter": {"optimize": True, "min": 0, "max": 6, "step": 3, "type": "int"},
            # Rating-recency window (months): when >0, min_analysts counts only analysts active
            # within this many months (from dated individual grades). 0 = no recency filter (full
            # standing-analyst count). Grid searches {0,3,6,9,12}.
            "max_analyst_age_months": {"optimize": True, "min": 0, "max": 12, "step": 3, "type": "int"},
            # CATEGORICAL: which analyst reference price the rating + the (S4) target-anchored TP
            # use. Optimized as a choice; the offset-from-target is S4's entry_actions TP gene
            # (entry:s4_tp:action_value).
            "target_price_type": {"optimize": True, "type": "choice",
                                  "choices": ["low", "consensus", "median", "high", "low_consensus_avg"]},
        },
        "fixed_settings": {"sizing_mode": "risk_atr"},
    },
    "FMPEarningsDrift": {
        "expert_params": {
            "surprise_min_pct": {"optimize": True, "min": 2.0, "max": 15.0, "step": 1.0, "type": "float"},
            "max_days_since_report": {"optimize": True, "min": 5, "max": 45, "step": 5, "type": "int"},
            "expected_profit_percent": {"optimize": True, "min": 3.0, "max": 20.0, "step": 1.0, "type": "float"},
            # 2026-07 addition: was a hardcoded flat 8% for every BUY regardless of signal
            # strength. 'static' preserves that exact behaviour (now GA-tunable instead of
            # fixed at the class default); 'dynamic' scales expected_profit up with how far
            # the EPS surprise exceeds surprise_min_pct. dynamic_scale=0 makes 'dynamic'
            # numerically identical to 'static', so the GA can freely discover either.
            # 2026-08-27: 'model' added (ba2_experts.analyst_target_model, commit a30794ac) --
            # a fundamentals-only P/E x forward-EPS price target, replacing the surprise
            # heuristic when selected. Falls back to 'static' behaviour whenever the model
            # can't compute an estimate, so this is always safe for the GA to pick.
            "expected_profit_mode": {"optimize": True, "type": "choice",
                                     "choices": ["static", "dynamic", "model"]},
            # 2026-11-07: the point-in-time price-target methods only. 'forward'/'trailing' read
            # FMP estimates, a single snapshot of today's revisions (lookahead), and a backtest
            # refuses them (analyst_target_model.EstimatesNotPointInTime).
            "model_target_method": {"optimize": True, "type": "choice",
                                    "choices": ["reported", "reported_2y"]},
            "dynamic_scale": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            # 2026-08-26 addition: a real earnings beat against a near-zero/negative analyst
            # estimate (surprise_pct's denominator) produces a mathematically-correct but
            # meaningless surprise -- e.g. reported 0.76 vs estimated -0.04 is a genuine beat,
            # but "2000% surprise" is not a number 'dynamic' mode should scale a price target
            # from. Hit live 2026-08-26 (instance 6, SA): expected_profit_percent=3977%,
            # unreachable and distorting order-priority scoring against every other candidate
            # (TradeRiskManagement.compute_order_priority_score is weighted by it directly).
            # Range 20-500: below the GA's own expected_profit_percent ceiling (20) the cap
            # would silently override 'static' mode's own tuned value, which defeats the point.
            "max_expected_profit_percent": {"optimize": True, "min": 20.0, "max": 500.0,
                                            "step": 20.0, "type": "float"},
        },
        "fixed_settings": {"sizing_mode": "risk_atr"},
    },
    # GRID 2's event expert (design 2026-08-31 §9, plan Task 11). The three ranking weights are
    # RATIOS (composite_confidence is a weighted MEAN over the PRESENT features, invariant to a
    # common rescale -- see the class docstring's "Normalization" section), so the same
    # 0.0-2.0/step 0.25 band FactorRanker's factor_weight_* genes use applies unchanged: what the
    # GA searches is relative importance, not an absolute unit.
    "FMPEarningsEvent": {
        "expert_params": {
            "w_hist_move": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            "w_surprise_vol": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            "w_vol_cheapness": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            # AMENDMENT 2026-09-01: 0-5, 0 = gate OFF (the expert's own get_settings_definitions
            # documents this; _process's ``if min_analysts > 0`` implements it). Measured (module
            # docstring): the OLD default=3 refused 66% of the universe at a 2023-06-10 as-of and
            # 47% at 2025-06-10 -- a range that never reached the low end would leave most of the
            # mid/small bands unreachable, exactly where design §9 says O_ERN runs FIRST. The
            # class DEFAULT is now 1 (Task 11); this gene is what searches the selection question.
            "min_analysts": {"optimize": True, "min": 0, "max": 5, "step": 1, "type": "int"},
            # Boolean gene: encoded as a 2-choice categorical (index 0/1 -> False/True), the
            # standard pattern _collect_expert already handles for any "choice"-typed expert
            # param -- no new gene TYPE needed. See the class docstring: an unconfirmed
            # ('--'/missing) FMP announcement slot means the date itself is unpinned, so this
            # toggles whether the GA is allowed to trade a date that might still slip.
            "allow_unconfirmed_dates": {"optimize": True, "type": "choice",
                                        "choices": [False, True]},
        },
        "fixed_settings": {"sizing_mode": "risk_atr"},
    },
    "FMPInsiderClusterBuy": {
        "expert_params": {
            "lookback_days": {"optimize": True, "min": 30, "max": 120, "step": 15, "type": "int"},
            "min_insiders": {"optimize": True, "min": 2, "max": 6, "step": 1, "type": "int"},
            # 2026-08-27 addition (ba2_experts.analyst_target_model, commit a30794ac): this
            # expert's expected_profit_percent was previously a flat, never-GA-tuned constant --
            # 'model' replaces it with a fundamentals-only P/E x forward-EPS estimate, falling
            # back to the flat value whenever the model can't compute one. No 'dynamic' mode
            # exists for this expert (that's FMPEarningsDrift-specific, keyed on EPS-surprise
            # magnitude, which this expert doesn't have).
            "expected_profit_mode": {"optimize": True, "type": "choice",
                                     "choices": ["static", "model"]},
            # 2026-11-07: the point-in-time price-target methods only. 'forward'/'trailing' read
            # FMP estimates, a single snapshot of today's revisions (lookahead), and a backtest
            # refuses them (analyst_target_model.EstimatesNotPointInTime).
            "model_target_method": {"optimize": True, "type": "choice",
                                    "choices": ["reported", "reported_2y"]},
            # Same range and rationale as FMPEarningsDrift's cap of the same name (added after
            # a live 3977% blowup there): a sane anchor P/E can still compound with a large
            # following-period EPS growth estimate into an unrealistic multi-bagger target.
            "max_expected_profit_percent": {"optimize": True, "min": 20.0, "max": 500.0,
                                            "step": 20.0, "type": "float"},
        },
        "fixed_settings": {"sizing_mode": "risk_atr"},
    },
    # PullbackReversion (goal2027 design 2026-11-10 part 4): LONG ONLY. Short-horizon RSI dip in an
    # uptrend. Its own signal is the entry (BUY) and the exit_mode exit (SELL -> the strategy's
    # exit_bearish rule); the stop / take-profit / time exits come from the S-strategy's standard exit
    # rules, so no exit is generated here. Ranges are the expert's own validation bounds
    # (PullbackReversion.pullback_signal: rsi_period 2-5, entry_threshold 1-30, rsi_exit 50-90).
    # Choice ORDER is a persisted contract (the GA stores the index): it follows the expert's tuples.
    "PullbackReversion": {
        # A daily dip signal (RSI extreme): entry is scanned EVERY weekday, the weekday genes are not
        # searched (see _daily_entry). Measured 2026-11-11: on a searched weekly cadence 11 of 11
        # genomes opened zero trades over 2022-2023.
        "daily_entry": True,
        "expert_params": {
            "rsi_period": {"optimize": True, "min": 2, "max": 5, "step": 1, "type": "int"},
            "entry_threshold": {"optimize": True, "min": 5.0, "max": 30.0, "step": 5.0, "type": "float"},
            "trend_gate": {"optimize": True, "type": "choice",
                           "choices": ["sma200", "slope_ohlcv_v1", "sma200_and_spy"]},
            "exit_mode": {"optimize": True, "type": "choice",
                          "choices": ["sma5", "rsi", "sma5_or_choch", "time"]},
            "rsi_exit": {"optimize": True, "min": 50.0, "max": 90.0, "step": 10.0, "type": "float"},
        },
        "fixed_settings": {"sizing_mode": "risk_atr", "direction": "long"},
    },
    # DeterministicScorer — LLM-free multi-section scorer. Gene choices stay PARSIMONIOUS
    # on purpose (memo §5.3: free-weight sweeps over many signals overfit fast): section
    # weights, decision thresholds, ATR multiples, and the analyst-section switch (the
    # bias question: w_analyst searches {0,0.1,0.2,0.3,0.4} so the grid itself measures
    # whether ratings add value or double-count momentum). z_veto / k_compress / periods
    # stay fixed in v1 — widen the space only after this first grid reports OOS.
    "DeterministicScorer": {
        "expert_params": {
            # FLOORS DROPPED TO 0.0 (2026-09-19). The old floors (0.2 / 0.1) made the two
            # core sections permanently mixed: "technical only" needs w_fundamental == 0 and
            # "fundamental only" needs w_technical == 0, and neither was reachable, so the
            # grid could never answer which section carries the signal. Nothing downstream
            # objects -- combine.normalize_weights renormalises over the POSITIVE weights, a
            # single surviving section gets weight 1.0, and no guard rejects a one-section
            # config (n_sections is recorded, never consulted as a floor). The degenerate
            # all-zero genome scores 0.0 everywhere, emits HOLD, trades nothing and is
            # disqualified by the trade gate like any other dead genome -- a handful of wasted
            # trials, which is cheaper than a search space that cannot express the question.
            "w_technical": {"optimize": True, "min": 0.0, "max": 0.8, "step": 0.1, "type": "float"},
            "w_fundamental": {"optimize": True, "min": 0.0, "max": 0.7, "step": 0.1, "type": "float"},
            "w_analyst": {"optimize": True, "min": 0.0, "max": 0.4, "step": 0.1, "type": "float"},
            # Same bias question as w_analyst, for the PEAD section: FMPEarningsDrift
            # already trades this signal standalone, so the grid — not the default —
            # decides whether it ALSO pays for its weight inside the composite. Both
            # ranges start at 0.0 so "this section adds nothing" stays reachable.
            "w_earnings": {"optimize": True, "min": 0.0, "max": 0.4, "step": 0.1, "type": "float"},
            "macro_mode": {"optimize": True, "type": "choice", "choices": ["multiply", "gate", "off"]},
            # RANGE MEASURED, not guessed (2026-08-17). Every final score over 5,970 bars was
            # captured: the distribution tops out at +0.562, so the OLD 0.3-0.7 range spent
            # 0.6 and 0.7 on values that can NEVER fire (0.00% of bars) and 0.5 on 1.83% --
            # three of its five values were dead or near-dead, which is most of why 34 of 40
            # genomes in opt 333 disqualified on trade count. 0.15-0.45 is entirely live
            # (57.7% down to ~10% of bars).
            "theta_buy": {"optimize": True, "min": 0.15, "max": 0.45, "step": 0.05, "type": "float"},
            "theta_sell": {"optimize": True, "min": 0.1, "max": 0.4, "step": 0.1, "type": "float"},
            "k_stop": {"optimize": True, "min": 1.5, "max": 3.0, "step": 0.5, "type": "float"},
            "k_target": {"optimize": True, "min": 3.0, "max": 6.0, "step": 1.0, "type": "float"},
            # 2026-11-07 (owner): the fundamentals price target as an alternative to the ATR target
            # for BUYs (falls back to ATR when the model has no answer for the symbol).
            "use_model_target": {"optimize": True, "type": "choice", "choices": [False, True]},
            # 2026-11-07: the point-in-time price-target methods only. 'forward'/'trailing' read
            # FMP estimates, a single snapshot of today's revisions (lookahead), and a backtest
            # refuses them (analyst_target_model.EstimatesNotPointInTime).
            "model_target_method": {"optimize": True, "type": "choice",
                                    "choices": ["reported", "reported_2y"]},
            "max_expected_profit_percent": {"optimize": True, "min": 20.0, "max": 500.0,
                                            "step": 20.0, "type": "float"},
        },
        "fixed_settings": {"sizing_mode": "risk_atr"},
        # Stock grids only (goal2027, 2026-11-07): option jobs keep their pre-existing DS space.
        "stock_only_params": ("use_model_target", "model_target_method", "max_expected_profit_percent"),
        # OPTION JOBS ONLY (plan 2026-09-24 Task 10, stage-1 relaunch): the regime multiplier
        # mirrors on the SELL side, so a bearish regime amplifies SELL conviction instead of
        # muting it -- without it the bearish option arms (O_LP, O_BEARCS) get almost no SELL
        # supply in exactly the years they exist for (2022: 7.7% -> 0.6% of bars below -0.4).
        # A FIXED setting, not a gene. Scoped to option kinds by _expert_run_settings because
        # this spec is shared with the equity grids, whose S1-S7 and O_STK (the equity control
        # arm) results must stay comparable with every run on record -- the expert default
        # ("same") is what they get. Every key here must also be listed in
        # strategy_optimization_handler.CHECKPOINT_IDENTITY_EXPERT_SETTINGS (pinned by test), and
        # run_options_matrix folds this dict into the discovery job name.
        "option_fixed_settings": {"macro_short_side": "mirror"},
    },
    # MLForecast (ml_forecast design 2026-10-25 §2): maps a PRECOMPUTED forecast-store row to a signal, so a trial
    # only re-maps rows (no model inference in the GA). `model_key` picks among the BUILT stores by alias
    # (<card_id>[+covariates], resolved from each store's meta.json). Ranges MEASURED on the 2025 NDX100 stores
    # (pilot 2026-10-26), see the pilot report.
    "MLForecast": {
        "expert_params": {
            # LOG-space TimesFM cards: the price-space cards abort on a collapse extrapolated through 0 (TTD 2026-08).
            "model_key": {"optimize": True, "type": "choice", "choices": ["timesfm3-log-ctx512", "timesfm3-log-ctx2048"]},
            "horizon": {"optimize": True, "type": "choice", "choices": [5, 10, 20]},
            # MEASURED 2025 NDX100, timesfm3-log-ctx512: |q50| p90 = 2.0 / 3.4 / 5.9 % (h5/h10/h20), p99 4.7-15.4 %;
            # the lift sits in the tail (h10 q50 >= 5 %: +2.08 % mean 10-session return vs +0.67 % for all rows), so
            # the range reaches 8 %.
            "min_edge_pct": {"optimize": True, "min": 0.5, "max": 8.0, "step": 0.5, "type": "float"},
            # MEASURED: P(up) from the deciles showed NO lift at any threshold (h10 P>=65: +0.58 % vs +0.67 % all),
            # so the gate must be able to (almost) vanish: 51 keeps MappingGenes' min_prob > 50.
            "min_prob": {"optimize": True, "min": 51.0, "max": 75.0, "step": 4.0, "type": "float"},
            # MEASURED q10-q90 width in ATR14: median 3.9 / 5.6 / 7.8 (h5/h10/h20), p90 4.8 / 7.0 / 10.2. The design's
            # 1-6 range would have shut nearly every h20 row and most h5 rows.
            "max_uncertainty": {"optimize": True, "min": 3.0, "max": 12.0, "step": 1.0, "type": "float"},
            "tp_quantile": {"optimize": True, "min": 60.0, "max": 90.0, "step": 10.0, "type": "float"},
            "sl_quantile": {"optimize": True, "min": 10.0, "max": 40.0, "step": 10.0, "type": "float"},
            "exit_flip_prob": {"optimize": True, "min": 55.0, "max": 70.0, "step": 5.0, "type": "float"},
            # NO rank_top_n gene here: the ranking mode (strategy MLR) adds it for MLR jobs only
            # (_apply_ml_rank_top_n, --ml-rank-top-n), so MLH / MLF / S1 keep their gene space and trial sequence.
        },
        # S1 runs long-only (shorts need the engine's enable_short), so a SELL entry gene would only spend
        # population on a knob that cannot act; a bearish forecast still exits a held long via the flip.
        "fixed_settings": {"enable_sell": False},
    },
    # NOTE: FinnHubRating is intentionally NOT optimized — it is REDUNDANT with FMPRating (both
    # are analyst-consensus rating experts on the same large-cap universe).
    # FMPSenateTraderWeight — congressional (senate) disclosed-trade signal. Sparse per symbol,
    # so it needs a BROAD universe where senators actually trade (NDQ30 is too narrow; assess a
    # wider list). Optimizes the disclosure/recency/consensus knobs.
    "FMPSenateTraderWeight": {
        "expert_params": {
            # 2026-07-28: ceilings raised 60->270 / 120->365. The old fence made a 9-12 month
            # lookback UNSEARCHABLE, so "old but still-open positions carry signal" was never
            # rejected on evidence -- it was never asked. Two winners had already pushed toward
            # the old ceiling (S2 chose exec=105 of max 120), which hints the optimum may sit
            # outside it. Steps widened to keep the grid coarse rather than exploding the space.
            "max_disclose_date_days": {"optimize": True, "min": 15, "max": 270, "step": 15, "type": "int"},
            "max_trade_exec_days": {"optimize": True, "min": 30, "max": 365, "step": 30, "type": "int"},
            # Distinct genes on purpose: require_still_held is a FILTER (drop disclosers who
            # sold out), min_still_holders is a CONSENSUS floor on open positions. Bundling them
            # with min_traders would hide which one carries the signal. Only meaningful once the
            # window is long enough for sales to have happened, which is why they land together
            # with the widened ceilings above.
            "require_still_held": {"optimize": True, "min": 0, "max": 1, "step": 1, "type": "int"},
            "min_still_holders": {"optimize": True, "min": 0, "max": 4, "step": 1, "type": "int"},
            "max_trade_price_delta_pct": {"optimize": True, "min": 5.0, "max": 20.0, "step": 2.5, "type": "float"},
            "growth_confidence_multiplier": {"optimize": True, "min": 2.0, "max": 8.0, "step": 1.0, "type": "float"},
            "confidence_to_profit_factor": {"optimize": True, "min": 0.05, "max": 0.30, "step": 0.05, "type": "float"},
            # 2026-11-07 (owner): a BUY's expected profit from the fundamentals price target
            # instead of confidence x factor (static kept when the model has no answer).
            "expected_profit_mode": {"optimize": True, "type": "choice", "choices": ["static", "model"]},
            # 2026-11-07: the point-in-time price-target methods only. 'forward'/'trailing' read
            # FMP estimates, a single snapshot of today's revisions (lookahead), and a backtest
            # refuses them (analyst_target_model.EstimatesNotPointInTime).
            "model_target_method": {"optimize": True, "type": "choice",
                                    "choices": ["reported", "reported_2y"]},
            "max_expected_profit_percent": {"optimize": True, "min": 20.0, "max": 500.0,
                                            "step": 20.0, "type": "float"},
            "min_traders": {"optimize": True, "min": 1, "max": 4, "step": 1, "type": "int"},
            "min_trades": {"optimize": True, "min": 1, "max": 4, "step": 1, "type": "int"},
            # Scoring-model knobs (2026-07 upgrade): trade-size filter/boost, sell-side
            # discount, focus cap, trader-count consensus, and historical trader-skill
            # weighting (hit rate of past disclosed buys over a forward horizon).
            "min_trade_amount": {"optimize": True, "min": 0.0, "max": 100000.0, "step": 25000.0, "type": "float"},
            "sell_signal_weight": {"optimize": True, "min": 0.0, "max": 1.0, "step": 0.25, "type": "float"},
            "symbol_focus_cap_pct": {"optimize": True, "min": 5.0, "max": 25.0, "step": 5.0, "type": "float"},
            "size_boost_max": {"optimize": True, "min": 0.0, "max": 30.0, "step": 10.0, "type": "float"},
            "consensus_bonus_per_trader": {"optimize": True, "min": 0.0, "max": 4.0, "step": 1.0, "type": "float"},
            "skill_horizon_days": {"optimize": True, "min": 30, "max": 90, "step": 30, "type": "int"},
            "skill_signal_weight": {"optimize": True, "min": 0.0, "max": 1.0, "step": 0.25, "type": "float"},
            "skill_confidence_weight": {"optimize": True, "min": 0.0, "max": 20.0, "step": 5.0, "type": "float"},
            # Recency window for skill scoring (2026-07-15): a trader's RECENT pattern is more
            # relevant than activity from years ago, and it bounds the scan for a very
            # prolific trader. GA searches {6, 12} months.
            "skill_lookback_months": {"optimize": True, "min": 6, "max": 12, "step": 6, "type": "int"},
            # Scalper filter (2026-07-15): excludes a trader whose disclosed buy/sell
            # round-trips (FIFO-paired, same symbol) average below this many days — e.g.
            # the live-discovered case of a member of Congress with 12,958 disclosed trades,
            # functionally a day-trader rather than a conviction-position insider signal.
            # DELIBERATELY floored > 0 (never "disabled") — the senate prewarm skips
            # skill-symbol warming for any trader who fails the GRID'S OWN MINIMUM here: a
            # 0-floor would make that prewarm optimization unsound, since a trial with the
            # filter off would need symbols prewarm never fetched -> FMPHistoryCacheMiss
            # mid-run. The floor is SENATE_SCALPER_BOUNDS in the shared prewarm module — ONE
            # source, so the grid bound and the prewarm skip cannot desync.
            "min_trader_avg_hold_days": {"optimize": True,
                                         "min": SENATE_SCALPER_BOUNDS["hold_floor_days"],
                                         "max": 15.0, "step": 2.0, "type": "float"},
        },
        # min_trader_hold_roundtrips is intentionally FIXED (not GA-optimized): letting it vary
        # too would require reconciling two grid bounds for the prewarm-skip safety check
        # instead of one. 3 round-trips is enough to distinguish "genuine scalper" from "a
        # trader who happened to flip one position quickly." Same single source as the floor.
        "fixed_settings": {"sizing_mode": "risk_atr",
                           "min_trader_hold_roundtrips":
                               SENATE_SCALPER_BOUNDS["hold_min_roundtrips"]},
        # Stock grids only (goal2027, 2026-11-07): an option job keeps its pre-existing space.
        "stock_only_params": ("expected_profit_mode", "model_target_method", "max_expected_profit_percent"),
    },
    # FactorRanker is a BYPASS expert: it ignores enter/exit rulesets and the classic RM, and
    # rebalances a portfolio by factor score. So its optimization searches ONLY the factor-model
    # params (one strategy, no S1/S2/S3 variants, no RM block). Marked bypass=True for the grid.
    "FactorRanker": {
        "expert_params": {
            "factor_weight_momentum": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            "factor_weight_value": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            "factor_weight_quality": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            "factor_weight_pead": {"optimize": True, "min": 0.0, "max": 2.0, "step": 0.25, "type": "float"},
            "top_n": {"optimize": True, "min": 10, "max": 40, "step": 5, "type": "int"},
            # UNIFIED WITH THE PLATFORM-WIDE PER-INSTRUMENT CAP (2026-09-29): FactorRanker's own
            # max_weight_per_name (fraction 0-1) is retired in favour of every other expert's
            # max_virtual_equity_per_instrument_percent (percent), which the account-level
            # position-size check now also enforces for FactorRanker (previously a no-op for it —
            # see AccountInterface._validate_position_size_limits). Same range as the old gene
            # (0.05-0.20), expressed as a percent (5.0-20.0) with the platform's usual 5-point step.
            "max_virtual_equity_per_instrument_percent": {
                "optimize": True, "min": 5.0, "max": 20.0, "step": 5.0, "type": "float"},
            # CATEGORICAL (2026-09-28): how the top_n picks share the book. The choices are the
            # expert's own declared values, in its order (FactorRanker.get_settings_definitions()
            # ["weighting"]["valid_values"]; a test pins the two lists equal). "rank" is linear in
            # rank (of N picks the best gets N parts ... the last 1), "score" is proportional to
            # the composite score, "equal" is 1/N; every mode stays capped by
            # max_virtual_equity_per_instrument_percent. Lands on the expert setting of the same
            # name (model:weighting -> expert_overrides -> the trial's expert settings -> the
            # deploy's expert_params), which is why it is no longer pinned in fixed_settings below:
            # one source.
            "weighting": {"optimize": True, "type": "choice",
                          "choices": ["equal", "score", "rank"]},
        },
        "fixed_settings": {"universe_source": "static"},
        "bypass": True,
    },
    # PremiumSeller's grid entry was REMOVED 2026-08-31 (operator decision; option-model plan
    # Task 12): the expert is deleted, so `ba2-test optimize --expert PremiumSeller` now refuses
    # loudly via the "not configured" exit below. Its promoted rails/lifecycle logic serve every
    # option position through ba2_common.option_book / option_lifecycle and the option RM.
}


# Classic-RM sizing/stop params the RM reads off the expert. The optimizer now searches RM
# through the model:* namespace (keyed by the REAL ba2 setting names), merged into each
# expert's expert_params — there is no separate rm:* namespace. (max_concurrent_positions is
# omitted: the engine has no enforcement hook for it.)
#
# Widened for the "aggressive" pass (2026-07-01): the -tpsl grid's real safeguard stop cut
# both drawdown AND return vs the old (effectively-unprotected) baseline. risk_per_trade_pct
# max raised 5%->10% (bigger dollar risk per trade), atr_multiplier floor raised 1.5->3.0
# (a tight ATR multiple was the likely whipsaw driver — 50-71% of exits were stop_loss) with
# its ceiling extended 4.0->6.0, and min_stop_loss_pct ceiling raised 10%->15% so the floor
# itself can sit wider when ATR is disabled. use_atr_stop lets the GA drop the ATR leg of the
# stop entirely and rely purely on risk_per_trade_pct% (still floored at min_stop_loss_pct%),
# for symbols/regimes where ATR-implied stops are tighter than the risk% budget would allow.
# Regime overlay genes (ba2_common.core.regime_overlay). Every scale applies ONLY on bars the
# benchmark is classified STRESSED and is 1.0 -- an exact no-op -- otherwise, so adding these to
# the space cannot change what a pre-existing genome scores.
#
# TWO-SIDED 0.5-2.0 ON PURPOSE. A de-risk-only range (<=1.0) would presuppose that stress means
# "take less"; two-sided lets the GA express the opposite and so TESTS the hypothesis instead of
# encoding it. 1.0 sits inside every range, which is also the leak check: enabled=1 with all three
# at 1.0 must score identically to enabled=0.
#
# regime_tp_scale is the best-motivated of the three: the stop is already ATR-scaled per symbol
# while the take-profit is a fixed percent, so reward:risk drifts with each symbol's volatility
# and the GA can otherwise only pick one compromise TP%. See
# docs/plans/2026-08-04-regime-overlay-and-car-drawdown-design.md.
_REGIME_OPT = {
    # PINNED OFF, not searched -- see _INERT_RM_TOGGLES. Leaving it in the space would let a
    # decoded gene overwrite the pin, which is the whole thing being prevented. The three
    # scales below stay in the space: with the overlay off they are inert and drift exactly as
    # they did in every run on record, so the search space keeps its historical shape.
    "regime_overlay_enabled": {"optimize": False, "min": 0, "max": 1, "step": 1, "type": "int"},
    "regime_risk_scale": {"optimize": True, "min": 0.5, "max": 2.0, "step": 0.25, "type": "float"},
    "regime_stop_scale": {"optimize": True, "min": 0.5, "max": 2.0, "step": 0.25, "type": "float"},
    "regime_tp_scale": {"optimize": True, "min": 0.5, "max": 2.0, "step": 0.25, "type": "float"},
    # Down-trend trigger (SPY below its 200-day average): OFF under every policy but
    # atr-regime-searched. It is OFF by its interface default (False) and, being a new setting no
    # stored genome carries, needs no INERT pin (a pin would also need a BACKTEST_FORCED_SETTINGS
    # row for the deploy export). The toggle is a non-gene here; it and its three scale genes are
    # searched ONLY in _RM_OPT_ATR_REGIME_SEARCHED, so the pinned/atr-searched genome shape (gene
    # count and order) is unchanged for every existing run.
    "downtrend_overlay_enabled": {"optimize": False, "min": 0, "max": 1, "step": 1, "type": "int"},
}

#: The down-trend scale genes, same range as the regime_* ones (0.5-2.0 step 0.25).
_DOWNTREND_OPT = {
    "downtrend_risk_scale": {"optimize": True, "min": 0.5, "max": 2.0, "step": 0.25, "type": "float"},
    "downtrend_stop_scale": {"optimize": True, "min": 0.5, "max": 2.0, "step": 0.25, "type": "float"},
    "downtrend_tp_scale": {"optimize": True, "min": 0.5, "max": 2.0, "step": 0.25, "type": "float"},
}

_RM_OPT = {
    "risk_per_trade_pct": {"optimize": True, "min": 0.5, "max": 10.0, "step": 0.5, "type": "float"},
    # SIZING budget for risk_atr, decoupled from risk_per_trade_pct (which sets the STOP DISTANCE
    # in both modes). Range 0.25-3.0 because that is where the sizing decision is REAL: measured
    # against realized daily ATR (median 2.29% of price, n=278), the per-instrument cap binds --
    # making risk_atr identical to notional -- for 71% of the grid at 3.0, 91% at 5.0 and 99% at
    # 10.0. Searching above ~3 spends the GA's budget in a region where the sizing mode provably
    # does nothing (28 of 56 goal2020 pairs came back byte-identical).
    "atr_risk_budget_pct": {"optimize": True, "min": 0.25, "max": 3.0, "step": 0.25, "type": "float"},
    "atr_multiplier": {"optimize": True, "min": 3.0, "max": 6.0, "step": 0.5, "type": "float"},
    "atr_period": {"optimize": True, "min": 7, "max": 28, "step": 7, "type": "int"},
    "min_stop_loss_pct": {"optimize": True, "min": 3.0, "max": 15.0, "step": 1.0, "type": "float"},
    # PINNED OFF, not searched -- see _INERT_RM_TOGGLES.
    "use_atr_stop": {"optimize": False, "min": 0, "max": 1, "step": 1, "type": "int"},
    "max_virtual_equity_per_instrument_percent": {"optimize": True, "min": 5.0, "max": 30.0, "step": 5.0, "type": "float"},
    **_REGIME_OPT,
}

#: The ATR-searched policy's variant of _RM_OPT (docs/strategy_research/atr_grid/
#: atr_grid_2027_design.md §3.2/§9, D4). ONLY used when --rm-toggle-policy atr-searched (via
#: _rm_opt_for's atr_searched=True) -- the pinned policy's _RM_OPT is untouched.
#:
#: use_atr_stop: optimize True, searched 0/1 -- it is a real gene here, not dropped, because its
#: declared default is True (see _INERT_RM_TOGGLES).
#: atr_multiplier: floor widened 3.0->1.5. The 3.0 floor was raised 2026-07-01 from whipsaw
#: evidence gathered while use_atr_stop was silently dead (the "1"-string defect, fixed later by
#: coerce_bool), so it has no basis under a run where the toggle genuinely acts.
#: The three regime_*_scale genes are DROPPED (D3): the overlay stays pinned off under this
#: policy too, so they would be pure dead weight -- unlike the pinned policy, which keeps them
#: in the space to preserve the historical genome shape.
_RM_OPT_ATR_SEARCHED = {
    "risk_per_trade_pct": _RM_OPT["risk_per_trade_pct"],
    "atr_risk_budget_pct": _RM_OPT["atr_risk_budget_pct"],
    "atr_multiplier": {"optimize": True, "min": 1.5, "max": 6.0, "step": 0.5, "type": "float"},
    "atr_period": _RM_OPT["atr_period"],
    "min_stop_loss_pct": _RM_OPT["min_stop_loss_pct"],
    "use_atr_stop": {"optimize": True, "min": 0, "max": 1, "step": 1, "type": "int"},
    "max_virtual_equity_per_instrument_percent":
        _RM_OPT["max_virtual_equity_per_instrument_percent"],
    # PINNED OFF, not searched -- D3: the overlay is a separate experiment. Kept as a (non-gene)
    # entry for documentation; optimize=False means _collect_expert never emits it.
    "regime_overlay_enabled": _REGIME_OPT["regime_overlay_enabled"],
}

#: The ``atr-regime-searched`` policy's RM block (goal2027, user decision 2026-11-03): the
#: ATR-searched block PLUS the SPY-stress regime overlay. ``regime_overlay_enabled`` is a real
#: 0/1 gene here (the policy unpins it, persisted as rm_toggles_unpinned) and the three
#: regime_*_scale genes come back, same ranges as _REGIME_OPT. While SPY is not stressed, or with
#: the gene at 0, the scales are inert and the trial scores exactly as under atr-searched.
_RM_OPT_ATR_REGIME_SEARCHED = {
    **_RM_OPT_ATR_SEARCHED,
    "regime_overlay_enabled": {"optimize": True, "min": 0, "max": 1, "step": 1, "type": "int"},
    "regime_risk_scale": _REGIME_OPT["regime_risk_scale"],
    "regime_stop_scale": _REGIME_OPT["regime_stop_scale"],
    "regime_tp_scale": _REGIME_OPT["regime_tp_scale"],
    # Down-trend trigger: a real 0/1 gene here (the policy unpins it) plus its three scales.
    "downtrend_overlay_enabled": {"optimize": True, "min": 0, "max": 1, "step": 1, "type": "int"},
    **_DOWNTREND_OPT,
}

#: Option jobs need a higher per-instrument ceiling than equity ones, and the setting is shared.
#:
#: A cash-secured put at spot $100 reserves strike*100 = $10,000, exactly 50% of the grid's $20k
#: account. The sizing budget is `equity * min(option_sizing%, max_virtual_equity_per_instrument
#: _percent%)`, so BOTH ranges must reach 50% — raising either alone changes nothing (see
#: _OPTION_SIZING_BANDS' full-notional row). At the old 30% ceiling the full-notional structures
#: topped out at spot $60 and could not open on most of a large-cap universe.
#:
#: SCOPED, not global: the classic equity risk manager reads the same setting, so editing
#: `_RM_OPT` in place would move every equity grid and make new results incomparable to old.
_OPTION_RM_OVERRIDE = {
    "max_virtual_equity_per_instrument_percent": {
        "optimize": True, "min": 5.0, "max": 50.0, "step": 5.0, "type": "float"},
}


#: Genes that are DEAD for an ``O_STYLE`` job: proven 2026-11-04 by re-running an O_STYLE genome with
#: every one of them changed -- identical trades and P&L. The style's exits are the members' own
#: rules (no stop/target comes from the classic RM's ATR block), its sizing is each member's
#: ``option_sizing`` bounded by the style's per-instrument cap, and the backtest clock has no
#: weekend bars. They are removed from the SEARCH (keys of the merged ``expert_params``, before
#: namespacing); an absent gene decodes to the expert's own declared default, exactly the value a
#: genome that never touched it carried, so the deployed settings are today's defaults.
#: ``k_target`` and ``atr_period`` are NOT here: they are live (DS target -> exp_profit gate).
_STYLE_DEAD_GENES = frozenset({
    "k_stop", "risk_per_trade_pct", "atr_risk_budget_pct", "atr_multiplier", "min_stop_loss_pct",
    "regime_risk_scale", "regime_stop_scale", "regime_tp_scale",
    "schedule:saturday", "schedule:sunday",
})


def _style_dead_gene_keys() -> frozenset:
    """``_STYLE_DEAD_GENES`` as the namespaced gene keys a stage-1 genome carries."""
    return frozenset(g if g.startswith("schedule:") else f"model:{g}" for g in _STYLE_DEAD_GENES)


def _with_estimates_methods(expert_params: dict, estimates_source: "str | None") -> dict:
    """An alphavantage run can also draw ``model_target_method='consensus'`` (point-in-time quarterly consensus);
    an fmp run cannot (FMP has no estimate history: the provider refuses a historical read). A new dict."""
    gene = expert_params.get("model_target_method")
    if estimates_source != "alphavantage" or not gene or "consensus" in gene.get("choices", ()):
        return expert_params
    return {**expert_params, "model_target_method": {**gene, "choices": [*gene["choices"], "consensus"]}}


def _pin_style_dead_genes(kind: "str | None", expert_params: dict, spec: "dict | None" = None) -> dict:
    """``expert_params`` for a gene space: unchanged for every key but ``O_STYLE``; for it, the
    ``_STYLE_DEAD_GENES`` removed (a new dict -- the caller's spec table is shared). On every option
    kind (the ``_option_fixed_settings_for`` rule) the spec's ``stock_only_params`` are removed too:
    genes added for the stock grids that must not widen an option grid's search space."""
    stock_only = set((spec or {}).get("stock_only_params") or ())
    if stock_only and not (kind in _OPTION_STRATEGY_KEYS and kind != "O_STK"):
        stock_only = set()
    if kind != _STYLE_KEY and not stock_only:
        return expert_params
    dead = (_STYLE_DEAD_GENES if kind == _STYLE_KEY else frozenset()) | stock_only
    return {k: v for k, v in expert_params.items() if k not in dead}


def _effective_sizing_mode(spec: dict, args) -> "str | None":
    """The sizing mode a run will ACTUALLY use, or None when it cannot be determined.

    ``--sizing-mode`` wins (that is what ``_sizing_overrides`` applies), else the spec's own
    ``fixed_settings``. None means "unknown" and callers must treat it as the permissive case --
    never guess ``notional`` from absence, because that would silently drop a live gene.
    """
    if _SEARCH_SIZING_MODE:
        return None     # searched: unknown per genome -- keep atr_risk_budget_pct in the space
    mode = getattr(args, "sizing_mode", None)
    if mode:
        return mode
    return ((spec or {}).get("fixed_settings") or {}).get("sizing_mode")


def _rm_opt_for(kind: str, sizing_mode: "str | None" = None, *, atr_searched: bool = False,
                regime_searched: bool = False) -> dict:
    """The classic-RM gene block for a strategy kind: ``_RM_OPT``, plus the option override.

    ``atr_searched`` (--rm-toggle-policy atr-searched) swaps the base block for
    ``_RM_OPT_ATR_SEARCHED`` -- use_atr_stop searched, wider atr_multiplier floor, the 3
    regime_*_scale genes dropped (D3/D4). False (default) is today's ``_RM_OPT``, unchanged.
    ``regime_searched`` (--rm-toggle-policy atr-regime-searched; requires ``atr_searched``) uses
    ``_RM_OPT_ATR_REGIME_SEARCHED`` instead: the same block with the regime overlay searched.

    EVERY option kind gets the 50% ceiling EXCEPT ``O_STK``, and that exclusion is the whole
    point of the function. ``O_STK`` is ``_build_strategy_stock`` -> ``_build_strategy_S2``, i.e.
    the plain-equity BASELINE the option strategies are measured against. Widening its
    per-instrument cap would make it incomparable both to ``S2`` (still 30) and to every prior
    ``O_STK`` run — destroying the control arm in the name of helping the treatment arms.

    ``O_CC`` and ``O_PP`` DO get it, even though they are equity-entry: a covered call must fund
    100 shares, which at spot $100 is $10,000 — 50% of the grid's $20k account, exactly the same
    constraint as a cash-secured put. Capping them at 30% would pin them to spot $60, which is
    the constraint the raise exists to relieve.

    Gating on ``_PURE_OPTION_STRATEGIES`` instead would be the natural-looking fix and is wrong
    for that reason.
    """
    if regime_searched and not atr_searched:
        raise ValueError("regime_searched requires atr_searched (policy atr-regime-searched)")
    base = (_RM_OPT_ATR_REGIME_SEARCHED if regime_searched
            else _RM_OPT_ATR_SEARCHED if atr_searched else _RM_OPT)
    block = ({**base, **_OPTION_RM_OVERRIDE}
             if kind in _OPTION_STRATEGY_KEYS and kind != "O_STK" else dict(base))
    # atr_risk_budget_pct IS THE SIZING BUDGET, and only ``_risk_atr_quantity`` reads it -- which
    # runs solely under ``sizing_mode == 'risk_atr'``. In a notional run it is therefore a DEAD
    # gene: two genomes differing only in it score identically, so the GA spends population slots,
    # crossover and mutation on a knob that cannot move the result, and the persisted best_params
    # advertise a budget that never applied.
    #
    # It was NOT dead before the wiring fix -- while the two genes drove each other's jobs this
    # one set the stop distance, which applies in BOTH modes -- so this gating only becomes
    # correct alongside that fix, and would have silently changed notional results before it.
    #
    # Under ``--search-sizing-mode`` the mode is NOT known here (``_effective_sizing_mode`` returns None),
    # so the gene stays in the space and is instead decoded away per genome:
    # ``strategy_param_space.neutralise_sizing_genes`` drops it from a notional genome (decode + memo key).
    #
    # Dropped ONLY when the mode is positively known to be notional. Unknown stays permissive:
    # inferring notional from absence would delete a live gene from a risk_atr run.
    if sizing_mode == "notional":
        block.pop("atr_risk_budget_pct", None)
    for pinned in _STRATEGY_FIXED_SETTINGS.get(kind, {}):
        block.pop(pinned, None)         # pinned by the strategy (see _STRATEGY_FIXED_SETTINGS): no gene
    # A style's own risk block (``_validate_style_risk``): its fixed rails are settings, never
    # genes (``_expert_run_settings`` writes them); its searched rails REPLACE the option
    # per-instrument band and add the rail genes. No block = the block above, unchanged.
    risk = _style_risk(kind)
    if risk:
        for fixed in risk.get("fixed", {}):
            block.pop(fixed, None)
        for key, band in risk.get("genes", {}).items():
            block[key] = {"optimize": True, "min": float(band["min"]),
                          "max": float(band["max"]), "step": float(band["step"]),
                          "type": "float"}
    return block


# Bypass experts (FactorRanker) size their own portfolio and skip the classic per-trade RM
# entirely, EXCEPT for one piece it still reuses: risk_per_trade_pct is the per-name
# max-loss-vs-equity budget, which FactorPortfolioManager.protective_stop_price turns into the
# RESTING stop price attached to each entry (before 2026-08-06 the same number instead drove a
# per-bar stop pass inside the engine; the gene's meaning is unchanged). Before 2026-07-19 this was left off bypass experts' gene space entirely,
# so it sat frozen at MarketExpertInterface's 1.0% default for every band/individual — measured
# as a major contributor to small-band FactorRanker underperformance (26.2% of small-band trades
# were quick same-day stop-outs vs 3.1% for large). Exposed as its own (narrower) gene set so the
# GA can actually tune it, instead of the full _RM_OPT block (whose other keys — ATR/min-stop/
# max-virtual-equity — have no bypass-path reader).
# Max 10.0 -> 5.0 (2026-09-29, operator): the stop caps one symbol's loss at risk_per_trade_pct %
# of the expert's equity. With 10-35 names each position is only ~3-10% of equity, so above ~5%
# the budget exceeds the position and the stop sits 90%+ below entry or is not placed at all
# (measured on dev: 38/39 FactorRanker positions). A name whose position cannot lose the budget
# carrying no stop is accepted by design.
_BYPASS_RM_OPT = {
    "risk_per_trade_pct": {"optimize": True, "min": 0.5, "max": 5.0, "step": 0.5, "type": "float"},
}

# Per-weekday entry-scan ON/OFF toggle genes (schedule:<day>): merged into expert_params
# pre-namespaced with `schedule:` so collect_param_space/decode_params route them to the schedule
# namespace (see _collect_schedule_days/decode_params in strategy_param_space.py). Replaces a
# single fixed --run-schedule-day pin with a per-individual, per-day search — the GA discovers
# which day(s) work best (e.g. a fast-decaying signal might want monday+thursday) instead of a
# hand-picked cadence. decode_params enforces at least one day stays ON. Applies to every
# non-bypass strategy (S1-S7); bypass experts (FactorRanker) don't use the classic per-day
# entry-scan gate at all, so they never get this merged in (see _cmd_optimize/_cmd_optimize_batch).
_SCHEDULE_DAY_OPT = {
    day: {"optimize": True}
    for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
}

#: D8 (atr_grid_2027_design.md §3.2/§9): the ATR-searched policy searches weekday entry-scan
#: cadence only -- the 2 weekend genes are noise on a daily clock (reference-ga-schedule-genes,
#: every backtest bar is a weekday). Dropping them from the merged expert_params (not just from
#: the search) means decode_params never sees a schedule:saturday/schedule:sunday key, so both
#: default to False via its existing ``schedule_by_day.get(day, False)`` repair -- no change
#: needed there. Since 2026-11-04 EVERY policy uses it: a re-run of a stage-2 genome with the
#: weekend genes flipped was identical (425 trades, +424.55%), so under ``pinned`` they were
#: 2 dead genes per job. _SCHEDULE_DAY_OPT (all 7) stays as the full day list.
_WEEKDAY_SCHEDULE_DAY_OPT = {
    day: spec for day, spec in _SCHEDULE_DAY_OPT.items() if day not in ("saturday", "sunday")
}


def _daily_entry(spec) -> bool:
    """True for an expert spec whose entry scan runs every weekday by construction
    (``"daily_entry": True``): no ``schedule:<day>`` genes, and a static all-weekdays schedule."""
    return bool(spec and spec.get("daily_entry"))


def _weekday_schedule_genes(spec) -> dict:
    """The ``schedule:<day>`` weekday genes for a ruleset expert; none for a daily-entry expert."""
    if _daily_entry(spec):
        return {}
    return {f"schedule:{k}": v for k, v in _WEEKDAY_SCHEDULE_DAY_OPT.items()}


def _entry_run_schedule(spec, run_sched):
    """``run_sched`` with every weekday ON for a daily-entry expert (its genome carries no day
    genes, so this static schedule IS the schedule). Requires the weekly schedule shape (a fixed
    decision time): ``--run-schedule daily`` has no schedule to widen and is refused."""
    if not _daily_entry(spec):
        return run_sched
    if run_sched is None:
        sys.exit("ba2-test: a daily-entry expert (PullbackReversion) needs --run-schedule weekly "
                 "(it pins the decision time; the entry days are forced to every weekday)")
    days = {d: d in _WEEKDAY_SCHEDULE_DAY_OPT for d in run_sched["days"]}
    return {**run_sched, "days": days}

# Screener-settings genes (only added to the search when --screener is passed). The STATIC cap
# range is kept small — its loosest bound sizes the metric store's shortlist superset — while the
# dynamic ranges (RVOL / price-drop / max_stocks) may be wide. These are merged into expert_params
# pre-namespaced with `screener:` so collect_param_space / decode_params route them to the screener
# namespace (see _collect_screener / decode_params in strategy_param_space.py).
# CANONICAL definition: ba2_providers.screener.universe_superset (the drivers cannot import this
# module, and the static-universe derivation reads the SAME ranges). Aliased, not copied.
_SCREENER_OPT = _us.SCREENER_OPT

# Per-cap-band jobs (small/mid/large): run the SAME screener gene set on a DISJOINT cap universe per
# band, so 5min stays feasible (each band's screened union is far smaller than the whole store) and
# small/mid/large get their own optimized settings. Only the market-cap gene RANGE + a fixed
# market_cap_max change per band; every other gene (RVOL / price-drop / max_stocks / weinstein) is
# unchanged. Selected via --screener-cap-band. Bands (current-cap $): small $50M-$2B, mid $2B-$10B,
# large >=$10B. The cap-min gene optimizes the floor WITHIN the band; market_cap_max pins the ceiling.
_SCREENER_CAP_BANDS = _us.SCREENER_CAP_BANDS

#: ``--screen-preset`` (goal2027 item 2.8): a FIXED screen -- every selection key pinned in the job's
#: ``screener_opt.base_settings``, NO screener genes -- instead of the searched cap bands. ``xl`` is the exploration
#: ``new_idea_baseline`` screen (liquid large caps, 50 names), the design doc's ```xl-screen block (a test pins the
#: two equal). UNPREFIXED metric-store names, the vocabulary of ``base_settings``; the deploy export carries them and
#: ``live_settings_from_universe`` maps them to the live ``screener_<key>`` settings.
#: ``dollar_volume_min`` is 0, NOT the exploration's 10e6: live has no dollar-volume stage and the live-simulation
#: gate REFUSES a positive value (``live_sim.check_settings``), so a floor here could never be deployed faithfully.
_SCREEN_PRESETS = {
    "xl": {"market_cap_min": 1e10, "market_cap_max": 0, "price_min": 10, "volume_min": 500000,
           "dollar_volume_min": 0, "float_min": 10000000, "relative_volume_min": 0, "price_drop_pct": 0,
           "price_drop_days": 5, "weinstein_stage2_only": False, "max_stocks": 50},
    # ``ndx30`` (small-account job 6, style wheel50k_ndx, owner 2026-11-12): the xl floors with a 30-name cut ranked by
    # market cap, so with --screener-universe-file tools/options_universe_nasdaq.txt each scan keeps the 30 largest of
    # those NASDAQ-listed names (point in time, through the metric store). No price cap (an unaffordable put is
    # refused by sizing). sort_metric is stated although market_cap is also the off value: the ranking IS the screen.
    "ndx30": {"market_cap_min": 1e10, "market_cap_max": 0, "price_min": 10, "volume_min": 500000,
              "dollar_volume_min": 0, "float_min": 10000000, "relative_volume_min": 0, "price_drop_pct": 0,
              "price_drop_days": 5, "weinstein_stage2_only": False, "max_stocks": 30, "sort_metric": "market_cap"},
    # ``cheap50`` (small-account job 7, style cheap10k, owner 2026-11-13): the xl floors with a share-price CEILING of
    # $50, so a $10k account can secure one put (strike x 100 <= $5,000). The ceiling is a screen key, evaluated at
    # every scan on the price knowable at the decision (the panel's "now" x its as-traded split factor ``fac``,
    # ``live_sim.select_from_columns``): a name enters and leaves as its price crosses $50, never a list of today's
    # cheap names. With --screener-universe-file tools/options_universe_stage2.txt each scan keeps the 50 largest by
    # market cap of the listed names that pass (the restriction and the price test act BEFORE the cut).
    "cheap50": {"market_cap_min": 1e10, "market_cap_max": 0, "price_min": 10, "price_max": 50, "volume_min": 500000,
                "dollar_volume_min": 0, "float_min": 10000000, "relative_volume_min": 0, "price_drop_pct": 0,
                "price_drop_days": 5, "weinstein_stage2_only": False, "max_stocks": 50, "sort_metric": "market_cap"},
}


def _screener_universe_restriction(args):
    """``--screener-universe-file``: the symbols (newline/comma separated; blank lines and ``#`` comments ignored; ``BRK.B``
    spelled ``BRK-B`` like the panel) the screen is restricted to BEFORE its max_stocks cut, or None.  Needs
    ``--screener``; an empty file refuses.  Parsed by ``ba2_providers.screener.symbol_universe``, the code live uses."""
    path = getattr(args, "screener_universe_file", None)
    if not path:
        if getattr(args, "screener_universe_allow_uncovered", False):
            sys.exit("optimize: --screener-universe-allow-uncovered needs --screener-universe-file")
        return None
    if not getattr(args, "screener", False):
        sys.exit("optimize: --screener-universe-file needs --screener")
    if not os.path.isfile(path):
        sys.exit(f"optimize: --screener-universe-file {path!r} is not a file (relative paths resolve against "
                 f"{os.getcwd()!r}; pass an absolute path)")
    from ba2_providers.screener.symbol_universe import read_universe_file     # the parser live uses too
    syms = read_universe_file(path)
    if not syms:
        sys.exit(f"optimize: --screener-universe-file {path!r} lists no symbols")
    return syms


def _screener_launch_inputs(args):
    """``(base_settings, scr_opt, cap_band)`` of the screener launch request. Without ``--screen-preset`` exactly
    what the launch always used (the base JSON, the searched gene set, the cap band). With it: the preset's fixed
    keys, NO genes, no cap band. Refuses (exit) the preset together with a searched cap band or a base JSON (they would
    state the same keys twice), without ``--screener``, and a preset the live simulation could not serve."""
    preset = getattr(args, "screen_preset", None)
    wheel = bool(getattr(args, "screener_wheel_genes", False))
    if wheel and not getattr(args, "screener", False):
        sys.exit("optimize: --screener-wheel-genes needs --screener")
    if not preset:
        # --screener-wheel-genes: the OPT-IN wheel profile on top of the canonical gene set (a NEW dict; without the
        # flag the canonical _SCREENER_OPT object itself, i.e. the search space every existing job has).
        return (json.load(open(args.screener_base_json)) if args.screener_base_json else {},
                _us.screener_opt_with_wheel_genes(_SCREENER_OPT) if wheel else _SCREENER_OPT,
                getattr(args, "screener_cap_band", None))
    if wheel:
        sys.exit(f"optimize: --screen-preset {preset} has no screener genes; --screener-wheel-genes cannot add any "
                 f"(put the wheel filters in a base JSON of a searched job, or drop the preset)")
    if preset not in _SCREEN_PRESETS:
        sys.exit(f"optimize: unknown --screen-preset {preset!r}; have {sorted(_SCREEN_PRESETS)}")
    if not getattr(args, "screener", False):
        sys.exit("optimize: --screen-preset needs --screener (it pins the screener's keys)")
    if getattr(args, "screener_cap_band", None):
        sys.exit(f"optimize: --screen-preset {preset} and --screener-cap-band {args.screener_cap_band} are mutually "
                 f"exclusive (a fixed screen has no cap-band gene range; choose one)")
    if getattr(args, "screener_base_json", None):
        sys.exit("optimize: --screen-preset and --screener-base-json are mutually exclusive (the preset states "
                 "every key itself)")
    from ba2_providers.screener import live_sim as _ls
    try:
        _ls.check_settings(dict(_SCREEN_PRESETS[preset]), _ls.POST_FIX)
    except _ls.SimulationRefusal as _e:
        sys.exit(f"optimize: --screen-preset {preset} cannot be simulated: {_e}")
    return dict(_SCREEN_PRESETS[preset]), {}, None


def _strategy_from_parts(name: str, buy_tree=None, exit_conditions=None, entry_actions=None):
    """Build a Strategy row on the UNIFIED RULE MODEL (migration 028) from the launcher's
    declarative legacy parts: the buy condition tree, single-action exit rows and the flat
    entry-bracket list convert via the shared ``trade_rules_from_legacy`` (one entry TradeRule
    per OR branch, base bullish+flat gates made explicit, bracket replicated per rule, exit
    rows lifted to one-action rules) — semantically identical to what the old seeder did
    implicitly, now explicit in the stored rules."""
    from app.models.strategy import Strategy
    from ba2_common.core.rule_models import trade_rules_from_legacy

    converted = trade_rules_from_legacy(
        buy_tree=buy_tree, entry_actions=entry_actions, exit_conditions=exit_conditions,
    )
    return Strategy(name=name, entry_rules=converted["entry_rules"],
                    exit_rules=converted["exit_rules"])


def _first_match_order(exit_conditions, order):
    """Reorder exit rules for the engine's FIRST-MATCH semantics (a matching rule stops
    evaluation unless continue_processing).

    The post-tp/sl-rework S2/S3/S5 lists put the always-matching floor stop (condition: just
    ``has_position``) FIRST — which silently shadowed every rule after it (take-profit, signal
    closes, trailing tiers, time exit could never fire). Correct first-match layout: signal/
    profit CLOSES first (they only match on their trigger), trailing tiers DEEPEST-first (the
    most aggressive applicable stop wins), break-even lock next, and the always-matching floor
    stop LAST as the pure fallback. ``order`` lists rule ids in the intended sequence; ids not
    listed keep their relative order after the listed ones (fail-loud on a listed id that
    doesn't exist, so a renamed rule can't silently fall out of order)."""
    by_id = {r.get("id"): r for r in exit_conditions if isinstance(r, dict)}
    missing = [rid for rid in order if rid not in by_id]
    if missing:
        raise ValueError(f"_first_match_order: unknown exit rule id(s) {missing}")
    ordered = [by_id[rid] for rid in order]
    ordered += [r for r in exit_conditions
                if isinstance(r, dict) and r.get("id") not in set(order)]
    return ordered


def _build_strategy_row(name: str):
    """A Strategy whose TP/SL + the 5 classic-RM params (the RM's sizing/stop conditions &
    actions) are marked optimizable with ranges — the numeric RM space the optimizer searches."""
    # Entry-gate tree: confidence + expected-profit thresholds, each value-optimizable AND
    # on/off-toggleable. The engine builds the enter ruleset from this (seed_ruleset_from_tree),
    # so these are the optimizer's "RM/entry conditions" — tuned thresholds + steps turned on/off.
    buy_entry_conditions = {
        "id": "root", "type": "AND", "conditions": [
            {"id": "gate_confidence", "field": "confidence", "op": ">", "value": 50,
             "optimize": True, "value_min": 40, "value_max": 80, "value_step": 5,
             "toggle_optimize": True},
            {"id": "gate_expected_profit", "field": "expected_profit", "op": ">", "value": 3,
             "optimize": True, "value_min": 0, "value_max": 15, "value_step": 1,
             "toggle_optimize": True},
            # Cooldown gates: only re-enter a symbol once N days have passed since the last
            # close (any / profitable / losing). Each is value-optimizable AND on/off-toggleable
            # so the optimizer can decide whether a cooldown helps and how long it should be.
            # 0 days never blocks; the optimizer can also turn the gate off entirely.
            {"id": "gate_days_since_close", "field": "days_since_last_close", "op": ">", "value": 0,
             "optimize": True, "value_min": 0, "value_max": 30, "value_step": 5,
             "toggle_optimize": True},
            {"id": "gate_days_since_profit", "field": "days_since_last_profitable_close", "op": ">",
             "value": 0, "optimize": True, "value_min": 0, "value_max": 30, "value_step": 5,
             "toggle_optimize": True},
            {"id": "gate_days_since_loss", "field": "days_since_last_losing_close", "op": ">",
             "value": 0, "optimize": True, "value_min": 0, "value_max": 60, "value_step": 10,
             "toggle_optimize": True},
        ],
    }
    # Exit (open_positions) ruleset: the dynamic-exit "movements", each a rule the backtest
    # evaluates via the real TradeActionEvaluator on the analysis cadence (identical to live).
    # Every rule is on/off-toggleable (toggle_optimize -> exit:<id>:enabled gene); numeric
    # condition thresholds (cond:<id>:value) and adjust-action %s (exit:<id>:action_value) are
    # value-optimized with steps. (The initial SL bracket stays via the sl gene; TAKE-PROFIT is a
    # toggleable profit_loss_percent CLOSE rule below — not a global initial-TP bracket, which never
    # fired in practice.)
    exit_conditions = [
        # Protective stop (condition form, matches live): while holding, set the SL at entry -X%
        # (adjust_stop_loss ref=order_open_price, negative offset). Value-optimized + toggleable.
        # Replaces the global SL bracket so exits are 100% condition-driven like the live engine.
        # ALWAYS ON (no toggle_optimize): this is S2's only condition-based floor protection before
        # exit_belock's break-even lock kicks in at +profit. Same class of vulnerability found in
        # S3 (the GA could disable its only floor stop to game the fitness) — tightness
        # (action_value_*) stays optimizable, only the on/off toggle is removed.
        {"id": "exit_stoploss", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": -6.0, "action_value_optimize": True,
         "action_value_min": -20.0, "action_value_max": -3.0, "action_value_step": 2.0,
         "conditions": {"type": "AND", "conditions": [{"id": "sl_hold", "field": "has_position"}]}},
        # Take-profit (condition form): close once up +X%. Value-optimized + on/off-toggleable so the
        # GA tunes or disables it — replaces the dead global initial-TP bracket.
        {"id": "exit_takeprofit", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xtp", "field": "profit_loss_percent", "op": ">", "value": 20,
              "optimize": True, "value_min": 8, "value_max": 60, "value_step": 4}]}},
        # Close the position when the expert turns bearish (sell signal).
        {"id": "exit_bearish", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xb", "field": "bearish"}]}},
        # Close when the expert's current rating goes negative (downgrade exit).
        {"id": "exit_downgrade", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xd", "field": "current_rating_negative"}]}},
        # Profit-lock: once +X% in profit, move the stop to entry +lock% (break-even / lock-in).
        {"id": "exit_belock", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 0.0, "action_value_optimize": True,
         "action_value_min": -2.0, "action_value_max": 8.0, "action_value_step": 2.0,
         "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xlk", "field": "profit_loss_percent", "op": ">", "value": 5,
              "optimize": True, "value_min": 3, "value_max": 20, "value_step": 2}]}},
        # Time exit: close after N days held (caps dead-money holds).
        {"id": "exit_time", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xt", "field": "days_opened", "op": ">", "value": 60,
              "optimize": True, "value_min": 20, "value_max": 120, "value_step": 20}]}},
    ]
    # No entry bracket — exits are 100% condition-driven, matching the live engine. SL is
    # placed by the max-risk SAFEGUARD on entry (shared classic RM, so backtest == live).
    # FIRST-MATCH order: closes first, lock next, always-matching floor stop LAST (it used to
    # sit first and shadowed every other exit rule — see _first_match_order).
    exit_conditions = _first_match_order(exit_conditions, [
        "exit_bearish", "exit_downgrade", "exit_takeprofit", "exit_time",
        "exit_belock", "exit_stoploss"])
    return _strategy_from_parts(name, buy_tree=buy_entry_conditions,
                                exit_conditions=exit_conditions)


# S2 is the canonical "bracket + light exits" strategy above; alias it for the strategy grid.
_build_strategy_S2 = _build_strategy_row


def _build_strategy_S3(name: str):
    """S3 — momentum / trailing. Light entry gate (confidence + expected-profit, optimized) and a
    STAGED TRAILING STOP exit (3 profit-tiers that ratchet the stop up, all optimized) + a time
    exit. NO fixed TP (a very wide, non-optimized cap) so winners run under the trail. Every value
    is optimizable and every rule is on/off-toggleable — no statics."""
    from app.models.strategy import Strategy
    buy_entry_conditions = {
        "id": "root", "type": "AND", "conditions": [
            {"id": "gate_confidence", "field": "confidence", "op": ">", "value": 55,
             "optimize": True, "value_min": 40, "value_max": 80, "value_step": 5, "toggle_optimize": True},
            {"id": "gate_expected_profit", "field": "expected_profit", "op": ">", "value": 5,
             "optimize": True, "value_min": 0, "value_max": 15, "value_step": 1, "toggle_optimize": True},
        ],
    }
    # Staged trailing stop: as profit crosses each tier, raise the stop to entry +lock%. Tiers and
    # locks are optimized; rules toggle on/off. The time exit caps dead-money holds.
    exit_conditions = [
        # Initial protective stop (condition form, matches live): set SL at entry -X% while holding.
        # The trailing tiers below only ratchet it UP in profit, so this is the floor before them.
        # ALWAYS ON (no toggle_optimize): this is S3's only condition-based floor protection before
        # the trailing tiers below have a chance to ratchet the stop up in profit. Letting the GA
        # disable it let it "win" by simply not protecting the downside (near-zero trade counts on
        # large-cap, -55% max drawdown on small-cap) — the tightness (action_value_*) stays optimizable,
        # only the on/off toggle is removed.
        {"id": "exit_stoploss", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": -8.0, "action_value_optimize": True,
         "action_value_min": -20.0, "action_value_max": -3.0, "action_value_step": 2.0,
         "conditions": {"type": "AND", "conditions": [{"id": "sl_hold", "field": "has_position"}]}},
        {"id": "trail_t1", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 1.0, "action_value_optimize": True,
         "action_value_min": -2.0, "action_value_max": 6.0, "action_value_step": 1.0, "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "t1", "field": "profit_loss_percent", "op": ">", "value": 6,
              "optimize": True, "value_min": 3, "value_max": 12, "value_step": 1}]}},
        {"id": "trail_t2", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 5.0, "action_value_optimize": True,
         "action_value_min": 2.0, "action_value_max": 12.0, "action_value_step": 2.0, "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "t2", "field": "profit_loss_percent", "op": ">", "value": 12,
              "optimize": True, "value_min": 8, "value_max": 20, "value_step": 2}]}},
        {"id": "trail_t3", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 12.0, "action_value_optimize": True,
         "action_value_min": 6.0, "action_value_max": 20.0, "action_value_step": 2.0, "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "t3", "field": "profit_loss_percent", "op": ">", "value": 20,
              "optimize": True, "value_min": 14, "value_max": 30, "value_step": 2}]}},
        {"id": "exit_time", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xt", "field": "days_opened", "op": ">", "value": 90,
              "optimize": True, "value_min": 30, "value_max": 150, "value_step": 30}]}},
    ]
    # No entry bracket — exits are 100% condition-driven (matches live); the protective stop
    # is the exit_stoploss rule and the trailing tiers ratchet it up. FIRST-MATCH order: time
    # close first, tiers DEEPEST-first (t1 first used to win at ANY profit level, so t2/t3
    # never applied), floor stop LAST (it used to sit first and shadowed everything).
    exit_conditions = _first_match_order(exit_conditions, [
        "exit_time", "trail_t3", "trail_t2", "trail_t1", "exit_stoploss"])
    return _strategy_from_parts(name, buy_tree=buy_entry_conditions,
                                exit_conditions=exit_conditions)


def _build_strategy_S5(name: str, *, time_exit: bool = False):
    """S5 — S2/S3 HYBRID: signal exits + trailing ladder. Data-driven design from the -goal grids:
    the best S2 config (186% archived S2-large winner) entered on nearly every signal (all gates
    off) and managed purely by exits — but capped every winner at a FIXED +32% TP while its trades
    included names that ran far higher. S5 keeps S2's proven core (bearish/downgrade signal exits,
    breakeven lock, no cooldown gates) but replaces the fixed TP with S3's staged trailing tiers,
    plus a very WIDE optimizable profit cap (40-80%) as the only hard ceiling — testing whether
    tail-capture beats the fixed target. Entry gate stays light like S3 (confidence +
    expected_profit only, both toggleable)."""
    from app.models.strategy import Strategy
    buy_entry_conditions = {
        "id": "root", "type": "AND", "conditions": [
            {"id": "gate_confidence", "field": "confidence", "op": ">", "value": 50,
             "optimize": True, "value_min": 40, "value_max": 80, "value_step": 5,
             "toggle_optimize": True},
            {"id": "gate_expected_profit", "field": "expected_profit", "op": ">", "value": 3,
             "optimize": True, "value_min": 0, "value_max": 15, "value_step": 1,
             "toggle_optimize": True},
        ],
    }
    exit_conditions = [
        # Floor stop (always on, tightness optimized) — same hygiene as S2/S3.
        {"id": "exit_stoploss", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": -6.0, "action_value_optimize": True,
         "action_value_min": -20.0, "action_value_max": -3.0, "action_value_step": 2.0,
         "conditions": {"type": "AND", "conditions": [{"id": "sl_hold", "field": "has_position"}]}},
        # S2's signal-based exits: close when the expert turns bearish / rating goes negative.
        {"id": "exit_bearish", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xb", "field": "bearish"}]}},
        {"id": "exit_downgrade", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xd", "field": "current_rating_negative"}]}},
        # S2's breakeven lock: once +X% in profit, move the stop to entry +lock%.
        {"id": "exit_belock", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 0.0, "action_value_optimize": True,
         "action_value_min": -2.0, "action_value_max": 8.0, "action_value_step": 2.0,
         "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xlk", "field": "profit_loss_percent", "op": ">", "value": 5,
              "optimize": True, "value_min": 3, "value_max": 20, "value_step": 2}]}},
        # S3's staged trailing tiers replace the fixed TP: ratchet the stop up as profit grows.
        {"id": "trail_t1", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 4.0, "action_value_optimize": True,
         "action_value_min": 1.0, "action_value_max": 8.0, "action_value_step": 1.0, "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "t1", "field": "profit_loss_percent", "op": ">", "value": 10,
              "optimize": True, "value_min": 6, "value_max": 16, "value_step": 2}]}},
        {"id": "trail_t2", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 12.0, "action_value_optimize": True,
         "action_value_min": 6.0, "action_value_max": 18.0, "action_value_step": 2.0, "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "t2", "field": "profit_loss_percent", "op": ">", "value": 20,
              "optimize": True, "value_min": 14, "value_max": 28, "value_step": 2}]}},
        {"id": "trail_t3", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 24.0, "action_value_optimize": True,
         "action_value_min": 16.0, "action_value_max": 32.0, "action_value_step": 2.0, "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "t3", "field": "profit_loss_percent", "op": ">", "value": 32,
              "optimize": True, "value_min": 24, "value_max": 45, "value_step": 3}]}},
        # WIDE hard cap — the only fixed TP, far above the 186%-winner's +32% ceiling so the
        # trailing ladder (not the cap) normally decides the exit. Toggleable + optimized.
        {"id": "exit_cap", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xcap", "field": "profit_loss_percent", "op": ">", "value": 60,
              "optimize": True, "value_min": 40, "value_max": 80, "value_step": 5}]}},
    ]
    order = ["exit_bearish", "exit_downgrade", "exit_cap", "trail_t3", "trail_t2", "trail_t1",
             "exit_belock", "exit_stoploss"]
    if time_exit:
        # ``--search-exploration-ranges`` (goal2027 2.9), FMPEarningsDrift only: the exploration families
        # tested a 60/90/120-day timeout against the unlimited-hold control, and S5 had no time exit at all.
        # Toggleable (off = unlimited hold, the control); a close, so it goes with the closes, before the
        # always-matching floor stop. Same ids as S2/S3/S6 (cond:xt:value, exit:exit_time:enabled).
        exit_conditions.append(
            {"id": "exit_time", "action_type": "close", "toggle_optimize": True,
             "conditions": {"type": "AND", "conditions": [
                 {"id": "xt", "field": "days_opened", "op": ">", "value": 90,
                  "optimize": True, "value_min": 30, "value_max": 150, "value_step": 30}]}})
        order.insert(order.index("exit_cap") + 1, "exit_time")
    # FIRST-MATCH order: signal closes + wide cap first, trailing tiers DEEPEST-first,
    # break-even lock, always-matching floor stop LAST (see _first_match_order).
    exit_conditions = _first_match_order(exit_conditions, order)
    return _strategy_from_parts(name, buy_tree=buy_entry_conditions,
                                exit_conditions=exit_conditions)


def _build_strategy_S6(name: str):
    """S6 — HIGH-FREQUENCY QUICK-CYCLE. Data-driven: the -tpsl S2-large run hit 519 trades
    (173/yr), calmar 3.21 and only -5.5% dd — many small, fast, diversified positions beat few
    concentrated ones on every risk metric, and the goal fitness (consistency x dd_guard) rewards
    exactly that regime. S6 bets on fast rotation: TIGHT take-profit (6-16%), SHORT time exit
    (10-30 days), no cooldown gates, plus the signal exits for protection. Position sizing stays
    in the RM genes (the GA can shrink max_virtual_equity to fit more concurrent names)."""
    from app.models.strategy import Strategy
    buy_entry_conditions = {
        "id": "root", "type": "AND", "conditions": [
            {"id": "gate_confidence", "field": "confidence", "op": ">", "value": 50,
             "optimize": True, "value_min": 40, "value_max": 80, "value_step": 5,
             "toggle_optimize": True},
            {"id": "gate_expected_profit", "field": "expected_profit", "op": ">", "value": 3,
             "optimize": True, "value_min": 0, "value_max": 15, "value_step": 1,
             "toggle_optimize": True},
        ],
    }
    # TP/SL AT ENTRY (entry_actions, Phase 1.5) — the tight quick-cycle bracket is now set the
    # instant the order fills, closing the "unprotected until the first scheduled manage check"
    # gap the exit-condition form had. Both GA-toggleable; the RM max-risk safeguard stop remains
    # the always-on floor even if the entry SL is toggled off.
    entry_actions = [
        {"id": "entry_tp", "action_type": "adjust_take_profit", "reference_value": "order_open_price",
         "action_value": 10.0, "action_value_optimize": True,
         "action_value_min": 6.0, "action_value_max": 16.0, "action_value_step": 1.0,
         "toggle_optimize": True},
        {"id": "entry_sl", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": -5.0, "action_value_optimize": True,
         "action_value_min": -10.0, "action_value_max": -2.0, "action_value_step": 1.0,
         "toggle_optimize": True},
    ]
    exit_conditions = [
        # Signal exits for protection (same as S2/S5).
        {"id": "exit_bearish", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xb", "field": "bearish"}]}},
        {"id": "exit_downgrade", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xd", "field": "current_rating_negative"}]}},
        # SHORT time exit (always on, length optimized): a quick-cycle position that hasn't hit
        # TP within ~2-6 weeks is dead money — free the slot.
        {"id": "exit_time", "action_type": "close",
         "conditions": {"type": "AND", "conditions": [
             {"id": "xt", "field": "days_opened", "op": ">", "value": 20,
              "optimize": True, "value_min": 10, "value_max": 30, "value_step": 5}]}},
    ]
    return _strategy_from_parts(name, buy_tree=buy_entry_conditions,
                                exit_conditions=exit_conditions, entry_actions=entry_actions)


#: THE BASE of the S8/S9 family: the one line to change to put them on another strategy's rules.
_S8_S9_BASE_BUILDER = _build_strategy_S6


def _build_strategy_S8(name: str):
    """S8 -- S6's rules with the SPY-regime split (scope ``all``: separate DOWN-section signal thresholds AND entry
    toggle / bracket / size genes) and the RSI-recovery close + SPY-below-200 stop, as one named strategy.

    The split scope and the rsi/spy exit kinds are IMPLIED by the key (``_IMPLIED_RULE_SHAPE``) and attached by
    ``_build_strategy`` like every other equity key's gates; this builder only returns the BASE rules, via the single
    line ``_S8_S9_BASE_BUILDER`` so the base can be swapped later without touching anything else."""
    return _S8_S9_BASE_BUILDER(name)


def _build_strategy_S9(name: str):
    """S9 -- S8 with the split scope ``entry`` (separate DOWN-section signal thresholds, shared entry toggle / bracket /
    size genes). Same base line as S8 (``_S8_S9_BASE_BUILDER``); only the implied scope differs."""
    return _S8_S9_BASE_BUILDER(name)


def _build_strategy_S7(name: str):
    """S7 — FAITHFUL REPLICA of the archived pre-tp/sl-rework S2-large winner (backtest #91,
    opt 23: 186.53% return, 181.07% adjusted, 149 trades/49.78 per yr, calmar 3.66, dd -11.52%
    -- reproduced byte-identically against today's code, so the peak is real).

    The FIRST S7 (58% max across only 21 distinct genomes) failed because it was NOT a replica:
    it swapped the winner's schedule-evaluated exit-condition TP/SL for an immediate entry-time
    hard bracket (a -8% stop live from the fill cuts volatile large-cap winners the winner's
    schedule-checked stop tolerated), dropped the confidence/expected-profit gates entirely, and
    its narrow steps collapsed the GA into near-total duplication. This rebuild restores the
    winner's exact structure:
      - entry: the cooldown gate the winner used (days_since_last_profitable_close) PLUS the
        confidence/expected-profit gates as TOGGLEABLE (the winner ran them disabled — carrying
        them lets the GA rediscover that rather than forcing it), NO entry-time bracket.
      - exits, ordered for the engine's FIRST-MATCH semantics (a matching rule stops evaluation
        unless continue_processing — so an always-matching floor stop placed first would shadow
        every rule after it, which is exactly what the post-rework S2/S3/S5 lists did):
          1-2. signal closes (bearish / downgrade) — match only on signal, shadow nothing;
          3.   fixed take-profit CLOSE at +32% (the winner's ceiling), value searched 24..42;
          4.   break-even lock: at +16% profit move the stop to entry +4% (dynamic ratchet);
          5.   floor stop entry -8% LAST — the always-matching fallback protects only when no
               deeper rule applied.
      - no exit_time (the winner had it disabled).
    Ranges are wide enough to actually search (step-1 cooldown, step-2 TP/SL/lock => thousands
    of distinct genomes, not 21) — see run_screener_capband_matrix.py's budget override.
    """
    buy_entry_conditions = {
        "id": "root", "type": "AND", "conditions": [
            {"id": "gate_days_since_profit", "field": "days_since_last_profitable_close", "op": ">",
             "value": 5, "optimize": True, "value_min": 2, "value_max": 10, "value_step": 1,
             "toggle_optimize": True},
            # The winner ran with BOTH of these disabled; keep them toggleable so the GA can
            # verify that finding instead of us hard-coding it.
            {"id": "gate_confidence", "field": "confidence", "op": ">", "value": 50,
             "optimize": True, "value_min": 40, "value_max": 80, "value_step": 5,
             "toggle_optimize": True},
            {"id": "gate_expected_profit", "field": "expected_profit", "op": ">", "value": 3,
             "optimize": True, "value_min": 0, "value_max": 15, "value_step": 1,
             "toggle_optimize": True},
        ],
    }
    exit_conditions = [
        # Signal closes FIRST (first-match: they only match on their signal, shadow nothing).
        {"id": "exit_bearish", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xb", "field": "bearish"}]}},
        {"id": "exit_downgrade", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "xd", "field": "current_rating_negative"}]}},
        # The winner's fixed +32% take-profit as the schedule-evaluated CLOSE it actually was.
        {"id": "exit_takeprofit", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xtp", "field": "profit_loss_percent", "op": ">", "value": 32,
              "optimize": True, "value_min": 24, "value_max": 42, "value_step": 2}]}},
        # Break-even lock BEFORE the floor stop: at +16% the stop ratchets to entry +4%; while
        # it matches, first-match picks it over the floor (the tighter, correct stop).
        {"id": "exit_belock", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": 4.0, "action_value_optimize": True,
         "action_value_min": 0.0, "action_value_max": 8.0, "action_value_step": 1.0,
         "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "xlk", "field": "profit_loss_percent", "op": ">", "value": 16,
              "optimize": True, "value_min": 10, "value_max": 22, "value_step": 2}]}},
        # Floor stop LAST — always matches while holding, so anywhere earlier it would shadow
        # every rule after it. As the final fallback it protects exactly when nothing else did.
        # TOGGLEABLE (unlike S2/S3's always-on floors): the WINNER ran with NO floor rule at
        # all — its downside protection was the RM max-risk safeguard stop, which is ALWAYS
        # placed on entry regardless, so disabling this never leaves a position unprotected.
        {"id": "exit_stoploss", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": -8.0, "action_value_optimize": True,
         "action_value_min": -14.0, "action_value_max": -4.0, "action_value_step": 2.0,
         "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "sl_hold", "field": "has_position"}]}},
    ]
    return _strategy_from_parts(name, buy_tree=buy_entry_conditions,
                                exit_conditions=exit_conditions)


#: Strategies only the named expert can use (goal2027 item 2.8). ``SQM`` is the exploration "quality_momentum"
#: recipe, written for the DeterministicScorer score; another expert would run it on a signal it was not made for.
_EXPERT_ONLY_STRATEGIES = {"SQM": "DeterministicScorer", "MLH": "MLForecast", "MLF": "MLForecast",
                           "MLR": "MLForecast"}


def _refuse_ds_only_strategy(command: str, kind: str, expert: str) -> None:
    """Refuse an expert-restricted strategy (``_EXPERT_ONLY_STRATEGIES``) on any other expert."""
    owner = _EXPERT_ONLY_STRATEGIES.get(kind)
    if owner is not None and expert != owner:
        sys.exit(f"{command}: strategy {kind} is for {owner} only (got expert {expert!r})")


def _build_strategy_SQM(name: str):
    """SQM -- QUALITY-MOMENTUM, the exploration phase-1 winner's ruleset (goal2027 item 2.8). DeterministicScorer only.

    One entry, three fixed exits and nothing else: buy when bullish and flat with a one-day cooldown, a fixed
    stop and a fixed target at the fill, and a time exit. Exactly the exploration ``quality_momentum`` rules
    (tools/strategy_research/exploration/profiles.py: ``new_idea_baseline`` + ``time_exit``); the three numbers
    are genes whose DEFAULT is the recipe (stop -12%, target +20%, 30 days).

    Gene names follow the S1-S7 shape: ``entry:buy:a1:action_value`` (target) and ``entry:buy:a2:action_value`` (stop), the
    same roles and indices as S6, plus ``cond:xt:value`` (time exit days). No on/off toggle: the recipe is "buy with a stop, a target
    and a time exit", and a toggled-off bracket would be a different strategy. First match wins, and there is
    one exit rule, so nothing shadows it."""
    buy_entry_conditions = {
        "id": "root", "type": "AND", "conditions": [
            {"id": "gate_days_since_close", "field": "days_since_last_close", "op": ">", "value": 1},
        ],
    }
    # Order as in S6: a1 = take-profit, a2 = stop (a0 is the buy).
    entry_actions = [
        {"id": "entry_tp", "action_type": "adjust_take_profit", "reference_value": "order_open_price",
         "action_value": 20.0, "action_value_optimize": True,
         "action_value_min": 10.0, "action_value_max": 30.0, "action_value_step": 5.0},
        {"id": "entry_sl", "action_type": "adjust_stop_loss", "reference_value": "order_open_price",
         "action_value": -12.0, "action_value_optimize": True,
         "action_value_min": -14.0, "action_value_max": -6.0, "action_value_step": 2.0},
    ]
    exit_conditions = [
        {"id": "exit_time", "action_type": "close",
         "conditions": {"type": "AND", "conditions": [
             {"id": "xp", "field": "has_position"},
             {"id": "xt", "field": "days_opened", "op": ">", "value": 30,
              "optimize": True, "value_min": 20, "value_max": 120, "value_step": 10}]}},
    ]
    return _strategy_from_parts(name, buy_tree=buy_entry_conditions,
                                exit_conditions=exit_conditions, entry_actions=entry_actions)


def _build_strategy_MLH(name: str, forecast_tp: bool = False):
    """MLH -- ML-forecast HOLD (custom-ML fair test, 2026-10-27). Buy when the expert is bullish and flat; NO take-profit
    and no strategy stop (the RM max-risk safeguard stop is always placed on entry); close once the position is
    ``days_opened`` calendar days old (gene 0-6: 0 = the first daily check after the fill, about one session held;
    2 about 3 sessions; 4 about 5) or, toggleable, when the expert turns bearish on the held position.

    Why: under S1 the GA found a +2% take-profit (the platform's minimum TP) against a -10% stop on every trade, which
    pays on liquid mega-caps whatever stock the model picks (the cross-symbol shuffle earned as much out of sample).
    Here a trade's outcome is the return over the holding time, which is what the models forecast.

    ``forecast_tp`` (strategy MLF): plus a take-profit AT the forecast's own target (``expert_target_price``, offset 0,
    not a gene) -- the forecast's exit level, still floored by the platform's minimum TP distance."""
    buy = {"id": "root", "type": "AND", "conditions": [
        {"id": "mlh_bull", "field": "bullish"},
        {"id": "mlh_flat", "field": "has_no_position"},
    ]}
    exits = [
        {"id": "mlh_exit_time", "action_type": "close",
         "conditions": {"type": "AND", "conditions": [
             {"id": "mlh_hold", "field": "has_position"},
             {"id": "mlh_days", "field": "days_opened", "op": ">=", "value": 2,
              "optimize": True, "value_min": 0, "value_max": 6, "value_step": 1}]}},
        {"id": "mlh_exit_signal", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [{"id": "mlh_bear", "field": "bearish"}]}},
    ]
    entry_actions = None
    if forecast_tp:
        entry_actions = [{"id": "mlf_tp", "action_type": "adjust_take_profit", "reference_value": "expert_target_price",
                          "action_value": 0.0}]
    return _strategy_from_parts(name, buy_tree=buy, exit_conditions=exits, entry_actions=entry_actions)


def _build_strategy_MLF(name: str):
    """MLF -- MLH plus a take-profit at the forecast's own target (see _build_strategy_MLH)."""
    return _build_strategy_MLH(name, forecast_tp=True)


def _build_strategy_MLR(name: str):
    """MLR -- ML-forecast ROTATION (ML exploration v2, selection track). MLForecast only, with ``rank_top_n`` > 0
    (``--ml-rank-top-n``): the expert answers BUY only for the N most bullish symbols of the store at the decision
    date, and SELL for a held long that dropped out of them.

    Entry: bullish and flat. Exits: the bearish signal (= left the top N, or a flip) is ALWAYS on -- it is the
    rotation itself, not a gene; plus a time exit, ``days_opened >= rebalance`` calendar days (gene 5..20 step 5,
    toggleable), the rebalance cadence. No take-profit and no strategy stop (fixed brackets are banned in v2; the RM
    safeguard stop is placed on entry). Position count is bounded by N through the ranking, not by the strategy.

    Needs ``--ml-rank-top-n`` (the gene) and gets the job's symbols as the fixed ``rank_universe`` setting
    (``_apply_ml_rank_universe``): the ranked set is the traded set."""
    buy = {"id": "root", "type": "AND", "conditions": [
        {"id": "mlr_bull", "field": "bullish"},
        {"id": "mlr_flat", "field": "has_no_position"},
    ]}
    exits = [
        {"id": "mlr_exit_signal", "action_type": "close",
         "conditions": {"type": "AND", "conditions": [{"id": "mlr_bear", "field": "bearish"}]}},
        {"id": "mlr_exit_time", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "mlr_hold", "field": "has_position"},
             {"id": "mlr_days", "field": "days_opened", "op": ">=", "value": 10,
              "optimize": True, "value_min": 5, "value_max": 20, "value_step": 5}]}},
    ]
    return _strategy_from_parts(name, buy_tree=buy, exit_conditions=exits)


def ml_hold_days_range(horizon: int) -> tuple:
    """``(min, centre, max)`` of MLH's ``days_opened`` gene matched to a forecast horizon of ``horizon`` sessions
    (``--ml-hold-from-horizon``): d = round(H x 7/5) - 1 calendar days (H sessions are about 7H/5 calendar days; the
    position is closed at the first daily check at or after d days, i.e. about H sessions after the entry fill), and
    the gene is {d-1, d, d+1} clipped at 0. H x 7/5 never lands on .5, so Python's rounding is unambiguous."""
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError(f"horizon must be an int >= 1, got {horizon!r}")
    d = round(horizon * 7 / 5) - 1
    return max(0, d - 1), d, d + 1


def _ml_store_horizon(keys, command: str, flag: str) -> int:
    """The one horizon shared by every store of ``keys`` (aliases or keys); refuses a multi-horizon store, a mix, or an
    unreadable store."""
    from ba2_common.core.ml_forecast import store as _store
    from ba2_experts.MLForecast import resolve_model_key as _resolve
    horizons = {}
    try:
        for k in keys:
            hs = list(_store.read_meta(_resolve(k))["horizons"])
            if len(hs) != 1:
                sys.exit(f"{command}: {flag}: store {k!r} has horizons {hs}; it needs single-horizon stores")
            horizons[k] = int(hs[0])
    except (ValueError, _store.ForecastStoreError) as e:
        sys.exit(f"{command}: {flag}: cannot read a store's meta: {e}")
    if len(set(horizons.values())) != 1:
        sys.exit(f"{command}: {flag}: the --ml-model-keys stores do not share one horizon: {horizons}")
    return next(iter(horizons.values()))


def _ml_hold_from_horizon_range(enabled, raw_keys, expert: str, strategy: str, command: str):
    """``--ml-hold-from-horizon``: the ``(min, centre, max)`` of the MLH/MLF ``days_opened`` gene, or None when the flag
    is off. Refused for any other expert or strategy, without ``--ml-model-keys``, and for stores that do not share one
    single horizon."""
    if not enabled:
        return None
    if expert != "MLForecast" or strategy not in ("MLH", "MLF"):
        sys.exit(f"{command}: --ml-hold-from-horizon only applies to MLForecast with strategy MLH or MLF, "
                 f"not {expert!r} / {strategy!r}")
    if not raw_keys:
        sys.exit(f"{command}: --ml-hold-from-horizon needs --ml-model-keys (the horizon is the stores')")
    keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
    h = _ml_store_horizon(keys, command, "--ml-hold-from-horizon")
    lo, centre, hi = ml_hold_days_range(h)
    print(f"{command}: --ml-hold-from-horizon: horizon {h} -> MLH days_opened gene {lo}..{hi} (centre {centre})")
    return lo, centre, hi


def _apply_ml_hold_range(strat, hold_range):
    """Set the MLH ``days_opened`` gene (rule node ``mlh_days``) to ``hold_range`` = (min, centre, max), step 1.
    ``hold_range`` None returns ``strat`` untouched. Both spellings of each key (camel and snake) are written, as the
    rule model stores both."""
    if hold_range is None:
        return strat
    import copy
    lo, centre, hi = hold_range
    found = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            if node.get("id") == "mlh_days":
                node.update({"value": float(centre), "valueMin": float(lo), "value_min": float(lo),
                             "valueMax": float(hi), "value_max": float(hi), "valueStep": 1.0, "value_step": 1.0})
                found.append(node)
            for v in node.values():
                walk(v)

    strat.exit_rules = copy.deepcopy(strat.exit_rules)
    walk(strat.exit_rules)
    if len(found) != 1:
        raise ValueError(f"expected exactly one 'mlh_days' gene in the strategy, found {len(found)}")
    return strat


def _apply_ml_rank_top_n(spec: dict, raw, expert: str, strategy: str, command: str) -> dict:
    """``--ml-rank-top-n 3,5``: ADD MLForecast's ``rank_top_n`` gene as a choice of these N (distinct ints >= 1) to a copy
    of the spec. MLR only (the ranking mode is the rotation strategy's), and MLR REQUIRES it: without it MLR would be a
    rotation strategy with ranking off. Any other strategy without the flag gets ``spec`` untouched, so MLH / MLF / S1
    keep the gene space they always had."""
    is_mlr = expert == "MLForecast" and strategy == "MLR"
    if not raw:
        if is_mlr:
            sys.exit(f"{command}: strategy MLR needs --ml-rank-top-n N[,N] (without it the ranking is off and MLR is "
                     f"not a rotation)")
        return spec
    if not is_mlr:
        sys.exit(f"{command}: --ml-rank-top-n only applies to MLForecast with strategy MLR, not {expert!r} / {strategy!r}")
    try:
        ns = [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        sys.exit(f"{command}: --ml-rank-top-n needs comma-separated integers, got {raw!r}")
    if not ns or len(set(ns)) != len(ns) or min(ns) < 1:
        sys.exit(f"{command}: --ml-rank-top-n needs distinct integers >= 1, got {raw!r}")
    import copy
    out = copy.deepcopy(spec)
    out["expert_params"]["rank_top_n"] = {"optimize": True, "type": "choice", "choices": ns}
    print(f"{command}: --ml-rank-top-n: MLForecast rank_top_n gene choices = {ns}")
    return out


def _apply_ml_rank_universe(command: str, backtest_block: dict, strategy: str, model_keys=()) -> None:
    """MLR: record the run's own symbols as the expert's FIXED ``rank_universe`` setting (comma-separated, sorted, so it
    travels as an ordinary string setting and enters the run identity: the checkpoint fingerprint and the stored
    config). Call AFTER every step that can rewrite ``enabled_instruments``. The ranked set is exactly the traded set,
    never the store's directory contents. A per-trial candidate universe (``--screener``) would make it disagree with
    the traded set, so MLR refuses a screener. Other strategies: untouched.

    PREFLIGHT: for every ``model_keys`` choice (the ``model_key`` gene's aliases / keys) every universe symbol must have
    a file in that store, or the job is refused here, naming the missing symbols: the expert aborts a run on the first
    missing file, so without this a gene value on an incomplete store would only fail mid-GA, on whichever worker drew it."""
    if strategy != "MLR":
        return
    if backtest_block.get("screener_opt"):
        sys.exit(f"{command}: strategy MLR ranks the job's fixed symbol list; it cannot run with a screener")
    universe = sorted({str(x).strip().upper() for x in backtest_block["enabled_instruments"] if str(x).strip()})
    if not universe:
        sys.exit(f"{command}: strategy MLR needs a non-empty universe to rank")
    from ba2_common.core.ml_forecast import store as _store
    from ba2_experts.MLForecast import resolve_model_key as _resolve
    problems = []
    for name in model_keys:
        try:
            missing = _store.missing_symbol_files(_resolve(name), universe)
        except ValueError as e:
            sys.exit(f"{command}: strategy MLR: cannot check store {name!r} for the universe: {e}")
        if missing:
            problems.append(f"{name!r}: {len(missing)} of {len(universe)} symbols have no file ({', '.join(missing[:15])}"
                            f"{' ...' if len(missing) > 15 else ''})")
    if problems:
        sys.exit(f"{command}: strategy MLR ranks the whole universe, so every model_key store must hold every symbol; "
                 f"incomplete: " + "; ".join(problems))
    (expert,) = [e for e in backtest_block["experts"] if e["class"] == "MLForecast"]
    expert["settings"]["rank_universe"] = ",".join(universe)


def _build_strategy_minimal(name: str):
    """A placeholder Strategy for BYPASS experts (FactorRanker) that ignore enter/exit rulesets and
    rebalance by factor score. The optimization still needs a Strategy row; this one carries no
    conditions and no TP/SL genes — all search lives in the expert's factor model:* params."""
    from app.models.strategy import Strategy
    return Strategy(name=name, entry_rules=[], exit_rules=[])


# --- S1: the expert's LIVE ruleset (exported JSON), normalized to the launcher's canonical shape ---
def _s1_norm_leaf(leaf: dict) -> dict:
    """Importer leaf {field, comparison, value, optimize, optimize_enabled, value_min/max/step}
    -> canonical {field, op, value, optimize, value_min/max/step, toggle_optimize}."""
    out = {"id": leaf.get("id"), "field": leaf.get("field")}
    if leaf.get("value") is not None:
        out["op"] = leaf.get("comparison") or leaf.get("op") or ">"
        out["value"] = leaf.get("value")
    for k in ("optimize",):
        if leaf.get(k) is not None:
            out[k] = leaf[k]
    for k in ("value_min", "value_max", "value_step"):
        if leaf.get(k) is not None:
            out[k] = leaf[k]
    if leaf.get("optimize_enabled") is not None:
        out["toggle_optimize"] = leaf["optimize_enabled"]
    return out


def _s1_norm_tree(node: dict) -> dict:
    """Recursively normalize an importer condition tree (operator->type, comparison->op)."""
    if node is None:
        return None
    if node.get("conditions") is not None:  # group node
        return {
            "id": node.get("id", "grp"),
            "type": (node.get("operator") or node.get("type") or "AND"),
            "conditions": [_s1_norm_tree(c) for c in node["conditions"]],
        }
    return _s1_norm_leaf(node)  # leaf


def _s1_norm_exit_rule(rule: dict) -> dict:
    """Importer exit rule {action, action_value, reference_value, conditions{operator,...}} ->
    canonical {action_type, action_value(+optimize range for adjust rules), reference_value,
    conditions{type,...}, toggle_optimize}."""
    action = rule.get("action") or rule.get("action_type")
    out: dict = {
        "id": rule.get("id"),
        "action_type": action,
        "toggle_optimize": bool(rule.get("toggle_optimize", True)),
    }
    if rule.get("reference_value") is not None:
        out["reference_value"] = rule["reference_value"]
    # Adjust actions carry a % offset -> make it optimizable around the live value (no statics).
    if action in ("adjust_stop_loss", "adjust_take_profit") and rule.get("action_value") is not None:
        av = float(rule["action_value"])
        span = max(2.0, abs(av) * 0.6)
        out.update({
            "action_value": av, "action_value_optimize": True,
            "action_value_min": round(av - span, 2), "action_value_max": round(av + span, 2),
            "action_value_step": 1.0,
        })
    conds = rule.get("conditions")
    if conds is not None:
        out["conditions"] = {
            "type": (conds.get("operator") or conds.get("type") or "AND"),
            "conditions": [_s1_norm_leaf(c) if c.get("conditions") is None else _s1_norm_tree(c)
                           for c in conds.get("conditions", [])],
        }
    return out


def _uniquify_condition_ids(buy_tree, exit_rules) -> None:
    """Make every condition-node id globally unique across the buy tree + all exit-rule condition
    sub-trees. IN PLACE.

    Live rulesets restart leaf ids (c0,c1,c2,...) in EVERY rule and in the buy tree, so an id like
    `c3` names many unrelated leaves (the buy tree's `long_term` flag, an exit's `days_opened`
    numeric, ...). But the optimizer keys condition genes by bare id in ONE global namespace
    (strategy_param_space.decode_params builds a single cond_by_id and applies it to the buy tree
    AND every exit rule). With colliding ids, a single `cond:c3:value` gene was sprayed onto all of
    them at once — an exit's numeric range bled onto the buy tree's flag (e.g. `long_term 112`), and
    one `cond:cN:enabled=0` toggle silently dropped every same-id leaf, deleting the live `close`
    rules so trades never exited. Rewriting each node id to be unique makes every gene map to exactly
    one leaf. The exit RULE ids (live-30, ...) are PRESERVED — `exit:<id>` genes and decode match on
    them; only the condition nodes *inside* each rule are relabelled."""
    ctr = [0]

    def relabel(node):
        if not isinstance(node, dict):
            return
        ctr[0] += 1
        node["id"] = f"u{ctr[0]}"
        for child in (node.get("conditions") or []):
            relabel(child)

    relabel(buy_tree)
    for rule in (exit_rules or []):
        conds = rule.get("conditions") if isinstance(rule, dict) else None
        if conds:
            relabel(conds)


def _build_strategy_S1(name: str, expert: str):
    """S1 -- graded-conviction entry tiers + entry TP/SL bracket. EXPERT-AGNOSTIC, like S2-S7.

    WHAT CHANGED (2026-08-17) AND WHY. S1 used to be the ONLY strategy that loaded a per-expert
    JSON (docs/live_rulesets/{expert}.json, falling back to docs/default_rulesets/). Every other
    builder (S2, S3, S5, S6, S7) takes just a name and constructs its rules in code, so S1 was
    the odd one out in three ways that all cost real time:

      * CHICKEN-AND-EGG for any new expert. S1 needed a LIVE export, a live export needs a
        deployed instance, and you would not deploy before optimizing. DeterministicScorer hit
        exactly this: all 6 of its S1 jobs (3 bands x 2 sizing modes) died instantly with
        exit=1 while the grid scrolled past, so a third of its matrix silently never ran.
      * DRIFT. A live export changes whenever someone edits the live ruleset, so re-running an
        old S1 job could search a different space than it did the first time.
      * INCONSISTENCY. "S1" meant "replicate THIS expert's live config" for four experts and
        "does not exist" for the rest, so S1 numbers were not comparable across experts.

    The tiers key off fields EVERY expert's recommendation carries -- confidence,
    expected_profit, the term/risk flags -- not anything expert-specific, which is why one
    template serves all of them. The expert contributes its own DEFAULT SETTINGS (plus whatever
    `model:` genes the run searches); the strategy contributes the rules. That is exactly how
    S2-S7 already worked.

    SHAPE (preserved from the live rulesets this replaces): an OR of AND-tiers, each a
    conviction band -- high conviction takes a bigger expected-profit demand, lower tiers relax
    it -- plus a GA-toggleable entry bracket (target-anchored TP, protective SL). Every
    threshold is optimizable and every tier is droppable via its rule-level toggle, so the GA
    can retire a tier outright rather than only loosening its leaves.
    """
    from app.models.strategy import Strategy

    def _tier(tid, conf, conf_min, conf_max, prof, prof_min, prof_max, extra_flags):
        conds = [
            {"id": f"{tid}_bull", "field": "bullish"},
            {"id": f"{tid}_conf", "field": "confidence", "op": ">=", "value": conf,
             "optimize": True, "value_min": conf_min, "value_max": conf_max, "value_step": 5,
             "toggle_optimize": True},
            {"id": f"{tid}_prof", "field": "expected_profit", "op": ">=", "value": prof,
             "optimize": True, "value_min": prof_min, "value_max": prof_max, "value_step": 1,
             "toggle_optimize": True},
        ]
        # Term/risk flags are ADVISORY here and individually droppable: an expert that never
        # sets them (they are optional recommendation attributes) would otherwise have every
        # tier permanently false -- the silent-inertness failure this whole rewrite is about.
        for f in extra_flags:
            conds.append({"id": f"{tid}_{f}", "field": f, "toggle_optimize": True})
        conds.append({"id": f"{tid}_flat", "field": "has_no_position"})
        return {"id": f"grp_{tid}", "type": "AND", "conditions": conds}

    buy = {"id": "root", "type": "OR", "conditions": [
        _tier("t1", 70, 40, 90, 8, 3, 15, ["long_term", "lowrisk"]),
        _tier("t2", 60, 35, 85, 6, 2, 12, ["medium_term", "mediumrisk"]),
        _tier("t3", 50, 30, 75, 4, 1, 10, []),
    ]}

    exits = [
        {"id": "s1_sl_hold", "action_type": "adjust_stop_loss",
         "reference_value": "order_open_price",
         "action_value": -8.0, "action_value_optimize": True,
         "action_value_min": -20.0, "action_value_max": -3.0, "action_value_step": 2.0,
         "conditions": {"type": "AND", "conditions": [
             {"id": "s1_hold", "field": "has_position"}]}},
        {"id": "s1_exit_signal", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "s1_bear", "field": "bearish"}]}},
        {"id": "s1_exit_time", "action_type": "close", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "s1_days", "field": "days_opened", "op": ">", "value": 120,
              "optimize": True, "value_min": 30, "value_max": 200, "value_step": 30}]}},
    ]
    exits = _first_match_order(exits, ["s1_exit_time", "s1_exit_signal", "s1_sl_hold"])

    _uniquify_condition_ids(buy, exits)
    # NOTE: the launcher's Strategy has no separate sell tree — shorts are mirrored from the buy
    # gates via the engine's enable_short flag. The live sell_entry_conditions (if any) is dropped;
    # these experts are long-only in practice, so S1 runs long.
    #
    # Entry-time TP/SL bracket mirroring the live "high conviction" ruleset. Both GA-toggleable
    # so the optimizer can disable either. The target-anchored TP is centred on the live value
    # (-5% below the analyst target) and searched as an offset-from-target (negative = below
    # target); the entry SL is anchored off the fill price. Merged from the old S4. On the
    # unified rule model the bracket is replicated onto EVERY entry rule (one per live OR
    # branch) — each branch's copy optimizes via its own entry:<rid>:a<i>:* genes, live's
    # per-tier-bracket shape.
    entry_actions = [
        {"id": "s1_tp_target", "action_type": "adjust_take_profit",
         "reference_value": "expert_target_price",
         "action_value": -5.0, "action_value_optimize": True,
         "action_value_min": -20.0, "action_value_max": 10.0, "action_value_step": 2.0,
         "toggle_optimize": True},
        {"id": "s1_sl_entry", "action_type": "adjust_stop_loss",
         "reference_value": "order_open_price",
         "action_value": -8.0, "action_value_optimize": True,
         "action_value_min": -20.0, "action_value_max": -3.0, "action_value_step": 2.0,
         "toggle_optimize": True},
    ]
    strat = _strategy_from_parts(name, buy_tree=buy, exit_conditions=exits,
                                 entry_actions=entry_actions)
    # NEW-STRUCTURE upgrade: each entry rule (one per live conviction tier / OR branch) is
    # GA-droppable as a WHOLE (rule-level toggle -> entry:<rid>:enabled gene) — the old split
    # model could only toggle individual leaves, never retire a tier outright. Combined with
    # the per-rule bracket genes this lets the GA discover e.g. "the fallback tier hurts" or
    # "tier 3 wants a looser stop than tier 1".
    for rule in strat.entry_rules:
        rule["toggle_optimize"] = True
    return strat


# S4 (REBORN, 2026-07-09): the old target-anchored-TP S4 was merged into S1. This NEW S4 is a
# STRUCTURE-NATIVE explorer for the two capabilities only the unified rule model can express:
#   1. MULTI-ACTION tier rules — each profit tier ratchets the STOP up AND extends the TP
#      ceiling in ONE rule (one action per rule was a hard limit before), so winners keep
#      running while the downside locks in.
#   2. continue_processing — the TP-follow rule (raise the TP when the analyst target moves
#      up) fires AND lets evaluation continue to the SL ladder in the same cycle; under pure
#      first-match it would shadow the ratchet every cycle the target moved.
def _build_strategy_S4(name: str):
    """S4 — structure-native trailing: multi-action tiers (SL ratchet + TP extension per
    tier) + a continue_processing TP-follow on target raises + the S7-replica entry/signal
    core. Exit order honors first-match: signal closes first, TP-follow (continue=True),
    tiers DEEPEST-first, toggleable floor stop LAST. Everything optimizable/toggleable."""
    from app.models.strategy import Strategy
    from ba2_common.core.rule_models import normalize_trade_rules

    entry_rules = [{
        "id": "s4-entry", "name": f"{name}-entry",
        "conditions": {"id": "root", "type": "AND", "conditions": [
            {"id": "s4-bullish", "field": "bullish", "field_type": "flag"},
            {"id": "s4-flat", "field": "has_no_position", "field_type": "flag"},
            {"id": "gate_days_since_profit", "field": "days_since_last_profitable_close",
             "op": ">", "value": 5, "optimize": True, "value_min": 2, "value_max": 10,
             "value_step": 1, "toggle_optimize": True},
            {"id": "gate_confidence", "field": "confidence", "op": ">", "value": 50,
             "optimize": True, "value_min": 40, "value_max": 80, "value_step": 5,
             "toggle_optimize": True},
        ]},
        "actions": [{"action_type": "buy"}],
        "continue_processing": False,
    }]

    def _tier(rid, gate, gate_rng, sl_lock, sl_rng, tp_ext, tp_rng):
        """One multi-action tier: at profit > gate, move SL to entry+sl_lock AND TP to
        entry+tp_ext — both values optimizable, whole tier toggleable."""
        return {
            "id": rid, "toggle_optimize": True, "continue_processing": False,
            "conditions": {"type": "AND", "conditions": [
                {"id": f"{rid}_gate", "field": "profit_loss_percent", "op": ">",
                 "value": gate, "optimize": True,
                 "value_min": gate_rng[0], "value_max": gate_rng[1], "value_step": gate_rng[2]}]},
            "actions": [
                {"id": f"{rid}_sl", "action_type": "adjust_stop_loss",
                 "reference_value": "order_open_price", "action_value": sl_lock,
                 "action_value_optimize": True, "action_value_min": sl_rng[0],
                 "action_value_max": sl_rng[1], "action_value_step": sl_rng[2]},
                {"id": f"{rid}_tp", "action_type": "adjust_take_profit",
                 "reference_value": "order_open_price", "action_value": tp_ext,
                 "action_value_optimize": True, "action_value_min": tp_rng[0],
                 "action_value_max": tp_rng[1], "action_value_step": tp_rng[2],
                 "toggle_optimize": True},
            ],
        }

    exit_rules = [
        # Signal closes FIRST (match only on their trigger, shadow nothing).
        {"id": "exit_bearish", "toggle_optimize": True, "continue_processing": False,
         "conditions": {"type": "AND", "conditions": [{"id": "xb", "field": "bearish"}]},
         "actions": [{"action_type": "close"}]},
        {"id": "exit_downgrade", "toggle_optimize": True, "continue_processing": False,
         "conditions": {"type": "AND", "conditions": [{"id": "xd", "field": "current_rating_negative"}]},
         "actions": [{"action_type": "close"}]},
        # TP-FOLLOW with continue_processing: when the analyst target moved up >X% vs the
        # current TP, raise the TP toward the new target — and KEEP EVALUATING so the SL
        # ladder below still ratchets in the same cycle (pure first-match would shadow it).
        {"id": "tp_follow", "toggle_optimize": True, "continue_processing": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "tf_gate", "field": "percent_to_new_target", "op": ">", "value": 5,
              "optimize": True, "value_min": 2, "value_max": 12, "value_step": 2}]},
         "actions": [
             {"id": "tf_tp", "action_type": "adjust_take_profit",
              "reference_value": "expert_target_price", "action_value": -5.0,
              "action_value_optimize": True, "action_value_min": -15.0,
              "action_value_max": 5.0, "action_value_step": 2.0}]},
        # Multi-action tiers, DEEPEST-first (first-match picks the most aggressive
        # applicable tier; both its actions fire).
        _tier("tier3", 30, (22, 40, 3), 20.0, (14.0, 26.0, 2.0), 50.0, (38.0, 60.0, 4.0)),
        _tier("tier2", 18, (12, 26, 2), 10.0, (6.0, 16.0, 2.0), 36.0, (28.0, 44.0, 4.0)),
        _tier("tier1", 8, (4, 14, 2), 2.0, (-2.0, 6.0, 1.0), 28.0, (20.0, 34.0, 2.0)),
        # Floor stop LAST (always matches while holding); toggleable — the RM max-risk
        # safeguard stop is always placed regardless, so off never means unprotected.
        {"id": "exit_stoploss", "toggle_optimize": True, "continue_processing": False,
         "conditions": {"type": "AND", "conditions": [{"id": "sl_hold", "field": "has_position"}]},
         "actions": [
             {"id": "floor_sl", "action_type": "adjust_stop_loss",
              "reference_value": "order_open_price", "action_value": -8.0,
              "action_value_optimize": True, "action_value_min": -14.0,
              "action_value_max": -4.0, "action_value_step": 2.0}]},
    ]
    return Strategy(name=name, entry_rules=normalize_trade_rules(entry_rules),
                    exit_rules=normalize_trade_rules(exit_rules))


# --- Option strategy entry-action configs (pure-option entries) -----------------------------------
# Each maps a strategy key -> the option ACTION config the enter_market ruleset fires directly (no
# equity leg; the engine's entry-option path submits it). Carries optimizable ranges (strike_param /
# dte / wing) so the GA searches them via the option_* genes. DTE/%OTM windows are tastytrade-ish
# (~25-45 DTE, sell ~10-20% OTM, wings 3-8%). The action_type maps to an _OptionEntryAction subclass
# in ba2_common.core.TradeActions; rule_builders.action_from_rule consumes these option_* keys.
_OPTION_STRATS = {
    "O_LC": {  # long call (debit)
        "action_type": "buy_call", "option_strike_method": "percent_otm",
        "option_strike_param": 2.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 0.0,
        "option_strike_param_max": 8.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 60, "option_dte_step": 5},
    "O_VERT": {  # bear put vertical (debit)
        "action_type": "open_bear_put_spread", "option_strike_method": "percent_otm",
        "option_strike_param": 2.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 0.0,
        "option_strike_param_max": 6.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 60, "option_dte_step": 5},
    "O_SSTG": {  # short strangle (credit) -- OUT OF THE SEARCHED SET since 2026-08-31
        # (operator decision, AskUserQuestion: "Only truly unbounded"): its short call has no
        # covering leg, so its worst case is UNBOUNDED (_UNDEFINED_RISK_MEMBERS) and the grid
        # no longer searches it; an explicit --strategy/--strategies request refuses loudly.
        # THIS RISK DECISION SUPERSEDES THE F4 AFFORDABILITY STANCE (F4, 2026-08-30, on dev:
        # "capped, not excluded" -- a $300 Reg-T screener_gate_base cap so stage 1 could
        # measure the structure without confounding quality with affordability). F4 answered
        # "can the account afford it?"; 2026-08-31 answers "may the grid risk it?" -- and the
        # answer is no even where it is affordable, so on a merge the exclusion wins. The row
        # itself STAYS: builder, reserve math, settlement and tests remain fully supported --
        # and so does F4's $300 cap below, now INERT (the grouped search never reads an
        # excluded member's row), kept so re-admitting the structure restores a measured
        # affordability bracket rather than an unbounded-price one.
        "action_type": "open_short_strangle", "option_strike_method": "percent_otm",
        "option_strike_param": 12.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 20.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 6.0,
        "option_strike_param_max": 20.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 50, "option_dte_step": 5,
        "screener_gate_base": {"price_max": 300.0}},
    "O_SSTD": {  # short straddle (credit) -- OUT OF THE SEARCHED SET since 2026-08-31,
        # same unbounded short call and same supersession of F4's cap as O_SSTG above; its
        # $300 cap likewise stays on the row as inert record.
        "action_type": "open_short_straddle", "option_strike_method": "percent_otm",
        "option_strike_param": 0.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 20.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 50, "option_dte_step": 5,
        "screener_gate_base": {"price_max": 300.0}},
    "O_IC": {  # iron condor (credit, defined risk)
        "action_type": "open_iron_condor", "option_strike_method": "percent_otm",
        "option_strike_param": 12.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 20.0, "option_wing_width_pct": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 8.0,
        "option_strike_param_max": 20.0, "option_strike_param_step": 2.0,
        "option_wing_width_optimize": True, "option_wing_width_min": 3.0,
        "option_wing_width_max": 8.0, "option_wing_width_step": 1.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 50, "option_dte_step": 5},
    "O_JL": {  # jade lizard (credit) -- FULL-NOTIONAL (see _FULL_NOTIONAL_OPTION_KINDS below):
        # spot cap $100 (grid design §6 -- unreachable above ~$60-100 even with the
        # per-instrument cap gene raised to 50%). F4, 2026-08-30.
        "action_type": "open_jade_lizard", "option_strike_method": "percent_otm",
        "option_strike_param": 10.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 20.0, "option_wing_width_pct": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 6.0,
        "option_strike_param_max": 16.0, "option_strike_param_step": 2.0,
        "option_wing_width_optimize": True, "option_wing_width_min": 3.0,
        "option_wing_width_max": 8.0, "option_wing_width_step": 1.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 50, "option_dte_step": 5,
        "screener_gate_base": {"price_max": 100.0}},
    "O_BF": {  # long call butterfly (debit)
        "action_type": "open_call_butterfly", "option_strike_method": "percent_otm",
        "option_strike_param": 0.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 8.0, "option_wing_width_pct": 10.0,
        "option_wing_width_optimize": True, "option_wing_width_min": 5.0,
        "option_wing_width_max": 15.0, "option_wing_width_step": 2.5,
        # The BODY (the 2x short leg) is where a butterfly's whole thesis lives -- it is the
        # price the structure is betting the underlying pins to. It was frozen at 0.0 (always
        # ATM), so the GA could only ever tune how WIDE the wings were around a bet it was
        # never allowed to place. Kept modest (0-6% OTM): past that the debit collapses and
        # the structure degenerates into a lottery ticket.
        "option_strike_param_optimize": True, "option_strike_param_min": 0.0,
        "option_strike_param_max": 6.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 60, "option_dte_step": 5},
    "O_RS": {  # put ratio spread (credit/even) -- FULL-NOTIONAL, same $100 cap as O_CSP/O_JL.
        # F4, 2026-08-30.
        "action_type": "open_put_ratio_spread", "option_strike_method": "percent_otm",
        "option_strike_param": 5.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 15.0, "option_wing_width_pct": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 2.0,
        "option_strike_param_max": 10.0, "option_strike_param_step": 2.0,
        "option_wing_width_optimize": True, "option_wing_width_min": 3.0,
        "option_wing_width_max": 8.0, "option_wing_width_step": 1.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 50, "option_dte_step": 5,
        "screener_gate_base": {"price_max": 100.0}},
    "O_LP": {  # long put (debit) — the bearish mirror of O_LC; entry gates on the BEARISH
        # signal (see _OPTION_ENTRY_GATE), matching the live OPT-LongPut example which fired
        # on current_rating_negative. Needs the expert's sell signals enabled to ever trade.
        "action_type": "buy_put", "option_strike_method": "percent_otm",
        "option_strike_param": 2.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 0.0,
        "option_strike_param_max": 8.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 60, "option_dte_step": 5},
    "O_BULLCS": {  # bull call vertical (debit) — the bullish mirror of O_VERT (bear put
        # vertical). Same 2-leg select_vertical_spread mechanism, single strike_param shared
        # by both legs (OpenBullCallSpreadAction._spread_params dedups by strike).
        "action_type": "open_bull_call_spread", "option_strike_method": "percent_otm",
        "option_strike_param": 2.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 0.0,
        "option_strike_param_max": 6.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 60, "option_dte_step": 5},
    "O_BEARCS": {  # bear call vertical (credit, defined risk) — sell the near-the-money leg,
        # buy further OTM as protection. Directional-bearish credit, so it sits alongside
        # O_JL/O_RS's skewed-credit group (OS3) rather than OS2's delta-neutral one.
        "action_type": "open_bear_call_spread", "option_strike_method": "percent_otm",
        "option_strike_param": 8.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 15.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 4.0,
        "option_strike_param_max": 16.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 60, "option_dte_step": 5},
    "O_BULLPS": {  # bull put vertical (credit, defined risk) — the PUT mirror of O_BEARCS:
        # sell the nearer-the-money put, buy further OTM as protection. Directional-BULLISH
        # credit, so it sits in OS3's skewed-credit group alongside O_BEARCS rather than in
        # OS2's delta-neutral one. It is the group's (and, after the affordability filter,
        # the whole searched credit set's) only BULLISH defined-risk short-premium
        # expression — before it, the sell arm could bet down (O_BEARCS) or sideways (O_IC)
        # and nothing else. Reserves (width - credit)*100 like any vertical: $160-$1,280 per
        # contract on this universe, i.e. affordable everywhere O_BEARCS is.
        "action_type": "open_bull_put_spread", "option_strike_method": "percent_otm",
        "option_strike_param": 8.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 15.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 4.0,
        "option_strike_param_max": 16.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 60, "option_dte_step": 5},
    "O_CSP": {  # cash-secured put (credit, income) — sized off strike*100 reserve, not
        # premium (see SellCashSecuredPutAction). Further OTM than O_LP's debit purchase
        # is typical (reduce assignment risk while still collecting premium).
        # FULL-NOTIONAL: spot cap $100 -- see _FULL_NOTIONAL_OPTION_KINDS below.
        # F4, 2026-08-30.
        "action_type": "sell_cash_secured_put", "option_strike_method": "percent_otm",
        "option_strike_param": 10.0, "option_dte_min": 25, "option_dte_max": 45,
        "option_sizing": 20.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 5.0,
        "option_strike_param_max": 20.0, "option_strike_param_step": 2.5,
        "option_dte_optimize": True, "option_dte_min_range": 20,
        "option_dte_max_range": 50, "option_dte_step": 5,
        "screener_gate_base": {"price_max": 100.0}},
    "O_STRD": {  # long straddle (debit, non-directional) — profits from a big move EITHER
        # way (e.g. ahead of earnings). OpenStraddleAction always selects ATM internally
        # (ignores strike_param), so only dte/sizing matter here.
        "action_type": "open_straddle", "option_strike_method": "percent_otm",
        "option_strike_param": 0.0, "option_dte_min": 20, "option_dte_max": 40,
        "option_sizing": 5.0,
        "option_dte_optimize": True, "option_dte_min_range": 10,
        "option_dte_max_range": 55, "option_dte_step": 5},
    "O_STRG": {  # long strangle (debit, non-directional) — cheaper than the straddle, needs
        # a bigger move to pay off. strike_param is the OTM% for BOTH legs (symmetric).
        "action_type": "open_strangle", "option_strike_method": "percent_otm",
        "option_strike_param": 5.0, "option_dte_min": 20, "option_dte_max": 40,
        "option_sizing": 5.0,
        "option_strike_param_optimize": True, "option_strike_param_min": 2.0,
        "option_strike_param_max": 12.0, "option_strike_param_step": 2.0,
        "option_dte_optimize": True, "option_dte_min_range": 10,
        "option_dte_max_range": 55, "option_dte_step": 5},

    # ==========================================================================================
    # GRID 2 (design 2026-08-31, docs/superpowers/specs/2026-08-31-leaps-grid-design.md §2)
    # ==========================================================================================
    #
    # THE METHOD IS FIXED TO ``delta`` ON EVERY KEY THAT HONOURS IT, AND IT IS NEVER SEARCHED.
    # The launcher's strike-method machinery makes the METHOD a categorical gene that SHARES
    # one ``option_strike_param`` domain with the percent-OTM alternative (see
    # ``_apply_option_strike_method_gene``). Every grid-2 thesis is stated in DELTA -- a
    # 0.80-delta stock replacement, a 0.40/0.20 backspread -- and a percent-OTM domain read as
    # a delta target selects the deepest-ITM contract on the chain, so a shared domain here is
    # not a search, it is a decode error waiting for a genome. These rows therefore declare
    # ``option_strike_method: "delta"`` and NO ``option_strike_param_optimize``; the searched
    # quantity is ``option_strike_delta`` (+ ``option_strike_delta_long`` for the per-leg
    # pair), which ``strategy_param_space._apply_option_strike`` writes onto
    # ``option_strike_param`` under the delta method. ``_apply_option_strike_method_gene``
    # refuses to emit a method gene for a fixed-method row -- twice over, and deliberately.
    #
    # PHASE 1 LAUNCHES {O_LEAP, O_ERN, O_CBS, O_PBS}. ``O_PMCC`` and ``O_CAL`` are PHASE-GATED
    # (they need the per-leg-expiry Transaction work, plan Task 6-PRE) and have no row here at
    # all -- see ``_PHASE_GATED_OPTION_STRATEGIES`` for the loud refusal.
    #
    # O_LEAPC / O_LEAPP ARE THE TWO ARMS OF ONE KEY, not two keys (operator decision
    # 2026-09-02). They keep their own rows here -- a row IS a gene table, and each arm needs
    # its own action -- but the launchable key is the GROUP "O_LEAP"
    # (``_OPTION_GROUPS_ALL["O_LEAP"]``, ``_build_strategy_option_group``): a bullish arm
    # (buy_call) and a bearish arm (buy_put) as two toggleable entry rules over ONE shared exit
    # ruleset, exactly the shape O_CONVEX uses below. The per-arm ``enabled`` gene comes free
    # with the group builder (``_option_entry_rule``'s ``toggleable=True``), so the GA can drop
    # either direction; ``has_no_position`` is expert-level per INSTRUMENT, so the two arms can
    # never both open on the same underlying anyway.
    "O_LEAPC": {  # LEAPS long CALL arm of O_LEAP -- stock replacement (debit, delta-selected)
        # Delta 0.70-0.90 step 0.05 (5 levels): deep enough that the position tracks the
        # underlying nearly one-for-one, which is the whole "stock replacement" claim.
        "action_type": "buy_call", "option_strike_method": "delta",
        "option_strike_param": 0.80, "option_strike_delta": 0.80,
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.70,
        "option_strike_delta_max": 0.90, "option_strike_delta_step": 0.05,
        # ENTRY DTE 270-540 (design §2/§1b; floor LOWERED from 365 to 270, operator decision
        # 2026-09-30 -- §1b measured that a 365-550 floor holds an entry-able January-cycle
        # LEAPS contract only ~half of each year, and a single genome's 90-day window only
        # 25-50% of days; a 270 floor roughly doubles availability).
        # ``_apply_option_dte`` decodes the gene as the window CENTRE and keeps a half-width
        # taken from the AUTHORED window, so the authored 380..470 fixes hw = (470-380)//2 = 45
        # (unchanged, and still inside the new band) and the searched centres 315..495 step 15
        # (13 levels) decode to [270,360] .. [450,540] -- every window inside the new design
        # band, and 90 days wide so a January-cycle LEAPS expiry can actually fall in it (§1:
        # LEAPS live on the January cycles, so a narrow window is usually empty). 315/495 are
        # both on the 15-day lattice from 0 (315 = 21*15, 495 = 33*15), so the ``"min"`` lattice
        # anchor grid 2 already runs under (``_lattice_anchor_for``) decodes them EXACTLY, with
        # no rounding slack at either end.
        "option_dte_min": 380, "option_dte_max": 470,
        "option_dte_optimize": True, "option_dte_min_range": 315,
        "option_dte_max_range": 495, "option_dte_step": 15,
        "option_sizing": 5.0},
    "O_LEAPP": {  # LEAPS long PUT arm of O_LEAP -- the bearish twin; same genes, kind=put.
        # Enters on the BEARISH signal (see _OPTION_ENTRY_GATE), like O_LP. The delta band is
        # the same 0.70-0.90: ``option_selector`` compares ABSOLUTE delta for puts.
        "action_type": "buy_put", "option_strike_method": "delta",
        "option_strike_param": 0.80, "option_strike_delta": 0.80,
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.70,
        "option_strike_delta_max": 0.90, "option_strike_delta_step": 0.05,
        # Same 270-540 entry band as O_LEAPC (see its comment) -- floor lowered from 365,
        # operator decision 2026-09-30.
        "option_dte_min": 380, "option_dte_max": 470,
        "option_dte_optimize": True, "option_dte_min_range": 315,
        "option_dte_max_range": 495, "option_dte_step": 15,
        "option_sizing": 5.0},
    "O_PMCC": {  # poor man's covered call -- LEAPS + a rolling short-call overlay (debit)
        # TWO LEGS ON TWO EXPIRIES, and the ONLY key in any grid that is. The LEAPS is the
        # long half of the per-leg delta pair ``_apply_option_strike`` writes as
        # ``[long, short]``, and the overlay is the short half -- the same shape O_CBS/O_PBS
        # use, on a structure where the two legs also differ in EXPIRY.
        "action_type": "open_pmcc", "option_strike_method": "delta",
        "option_strike_param": [0.80, 0.20],
        # SHORT overlay delta 0.15-0.30 step 0.05 (4 levels) -- design §2 verbatim. Far
        # enough OTM that the LEAPS keeps most of an up-move, near enough to be worth
        # selling.
        "option_strike_delta": 0.20,
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.15,
        "option_strike_delta_max": 0.30, "option_strike_delta_step": 0.05,
        # LEAPS delta 0.75-0.85 step 0.05 (3 levels) -- design §2. Deep enough that the long
        # tracks the underlying nearly one-for-one, which is the stock-replacement claim.
        "option_strike_delta_long": 0.80,
        "option_strike_delta_long_optimize": True, "option_strike_delta_long_min": 0.75,
        "option_strike_delta_long_max": 0.85, "option_strike_delta_long_step": 0.05,
        # LEAPS ENTRY DTE >= 270 (floor lowered from 365, operator decision 2026-09-30 -- see
        # O_LEAPC's comment for the §1b measurement), decoded exactly as O_LEAPC's: authored
        # 380..470 fixes the half-width at 45, and centres 315..495 step 15 (13 levels) decode
        # to [270,360] .. [450,540]. 90 days wide because §1 measured LEAPS living on the
        # JANUARY cycles -- a narrow window is usually empty.
        "option_dte_min": 380, "option_dte_max": 470,
        "option_dte_optimize": True, "option_dte_min_range": 315,
        "option_dte_max_range": 495, "option_dte_step": 15,
        # THE OVERLAY'S OWN WINDOW: design §2's "DTE 30-45", FIXED and deliberately not a
        # gene. The design states it as one narrow band rather than a range, and at pop 40 /
        # gen 6 the gene budget belongs to the two deltas and the roll trigger. It is still a
        # real action param (``short_dte_min``/``short_dte_max``), so a live rule and a phase-2
        # calendar can both set it -- it is unsearched here, not hard-coded there.
        "option_short_dte_min": 30, "option_short_dte_max": 45,
        "option_sizing": 5.0},
    "O_ERN": {  # earnings long vol -- straddle | strangle before the print (debit)
        # STRUCTURE IS A GENE (``option_structure``), not two entry rules: the choice is
        # between two BUILDERS, and two rules would duplicate the whole gate set for an
        # either/or that ``has_no_position`` already makes exclusive.
        "action_type": "open_straddle",
        "option_structure_optimize": True,
        "option_structure_choices": ["open_straddle", "open_strangle"],
        # DELTA 0.25-0.45 STEP 0.05 (5 levels) -- design §2's own band, expressible since
        # 2026-09-02 (plan Task 14b item 5). Until then ``open_strangle`` hard-coded
        # ``method="percent_otm"`` at both selection sites, so this row had to search the
        # width in percent (O_STRG's 2-12% band) and RECORDED that converting it was a change
        # to ``OpenStrangleAction``, not to this table. That change landed: the strangle now
        # passes ``self.strike_method`` on BOTH legs and joined
        # ``types.get_strike_method_action_values()`` (drift-guarded from the builders' own
        # source by packages/common/tests/test_strike_method_registry.py and, by RUNNING them,
        # by test_option_strike_method_honoured.py). One target on both legs is what makes it
        # SYMMETRIC: the selector ranks on ABSOLUTE delta, so 0.35 picks a call above spot and
        # a put below it at matching |delta|.
        #
        # STILL A CONDITIONAL DOMAIN, and for a reason that has not changed: ``open_straddle``
        # is ATM by DEFINITION -- both legs on the strike nearest spot -- so it reads no strike
        # parameter under any method, and this gene is inert on the straddle arm and live on
        # every strangle genome. That is a conditional domain, not a dead gene, and it is why
        # the straddle deliberately stays OFF the strike-method registry (see
        # ``OpenStraddleAction``'s docstring).
        #
        # NO METHOD GENE (amendment 1): a fixed-method row does not search the method --
        # ``_apply_option_strike_method_gene`` refuses twice over, on the non-honouring action
        # type AND on the authored non-percent method.
        "option_strike_method": "delta", "option_strike_param": 0.35,
        "option_strike_delta": 0.35,
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.25,
        "option_strike_delta_max": 0.45, "option_strike_delta_step": 0.05,
        # EXPIRY MUST LAND AFTER THE PRINT. Authored 14..28 fixes hw = 7, and the searched
        # centres 14..23 step 3 (4 levels) decode to [7,21] [10,24] [13,27] [16,30] -- inside
        # design §2's 7-30 band, and every one of them has dte_min >= 7 > the entry gene's
        # ceiling of 5 days-before-earnings. ``_assert_option_expiry_clears_event_window``
        # re-derives that from the table at import so the band and the constraint cannot
        # drift apart silently.
        "option_dte_min": 14, "option_dte_max": 28,
        "option_dte_optimize": True, "option_dte_min_range": 14,
        "option_dte_max_range": 23, "option_dte_step": 3,
        "option_sizing": 5.0},
    "O_CBS": {  # call ratio backspread 1x2 (convexity financed by the short)
        # PER-LEG DELTA TARGETS: short 0.35-0.50, long 0.15-0.30 (design §2), decoded into the
        # ``[long, short]`` pair ``TradeActions._spread_params`` destructures. One shared
        # target could only pick the two NEAREST strikes to one delta, which is a different
        # structure from the one the design searches.
        "action_type": "open_call_backspread", "option_strike_method": "delta",
        "option_strike_param": [0.20, 0.40],
        "option_strike_delta": 0.40,          # the SHORT (nearer) leg
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.35,
        "option_strike_delta_max": 0.50, "option_strike_delta_step": 0.05,
        "option_strike_delta_long": 0.20,     # the 2x LONG (further) legs
        "option_strike_delta_long_optimize": True, "option_strike_delta_long_min": 0.15,
        "option_strike_delta_long_max": 0.30, "option_strike_delta_long_step": 0.05,
        # DTE 60-180: authored 80..140 fixes hw = 30, centres 90..150 step 10 (7 levels)
        # decode to [60,120] .. [120,180].
        "option_dte_min": 80, "option_dte_max": 140,
        "option_dte_optimize": True, "option_dte_min_range": 90,
        "option_dte_max_range": 150, "option_dte_step": 10,
        "option_sizing": 5.0},
    "O_PBS": {  # put ratio backspread 1x2 -- the crash-hedge arm (design §2)
        "action_type": "open_put_backspread", "option_strike_method": "delta",
        "option_strike_param": [0.20, 0.40],
        "option_strike_delta": 0.40,
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.35,
        "option_strike_delta_max": 0.50, "option_strike_delta_step": 0.05,
        "option_strike_delta_long": 0.20,
        "option_strike_delta_long_optimize": True, "option_strike_delta_long_min": 0.15,
        "option_strike_delta_long_max": 0.30, "option_strike_delta_long_step": 0.05,
        "option_dte_min": 80, "option_dte_max": 140,
        "option_dte_optimize": True, "option_dte_min_range": 90,
        "option_dte_max_range": 150, "option_dte_step": 10,
        "option_sizing": 5.0},

    # ==========================================================================================
    # CONVEX-HARVEST GRID (design 2026-08-31, docs/superpowers/specs/
    # 2026-08-31-convex-harvest-grid-design.md §2) -- plan Task 13. A SEPARATE grid from GRID 2
    # above: its own fitness (``option_convex``, ``_CONVEX_FITNESS`` below), its own universe
    # threshold (DTE >= 270 vs 270/180/7 -- grid 2's LEAPS/PMCC floor was ALSO lowered to 270
    # on 2026-09-30, so the two grids now share this number by coincidence, not construction),
    # its own matrix script
    # (``tools/run_convex_matrix.py``). Sharing this table with grid 2 is fine -- the ROW is
    # just a gene table -- but every DERIVED set below is checked member-by-member so O_CONVEX
    # never inherits a grid-2-only behaviour (the trade floor) or drifts into grid 2's fitness
    # default (the ``_OPTION_CAR_STRATEGIES`` exclusion right below this table).
    #
    # TWO MEMBER ROWS, ONE GROUP KEY -- operator decision, 2026-09-02, superseding the earlier
    # ``kind`` toggle gene. O_CONVEX is a GROUPED strategy (``_build_strategy_option_group``,
    # the exact OS1-OS4 mechanism): "O_CONVEXC" (bullish signal -> buy_call) and "O_CONVEXP"
    # (bearish signal -> buy_put) are each their own toggleable entry TradeRule sharing ONE
    # exit ruleset -- the SAME construction O_LEAPC/O_LEAPP already use as two SEPARATE keys,
    # merged here into one launchable key via the group machinery instead of a new
    # ``option_structure`` categorical gene. Reusing the group builder means the put arm gets
    # the group's STANDARD per-rule ``enabled`` gene for free (``entry:o_convexp-entry:enabled``
    # -- see ``_option_entry_rule``'s ``toggleable=True``), which is exactly the "existing
    # standard gene, do not invent a new toggle" instruction: the GA can switch either arm off
    # independently (e.g. drop the put arm in a bull window) with no new machinery. There is no
    # "both" (simultaneous call+put) arm and none is offered: ``has_no_position`` is EXPERT-
    # level per INSTRUMENT (not per-structure), so once either arm opens a ticket on an
    # underlying, BOTH rules are blocked from opening a second one on it until the first
    # closes -- the same 1-ticket-per-underlying guard as every other option key, and it rules
    # out a simultaneous call+put by construction, not by omission.
    "O_CONVEXC": {  # convex-harvest CALL arm -- cheap far-OTM long-dated calls
        # DELTA 0.10-0.35 STEP 0.05 (design §2: "the cheapness/convexity dial") -- 6 levels.
        # FIXED to the delta method like every fixed-delta key above (amendment 1's dead-gene
        # trap: a percent-OTM domain read as a delta target selects the deepest-ITM contract on
        # the chain). Default 0.20 sits mid-band, genuinely cheap.
        "action_type": "buy_call", "option_strike_method": "delta",
        "option_strike_param": 0.20, "option_strike_delta": 0.20,
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.10,
        "option_strike_delta_max": 0.35, "option_strike_delta_step": 0.05,
        # ENTRY DTE 180-540 (design §2: "medium-long: enough runway for a thesis to play out;
        # not restricted to January cycles"). Authored 300..420 fixes hw = (420-300)//2 = 60,
        # so the searched centres 240..480 step 40 (7 levels) decode to [180,300] .. [420,540]
        # -- every window landing INSIDE the design band at both ends (pinned by
        # test_no_o_convex_genome_can_decode_outside_the_180_540_band).
        "option_dte_min": 300, "option_dte_max": 420,
        "option_dte_optimize": True, "option_dte_min_range": 240,
        "option_dte_max_range": 480, "option_dte_step": 40,
        # PER-TICKET PREMIUM SIZING 0.5-5.0% of sleeve (design §2, ceiling widened 2026-09-20).
        # ``option_sizing`` (% of
        # equity committed per structure) IS the existing "percent of sleeve" mechanism -- and
        # combined with the FIXED 1-ticket-per-underlying rule (``has_no_position``,
        # unconditional on every option entry rule -- see _option_entry_rule), a structure's
        # sizing % already reads as its per-ticket cap: "many small tickets, no single ticket
        # dominates ex-ante" is what the low floor plus that rule enforce. Authored 1.0 is its
        # own row in _OPTION_SIZING_BANDS (band 0.5-5.0 step 0.5, 10 levels) -- no existing
        # authored value covers a sub-5% debit band.
        "option_sizing": 1.0},
    "O_CONVEXP": {  # convex-harvest PUT arm -- the tail-hedge twin; same genes, kind=put.
        # Enters on the BEARISH signal (see _OPTION_ENTRY_GATE override below), like O_LP /
        # O_LEAPP. Same delta/DTE/sizing bands as O_CONVEXC -- one thesis, two directions.
        "action_type": "buy_put", "option_strike_method": "delta",
        "option_strike_param": 0.20, "option_strike_delta": 0.20,
        "option_strike_delta_optimize": True, "option_strike_delta_min": 0.10,
        "option_strike_delta_max": 0.35, "option_strike_delta_step": 0.05,
        "option_dte_min": 300, "option_dte_max": 420,
        "option_dte_optimize": True, "option_dte_min_range": 240,
        "option_dte_max_range": 480, "option_dte_step": 40,
        "option_sizing": 1.0},
}

#: The grid-2 keys (design 2026-08-31), phase 1. SINGLES ONLY -- no umbrella group key in
#: round one, so every job's result is attributable to one structure (design §7). O_CONVEX is
#: DELIBERATELY ABSENT: it is the separate convex-harvest grid (design §8) with its own
#: fitness/universe/matrix script -- see _CONVEX_OPTION_STRATEGIES.
_GRID2_OPTION_STRATEGIES = {"O_LEAP", "O_PMCC", "O_ERN", "O_CBS", "O_PBS"}


def _lattice_anchor_for(kind: str, override: "str | None") -> str:
    """The GA step-lattice anchor a job for strategy ``kind`` is launched with.

    ``--lattice-anchor`` wins when given. Otherwise GRID 2 (the LEAPS grid) is ``"min"`` and every
    other key is ``"zero"``, the legacy lattice (``genetic.LATTICE_ANCHORS``):

    * GRID 2 NEEDS it. Its DTE genes are the ones whose ``min`` is not a multiple of the step:
      O_LEAPC/O_LEAPP/O_PMCC's ORIGINAL 410..500 step 15 decoded 410 to 405 on the zero lattice --
      an entry window starting at 360, under design §2's original 365 floor -- and O_ERN 14..23
      step 3 decoded 23 to 24, a dte_max of 31 against the designed 7-30 band. The LEAPS floor
      was lowered to 270 on 2026-09-30 and the new bound, 315..495 step 15, happens to land
      exactly on the zero lattice (315 = 21*15, 495 = 33*15) -- so "min" now decodes it
      bit-identically to "zero" -- but the key still needs "min" for O_ERN's still-misaligned
      band, so the policy stays per-KIND, not per-gene. On the min lattice they decode to the
      levels their row comments state.
    * EVERYTHING ELSE KEEPS zero, because it was measured to matter (2026-09-25): the stage-1
      discovery grid (``cond:xlk:value`` 3..20 step 2) and the equity S1-S7 grids carry genes that
      decode differently under ``"min"``, and they have running checkpoints and persisted TOP-N
      rows produced on the zero lattice.

    A new grid that wants the corrected lattice (e.g. option stage 2) passes ``--lattice-anchor
    min``; the handler folds a non-zero anchor into the checkpoint fingerprint, so it can never
    resume a zero-anchored checkpoint.
    """
    if override is not None:
        return override
    if kind == _STYLE_KEY:
        # The any-member rule: a style carrying a grid-2 member carries that member's DTE
        # genes, which decode under their floors on the zero lattice (Q12).
        return ("min" if any(k in _GRID2_OPTION_STRATEGIES for k in _style_member_keys(kind))
                else "zero")
    return "min" if kind in _GRID2_OPTION_STRATEGIES else "zero"


def _apply_lattice_anchor(cfg: dict, kind: str, override: "str | None") -> dict:
    """Write ``latticeAnchor`` onto a GA config ONLY when it is not the legacy ``"zero"``, so every
    job that does not opt in persists a byte-identical ``optimization_config``."""
    anchor = _lattice_anchor_for(kind, override)
    if anchor != "zero":
        cfg["latticeAnchor"] = anchor
    return cfg

def _early_stop_min_rel_arg(value: str) -> float:
    """argparse ``type`` for ``--early-stop-min-rel``: a FRACTION in (0, 1) (0.01 = 1%).

    Refuses 0 (the legacy rule under a new job identity -- omit the flag instead), NaN/inf,
    negatives and anything >= 1 at parse time -- the backend refuses them too
    (genetic.validate_early_stop_min_rel), but a job that fails after its row is written wastes a
    grid slot and leaves a failed row behind."""
    import math
    try:
        v = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if v == 0.0:
        raise argparse.ArgumentTypeError(
            "0 is the legacy rule under a new job identity; omit --early-stop-min-rel for the "
            "legacy rule")
    if not math.isfinite(v) or v < 0.0 or v >= 1.0:
        raise argparse.ArgumentTypeError(
            f"must be finite and in (0, 1) -- a FRACTION, 0.01 means 1% -- got {value!r}")
    return v


def _apply_early_stop_min_rel(cfg: dict, value: "float | None") -> dict:
    """Write ``earlyStoppingMinRelativeImprovement`` onto a GA config ONLY when given, so every
    job that does not opt in persists a byte-identical ``optimization_config`` (and keeps its
    checkpoint fingerprint). Absent = the legacy rule: any strict improvement resets patience."""
    if value is not None:
        cfg["earlyStoppingMinRelativeImprovement"] = float(value)
    return cfg

#: O_LEAP's two members (operator decision 2026-09-02, superseding the two separate keys
#: O_LEAPC/O_LEAPP). Same shape as _CONVEX_MEMBER_KEYS: not launchable on their own (no
#: ``_STRATEGY_BUILDERS`` row), but they keep their OWN rows in ``_OPTION_STRATS`` and in every
#: set keyed off ``set(_OPTION_STRATS)`` -- the debit partition and the fixed-delta-method pin
#: -- because that is where the member-level bookkeeping actually lives.
_LEAP_MEMBER_KEYS = {"O_LEAPC", "O_LEAPP"}

#: The convex-harvest grid's own LAUNCHABLE key set (plan Task 13), mirroring
#: _GRID2_OPTION_STRATEGIES' role for tools/run_convex_matrix.py -- kept SEPARATE from the set
#: above rather than folded in, exactly because the two grids must never be run or scored
#: together (design §8). "O_CONVEX" is the GROUP key (``_build_strategy_option_group``);
#: "O_CONVEXC"/"O_CONVEXP" are its two members and are NOT independently launchable (no
#: ``_STRATEGY_BUILDERS`` row of their own) -- see _CONVEX_MEMBER_KEYS for the member-level
#: bookkeeping (debit partition, CAR-fitness exclusion) those two still need.
_CONVEX_OPTION_STRATEGIES = {"O_CONVEX"}

#: O_CONVEX's two members. Not launchable directly; still need their OWN entries wherever a
#: set is keyed off ``set(_OPTION_STRATS)`` (the debit/credit partition, the CAR-fitness
#: exclusion, the fixed-delta-method pin) because that is where ``_OPTION_STRATS`` actually
#: puts them -- the group key "O_CONVEX" itself has no row there at all (O_WHEEL's same shape).
_CONVEX_MEMBER_KEYS = {"O_CONVEXC", "O_CONVEXP"}

#: Grid-2 keys whose strike selection is FIXED to ``delta`` (amendment 1). O_CONVEX's two
#: MEMBERS (the separate convex-harvest grid, plan Task 13) are included -- they fix the method
#: for the identical reason grid 2's keys do; the group keys "O_CONVEX"/"O_LEAP" themselves
#: have no row to fix. O_ERN JOINED ON 2026-09-02 (plan Task 14b item 5): it was the documented
#: exception only because ``open_strangle`` could not read a strike method; now that it can,
#: the row states design §2's band in the unit the design states it in. Its straddle arm still
#: ignores the parameter -- ATM is not a parameterised strike -- which is a conditional domain,
#: the same shape the percent band had.
_FIXED_DELTA_METHOD_STRATEGIES = ({"O_CBS", "O_PBS", "O_ERN", "O_PMCC"}
                                  | _LEAP_MEMBER_KEYS | _CONVEX_MEMBER_KEYS)

#: Grid-2 keys the design gates behind LATER machinery, with the reason. ``O_PMCC`` and
#: ``O_CAL`` are two-EXPIRY structures, and the codebase refuses those at three independent,
#: test-pinned sites (``submit_option_order``'s single-expiry guard, ``option_lifecycle._dte``,
#: ``DaysToExpiryCondition``) because ``Transaction.expiry`` is a single value. Running them
#: before the per-leg-expiry work lands would not produce a thin result -- it would produce no
#: result at all, or a mis-stamped one. Refused LOUDLY at command entry, the same discipline
#: ``_UNDEFINED_RISK_MEMBERS`` gets: never silently skipped, never silently run.
#: ``O_PMCC`` LEFT THIS TABLE ON 2026-09-02 (plan Task 6). All three refusals it was gated
#: behind now answer for a declared two-expiry structure: the submit guard admits exactly two
#: expiries for a strategy in ``option_expiry.MULTI_EXPIRY_OPTION_STRATEGIES`` (and, for the
#: close and the roll, resolves that declaration from the TRANSACTION), and the two DTE readers
#: name the leg they read -- ``option_lifecycle`` the SHORT (roll window), ``DaysToExpiryCondition``
#: the LONG (roll floor). ``O_CAL`` stays: design §2 gates it behind PMCC proving this same
#: machinery in a real run, and it is one line away -- add "calendar_spread" to
#: MULTI_EXPIRY_OPTION_STRATEGIES and a row to _OPTION_STRATS.
_PHASE_GATED_OPTION_STRATEGIES = {
    "O_CAL": ("ATM calendar; design 2026-08-31 §2 gates it behind PMCC proving the same "
              "two-expiry lifecycle in this matrix (plan Task 14)"),
}


def _refuse_phase_gated_strategy(command: str, strategy_keys) -> None:
    """Loud refusal for an EXPLICIT request to run a PHASE-GATED grid-2 key.

    Mirrors ``_refuse_unbounded_strategy_request`` exactly (one bad key exits the whole
    command) for the same reason: a quietly thinner grid hides the decision.
    """
    bad = sorted(set(strategy_keys or ()) & set(_PHASE_GATED_OPTION_STRATEGIES))
    if bad:
        detail = "; ".join(f"{k}: {_PHASE_GATED_OPTION_STRATEGIES[k]}" for k in bad)
        sys.exit(
            f"ba2-test {command}: {', '.join(bad)} is PHASE-GATED and has no gene table yet "
            f"({detail}). See docs/superpowers/plans/"
            f"2026-08-31-options-grid2-convex-earnings-impl.md (Tasks 6-PRE / 6 / 14) and "
            f"docs/superpowers/specs/2026-08-31-leaps-grid-design.md §3-§4. Admitting it to a "
            f"run is a reviewed change to _PHASE_GATED_OPTION_STRATEGIES' consumers, not a "
            f"flag.")


def _build_strategy_phase_gated(kind: str):
    """Strategy builder for a phase-gated key: it refuses, always.

    Registered in ``_STRATEGY_BUILDERS`` so ``--strategy O_PMCC`` is a KNOWN key argparse
    accepts and the operator gets the reason above rather than argparse's generic
    "invalid choice" -- and so any future caller that reaches the builders directly, past the
    command-entry refusal, still cannot build one.
    """
    _refuse_phase_gated_strategy("optimize", [kind])
    raise RuntimeError(f"{kind} is phase-gated")  # unreachable: the line above exits


# Entry gate per pure-option strategy. THE VALUE IS A DIRECTION WORD for every directional
# member -- "bullish"/"bearish" name which way the expert must be leaning, NOT a field: since
# 2026-09-19 those members gate on the NUMERIC ``rec_direction`` leaf and the word is mapped
# to the leaf's authored MODE through ``_ENTRY_GATE_MODE`` below. Only the non-directional
# members (``_NEUTRAL_ENTRY_MEMBERS``) still hold a flag FIELD NAME here, because
# "== HOLD" is not an ordering and cannot be said with off/below/above.
#
# Every original O_* key fires on the expert's BULLISH signal (including O_VERT — a bearish
# STRUCTURE opened on a bullish signal as a hedge-shaped premium play, the original grid
# semantics, kept unchanged). O_LP and O_BEARCS (both bearish structures) are the true
# bearish-signal entries. O_STRD/O_STRG (non-directional vol plays) keep the "bullish"
# default here too, but the direction is a MODE gene in _option_entry_rule, so the GA can
# turn direction-gating off entirely -- or FLIP it, which the old flag leaf could not do.
_OPTION_ENTRY_GATE = {k: "bullish" for k in _OPTION_STRATS}
_OPTION_ENTRY_GATE["O_LP"] = "bearish"
_OPTION_ENTRY_GATE["O_BEARCS"] = "bearish"
# NON-DIRECTIONAL members (2026-09-19): a straddle, a strangle and an iron condor are bets on
# the size of the move, not its sign, so gating them on the expert's BULLISH flag was a
# category error inherited from the "every original key is bullish" default. They now gate on
# the NEUTRAL reading -- `current_rating_neutral` is the HOLD bucket
# (CurrentRatingNeutralCondition: recommended_action == OrderRecommendation.HOLD), which is
# the expert saying "no directional view", i.e. exactly the precondition for a no-movement
# structure. Measured supply on the stage-1 universe (97 large caps, 313 Mondays, 2020-2025):
# BUY 78.5%, HOLD 15.6%, SELL 2.3% -- so HOLD is ~7x the sell signal and is a real, tradeable
# population rather than the 11-symbol rump that makes the bearish arms untestable.
# STILL toggle_optimize=True like every other signal leaf, so the GA can drop the direction
# filter entirely and let the structure fire on any reading; this widens the search space, it
# does not impose a thesis. See also _low_confidence_gate, the other half of the pair.
_NEUTRAL_ENTRY_MEMBERS = {"O_STRD", "O_STRG", "O_IC"}
for _neutral_kind in sorted(_NEUTRAL_ENTRY_MEMBERS):
    if _neutral_kind in _OPTION_ENTRY_GATE:
        _OPTION_ENTRY_GATE[_neutral_kind] = "current_rating_neutral"
# GRID 2: O_LEAPP is the grid's only bearish long-dated arm (design §2, "the bearish twin"),
# so it gates on the expert's SELL signal exactly as O_LP does. O_LEAPC is bullish; O_CBS
# (upside convexity) is bullish; O_PBS is the crash hedge and is the family's other bearish
# structure. O_ERN is non-directional and keeps the "bullish" default like O_STRD/O_STRG --
# that leaf carries the direction MODE gene in _option_entry_rule, so the GA can drop the
# direction gate entirely (mode ``off``) and let the straddle fire on either signal, which is
# what a vol bet wants -- or flip it to the SELL side if that scores better.
_OPTION_ENTRY_GATE["O_LEAPP"] = "bearish"
_OPTION_ENTRY_GATE["O_PBS"] = "bearish"
# CONVEX-HARVEST GRID (plan Task 13): O_CONVEXP is the put/tail-hedge arm of the O_CONVEX
# group, so it gates on the expert's SELL signal exactly as O_LP/O_LEAPP do. O_CONVEXC keeps
# the "bullish" default like every call arm above.
_OPTION_ENTRY_GATE["O_CONVEXP"] = "bearish"

# Direction word -> the numeric leaf's AUTHORED mode (design 2026-09-19). ``rec_direction`` is
# the expert's grade centred on HOLD (SELL -2 .. BUY +2), so against the pinned threshold 0
# ``above`` (``> 0``) IS the old ``bullish`` flag and ``below`` (``< 0``) IS the old
# ``bearish`` one -- the authored default therefore reproduces today's behaviour exactly. What
# is NEW is that the mode is a GENE with three choices (off/below/above), so the GA can also
# pick the OPPOSITE direction: a long call entered on a SELL signal, the contrarian arm that
# was unreachable while the field itself was hard-coded. It costs nothing: ConditionLeaf
# forbids ``mode_optimize`` beside ``toggle_optimize`` (the ``off`` choice already removes the
# leaf), so the one ``cond:<id>:mode`` gene REPLACES the one ``cond:<id>:enabled`` gene the
# flag leaf used to emit.
_ENTRY_GATE_MODE = {"bullish": "above", "bearish": "below"}
#: The authored operator each mode means on a leaf whose threshold is 0.
_ENTRY_GATE_OP = {"above": ">", "below": "<"}
_undirected = sorted(k for k, v in _OPTION_ENTRY_GATE.items()
                     if k not in _NEUTRAL_ENTRY_MEMBERS and v not in _ENTRY_GATE_MODE)
if _undirected:
    raise RuntimeError(
        f"_OPTION_ENTRY_GATE holds no direction word for directional member(s) {_undirected}: "
        f"a member that is not in _NEUTRAL_ENTRY_MEMBERS must map to one of "
        f"{sorted(_ENTRY_GATE_MODE)}")

# FULL-NOTIONAL structures: those whose per-contract buying-power reserve scales with the
# STRIKE (cash-secured / un-netted naked notional) rather than with a defined-risk spread
# width or a Reg-T margin bracket. On this large-cap universe at the grid's $20k capital they
# cannot open at all on the expensive names, and eat the account on the mid-priced ones.
# Measured per-contract reserve (option_reserve_required, 2026-07-25) vs $20,000:
#
#     structure           spot 40   spot 100   spot 200   spot 320
#     cash_secured_put      3,600      9,000     18,000    28,800  <- over the whole account
#     jade_lizard           3,760      9,400     18,800    30,080  <- over the whole account
#     put_ratio_spread      3,580      8,950     17,900    28,640  <- over the whole account
#     ---- vs the affordable ones ----
#     short_strangle          400      1,000      2,000      3,200
#     short_straddle          800      2,000      4,000      6,400
#     bear_call_spread        160        400        800      1,280
#     bull_put_spread         160        400        800      1,280
#     iron_condor             160        400        800      1,280
#
# That is why v8's OS2/OS3 only ever traded the cheapest underlyings (BAC $41, INTC $35) and
# died out after a handful of positions. They stay defined in _OPTION_STRATS and remain
# runnable as EXPLICIT single-strategy jobs (`--strategies O_CSP`) for a larger-capital run;
# they are only excluded from the DEFAULT grouped search at $20k. Re-add them here (or raise
# --initial-capital to ~$100k) to search them again.
_FULL_NOTIONAL_OPTION_KINDS = {"O_CSP", "O_JL", "O_RS"}

# Members whose worst case is UNBOUNDED -- ``option_payoff.max_loss`` has no number for them,
# so the submit path stamps no ``max_loss_per_contract`` and ``loss_pct_of_max_loss`` has no
# denominator: the ``opt_sl_ml`` exit rule is never emitted for a strategy built solely of
# these (design 2026-08-29 S6).
#
# THE PREDICATE IS THE MEASURED PAYOFF, NOT "is this a naked short" (the corrected S6 rule,
# 2026-08-30): only a net-uncovered short CALL is genuinely unbounded, because only the
# upside is infinite. Concretely, per structure:
#   * O_SSTG / O_SSTD -- a short call no other leg of the order covers: UNBOUNDED. In here.
#   * O_CSP -- a naked short PUT is bounded below at (strike - credit) x 100, the underlying
#     stopping at zero: MEASURED, stamped, carries the rule. (The pre-correction design table
#     called this unbounded; packages/common/tests/test_max_loss_persisted_at_submit.py pins
#     the corrected behaviour at the stamping seam.)
#   * O_JL -- its short call is covered by the long wing, its short put bounded at zero:
#     MEASURED (worst of the two sides).
#   * O_RS -- all puts (1x2): bounded at an underlying of zero: MEASURED.
#   * everything else is a debit or defined-risk structure: MEASURED trivially.
#
# TWO CONSUMERS, ONE DEFINITION -- deliberately, so "what counts as unbounded" can never
# drift between them:
#   1. the ``opt_sl_ml`` emission gate in ``_option_exit_rules`` (design 2026-08-29 S6).
#      That half is the strategy-level APPLICABILITY gate only -- the safety mechanism is
#      Task 8's absence rule (no stamp => the condition can never fire), which is also what
#      keeps it inert on the wheel's covered-call legs: a CC's cover is held stock OUTSIDE
#      the order, and the stamp is measured from the order's OWN legs, so a CC stamps
#      nothing. (2026-08-31 briefly made it stamp (spot - credit) x 100; review finding M3,
#      2026-09-01, reversed that -- an option-legs-only numerator over a stock-inclusive
#      denominator is not a ratio of anything. The verified cover still reaches the option
#      RM's admission, which asks what the WHOLE position commits.)
#   2. the grouped-search filter over ``_OPTION_GROUPS_ALL`` below (operator decision
#      2026-08-31, AskUserQuestion: "Only truly unbounded"): these members LEAVE the
#      SEARCHED set entirely, the same way ``_FULL_NOTIONAL_OPTION_KINDS`` already filters
#      it. An explicit single-strategy request (--strategy/--strategies O_SSTG or O_SSTD)
#      refuses loudly in the optimize commands -- never silently runs, never silently
#      skips. The structures stay fully SUPPORTED in code (builders, reserve math,
#      settlement, tests untouched) -- only what the grid searches shrinks.
_UNDEFINED_RISK_MEMBERS = {"O_SSTG", "O_SSTD"}


def _refuse_unbounded_strategy_request(command: str, strategy_keys) -> None:
    """Loud refusal for an EXPLICIT request to run an unbounded-risk single (consumer 2
    above). Never silently runs, never silently skips: one bad key exits the whole
    command so the operator sees the decision rather than a quietly thinner grid."""
    bad = sorted(set(strategy_keys or ()) & _UNDEFINED_RISK_MEMBERS)
    if bad:
        sys.exit(
            f"ba2-test {command}: {', '.join(bad)} left the SEARCHED set on 2026-08-31 "
            f"(operator decision, AskUserQuestion: 'Only truly unbounded'): a net-uncovered "
            f"short call has UNBOUNDED risk (_UNDEFINED_RISK_MEMBERS). The builders and "
            f"reserve math remain fully supported in code; re-admitting the structures to a "
            f"run is a reviewed change to _UNDEFINED_RISK_MEMBERS' consumers, not a flag.")


# GROUPED option strategies: ONE optimize job searching a FAMILY of similar structures.
# Each member becomes its own toggleable entry TradeRule (entry:<member>-entry:enabled gene)
# carrying its own option action + option_* genes, so the GA can turn structures on/off and
# tune each independently — top-5 individuals can land on DIFFERENT structures, giving the
# saved top-N variety instead of 5 near-clones of one structure.
#
# The FULL taxonomy lives here; the affordability filter below derives what actually gets
# searched, so the two can never drift apart.
_OPTION_GROUPS_ALL = {
    "OS1": ["O_LC", "O_LP", "O_VERT", "O_BF", "O_BULLCS"],  # directional DEBIT (long premium / defined)
    "OS2": ["O_SSTG", "O_SSTD", "O_IC", "O_CSP"],           # neutral CREDIT (short premium)
    # OS3 is the DIRECTIONAL/skewed credit family. O_BULLPS is its (and, after the
    # affordability filter below, the entire searched credit set's) only BULLISH member:
    # without it the sell arm could express bearish (O_BEARCS) and neutral (OS2's O_IC)
    # short premium and nothing else.
    "OS3": ["O_JL", "O_RS", "O_BEARCS", "O_BULLPS"],        # skewed CREDIT (asymmetric short premium)
    "OS4": ["O_STRD", "O_STRG"],                            # volatility DEBIT (non-directional)
    # CONVEX-HARVEST GRID (plan Task 13, operator decision 2026-09-02): O_CONVEXC (bullish ->
    # buy_call) + O_CONVEXP (bearish -> buy_put), the SAME two-member-group shape as every row
    # above, reused rather than a new ``option_structure`` categorical gene. A SEPARATE group
    # from OS1-OS4 -- it belongs to the convex-harvest grid (design §8), not grid 1, and is
    # excluded from _GRID2_OPTION_STRATEGIES/_OPTION_CAR_STRATEGIES accordingly (see
    # _CONVEX_OPTION_STRATEGIES / _CONVEX_MEMBER_KEYS above).
    "O_CONVEX": ["O_CONVEXC", "O_CONVEXP"],
    # GRID 2's long-dated arm (operator decision 2026-09-02): ONE signal-driven key instead of
    # the two separate keys O_LEAPC/O_LEAPP. Identical construction to O_CONVEX directly above
    # -- a bullish arm (buy_call) and a bearish arm (buy_put) as two toggleable entry
    # TradeRules over one shared exit ruleset -- so the GA gets the per-arm ``enabled`` gene for
    # free and can drop either direction in a one-sided regime, and the grid runs one LEAPS job
    # instead of two half-jobs that could never hold both directions at once anyway.
    "O_LEAP": ["O_LEAPC", "O_LEAPP"],
}
_OPTION_GROUPS = {
    key: [m for m in members if m not in _FULL_NOTIONAL_OPTION_KINDS
          and m not in _UNDEFINED_RISK_MEMBERS]     # risk exclusion, 2026-08-31 -- see above
    for key, members in _OPTION_GROUPS_ALL.items()
}
# A group whose every member was filtered out would silently produce a job with no entries
# (and a -1e9 zero-trade sentinel for every trial) — fail loudly at import instead.
_empty_groups = [k for k, v in _OPTION_GROUPS.items() if not v]
if _empty_groups:
    raise RuntimeError(
        f"_OPTION_GROUPS {_empty_groups} have no searchable members left after excluding "
        f"{sorted(_FULL_NOTIONAL_OPTION_KINDS)} (affordability) and "
        f"{sorted(_UNDEFINED_RISK_MEMBERS)} (unbounded risk, 2026-08-31); drop the group "
        f"or relax an exclusion.")

# Pure-option strategy keys (entry is the option action; no equity leg). O_CC/O_STK are equity.
#
# ``O_WHEEL`` is listed EXPLICITLY because it is a COMPOSITE: it has no ``_OPTION_STRATS`` row of
# its own (it reuses O_CSP's entry wholesale — see ``_build_strategy_wheel``), so the derived
# ``set(_OPTION_STRATS)`` cannot find it. It is nonetheless pure-option in every sense the two
# consumers of this set care about, and both would be WRONG if it were classed with the
# equity-entry overlays:
#
#   * ``_resolve_fitness`` — the wheel's book is an option book, and calmar/sharpe on an option
#     book rewards barely-trading low-drawdown configs (the v6 OS evidence in that docstring).
#   * ``_assert_option_window_excludes_holdout`` — the wheel reads the options cache, so a
#     window running into 2026 spends the reserved walk-forward set exactly as OS1 would.
#
# Nothing indexes ``_OPTION_STRATS[kind]`` off this set (checked: the only two readers are the
# two above), so a member with no row is safe here.
#
# ``O_STYLE`` (stage 2, plan 2026-09-25 Task 7) is the SPEC-DRIVEN style key: one expert built from
# a style spec's members (``_build_strategy_style``). Pure-option for every reader of this set --
# its book is an option book (option fitness, the holdout rail, market conditions) even when a
# member enters through a stock buy (O_CC / O_PP, routed per entry since revision E1). It is NOT a
# ``_OPTION_GROUPS`` key: style groups come from the spec, never from that table.
_STYLE_KEY = "O_STYLE"
_PURE_OPTION_STRATEGIES = set(_OPTION_STRATS) | set(_OPTION_GROUPS) | {"O_WHEEL", _STYLE_KEY}
# All launcher option/equity strategy keys handled by the option builders.
_OPTION_STRATEGY_KEYS = _PURE_OPTION_STRATEGIES | {"O_CC", "O_PP", "O_STK"}


# ==============================================================================================
# BEFORE YOU LAUNCH AN OPTION GRID — READ THIS
# ==============================================================================================
#
# Four preconditions, as of 2026-08-27. One will stop a run dead, one will let it run and
# waste the compute, the third is now CLOSED and recorded so nobody re-opens it, and the fourth
# blocks nothing today — it blocks COMPARING today's run against one launched after phase 3.
# None is a defect in this file — they are the ragged edges left by the option work of
# 2026-08-25/27, recorded here because this is where somebody stands when they decide to press
# go.
#
# 1. THE BACKTEST READS AN ALPACA STORE, SO 2023 IS STILL REFUSED.  ** BLOCKING **
#    The floor is no longer global: `ba2_providers.options.options_history_floor` answers PER
#    VENDOR (Alpaca 2024-01-18 measured; dxfeed/TastyTrade 2022-10-01, env-overridable), and
#    `daily_backtest_handler.validate_options_window` consults the floor of the vendor serving
#    the store the run actually reads. That much is fixed.
#
#    UPDATED 2026-08-28 — THE PARQUET STORE IS NOW READABLE BY THE BACKTEST, BUT YOU MUST ASK
#    FOR IT. There are two readers behind one seam (`backtest/options_store.py`):
#
#      * `sqlite` (THE DEFAULT) -> `HistoricalOptionsProvider` over the Alpaca-built
#        `OptionsHistoryCache`. Vendor `alpaca`, floor 2024-01-18. Every backtest number on
#        record came from here, and it stays the default for exactly that reason.
#      * `parquet` -> `ParquetOptionsProvider` over `CACHE_FOLDER/TastyTradeOptionsProvider/`.
#        Vendor `tastytrade`, floor 2022-10-01.
#
#    A pure-option job over the 2023-01-01 window below therefore STILL raises unless the run
#    selects the parquet store — set `options_store: "parquet"` on the backtest block (it is
#    forwarded per trial by `strategy_optimization_handler._build_daily_trial_config`), or
#    export `BACKTEST_OPTIONS_STORE=parquet` for the whole job. Check the tree covers the
#    window first: locally it holds 686 underlyings over 2023-01-03..2023-03-31 ONLY, so a
#    2023-01-01..2025-12-31 grid would read an empty store for 33 of its 36 months.
#    A run still cannot span two vendors: one reader is built, and
#    `backtest_options_provider()` answers for that one.
#
#    Do NOT instead lower the Alpaca number: the sqlite cache holds 0 bars before 2024-01-18,
#    its earliest bar is 2024-02-01, and it carries a SINGLE chain snapshot (2024-02-01) — not
#    the three this note used to name, and the file is 4.12 GB, not 10.9. Cite
#    `option_selector._publishes_spread` for the store's measured shape; it is the one
#    re-verified record and every other count in this file defers to it. What matters here is
#    unchanged: there is no 2023 in it, and a floor that lies produces a backtest that trades
#    on nothing and reports it as a result — strictly worse than this refusal.
#
#    (Noted in passing: even Alpaca's 2024-01-18 is ~2 weeks optimistic against that store,
#    whose only chain snapshot is 2024-02-01. A vendor floor bounds what COULD have been
#    fetched, not what was.)
#
# 2. THE GREEKS ARE IN BOTH STORES.  ** WITHDRAWN — this was a ** WASTES THE RUN ** banner
#    standing on a measurement that was never true of the file it named. **
#    `iv_rank` and `iv_to_realized_vol` became live genes on 2026-08-26 (OPT-C1, OPT-C3). Both
#    fail CLOSED when implied volatility cannot be measured, and this note used to say that was
#    the normal case: "the current option cache carries no greeks at all, so `get_atm_iv`
#    returns None on every bar", therefore ~75% of every generation scores the zero-trade
#    sentinel. THAT PREMISE IS FALSE. On the sqlite store `option_bar` carries iv and the four
#    greeks on 17,185,281 of 19,484,995 rows (88.2%, all 101 underlyings), and
#    `option_chain` on 663,111 of 1,440,782 (46.0%, 98 of 101) — see
#    `option_selector._publishes_spread`, the single re-verified record. `_compute_atm_iv`
#    reads the BAR, so `get_atm_iv` returns a number on the overwhelming majority of them.
#    On the parquet store it returns a number too, by a different route: the greeks are
#    Black-Scholes-inverted per bar at read time (`option_greeks.compute_iv_and_greeks`, the
#    same function that filled the sqlite store's) rather than baked in at build time.
#    THE OPERATOR ACTION IS THEREFORE NIL — neither store needs waiting on, and no store
#    choice can be justified by "the other one has no greeks". Pick the store on the WINDOW
#    it can serve (precondition 1), which is the only axis that actually separates them.
#    Still true, and the part worth keeping: `_compute_atm_iv` no longer falls back to the
#    frozen chain-snapshot row (2026-08-26), so a contract with no bar on or before the clock
#    honestly supplies None instead of an IV inverted from a future price. That removes a
#    lookahead. It removes no data that the bars did not already carry.
#
#    RELATED, AND IT WILL BITE THE LONG TERMS SPECIFICALLY: `fetch_options._EXPIRY_TAIL_DAYS`
#    is 60, so the cache only holds contracts expiring within 60 days of the run's END date.
#    From a bar at date `d` the largest DTE any chain can contain is `run_end + 60 - d`. Once
#    `OptionTerm` becomes a gene (phase 5) with HARD windows and no widening, THREE_MONTHS
#    (76-149), SIX_MONTHS (150-269) and LEAPS (270-1095) therefore refuse outright near the end
#    of every run, and LEAPS is unusable in any run shorter than about fifteen months. The GA
#    would learn "LEAPS is bad" for a data-availability reason with no economic content. Either
#    raise the tail before searching terms, or restrict the term gene's choice set to what the
#    fetch window can actually serve.
#
# 3. THE ARC RICHNESS GATE IS ENFORCED AND SEARCHED.  ** CLOSED 2026-08-26 **
#    All eight credit builders in `ba2_common.core.TradeActions` now call
#    `_refuse_if_arc_below_floor` beside their `net_credit <= 0` check, so a credit structure
#    is no longer admitted on a positive credit alone, and an UNMEASURABLE return on
#    collateral refuses rather than passes. `option_min_arc` is a searched gene per credit
#    structure (`_OPTION_ARC_BANDS` below), banded by collateral family because ARC's
#    denominator comes from the structure's own reserve branch.
#    Two things to know before reading the results: the bands are DERIVED from the reserve
#    arithmetic, not measured against a realised ARC distribution (there has been no option
#    grid to measure), so re-centre the ceilings after the first run; and the gate is a no-op
#    for every debit structure and for O_CC/O_PP, which post no collateral.
#
# 4. THE SIZING GENES ARE ABOUT TO CHANGE HANDS, AND THAT MAKES OLD RESULTS INCOMPARABLE.
#    ** NOT BLOCKING TODAY; BLOCKING FOR ANY CROSS-PHASE COMPARISON **
#    `option_sizing`, `option_min_arc` and the strike-method genes are consumed by exactly one
#    thing: the entry action's own sizing tail. Until 2026-08-27 that tail was `_size` /
#    `_size_by_reserve` inlined at the bottom of each `_build_and_submit`. Phase 2a (landed
#    2026-08-27) split the 7 premium-sized builders into a `_resolve()` that prices the
#    structure and a shared `_size_and_submit` that sizes it, folding both sizers into a single
#    `_size_by_cost` = `floor(budget / cost_per_contract)`, which is what each already computed.
#    Grids run before and after that split ARE comparable. Phase 3 is where that stops being
#    true: sizing moves to an option risk manager that triages several structures against
#    ONE budget, and `option_sizing` stops meaning "this structure's share of equity" and starts
#    meaning "this structure's CAP within a shared per-instrument budget". Same name, different
#    quantity. A grid run across THAT boundary is comparing two different experiments.
#
#    There are three sizing families, not one, which is why the split lands in three parts:
#    7 builders size off premium (`_size`, converted in 2a), 8 off collateral
#    (`_size_by_reserve`, phase 2b), and 2 — covered call and protective put — size off HELD
#    SHARES and ignore `option_sizing` entirely (phase 2c). Any conclusion drawn about
#    `option_sizing` from an O_CC or O_PP arm is a conclusion about a gene that arm never read.
#
#    Also recorded here because this is where somebody stands when they press go: option entry
#    actions are reached from FOUR paths — the enter_market ruleset, the open-positions overlay
#    ruleset, the unified TradeRule entry path, and the PremiumSeller bypass expert, which opens
#    option positions with no TradeAction and no risk manager at all (its only rails are
#    `_within_rails` / `_book_totals`). A grid arm using PremiumSeller is not exercising any of
#    the option RM work.
#    [2026-08-31: the fourth path is GONE — PremiumSeller was deleted (option-model plan Task 12,
#    operator decision); every option entry now goes through a path the option RM covers.]
#
# CLOSED 2026-08-26: `_option_consistent_annual_return` -- the DEFAULT fitness for pure-option
# grids -- now takes its trade frequency from `_trades_per_year` (STRUCTURES) instead of
# `avg_trades_per_year` (LEGS), the substitution Track C already applied to CAR. Three iron
# condors a year no longer clears the 12/yr disqualification floor, and the ramp is measured in
# bets rather than legs. If you are comparing against results banked before this date, note
# that thin multi-leg genomes ranked higher then than they will now. The equity metric is
# unchanged (the 798-literal frozen corpus is green), and a drift guard now refuses any read of
# `avg_trades_per_year` outside `_trades_per_year`.
#
# CLOSED 2026-08-26: `options_provider._compute_atm_iv` no longer falls back to the
# chain-snapshot row (OPT-C8). That row's IV had no as-of guarantee and, in the case where the
# fallback actually fired, was inverted from a future price by construction — which mattered
# more once iv_rank became a searched gene. It now reads only the as-of-clamped bar and
# returns None otherwise. See precondition 2: this makes the missing greeks MORE visible, not
# less, which is the point.
#
# ==============================================================================================


# --- the 2026 walk-forward holdout ----------------------------------------------------------
#
# The option grid searches 2023-01-01 .. 2025-12-31. 2026 is RESERVED: walk-forward validation
# on it is a separate exercise, and it is only worth anything if the search never saw the data.
# A grid run that quietly extends past the boundary spends the answer key on the exam.
#
# This is a RAIL, not a setting. There is no flag to switch it off: the walk-forward exercise
# will move this constant deliberately, as a reviewed change, rather than as an argument
# someone can paste into a shell script and forget.
#
# Scoped to PURE-OPTION jobs. Non-option backtests are running against 2026 windows right now
# and must not be disturbed by an option-grid policy.
#
# NOTE the interaction with precondition 1 above: this rail guards the END of the window, and
# the history floor guards the START. They currently disagree about whether 2023 exists. The
# rail is right; the disagreement is what needs resolving.
_OPTION_HOLDOUT_START = _date(2026, 1, 1)


def _assert_option_window_excludes_holdout(strat_kinds, end) -> None:
    """Refuse a pure-option optimize job whose window reaches into the reserved 2026 holdout."""
    option_kinds = sorted(set(strat_kinds) & _PURE_OPTION_STRATEGIES)
    if not option_kinds:
        return
    try:
        last = _date.fromisoformat(str(end)[:10])
    except (TypeError, ValueError):
        sys.exit(f"ba2-test: --end {end!r} is not an ISO date")
    if last >= _OPTION_HOLDOUT_START:
        sys.exit(
            f"ba2-test: --end {last.isoformat()} reaches into the reserved walk-forward "
            f"holdout (everything from {_OPTION_HOLDOUT_START.isoformat()}). The option grid "
            f"must stop at {(_OPTION_HOLDOUT_START - _timedelta(days=1)).isoformat()} or the "
            f"validation set is spent on the search. Affected strategies: "
            f"{', '.join(option_kinds)}. If you are deliberately running the walk-forward "
            f"exercise, move _OPTION_HOLDOUT_START in ba2test_launcher.py as a reviewed "
            f"change -- there is no flag for this.")


# F4(b) (option-program-review-findings.md, 2026-08-30): O_CC/O_PP now join _resolve_fitness's
# option-metric branch. They are excluded from _PURE_OPTION_STRATEGIES on purpose (they are NOT
# a row in _OPTION_STRATS/_OPTION_GROUPS, and the two REAL consumers of that set -- the holdout
# rail and the set itself -- must not change), so this is a SEPARATE derived set, scoped to
# _resolve_fitness alone.
#
# WHY THE SWITCH IS SAFE (investigated, not assumed -- the review flagged this as a risk to
# check, not a known-good change): _trades_per_year's "structures, not legs" accounting
# (_structure_count) only COLLAPSES multiple option legs that share one transaction_id into a
# single bet -- built for multi-leg combos (iron condor, strangle, vertical...) where the raw
# leg count triple- or quadruple-counts one bet. O_CC/O_PP write exactly ONE option leg per
# overlay event (one short call, one long put), so there is nothing to collapse -- the
# structures-per-year number these two produce is the same, uninflated per-event rate a plain
# leg count would give. The equity entry itself is never folded into an option leg's count
# either way (_structure_count's own equity carve-out, documented there against
# under-counting), so it is measured too. No trade-counting defect blocks the switch.
#
# O_STK (the plain-equity BASELINE control) stays OUT: it has no option leg and must remain
# comparable to S2 and to every prior O_STK run (see _rm_opt_for's docstring for the same
# carve-out reasoning on a different knob) -- widening the fitness in the name of the option
# arms would corrupt the control the option arms are measured against.
# O_CONVEX (AND ITS TWO MEMBERS) ARE EXCLUDED HERE, EXPLICITLY (plan Task 13). "O_CONVEX" is a
# member of ``_PURE_OPTION_STRATEGIES`` via ``set(_OPTION_GROUPS)``, and "O_CONVEXC"/
# "O_CONVEXP" are members via ``set(_OPTION_STRATS)`` (they have rows there); without this
# subtraction any of the three would join ``_OPTION_CAR_STRATEGIES`` by construction and
# ``_resolve_fitness`` would silently default an unflagged ``--strategy O_CONVEX`` run to
# ``option_consistent_annual_return`` -- the one default the design (§3) says the convex-
# harvest grid must never get. The convex grid has NO implicit default at all (see
# ``_CONVEX_FITNESS`` below): every O_CONVEX job must name ``--fitness option_convex``
# explicitly, and ``_refuse_convex_fitness_mismatch`` enforces it.
_OPTION_CAR_STRATEGIES = ((_PURE_OPTION_STRATEGIES | {"O_CC", "O_PP"})
                          - _CONVEX_OPTION_STRATEGIES - _CONVEX_MEMBER_KEYS)

# The CONVEX-HARVEST fitness (docs/superpowers/specs/2026-08-31-convex-harvest-grid-design.md
# §3, registered in strategy_fitness.py). Ranks a book of cheap far-OTM long-dated tickets on
# its end-of-window total return behind a breadth floor, because the CAR family would teach the
# GA to gut the convexity to fake smoothness. It is SELECTABLE TODAY -- an explicit
# ``--fitness option_convex`` wins over the resolution below, which is how the convex matrix
# will ask for it.
_CONVEX_FITNESS = "option_convex"

# The LONG-HORIZON option-book fitness (owner-approved 2026-11-07, registered in
# strategy_fitness.py). Built for mixed long books (stage-2 O_STYLE "long" styles holding
# O_CBS / O_LEAP / O_PMCC / O_CONVEX), so a style holding a convex member needs NO
# ``convex_fitness_waiver`` under it. Never a default for any kind; an O_CONVEX job still has to
# name ``option_convex`` (the other refusals are unchanged).
_LONG_FITNESS = "option_long"
#: Every option_long variant (strategy_fitness._LONG_DD_BANDS): same metric, own DD band.
_LONG_FITNESSES = frozenset({_LONG_FITNESS, "option_long_dd40_50"})


def _refuse_convex_fitness_mismatch(command: str, strat_kind: str, fitness: str) -> None:
    """Task 13 seam: O_CONVEX and every other strategy score under MUTUALLY EXCLUSIVE fitness
    metrics, and the split must never be silent -- the exact trap the 2026-08-04 CAR-scale
    change taught us never to allow (comparing numbers across two fitness metrics), and design
    §8's whole reason the convex work is a separate grid rather than a matrix row.

    Called AFTER ``_resolve_fitness`` (so an implicit default is checked exactly like an
    explicit ``--fitness``), on the EFFECTIVE fitness -- an O_CONVEX job that took no
    ``--fitness`` at all still has to land on ``option_convex`` to pass, and ``_resolve_fitness``
    never defaults a kind to it (see ``_CONVEX_FITNESS``'s comment), so a bare
    ``--strategy O_CONVEX`` refuses here rather than silently scoring under the equity/CAR
    default.

    Two directions, one function, one message shape per direction (Task 13 text: "REFUSED at
    launch with a message naming the mismatch"):
      * O_CONVEX + anything but ``option_convex`` -- refused.
      * ``option_convex`` + anything but O_CONVEX -- refused (covers every equity AND every
        other option kind; the design ties the metric to exactly one structure).
    """
    is_convex_kind = strat_kind in _CONVEX_OPTION_STRATEGIES
    is_convex_fitness = fitness == _CONVEX_FITNESS
    if strat_kind == _STYLE_KEY and not is_convex_fitness and fitness not in _LONG_FITNESSES:
        # A STYLE holding a convex member scores it under the style's (CAR-family) fitness,
        # the very metric that "teaches the GA to gut the convexity". Open question Q5: refused
        # until the style records who accepted that (``convex_fitness_waiver``). A style under
        # option_convex falls through to the O_CONVEX-only refusal below: the metric is tied to
        # the one structure. option_long (``_LONG_FITNESS``) was designed for mixed long books
        # and passes without a waiver.
        style = _style_active(strat_kind)
        convex = [k for k in _style_member_keys(strat_kind) if k in _CONVEX_OPTION_STRATEGIES]
        if convex and "convex_fitness_waiver" not in style:
            sys.exit(
                f"ba2-test {command}: style {style['name']!r} holds the convex-harvest member(s) "
                f"{convex}, which would be scored under --fitness {fitness!r} -- the CAR family "
                f"rewards smooth equity and would teach the GA to gut the convexity. Open "
                f"question Q5 in {_STYLE_PLAN}: record a convex_fitness_waiver on the style "
                f"(who accepted it, when), drop {convex} from it (run O_CONVEX as its own "
                f"--fitness {_CONVEX_FITNESS} job), or define a mixed objective.")
    if is_convex_kind and not is_convex_fitness:
        sys.exit(
            f"ba2-test {command}: --strategy {strat_kind} (the convex-harvest grid) must run "
            f"under --fitness {_CONVEX_FITNESS}, got {fitness!r}. The option_car family "
            f"rewards smooth equity and would teach the GA to gut the convexity O_CONVEX "
            f"exists to buy (design 2026-08-31-convex-harvest-grid-design.md §3/§8). Pass "
            f"--fitness {_CONVEX_FITNESS} explicitly -- it is never a default.")
    if is_convex_fitness and not is_convex_kind:
        sys.exit(
            f"ba2-test {command}: --fitness {_CONVEX_FITNESS} is O_CONVEX-only, got "
            f"--strategy {strat_kind!r}. {_CONVEX_FITNESS} ranks uncapped end-of-window "
            f"return behind a breadth floor tuned for a lottery-ticket book -- scoring any "
            f"other structure with it would silently cross the option_car grid and the "
            f"convex-harvest grid (design §8), the exact trap the 2026-08-04 CAR-scale "
            f"change taught us never to allow. Use --strategy O_CONVEX, or drop "
            f"--fitness {_CONVEX_FITNESS}.")


def _resolve_fitness(cli_fitness: str | None, strat_kind: str, stock_default: str) -> str:
    """Effective fitness metric for an optimize job. An explicit --fitness always wins.
    Otherwise every option-bearing kind (O_* pure-option kinds, the OS1-OS4 groups, and the
    equity-entry overlays O_CC/O_PP -- everything in ``_OPTION_CAR_STRATEGIES``) defaults to
    ``option_consistent_annual_return`` — the option-specific variant of the ~30%/yr goal
    metric (annualized return x drawdown guard x worst-year/mean-year consistency x
    trade-frequency gate). Calmar/sharpe on option books rewards barely-trading low-drawdown
    configs (v6 OS runs on calmar: 2-27 trades, TR 3.6-18%). Only the plain-equity control
    ``O_STK`` keeps the command's historical default (``stock_default``) so its role as the
    fixed baseline the option arms are measured against is untouched.

    WHY A SEPARATE METRIC RATHER THAN A FLAG INSIDE ``consistent_annual_return``. There are
    non-option backtests running against the equity metric right now, and their scores must
    not move. A metric that is not SELECTED is never called; a flag inside a shared metric has
    to be read correctly on every path, and can be read wrongly. So the option grid points at
    its own metric and ``_consistent_annual_return`` is left bit-for-bit alone.

    ``option_consistent_annual_return`` (aliases ``option_car`` / ``ocar``) is registered in
    ``strategy_fitness.py`` on the ``option-fitness`` branch; this returns its NAME, and
    ``compute_fitness`` resolves it once that branch is merged.

    ``option_convex`` (``_CONVEX_FITNESS``) is NOT a default for any kind: the convex-harvest
    grid names it explicitly, and the ``cli_fitness`` short-circuit above is what carries it.
    See ``_refuse_convex_fitness_mismatch`` for the Task-13 mutual-refusal seam.

    ``option_long`` (``_LONG_FITNESS``, 2026-11-07) is likewise NOT a default for any kind; an
    explicit ``--fitness option_long`` is carried by the ``cli_fitness`` short-circuit above.

    ``option_car_over_risk`` (2026-09-17, registered in ``strategy_fitness.py``) is likewise
    NOT a default for any kind, and deliberately so: it is the ~50%/yr-WITH-drawdown-tolerance
    objective, a DIFFERENT objective from the ~30%/yr goal metric rather than a rescaling of
    it, and it ranks a 50%/30% genome ABOVE a 25%/10% one where the default ranks them the
    other way round. Switching the default would silently re-rank every option grid resumed
    under it. A run that wants it names it, and its scores never share a table with an
    ``option_car`` score.

    ``option_car_target`` (2026-09-17, registered in ``strategy_fitness.py``) is the THIRD
    option objective and, for the same reason, NOT a default for any kind either. It is the
    operator's stated target stated as a target: CAR > 35%/yr AND CAR > drawdown, as two soft
    ramps (``min(CAR/35,1) x min(CAR/DD,1)``) past which neither term pays anything, plus the
    same ``(40/dd)^1.5`` high-drawdown penalty. It is the only one of the three that prices the
    CAR/DD RATIO at all -- ``option_car_over_risk`` divides by sqrt(dd) and therefore scores a
    40%/40% genome and a 20%/10% one identically. Its scores are not comparable with either
    other option metric's, so a run that changes to it needs its own ``--name-suffix``: job
    names are the resume key.
    """
    if cli_fitness:
        return cli_fitness
    return ("option_consistent_annual_return" if strat_kind in _OPTION_CAR_STRATEGIES
            else stock_default)


# Minimum DAILY TRADED VOLUME a contract must show to be SELECTABLE (2026-07-25).
#
# NOT a strategy parameter and deliberately NOT GA-searchable -- it is a TRADABILITY floor, the
# same category as option_selector._MIN_TRADEABLE_PREMIUM. Exposed to the GA it would simply be
# driven to 0, because relaxing it unlocks fills the backtest will happily model and the market
# would never give.
#
# Why 25: the fill engine independently caps an order at _OPTION_FILL_MAX_VOLUME_PARTICIPATION
# (10%) of the bar's volume, so a contract must trade >= 10x the order size for the order to
# fill at all. At $20k with defined-risk structures orders run 1-3 contracts, so ~25 is the
# floor at which a 2-3 lot is fillable. Measured over 13.7M cached bars the distribution is
# p10=1, p25=3, p50=14, p75=71, p90=319 contracts/day -- i.e. this rejects roughly the bottom
# half of the chain, which is exactly the half the engine could not have filled anyway.
_OPTION_MIN_VOLUME_DEFAULT = 25
# Set from --option-min-volume at command entry; module-level because _option_entry_action_for
# is called deep in the strategy builders, far from the parsed args.
_OPTION_MIN_VOLUME = _OPTION_MIN_VOLUME_DEFAULT

# Default cap on the UNDERLYING price for the gate-only screener entry gate
# (--screener-gate-store): the options grid runs at $20k, where full-notional structures on
# $100+ underlyings reserve more than the account (see the reserve table above
# _FULL_NOTIONAL_OPTION_KINDS). 100 keeps every grid structure openable on gated names.
_MAX_STOCK_PRICE_DEFAULT = 100.0


def _option_entry_action_for(kind: str) -> dict:
    """The option ENTRY action config for a pure-option strategy key (a fresh copy).

    Injects ``option_min_volume`` (see _OPTION_MIN_VOLUME_DEFAULT). Before 2026-07-25 the
    min_volume gate existed all the way down the stack -- passes_liquidity, the three
    selectors, the action classes, the rule-builder aliases -- but NO caller ever set a value,
    so it was inert and the selector kept handing the fill engine contracts it would reject.
    """
    cfg = dict(_OPTION_STRATS[kind])
    # The 1-contract floor (``option_min_one_contract``) is OFF for every grid job (owner decision
    # 2026-11-09). From 2026-09-24 (plan Task 8) to 2026-11-09 the launcher set it True on every
    # key except O_CONVEX*: a budget that rounded to 0 contracts bought 1 up to the per-instrument
    # cap. Live (8082 inst 3) that let ONE MU bull call spread take 39% of a 5%-sized instrument,
    # 64% of its equity across four floored spreads. A contract the sizing budget cannot afford is
    # now refused, in the backtest and live alike; the wider sizing band (_OPTION_SIZING_BANDS 5.0
    # row, 1-15%) lets the GA choose a bigger size openly instead. Runs launched before this change
    # carried the floor; the shared sizing still honours an explicit ``option_min_one_contract``.
    _apply_option_min_volume(cfg)
    _apply_option_strike_method_gene(cfg)
    _apply_option_sizing_gene(cfg)
    _apply_option_min_arc_gene(cfg)
    _apply_option_entry_cross_gene(cfg)
    _apply_option_selection_weight_genes(cfg, kind)
    return cfg


# --- premium richness as a gene (OPT-C1) ----------------------------------------------------
#
# Credit structures were admitted on `net_credit > 0` alone -- no minimum credit, no
# credit-as-a-fraction-of-width, no return floor. `TradeActions` now consults
# `option_economics.annualized_return_on_collateral` in every credit builder, and this is what
# lets the GA SEARCH the floor rather than inherit somebody's guess at it.
#
# THE BAND IS PER COLLATERAL FAMILY, not shared, because ARC is a ratio whose denominator is
# set by the structure's reserve branch (`OptionsAccountInterface.option_reserve_required`),
# and those branches differ by an order of magnitude. One shared window would be unsatisfiable
# for the full-notional structures and inert for the defined-risk ones -- the OPT-C5 defect
# (a gene whose live domain is set by a different gene), reintroduced deliberately.
#
#   family          collateral / contract              worked example @ 35 DTE (x365/35=10.43)
#   -------------   --------------------------------   --------------------------------------
#   full notional   strike x 100  (also jade lizard's   CSP strike 90, credit 1.00:
#                   put_strike + wing - credit, and       100/9000 x 10.43 = 0.12
#                   the ratio spread's strike-credit)
#   Reg-T naked     ~20% of notional less the OTM      ATM straddle, credit 7.43 on 2,000:
#                   amount, floored at 10%               743/2000 x 10.43 = 3.87
#   defined risk    (width - credit) x 100             5-wide bull put, credit 0.60:
#                                                        60/440 x 10.43 = 1.42
#
# THESE BANDS ARE DERIVED FROM THE RESERVE ARITHMETIC AND A PLAUSIBLE CREDIT, NOT MEASURED --
# there is no option grid to measure against yet (see precondition 1). Re-centre them on the
# realised ARC distribution once one has run; the shape (three families, floor at 0) is what
# should survive, not the ceilings.
#
# 0.0 IS A LEVEL, AND IT IS NOT "OFF". `admits_credit_structure` treats a configured 0.0 as a
# gate that still refuses an UNMEASURABLE ARC, so the bottom of each band is "the credit may be
# arbitrarily thin, but it must be priceable" -- a real, distinct hypothesis for the GA, and
# the natural control arm against the higher levels.
_ARC_FULL_NOTIONAL = (0.0, 0.30, 0.05)
_ARC_REG_T_NAKED = (0.0, 6.0, 1.0)
_ARC_DEFINED_RISK = (0.0, 3.0, 0.5)

#: option ACTION TYPE -> (reserve-table strategy name, ARC band). Only the builders that
#: CONSULT the gate appear. A DEBIT structure posts no collateral, so a floor there would
#: refuse every one of them -- see the ZERO_RESERVE note below.
#:
#: NOT "exactly the RESERVING_STRATEGIES that have a builder" -- that was the rule until
#: 2026-09-01 and is no longer. The exemptions are enumerated in
#: `ba2_common.core.option_economics.ARC_FLOOR_EXEMPT_STRATEGIES`, which
#: `test_option_min_arc_gene.test_the_band_table_covers_every_credit_builder` subtracts:
#: the three pricing aliases (`credit_spread` / `naked_put` / `debit_spread`, no action at
#: all) and the two 1x2 BACKSPREADS, which reserve and have builders but deliberately never
#: consult the gate (near-zero-or-debit net by design; a floor would delete them).
_OPTION_ARC_BANDS = {
    "sell_cash_secured_put": ("cash_secured_put", _ARC_FULL_NOTIONAL),
    "open_jade_lizard": ("jade_lizard", _ARC_FULL_NOTIONAL),
    "open_put_ratio_spread": ("put_ratio_spread", _ARC_FULL_NOTIONAL),
    "open_short_straddle": ("short_straddle", _ARC_REG_T_NAKED),
    "open_short_strangle": ("short_strangle", _ARC_REG_T_NAKED),
    "open_bear_call_spread": ("bear_call_spread", _ARC_DEFINED_RISK),
    "open_bull_put_spread": ("bull_put_spread", _ARC_DEFINED_RISK),
    "open_iron_condor": ("iron_condor", _ARC_DEFINED_RISK),
}


def _apply_option_min_arc_gene(cfg: dict) -> dict:
    """Make the ARC floor searchable, in place, on CREDIT actions only.

    A no-op for every debit / zero-reserve structure. That is not an oversight: a long call,
    a butterfly and a COVERED CALL all reserve nothing (they are in
    `OptionsAccountInterface.ZERO_RESERVE_STRATEGIES`), so `annualized_return_on_collateral`
    has no denominator and returns None -- and a configured floor turns None into a refusal.
    Emitting the gene there would silently delete those structures from the search the moment
    the GA sampled any level at all, including the bottom one.
    """
    at = str(cfg.get("action_type") or "")
    band = _OPTION_ARC_BANDS.get(at)
    if band is None:
        return cfg
    lo, hi, step = band[1]
    cfg.setdefault("option_min_arc", lo)
    cfg.setdefault("option_min_arc_optimize", True)
    cfg.setdefault("option_min_arc_min", lo)
    cfg.setdefault("option_min_arc_max", hi)
    cfg.setdefault("option_min_arc_step", step)
    return cfg


# --- position SIZE as a gene (OPT-C6) -------------------------------------------------------
#
# ``option_sizing`` (% of equity committed per structure) is bounded, symbol-comparable and
# exactly the same category of knob as %OTM / DTE / wing width -- and it was a per-structure
# CONSTANT the GA could not touch: 0 sizing genes across all 19 built option strategies.
#
# It also GATES the fitness work: contracts x max_loss IS ``option_sizing`` % of equity by
# construction, so any return-on-collateral measure divides by a constant while sizing is
# frozen and collapses back into plain return.
#
# The band is keyed on the structure's AUTHORED size rather than shared, because 20 % of equity
# in a defined-risk condor and 20 % in a long call are not the same risk -- a single global
# window would either starve the credit structures or let the debit ones bet the account. The
# table must be TOTAL over the authored values (asserted below): a structure whose size is not
# covered would silently keep a frozen size while every sibling searched one.
_OPTION_SIZING_BANDS = {
    #  authored: (min, max, step)
    # long premium: floor at 1% (a real 1-contract bet). Ceiling 10% (2x) until 2026-11-09, then 15%
    # when the 1-contract floor went OFF, so expensive names are reached by an explicit size.
    5.0:  (1.0, 15.0, 1.0),
    8.0:  (2.0, 16.0, 2.0),    # butterfly
    15.0: (5.0, 30.0, 2.5),    # defined-risk / skewed credit
    # neutral credit + full-notional. The 50% top is set by the full-notional structures: a
    # cash-secured put at spot $100 reserves $10,000 = 50% of the grid's $20k account, and the
    # budget is equity * MIN(this, max_virtual_equity_per_instrument_percent) — so this row and
    # _OPTION_RM_OVERRIDE have to move together or neither moves anything.
    20.0: (5.0, 50.0, 5.0),
    # CONVEX-HARVEST (plan Task 13, design 2026-08-31-convex-harvest-grid-design.md §2):
    # "many small tickets, no single ticket may dominate ex-ante". A NEW row: no existing
    # authored value's band reaches below 1.0% (the 5.0 row's floor), so sharing the 5.0 row
    # would refuse the whole small-ticket band.
    # CEILING WIDENED 2.0% -> 5.0% (2026-09-20, operator decision; grid not yet run): on the
    # grid's $20k account a 2% ticket is $400, and 180-540 DTE premiums are expensive enough
    # that the old ceiling effectively restricted the arm to cheap underlyings / deeper-OTM
    # contracts. The FLOOR stays 0.5% and the step coarsens to 0.5 (10 levels) because the
    # convex grid is small (pop 40 / gen 6) and a 19-level band would be barely searchable
    # there. Breadth is still the thesis: the FIXED one-ticket-per-underlying rule is what
    # keeps a single ticket from dominating, not the ceiling alone.
    1.0: (0.5, 5.0, 0.5),
}
_missing_sizings = sorted({cfg["option_sizing"] for cfg in _OPTION_STRATS.values()
                           if cfg.get("option_sizing") is not None}
                          - set(_OPTION_SIZING_BANDS))
if _missing_sizings:
    raise RuntimeError(
        f"_OPTION_SIZING_BANDS has no band for authored option_sizing {_missing_sizings}; "
        f"those structures would keep a frozen size while their siblings search one.")


def _apply_option_sizing_gene(cfg: dict) -> dict:
    """Make ``option_sizing`` searchable, in place. No-op when the action does not size off it
    (O_CC / O_PP size off the HELD share count -- one contract per round lot -- so a sizing
    gene there would be inert)."""
    sizing = cfg.get("option_sizing")
    if sizing is None:
        return cfg
    lo, hi, step = _OPTION_SIZING_BANDS[float(sizing)]
    cfg.setdefault("option_sizing_optimize", True)
    cfg.setdefault("option_sizing_min", lo)
    cfg.setdefault("option_sizing_max", hi)
    cfg.setdefault("option_sizing_step", step)
    return cfg


# --- delta-based strike selection (OPT-C3) --------------------------------------------------
#
# ``percent_otm`` was the ONLY strike gene in all 16 option grids, and it is volatility-BLIND:
# 5 % OTM on a 15-vol utility and on a 90-vol biotech are not remotely the same proposition, so
# a threshold that is right for one symbol is wrong for the next and the GA cannot converge on
# a portable number. Delta IS normalised across symbols (and across vol regimes), is
# implemented in ``option_selector._pick_by``, is supported by the backtest chain, and is the
# LIVE default -- and was never searched.
#
# The METHOD is a categorical gene so the GA chooses per structure; the two parameters are
# SEPARATE genes because they are separate quantities on separate scales (that conflation is
# precisely the OPT-C3 naming bug). ``strategy_param_space._apply_option_strike`` writes
# whichever one matches the decoded method.
#
# ONLY where the builder honours it. Eight of the nineteen ``_OptionEntryAction`` subclasses
# hard-code ``method="percent_otm"`` and leave ``strike_method`` a dead attribute (OPT-S2), so
# offering the choice there would be a gene the simulation cannot see -- the exact defect this
# whole track is fixing. ``types.honours_strike_method`` is the registry, drift-guarded against
# the builders' own source by packages/common/tests/test_strike_method_registry.py.
_OPTION_DELTA_RANGE = {"option_strike_delta": 0.30, "option_strike_delta_optimize": True,
                       "option_strike_delta_min": 0.05, "option_strike_delta_max": 0.50,
                       "option_strike_delta_step": 0.05}


def _apply_option_strike_method_gene(cfg: dict) -> dict:
    """Make the strike METHOD searchable (percent_otm | delta) on actions that honour it.

    A no-op for the eight builders that ignore ``strike_method``, and for an action whose
    percent param is not itself optimizable (there would be nothing to switch between).

    ALSO A NO-OP FOR A FIXED-METHOD ROW (grid 2, amendment 1, 2026-09-01). A row that
    AUTHORS ``option_strike_method: "delta"`` has decided its unit: its bands are deltas in
    (0,1), and the alternative this gene would offer -- ``percent_otm`` -- would read 0.80 as
    0.8% OTM, i.e. at the money, on a key whose whole thesis is a 0.80-delta stock
    replacement. The categorical gene shares ONE ``option_strike_param`` domain between the
    two methods, so there is no domain that is correct for both; the honest answer is that a
    fixed-method key does not search the method.
    Belt AND braces on purpose: today's grid-2 rows also decline ``option_strike_param_
    optimize`` (they search ``option_strike_delta`` instead), so the guard above would
    already cover them -- but that is a property of how they happen to be written, and this
    one is a property of what they DECLARE. Adding a percent gene to a grid-2 row later must
    not silently re-arm the method gene.
    """
    from ba2_common.core.types import honours_strike_method

    at = str(cfg.get("action_type") or "")
    if not honours_strike_method(at):
        return cfg
    if str(cfg.get("option_strike_method") or "percent_otm") != "percent_otm":
        return cfg
    if not cfg.get("option_strike_param_optimize"):
        return cfg
    cfg.setdefault("option_strike_method_optimize", True)
    cfg.setdefault("option_strike_method_choices", ["percent_otm", "delta"])
    for k, v in _OPTION_DELTA_RANGE.items():
        cfg.setdefault(k, v)
    return cfg


# --- the ENTRY QUOTE as a gene (F3) ---------------------------------------------------------
#
# Option entry limits are quoted at the ANALYSIS bar's close, but the default `next_bar_open`
# fill model makes the NEXT bar's open cross that stale quote. And the quote is a MID, not a
# touch: the historical option store carries `bid == ask` on every row it fills in at all (the
# parquet store has no bid/ask column whatsoever), so `contract.ask` and `contract.bid` are both
# just the close, while the tradeable spread is MODELLED at fill time (--option-spread-model).
# A seller therefore fills only if the premium RISES by a whole modelled half-spread overnight
# -- which for decaying OTM premium is the wrong way round, so the DAY order expires unfilled
# and premium sellers structurally almost never trade. Measured head-to-head on INTC Feb-Dec
# 2024: O_CSP got 6 trades under next_bar_open and 9 under same_bar_close; an earlier AAPL probe
# got 0 against 17.
#
# `next_bar_open` STAYS THE DEFAULT (no look-ahead, and every existing equity grid used it, so
# numbers stay comparable) and the QUOTE side is what becomes searchable instead.
#
# A FRACTION, NOT AN OFFSET, for the same reason the selection-policy features are chain-
# relative: an absolute $0.05 means something completely different on a $0.40 put and a $12
# call, while a fraction of that contract's own modelled spread is scale-free across symbols
# and premium levels.
#
# ONE BAND FOR EVERY STRUCTURE, unlike option_sizing / option_min_arc. Those are quantities
# whose meaning is set by the structure (20 % of equity, or a return on a collateral branch
# that differs by an order of magnitude); this one is already normalised BY the structure --
# it is a fraction of that structure's own legs' own spreads -- so a shared band is the same
# hypothesis everywhere.
#
# SEMANTICS: 0.0 quotes at the mid (the builder's `contract.ask`/`contract.bid`/net untouched,
# the pre-F3 quote exactly); 1.0 quotes at the far touch `_option_cross` already models the
# fill at (a buy pays mid + half-spread, a sell takes mid - half-spread). The SAME gene also
# prices DISCRETIONARY exits: `CloseOptionAction._close_cross_fraction` concedes the fraction
# the entry persisted in `data['entry_cross']`; forced exits (SL / DTE roll / post-event) always
# cross fully, whatever this is.
#
# THE BAND IS 0.75..1.0 FOR NEW GRID RUNS (plan 2026-09-24 Task 9; it was 0.0..1.0 in 0.25
# steps, authored at 0.0). Under `next_bar_open` a passive quote fills only when the premium
# moved in the entry's favour overnight -- a long put only when the put got CHEAPER, i.e. on
# the days the bearish thesis did NOT work -- so low-cross genomes select against their own
# thesis, and their exits (conceding the same fraction) expire too and positions ride to
# expiry. Measured in the O_LP diagnosis (docs/findings-2026-09-24-deterministicscorer-
# bearish-options.md): 23 of 39 and 149 of 191 submitted entries expired unfilled; the
# deployed 8082 O_LC genome sits at 0.25. The floor keeps a quarter of the spread negotiable
# rather than pinning 1.0, so the GA can still trade a little price for fill rate. 0.05 steps
# give six levels; the floor is on the lattice (the GA rounds to multiples of the step from
# zero, so the floor must be one) and is the authored default -- so an un-searched run now
# quotes at 0.75, NOT the no-op 0.0. A searched genome carries its own value of this gene, so
# only freshly built strategies move (and a genome predating F3, decoded onto a new template).
_OPTION_ENTRY_CROSS_BAND = (0.75, 1.0, 0.05)


def _apply_option_entry_cross_gene(cfg: dict) -> dict:
    """Make the entry-quote concession searchable, in place, on ANY option entry action.

    No exemption list, deliberately: every one of the nineteen entry builders ends at
    ``_OptionEntryAction._submit_option_order``, which is where the concession is applied, so
    there is no builder for which this gene is inert -- the failure mode that forced
    ``_apply_option_sizing_gene`` and ``_apply_option_min_arc_gene`` to carry one.
    """
    lo, hi, step = _OPTION_ENTRY_CROSS_BAND
    cfg.setdefault("option_entry_cross", lo)
    cfg.setdefault("option_entry_cross_optimize", True)
    cfg.setdefault("option_entry_cross_min", lo)
    cfg.setdefault("option_entry_cross_max", hi)
    cfg.setdefault("option_entry_cross_step", step)
    return cfg


# --- SelectionPolicy weights as genes (Task 7/10, design 2026-08-29 §7-§8) ------------------
#
# ``SelectionPolicy`` chooses WHICH contract inside a rule's box wins; its weights were built
# as genes from day one and searched by nothing (F17: none GA-wired). This table is their gene
# domains. Emission/sharing lives in ``_apply_option_selection_weight_genes`` (Task 10); the
# table is declared separately because ONE row of it is itself a behaviour change:
#
# ``w_premium`` IS SIGNED (-2.0..2.0), THE DESIGN'S §9.5 CORRECTION (§8). The original domain
# was 0.0..2.0 on the claim that premium richness has an unambiguous good direction. It does
# not: a premium SELLER wants rich premium and a BUYER wants cheap — the identical asymmetry
# that made ``w_iv`` the one signed weight ("selling structures want rich vol and buying
# structures want cheap vol"). Unsigned, a debit member could only ever express "prefer
# richer", so the gene would be half dead across the entire debit half. The signed weights are
# now exactly those whose good direction depends on whether the structure is long or short
# premium: ``w_premium`` and ``w_iv``. ``w_rvol`` stays unsigned — nobody wants an illiquid
# contract.
#
# STEP 0.5 puts 0.0 exactly on the lattice. 0.0 is the no-op level (``score_all`` skips
# zero-weight features entirely, so a weight at 0.0 costs nothing and changes nothing), which
# gives the GA the same control arm every other option gene has and keeps the un-searched run
# reproducible as a sampled trial. 9 levels for the signed weights, 5 for the unsigned one —
# the same order of resolution as option_entry_cross's 6.
#
# WHAT IS DELIBERATELY NOT IN THIS TABLE (each withheld on recorded evidence, the F15
# standard — a gene the GA can never move is budget burned on a dead search dimension):
#   * ``w_spread`` — reads ``spread_pct``, which is degenerate on the store this grid
#     actually reads. THE LOAD-BEARING PREMISE IS WHICH STORE THAT IS, and the earlier
#     version of this note never stated it: an option job here runs on PARQUET, not sqlite.
#     ``tools/run_options_matrix.py`` defaults ``--start 2023-01-01`` and
#     ``daily_backtest_handler.validate_options_window`` enforces the history floor of the
#     vendor serving the run's store (Alpaca 2024-01-18), so an option job left on the
#     DEFAULT sqlite store RAISES before it runs; only ``options_store=parquet``
#     (TastyTrade/dxfeed, floor 2022-10-01) can serve that window at all.
#     ON PARQUET THE COLUMN FAILS OPEN, NOT CLOSED — the correction that matters, because
#     the direction was recorded backwards. ``parquet_options_provider`` gets no vendor
#     bid/ask (dxfeed serves no historical NBBO for dead contracts) and SYNTHESISES
#     ``bid = ask = close`` (see its ``contract()``), so ``spread_pct`` is a constant 0.0
#     for every candidate; ``_minimise`` maps that degenerate range to 0.0 and inverts it to
#     1.0 — the BEST score — for all of them. Uniformly best, never uniformly rejected.
#     ON SQLITE (unreachable for this grid, recorded so the two stores are not conflated)
#     the column is NOT uniform. Measured 2026-08-31 against the only cache
#     ``CACHE_FOLDER`` resolves to: ``option_chain`` holds 1,440,782 rows in a SINGLE
#     ``as_of`` snapshot (2024-02-01), ``bid <> ask`` on 0 of them, and 357,211 (24.8%)
#     carry NULL bid/ask/last. So ``spread_pct`` is 0.0 where quoted and None where not,
#     which through ``_minimise`` becomes 1.0 / 0.0 — a binary "was this contract quoted in
#     that one snapshot" flag, never a comparison of spreads.
#     EITHER WAY THE GENE CANNOT GRADE A SPREAD, which is what withholds it — the
#     conclusion is unchanged, only its reasoning is now true. The WEIGHT stays in
#     SelectionPolicy: live chains carry real spreads.
#   * ``w_rr`` — operator decision 2026-08-30 (design §7): Spearman(rr, premium) 0.98-1.0
#     within real chains, a second gene searching the axis w_premium already owns.
#   * ``w_profit`` — needs ``PolicyContext.structure_fn`` to score anything, and NO entry
#     builder supplies one yet (teaching them is explicitly out of the plan's scope, and each
#     closure must close the _size_by_cost premium-vs-max-loss gap with it), so the gene's
#     emission set is empty today: provably inert on every real pick. The F15 discrimination
#     evidence is nonetheless recorded in test_option_selection_weight_genes.py: within one
#     expiry it is collinear with w_premium (the review's rho 0.98-1.0), but across the
#     multi-expiry candidate sets every grid DTE window produces, the annualisation
#     denominator makes them genuinely diverge — so when a builder is taught its closure,
#     w_profit becomes worth emitting FOR THAT BUILDER, on that recorded evidence.
#   * ``w_box_center`` — pinned 1.0, not a gene: scaling every weight by one factor changes
#     no ranking, so a free box_center is a degenerate search direction (design §7).
#
# WHAT THE EMITTED THREE WERE ACTUALLY MEASURED ON (added 2026-08-31, correcting an
# overstatement rather than a decision). The three above were emitted on a DEAD-GENE GUARD
# that feeds synthetic ladders through the policy. That proves the PLUMBING — a weight change
# reaches the pick — and it does not prove APPLICABILITY: that the column varies on the data
# a grid job will actually see. Those are the two different failures F15 and F17 are about,
# and only the first had been tested.
#
# Nor does the run-time report close the gap. ``option_selection_policy.inapplicable_features``
# can only ever name ``profit`` and ``rr`` (see its docstring) — the two weights withheld
# BELOW. It will never say a word about ``w_premium``/``w_iv``/``w_rvol``, so "an inert gene
# and a live-but-unhelpful one stop looking identical" holds for the withheld pair and for
# none of the emitted three. This block is the substitute, and it is a per-STORE claim
# because applicability is a property of the store, not of the gene.
#
# MEASURED ON PARQUET — the store an option job actually reads (see w_spread below for why
# sqlite is unreachable here).
#
# METHOD, so the next reader can reproduce it rather than trust it. ``random.Random(7)``;
# N=200 draws; each draw picks an underlying uniformly from the 857 in
# ``CACHE_FOLDER/TastyTradeOptionsProvider``, then an ``exp=`` partition uniformly within it,
# then a ``bar_date`` uniformly within that partition — one CHAIN being one bar_date of one
# expiry partition, the same unit the selector scores. A column is LIVE for a chain when it
# takes >1 distinct NON-NULL value there. Measured 2026-08-31.
#
# READ THE >=3-ROW LINE, NOT THE HEADLINE. 36 of the 200 chains hold 1 or 2 rows, and a
# 1-row chain is degenerate on EVERY column by arithmetic — including ``close``, which
# cannot degenerate for any real reason. Those chains are not evidence about a column; they
# are chains the ranking has nothing to rank. The restricted figure is the one that speaks
# to whether a weight can discriminate:
#                                       all N=200        >=3 rows (n=164)
#   * ``w_iv``       vendor ``iv``        167/200            157/164   LIVE
#   * ``w_rvol``     ``volume``           182/200            164/164   LIVE
#   * ``w_premium``  ``close``            183/200            164/164   LIVE
#   versus ``spread_pct``, degenerate on 200/200 and 164/164 BY CONSTRUCTION (the reader
#   synthesises bid = ask = close; see w_spread below). That contrast is the point: the
#   three emitted weights fail to discriminate only where NOTHING could, and the withheld
#   one fails everywhere.
#
# IT REPRODUCES, which the figure it replaces did not. Reran at seeds 1/3/7/11/42, N=200:
# on the >=3-row subset iv 147-157 of 154-164 (95-96%), volume 151-164 (98-100%), close
# 154-164 (100% at every seed). The previous note recorded a single un-seeded draw of 20 as
# a per-STORE property ("iv 19/20, volume 20/20"); re-drawing moved those numbers by up to 7
# of 20, so the sample was reporting its own draw. An un-seeded n=20 statistic used to
# justify keeping three GA genes is the same defect this whole line of work exists to remove.
#
# NB on ``w_iv``: the selector ranks on the INVERTED iv the reader derives per bar, not on
# this vendor column; the vendor column is the dispersion PROXY, and a derived iv cannot be
# constant where the closes it is inverted from are not (``close``: 100% live at >=3 rows).
# NB on ``w_premium``: it is the one weight whose column cannot degenerate without the bars
# themselves being constant, which is what the 164/164 says.
# ON SQLITE (recorded only so the two stores are not conflated — no option job can run there)
# ``w_rvol`` is NOT safe: ``option_chain.volume`` is 100% NULL, and what the selector sees is
# ``option_bar.volume``, so a chain whose contracts have no bar that day collapses to a
# constant 0. Reported dead in 14/20 chains by the Task 7/10 review — an un-seeded n=20 of
# the kind replaced above, so read it as "often" and not as a rate. Not re-measured, because
# the store is unreachable for this grid and no number would change the conclusion: the
# mechanism (chain volume 100% NULL, bar volume absent for an untraded contract) is a schema
# fact, not a sampling one.
_OPTION_SELECTION_WEIGHT_BANDS = {
    #  weight: (min, max, step)
    "w_premium": (-2.0, 2.0, 0.5),   # SIGNED — the Task 7 sign fix, see above
    "w_iv": (-2.0, 2.0, 0.5),        # signed — the design's original signed weight
    "w_rvol": (0.0, 2.0, 0.5),
}


def _apply_option_selection_weight_genes(cfg: dict, member: str) -> dict:
    """Make the SelectionPolicy weights searchable, in place, SHARED per debit/credit half.

    The sharing tier (design §7): the gene key is ``optsel:<half>:<w>`` — derived from the
    ``option_selection_half`` stamped here, NOT from the rule id — so every member of a half
    collapses onto ONE gene per weight (OS1: 3 genes, not 15) and a stage-1 single-member
    winner carries exactly the keys the stage-2 group space searches (encode_params drops
    unknown keys silently, so a per-member key shape would strand every seed).

    The halves are the launcher's own asserted-total partition: which way "good premium"
    points is precisely what flips at the debit/credit line, and the two halves get two
    independent genes rather than one averaged compromise.

    Members only. The O_CC/O_PP overlays sit outside the partition (no _OPTION_STRATS row),
    so they have no half to share with — their option leg keeps the default policy, which is
    the proven no-op.
    """
    # REFUSE AN UNKNOWN MEMBER, do not default it to "credit". The partition below is
    # asserted total (``_DEBIT_OPTION_MEMBERS | _CREDIT_OPTION_MEMBERS == _OPTION_STRATS``),
    # so this cannot fire today -- but an ``else "credit"`` makes the safety come from that
    # assertion holding rather than from this line, and a member added to _OPTION_STRATS on a
    # branch where the assertion is relaxed would silently join the credit half and share its
    # premium gene with the wrong thesis. ``strategy_param_space`` already refuses the exact
    # mirror of this (a weight flag with no half); the two ends of one feature should not
    # disagree about whether an unknown half is an error.
    if member in _DEBIT_OPTION_MEMBERS:
        half = "debit"
    elif member in _CREDIT_OPTION_MEMBERS:
        half = "credit"
    else:
        raise ValueError(
            f"{member!r} is in neither the debit nor the credit option half, so it has no "
            f"selection-weight gene to share; add it to _DEBIT_OPTION_KINDS or to "
            f"_OPTION_STRATS' credit side before giving it selection weights")
    cfg.setdefault("option_selection_half", half)
    for w, (lo, hi, step) in _OPTION_SELECTION_WEIGHT_BANDS.items():
        cfg.setdefault(f"option_{w}_optimize", True)
        cfg.setdefault(f"option_{w}_min", lo)
        cfg.setdefault(f"option_{w}_max", hi)
        cfg.setdefault(f"option_{w}_step", step)
    return cfg


def _apply_option_min_volume(cfg: dict) -> dict:
    """Stamp the tradability floor onto ANY option action config, in place.

    Split out of _option_entry_action_for (2026-08-23) because O_CC and O_PP do not have an
    _OPTION_STRATS entry -- their option action is an OVERLAY on an equity strategy, hand-
    written inline in the builder -- and so were the only two option paths in the grid with
    no min_volume floor at all."""
    if _OPTION_MIN_VOLUME and _OPTION_MIN_VOLUME > 0:
        cfg.setdefault("option_min_volume", int(_OPTION_MIN_VOLUME))
    return cfg


def _option_overlay_action(action_type: str, *, strike_param: float,
                           dte_min: int = 25, dte_max: int = 45,
                           strike_min: float, strike_max: float, strike_step: float,
                           dte_min_range: int = 20, dte_max_range: int = 60,
                           dte_step: int = 5) -> dict:
    """The option action config for an EQUITY-entry overlay (O_CC's covered call, O_PP's
    protective put).

    These two were inline literals carrying only strike_method/strike_param/dte, which made
    them the grid's only ungated AND unsearchable option legs: no ``option_min_volume``, and
    no ``option_*_optimize`` flags, so their %OTM and DTE were constants the GA could not
    touch while the same knobs were searched on every pure-option key. Sizing genuinely is
    not a knob here -- both actions size off the HELD share count (1 contract per 100
    shares), not option_sizing."""
    return _apply_option_entry_cross_gene(_apply_option_strike_method_gene(
      _apply_option_min_volume({
        "action_type": action_type,
        "option_strike_method": "percent_otm", "option_strike_param": strike_param,
        "option_dte_min": dte_min, "option_dte_max": dte_max,
        "option_strike_param_optimize": True, "option_strike_param_min": strike_min,
        "option_strike_param_max": strike_max, "option_strike_param_step": strike_step,
        "option_dte_optimize": True, "option_dte_min_range": dte_min_range,
        "option_dte_max_range": dte_max_range, "option_dte_step": dte_step,
    })))


def _screener_gate_base_for_strategy(kind: str) -> dict:
    """Per-strategy gate-only screener overrides declared on _OPTION_STRATS members
    (``screener_gate_base``). A group (OS1-4) merges its ACTIVE members' dicts in order
    (later member wins -- see the OS2/OS3 caveat this creates, at the merge loop below).
    Equity/unknown keys -> {}.

    ``O_WHEEL`` is a special case (review fix, 2026-08-30): it has no ``_OPTION_STRATS`` row of
    its own -- ``_build_strategy_wheel``'s own docstring says the entry IS O_CSP's, same
    full-notional cash-secured-put entry and the same assignment-capacity gate -- so its
    affordability cap must be O_CSP's too. Without this, ``kind in _OPTION_STRATS`` is False,
    the group loop finds no ``_OPTION_GROUPS["O_WHEEL"]`` either (it is not a group), and the
    lookup falls through to ``{}`` -- under ``--max-stock-price 0`` (the blanket-cap-disabled
    mode stage1_run.sh actually runs, relying on real per-strategy overrides to do the capping)
    that is NO CAP AT ALL, strictly worse than the old blanket $100 default it replaced.
    """
    if kind == "O_WHEEL":
        return dict(_OPTION_STRATS["O_CSP"].get("screener_gate_base") or {})
    if kind == _STYLE_KEY:
        return _style_screener_gate_base(kind)
    if kind in _OPTION_STRATS:
        return dict(_OPTION_STRATS[kind].get("screener_gate_base") or {})
    merged: dict = {}
    for member in _OPTION_GROUPS.get(kind, []):
        # "Later member wins" is a MERGE, not a per-member gate: a capped member's price_max
        # here would gate every OTHER active member's entries too, including an uncapped
        # defined-risk one. That hazard is REAL IN SHAPE and UNREACHABLE IN FACT on this tree,
        # and the distinction matters because the previous note here claimed the opposite.
        #
        # MEASURED 2026-09-01 (review 2026-08-30 dev-merge, FIX 3): every gate-carrying row is
        # a full-notional or naked-vol structure -- O_CSP / O_JL / O_RS ($100) and O_SSTG /
        # O_SSTD ($300) -- and ``_OPTION_GROUPS`` filters all five out of every group, so all
        # four groups resolve to ``{}``:
        #
        #     OS1 [O_LC, O_LP, O_VERT, O_BF, O_BULLCS] -> {}
        #     OS2 [O_IC]                               -> {}
        #     OS3 [O_BEARCS, O_BULLPS]                 -> {}
        #     OS4 [O_STRD, O_STRG]                     -> {}
        #
        # The earlier caveat read "OS2 = [O_SSTG, O_SSTD, O_IC], so O_SSTG's $300 currently
        # applies to O_IC's entries" -- true before the naked-vol structures left the searched
        # set on 2026-08-31 (``_UNDEFINED_RISK_MEMBERS``), and false since: OS2 is [O_IC]
        # alone. ``test_an_excluded_members_override_never_reaches_its_group`` in
        # ``testplatform/backend/tests/test_launcher_screener_gate.py`` pins exactly that -- an
        # override placed on the EXCLUDED O_SSTG row must not appear in OS2's block.
        #
        # So the note to carry forward is not "O_IC is mis-priced today" but "if a defined-risk
        # member is ever grouped WITH a gate-carrying one, this merge would need to become a
        # per-member gate first".
        merged.update(_OPTION_STRATS[member].get("screener_gate_base") or {})
    return merged


def _style_screener_gate_base(kind: str) -> dict:
    """ONE screener gate for a style job, from its members' own bases (Q3).

    Members that agree give their common base. Otherwise the loader has already refused any
    difference except ``price_max`` and any style without a ``price_cap_policy``
    (``_validate_style_price_caps``), so the policy decides the one field left:
    ``none`` -> no price gate at all (sizing refuses unaffordable entries); ``group_min`` ->
    every member capped at the lowest member cap. A true per-member cap would need a shared
    per-entry price leaf (open question Q3)."""
    style = _style_active(kind)
    keys = _style_member_keys(kind)
    bases = [_screener_gate_base_for_strategy(k) for k in keys]
    if all(b == bases[0] for b in bases):
        return dict(bases[0])
    common = {f: v for f, v in bases[0].items() if f != "price_max"}
    policy = style["price_cap_policy"]          # present: the loader refuses a style without it
    if policy == "none":
        return common
    if policy == "group_min":
        return {**common, "price_max": min(b["price_max"] for b in bases if "price_max" in b)}
    raise ValueError(f"style {style['name']!r}: price_cap_policy {policy!r} has no rule here")


def _screener_gate_opt_block(args, strategy_key: str) -> "dict | None":
    """The gate-only screener_opt block for --screener-gate-store (None when the flag is unset).

    Gate-only = the metric store is attached PURELY as a per-bar entry gate: the run universe
    stays the static --universe, no screener:* genes enter the search, and the optimization
    handler skips its candidate-bound universe restriction. Base settings are most-admitting
    except the price cap, so ONLY --max-stock-price bites unless --screener-base-json or a
    per-strategy screener_gate_base says otherwise. Precedence (high -> low): per-strategy
    screener_gate_base > --screener-base-json > the --max-stock-price default block.
    """
    store = getattr(args, "screener_gate_store", None)
    wheel_panel = getattr(args, "screener_gate_wheel_panel", None)
    if not store:
        if wheel_panel:
            sys.exit("optimize: --screener-gate-wheel-panel needs --screener-gate-store (the wheel trend / quality "
                     "genes ride on the gate-only screener)")
        return None
    if getattr(args, "screener", False):
        sys.exit("optimize: --screener-gate-store cannot be combined with --screener "
                 "(full screener mode already gates entries; pick one).")
    base: dict = {
        "market_cap_min": 0.0,
        "relative_volume_min": 0.0,
        "price_drop_pct": 0.0,
        "weinstein_stage2_only": 0,
        "max_stocks": 10000,
    }
    max_price = float(getattr(args, "max_stock_price", _MAX_STOCK_PRICE_DEFAULT))
    if max_price > 0:
        base["price_max"] = max_price
    if getattr(args, "screener_base_json", None):
        with open(args.screener_base_json) as _f:
            base.update(json.load(_f))
    base.update(_screener_gate_base_for_strategy(strategy_key))
    from ba2_providers.screener import metric_store as _msg
    try:
        # the weekly store gate cannot apply the wheel filters (2026-12): refuse at launch, not in every trial
        _msg.refuse_unsupported_store_settings(_msg.normalize_screener_settings(base))
    except _msg.MetricStoreUnsupportedSetting as _e:
        sys.exit(f"optimize: --screener-gate-store: {_e}. On a gate-only run the trend / quality filters are searched "
                 f"GENES read from a daily panel: pass --screener-gate-wheel-panel <panel> (tools/run_options_matrix.py "
                 f"does by default) instead of fixed values in --screener-base-json")
    if (strategy_key == _STYLE_KEY and "price_max" in base
            and _style_active(strategy_key).get("price_cap_policy") == "none"):
        # ``none`` promises NO price gate (Q3); the blanket --max-stock-price (or a base json)
        # would put one back on every member without a word.
        sys.exit(f"optimize: style {_STYLE_ACTIVE['name']!r} has price_cap_policy 'none' (no "
                 f"price gate), but the gate would still cap price at {base['price_max']} from "
                 f"--max-stock-price / --screener-base-json; pass --max-stock-price 0 (and no "
                 f"price_max in the base json), or set price_cap_policy 'group_min'.")
    block = {
        "store": store,
        "base_settings": base,
        "cadence_days": int(args.screener_cadence_days),
        "apply_to_expert_settings": False,
        "gate_only": True,
    }
    if wheel_panel:
        try:
            block.update(_gate_wheel_panel_stamp(wheel_panel))
        except ValueError as e:
            sys.exit(f"optimize: {e}")
    return block


#: The genes a gate-only run searches with ``--screener-gate-wheel-panel`` (the option matrix, owner 2026-12-04):
#: the trend and quality filters only. No ordering (the gate has no cut), no other screener gene (the universe stays
#: the static list, the price cap the structure's own).
_GATE_WHEEL_GENES = ("screener_trend_filter", "screener_quality_filter")


def _gate_wheel_panel_stamp(panel: str) -> dict:
    """The block keys of a gate-only run's wheel panel: the path relative to the cache root, its fingerprint (a job
    never switches panel), the declared {0,1} ranges of the two genes and the provenance tag. Keys distinct from the
    panel GATE's (``panel`` / ``criteria_version``), so the run stays a weekly-gate, static-universe run."""
    from ba2_common.config import CACHE_FOLDER
    from ba2_providers.screener import live_sim as _ls
    path = os.path.abspath(panel) if os.path.isabs(panel) or os.path.isdir(panel) \
        else _ls.resolve_panel_path(panel, CACHE_FOLDER)
    man = _ls.read_manifest(path)
    if man is None:
        raise ValueError(f"--screener-gate-wheel-panel {panel!r}: no daily panel manifest at {path}")
    if man.get("criteria_version") != _ls.CRITERIA_VERSION:
        raise ValueError(f"--screener-gate-wheel-panel {panel!r} was built with criteria "
                         f"{man.get('criteria_version')!r}, not {_ls.CRITERIA_VERSION!r}")
    return {"wheel_panel": _ls.panel_rel(CACHE_FOLDER, path), "wheel_panel_fingerprint": man["panel_fingerprint"],
            "declared_ranges": {g[len("screener_"):]: {"min": 0, "max": 1} for g in _GATE_WHEEL_GENES},
            "gene_profile": "wheel-gate"}


def _gate_wheel_genes(block: "dict | None") -> dict:
    """``{screener:<gene>: range}`` the GA searches for a gate-only block with a wheel panel ({} otherwise)."""
    if not (block and block.get("wheel_panel")):
        return {}
    from ba2_providers.screener import universe_superset as _usg
    return {f"screener:{g}": dict(_usg.WHEEL_SCREENER_GENES[g]) for g in _GATE_WHEEL_GENES}


def _gate_wheel_uncovered(block: "dict | None", universe, history_source: str) -> list:
    """The static-universe names the block's wheel panel cannot judge: not in it, or on its reviewed exclusion list
    (``excluded_unusable``; ``screener_gate.WheelGate`` refuses both alike). [] without a wheel panel."""
    if not (block and block.get("wheel_panel")):
        return []
    from app.services.backtest import screener_gate as _sgw
    from ba2_providers.screener import live_sim as _ls
    pan = _sgw.get_panel(_ls.resolve_panel_path(block["wheel_panel"]), block["wheel_panel_fingerprint"],
                         history_source=history_source)
    have = {str(s).upper() for s in pan.symbols} - _sgw.panel_excluded(pan)
    return [s for s in universe if str(s).upper() not in have]


def _check_gate_wheel_coverage(block: "dict | None", universe, history_source: str) -> None:
    """REFUSE a launch whose static universe holds names the wheel panel cannot judge: with a filter on, every trial
    would refuse them mid-run (screener_gate.WheelGate)."""
    missing = _gate_wheel_uncovered(block, universe, history_source)
    if missing:
        sys.exit(f"optimize: --screener-gate-wheel-panel: {len(missing)} universe symbols cannot be judged by the "
                 f"wheel panel (not in it, or on its reviewed exclusion list): {', '.join(missing[:30])}. Rebuild the "
                 f"panel for them, or --exclude-symbols them.")


# DEBIT structures (long premium): OS1/OS4 and their members. The TP band differs by payoff
# profile (see _option_exit_rules).
#
# GRID 2 joins by its IV-RANK THESIS, which is what this partition is FOR (amendment 5): the
# debit half's gate says "only buy vol when it is cheap" and the credit half's says the
# opposite, and the GA never searches an operator, so a member on the wrong side gets a gate
# that is backwards for it. Every phase-1 grid-2 key is long premium by thesis:
#   * O_LEAPC / O_LEAPP -- a bought LEAPS call/put. Net debit, unambiguous.
#   * O_ERN             -- a bought straddle/strangle, and the design's own entry gate is
#                          "buy vol only when iv-rank is LOW" (§2). Debit.
#   * O_CBS / O_PBS     -- a 1x2 backspread is NET LONG an option (two longs against one
#                          short) and is opened to OWN convexity; the short exists to finance
#                          it. Its net can price to a credit on the day's skew, and that does
#                          NOT move it: the sign of one day's fill is not the thesis. Debit.
# The partition is asserted TOTAL below, so a future key that lands in neither set fails at
# import rather than inheriting the credit thesis by omission.
#   * O_CONVEX / O_CONVEXC / O_CONVEXP -- bought far-OTM calls/puts. Cheap long premium by
#                          construction; the design's own thesis is "own convexity", which only
#                          a debit thesis can express. Debit. Both the GROUP key ("O_CONVEX",
#                          needed by ``_option_exit_rules``'s ``debit = kind in
#                          _DEBIT_OPTION_KINDS`` check, called with the group name) and its two
#                          MEMBERS (needed by the debit/credit partition assertion below, which
#                          is keyed off ``set(_OPTION_STRATS)``) must be listed -- the same
#                          dual listing OS1/OS4 already use alongside their own members.
_DEBIT_OPTION_KINDS = {"O_LC", "O_LP", "O_VERT", "O_BF", "O_BULLCS", "O_STRD", "O_STRG",
                       "O_LEAP", "O_LEAPC", "O_LEAPP", "O_PMCC", "O_ERN", "O_CBS", "O_PBS",
                       "O_CONVEX", "O_CONVEXC", "O_CONVEXP",
                       "OS1", "OS4"}

# The same split at MEMBER granularity (the group keys removed). Entry gates are authored per
# MEMBER -- a group's rules are one per member -- so a set that mixes members and group keys
# cannot answer "is THIS structure long or short premium?".
_DEBIT_OPTION_MEMBERS = _DEBIT_OPTION_KINDS & set(_OPTION_STRATS)
_CREDIT_OPTION_MEMBERS = set(_OPTION_STRATS) - _DEBIT_OPTION_MEMBERS
# Every member must land on exactly one side: an unclassified structure would silently get the
# credit half's iv_rank gate (the wrong thesis) with nothing to notice it.
if _DEBIT_OPTION_MEMBERS | _CREDIT_OPTION_MEMBERS != set(_OPTION_STRATS):
    raise RuntimeError("option members are not partitioned into debit/credit halves")


# --- GRID 2 exit bands (design 2026-08-31 §2) -----------------------------------------------
#
# ``opt_dte`` is the REMAINING-LIFE exit, and its default band (0..21 step 3) was set for the
# 25-45-DTE structures the first grid searched. A LEAPS position with 400 days of life can
# never reach 21 DTE inside a 3-year window without being held to the last month of its life
# -- the decay/gamma zone the design exits BEFORE -- so on a grid-2 key the default band is
# not a loose gene, it is an exit that never fires. One band per key, from the design.
#
#   kind:     (default, min, max, step)                        levels
_OPTION_DTE_EXIT_BANDS = {
    # Keyed on the GROUP key: ``_option_exit_rules`` is called with the launched kind, and
    # after the 2026-09-02 merge that is "O_LEAP" (the two arms share one exit ruleset, which
    # is the whole point of the group shape -- see _OPTION_GROUPS_ALL).
    "O_LEAP":  (150, 90, 240, 30),   # 6: design §2 "roll/exit DTE floor 90-240"
    # The PMCC "shares the LEAPS roll-floor gene" (design §2), and here the exit is the LONG
    # leg's remaining life by construction: ``DaysToExpiryCondition`` reads the long leg for a
    # declared multi-expiry structure, so this band never fires on the 30-45-DTE overlay.
    "O_PMCC":  (150, 90, 240, 30),   # 6
    "O_CBS":   (30, 20, 45, 5),      # 6: design §2 "exit DTE floor 20-45"
    "O_PBS":   (30, 20, 45, 5),      # 6
    # O_ERN (review fix 2026-11-09): the DEFAULT band (21, 0..21) is WRONG here. The expiry is
    # 7-30 DTE (authored window 14..28, decoded dte_min 7..16) and the selector takes the
    # EARLIEST expiry at/after dte_min, so entry DTE ~ 7..~22: ``days_to_expiry <= 21`` is
    # already true at entry for the authored genome and the straddle was closed on the first
    # manage pass, never holding through the print. Its real exit is the event exit below
    # (days_after_event 0-2); the DTE exit is only an expiry-week safety close. The print is
    # up to 5 days after entry, so the lowest DTE ON the print day is 7 - 5 = 2: a ceiling of
    # 1 (0 or 1 DTE) cannot fire before the print. Pinned by ``_assert_entry_dte_clears_exit_floor``
    # (lead = the entry gene's 5-day ceiling) and test_option_grid_foundations.py.
    "O_ERN":   (0, 0, 1, 1),         # 2
    # CONVEX-HARVEST (plan Task 13): the convex-harvest design §2 states no explicit roll/exit
    # DTE floor, but O_CONVEX's own entry DTE (180-540, decoded windows as low as [180,300])
    # has the SAME shape as O_LEAPC's problem above -- the platform default (0..21) sits well
    # inside the terminal decay/gamma zone a 180-540-day position should exit BEFORE, not the
    # zone it should live in. 30-120 step 15 (7 levels) stays comfortably below every decoded
    # entry window's floor (>=180), so the exit is always reachable without ever firing at
    # entry (pinned by test_the_dte_exit_ceiling_never_reaches_the_entry_floor).
    "O_CONVEX": (60, 30, 120, 15),   # 7
}


def _assert_entry_dte_clears_exit_floor(kind: str, member_keys, lead_days: int = 0) -> None:
    """The roll/exit DTE floor (``_OPTION_DTE_EXIT_BANDS``) must never be reachable AT ENTRY.

    Both genes are searched INDEPENDENTLY -- the entry window centre and the exit floor
    threshold share no code path -- so nothing stops the GA from pairing the LOWEST entry
    window a genome can decode with the HIGHEST exit-floor threshold. If that pairing ever let
    ``entry_dte <= exit_floor``, the position would roll/exit the same day (or before) it
    opened: a silent no-op trade that still consumes a fitness evaluation and looks like a
    structure that "trades but never holds".

    Checked the same way ``_assert_option_expiry_clears_event_window`` checks O_ERN's
    event/expiry ordering: derive the WORST CASE from the tables rather than restate a number
    that could drift from them. The lowest DTE any genome can decode to at entry is
    ``option_dte_min_range - hw`` (``_apply_option_dte``'s own arithmetic, hw fixed by the
    authored window); that must exceed the exit floor's own ceiling (the gene's ``max``, the
    largest threshold the GA can pick), for every member the group key builds an exit ruleset
    for (O_LEAP has two: O_LEAPC and O_LEAPP, sharing one exit ruleset -- see
    ``_OPTION_GROUPS_ALL``).

    2026-09-30: the entry floor was lowered 365 -> 270 (operator decision). At the extremes
    this leaves a 30-day margin (270 entry floor vs 240 exit-floor ceiling) -- positive, so
    still structurally impossible, but far thinner than the previous 125-day margin (365 vs
    240). Pinned here so a FUTURE change to either band cannot silently close that margin.
    """
    dte_hi = _OPTION_DTE_EXIT_BANDS[kind][2]
    for member in member_keys:
        cfg = _OPTION_STRATS[member]
        base_min, base_max = int(cfg["option_dte_min"]), int(cfg["option_dte_max"])
        hw = max(int((base_max - base_min) // 2) if base_max > base_min else 0, 7)
        # ``lead_days``: an EVENT thesis (O_ERN) must still be open at the event, up to
        # ``lead_days`` after entry, so the DTE on that day (entry DTE - lead) is what the
        # exit floor must stay below.
        lowest_entry_dte = max(0, int(cfg["option_dte_min_range"]) - hw) - int(lead_days)
        if lowest_entry_dte <= dte_hi:
            raise RuntimeError(
                f"{kind}/{member}: the entry option_dte gene can decode to dte_min="
                f"{lowest_entry_dte} (option_dte_min_range={cfg['option_dte_min_range']} minus "
                f"the half-width {hw} and the {lead_days}-day pre-event lead), which is NOT "
                f"strictly greater than the exit/roll DTE "
                f"floor's own ceiling {dte_hi} (_OPTION_DTE_EXIT_BANDS[{kind!r}][2]). Such a "
                f"genome would exit the same day (or before) it entered -- a silent no-op "
                f"trade. Raise option_dte_min_range, widen the authored window, or lower the "
                f"exit floor's ceiling.")


_assert_entry_dte_clears_exit_floor("O_LEAP", _LEAP_MEMBER_KEYS)
_assert_entry_dte_clears_exit_floor("O_PMCC", ["O_PMCC"])
# O_ERN is an EVENT hold: ``_EVENT_ENTRY_DAYS`` (defined further down, hence the literal ceiling
# of its value_max is re-asserted against it in the test) is the days-before-print lead.
_ERN_ENTRY_LEAD_DAYS = 5
_assert_entry_dte_clears_exit_floor("O_ERN", ["O_ERN"], lead_days=_ERN_ENTRY_LEAD_DAYS)
# The other hold-thesis keys: their bands already clear (60 > 45), now pinned at import too.
_assert_entry_dte_clears_exit_floor("O_CBS", ["O_CBS"])
_assert_entry_dte_clears_exit_floor("O_PBS", ["O_PBS"])


# TAKE PROFIT AS A MULTIPLE OF THE PREMIUM PAID (``profit_multiple_of_premium``, plan Task 4).
# Design §2 gives the backspreads "take-profit multiple 2x-6x | to expiry" -- the "| to
# expiry" arm IS the rule's own ``toggle_optimize`` gene switched off, not a sentinel value.
#
# WHY NOT ``opt_tp``'s percent for these. ``profit_loss_percent`` on a structure whose entry
# net can be a CREDIT has no stable denominator (the design's own note: a backspread prices to
# either sign on the day's skew), while a multiple of the net DEBIT is scale-free and REFUSES
# to fire on a credit entry rather than reporting a meaningless ratio -- the Task-4 contract.
#   kind:    (default, min, max, step)                         levels
_OPTION_TP_MULTIPLE_BANDS = {
    "O_CBS": (3, 2, 6, 1),   # 5
    "O_PBS": (3, 2, 6, 1),   # 5
    # CONVEX-HARVEST (plan Task 13, design §2): "take-profit multiple 3x-10x premium, plus
    # hold-to-expiry". The hold-to-expiry arm is this SAME ``toggle_optimize`` gene switched
    # off -- identical mechanism to the backspreads' "| to expiry" above, not a new one: with
    # the rule off, the position rides opt_dte/opt_time/expiry itself instead of a TP multiple.
    "O_CONVEX": (5, 3, 10, 1),   # 8
}

# ``opt_time`` (the ELAPSED-time exit, ``days_opened > N``) PER-KEY OVERRIDE (review finding,
# 2026-09-02). The shared debit/credit ``td`` band below (28 default, 10-45) was set for the
# 25-45-DTE structures the first grid searched, and it is authored ON BY DEFAULT everywhere --
# a real close trigger, not a loose gene. O_CONVEX's median entry is a ~300-DTE ticket
# (option_dte centre 240-480), so the SHARED band would close a lottery ticket 28 days into a
# thesis built to run for the better part of a year -- the same "wrong band for this tenor"
# defect ``_OPTION_DTE_EXIT_BANDS`` already exists to fix for the REMAINING-life exit, just on
# the ELAPSED-time exit instead. Fixed the SAME way: a wider band (90-360 step 30, 10 levels)
# AND authored OFF by default (the ``opt_sl_ml``/``_OPTION_SL_ML_AUTHORED_OFF`` removal idiom,
# not a flag -- see ``strategy_param_space._decode_rule_list``'s and
# ``rules_convert.live_actions_from_trade_rule``'s docstrings for why removal, not a flag) so a
# default/unsearched genome never closes the ticket at 28 days; the GA can still discover a
# time stop is worth it and turn the rule on.
_OPTION_TIME_EXIT_OVERRIDE = {
    "O_CONVEX": {"value": 180, "value_min": 90, "value_max": 360, "value_step": 30},
}
_OPTION_TIME_EXIT_AUTHORED_OFF = {"O_CONVEX"}

# ``opt_sl_ml`` AUTHORED OFF (still searched). Design §2 for O_ERN: "opt_sl_ml searchable,
# default OFF -- the thesis is binary; a stop mid-event amputates it", and the same sentence
# for the backspreads. The rule keeps its ``toggle_optimize`` gene, so the GA still explores
# both; what changes is the ruleset the launcher EMITS, which is what an unsearched run, a
# seeded live deploy and the persisted top-N ruleset all read.
#
# O_CONVEX (plan Task 13, design §2): "opt_sl_ml stop searchable with default OFF -- stopping
# a lottery ticket at a % of its premium amputates the convexity the strategy exists to buy.
# The GA may still discover a stop helps; it must not be imposed." Same mechanism, same
# reasoning as O_ERN/O_CBS/O_PBS above.
# O_PMCC (plan Task 6): the same reasoning one structure further on. Its max loss is the
# LEAPS debit less every credit collected, RESTAMPED downward at each roll, so a fixed % of it
# is a stop whose dollar level moves under the position -- and stopping a stock replacement at
# 50% of a floor that the overlay is steadily paying down amputates exactly the position the
# strategy exists to hold. Searchable, authored OFF.
_OPTION_SL_ML_AUTHORED_OFF = {"O_ERN", "O_CBS", "O_PBS", "O_CONVEX", "O_PMCC"}

# The exit that terminates an EVENT thesis: N days after the stamped earnings date. Design §2
# searches 0-2. NOT toggleable, unlike every other exit here, and that is the point -- O_ERN's
# whole thesis is "own vol across the print, then get out"; with this exit off the strategy is
# not O_ERN, it is an unmanaged straddle waiting for ``opt_dte``. The other exits stay
# toggleable beside it, so the GA can still choose to leave via a TP or the DTE floor first
# (first match wins).
_OPTION_EVENT_EXIT_BANDS = {
    "O_ERN": (1, 0, 2, 1),   # 3 levels
}

# --- GRID 2: THE TWO-EXPIRY OVERLAY RULES (design 2026-08-31 §4, plan Task 6) ---------------
#
# The keys whose OPEN_POSITIONS ruleset carries a roll loop. A set rather than a bare `== `
# check because ``O_CAL`` joins it in phase 2 with the identical machinery -- the calendar's
# short leg is rolled the same way, for the same reason, by the same action.
_OVERLAY_ROLL_KINDS = {"O_PMCC"}

# THE ROLL WINDOW, on the SHORT leg. Days before the overlay's own expiry at which it is bought
# back and re-sold. Design §2 says "rolled at expiry"; 1-7 rather than a band reaching 0 is a
# FILL-MODEL fact, not a preference: under next_bar_open an order placed on the expiry day
# fills the day AFTER the contract has already settled, so a 0 arm would not roll, it would be
# assigned. Default 3, step 1 (7 levels).
_OVERLAY_ROLL_DTE_BAND = {"value": 3, "value_min": 1, "value_max": 7, "value_step": 1}

# THE BUYBACK TRIGGER: roll early once N % of the overlay's own credit has decayed (design §4,
# "% of credit decayed -- searched"). 50-90 step 10 (5 levels): below 50 the roll pays the
# spread twice for premium it has not yet earned, and at 100 it never fires (an option rarely
# reaches exactly zero bid before expiry, and the DTE rule has it by then anyway).
_OVERLAY_BUYBACK_BAND = {"value": 70, "value_min": 50, "value_max": 90, "value_step": 10}

# THE DELTA FLOOR (design §4: "or (PMCC) LEAPS delta < ~0.50 (searched on/off)"). A stock
# replacement whose long has stopped tracking the underlying is no longer the position that was
# opened. 0.40-0.60 step 0.05 (5 levels) brackets the design's ~0.50 on both sides.
_OVERLAY_DELTA_FLOOR_BAND = {"value": 0.50, "value_min": 0.40, "value_max": 0.60,
                             "value_step": 0.05}


def _overlay_rules(kind: str):
    """The roll loop + the delta floor, for the keys that manage a two-expiry structure.

    THREE RULES, NOT ONE, and the split is forced rather than stylistic. Leaves inside one rule
    are ANDed (``rule_builders.tree_leaves`` flattens a tree into one trigger dict and
    ``TradeActionEvaluator`` requires all of them), so "roll at the expiry window OR at the
    buyback trigger" cannot be a nested OR -- it is two rules, exactly as ``opt_dte`` is its own
    rule rather than another leaf on ``opt_time``.

    THE TWO ROLL RULES CARRY ``continue_processing``: a bar that rolls the overlay must still
    reach the closing rules behind it, or a position could not be rolled and stopped out on the
    same day. The wheel's covered-call overlay is spliced the same way and for the same reason.

    ``pmcc_roll_dte`` is the one rule here WITHOUT a ``toggle_optimize`` gene, and that is the
    point (the same call ``opt_event`` makes for O_ERN): with the roll switched off a PMCC is
    not a PMCC, it is a diagonal waiting to have its short assigned. The BUYBACK trigger and the
    DELTA FLOOR are both genuinely optional refinements and keep their on/off genes.
    """
    if kind not in _OVERLAY_ROLL_KINDS:
        return []
    return [
        {"id": "pmcc_roll_dte", "action_type": "roll_pmcc_short",
         "continue_processing": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "roll_dte", "field": "short_leg_days_to_expiry", "op": "<=",
              "optimize": True, **_OVERLAY_ROLL_DTE_BAND}]}},
        {"id": "pmcc_roll_buyback", "action_type": "roll_pmcc_short",
         "toggle_optimize": True, "continue_processing": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "roll_buyback", "field": "credit_decayed_pct", "op": ">=",
              "optimize": True, **_OVERLAY_BUYBACK_BAND}]}},
        {"id": "pmcc_delta_floor", "action_type": "close_option", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "delta_floor", "field": "long_leg_delta", "op": "<",
              "optimize": True, **_OVERLAY_DELTA_FLOOR_BAND}]}},
    ]


# --- CSP ROLL (design docs/plans/2026-12-15-csp-roll-design.md §9) ---------------------------
#
# The keys whose OPEN_POSITIONS ruleset may ROLL the short put instead of closing it. Only the
# pure cash-secured put: O_WHEEL is built from ``_build_strategy_option("O_CSP")``, so it inherits
# these rules (behind its stock-phase guard, so the wheel's covered calls are never rolled) with
# the SAME gene keys -- a stage-1 O_CSP winner seeds an O_WHEEL space unchanged. A group key whose
# members include O_CSP gets none: its exit list is shared by structures a put roll cannot act on.
_CSP_ROLL_KINDS = {"O_CSP"}

#: Bands (value, min, max, step). The out roll's DTE trigger has NO band here: it is ``opt_dte``'s
#: own leaf (id ``dte``), so "roll at N DTE, close at N DTE if the roll is refused" is one gene.
#: |delta| of the held put at/above which the OUT roll fires; 1.10 is OFF (|delta| <= 1), the
#: authored value, so a genome that turns the out mode on searches the DTE trigger alone first.
_CSP_ROLL_DELTA_BAND = {"value": 1.10, "value_min": 0.40, "value_max": 1.10, "value_step": 0.10}
#: % of the put's original credit already captured at/above which the UP roll fires.
_CSP_ROLL_UP_CAPTURED_BAND = {"value": 50, "value_min": 30, "value_max": 80, "value_step": 10}
#: days to expiry the put must still have for an UP roll (rolling up into the gamma week is a
#: different trade: it re-sells risk with too little time to be paid for it).
_CSP_ROLL_UP_DTE_BAND = {"value": 14, "value_min": 7, "value_max": 28, "value_step": 7}
#: rolls already made on the transaction AT OR BELOW which another is allowed
#: (``option_roll_count <=``): 0..2, i.e. at most 1..3 rolls per position; authored 1 (two rolls).
#: Spelled ``<=`` from 0 rather than ``<`` from 1 so the band shares no level with the toggles
#: (1) -- the gene audit must be able to tell this gene's value from theirs.
_CSP_ROLL_COUNT_BAND = {"value": 1, "value_min": 0, "value_max": 2, "value_step": 1}
#: the roll's minimum net CREDIT, % of the put's original credit. Strictly above 0: the action
#: refuses any debit or even-money roll whatever this says; the gene can only raise the bar.
_CSP_ROLL_MIN_CREDIT_BAND = {"option_roll_min_credit_pct": 10.0,
                             "option_roll_min_credit_pct_optimize": True,
                             "option_roll_min_credit_pct_min": 5.0,
                             "option_roll_min_credit_pct_max": 50.0,
                             "option_roll_min_credit_pct_step": 5.0}
#: The action's own HARD CAP on executed rolls per position (review 2026-12-15 I6). The action
#: refuses without one; it is authored, NOT a gene: 3 is the top of the ``roll_count`` band
#: (``<= 2`` -> at most 3 rolls), so the GA-searched condition is always the binding cap and the
#: gene count is unchanged. It only bites on a hand-edited rule that drops the condition.
_CSP_ROLL_MAX_COUNT = 3


def _csp_roll_rules(kind: str):
    """The cash-secured put's ROLL rules: up for a credit when the put has decayed, out for a
    credit at the DTE window or when it is tested. Placed FIRST in the exit list (ahead of every
    profit / stop / DTE close), in the TradeRule shape so the rule-level markers survive.

    THREE RULES, NOT ONE: leaves inside a rule are ANDed and a nested OR is silently ANDed, so
    "out at N DTE OR when tested" is two rules, exactly the ``_overlay_rules`` split.

    SWITCHED BY THE EXISTING AUTHORED-OFF TOGGLE CONVENTION (``_OPTION_SL_ML_AUTHORED_OFF``):
    each rule is ``enabled: False`` + ``toggle_optimize``, so ``decode_params`` DROPS it unless
    its ``exit:<rid>:enabled`` gene decodes to 1 -- absent (every genome that predates the roll)
    or 0 (the authored value) gives the ruleset built before the roll existed, byte for byte.
    The two OUT rules share their genes through ``gene_rule_id`` = ``csp_roll_out`` (the DTE
    rule's own id, the regime-split idiom), so there are exactly TWO switches:
    ``exit:csp_roll_out:enabled`` and ``exit:csp_roll_up:enabled`` = off / out / up / both.

    ``continue_processing``: a REFUSED roll (no credit, no contract, not affordable...) must
    still reach the closes behind it on the same bar -- that is the fall-through. A roll that
    WENT OUT suppresses those closes for its transaction in the evaluator (it replaced them).

    Genes (8): the two toggles, each kind's ``a0:option_roll_min_credit_pct`` floor, roll_delta
    (out), roll_up_captured + roll_up_dte (up), roll_count (both). The out roll's DTE trigger
    reuses ``opt_dte``'s ``cond:dte:value`` (same id, same band, same authored value).
    """
    if kind not in _CSP_ROLL_KINDS:
        return []
    from app.services.strategy_param_space import (
        CSP_ROLL_OUT_RULE_ID, CSP_ROLL_OUT_TESTED_RULE_ID, CSP_ROLL_UP_RULE_ID, GENE_RULE_ID_MARKER,
    )

    dte_default, dte_lo, dte_hi, dte_step = _OPTION_DTE_EXIT_BANDS.get(kind, (21, 0, 21, 3))

    def count_leaf():
        return {"id": "roll_count", "field": "option_roll_count", "op": "<=", "optimize": True,
                **_CSP_ROLL_COUNT_BAND}

    def rule(rid, action_type, leaves, gene_rule_id=None):
        out = {"id": rid, "enabled": False, "toggle_optimize": True, "continue_processing": True,
               "conditions": {"type": "AND", "conditions": leaves + [count_leaf()]},
               "actions": [{"action_type": action_type, **_CSP_ROLL_MIN_CREDIT_BAND,
                            "option_roll_max_count": _CSP_ROLL_MAX_COUNT}]}
        if gene_rule_id is not None:
            out[GENE_RULE_ID_MARKER] = gene_rule_id
        return out

    return [
        rule(CSP_ROLL_UP_RULE_ID, "roll_short_put_up", [
            {"id": "roll_up_captured", "field": "credit_decayed_pct", "op": ">=",
             "optimize": True, **_CSP_ROLL_UP_CAPTURED_BAND},
            {"id": "roll_up_dte", "field": "days_to_expiry", "op": ">=",
             "optimize": True, **_CSP_ROLL_UP_DTE_BAND}]),
        rule(CSP_ROLL_OUT_RULE_ID, "roll_short_put_out", [
            {"id": "dte", "field": "days_to_expiry", "op": "<=", "value": dte_default,
             "optimize": True, "value_min": dte_lo, "value_max": dte_hi,
             "value_step": dte_step}]),
        rule(CSP_ROLL_OUT_TESTED_RULE_ID, "roll_short_put_out", [
            {"id": "roll_delta", "field": "short_leg_delta", "op": ">=",
             "optimize": True, **_CSP_ROLL_DELTA_BAND}],
             gene_rule_id=CSP_ROLL_OUT_RULE_ID),
    ]


def _option_exit_rules(kind: str):
    """Close the held option at a premium-profit TP, an ELAPSED-time exit and a
    REMAINING-life (DTE) exit — all optimizable + on/off-toggleable. (CLOSE on the held
    option position via ``close_option``.)

    Bands differ by payoff profile. DEBIT kinds get a WIDE TP band (default 100%, range
    25-200%): long premium lives off the right tail — a 25-75% cap truncates the few big
    winners that pay for the many small losers (v6 OS1 evidence: the GA disabled O_LC/O_LP
    outright and converged to barely-trading configs). CREDIT kinds keep the tastytrade-style
    tight band (default 50% of credit) and additionally get a toggleable STOP-LOSS at -100%
    of credit (range -200..-50) so the GA can manage the short-premium left tail (v6 OS2/OS3:
    56-87% win rate but only 3.8-18% TR — small wins eaten by uncapped losers).

    ``opt_dte`` (``days_to_expiry <= N``) is the roll-at-DTE exit, and it is NOT split by
    payoff profile — one band for debit and credit alike.

    WHICH LEG IT READS: for a strategy declared multi-expiry in
    ``option_expiry.MULTI_EXPIRY_OPTION_STRATEGIES`` (``pmcc``), ``days_to_expiry`` reads the
    LONG leg — the structure-exit / roll-floor question, so a PMCC is not closed merely
    because its short overlay is expiring on schedule. (``option_lifecycle._dte`` asks the
    other question, the roll WINDOW, and reads the SHORT leg.) Single-expiry structures are
    unaffected, and mixed expiries on an UNDECLARED strategy stay unevaluable.

    * ``days_opened`` cannot express it. The entry DTE window is itself a gene
      (``option_dte``, decoded to a >= 14-day-wide window), so "28 days after opening"
      lands on a different remaining life in every trial. Elapsed and remaining are
      different quantities the moment the entry tenor moves.
    * Until this rule existed, roll-at-DTE lived only inside the hardcoded
      ``OptionPortfolioManager``: no other expert could roll and the GA could not optimise
      the roll point at all.
    * Both profiles want it. Short premium wants out of the terminal gamma window (21 DTE
      is the tastytrade convention for 30-45 DTE structures); long premium wants out of
      the terminal theta cliff. Gating it on ``_DEBIT_OPTION_KINDS`` like the TP band
      would be denying half the grid an exit that applies to it.

    Band: 0..21 step 3 (8 levels), default 21, toggleable. It must REACH 0 — a 0DTE arm's
    only exit criterion is "close on the expiry day" — and 21 is the natural cap: the
    grid's entry windows bottom out near 10-13 DTE (``option_dte`` centre 20 with a
    +/-10 half-width), so a higher threshold only buys a degenerate open-and-immediately-
    close region that burns GA budget. Step 3 lands exactly on the conventional 21 / 14 /
    7 / 0 points without inflating the search.

    ``opt_sl_ml`` (``loss_pct_of_max_loss > N``) is the max-loss-scaled stop, emitted only
    for strategies with at least one MEASURED-max-loss structure — see the inline comment at
    its append site and ``_UNDEFINED_RISK_MEMBERS`` for the applicability derivation.
    """
    debit = kind in _DEBIT_OPTION_KINDS
    dte_default, dte_lo, dte_hi, dte_step = _OPTION_DTE_EXIT_BANDS.get(kind, (21, 0, 21, 3))
    tp = ({"value": 100, "value_min": 25, "value_max": 200, "value_step": 25} if debit
          else {"value": 50, "value_min": 25, "value_max": 75, "value_step": 5})
    td = _OPTION_TIME_EXIT_OVERRIDE.get(kind) or (
        {"value": 28, "value_min": 10, "value_max": 45, "value_step": 5} if debit
        else {"value": 21, "value_min": 10, "value_max": 35, "value_step": 5})
    opt_time = {"id": "opt_time", "action_type": "close_option", "toggle_optimize": True,
                "conditions": {"type": "AND", "conditions": [
                    {"id": "td", "field": "days_opened", "op": ">",
                     "optimize": True, **td}]}}
    # See _OPTION_TIME_EXIT_OVERRIDE's comment: O_CONVEX authors this OFF (removal idiom, not
    # a flag) so a default/unsearched genome never closes a ~300-DTE ticket at the shared
    # 25-45-DTE band's 28-day default.
    if kind in _OPTION_TIME_EXIT_AUTHORED_OFF:
        opt_time["enabled"] = False
    # THE OVERLAY RULES GO FIRST (design §4, plan Task 6). Front placement is the O_WHEEL
    # idiom and it is load-bearing here for the same reason: ``opt_tp`` and ``opt_time``
    # compare fields a PMCC also carries, so either could match on the very bar the overlay is
    # due and break the walk with a close_option before the roll was ever reached. The roll
    # rules carry ``continue_processing``, so the closes behind them still run on the same bar.
    # THE CSP ROLL RULES GO FIRST TOO (design 2026-12-15 csp-roll §9), for the overlay's reason:
    # opt_tp / opt_sl / opt_dte read fields the put carries on the very bar a roll is due. They
    # are authored off (toggle genes) and continue_processing; see _csp_roll_rules.
    rules = _overlay_rules(kind) + _csp_roll_rules(kind) + [
        {"id": "opt_tp", "action_type": "close_option", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "tp", "field": "profit_loss_percent", "op": ">",
              "optimize": True, **tp}]}},
        opt_time,
        # Its OWN rule, not another leaf on opt_time: leaves inside one rule are ANDed, so
        # folding it in would demand "held N days AND M days left" and would cost the DTE
        # exit its own on/off gene.
        {"id": "opt_dte", "action_type": "close_option", "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "dte", "field": "days_to_expiry", "op": "<=", "value": dte_default,
              "optimize": True, "value_min": dte_lo, "value_max": dte_hi,
              "value_step": dte_step}]}},
    ]
    # GRID 2: the take-profit MULTIPLE (backspreads). Its own rule, not another leaf on
    # ``opt_tp``: leaves inside one rule are ANDed, so folding it in would demand BOTH
    # thresholds at once and cost each its own on/off gene -- the identical reasoning that
    # gave ``opt_dte`` its own rule.
    tp_mult = _OPTION_TP_MULTIPLE_BANDS.get(kind)
    if tp_mult is not None:
        mdef, mlo, mhi, mstep = tp_mult
        rules.append(
            {"id": "opt_tp_mult", "action_type": "close_option", "toggle_optimize": True,
             "conditions": {"type": "AND", "conditions": [
                 {"id": "tp_mult", "field": "profit_multiple_of_premium", "op": ">=",
                  "value": mdef, "optimize": True, "value_min": mlo, "value_max": mhi,
                  "value_step": mstep}]}})
    # GRID 2: the EVENT exit (O_ERN). Reads ``days_after_event``, which is stamped from the
    # recommendation's own event date -- never a second calendar lookup -- and can therefore
    # never fire on a position whose recommendation carried no event.
    ev = _OPTION_EVENT_EXIT_BANDS.get(kind)
    if ev is not None:
        edef, elo, ehi, estep = ev
        rules.append(
            {"id": "opt_event", "action_type": "close_option",
             "conditions": {"type": "AND", "conditions": [
                 {"id": "days_after", "field": "days_after_event", "op": ">=",
                  "value": edef, "optimize": True, "value_min": elo, "value_max": ehi,
                  "value_step": estep}]}})
    if not debit:
        rules.append(
            {"id": "opt_sl", "action_type": "close_option", "toggle_optimize": True,
             "conditions": {"type": "AND", "conditions": [
                 {"id": "sl", "field": "profit_loss_percent", "op": "<", "value": -100,
                  "optimize": True, "value_min": -200, "value_max": -50, "value_step": 25}]}})
    # ``opt_sl_ml`` -- close when the loss reaches N% of the structure's MEASURED max loss
    # (design 2026-08-29 S6). A SEPARATE rule, not a "basis" gene on ``opt_sl``: the sensible
    # threshold range differs by basis (-200..-50% of credit vs 25..75% of max loss), so one
    # threshold gene would need a domain conditional on another gene; two independently
    # toggleable rules let the GA select the basis the way it already selects
    # opt_tp/opt_time/opt_dte/opt_sl -- by toggling which rule is live. Both stops may be live
    # at once; first match wins, as the OPEN_POSITIONS ruleset already does. They are
    # correlated but not redundant: N% of max loss is scale-free (always that fraction of the
    # defined risk) while -100% of credit drifts with however much credit the trial collected.
    #
    # Emitted only where at least one of the strategy's structures has a MEASURED max loss
    # (see _UNDEFINED_RISK_MEMBERS for the corrected per-structure derivation). A group emits
    # it if ANY member is measured -- the exit list is shared, and on an unbounded member's
    # positions the condition self-disarms for want of a persisted max_loss_per_contract, so
    # dropping the rule would deny the measured members a stop to protect the ones that never
    # had a denominator anyway.
    members = _OPTION_GROUPS.get(kind, [kind])
    if any(m not in _UNDEFINED_RISK_MEMBERS for m in members):
        sl_ml = {"id": "opt_sl_ml", "action_type": "close_option", "toggle_optimize": True,
                 "conditions": {"type": "AND", "conditions": [
                     {"id": "sl_ml", "field": "loss_pct_of_max_loss", "op": ">",
                      "value": 50, "optimize": True,
                      "value_min": 25, "value_max": 75, "value_step": 5}]}}
        # GRID 2: AUTHORED off for the binary-thesis keys (see _OPTION_SL_ML_AUTHORED_OFF).
        # ``enabled`` is a RULE-level key (rule_models._RULE_LEVEL_KEYS) and TradeRule keeps
        # unknown keys verbatim, so it survives normalisation into the emitted ruleset. The
        # ``toggle_optimize`` gene is untouched -- this changes the DEFAULT, not the search.
        if kind in _OPTION_SL_ML_AUTHORED_OFF:
            sl_ml["enabled"] = False
        rules.append(sl_ml)
    return rules


def _build_strategy_option(kind: str):
    """A pure-option Strategy on the unified rule model: ONE entry TradeRule whose action IS
    the option action config (bullish+flat+confidence gate; no equity leg — the engine's
    entry-option path submits the option directly), exits = close at +50% / time. The option
    action config is ALSO carried as the transient ``entry_action`` attribute (not a mapped
    column, never persisted): the run-config assembly threads it into the backtest block,
    where it marks the run as an options run. It no longer routes the entry: since plan
    2026-09-25 E1 the engine routes each fired entry by its own actions
    (``trade_cycle.entry_route``), and this rule's action is the option."""
    from app.models.strategy import Strategy
    from ba2_common.core.rule_models import normalize_trade_rules, trade_rules_from_legacy

    option_action = _option_entry_action_for(kind)
    entry_rules = normalize_trade_rules([_option_entry_rule(kind)])
    exit_rules = trade_rules_from_legacy(exit_conditions=_option_exit_rules(kind))["exit_rules"]
    s = Strategy(name=kind, entry_rules=entry_rules, exit_rules=exit_rules)
    s.entry_action = option_action  # type: ignore[attr-defined]
    return s


# --- price-vs-analyst-target entry gates: REMOVED 2026-08-27, do not re-add ------------------
#
# The option entry rule used to carry FOUR gates on ``price_vs_target_low_percent`` /
# ``price_vs_target_high_percent`` (two floor+width bands, chained through
# ``value_offset_from``). They are gone, replaced by the single ``_expected_profit_gate`` below,
# for a reason that no amount of re-parameterising could fix:
#
#   ``PriceVsTargetLowCondition`` / ``PriceVsTargetHighCondition`` are hard-keyed to
#   ``expert_recommendation.data["FMPRating"]["target_low"|"target_high"]``. ONLY FMPRating
#   writes that key. Under any other expert — DeterministicScorer, or anything the grid adds
#   later — all four gates fail CLOSED, so 8 of ~28 genes per structure were dead weight and any
#   genome that switched one ON traded nothing and scored the zero-trade sentinel.
#
# The earlier work on these gates (OPT-C5's 25.8 %-guaranteed-empty joint space, OPT-C12's
# inert -20..+20 high-target window) was real, but it was optimising the shape of a gate that
# only one expert can answer at all. ``expected_profit_percent`` is non-nullable on
# ``ExpertRecommendation`` and carries the same "how far from here to the target" information,
# so one expert-independent gate replaces the four.
#
# Removing them also removed the launcher's ONLY user of ``value_offset_from``. That mechanism
# resolves its base id against the GLOBAL gene map, so a shared condition id (see the
# ``shared-*`` leaves) would have silently coupled members across a family — keep it unused
# here. The mechanism itself is still exercised by
# tests/test_strategy_param_space_value_offset_from.py.


# --- implied-volatility-rank entry gate (OPT-C1 / OPT-C4-of-R3) -----------------------------
#
# `iv_rank` is the one genuinely BOUNDED (0-100), symbol-COMPARABLE option quantity the
# platform owns. It is fully implemented (TradeConditions.IVRankCondition,
# BacktestAccount.get_iv_rank, OptionsAccountInterface._iv_rank_from_series), registered in
# every condition registry (ExpertEventType.N_IV_RANK, get_numeric_event_values, CONDITION_MAP,
# rule_builders.FIELD_EVENT, rules_export_import._FIELD_ABBR) -- and until now NO GRID BUILT A
# LEAF FOR IT. Measured across all 19 built option strategies before this change: 256 condition
# leaves, 499 genes, ZERO iv_rank leaves and ZERO iv_rank genes.
#
# THE TWO HALVES MUST ASK FOR OPPOSITE THINGS (OPT-C4). A premium SELLER wants implied vol
# expensive; a premium BUYER wants it cheap. The GA's gene space never searches a condition's
# OPERATOR -- only its threshold and its ON/OFF flag -- so a single shared gate could only ever
# express ONE of those theses, and the other half would be gated on the opposite of what it
# wants. The operator is therefore SET PER HALF, from the same debit/credit split the exit
# bands already use, and each half gets its own searched window:
#
#     debit  (long premium)  iv_rank <  V   V in 10..60   "only buy vol when it is cheap"
#     credit (short premium) iv_rank >  V   V in 20..70   "only sell vol when it is expensive"
#
# matching the documented recipes in rules_documentation.py ("Buy calls only in cheap
# volatility: iv_rank <= 30", "Sell premium when iv_rank is high").
#
# FAIL-CLOSED, and that is deliberate. `IVRankCondition` returns False for EVERY operator when
# the rank is unavailable (fewer than IV_RANK_MIN_SAMPLES=5 usable ATM-IV points -- the case on
# any options cache built before the greeks columns existed). So an individual that switches
# this gate ON against a cache with no IV trades NOTHING and scores the zero-trade sentinel.
# That is the correct reading of "we cannot measure the entry criterion", not a bug: the
# alternative (treat unknown IV as passing) would let the GA collect the gate's credit while
# never actually applying it. The gate carries its own ``toggle_optimize`` gene, so the search
# can and will switch it off where the data is not there.
_IV_RANK_GATE = {
    True:  {"op": "<", "value": 30.0, "value_min": 10.0, "value_max": 60.0},   # debit
    False: {"op": ">", "value": 60.0, "value_min": 20.0, "value_max": 70.0},   # credit
}
_IV_RANK_STEP = 5.0

# PER-MEMBER OVERRIDE of the half's WINDOW. Only the window: the OPERATOR still comes from the
# half, and that is deliberate rather than incidental. "Which way does this gate point" is the
# one thing the debit/credit partition exists to answer, the GA never searches an operator, and
# ``test_launcher_iv_rank_gene`` re-derives the expected direction from the structure's own
# action_type precisely so a per-member operator cannot drift from its half. The design writes
# O_ERN's gate as "iv-rank <= X"; at a step of 5 on a continuous 0-100 rank, ``<=`` and ``<``
# differ on exactly one point and buy nothing, so the half's ``<`` stands.
#
# WHAT DOES MOVE is the ceiling. O_ERN (design 2026-08-31 §2): "iv-rank entry gate (only when
# iv-rank <= X, X searched 30-70 or off -- buying vol only when it is not already bid)". An
# earnings straddle is bought INTO a vol run-up by construction, so the debit default's 60
# ceiling would refuse most real prints; 70 is the design's number.
#
# THE FLOOR STAYS AT THE PLATFORM'S 10, NOT THE DESIGN'S 30 -- a deliberate SUPERSET, recorded
# because it is a departure from the design's literal band. Every debit member must be able to
# demand a genuinely cheap rank (``test_the_debit_half_can_demand_a_genuinely_low_rank`` pins
# min <= 20 across the whole half); a 30 floor would leave O_ERN's buyer unable to express
# "only when vol is actually cheap", which is half of the gate's own thesis. The design's
# 30-70 region is entirely inside 10-70, so nothing it asked for is lost -- the search is 13
# levels instead of 9.
_IV_RANK_GATE_OVERRIDE = {
    "O_ERN": {"value": 50.0, "value_min": 10.0, "value_max": 70.0},  # 13 levels
}


def _iv_rank_gate(m: str, member: str) -> dict:
    """The iv_rank entry gate leaf for member prefix ``m`` (see above)."""
    # SCOPE NOTE, LATENT AND DELIBERATELY NOT FIXED (2026-08-31). This bare boolean index is
    # the same fail-open shape ``_apply_option_selection_weight_genes`` refuses by raising:
    # a member in NEITHER half indexes False and silently takes the CREDIT thesis ("sell vol
    # when it is expensive"), which is backwards for a long-premium structure such as O_PP.
    # It is unreachable today — the debit/credit partition over ``_OPTION_STRATS`` is asserted
    # total at import, and O_CC/O_PP are overlays outside ``_OPTION_STRATS`` that build via
    # their own equity-entry builders and never reach ``_option_entry_rule`` — so this stays a
    # note rather than a behaviour change: closing it belongs with whatever relaxes the
    # partition, not with a docs pass. ``_iv_rv_gate`` carries the identical shape.
    # The HALF decides the operator; a per-member override may only move the WINDOW (see
    # _IV_RANK_GATE_OVERRIDE's note). Dropping ``op`` from the override rather than letting
    # it win is what makes that a rule instead of a convention: an override that grew one
    # would be ignored, loudly, by every direction test that re-derives the expected operator
    # from the structure's own action_type.
    spec = dict(_IV_RANK_GATE[member in _DEBIT_OPTION_MEMBERS])
    spec.update({k: v for k, v in _IV_RANK_GATE_OVERRIDE.get(member, {}).items()
                 if k != "op"})
    return {"id": f"{m}-iv_rank", "field": "iv_rank", "op": spec["op"],
            "value": spec["value"], "optimize": True,
            "value_min": spec["value_min"], "value_max": spec["value_max"],
            "value_step": _IV_RANK_STEP, "toggle_optimize": True}


# --- volume / volatility entry gates --------------------------------------------------------
#
# RELATIVE VOLUME. The UNDERLYING's volume over its own trailing 20-bar average (current bar
# excluded). One direction for both halves -- real participation behind the signal is a
# confirmation whether you are buying or selling premium -- so the searched threshold is the
# only per-half difference, and there is none. The authored default sits at the permissive end.
#
# 0.5..1.5, NOT 0.5..3.0 (plan 2026-09-24 Task 12; new grid runs only). The old ceiling was
# authored, and the upper half of it was dead search space: measured in the O_LP diagnosis
# (docs/findings-2026-09-24-deterministicscorer-bearish-options.md), the SELL-signal bars'
# median relative volume is 0.88 and only ~5% sit above 1.5, so a genome above 2 lost 97% of
# the entries left after the other gates and one at 2.5 blocked ~everything. The GA could learn
# that, but only by burning early generations on genomes that never trade. 1.5 still demands
# "clearly busier than usual"; the 0.5 floor and the 0.25 step (five levels) are unchanged.
#
# Not volume/OPEN INTEREST, which would be the better CONTRACT-level unusual-activity signal:
# `open_interest` is NULL on every cached option row (see option_selector.passes_liquidity), so
# it is not computable here today.
_RELATIVE_VOLUME_GATE = {"value": 0.5, "value_min": 0.5, "value_max": 1.5, "value_step": 0.25}

# IV / REALISED VOL -- the variance risk premium, i.e. the actual edge in premium selling: you
# are paid implied and you pay out realised. OPPOSITE PER HALF for the same reason as iv_rank
# (the gene space never searches an operator): a seller wants the ratio HIGH, a buyer wants it
# LOW. The authored value is each half's PERMISSIVE end, and "no edge here" is the gate's
# OFF toggle.
#
# THE RANGE IS PER HALF (plan 2026-09-24 Task 12; new grid runs only). Both halves searched
# 0.8..1.6 until then. The DEBIT floor rises to 1.0: a buyer's "<" gate below parity demands
# implied vol be well UNDER realised, which is rare -- measured in the O_LP diagnosis
# (docs/findings-2026-09-24-deterministicscorer-bearish-options.md), `iv_rv < 0.8` dropped 79%
# of the entries where it was enabled -- so the 0.8..1.0 slice mostly produced genomes that
# never trade. At 1.0 the strictest debit genome still asks "implied no dearer than realised".
# The CREDIT half keeps 0.8..1.6: nothing measured argues for moving it. Step 0.1 on both
# (seven debit levels, nine credit). Each authored value stays inside its own range.
_IV_RV_GATE = {
    # debit: buy premium only when it is cheap vs realised
    True:  {"op": "<", "value": 1.6, "value_min": 1.0, "value_max": 1.6, "value_step": 0.1},
    # credit: sell premium only when it is genuinely rich
    False: {"op": ">", "value": 0.8, "value_min": 0.8, "value_max": 1.6, "value_step": 0.1},
}


def _relative_volume_gate() -> dict:
    """The relative-volume entry gate leaf. SHARED across every member of a group.

    Shared because its semantics genuinely do not vary by structure: real participation behind
    the signal confirms a trade whether you are buying or selling premium, and this gate has no
    per-half difference at all -- it was replicated per member as pure duplication.

    Contrast ``_iv_rank_gate`` / ``_iv_rv_gate``, which must stay per-member: their operator
    flips between debit and credit halves and the GA never searches an operator, so one shared
    node cannot express both.

    The id is deliberately the same in a SINGLE-structure job and in a group, so a stage-1
    winner's gene keys survive being encoded into the stage-2 group space. Sharing is safe on
    both sides of the fence: ``decode_params`` builds ONE ``cond_by_id`` map for the whole
    strategy and ``_apply_to_tree`` substitutes by node id, so one gene lands on every member's
    leaf; and the engine's ``triggers_from_condition_tree`` keys triggers by POSITION within a
    single rule (``cond_0``, ``cond_1``, ...), never by condition id, so duplicate ids across
    sibling rules cannot collide when the ruleset is seeded.
    """
    return {"id": "shared-rel_volume", "field": "relative_volume", "op": ">",
            "optimize": True, "toggle_optimize": True, **_RELATIVE_VOLUME_GATE}


def _iv_rv_gate(m: str, member: str) -> dict:
    """The IV/realised-vol entry gate leaf for member prefix ``m``."""
    # Same latent fail-open as ``_iv_rank_gate`` — an unclassified member indexes False and
    # takes the credit thesis. See that function's SCOPE NOTE; unreachable for the same
    # reason, and left unchanged for the same reason.
    spec = _IV_RV_GATE[member in _DEBIT_OPTION_MEMBERS]
    return {"id": f"{m}-iv_rv", "field": "iv_to_realized_vol", "op": spec["op"],
            "value": spec["value"], "optimize": True, "toggle_optimize": True,
            "value_min": spec["value_min"], "value_max": spec["value_max"],
            "value_step": spec["value_step"]}


# EXPECTED PROFIT — the entry's only signal-strength gate, and the ONLY one every expert can
# answer. `ExpertRecommendation.expected_profit_percent` is non-nullable, so an expert cannot
# omit it; `target_price` is nullable and DERIVES from it when absent (see the field's own
# description), so the two are the same signal and this gate covers both.
#
# It REPLACES the four price_vs_target_* gates. Those read
# `expert_recommendation.data["FMPRating"]["target_low"]` via a hard-keyed condition, and only
# FMPRating writes that key — so under DeterministicScorer (or any future expert) all four
# failed CLOSED, taking 8 of ~28 genes per structure with them and making any genome that
# enabled one trade nothing.
#
# Range is AUTHORED, not measured: 2-20% brackets "any positive edge" through "a call the expert
# is loud about", and the grid searches the threshold. Re-centre it on the realised
# expected_profit distribution once a grid has run.
_EXPECTED_PROFIT_GATE = {"value": 5.0, "value_min": 2.0, "value_max": 20.0, "value_step": 2.0}


def _expected_profit_gate(m: str) -> dict:
    """The expected-profit entry gate leaf for member prefix ``m``."""
    return {"id": f"{m}-exp_profit", "field": "expected_profit_target_percent", "op": ">",
            "optimize": True, "toggle_optimize": True, **_EXPECTED_PROFIT_GATE}


# --- the EVENT entry window (grid 2, O_ERN) -------------------------------------------------
#
# The design's timing split (§9): the EXPERT owns the ranking and surfaces every event inside
# a fixed look-ahead (``earnings_days_look``, a plain setting); the STRATEGY owns the timing,
# as ONE searched gene. Entry fires at most X days before the print, X in 1..5.
#
# THE FIELD IS ``rec_days_to_earnings``, NOT ``days_to_earnings`` (amendment 3). The latter is
# the legacy condition that goes and FETCHES a calendar; this one reads the number the
# recommendation was STAMPED with, so the entry decision and the expert's ranking cannot
# disagree about when the print is, and a recommendation with no stamp can never fire.
#
# NOT toggleable, deliberately, and it is the same call ``-flat`` gets: with the window off,
# the strategy buys straddles on every bar the expert publishes, which is not O_ERN with a
# gate disabled -- it is a different strategy. The GA has one timing knob here, not two.
_EVENT_ENTRY_MEMBERS = {"O_ERN"}
_EVENT_ENTRY_DAYS = {"value": 3, "value_min": 1, "value_max": 5, "value_step": 1}


def _days_to_earnings_gate(m: str) -> dict:
    """The days-before-earnings entry gate leaf for member prefix ``m``."""
    return {"id": f"{m}-days_to_earnings", "field": "rec_days_to_earnings", "op": "<=",
            "optimize": True, **_EVENT_ENTRY_DAYS}


def _low_confidence_gate(m: str) -> dict:
    """The LOW-conviction entry gate leaf for the non-directional members (``m`` = prefix).

    The mirror of ``shared-gate_confidence``, which is hardcoded ``confidence > X`` at every
    call site because the GA's gene space searches a condition's threshold and its enabled
    flag but NEVER its operator. That fixed operator is why "enter only when conviction is
    LOW" was unreachable: there was no leaf spelling ``<=``. This is that leaf.

    WHY IT IS THE RIGHT GATE FOR A NO-MOVEMENT STRUCTURE. DeterministicScorer's confidence is
    not an independent axis -- ``confidence_from_score`` is ``max(5, 100*min(1,|final|))``, a
    pure function of the composite score's MAGNITUDE. So low confidence IS "the composite sits
    near zero", i.e. the model sees no move in either direction. That is the precondition a
    straddle/strangle seller wants, and no other gate in the vocabulary expresses it: the
    neutral FLAG says the action bucket was HOLD, this says the conviction behind it was
    small, and they are not the same statement.

    NOT ``shared-``: unlike conviction-above-a-bar, which means the same thing to every
    structure, this leaf only exists for the members in ``_NEUTRAL_ENTRY_MEMBERS``, so a
    shared id would create a gene that most members never carry.

    RANGE 10-70 (operator call 2026-09-19, widened from 5-30). The floor is 10 rather than
    ``confidence_from_score``'s own floor of 5 because a threshold AT the floor admits nothing
    a directional action can produce; the ceiling is 70 so the search can also express a LOOSE
    "anything but high conviction" gate, not only a strict one. Note the interaction with
    ``_clamp_confidence_genes``: for DeterministicScorer the ceiling is clamped to 50 (its
    confidence tops out near 56), so this gene searches 10-50 under that expert and the full
    10-70 under one that can reach 100. That clamp is what stops the loose end of the range
    becoming a gate that admits everything.

    ``toggle_optimize=True`` like every optional gate: the GA decides whether low conviction
    is actually a precondition, rather than the launcher asserting it.
    """
    return {"id": f"{m}-low_confidence", "field": "confidence", "op": "<=", "value": 30,
            "optimize": True, "value_min": 10, "value_max": 70, "value_step": 5,
            "toggle_optimize": True}


def _assert_option_expiry_clears_event_window(kind: str) -> None:
    """The straddle's expiry must land AFTER the print (amendment 2).

    Implicit is not pinned. The constraint held only because the authored DTE numbers happened
    to sit above the entry window, and nothing re-checked it when either band moved -- so a
    later widening of ``option_dte_min_range`` (or of the entry gene's ceiling) would quietly
    start emitting genomes that buy an expiry the earnings print outlives, i.e. a vol bet
    settled BEFORE the event it is a bet on. Those genomes would trade, score, and look like
    evidence about O_ERN.

    Derived from the tables rather than restated: ``_apply_option_dte`` decodes the gene as a
    window CENTRE and subtracts a half-width fixed by the AUTHORED window, so the MINIMUM
    ``dte_min`` any genome can decode to is ``option_dte_min_range - hw``. That must exceed
    the entry gene's own CEILING (the largest number of days before the print an entry may
    fire), which is what makes the expiry strictly later than the event on every genome.

    Raises at IMPORT, where a bad table is a code error, rather than at decode, where it would
    be one refused genome in a population of 40 -- and 39 scored ones.
    """
    cfg = _OPTION_STRATS[kind]
    base_min, base_max = int(cfg["option_dte_min"]), int(cfg["option_dte_max"])
    hw = max(int((base_max - base_min) // 2) if base_max > base_min else 0, 7)  # _apply_option_dte
    lowest_dte_min = max(0, int(cfg["option_dte_min_range"]) - hw)
    entry_ceiling = int(_EVENT_ENTRY_DAYS["value_max"])
    if lowest_dte_min <= entry_ceiling:
        raise RuntimeError(
            f"{kind}: the option_dte gene can decode to dte_min={lowest_dte_min} "
            f"(option_dte_min_range={cfg['option_dte_min_range']} minus the half-width "
            f"{hw} that _apply_option_dte derives from the authored window "
            f"[{base_min},{base_max}]), which is NOT strictly greater than the "
            f"{entry_ceiling}-day entry ceiling (_EVENT_ENTRY_DAYS['value_max']). Such a "
            f"genome buys an expiry that can settle BEFORE the earnings print it is a bet "
            f"on. Raise option_dte_min_range, widen the authored window, or lower the entry "
            f"ceiling -- see design 2026-08-31 §2 and plan Task 10 amendment 2.")


for _ern_kind in sorted(_EVENT_ENTRY_MEMBERS):
    _assert_option_expiry_clears_event_window(_ern_kind)


# Strategy kinds whose OWN rules manage stock delivered by an option assignment, and which
# therefore need the backtest to STOP liquidating that stock at the next bar's open. Only the
# wheel: its covered-call overlay is gated on ``has_assigned_shares``, so the assigned shares
# are the position it exists to manage.
#
# PER-STRATEGY, not a CLI flag. The switch is a property of what the ruleset does, not an
# operator preference -- a flag would let an O_CSP grid hold stock nothing in it can sell, which
# is the orphaned-stock blow-up the liquidation exists to prevent. Keeping the set here means
# --- the OPTION SPREAD MODEL (plan Part F) --------------------------------------------------
#
# The spread an option fill pays is the DECISION bar's real NBBO when it has one, else a power
# law calibrated on 2020-2023 ThetaData EOD quotes (ba2_common.core.option_spread_model, whose
# SPREAD_MODEL_VERSION names it). The old percent-of-premium formula stays reachable, but only
# EXPLICITLY: passing --option-spread-pct and/or --option-spread-min-tick selects it (with the
# other knob at its old default), as does --option-spread-model legacy-pct.
_LEGACY_OPTION_SPREAD_PCT = 5.0
_LEGACY_OPTION_SPREAD_MIN_TICK = 0.02


def _add_option_spread_args(p) -> None:
    """``--option-spread-model`` and the legacy ``--option-spread-pct/--min-tick`` overrides,
    shared by ``optimize`` and ``optimize-batch`` so the two cannot drift apart."""
    from ba2_common.core.option_spread_model import SPREAD_MODEL_VERSION, SPREAD_MODELS
    p.add_argument("--option-spread-model", default=SPREAD_MODEL_VERSION, choices=SPREAD_MODELS,
                   help="How an option fill's bid-ask spread is charged. Default "
                        f"{SPREAD_MODEL_VERSION}: the decision bar's real NBBO half-spread when "
                        "it has a valid quote, else a premium**0.6 x volume**-0.14 power law "
                        "fitted on ThetaData EOD quotes -- neither ever reads the fill day. "
                        "'legacy-pct' is the pre-2026-09-22 percent-of-premium model. Recorded "
                        "in the run config and results; results are NOT comparable across it.")
    p.add_argument("--option-spread-pct", type=float, default=None,
                   help="LEGACY override: option spread as a PERCENT OF PREMIUM (full width; "
                        "half charged per fill), doubled under 100 contracts/day on the fill "
                        "bar. Setting it (or --option-spread-min-tick) selects the legacy model "
                        f"instead of the calibrated one; unset knobs take the old defaults "
                        f"({_LEGACY_OPTION_SPREAD_PCT} / {_LEGACY_OPTION_SPREAD_MIN_TICK}).")
    p.add_argument("--option-spread-min-tick", type=float, default=None,
                   help="LEGACY override: absolute floor on the percent-of-premium spread in "
                        "premium dollars (full width). Setting it selects the legacy model.")
    p.add_argument("--option-size-within-fill-volume", action="store_true", default=False,
                   help="BACKTEST-ONLY: size every OPENING option order at order time to what "
                        "the fill engine's 10%%-of-bar-volume participation cap can fill "
                        "(decision bar; a multi-leg structure by its most constrained leg). "
                        "Off by default so older runs reproduce; tools/stage1_run.sh turns it "
                        "on. Changes which trades exist: not comparable across the setting.")


def _add_short_borrow_args(p) -> None:
    """``--short-borrow-rate-pa``, shared by ``optimize`` and ``optimize-batch`` so the two
    cannot drift apart (plan 2026-09-24 equity short selling, Task S4)."""
    p.add_argument("--short-borrow-rate-pa", type=float, default=None,
                   help="Annual borrow rate charged on open SHORT equity positions, accrued "
                        "once per trading session at rate/252 x the short's market value and "
                        "reported as short_borrow_cost in the results. Default 0.005 "
                        "(0.5%%/yr, easy-to-borrow large caps); 0 = no borrow cost. A "
                        "long-only run pays nothing at any rate.")


def _short_borrow_account_setting(args) -> float:
    """The resolved ``short_borrow_rate_pa`` for ``account_settings``: the stated rate,
    validated, or the account's documented default. Written EXPLICITLY into the run config so
    the stored block (and every trial built from it) carries the rate the run charged."""
    from app.services.backtest.backtest_account import resolve_short_borrow_rate_pa
    return resolve_short_borrow_rate_pa(
        {"short_borrow_rate_pa": getattr(args, "short_borrow_rate_pa", None)})


def _option_spread_account_settings(args) -> Dict[str, Any]:
    """The ``account_settings`` slice that tells ``BacktestAccount`` how to charge option spreads.

    Always names the model explicitly. Under the calibrated model the legacy knobs are OMITTED,
    never written as 0.0: the account refuses a model/knob mix, and a stored 0.0 knob would read
    as a zero-spread run to anything that re-runs the row. The legacy model always carries both
    knobs (an explicit 0 is how a zero-spread run is asked for).
    """
    from ba2_common.core.option_spread_model import LEGACY_PCT_MODEL
    pct = getattr(args, "option_spread_pct", None)
    tick = getattr(args, "option_spread_min_tick", None)
    model = getattr(args, "option_spread_model")
    if pct is not None or tick is not None or model == LEGACY_PCT_MODEL:
        return {"option_spread_model": LEGACY_PCT_MODEL,
                "option_spread_pct": float(_LEGACY_OPTION_SPREAD_PCT if pct is None else pct),
                "option_spread_min_tick": float(_LEGACY_OPTION_SPREAD_MIN_TICK
                                                if tick is None else tick)}
    return {"option_spread_model": model}


def _option_sizing_account_settings(args) -> Dict[str, Any]:
    """``option_size_within_fill_volume`` (plan 2026-09-24 Task 11) for ``account_settings`` --
    written ONLY when on, so a run that does not ask for it has exactly the config it had
    before (its identity, its stored shape, its reproduction)."""
    if getattr(args, "option_size_within_fill_volume", False):
        return {"option_size_within_fill_volume": True}
    return {}


# adding a stock-managing structure later is one line, next to the reason.
_HOLDS_ASSIGNED_STOCK = {"O_WHEEL"}


def _hold_assigned_stock(kind: Optional[str]) -> bool:
    """Whether ``kind``'s run config should set ``BacktestAccount.hold_assigned_stock``.

    ``kind`` is None for BYPASS experts (FactorRanker), which ignore ``--strategy`` and build
    the minimal strategy -- so whatever ``--strategy`` says about them is meaningless and must
    not leak into their account settings.

    A GROUP KEY COUNTS IF ANY MEMBER NEEDS IT, and that is not defensive coding -- it is the
    single most likely way for this whole change to be undone. ``--strategy`` accepts group keys
    (``OS1``..``OS4``, ``OS_ALL``) that expand to member lists via ``_OPTION_GROUPS``, and adding
    O_WHEEL to a family is the NATURAL way to search it alongside O_CSP. Matching the bare key
    against ``_HOLDS_ASSIGNED_STOCK`` would silently drop the flag for that arm, and the arm
    would revert to writing covered calls whose shares are sold the same bar -- the exact
    naked-call defect this branch exists to remove, reintroduced by the obvious next step. The
    grid spec's own OS_ALL instruction would have triggered it.
    """
    if kind is None:
        return False
    if kind == _STYLE_KEY:
        # A STYLE never sets the run-level flag: its hold is member-scoped
        # (``_hold_assigned_stock_tags``), and a run may not state both (assignment_hold).
        return False
    if kind in _HOLDS_ASSIGNED_STOCK:
        return True
    return any(m in _HOLDS_ASSIGNED_STOCK for m in _OPTION_GROUPS.get(kind, ()))


def _style_active(kind: str) -> dict:
    """The loaded style for the ``O_STYLE`` key, or a loud exit when none is loaded (a per-run
    rule decided from the members cannot be decided without them)."""
    if _STYLE_ACTIVE is None:
        sys.exit(f"{kind}: no style loaded -- pass --style-config FILE --style NAME")
    return _STYLE_ACTIVE


def _style_member_keys(kind: str) -> list:
    return [m["key"] for m in _style_active(kind)["members"]]


def _hold_assigned_stock_tags(kind: Optional[str]) -> "list | None":
    """``BacktestAccount.hold_assigned_stock_tags`` for ``kind``'s run config (plan 2026-09-25
    stage-2 E2 / Task 7), or None to write no such key.

    Only a STYLE has a member-scoped hold: the entry-tag VALUES (``_STYLE_MEMBER_TAGS``, the
    persisted contract the assigned position's order row carries -- never rule ids) of its
    members in ``_HOLDS_ASSIGNED_STOCK`` (the wheel). Every other member's assignment is
    liquidated at the next bar's open, as for its single job. A style with no holding member
    writes nothing (an empty set is refused by the account: it would still force every
    assignment to carry a tag, for no member). Every non-style key: None, so every existing run
    config keeps its shape."""
    if kind != _STYLE_KEY:
        return None
    tags = sorted(_STYLE_MEMBER_TAGS[k] for k in _style_member_keys(kind)
                  if k in _HOLDS_ASSIGNED_STOCK)
    return tags or None


def _hold_assigned_stock_account_settings(kind: Optional[str]) -> dict:
    """The run's assigned-stock hold for ``account_settings``: the run-level flag (written on
    every run, as always) plus, for a style with a holding member, its member tags."""
    out = {"hold_assigned_stock": _hold_assigned_stock(kind)}
    tags = _hold_assigned_stock_tags(kind)
    if tags is not None:
        out["hold_assigned_stock_tags"] = tags
    return out


# SMOKE MODE (--gates-off): drop every OPTIONAL entry gate so a run exercises the PIPELINE
# rather than the strategy. Set from --gates-off at command entry; module-level for the same
# reason as _OPTION_MIN_VOLUME -- _option_entry_rule is called deep inside the strategy
# builders (_build_strategy dispatches _STRATEGY_BUILDERS[kind](kind) for option kinds), far
# from the parsed args.
_OPTION_GATES_OFF = False


# ---------------------------------------------------------------------------------------------
# MARKET-CONDITION ENTRY GATES (design 2026-09-15 sections 5/6, plan Task 8). OPT-IN per run.
#
# ``--market-condition-profile`` selects zero or more REGISTERED profiles
# (``ba2_common.core.market_conditions.PROFILES``). Empty (the default, CLI ``none``) emits
# exactly today's rules and genes -- the whole goal2020 archive and every deployed genome stay
# comparable. Module-level for the same reason as ``_OPTION_GATES_OFF``: the strategy builders
# run deep inside ``_build_strategy`` (and inside ``_build_strategy_wheel``'s reuse of the CSP
# builder), far from the parsed args.
#
# Everything below is REGISTRY-DRIVEN: one leaf per ``FieldSpec`` with ``searched=True``, ids,
# ranges, anchors and choice lists all read from the spec. A second profile (Task 10's
# ``ta-structure-v1``) is therefore data, not a code path here.
_MARKET_CONDITION_PROFILES: "tuple[str, ...]" = ()
#: ``{profile: digest}`` -- the published snapshot every trial of the run reads, ONE PER
#: PROFILE (design 4.5; a manifest names the single profile it was warmed for). REQUIRED for
#: every selected profile: every command that sets these globals (optimize / optimize-batch)
#: dispatches GA trials, and the seam refuses a trial config with a profile and no manifest for
#: it. Research mode (compute on a miss, one warning) is for a one-off run assembled in code,
#: not for these commands.
_MARKET_CONDITION_MANIFESTS: dict = {}

#: iv-v1 chain-quality thresholds of this run (``--iv-quality-*``; see
#: ``ba2_common.core.market_condition_iv_quality``). ``None`` = the module defaults.
_IV_QUALITY: dict = {"max_run": None, "max_rate": None, "accept": ()}


def _iv_quality_from(accept, max_run, max_rate) -> dict:
    """The ``_IV_QUALITY`` shape from the three ``--iv-quality-*`` values (``accept``: the raw comma list)."""
    return {"max_run": max_run, "max_rate": max_rate,
            "accept": tuple(sorted({t.strip().upper() for t in str(accept or "").split(",") if t.strip()}))}


def _resolve_iv_quality(args) -> dict:
    """Read ``--iv-quality-max-run/-max-rate/-accept`` into the module global; returns it."""
    global _IV_QUALITY
    _IV_QUALITY = _iv_quality_from(getattr(args, "iv_quality_accept", None),
                                   getattr(args, "iv_quality_max_run", None),
                                   getattr(args, "iv_quality_max_rate", None))
    return _IV_QUALITY


#: The ``options_store`` an option job must read for a chain manifest built from each recorded
#: ``option_source`` (``ba2_providers.market_conditions.option_chain_source``).
_OPTIONS_STORE_FOR_OPTION_SOURCE = {"thetadata": "thetadata", "alphavantage": "alphavantage"}


def _market_condition_setting_value() -> str:
    """The ``market_condition_profile`` EXPERT SETTING this run writes onto every option job.

    Since Task 12 the setting is what live AND the backtest seam read, so it is also what the
    gate builder below reads: the leaves and the data supply are derived from ONE string rather
    than from two readings of the same global that could drift apart.
    """
    from ba2_common.core.market_condition_rules import PROFILE_SETTING_OFF

    return ",".join(_MARKET_CONDITION_PROFILES) or PROFILE_SETTING_OFF


def _market_condition_setting_profiles() -> tuple:
    """The profiles the SETTING names, through the platform's one parser.

    Not ``_MARKET_CONDITION_PROFILES`` directly: going through
    ``market_condition_rules.parse_profile_setting`` means the launcher refuses an unregistered
    or repeated name with the same message the backtest seam, the live resolver and the deploy
    importer use, and that the gates are built for exactly the profiles the setting will serve.
    """
    from ba2_common.core.market_condition_rules import parse_profile_setting

    return parse_profile_setting(_market_condition_setting_value())


#: ``--benchmark-regime-gates``: append the two SPY regime leaves (spy-trend, spy-vol) to every
#: pure option structure's initial-entry tree. OFF by default = today's rules, genes, stored
#: config and job identity byte for byte. Module-level for the same reason as
#: ``_MARKET_CONDITION_PROFILES``: the builders run far from the parsed args.
_BENCHMARK_REGIME_GATES: bool = False


def _resolve_benchmark_regime_gates(raw, command: str) -> bool:
    """Parse ``--benchmark-regime-gates``; sets the module global and returns it."""
    global _BENCHMARK_REGIME_GATES
    _BENCHMARK_REGIME_GATES = bool(raw)
    return _BENCHMARK_REGIME_GATES


def _benchmark_regime_gates(m: str) -> list:
    """The SPY regime entry leaves for rule prefix ``m`` ([] unless the flag is on)."""
    if not _BENCHMARK_REGIME_GATES:
        return []
    from ba2_common.core.market_condition_templates import benchmark_regime_leaves

    return benchmark_regime_leaves(m)


#: ``--pullback-gates`` (goal2027 design 2026-11-10 part 3): append the per-symbol pullback entry
#: leaves (RSI 2-5, below the 20-day high, vs SMA200) to every equity S1-S7 entry tree. OFF by
#: default = today's rules, genes and job identity byte for byte.
_PULLBACK_GATES: bool = False


def _resolve_pullback_gates(raw, command: str) -> bool:
    """Parse ``--pullback-gates``; sets the module global and returns it."""
    global _PULLBACK_GATES
    _PULLBACK_GATES = bool(raw)
    return _PULLBACK_GATES


def _pullback_gates(m: str) -> list:
    """The pullback entry leaves for rule prefix ``m`` ([] unless the flag is on)."""
    if not _PULLBACK_GATES:
        return []
    from ba2_common.core.market_condition_templates import pullback_gate_leaves

    return pullback_gate_leaves(m)


def _check_pullback_gates(command: str, strat, kind: str = "") -> None:
    """Refuse ``--pullback-gates`` for a job that would be labelled gated and search no such gene."""
    if not _PULLBACK_GATES:
        return
    if kind and kind not in _EQUITY_MARKET_CONDITION_STRATEGIES:
        sys.exit(f"{command}: --pullback-gates: {kind!r} emits no pullback gates "
                 f"(gated keys: {sorted(_EQUITY_MARKET_CONDITION_STRATEGIES)}). Drop the flag for this job.")
    from ba2_common.core.market_condition_templates import PULLBACK_GATE_SPECS, PULLBACK_RSI_FIELDS

    fields = {spec[1] for spec in PULLBACK_GATE_SPECS} | set(PULLBACK_RSI_FIELDS)

    def _has_gate(node) -> bool:
        if isinstance(node, list):
            return any(_has_gate(n) for n in node)
        if isinstance(node, dict):
            return node.get("field") in fields or any(_has_gate(v) for v in node.values())
        return False

    if not _has_gate(getattr(strat, "entry_rules", None) or []):
        sys.exit(f"{command}: --pullback-gates: the built strategy carries no pullback gate "
                 f"(a bypass expert builds no entry rules); drop the flag for this job")


#: ``--regime-split-entry`` (goal2027 design 2026-11-10, down-market follow-up): ONE ruleset, TWO sections. Every
#: equity initial-entry rule that carries a condition tree becomes an UP rule (``spy-trend`` pinned to
#: ``above_200``) followed by a DOWN rule (pinned to ``below_200``) with its own condition genes. ``None`` (default)
#: = today's rules, genes and job identity byte for byte; otherwise the SCOPE of the separate DOWN genes.
_REGIME_SPLIT_SCOPES = ("context", "entry", "all")
_REGIME_SPLIT_ENTRY: "str | None" = None
_REGIME_SPLIT_UP_SUFFIX = " [SPY up]"
_REGIME_SPLIT_DOWN_SUFFIX = " [SPY down]"
_REGIME_SPLIT_DN = "dn"

#: Strategy keys whose rule SHAPE is implied by the key itself (S8/S9, built on S6): ``kind -> (regime split scope,
#: implied market-exit kinds)``. THE one table: the split scope, the rsi/spy exit kinds, the refusals and the recorded
#: backtest block all read it through ``_effective_regime_split`` / ``_effective_market_exit_kinds`` /
#: ``_check_implied_strategy_flags`` at the point of use, so the module globals ``_REGIME_SPLIT_ENTRY`` and
#: ``_MARKET_EXIT_KINDS_SELECTED`` (which hold ONLY what the command line said) are never mutated and an optimize-batch
#: mixing S6 / S8 / S9 builds each job from its own rules, in any order.
_IMPLIED_RULE_SHAPE: "dict[str, tuple[str, tuple[str, ...]]]" = {
    "S8": ("all", ("rsi", "spy")),
    "S9": ("entry", ("rsi", "spy")),
}


def _effective_regime_split(kind: str = "") -> "str | None":
    """The split scope this strategy builds with: the key's implied scope (S8/S9), else the command line's."""
    if kind in _IMPLIED_RULE_SHAPE:
        return _IMPLIED_RULE_SHAPE[kind][0]
    return _REGIME_SPLIT_ENTRY


def _effective_market_exit_kinds(kind: str = "") -> "tuple[str, ...]":
    """The ``--market-exit`` kinds this strategy builds with: the command line's, plus the key's implied kinds
    (S8/S9: rsi, spy), in the canonical ``ALL_MARKET_EXIT_KINDS`` order."""
    if kind not in _IMPLIED_RULE_SHAPE:
        return _MARKET_EXIT_KINDS_SELECTED
    from ba2_common.core.market_condition_templates import ALL_MARKET_EXIT_KINDS

    wanted = set(_MARKET_EXIT_KINDS_SELECTED) | set(_IMPLIED_RULE_SHAPE[kind][1])
    return tuple(k for k in ALL_MARKET_EXIT_KINDS if k in wanted)


def _check_implied_strategy_flags(kind: str, command: str) -> None:
    """Refuse an S8/S9 job whose command line cannot carry its implied rules (no-op for any other key):
    ``--benchmark-regime-gates`` is REQUIRED (the split and the SPY stop read the SPY regime it publishes), and a
    ``--regime-split-entry`` scope other than the key's own contradicts it (the key's own scope is redundant, accepted)."""
    if kind not in _IMPLIED_RULE_SHAPE:
        return
    scope = _IMPLIED_RULE_SHAPE[kind][0]
    if not _BENCHMARK_REGIME_GATES:
        sys.exit(f"{command}: strategy {kind} requires --benchmark-regime-gates (its regime split and its SPY-below-200 "
                 f"stop read the SPY regime that flag publishes); add the flag or drop {kind} from this job")
    if _REGIME_SPLIT_ENTRY not in (None, "") and _REGIME_SPLIT_ENTRY != scope:
        sys.exit(f"{command}: strategy {kind} implies --regime-split-entry {scope}; the command line says "
                 f"--regime-split-entry {_REGIME_SPLIT_ENTRY}. Drop the flag (or pass {scope}) for {kind}, or run the "
                 f"other scope in a job of its own")


def _resolve_regime_split_entry(raw, command: str) -> "str | None":
    """Parse ``--regime-split-entry``; sets the module global and returns it. Refused without
    ``--benchmark-regime-gates``: the split pins the SPY trend leaf that flag appends. Call AFTER
    ``_resolve_benchmark_regime_gates``."""
    global _REGIME_SPLIT_ENTRY
    if raw in (None, ""):
        _REGIME_SPLIT_ENTRY = None
        return None
    if raw not in _REGIME_SPLIT_SCOPES:
        sys.exit(f"{command}: --regime-split-entry {raw!r}: expected one of {list(_REGIME_SPLIT_SCOPES)}")
    if not _BENCHMARK_REGIME_GATES:
        sys.exit(f"{command}: --regime-split-entry requires --benchmark-regime-gates (the split pins the SPY "
                 f"trend leaf that flag appends); add it or drop --regime-split-entry")
    _REGIME_SPLIT_ENTRY = raw
    return raw


def _check_regime_split_entry(command: str, strat, kind: str = "") -> None:
    """Refuse ``--regime-split-entry`` for a job that would be labelled split and carry no DOWN rule."""
    if not _effective_regime_split(kind):
        return
    if kind and kind not in _EQUITY_MARKET_CONDITION_STRATEGIES:
        sys.exit(f"{command}: --regime-split-entry: {kind!r} is not an equity S1-S7 strategy "
                 f"(split keys: {sorted(_EQUITY_MARKET_CONDITION_STRATEGIES)}). Drop the flag for this job.")
    if not any(str(r.get("name", "")).endswith(_REGIME_SPLIT_DOWN_SUFFIX)
               for r in (getattr(strat, "entry_rules", None) or []) if isinstance(r, dict)):
        sys.exit(f"{command}: --regime-split-entry: the built strategy carries no SPY-down entry rule "
                 f"(a bypass expert builds no entry rules); drop the flag for this job")


def _apply_regime_split(backtest_block: dict, kind: str = "") -> None:
    """Record the EFFECTIVE split scope of ``kind`` on a run's backtest block (nothing is written with no split):
    S8/S9 record their implied scope, so a stored row names the rules it was built with."""
    scope = _effective_regime_split(kind)
    if scope:
        backtest_block["regime_split_entry"] = scope


def _declares_own_gene(node) -> bool:
    """True when this condition node declares any gene of its own (value / toggle / mode / field / bars)."""
    if any(node.get(k) for k in ("optimize", "optimize_enabled", "optimizeEnabled", "toggle_optimize",
                                 "toggleOptimize", "mode_optimize", "modeOptimize", "field_optimize",
                                 "fieldOptimize")):
        return True
    return any(node.get(k) is not None for k in ("confirmation_bars_min", "confirmationBarsMin"))


def _dn_leaf_id(leaf_id: str, prefix: str) -> str:
    """The DOWN twin's id: ``<m>-dn-<rest>`` for a ``<m>-<rest>`` gate leaf, else ``<id>-dn``."""
    if leaf_id.startswith(prefix + "-"):
        return f"{prefix}-{_REGIME_SPLIT_DN}-{leaf_id[len(prefix) + 1:]}"
    return f"{leaf_id}-{_REGIME_SPLIT_DN}"


def _regime_split_pin_trend(tree: dict, prefix: str, token: str, rename: bool) -> dict:
    """``tree`` (not copied) with its ``<prefix>-spy-trend`` leaf replaced by the leaf pinned to ``token``
    (a DOWN twin gets the ``-dn`` id). Exactly one such leaf must exist."""
    from ba2_common.core.benchmark_regime import TREND_FIELD
    from ba2_common.core.market_condition_templates import pinned_benchmark_leaf

    found = []

    def walk(node):
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "conditions" in node:
            node["conditions"] = walk(node["conditions"])
        if node.get("field") == TREND_FIELD:
            if node.get("id") != f"{prefix}-spy-trend":
                raise ValueError(f"{prefix}: unexpected SPY trend leaf {node.get('id')!r}; the split pins "
                                 f"{prefix}-spy-trend only")
            found.append(node["id"])
            return pinned_benchmark_leaf(_dn_leaf_id(node["id"], prefix) if rename else node["id"],
                                         TREND_FIELD, token)
        return node

    out = walk(tree)
    if len(found) != 1:
        raise ValueError(f"{prefix}: expected exactly one {prefix}-spy-trend leaf in the entry tree, "
                         f"found {len(found)} (is --benchmark-regime-gates on?)")
    return out


def _regime_split_down_tree(tree: dict, prefix: str, scope: str) -> dict:
    """A deep copy of an entry tree for the SPY-down section: ``spy-trend`` pinned to ``below_200`` and the
    leaves the scope separates renamed to their ``-dn`` twin (so they collect and decode their own genes)."""
    import copy

    tree = _regime_split_pin_trend(copy.deepcopy(tree), prefix, "below_200", rename=True)
    renamed: dict = {}

    def separated(node, cid) -> bool:
        context = (cid.startswith(f"{prefix}-market-") or cid.startswith(f"{prefix}-pb-")
                   or cid == f"{prefix}-spy-vol")
        return context or (scope in ("entry", "all") and _declares_own_gene(node))

    def rename(node):
        if isinstance(node, list):
            for n in node:
                rename(n)
        elif isinstance(node, dict):
            rename(node.get("conditions"))
            cid = node.get("id")
            if cid and cid != f"{prefix}-{_REGIME_SPLIT_DN}-spy-trend" and separated(node, cid):
                renamed[cid] = node["id"] = _dn_leaf_id(cid, prefix)

    def rewrite_refs(node):
        if isinstance(node, list):
            for n in node:
                rewrite_refs(n)
        elif isinstance(node, dict):
            for k in ("value_offset_from", "valueOffsetFrom"):
                if node.get(k) in renamed:
                    node[k] = renamed[node[k]]
            rewrite_refs(node.get("conditions"))

    rename(tree)
    rewrite_refs(tree)
    return tree


def _tag_entry_buys(rule: dict, tag: int, kind: str) -> None:
    """Stamp ``entry_tag`` on the ``buy`` action(s) of an equity entry rule (in place); refuse a rule that has none."""
    tagged = 0
    for action in rule.get("actions") or []:
        if isinstance(action, dict) and str(action.get("action_type") or action.get("action") or "") == "buy":
            action["entry_tag"] = int(tag)
            tagged += 1
    if not tagged:
        raise ValueError(f"{kind}: entry rule {rule.get('id')!r} has no 'buy' action to carry the entry tag")


def _append_equity_regime_split(strategy, kind: str):
    """``--regime-split-entry``: replace every initial-entry rule that carries a condition tree by TWO adjacent
    rules, UP first then DOWN (S1: tier1-up, tier1-down, tier2-up, ...), mutually exclusive by their pinned
    ``spy-trend`` leaf (``above_200`` / ``below_200``; an unknown regime matches neither).

    SCOPE of the separate DOWN genes (``_REGIME_SPLIT_SCOPES``):
      * ``context``: the leaves the three gate functions append (market-condition leaves, ``spy-vol``, the
        pullback leaves); everything else, entry action parameters and the rule toggle stay shared;
      * ``entry``: also every other optimizable leaf of the entry tree (the expert's own signal thresholds);
      * ``all``: also the entry rule's own genes (rule toggle and action parameters). NOT section-specific
        exits: exit rules stay shared.
    Shared genes are shared mechanically: the DOWN rule carries ``gene_rule_id`` (its UP twin's id), which
    ``strategy_param_space`` keys the rule/action genes by. A no-op with the flag off."""
    scope = _effective_regime_split(kind)
    if not scope:
        return strategy
    import copy

    from ba2_common.core.rule_models import normalize_trade_rules

    from app.services.strategy_param_space import GENE_RULE_ID_MARKER

    prefix = kind.lower()
    rules = list(getattr(strategy, "entry_rules", None) or [])
    out = []
    split = 0
    for rule in rules:
        if not (isinstance(rule, dict) and isinstance(rule.get("conditions"), dict)
                and rule["conditions"].get("conditions")):
            out.append(rule)
            continue
        up, down = copy.deepcopy(rule), copy.deepcopy(rule)
        if "spy" in _effective_market_exit_kinds(kind):
            # ``--market-exit spy``: stamp which section opened the position (entry_tag on the entry order, read
            # back by EntryTagCondition in the spy stop rule); only then, so a split without it is unchanged.
            from ba2_common.core.market_condition_templates import SPY_DOWN_ENTRY_TAG, SPY_UP_ENTRY_TAG
            _tag_entry_buys(up, SPY_UP_ENTRY_TAG, kind)
            _tag_entry_buys(down, SPY_DOWN_ENTRY_TAG, kind)
        up["conditions"] = _regime_split_pin_trend(up["conditions"], prefix, "above_200", rename=False)
        down["conditions"] = _regime_split_down_tree(down["conditions"], prefix, scope)
        base_id = rule.get("id")
        label = rule.get("name") or base_id
        up["name"] = f"{label}{_REGIME_SPLIT_UP_SUFFIX}"
        down["name"] = f"{label}{_REGIME_SPLIT_DOWN_SUFFIX}"
        down["id"] = f"{base_id}-{_REGIME_SPLIT_DN}"
        if scope != "all":
            down[GENE_RULE_ID_MARKER] = base_id
        out.extend([up, down])
        split += 1
    if not split:
        raise ValueError(f"{kind}: no entry rule with a condition tree to split by SPY regime")
    strategy.entry_rules = normalize_trade_rules(out)
    return strategy


def _market_condition_gates(m: str) -> list:
    """The market-condition entry leaves for rule prefix ``m`` ([] with no profile selected).

    ONE leaf per searched ``FieldSpec`` across the selected profiles, in REGISTRY order (the
    registry's own insertion order, filtered to the selection -- so the gene list does not
    depend on how the operator ordered the comma list), id ``<m>-market-<short>``.

    NUMERIC leaf: the authored ``op``/``value`` are the FieldSpec's declared anchor (the
    template's explicit fixed interpretation, NOT a claim about which evolved mode is best --
    design section 5), the threshold gene's range is the spec's, and ``mode_optimize`` adds the
    ``cond:<id>:mode`` choice gene over ``off``/``below``/``above``.

    CATEGORICAL leaf: ``op`` ``==``, NO threshold (and so no ``optimize``: a value gene on a
    categorical leaf is refused by ``strategy_param_space``), choices ``off`` + the registry's
    values in ascending CODE order -- a persisted contract, because the choice gene's index
    follows it.

    The authored operator is checked against the GENERATED CONDITION CLASS's
    ``ALLOWED_OPERATORS`` rather than hard-coded here, so launcher and engine cannot drift: a
    spec that ever declared an operator the condition refuses fails at build time, not as a
    per-trial crash inside a worker.

    ``toggle_optimize`` is deliberately NOT set: ``mode``'s ``off`` choice already removes the
    leaf, and the two together are refused by ConditionLeaf and by the gene collector.
    """
    # READ FROM THE SETTING, not from the global directly: the setting is what the jobs carry
    # and what live reads, so building the gates from anything else is how the leaves and the
    # data that feeds them would come to disagree.
    selected_profiles = _market_condition_setting_profiles()
    if not selected_profiles:
        return []
    from ba2_common.core.market_condition_templates import market_condition_leaves

    return market_condition_leaves(m, selected_profiles)


def _append_market_condition_gates(strategy, kind: str):
    """Append the market leaves to an EQUITY-entry option strategy's initial-entry AND tree.

    For O_CC / O_PP the entry is the shared S2 builder's stock entry (design section 6: the gate
    decides when to START the stock-plus-option strategy; it must never delay the covered call or
    the protective put once the shares are held). ``_build_strategy_row`` is the equity S2 builder
    used by the whole equity grid, so the leaves are spliced into the RETURNED strategy here
    instead -- an options-only change, as the plan's "Deferred" section requires.

    Re-normalised through ``normalize_trade_rules`` so the appended leaves carry the same
    canonical/camelCase shape as the rest of the tree (the mode metadata is declared on
    ConditionLeaf, so it survives).
    """
    # SMOKE MODE: the market gates are strategy opinions, exactly like every ``toggle_optimize``
    # gate ``_option_entry_rule`` drops for --gates-off. The pure-option builders get that for
    # free (their leaves go through that filter); these two do not, so the check is explicit --
    # without it --gates-off left 6 market genes searching on O_CC/O_PP while the operator
    # believed every optional gate was off.
    if _OPTION_GATES_OFF:
        return strategy
    gates = _market_condition_gates(kind.lower())
    if not gates:
        return strategy
    from ba2_common.core.rule_models import normalize_trade_rules

    rules = list(getattr(strategy, "entry_rules", None) or [])
    trees = [r for r in rules if isinstance(r, dict) and isinstance(r.get("conditions"), dict)
             and r["conditions"].get("conditions")]
    if len(trees) != 1:
        raise ValueError(
            f"{kind}: expected exactly ONE entry rule with a condition tree to carry the "
            f"market-condition gates, found {len(trees)} -- placing them on the wrong branch "
            f"would gate only part of the entry")
    tree = trees[0]["conditions"]
    tree["conditions"] = list(tree["conditions"]) + gates
    strategy.entry_rules = normalize_trade_rules(rules)
    return strategy


def _rename_market_condition_gates(strategy, frm: str, to: str):
    """Re-prefix the market leaves of a REUSED entry rule (O_WHEEL reuses O_CSP's builder).

    Design section 5: the wheel gets wheel-specific ids even though its entry is the CSP's, so a
    later composed strategy can demand one regime for the wheel and another for a bare CSP.
    """
    if not _MARKET_CONDITION_PROFILES and not _BENCHMARK_REGIME_GATES:
        return strategy
    from ba2_common.core.market_conditions import BENCHMARK_FIELDS, PROFILES

    fields = {f.name for prof in PROFILES.values() for f in prof.fields}
    # the SPY regime leaves are re-prefixed too (``<frm>-spy-trend`` -> ``<to>-spy-trend``)
    bench = {spec.name: spec.short for spec in BENCHMARK_FIELDS.values()}
    old, new = f"{frm}-market-", f"{to}-market-"

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        cid = node.get("id")
        # The FIELD decides, not the id spelling: an unrelated leaf that happened to be named
        # ``<member>-market-something`` must keep its id, or a gene key would move under it.
        if isinstance(cid, str) and cid.startswith(old) and node.get("field") in fields:
            node["id"] = new + cid[len(old):]
        elif (isinstance(cid, str) and node.get("field") in bench
              and cid == f"{frm}-{bench[node['field']]}"):
            node["id"] = f"{to}-{bench[node['field']]}"
        for v in node.values():
            walk(v)

    walk(getattr(strategy, "entry_rules", None))
    return strategy


#: CLI token for "no market-condition gates at all" -- the default, and what the whole existing
#: archive ran with. Same spelling the trial config and the seam use.
_MARKET_CONDITION_NONE = "none"


def _resolve_market_condition_profiles(raw, command: str) -> tuple:
    """Parse ``--market-condition-profile`` into the module tuple; sets it and returns it.

    ``none`` (or an absent flag) selects nothing. Every other token must name a REGISTERED
    profile: an unknown one is an error, never a silent skip, because a job launched with a
    typo'd profile would run ungated and score as though the gates simply never helped.
    """
    global _MARKET_CONDITION_PROFILES
    from ba2_common.core.market_conditions import PROFILES

    tokens = [t.strip() for t in str(raw or _MARKET_CONDITION_NONE).split(",") if t.strip()]
    if not tokens or tokens == [_MARKET_CONDITION_NONE]:
        _MARKET_CONDITION_PROFILES = ()
        return _MARKET_CONDITION_PROFILES
    if _MARKET_CONDITION_NONE in tokens:
        sys.exit(f"{command}: --market-condition-profile {raw!r} mixes 'none' with a profile name; "
                 f"pass either 'none' or the profile(s) to enable")
    unknown = [t for t in tokens if t not in PROFILES]
    if unknown:
        sys.exit(f"{command}: unknown market-condition profile(s) {unknown!r}; registered: "
                 f"{sorted(PROFILES)!r} (or {_MARKET_CONDITION_NONE!r})")
    seen = []
    for t in tokens:
        if t not in seen:
            seen.append(t)
    # A LIST IS ACCEPTED since Task 10: the trial seam builds one reader per profile behind a
    # composite (``seam_wiring.install_backtest_market_conditions`` ->
    # ``market_condition_reader_for``), so rules gated on two profiles are rules the trials can
    # install. Each profile still needs its OWN manifest -- see _resolve_market_condition_manifests.
    _MARKET_CONDITION_PROFILES = tuple(seen)
    return _MARKET_CONDITION_PROFILES


def _resolve_market_condition_manifests(raw, command: str) -> dict:
    """Parse ``--market-condition-manifest`` into ``{profile: digest}``; sets the global.

    Two spellings, because one profile is the common case and must stay a bare digest:

    * ``<digest>`` (or a comma list of them) -- matched POSITIONALLY to
      ``--market-condition-profile``, so the counts must agree;
    * ``<profile>=<digest>[,<profile>=<digest>...]`` -- explicit, for a command line where the
      positional reading would be a silent mis-pin.

    A digest given for a profile the run does not select, or a selected profile left without
    one, is a launch-time refusal: a snapshot pinned to the wrong profile would be read as a
    profile whose fields it does not contain, and a missing one would send every trial into the
    seam's own refusal one dispatch later.
    """
    global _MARKET_CONDITION_MANIFESTS
    tokens = [t.strip() for t in str(raw or "").split(",") if t.strip()]
    if not tokens:
        _MARKET_CONDITION_MANIFESTS = {}
        return _MARKET_CONDITION_MANIFESTS
    if any("=" in t for t in tokens):
        if not all("=" in t for t in tokens):
            sys.exit(f"{command}: --market-condition-manifest {raw!r} mixes bare digests with "
                     f"profile=digest pairs; use one spelling")
        pins = {}
        for t in tokens:
            profile, _, digest = t.partition("=")
            profile, digest = profile.strip(), digest.strip()
            if not profile or not digest:
                sys.exit(f"{command}: --market-condition-manifest entry {t!r} is not profile=digest")
            if profile in pins:
                sys.exit(f"{command}: --market-condition-manifest names profile {profile!r} twice")
            pins[profile] = digest
    elif _MARKET_CONDITION_PROFILES and len(tokens) != len(_MARKET_CONDITION_PROFILES):
        sys.exit(f"{command}: {len(tokens)} --market-condition-manifest digest(s) for "
                 f"{len(_MARKET_CONDITION_PROFILES)} profile(s) "
                 f"{list(_MARKET_CONDITION_PROFILES)!r}. Give one digest per profile, in the same "
                 f"order, or use profile=digest pairs.")
    else:
        pins = dict(zip(_MARKET_CONDITION_PROFILES, tokens))
        if not _MARKET_CONDITION_PROFILES:
            # No profile at all: keep the digests so _apply_market_conditions can refuse the
            # command line rather than run an UNGATED grid that every listing calls gated.
            pins = {"": tokens[0]}
    extra = [p for p in pins if p and p not in _MARKET_CONDITION_PROFILES]
    if extra and _MARKET_CONDITION_PROFILES:
        sys.exit(f"{command}: --market-condition-manifest pins profile(s) {sorted(extra)!r} that "
                 f"--market-condition-profile does not select "
                 f"({list(_MARKET_CONDITION_PROFILES)!r})")
    _MARKET_CONDITION_MANIFESTS = pins
    return _MARKET_CONDITION_MANIFESTS


def _market_condition_gene_names(strat) -> list:
    """Every GA gene name the market leaves of a BUILT strategy contribute, sorted.

    Read from the strategy the run will actually store (not re-derived from the registry), so the
    number recorded next to the unchanged POP/GEN is the number the optimizer really searches.
    """
    if not _MARKET_CONDITION_PROFILES:
        return []
    from ba2_common.core.market_conditions import PROFILES

    fields = {f.name for prof in PROFILES.values() for f in prof.fields}
    names: list = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        cid = node.get("id")
        if cid and node.get("field") in fields:
            if node.get("mode_optimize") or node.get("modeOptimize"):
                names.append(f"cond:{cid}:mode")
            if node.get("optimize") or node.get("optimize_enabled") or node.get("optimizeEnabled"):
                names.append(f"cond:{cid}:value")
        for v in node.values():
            walk(v)

    for attr in ("entry_rules", "exit_rules"):
        walk(getattr(strat, attr, None))
    return sorted(names)


#: (cache root, digest, profile) -> the manifest facts, so optimize-batch reads one manifest ONCE
#: for a whole batch instead of re-reading (and re-validating) the same JSON per job. The ROOT is
#: part of the key because it is part of the identity: the same digest names a different file
#: under a different BA2_HOME, and a process that switches roots (a test, a re-pointed run) must
#: not be served the first root's reader.
_MARKET_CONDITION_FACTS: dict = {}


def _market_condition_manifest_facts(digest: str, profile: str) -> dict:
    """The pinned snapshot's own provenance, read from the manifest (never re-derived).

    Constructing the mapped reader reads (and re-checks the identity of) the manifest JSON and
    nothing else -- no arrays are mapped here -- so this is a JSON read, not a preparation.
    """
    from ba2_common.config import CACHE_FOLDER
    from ba2_common.core.market_condition_reader import MappedMarketConditionReader

    key = (str(CACHE_FOLDER), digest, profile)
    cached = _MARKET_CONDITION_FACTS.get(key)
    if cached is not None:
        return cached
    reader = MappedMarketConditionReader(CACHE_FOLDER, digest, profile)
    facts = {
        "reader": reader,
        "source_profile": reader.manifest.get("source_profile"),
        "timing_policy": reader.manifest.get("timing_policy"),
        "calendar_version": reader.manifest.get("calendar_version"),
        "calc_version": reader.calc_version,
        "window_start": reader.manifest.get("window_start"),
        "window_end": reader.manifest.get("window_end"),
    }
    # A CHAIN profile (iv-v1) also names the option chain store its rows were built from. Only
    # recorded when the manifest carries it, so an OHLCV run's recorded block is byte-identical.
    if reader.manifest.get("option_source"):
        from ba2_common.core.market_condition_store import manifest_option_source

        facts["option_source"] = manifest_option_source(reader.manifest)     # an old spelling, aliased
    _MARKET_CONDITION_FACTS[key] = facts
    return facts


#: The classic equity strategy keys (design 2026-09-15 Task 11, lifted 2026-09-29 for the
#: risk-ATR "goal2027atr" grid ONLY -- an explicit operator call, not an implementation side
#: effect: "do not change strategy s1 s7" held until this grid). Their builders append the
#: market-condition ENTRY leaves through ``_append_equity_market_condition_gates`` and (behind
#: ``--market-exit``) the EXIT/STOP/TP rules through ``_append_equity_market_exit_rules`` -- both
#: called once, generically, from ``_build_strategy``'s dispatch, unlike the option builders
#: (which call ``_append_market_condition_gates``/``_option_entry_rule`` themselves).
_EQUITY_MARKET_CONDITION_STRATEGIES = {"S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"}

#: The strategy keys whose builders actually EMIT market-condition leaves: every pure-option
#: structure (through ``_option_entry_rule``), the two equity-entry option overlays (through
#: ``_append_market_condition_gates``), and (since the 2026-09-29 deferral lift) the classic
#: equity strategies S1-S7. O_STK has no entry gate of its own to hang leaves on, so it stays out.
_MARKET_CONDITION_STRATEGIES = _PURE_OPTION_STRATEGIES | {"O_CC", "O_PP"} | _EQUITY_MARKET_CONDITION_STRATEGIES

#: ``--market-condition-mode``: the default arm actually searches the market genes; ``all-off``
#: is the matched control (design section 6) -- every market gene frozen off, byte-identical to
#: profile ``none`` for both the entry gates and (see ``--market-exit``) the exit rules.
_MARKET_CONDITION_MODE_SEARCHED = "searched"
_MARKET_CONDITION_MODE_ALL_OFF = "all-off"
_MARKET_CONDITION_MODE: str = _MARKET_CONDITION_MODE_SEARCHED

#: ``--market-exit``: the selected MARKET_EXIT_KINDS (empty = no market exit/stop/tp rules).
#: Equity-only (S1-S7) in this delivery -- no option kind gets market exits here.
_MARKET_EXIT_KINDS_SELECTED: "tuple[str, ...]" = ()

#: ``--search-sl-loosen``: searches ``allow_ruleset_sl_loosen`` (MarketExpertInterface, default
#: False) as ONE model:* gene. NOT a market-condition gene (design D6) -- it must be searched in
#: BOTH the treatment and the all-off control arm, so it is resolved and merged independently of
#: ``_MARKET_CONDITION_MODE``.
_SEARCH_SL_LOOSEN: bool = False
_SL_LOOSEN_SETTING = "allow_ruleset_sl_loosen"

#: ``--search-sizing-mode`` (goal2027 item 2.1): searches ``sizing_mode`` as ONE ``model:sizing_mode`` choice gene
#: over ("risk_atr", "notional"). Mutually exclusive with an explicit ``--sizing-mode`` (the pin). Decode-time
#: neutralisation of the genes that are dead under notional lives in
#: ``strategy_param_space.neutralise_sizing_genes``.
_SEARCH_SIZING_MODE: bool = False

#: ``--search-market-profile`` (goal2027 item 2.2): replaces the ``market:enabled`` master gene by ONE
#: ``market:profile`` choice gene over (off, ohlcv-v1, ta-structure-v1, both). The builders stamp the
#: ``market_profile_gene`` rule marker when it is on; the decode-time rules live in
#: ``strategy_param_space.decode_params`` / ``neutralise_market_profile_genes``.
_SEARCH_MARKET_PROFILE: bool = False

#: ``--search-ds-factor-weights`` (goal2027 item 2.8, name token ``dsfw``): the DeterministicScorer sub-weights
#: (``tw_*``, ``fw_*``), the momentum lookback and the analyst-target window / minimum as GA genes, plus a wider
#: ``w_analyst`` ceiling. DS jobs only. The decode-time rules live in
#: ``strategy_param_space.neutralise_ds_factor_genes``.
_SEARCH_DS_FACTOR_WEIGHTS: bool = False
_DS_FACTOR_EXPERT = "DeterministicScorer"

#: ``--pin-ds-score-weights`` (name token ``dspin``; owner decision 2026-11-14): the DeterministicScorer SCORE
#: COEFFICIENTS are fixed settings, not genes -- the alternative to ``--search-ds-factor-weights``, mutually exclusive
#: with it. A 470k-observation signal study (2020-2025, large caps) found the GA-chosen weights carry no
#: out-of-sample signal in 2024-2025; only momentum, the 200-day trend and Piotroski held up, and the analyst
#: price-target leg is sparse in history but rich live, so no weight may be fitted to it. Values (design doc 2.8,
#: "Pinned score weights"): DS renormalises positive weights inside a section and across sections, so these are
#: ratios. technical : fundamental : analyst = 0.6 : 0.3 : 0.1 with tw_mom = tw_d200 and fw_piotroski alone gives
#: momentum, trend and Piotroski 0.30 each and the analyst section 0.10 (grades 0.075, targets 0.025); when the analyst
#: section is missing (``skip_on_missing_section`` "skip") the three are exactly one third each. 0 is a legal weight
#: everywhere (a 0 sub-weight drops the component; ``w_earnings`` 0 skips the section and its data fetch). The macro
#: weights are the DS settings defaults, written explicitly so the job (and its deploy) never depends on a default
#: that later moves; ``w_macro`` only acts under ``macro_mode`` "input", which is not a gene choice. ``macro_mode``
#: itself (how the regime gates/scales the score), the thresholds, ``k_stop``/``k_target`` and the target-model genes
#: stay searched. Literal values on purpose: a test pins them to the intent and the macro ones to the DS defaults.
_PIN_DS_SCORE_WEIGHTS: bool = False
_DS_PINNED_SCORE_WEIGHTS = {
    "w_technical": 0.6, "w_fundamental": 0.3, "w_analyst": 0.1, "w_earnings": 0.0,
    "tw_mom": 0.5, "tw_d200": 0.5, "tw_rsi": 0.0, "tw_don": 0.0,
    "fw_piotroski": 1.0, "fw_quality": 0.0, "fw_value": 0.0, "fw_growth": 0.0,
    "aw_grades": 0.75, "aw_targets": 0.25,
    "w_macro": 0.2, "mw_trend_index": 0.43, "mw_vix": 0.21, "mw_credit": 0.14, "mw_yield_curve": 0.14,
    "mw_sahm": 0.08,
}

#: ``--search-exploration-ranges`` (goal2027 item 2.9, name token ``explr``): closes the gaps the audit of the
#: exploration phase-1 families found between what they varied by hand and what the goal2027 cells search (design
#: doc 2.9). Today that is the TIME-EXIT lattice of the cells below (every exploration timeout and its control must
#: be reachable) and, for FMPEarningsDrift S5, a toggleable time exit that strategy lacks. Everything else the
#: families varied is already covered or lives under ``--search-ds-factor-weights``.
_SEARCH_EXPLORATION_RANGES: bool = False
#: expert -> the strategies on which the flag CHANGES something (every other pair is REFUSED: it would be a no-op with a
#: changed identity). Exactly the ``_EXPLORATION_TIME_EXIT_RANGE`` pairs plus EarningsDrift S5 (the added time exit);
#: the audited cells that were already covered (FMPRating S1, EarningsDrift S1/S3, DS S6) are not listed. A test pins
#: that the table equals the set of pairs whose built gene space actually differs.
_EXPLORATION_RANGE_PAIRS = {
    "FMPRating": ("S2",),
    "FMPEarningsDrift": ("S2", "S5"),
    "FMPInsiderClusterBuy": ("S1",),
    "DeterministicScorer": ("S1", "S2", "SQM"),
}
#: (expert, strategy) -> (min, max, step) of the ``days_opened`` time-exit threshold under the flag. The default
#: value of the template must sit on the new lattice (pinned by test).
_EXPLORATION_TIME_EXIT_RANGE = {
    ("FMPInsiderClusterBuy", "S1"): (30, 210, 30),      # mid_insider: 60/90/120 + the 210-day control (was max 200)
    ("DeterministicScorer", "S1"): (15, 180, 5),        # mid_ds 15/20/25/30 (was 30..200 step 30)
    ("DeterministicScorer", "S2"): (15, 120, 5),        # (was 20..120 step 20)
    ("FMPRating", "S2"): (20, 120, 10),                 # small_rating 60/90/120 (was step 20: no 90)
    ("FMPEarningsDrift", "S2"): (20, 120, 10),          # small_earnings 60/90/120 (was step 20: no 90)
    ("DeterministicScorer", "SQM"): (15, 120, 5),       # analyst_targets hold 15/30/60 (was 20..120 step 10: no 15)
}
_MARKET_PROFILE_GENE_PROFILES = ("ohlcv-v1", "ta-structure-v1")


def _resolve_exclude_symbols_arg(spec) -> list:
    """Parse ``--exclude-symbols``: a comma list, or ``@path`` to a file.

    The file form is ONE SYMBOL PER LINE (not comma-separated): blank lines and lines starting
    with ``#`` (comments) are skipped -- matches
    ``docs/strategy_research/atr_grid/excluded_symbols.txt``. Returns the symbols
    UPPERCASED, first-occurrence order, de-duplicated. ``None``/empty -> ``[]`` (no-op).
    """
    if not spec:
        return []
    spec = spec.strip()
    if spec.startswith("@"):
        path = spec[1:]
        with open(path, encoding="utf-8") as f:
            raw = [line.strip() for line in f]
        raw = [line for line in raw if line and not line.startswith("#")]
    else:
        raw = [s.strip() for s in spec.split(",") if s.strip()]
    seen: set = set()
    out: list = []
    for s in raw:
        su = s.upper()
        if su not in seen:
            seen.add(su)
            out.append(su)
    return out


def _coverage_report(symbols, interval: str, start: str, end: str, history_source: str):
    """Per-symbol-day intraday coverage of these symbols (``ba2_providers.screener.intraday_coverage``) in the cache of
    ``history_source`` (REQUIRED: the job's own history), None on a daily clock."""
    from app.services.backtest import screener_launch as _sl
    return _sl.coverage_report(symbols, interval, start, end, history_source)


def _coverage_preflight(command: str, symbols, args, history_source: str) -> None:
    """LAUNCH REFUSAL (every intraday ``optimize``): more than the stated share of symbol-days without an intraday bar.  The report
    is printed either way (the screener gate only COUNTS candidates it cannot price).  The check is the function the web API
    shares (``screener_launch.intraday_coverage_preflight``)."""
    from app.services.backtest import screener_launch as _sl
    try:
        _sl.intraday_coverage_preflight(symbols, args.interval, args.start, args.end, history_source, command=command)
    except _sl.ScreenerLaunchRefused as e:
        sys.exit(f"{command}: " + e.body)


def _apply_exclude_symbols(command: str, backtest_block: dict, exclude_symbols: list) -> None:
    """Remove ``exclude_symbols`` from ``backtest_block['enabled_instruments']`` and persist the
    FULL requested list on ``backtest_block['excluded_instruments']``.

    Called AFTER every block that can rewrite ``enabled_instruments`` (--screener,
    --screener-gate-store) and BEFORE ``_apply_market_conditions`` (whose coverage check reads
    ``enabled_instruments`` and must see the REDUCED universe, or it would validate coverage for
    symbols this run can never trade).

    Persisting the full requested list (not just the subset that was present) is what lets a
    re-run reproduce the exclusion even if the resolved universe differs slightly next time
    (a different screener band snapshot, a cache refresh, ...). ``_build_daily_trial_config``
    reads ``excluded_instruments`` back off the run config and carries it into
    ``screener_runtime['excluded_symbols']`` (the classic per-bar screener gate,
    ``daily_engine._screened_symbols_for_bar``) AND into a bypass expert's OWN per-trial settings
    (FactorRanker's ``_screen_universe`` resolves its screener-mode universe straight from the
    metric store, NOT from ``enabled_instruments`` -- see FactorRanker._resolve_universe_source's
    docstring -- so removing symbols from ``enabled_instruments`` alone does not reach it).

    No-op (byte-identical) when ``exclude_symbols`` is empty. Refuses an empty resulting universe
    loudly: a run with nothing left to trade is a launch-time configuration error (CLAUDE.md "no
    silent failure"), not a 0-trade result to discover after hours of compute.
    """
    if not exclude_symbols:
        return
    universe = list(backtest_block.get("enabled_instruments") or [])
    # Uppercased defensively (not just relying on the caller having already normalized it via
    # _resolve_exclude_symbols_arg): both the membership test AND the reported names are on the
    # canonical uppercase form, so a mixed-case universe entry (e.g. a screener union that has
    # not itself been normalized) is matched, and the report always names the symbol the same
    # way regardless of how it happened to be cased in this run's universe.
    excluded_set = {str(s).upper() for s in exclude_symbols}
    removed = sorted({s.upper() for s in universe if s.upper() in excluded_set})
    kept = [s for s in universe if s.upper() not in excluded_set]
    if not kept:
        sys.exit(f"{command}: --exclude-symbols removed the ENTIRE universe "
                 f"({len(universe)} symbols: {sorted(universe)}) -- refusing an empty universe.")
    backtest_block["enabled_instruments"] = kept
    # Persisted verbatim (not just `removed`) — see docstring.
    backtest_block["excluded_instruments"] = list(exclude_symbols)
    print(f"{command}: excluded {len(removed)} of {len(exclude_symbols)} symbols "
          f"({len(kept)} in this universe): "
          f"{', '.join(removed) if removed else '(none of the given symbols were in this universe)'}")


def _refuse_intraday_basis_mismatch(command: str, backtest_block: dict) -> None:
    """EARLY REFUSAL (master side) of a job whose universe holds a symbol whose intraday cache is on a
    different price level than its daily cache (``intraday_basis_preflight``; the same check re-runs at job
    start on every worker, where it is job-fatal). Applies to an intraday-clock job and to an options job
    (whose drawdown refinement reads 5-minute bars); a daily-clock equity job reads no intraday bar and is
    untouched. Called AFTER the final universe is known (--screener, --exclude-symbols).

    Prints the verdict counts and every symbol that could NOT be judged, is on REBASED prices, or (options job)
    has no intraday bars to refine on. A mismatched symbol on the REVIEWED exclusion list
    (``ba2_providers/ohlcv/intraday_basis_exclusions.json``; ``reviewed_by`` starting with "pending" is not in
    force) is REMOVED from the universe with a printed line and recorded on the run
    (``excluded_instruments`` + ``intraday_basis_exclusions``); any other mismatched symbol REFUSES the launch
    with (symbol, factor, class). There is no flag that skips the check."""
    from app.services.backtest import intraday_basis_preflight as pf
    from ba2_common.core.split_basis import IntradayBasisError
    from ba2_providers.ohlcv import intraday_exclusions as _ix
    interval = pf.interval_to_check(backtest_block)
    if interval is None:
        return
    import os as _os
    from ba2_providers.ohlcv import cross_interval_basis as _cib
    n = len(backtest_block["enabled_instruments"])
    print(f"{command}: intraday/daily basis preflight over {n} symbols ({interval}) ...", flush=True)
    workers = max(1, min(8, (_os.cpu_count() or 2) - 1))
    lo, hi = _cib.judged_window(backtest_block["start_date"], backtest_block["end_date"], int(backtest_block["warmup_days"]))
    first = pf.scan(backtest_block["enabled_instruments"], interval, lo, hi, workers=workers,
                    job_kind=pf.job_kind_of(backtest_block))
    force = _ix.in_force(_ix.load_exclusions())
    bad = {r.symbol for r in first.mismatched} | {s for s, _ in first.stale}
    listed = sorted(s for s in bad if s in force)
    if listed:
        applied = [{"symbol": s, "reason": force[s]["reason"], "added": force[s]["added"],
                    "reviewed_by": force[s]["reviewed_by"], "interval": interval} for s in listed]
        print(f"{command}: EXCLUDING {len(listed)} symbols on the reviewed intraday-basis exclusion list from the universe: "
              + "; ".join(f"{e['symbol']} ({e['reason'][:70]}, {e['added']}, reviewed by {e['reviewed_by']})" for e in applied),
              flush=True)
        _apply_exclude_symbols(command, backtest_block,
                               list(backtest_block.get("excluded_instruments") or []) + [s for s in listed])
        backtest_block["intraday_basis_exclusions"] = applied
    unneeded = sorted(s for s in force if s in {x.upper() for x in backtest_block["enabled_instruments"]} and s not in bad)
    if unneeded:
        print(f"{command}: NOTE exclusion-list entries no longer needed (the symbol passes the check now): "
              f"{', '.join(unneeded)} -- ask for the entries to be removed", flush=True)
    try:
        rep = pf.require_for_config(backtest_block, workers=workers)
    except IntradayBasisError as e:
        sys.exit(f"{command}: REFUSED -- {e}")
    print(f"{command}: intraday basis preflight OK: "
          + ", ".join(f"{k}={v}" for k, v in sorted(rep.counts.items())), flush=True)
    if rep.unjudged:
        print(f"{command}: WARNING {len(rep.unjudged)} symbol(s) could not be judged (not refused, NOT ok): "
              + ", ".join(f"{r.symbol}[{r.klass}]" for r in rep.unjudged[:40])
              + (" ..." if len(rep.unjudged) > 40 else ""), flush=True)
    if rep.rebased:
        print(f"{command}: {len(rep.rebased)} universe symbol(s) run on REBASED intraday prices (provenance in "
              f"_split_basis/*.intraday-rebase.json; recorded in the job result); volume NOT adjusted for: "
              f"{', '.join(r['symbol'] for r in rep.rebased if r.get('volume_unadjusted')) or 'none'}", flush=True)
    if rep.bursts:
        print(f"{command}: {len(rep.bursts)} judged-ok symbol(s) carry >= 3 sessions more than 10% off the daily close "
              f"inside this window (short bursts, not refused, recorded in the result): "
              + ", ".join(f"{s}({k})" for s, k in rep.bursts[:25]) + (" ..." if len(rep.bursts) > 25 else ""), flush=True)
    if rep.option_uncovered:
        sess = sum(r.daily_sessions if r.klass == "no_intraday" else r.no_intraday_sessions for r in rep.option_uncovered)
        print(f"{command}: WARNING OPTIONS job: {len(rep.option_uncovered)} underlying(s) have no / too thin {interval} bars, so the "
              f"intraday drawdown refinement SKIPS them ({sess} daily sessions without an intraday bar; recorded in the "
              f"result): " + ", ".join(f"{r.symbol}[{r.klass}]" for r in rep.option_uncovered[:30]), flush=True)


def _apply_market_conditions(command: str, backtest_block: dict, strat, kind: str = "") -> dict:
    """Record the market-condition decisions on a run's backtest block, or do nothing.

    NOTHING is written when no profile is selected: a profile-``none`` run must produce exactly
    today's stored config (and therefore today's configuration digest and today's checkpoint
    identity), or the whole existing archive stops being comparable for a change that did not
    touch it.

    With a profile on, this is the launch-time gate for the two failures the search cannot
    recover from by itself:

    * NO MANIFEST. Every trial would compute its own 128-session indicators from whatever cache
      its worker happened to hold, with no two hosts provably agreeing and nothing saying so. The
      seam refuses such a trial config (Task 7); refusing HERE turns that into one message at
      launch instead of N identical crashed trials.
    * A MANIFEST THAT DOES NOT COVER THE RUN. Every gate on a missing symbol reads
      ``missing_session`` for the whole run: the symbol never enters, and the genome that would
      have traded it scores as if its strategy simply did not fire there. A feature-cache miss
      must not become a property of the fitness landscape, so the run is refused NAMING the
      missing symbols (the same message and the same check the per-trial seam applies).
    * A MANIFEST FOR ANOTHER WINDOW. The same failure, invisible to the symbol check: a snapshot
      warmed over 2024-03 carries every symbol of a 2025 universe and not one row it will read
      (review 2026-09-16, F1 -- reproduced against this preflight, which accepted the pin and
      wrote it onto the run). So the run's decision window is checked against the snapshot's too,
      with the unexplained holes inside it -- and NOT against the observations that are
      legitimately undefined (the warm-up prefix, a mid-window listing, an unconfirmed pivot).

    With a profile on it ALSO writes the ``market_condition_profile`` EXPERT SETTING onto every
    expert spec of the job: that setting is what LIVE reads and what the backtest seam resolves
    the run's profiles from, so the gates, the data supply and the deployed twin all come from
    one string.

    REFUSED for a strategy key whose builders emit no market leaves (see
    :data:`_MARKET_CONDITION_STRATEGIES`): the job would be labelled gated, would be held to the
    snapshot's coverage, and would search no market genes at all.

    Returns the recorded block (``{}`` when the profile is off).
    """
    if _MARKET_CONDITION_PROFILES and kind and kind not in _MARKET_CONDITION_STRATEGIES:
        # A strategy whose builders emit NO market leaves would be labelled gated, would demand
        # snapshot coverage of its own universe, and would search exactly zero market genes --
        # so `optimize-batch --strategies S1,O_STK --market-condition-profile ...` produced an
        # O_STK job that failed coverage against the gated universe while claiming to be gated.
        sys.exit(f"{command}: --market-condition-profile: {kind!r} emits no market-condition "
                 f"gates (gated keys: {sorted(_MARKET_CONDITION_STRATEGIES)}). Drop the flag, or "
                 f"run the gated keys in a job of their own.")
    if _MARKET_EXIT_KINDS_SELECTED and kind and kind not in _EQUITY_MARKET_CONDITION_STRATEGIES:
        # --market-exit is attached ONLY by the equity dispatch in _build_strategy (design section
        # 5.2 scopes it to S1-S7); an option kind would otherwise silently build WITHOUT the
        # requested exit rules while the command line claims they are on.
        sys.exit(f"{command}: --market-exit is equity-only (S1-S7) in this delivery, and "
                 f"{kind!r} is not one of them ({sorted(_EQUITY_MARKET_CONDITION_STRATEGIES)}). "
                 f"Drop the flag, or run the equity keys in a job of their own.")
    if not _MARKET_CONDITION_PROFILES:
        if _MARKET_CONDITION_MANIFESTS:
            # Ignoring it would run an UNGATED grid from a command line that says otherwise, and
            # the driver folds the manifest into the job-name digest -- so the result would look
            # gated in every listing afterwards.
            sys.exit(f"{command}: --market-condition-manifest "
                     f"{sorted(_MARKET_CONDITION_MANIFESTS.values())!r} was given without "
                     f"--market-condition-profile; nothing would read it. Pass the profile, or "
                     f"drop the manifest.")
        return {}
    from types import SimpleNamespace

    from app.services.backtest.seam_wiring import (
        check_market_condition_coverage,
        check_market_condition_window,
    )
    from ba2_common.core.market_conditions import PROFILES

    universe = list(backtest_block.get("enabled_instruments") or [])
    # THE RUN'S DECISION WINDOW, carried into the coverage check. Symbol presence does not say
    # whether the snapshot holds the ROWS this run will read: one warmed over another window
    # carries every symbol and serves missing_session on every decision date of this one (review
    # 2026-09-16, F1). A block with no window cannot be checked at all, and an unvalidated pin is
    # exactly the failure this refusal exists for, so it is refused here rather than dispatched.
    start, end = backtest_block.get("start_date"), backtest_block.get("end_date")
    if start in (None, "") or end in (None, ""):
        sys.exit(f"{command}: --market-condition-profile needs the run's backtest window to "
                 f"validate the pinned snapshot against; this backtest block carries no "
                 f"start_date/end_date ({sorted(backtest_block)!r}).")
    manifests: dict = {}
    facts_by_profile: dict = {}
    warmed: dict = {}
    for profile in _MARKET_CONDITION_PROFILES:
        digest = _MARKET_CONDITION_MANIFESTS.get(profile)
        if not digest:
            sys.exit(f"{command}: --market-condition-profile {profile!r} needs a "
                     f"--market-condition-manifest digest OF ITS OWN. An optimization pins one "
                     f"prepared snapshot PER PROFILE and carries every digest into every trial "
                     f"(tools/warm_market_conditions.py plan/build/verify/prepare-host); "
                     f"computing the indicators per trial is not a fallback this path takes.")
        try:
            facts = _market_condition_manifest_facts(digest, profile)
        except Exception as e:  # noqa: BLE001 -- any manifest fault is a launch-time refusal
            sys.exit(f"{command}: market-condition manifest {digest!r} for profile {profile!r} is "
                     f"not usable on this host: {e}")
        facts = dict(facts)          # the cached dict is shared across a batch's jobs
        reader = facts.pop("reader")
        try:
            # PER PROFILE: two snapshots were warmed separately and can cover different symbols
            # and different windows. Both halves run here, ONCE per (digest, universe, window) --
            # the session check memoises on exactly that key, so a batch of jobs sharing a pin
            # pays for it once and no trial repeats it.
            # ``execution_interval``: the window check reads the run's clock (an intraday run reads the
            # prior session's row), exactly as the per-run seam check on the real config does.
            check_config = {"enabled_instruments": universe, "start_date": str(start),
                            "end_date": str(end), "_ga_trial": True,
                            "execution_interval": backtest_block.get("execution_interval") or "1d"}
            check_market_condition_coverage(check_config, SimpleNamespace(mapped_reader=reader))
            check_market_condition_window(check_config, SimpleNamespace(mapped_reader=reader))
            if facts.get("option_source"):
                _check_chain_manifest(command, profile, digest, facts, reader, backtest_block, kind,
                                      universe, start, end)
        except ValueError as e:
            sys.exit(f"{command}: {e}")
        if facts.get("option_source") and _IV_QUALITY["accept"]:
            facts["iv_quality_accepted"] = list(_IV_QUALITY["accept"])
        manifests[profile] = digest
        facts_by_profile[profile] = facts
        warmed[profile] = len(reader.symbols())

    # THE EXPERT SETTING is what live reads and what the backtest seam resolves the profiles
    # from (Task 12), so it is written onto every expert spec of the job. A job with no expert
    # spec to carry it would produce trials whose gates no DEPLOY could reproduce -- the payload
    # carries settings, not this run-level key -- so that is refused rather than half-written.
    from ba2_common.core.market_condition_rules import PROFILE_SETTING

    specs = [spec for spec in (backtest_block.get("experts") or []) if isinstance(spec, dict)]
    if not specs:
        sys.exit(f"{command}: --market-condition-profile needs the run's expert spec(s) to write "
                 f"{PROFILE_SETTING} onto; this backtest block carries none "
                 f"({sorted(backtest_block)!r}). The setting is what live and the backtest seam "
                 f"both read, so a job without it would be gated in the config and ungated the "
                 f"moment its genome is deployed.")
    setting_value = _market_condition_setting_value()
    # The option store a CHAIN profile's snapshot was built from (iv-v1 only; absent otherwise, so
    # every other job's expert settings are byte-identical): live serves the gate only for a source it
    # can read, and the deploy importer checks it. One chain profile exists, so one source.
    from ba2_common.core.market_condition_rules import OPTION_SOURCE_SETTING
    chain_sources = sorted({f["option_source"] for f in facts_by_profile.values() if f.get("option_source")})
    if len(chain_sources) > 1:
        sys.exit(f"{command}: chain-profile snapshots built from different option sources {chain_sources}")
    for spec in specs:
        # ``"settings": None`` is a real shape -- it is exactly what the READER at
        # seam_wiring.market_condition_profile_setting guards with its isinstance check -- and
        # ``setdefault`` would hand it back and raise TypeError on the assignment. Both sides
        # treat a non-dict settings value as "no settings yet".
        if not isinstance(spec.get("settings"), dict):
            spec["settings"] = {}
        spec["settings"][PROFILE_SETTING] = setting_value
        if chain_sources:
            spec["settings"][OPTION_SOURCE_SETTING] = chain_sources[0]
    # The RESOLVED list is recorded too. It is redundant with the setting BY CONSTRUCTION -- the
    # seam refuses a config where the two disagree -- and it is what every stored-config consumer
    # (re-runs, robustness variants, top-N persist, tools/backtest_parity.py) already reads.
    backtest_block["market_condition_profiles"] = list(_MARKET_CONDITION_PROFILES)
    backtest_block["market_condition_manifests"] = manifests
    genes = _market_condition_gene_names(strat)
    recorded = {
        "profiles": list(_MARKET_CONDITION_PROFILES),
        "manifests": manifests,
        "calc_versions": {p: PROFILES[p].calc_version for p in _MARKET_CONDITION_PROFILES},
        "facts": facts_by_profile,
        "fields": [f.to_dict() for p in _MARKET_CONDITION_PROFILES for f in PROFILES[p].fields],
        "genes": genes,
        "gene_count": len(genes),
    }
    backtest_block["market_condition"] = recorded
    shown = ", ".join(f"{p} {manifests[p]} ({warmed[p]} symbols warmed)"
                      for p in _MARKET_CONDITION_PROFILES)
    print(f"{command}: market-condition {shown}; {len(genes)} added genes; population and "
          f"generations are NOT scaled by the profile(s)")
    return recorded


def _check_chain_manifest(command: str, profile: str, digest: str, facts: dict, reader, backtest_block: dict,
                          kind: str, universe: list, start, end, iv_quality: Optional[dict] = None) -> None:
    """Refusals (``ValueError``) for a CHAIN-profile snapshot (iv-v1), review 2026-11-15; the launch turns
    them into its exit, a deferred walk-forward test (``_check_rebased_market_conditions``) raises them.

    * THE OPTION SOURCE. An OPTION job must read the same chain store the snapshot was built from: a
      ThetaData-built iv snapshot gating an AlphaVantage-store job would gate on one vendor's chain
      and trade another's. (An equity job trades no chain, so only the record applies to it.)
    * THE CHAIN QUALITY over exactly this run's sessions: a symbol whose IV is unknown for a long
      run, or for too large a share, while the stock trades is refused by name unless accepted with
      ``--iv-quality-accept`` (thresholds ``--iv-quality-max-run/-max-rate``). This is what keeps a
      broken chain from hiding behind ``insufficient_history`` / a leading ``missing_session``.

    ``iv_quality``: those thresholds (the ``_IV_QUALITY`` shape); None = this command's (``_IV_QUALITY``).
    """
    from ba2_common.core.market_condition_iv_quality import (
        MAX_RATE, MAX_RUN, quality_for_window, quality_problems,
    )

    iv_quality = _IV_QUALITY if iv_quality is None else iv_quality
    source = facts["option_source"]
    store = backtest_block.get("options_store")
    if kind and kind in _OPTION_STRATEGY_KEYS:
        want = _OPTIONS_STORE_FOR_OPTION_SOURCE.get(source)
        if want is None or store != want:
            raise ValueError(
                f"market-condition manifest {digest} ({profile}) was built from option source "
                f"{source!r}, which is the {want!r} store, but this option job reads options_store "
                f"{store!r}. A gate on one vendor's chain must not filter trades priced on another's: "
                f"run the job on {want!r} or build the snapshot from the job's store.")
    from app.services.backtest.price_source import _is_intraday
    quality = quality_for_window(reader, universe, start, end,
                                 intraday=_is_intraday(backtest_block.get("execution_interval") or "1d"))
    max_run = MAX_RUN if iv_quality["max_run"] is None else int(iv_quality["max_run"])
    max_rate = MAX_RATE if iv_quality["max_rate"] is None else float(iv_quality["max_rate"])
    refused, accepted = quality_problems(quality, max_run=max_run, max_rate=max_rate,
                                         accept=iv_quality["accept"])
    for line in accepted:
        print(f"{command}: ACCEPTED chain-quality breach (--iv-quality-accept): {line}")
    if refused:
        shown = " | ".join(refused[:20]) + (f" | ... and {len(refused) - 20} more" if len(refused) > 20 else "")
        raise ValueError(
            f"market-condition manifest {digest} ({profile}): {len(refused)} symbol(s) have "
            f"an unknown implied volatility for a run longer than {max_run} sessions or on more than "
            f"{max_rate:.0%} of this run's sessions while the stock trades -- a broken or late option "
            f"chain, which every iv gate would silently refuse: {shown}. Drop them from the universe, "
            f"repair the chain and re-warm, or accept them by name with --iv-quality-accept.")


_OPTIMIZE_PARSER = None


def _optimize_parser():
    """The REAL ``optimize`` sub-parser ``main`` builds, captured without running anything (``main`` is
    entered with ``parse_args`` intercepted; the working directory and ``_CALLER_CWD`` are restored).
    Cached per process. The one source of truth for how an optimize token list is READ."""
    global _OPTIMIZE_PARSER, _CALLER_CWD
    if _OPTIMIZE_PARSER is None:
        class _Captured(Exception):
            pass

        def _capture(self, args=None, namespace=None):
            raise _Captured(self)

        real, cwd, caller = argparse.ArgumentParser.parse_args, os.getcwd(), _CALLER_CWD
        argparse.ArgumentParser.parse_args = _capture
        try:
            main(["optimize"])
            raise RuntimeError("ba2test_launcher.main returned before parsing")
        except _Captured as e:
            top = e.args[0]
        finally:
            argparse.ArgumentParser.parse_args = real
            os.chdir(cwd)
            _CALLER_CWD = caller
        sub = next(a for a in top._actions if isinstance(a, argparse._SubParsersAction))
        _OPTIMIZE_PARSER = sub.choices["optimize"]
    return _OPTIMIZE_PARSER


def _canonical_optimize_tokens(tokens) -> list:
    """``tokens`` (optimize args) as argparse READS them, spelled out: every ``--option`` resolved to its
    full flag (an exact match first, else the ONE flag it abbreviates -- the optimize parser allows
    abbreviations) and ``--flag=value`` split into ``--flag value``. An option argparse would refuse
    (unknown, ambiguous, a value given to a switch) raises ``ValueError`` naming it. Values and the
    order of the tokens are kept, so a repeated flag still means "the last one wins"."""
    actions = _optimize_parser()._option_string_actions
    longs = [s for s in actions if s.startswith("--")]
    out = []
    for t in tokens:
        if not isinstance(t, str) or not t.startswith("--") or t == "--":
            out.append(t)
            continue
        opt, eq, val = t.partition("=")
        if opt in actions:
            full = opt
        else:
            hits = [s for s in longs if s.startswith(opt)]
            if len(hits) != 1:
                raise ValueError(f"optimize option {opt!r} is "
                                 + (f"ambiguous ({', '.join(sorted(hits))})" if hits else "unknown")
                                 + ": spell the flag out")
            full = hits[0]
        if eq and actions[full].nargs == 0:
            raise ValueError(f"optimize switch {full} takes no value, got {t!r}")
        out += [full, val] if eq else [full]
    return out


def _data_rebase_from_optimize_args(tokens) -> dict:
    """The DATA choices an ``optimize`` command line states, for ``_rebase_run_data``.

    goal2027 two-phase walk-forward (docs/plans/2026-11-02-goal2027-two-phase-walk-forward.md): a fold
    trained in phase A is tested in phase B on the data of the command that runs the test. Returns
    ``static_universe`` (the ``--universe`` list of a non-screener job, else None), ``screener_store``
    (``--screener-store`` of a screener job, else None), ``manifests`` (``{profile: digest}`` from
    ``--market-condition-manifest``, both spellings, else None) and ``exclude_symbols`` (the current
    ``--exclude-symbols``; ``[]`` when the command excludes nothing). Pure: no launcher global is set.

    The tokens are read the way the TRAIN job's argparse read them (``_canonical_optimize_tokens``:
    abbreviations and ``--flag=value`` resolved) and a repeated flag's LAST value wins, as in argparse
    -- an operator override after the recipe must reach the test exactly as it reached the training.
    """
    tokens = _canonical_optimize_tokens(list(tokens))

    def value(flag):
        at = [i for i, t in enumerate(tokens[:-1]) if t == flag]
        return tokens[at[-1] + 1] if at else None

    screener = "--screener" in tokens
    universe = value("--universe")
    profiles = [p.strip() for p in str(value("--market-condition-profile") or "").split(",")
                if p.strip() and p.strip() != "none"]
    raw = [t.strip() for t in str(value("--market-condition-manifest") or "").split(",") if t.strip()]
    manifests = None
    if raw:
        if any("=" in t for t in raw):
            if not all("=" in t for t in raw):
                raise ValueError(f"--market-condition-manifest {raw!r} mixes bare digests with profile=digest pairs")
            manifests = {t.partition("=")[0].strip(): t.partition("=")[2].strip() for t in raw}
        elif len(raw) != len(profiles):
            raise ValueError(f"{len(raw)} --market-condition-manifest digest(s) for profile(s) {profiles!r}")
        else:
            manifests = dict(zip(profiles, raw))
    spec = {"static_universe": (None if screener or not universe
                                else [s.strip().upper() for s in universe.split(",") if s.strip()]),
            "screener_store": value("--screener-store") if screener else None,
            "manifests": manifests,
            "exclude_symbols": _resolve_exclude_symbols_arg(value("--exclude-symbols"))}
    # ``screener_panel``: the daily panel a live-simulation screen reads (``--screener-panel``, the option
    # STYLE jobs). Present only when a screener command states one, so every other command's spec (the stock
    # grid's) is unchanged.
    if screener and value("--screener-panel"):
        spec["screener_panel"] = value("--screener-panel")
    # ``gate_wheel_panel``: the daily panel of a GATE-ONLY run's wheel genes (``--screener-gate-wheel-panel``, the option
    # matrix). Present only when stated, so every other command's spec is unchanged.
    if not screener and value("--screener-gate-store") and value("--screener-gate-wheel-panel"):
        spec["gate_wheel_panel"] = value("--screener-gate-wheel-panel")
    # ``iv_quality``: the chain-quality thresholds the test's iv-v1 snapshot is held to
    # (``_check_rebased_market_conditions``). Present only when the command states an ``--iv-quality-*`` flag.
    iv_flags = ("--iv-quality-accept", "--iv-quality-max-run", "--iv-quality-max-rate")
    if any(f in tokens for f in iv_flags):
        spec["iv_quality"] = _iv_quality_from(*(value(f) for f in iv_flags))
    return spec


def _rebase_run_data(backtest_block: dict, spec: dict, command: str = "walk-forward test") -> dict:
    """A COPY of a stored run block whose DATA choices are the current command's (``spec`` from
    ``_data_rebase_from_optimize_args``); the genome, the expert settings, the gene lists and every
    other key stay the stored run's. Applied by ``_persist_top_backtests(data_rebase=)`` AFTER the window
    override, so the manifest checks run on the TEST window.

    * universe: a static run takes the current ``--universe``; a screener run reads the current
      ``--screener-store`` (its superset is then recomputed for the test window by
      ``_test_window_static_universe``, with these exclusions). A GATE-ONLY block
      (``screener_opt.gate_only``, ``--screener-gate-store``: the option grids' per-bar price cap)
      is a STATIC run: its universe is the static ``--universe``, so it takes the current one, and
      its gate store is kept as stored (the option walk-forward cell name carries the gate-store
      path, so a cell is only ever tested with the store it was trained with). A daily-panel
      screen (``--screener-panel``, the option style jobs) reads the current command's panel
      (``rerun_handler.with_screener_panel``: same criteria version, recorded as
      ``_screener_panel_override``); without one the stored panel is kept;
    * exclusions: the stored list PLUS the current one, removed from the universe (an exclusion is
      never lifted by a rebase);
    * market-condition manifests: the current digest per profile. The profile SET must be the train
      job's (it is part of the gene space). They are validated like a launch by
      ``_check_rebased_market_conditions``, which ``_persist_top_backtests`` runs on the FINAL block (after
      the test-window universe recompute), not here: the universe this function leaves is not yet the
      one a screener run tests on.

    Every mismatch is a ``ValueError``: a test on data the command did not state is not a test of it.
    """
    import copy as _copy
    block = _copy.deepcopy(backtest_block)
    # A gate-only screener_opt does not make a screener run (_screener_gate_opt_block: the universe
    # stays the static --universe and no screener gene is searched).
    screener = bool(block.get("screener_opt")) and not block["screener_opt"].get("gate_only")
    if screener and spec.get("static_universe") is not None:
        raise ValueError(f"{command}: the run is a screener run; a static --universe cannot replace its universe")
    if not screener and spec.get("screener_store"):
        raise ValueError(f"{command}: --screener-store given for a static-universe (non-screener) run")
    if screener:
        if spec.get("screener_store"):
            block["screener_opt"]["store"] = spec["screener_store"]
        if spec.get("screener_panel"):
            # The current command's daily panel (its criteria version must be the train job's; a
            # store-only screen block is refused): the rerun tool's own re-pointing, so the panel
            # path, fingerprint and checks are the ones every panel re-run uses.
            from app.services.backtest.rerun_handler import with_screener_panel
            block = with_screener_panel(block, spec["screener_panel"], row_id=command)
        universe = list(block.get("enabled_instruments") or [])
    else:
        if not spec.get("static_universe"):
            raise ValueError(f"{command}: a static-universe run needs the current --universe to be tested on")
        universe = list(spec["static_universe"])
        # A gate-only block's WHEEL panel (the option matrix's trend / quality genes): the current command's panel, as a
        # daily-panel screen takes its --screener-panel (phase B tests 2026 on the panel that covers it). The gate store
        # itself is kept as stored (see above). Without one in the command the stored panel is kept.
        so = block.get("screener_opt")
        stored_wheel = isinstance(so, dict) and bool(so.get("wheel_panel"))
        if spec.get("gate_wheel_panel"):
            if not stored_wheel:
                raise ValueError(f"{command}: --screener-gate-wheel-panel given for a run trained without the wheel "
                                 f"genes")
            stamp = _gate_wheel_panel_stamp(spec["gate_wheel_panel"])
            block["screener_opt"] = {**so, "wheel_panel": stamp["wheel_panel"],
                                     "wheel_panel_fingerprint": stamp["wheel_panel_fingerprint"]}
        elif stored_wheel:
            # never a silent keep: the test window (2026 in phase B) may lie outside the stored panel, and the command
            # is the place that states which data the test reads
            raise ValueError(f"{command}: the run was trained with the wheel genes on the daily panel "
                             f"{so['wheel_panel']}; the test command states no --screener-gate-wheel-panel (pass the "
                             f"panel that covers the test window)")
        if stored_wheel:
            from ba2_common.core.ohlcv_history import resolve_job_history_source as _rjhs
            uncovered = _gate_wheel_uncovered(block["screener_opt"], universe, _rjhs(block))
            if uncovered:
                raise ValueError(f"{command}: {len(uncovered)} universe symbols cannot be judged by the wheel panel "
                                 f"{block['screener_opt']['wheel_panel']} (not in it, or on its reviewed exclusion "
                                 f"list): {', '.join(uncovered[:30])}")
    # UNION with the stored list, never a replacement: the per-bar screener gate and FactorRanker read
    # ``excluded_instruments`` directly, so dropping a stored exclusion could readmit a symbol.
    excluded = list(block.get("excluded_instruments") or [])
    excluded += [s for s in (spec.get("exclude_symbols") or []) if s.upper() not in {e.upper() for e in excluded}]
    ex = {s.upper() for s in excluded}
    kept = [s for s in universe if s.upper() not in ex]
    if not kept:
        raise ValueError(f"{command}: the current exclusions remove the entire universe ({len(universe)} symbols)")
    block["enabled_instruments"] = kept
    block["excluded_instruments"] = excluded

    stored = dict(block.get("market_condition_manifests") or {})
    current = dict(spec.get("manifests") or {})
    if stored or current:
        if not stored:
            raise ValueError(f"{command}: manifest(s) {current!r} given for a run trained without market conditions")
        if not current:
            raise ValueError(f"{command}: the run was trained with market-condition manifests {stored!r}; the test "
                             f"command states none (pass --market-condition-manifest for the new data)")
        if set(current) != set(stored):
            raise ValueError(f"{command}: profile(s) {sorted(current)} differ from the train job's {sorted(stored)}")
        block["market_condition_manifests"] = current
        if isinstance(block.get("market_condition"), dict):
            block["market_condition"]["manifests"] = dict(current)
    return block


def _check_rebased_market_conditions(block: dict, spec: dict, command: str = "walk-forward test") -> dict:
    """Validate a rebased block's market-condition snapshots like a fresh launch of the same configuration,
    on the block AS IT WILL RUN: after ``_rebase_run_data`` and the test-window universe recompute
    (``_test_window_static_universe``), so coverage is judged on the TEST universe, over the TEST window,
    on the run's own clock (``execution_interval``). A chain profile (iv-v1) is also held to:

    * its option source: the train job wrote it as the ``market_condition_option_source`` expert setting,
      which the stored ``options_store`` was checked against at launch, so the new snapshot must name the
      same source (the per-run seam check, ``seam_wiring._check_option_source_setting``, run here first);
    * its chain quality over this universe and window, with the CURRENT command's ``--iv-quality-*``
      thresholds (``spec["iv_quality"]``, else the defaults); an acceptance is recorded as at launch.

    Returns a COPY with the facts of each new snapshot recorded. A block without manifests is returned
    unchanged. Every refusal is a ``ValueError``."""
    import copy as _copy
    from types import SimpleNamespace

    manifests = dict(block.get("market_condition_manifests") or {})
    if not manifests:
        return block
    from app.services.backtest import seam_wiring as _sw
    iv_quality = spec.get("iv_quality") or _iv_quality_from(None, None, None)
    out = _copy.deepcopy(block)
    universe = list(out.get("enabled_instruments") or [])
    start, end = out["start_date"], out["end_date"]
    facts_by_profile = {}
    for profile, digest in manifests.items():
        facts = dict(_market_condition_manifest_facts(digest, profile))
        reader = facts.pop("reader")
        check = {"enabled_instruments": universe, "start_date": str(start), "end_date": str(end),
                 "_ga_trial": True, "execution_interval": out.get("execution_interval") or "1d",
                 "experts": out.get("experts")}
        _sw.check_market_condition_coverage(check, SimpleNamespace(mapped_reader=reader))
        _sw.check_market_condition_window(check, SimpleNamespace(mapped_reader=reader))
        if facts.get("option_source"):
            _sw._check_option_source_setting(check, profile, SimpleNamespace(mapped_reader=reader))
            # A train job from before that expert setting existed has nothing for the seam check to compare;
            # its launch still recorded the source of the snapshot it trained on (block facts, not yet
            # replaced: they are rewritten below).
            trained_on = (((block.get("market_condition") or {}).get("facts") or {}).get(profile) or {}
                          ).get("option_source")
            if trained_on and trained_on != facts["option_source"]:
                raise ValueError(
                    f"{command}: market-condition manifest {digest} ({profile}) was built from option source "
                    f"{facts['option_source']!r}, but the train job's snapshot was built from {trained_on!r}. "
                    f"A gate trained on one vendor's chain must not be tested on another's: build the test "
                    f"snapshot from {trained_on!r}.")
            try:
                _check_chain_manifest(command, profile, digest, facts, reader, out, "", universe, start, end,
                                      iv_quality=iv_quality)
            except ValueError as e:
                raise ValueError(f"{command}: {e}") from e
            if iv_quality["accept"]:
                facts["iv_quality_accepted"] = list(iv_quality["accept"])
        facts_by_profile[profile] = facts
    if isinstance(out.get("market_condition"), dict):
        out["market_condition"]["facts"] = facts_by_profile
    return out


def _apply_benchmark_regime(command: str, backtest_block: dict, strat, kind: str = "") -> dict:
    """Record the SPY regime gate on a run's backtest block, or do nothing.

    NOTHING is written (and ``{}`` returned) with the flag off: the stored config, its digest and
    the checkpoint identity of every existing run stay unchanged. With it on:

    * REFUSED for a key whose builders emit no SPY leaves (anything outside
      ``_PURE_OPTION_STRATEGIES`` and the equity S1-S7, goal2027 2.3), and for a job whose built
      strategy carries none (a bypass expert's minimal strategy): the job would be labelled gated
      and search no such gene;
    * REQUIRES the job's resolved ``ohlcv_history_source``: the SPY series the regime is computed
      from is the job's own history, so it is stamped here and printed.
    """
    if not _BENCHMARK_REGIME_GATES:
        return {}
    gated_keys = _PURE_OPTION_STRATEGIES | _EQUITY_MARKET_CONDITION_STRATEGIES
    if kind and kind not in gated_keys:
        sys.exit(f"{command}: --benchmark-regime-gates: {kind!r} emits no SPY regime gates "
                 f"(gated keys: {sorted(gated_keys)}). Drop the flag, or run the "
                 f"gated keys in a job of their own.")
    source = backtest_block.get("ohlcv_history_source")
    if not source:
        sys.exit(f"{command}: --benchmark-regime-gates needs the job's resolved "
                 f"ohlcv_history_source (the SPY series is read from it); none on the run config")
    from ba2_common.core.market_conditions import BENCHMARK_FIELDS

    from app.services.strategy_param_space import collect_param_space

    bench = set(BENCHMARK_FIELDS)

    def _has_gate(node) -> bool:
        if isinstance(node, list):
            return any(_has_gate(n) for n in node)
        if isinstance(node, dict):
            return node.get("field") in bench or any(_has_gate(v) for v in node.values())
        return False

    if not _has_gate(getattr(strat, "entry_rules", None) or []):
        sys.exit(f"{command}: --benchmark-regime-gates: the built strategy carries no SPY regime "
                 f"gate (a bypass expert builds no entry rules); drop the flag for this job")
    genes = sorted(g for g in collect_param_space(strat) if "-spy-" in g)
    recorded = {"symbol": "SPY", "history_source": source, "trend": "sma200+sma50slope10",
                "vol": "rv20-rank504", "genes": genes, "gene_count": len(genes)}
    backtest_block["benchmark_regime_gates"] = True
    backtest_block["benchmark_regime"] = recorded
    print(f"{command}: benchmark regime gates on (SPY, {source}); {len(genes)} added genes; "
          f"population and generations are NOT scaled")
    return recorded


def _resolve_market_condition_mode(raw, command: str) -> str:
    """Parse ``--market-condition-mode``; sets and returns the module global.

    ``searched`` (default) is today's behaviour: the entry gates and (with ``--market-exit``) the
    exit rules are GA genes. ``all-off`` is the matched control (design section 6): every market
    gene is frozen off -- ``_append_equity_market_condition_gates``/``_append_equity_market_exit_
    rules`` skip the strategy entirely, so the built tree is byte-identical to profile ``none``,
    while ``_apply_market_conditions`` still pins/validates the SAME manifest and writes the SAME
    ``market_condition_profile`` expert setting, so the control pays the same data-supply cost."""
    global _MARKET_CONDITION_MODE
    mode = raw or _MARKET_CONDITION_MODE_SEARCHED
    if mode not in (_MARKET_CONDITION_MODE_SEARCHED, _MARKET_CONDITION_MODE_ALL_OFF):
        sys.exit(f"{command}: --market-condition-mode must be "
                 f"{_MARKET_CONDITION_MODE_SEARCHED!r} or {_MARKET_CONDITION_MODE_ALL_OFF!r}, "
                 f"got {mode!r}")
    _MARKET_CONDITION_MODE = mode
    return _MARKET_CONDITION_MODE


def _resolve_market_exit_kinds(raw, command: str) -> tuple:
    """Parse ``--market-exit``; sets and returns the module global (``()`` = no market exits).

    Mirrors ``tools/strategy_research/exploration/market_conditions.py:exit_selection``: distinct
    kinds from ``MARKET_EXIT_KINDS``, requires a profile (the rules read market conditions) and
    requires the ``searched`` arm (the all-off control cannot carry searched exit genes -- design
    section 6, "identical except every market gene frozen off")."""
    global _MARKET_EXIT_KINDS_SELECTED
    from ba2_common.core.market_condition_templates import (
        ALL_MARKET_EXIT_KINDS, INDEPENDENT_EXIT_KINDS, MARKET_EXIT_KINDS)

    tokens = tuple(t.strip() for t in str(raw or "").split(",") if t.strip())
    if not tokens:
        _MARKET_EXIT_KINDS_SELECTED = ()
        return _MARKET_EXIT_KINDS_SELECTED
    unknown = [t for t in tokens if t not in ALL_MARKET_EXIT_KINDS]
    if unknown or len(set(tokens)) != len(tokens):
        sys.exit(f"{command}: --market-exit takes distinct kinds from "
                 f"{','.join(ALL_MARKET_EXIT_KINDS)}; got {list(tokens)!r}")
    if any(t in MARKET_EXIT_KINDS for t in tokens):
        # exit/stop/tp read market conditions; rsi/spy read their own registries and need neither
        if not _MARKET_CONDITION_PROFILES:
            sys.exit(f"{command}: --market-exit {','.join(t for t in tokens if t in MARKET_EXIT_KINDS)} "
                     f"requires --market-condition-profile (the rules read market conditions)")
        if _MARKET_CONDITION_MODE != _MARKET_CONDITION_MODE_SEARCHED:
            sys.exit(f"{command}: --market-exit adds searched genes; --market-condition-mode "
                     f"{_MARKET_CONDITION_MODE!r} is the no-impact control and cannot carry them")
    if "spy" in tokens and not _BENCHMARK_REGIME_GATES:
        sys.exit(f"{command}: --market-exit spy requires --benchmark-regime-gates (the rule reads the SPY "
                 f"regime that flag makes the run publish; without it the rule would never evaluate)")
    # (the rsi kind reads the per-symbol pullback RSI fields, served by every run's condition registry; the
    # S1-S7 / non-bypass requirement --pullback-gates has is enforced by _check_market_exit_independent)
    _MARKET_EXIT_KINDS_SELECTED = tuple(k for k in ALL_MARKET_EXIT_KINDS if k in tokens)
    return _MARKET_EXIT_KINDS_SELECTED


def _check_market_exit_independent(command: str, strat, kind: str = "") -> None:
    """Refuse ``--market-exit rsi|spy`` for a job whose built strategy carries no such rule: it would be
    labelled with the kind and search no such gene (a bypass expert builds no exit rules; for ``spy`` the
    stop is also dropped where a catch-all exit rule adjusts the stop-loss on every bar, see
    ``_insert_equity_market_exit_rules``). The same two checks ``--pullback-gates`` has:
    equity S1-S7 only, and a requested rule must really be in the built strategy."""
    from ba2_common.core.market_condition_templates import (
        INDEPENDENT_EXIT_KINDS, RSI_EXIT_RULE_SUFFIX, SPY_STOP_RULE_SUFFIX)

    wanted = [k for k in _effective_market_exit_kinds(kind) if k in INDEPENDENT_EXIT_KINDS]
    if not wanted:
        return
    if kind and kind not in _EQUITY_MARKET_CONDITION_STRATEGIES:
        sys.exit(f"{command}: --market-exit {','.join(wanted)}: {kind!r} is not an equity S1-S7 strategy "
                 f"(keys: {sorted(_EQUITY_MARKET_CONDITION_STRATEGIES)}). Drop the kind for this job.")
    suffix = {"rsi": RSI_EXIT_RULE_SUFFIX, "spy": SPY_STOP_RULE_SUFFIX}
    ids = [str(r.get("id")) for r in (getattr(strat, "exit_rules", None) or []) if isinstance(r, dict)]
    missing = [k for k in wanted if not any(i.endswith(suffix[k]) for i in ids)]
    if len(missing) == len(wanted):
        # PARTIAL omission stays allowed and printed (``_insert_equity_market_exit_rules`` drops the spy stop,
        # like the market stop, where a catch-all rule adjusts the stop-loss every bar); a job with NONE of the
        # requested rules would be labelled with the kinds and search no such gene.
        sys.exit(f"{command}: --market-exit {','.join(missing)}: the built strategy carries no such exit rule "
                 f"(a bypass expert builds no exit rules, or a catch-all exit rule that adjusts the stop-loss "
                 f"every bar dropped the spy stop); drop the kind for this job")


def _resolve_search_sl_loosen(raw, command: str) -> bool:
    """Parse ``--search-sl-loosen``; sets and returns the module global."""
    global _SEARCH_SL_LOOSEN
    _SEARCH_SL_LOOSEN = bool(raw)
    return _SEARCH_SL_LOOSEN


def _sl_loosen_gene_space() -> dict:
    """The ONE ``allow_ruleset_sl_loosen`` expert gene (``model:`` once collected) ``--search-sl-loosen`` adds ({} when off).

    Int 0/1 like every other RM toggle gene (``use_atr_stop``, ``screener_weinstein_stage2_only``)
    -- ``_build_daily_trial_config`` merges it straight onto the expert's per-trial settings
    (``overrides``, no whitelist in that path: every ``model:*`` key flows through unconditionally)
    and ``ruleset_sl_loosen_allowed``/``coerce_bool`` read it back as a real bool regardless of
    whether it lands as an int or (an older row's) the JSON string ``"1"``. NOT gated by
    ``_MARKET_CONDITION_MODE`` -- design D6 requires it searched in BOTH arms, or the comparison
    would measure two things at once."""
    if not _SEARCH_SL_LOOSEN:
        return {}
    # Keyed by the PLAIN setting name, like every other expert gene (``risk_per_trade_pct``,
    # ``use_atr_stop``): ``collect_param_space`` adds the ``model:`` namespace itself, and
    # ``decode_params`` strips exactly one. Keying it ``model:allow_ruleset_sl_loosen`` here made
    # the gene ``model:model:...`` and the trial setting ``model:allow_ruleset_sl_loosen`` -- a name
    # nothing reads -- so the gene was INERT in every goal2027atr job before 2026-10-02.
    return {_SL_LOOSEN_SETTING: {
        "optimize": True, "min": 0, "max": 1, "step": 1, "type": "int"}}


def _resolve_search_sizing_mode(raw, explicit_mode, command: str) -> bool:
    """Parse ``--search-sizing-mode``; sets and returns the module global. Refuses (exit) together with an
    explicit ``--sizing-mode``: one says "pin the mode", the other "search it".

    Always ASSIGNS the global (False included) on purpose: the launcher is reused within one process
    (tests, optimize-batch, in-process drivers), and a value left over from a previous command would
    silently add the gene to, or drop the pin from, an unrelated run. Every command entry resets it."""
    global _SEARCH_SIZING_MODE
    if raw and explicit_mode:
        sys.exit(f"{command}: --search-sizing-mode and --sizing-mode {explicit_mode} are mutually exclusive "
                 f"(search the mode, or pin it; not both)")
    _SEARCH_SIZING_MODE = bool(raw)
    return _SEARCH_SIZING_MODE


def _resolve_search_market_profile(raw, command: str) -> bool:
    """Parse ``--search-market-profile``; sets and returns the module global. MUST run after the profile, manifest
    and mode resolvers. Refuses (exit) unless BOTH profiles are selected with BOTH manifests pinned and the
    ``searched`` arm: the gene chooses between the profiles, so a missing profile (or an unpinned manifest) would be a
    choice value that could never be evaluated honestly.

    Always ASSIGNS the global (False included): the launcher is reused within one process, and a value left over
    from a previous command would silently change an unrelated run's gene space."""
    global _SEARCH_MARKET_PROFILE
    _SEARCH_MARKET_PROFILE = False
    if not raw:
        return False
    need = _MARKET_PROFILE_GENE_PROFILES
    if tuple(sorted(_MARKET_CONDITION_PROFILES)) != tuple(sorted(need)):
        sys.exit(f"{command}: --search-market-profile needs --market-condition-profile {','.join(need)} "
                 f"(both profiles); got {list(_MARKET_CONDITION_PROFILES)!r}")
    unpinned = [p for p in need if not _MARKET_CONDITION_MANIFESTS.get(p)]
    if unpinned:
        sys.exit(f"{command}: --search-market-profile needs a --market-condition-manifest for BOTH profiles; "
                 f"no manifest pinned for {unpinned!r}")
    if _MARKET_CONDITION_MODE != _MARKET_CONDITION_MODE_SEARCHED:
        sys.exit(f"{command}: --search-market-profile searches the market genes; --market-condition-mode "
                 f"{_MARKET_CONDITION_MODE!r} is the no-impact control and cannot carry it")
    _SEARCH_MARKET_PROFILE = True
    return True


def _refuse_market_profile_gene_unsupported(command: str, kind: str, bypass: bool) -> None:
    """The gene is for the classic equity S1-S7 experts only (the strategies that carry the market master gene);
    a bypass expert (FactorRanker) and the option strategies would search it dead -- refused, not inert."""
    if not _SEARCH_MARKET_PROFILE:
        return
    if bypass:
        sys.exit(f"{command}: --search-market-profile: {kind!r} is a bypass expert that carries no market "
                 f"genes; the gene would be searched but dead")
    if kind not in _EQUITY_MARKET_CONDITION_STRATEGIES:
        sys.exit(f"{command}: --search-market-profile: {kind!r} is not an equity S1-S7 strategy "
                 f"({sorted(_EQUITY_MARKET_CONDITION_STRATEGIES)}); the gene is for those only")


def _resolve_search_ds_factor_weights(raw, command: str, expert: "str | None" = None) -> bool:
    """Parse ``--search-ds-factor-weights``; sets and returns the module global. Refuses (exit) for any expert
    but DeterministicScorer: the genes would be searched but never read.

    Always ASSIGNS the global (False included): the launcher is reused within one process, and a value left over
    from a previous command would silently change an unrelated run's gene space."""
    global _SEARCH_DS_FACTOR_WEIGHTS
    _SEARCH_DS_FACTOR_WEIGHTS = False
    if not raw:
        return False
    if expert is not None and expert != _DS_FACTOR_EXPERT:
        sys.exit(f"{command}: --search-ds-factor-weights is for {_DS_FACTOR_EXPERT} jobs only; {expert!r} never "
                 f"reads the tw_*/fw_*/mom_lookback_days settings, so the genes would be searched but dead")
    _SEARCH_DS_FACTOR_WEIGHTS = True
    return True


def _resolve_pin_ds_score_weights(raw, command: str, expert: "str | None" = None) -> bool:
    """Parse ``--pin-ds-score-weights``; sets and returns the module global. Call it AFTER
    ``_resolve_search_ds_factor_weights``: the two are mutually exclusive (one pins what the other searches) and that
    is refused here. Refuses (exit) for any expert but DeterministicScorer: the settings would be written but never
    read. Always ASSIGNS the global (False included), like the other opt-in gene resolvers."""
    global _PIN_DS_SCORE_WEIGHTS
    _PIN_DS_SCORE_WEIGHTS = False
    if not raw:
        return False
    if _SEARCH_DS_FACTOR_WEIGHTS:
        sys.exit(f"{command}: --pin-ds-score-weights and --search-ds-factor-weights are mutually exclusive (one "
                 f"pins the DS score weights, the other searches them)")
    if expert is not None and expert != _DS_FACTOR_EXPERT:
        sys.exit(f"{command}: --pin-ds-score-weights is for {_DS_FACTOR_EXPERT} jobs only; {expert!r} never reads "
                 f"the w_*/tw_*/fw_*/aw_*/mw_* settings, so the pin would be written but dead")
    _PIN_DS_SCORE_WEIGHTS = True
    return True


def _apply_ds_score_pin(spec: dict, expert: str, command: str) -> dict:
    """The expert spec for this job under ``--pin-ds-score-weights``: ``_DS_PINNED_SCORE_WEIGHTS`` added to the spec's
    ``fixed_settings`` (the path every fixed setting takes: ``_expert_run_settings`` -> the run block's expert
    settings -> every trial, the TOP-N / walk-forward re-runs and ``expertFixedSettings`` -> the export), and every
    pinned key removed from ``expert_params`` (no gene; the remaining genes keep their order). Flag off returns
    ``spec`` itself. A spec that already fixes a pinned key to another value is refused, never overridden."""
    if not _PIN_DS_SCORE_WEIGHTS:
        return spec
    if expert != _DS_FACTOR_EXPERT:
        sys.exit(f"{command}: --pin-ds-score-weights is for {_DS_FACTOR_EXPERT} jobs only, not {expert!r}")
    import copy
    out = copy.deepcopy(spec)
    fixed = out.setdefault("fixed_settings", {})
    clash = {k: fixed[k] for k, v in _DS_PINNED_SCORE_WEIGHTS.items() if k in fixed and fixed[k] != v}
    if clash:
        sys.exit(f"{command}: --pin-ds-score-weights: the {expert} spec already fixes {clash}, which disagrees with "
                 f"the pin; refusing to choose one silently")
    fixed.update(_DS_PINNED_SCORE_WEIGHTS)
    out["expert_params"] = {k: v for k, v in out["expert_params"].items() if k not in _DS_PINNED_SCORE_WEIGHTS}
    return out


def _check_ds_score_pin_applied(command: str, expert: str, expert_params: dict, run_settings: dict) -> None:
    """Refuse (exit) a ``--pin-ds-score-weights`` job whose built gene space still carries a pinned key or whose run
    settings do not state every pinned value: the pin must demonstrably reach the expert, never be skipped. No-op
    when the flag is off or for another expert."""
    if not _PIN_DS_SCORE_WEIGHTS or expert != _DS_FACTOR_EXPERT:
        return
    genes = sorted(k for k in expert_params if k in _DS_PINNED_SCORE_WEIGHTS)
    if genes:
        sys.exit(f"{command}: --pin-ds-score-weights: the pinned settings {genes} are still GA genes in this job")
    wrong = {k: run_settings.get(k, "<missing>") for k, v in _DS_PINNED_SCORE_WEIGHTS.items()
             if k not in run_settings or run_settings[k] != v}
    if wrong:
        sys.exit(f"{command}: --pin-ds-score-weights: the run settings do not carry the pin: {wrong}")


def _resolve_search_exploration_ranges(raw, command: str, expert: "str | None" = None) -> bool:
    """Parse ``--search-exploration-ranges``; sets and returns the module global. Refuses (exit) for an expert with
    no audited dimension. Always ASSIGNS the global (False included), like the other opt-in gene resolvers."""
    global _SEARCH_EXPLORATION_RANGES
    _SEARCH_EXPLORATION_RANGES = False
    if not raw:
        return False
    if expert is not None and expert not in _EXPLORATION_RANGE_PAIRS:
        sys.exit(f"{command}: --search-exploration-ranges: {expert!r} has no exploration dimension to widen "
                 f"(defined for {sorted(_EXPLORATION_RANGE_PAIRS)}); the flag would change nothing")
    _SEARCH_EXPLORATION_RANGES = True
    return True


def _apply_ml_model_keys(spec: dict, raw, expert: str, command: str) -> dict:
    """``--ml-model-keys a,b``: replace MLForecast's ``model_key`` gene choices with these store aliases/keys for this
    job only (e.g. a single-store GA, or a control store: naive / placebo). Flag-off returns ``spec`` untouched. Any
    other expert is refused (the flag would change nothing). The aliases are NOT checked against the cache here: an
    unknown one fails the first trial loudly (MLForecast.resolve_model_key)."""
    if not raw:
        return spec
    if expert != "MLForecast":
        sys.exit(f"{command}: --ml-model-keys only applies to MLForecast, not {expert!r}")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys or len(set(keys)) != len(keys):
        sys.exit(f"{command}: --ml-model-keys needs distinct, non-empty store aliases, got {raw!r}")
    import copy
    out = copy.deepcopy(spec)
    out["expert_params"]["model_key"] = {"optimize": True, "type": "choice", "choices": keys}
    print(f"{command}: --ml-model-keys: MLForecast model_key gene choices = {keys}")
    # Single-horizon stores (the custom models predict one horizon each) trade THEIR horizon: the horizon gene is
    # pinned to 0 ("the store's horizon"). A mix of single- and multi-horizon stores has no common horizon gene.
    from ba2_common.core.ml_forecast import store as _store
    from ba2_experts.MLForecast import resolve_model_key as _resolve
    try:
        single = [len(_store.read_meta(_resolve(k))["horizons"]) == 1 for k in keys]
    except (ValueError, _store.ForecastStoreError) as e:
        sys.exit(f"{command}: --ml-model-keys: cannot read a store's meta: {e}")
    if all(single):
        out["expert_params"]["horizon"] = {"optimize": True, "type": "choice", "choices": [0]}
        print(f"{command}: --ml-model-keys: single-horizon stores -> horizon gene pinned to 0 (the store's horizon)")
    elif any(single):
        sys.exit(f"{command}: --ml-model-keys mixes single-horizon and multi-horizon stores; run them as separate GAs")
    return out


def _refuse_exploration_ranges_unsupported(command: str, expert: str, kind: str) -> None:
    """The flag is defined per (expert, strategy); any other pair would be given a name token and a changed identity
    for a gene space that is the same, so it is refused instead of silently inert."""
    if _SEARCH_EXPLORATION_RANGES and kind not in _EXPLORATION_RANGE_PAIRS.get(expert, ()):
        pairs = {e: list(k) for e, k in _EXPLORATION_RANGE_PAIRS.items()}
        sys.exit(f"{command}: --search-exploration-ranges would not change {expert} {kind} (defined for "
                 f"{pairs}); drop the flag for this job")


def _apply_exploration_time_exit_range(strat, kind: str, expert: str):
    """Widen the strategy's ONE ``days_opened`` threshold to the exploration lattice (a no-op for an unlisted pair)."""
    rng = _EXPLORATION_TIME_EXIT_RANGE.get((expert, kind))
    if rng is None or strat is None:
        return strat
    lo, hi, st = rng
    leaves = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("field") == "days_opened" and node.get("optimize"):
                leaves.append(node)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(strat.exit_rules)
    if len(leaves) != 1:
        raise ValueError(f"{expert} {kind}: expected one optimised days_opened threshold, found {len(leaves)}")
    leaf = leaves[0]
    if not (lo <= float(leaf["value"]) <= hi and (float(leaf["value"]) - lo) % st == 0):
        raise ValueError(f"{expert} {kind}: template time exit {leaf['value']} is off the exploration lattice "
                         f"{lo}..{hi} step {st}")
    for key, camel, val in (("value_min", "valueMin", lo), ("value_max", "valueMax", hi),
                            ("value_step", "valueStep", st)):
        leaf[key] = leaf[camel] = val
    return strat


def _ds_factor_gene_space() -> dict:
    """The DeterministicScorer factor genes ``--search-ds-factor-weights`` adds ({} when off; merged LAST, so every
    existing gene keeps its position). ``w_analyst`` is the one EXISTING gene it widens (0.4 -> 0.8): the dict
    update keeps its position. The ``mom_lookback_days`` choice ORDER is a persisted contract (the GA stores the
    index). Zero-sum combinations are canonicalised at decode time (``neutralise_ds_factor_genes``)."""
    if not _SEARCH_DS_FACTOR_WEIGHTS:
        return {}
    w = lambda: {"optimize": True, "min": 0.0, "max": 1.0, "step": 0.1, "type": "float"}   # noqa: E731
    return {
        "w_analyst": {"optimize": True, "min": 0.0, "max": 0.8, "step": 0.1, "type": "float"},
        "tw_mom": w(), "tw_d200": w(), "tw_rsi": w(), "tw_don": w(),
        "fw_quality": w(), "fw_piotroski": w(), "fw_value": w(), "fw_growth": w(),
        "mom_lookback_days": {"optimize": True, "type": "choice", "choices": [63, 126, 252]},
        # analyst_targets recipe (exploration): targets leg only (aw_targets 1, aw_grades 0), 30/60/90-day target
        # window, 3/5 minimum targets. The legs are normalised by DS; both 0 switches the section off at decode.
        "aw_targets": w(), "aw_grades": w(),
        "analyst_target_window_days": {"optimize": True, "min": 30, "max": 90, "step": 30, "type": "int"},
        "analyst_min_targets": {"optimize": True, "min": 3, "max": 5, "step": 2, "type": "int"},
    }


def _sizing_mode_gene_space() -> dict:
    """The ONE ``sizing_mode`` choice gene (``model:sizing_mode`` once collected) ``--search-sizing-mode`` adds
    ({} when off). The choice ORDER is a persisted contract (the GA stores the index)."""
    if not _SEARCH_SIZING_MODE:
        return {}
    return {"sizing_mode": {"optimize": True, "type": "choice", "choices": ["risk_atr", "notional"]}}


def _refuse_sizing_gene_unsupported(command: str, kind: str, bypass: bool) -> None:
    """The gene is for the classic S1-S7 experts only: a bypass expert (FactorRanker) never reads
    ``sizing_mode`` and an option strategy sizes by its own structure rules, so the gene would be searched but
    dead -- refused rather than silently inert (same convention as ``_refuse_sl_loosen_on_bypass``)."""
    if not _SEARCH_SIZING_MODE:
        return
    if bypass:
        sys.exit(f"{command}: --search-sizing-mode: {kind!r} is a bypass expert that never reads "
                 f"sizing_mode; the gene would be searched but dead")
    if kind in _OPTION_STRATEGY_KEYS:
        sys.exit(f"{command}: --search-sizing-mode: {kind!r} is an option strategy; the gene is for the "
                 f"classic equity strategies S1-S7 only")


def _refuse_sl_loosen_on_bypass(command: str, kind: str, bypass: bool) -> None:
    """``allow_ruleset_sl_loosen`` only affects the classic ruleset stop-loss policy
    (``TradeActions.ruleset_stop_policy``); a bypass expert (FactorRanker) has no ruleset SL to
    loosen, so the gene would be searched but dead -- refused rather than silently inert."""
    if _SEARCH_SL_LOOSEN and bypass:
        sys.exit(f"{command}: --search-sl-loosen: {kind!r} is a bypass expert with no classic "
                 f"ruleset stop-loss to loosen; the gene would be searched but dead")


def _equity_strategy_direction(strategy, kind: str) -> str:
    """The ONE direction every position this equity strategy's entry rules open.

    Derived from the built Strategy's OWN entry actions (mirrors ``tools/strategy_research/
    exploration/market_conditions.py:job_direction``) rather than assumed long: S1-S7 are
    long-only TODAY (every entry action is ``buy`` -- shorts, where enabled at all, are mirrored
    onto the buy gates by a run-level engine flag, never a strategy-level sell entry), but a
    strategy that ever grows a sell-side entry must not silently be gated with the wrong-side
    market exit templates."""
    opens = {str(a.get("action_type") or a.get("action") or "")
             for rule in (getattr(strategy, "entry_rules", None) or [])
             for a in (rule.get("actions") or []) if isinstance(a, dict)} & {"buy", "sell"}
    if opens == {"buy", "sell"}:
        raise ValueError(f"{kind}: entry rules both buy and sell; market exits need a single "
                         f"position direction")
    if not opens:
        raise ValueError(f"{kind}: no buy/sell entry action; the position direction is unknown")
    return "long" if opens == {"buy"} else "short"


def _append_equity_market_condition_gates(strategy, kind: str):
    """Append the market-condition ENTRY leaves to EVERY initial-entry AND tree of an equity
    strategy (S1-S7), never to an exit/open-position rule (design section 5.1).

    S1 has THREE entry rules, one per conviction tier (``_build_strategy_S1``), and design D5
    requires them to SHARE one gate set (15 genes total, not 45). Sharing works for free: the SAME
    leaf ids (``_market_condition_gates`` is deterministic in ``kind``) are appended,
    independently copied, to every entry rule's tree here -- ``strategy_param_space`` keys
    condition genes by leaf id ACROSS THE WHOLE STRATEGY (``decode_params``'s ``cond_by_id``) and
    ``_apply_to_tree`` applies one decoded value/mode to every node carrying that id, exactly the
    mechanism the option builders already use for ``shared-gate_confidence``/``shared-rel_volume``
    across members. Every other S1-S7 builder has exactly one entry rule with a condition tree, so
    this collapses to the ordinary single-tree case there.

    Skipped entirely under the ``all-off`` control mode: the built tree must stay byte-identical
    to profile ``none`` (design section 6).
    """
    if _MARKET_CONDITION_MODE != _MARKET_CONDITION_MODE_SEARCHED:
        return strategy
    gates = _market_condition_gates(kind.lower())
    if not gates:
        return strategy
    import copy

    from ba2_common.core.rule_models import normalize_trade_rules

    rules = list(getattr(strategy, "entry_rules", None) or [])
    trees = [r for r in rules if isinstance(r, dict) and isinstance(r.get("conditions"), dict)
             and r["conditions"].get("conditions")]
    if not trees:
        raise ValueError(f"{kind}: no entry rule with a condition tree to carry the "
                         f"market-condition gates")
    for rule in trees:
        tree = rule["conditions"]
        tree["conditions"] = list(tree["conditions"]) + [copy.deepcopy(g) for g in gates]
        # OPT-IN MARKER for the master gene (``market:enabled``, atr_grid_2027 addendum) --
        # RULE-level, not leaf-level: ``ConditionLeaf.to_canonical_dict`` is a fixed whitelist
        # and does not re-emit unrecognised extras, so a marker stamped on a LEAF is silently
        # dropped by the very ``normalize_trade_rules`` call below. ``TradeRule.to_canonical_
        # dict`` DOES preserve unrecognised extras (``extra='allow'`` + ``__pydantic_extra__``
        # merged back in), so the rule itself is the only place this survives a normalize pass
        # -- and, by the same mechanism, every later JSON round trip (the Strategy row, a
        # re-run, an export). This is what scopes ``market:enabled`` to exactly the equity
        # S1-S7 goal2027atr jobs this function builds for: option strategies get their market
        # leaves from ``_market_condition_gates``/``_append_market_condition_gates`` too, but
        # never through THIS function, so they never carry the marker and never collect the
        # master gene (``strategy_param_space._strategy_opts_into_market_master_gene``).
        rule["market_master_gene"] = True
        if _SEARCH_MARKET_PROFILE:
            rule["market_profile_gene"] = True   # goal2027 2.2: market:profile replaces market:enabled
    strategy.entry_rules = normalize_trade_rules(rules)
    return strategy


def _append_equity_benchmark_regime_gates(strategy, kind: str):
    """Append the SPY regime ENTRY leaves (``<kind>-spy-trend``, ``<kind>-spy-vol``) LAST to every
    initial-entry AND tree of an equity strategy (S1-S7), never to an exit rule (goal2027 design 2.3).

    The same leaves the option builders append (``benchmark_regime_leaves``), with the same sharing
    as ``_append_equity_market_condition_gates``: S1's three conviction tiers get the SAME ids, so one
    pair of mode genes drives all three. Appended after the market-condition leaves, so every existing
    leaf keeps its index. Independent of the market profile: the SPY fields are a separate registry
    (``BENCHMARK_FIELDS``), so ``market:profile`` / ``market:enabled`` never switch them; each has its
    own ``off`` mode. A no-op with ``--benchmark-regime-gates`` off: every existing command is byte
    for byte unchanged."""
    gates = _benchmark_regime_gates(kind.lower())
    if not gates:
        return strategy
    import copy

    from ba2_common.core.rule_models import normalize_trade_rules

    rules = list(getattr(strategy, "entry_rules", None) or [])
    trees = [r for r in rules if isinstance(r, dict) and isinstance(r.get("conditions"), dict)
             and r["conditions"].get("conditions")]
    if not trees:
        raise ValueError(f"{kind}: no entry rule with a condition tree to carry the SPY regime gates")
    for rule in trees:
        tree = rule["conditions"]
        tree["conditions"] = list(tree["conditions"]) + [copy.deepcopy(g) for g in gates]
    strategy.entry_rules = normalize_trade_rules(rules)
    return strategy


def _append_equity_pullback_gates(strategy, kind: str):
    """Append the pullback ENTRY leaves (``<kind>-pb-rsi`` with its period gene, ``<kind>-pb-below-high``,
    ``<kind>-pb-vs-sma200``) LAST to every initial-entry AND tree of an equity strategy (S1-S7),
    never to an exit rule (goal2027 design 2026-11-10 part 3).

    Same shape and sharing as ``_append_equity_market_condition_gates``: S1's three conviction tiers
    get the SAME leaf ids, so one set of genes drives all three. Appended after the market and SPY
    leaves, so every existing leaf keeps its index. Each leaf has its own ``off`` mode: the search
    space contains today's behaviour. A no-op with ``--pullback-gates`` off."""
    gates = _pullback_gates(kind.lower())
    if not gates:
        return strategy
    import copy

    from ba2_common.core.rule_models import normalize_trade_rules

    rules = list(getattr(strategy, "entry_rules", None) or [])
    trees = [r for r in rules if isinstance(r, dict) and isinstance(r.get("conditions"), dict)
             and r["conditions"].get("conditions")]
    if not trees:
        raise ValueError(f"{kind}: no entry rule with a condition tree to carry the pullback gates")
    for rule in trees:
        tree = rule["conditions"]
        tree["conditions"] = list(tree["conditions"]) + [copy.deepcopy(g) for g in gates]
    strategy.entry_rules = normalize_trade_rules(rules)
    return strategy


def _equity_market_exit_terminal_catch_all(rule) -> bool:
    """True for a TERMINAL CATCH-ALL exit rule: it matches every held position and stops
    processing (ported from ``tools/strategy_research/exploration/market_conditions.py:
    terminal_catch_all`` -- same algorithm, kept local so the launcher does not import from
    ``tools/``). S2/S3/S5/S7/S1/S4's always-on floor stop (bare ``has_position``, first-match) is
    exactly this shape."""
    if rule.get("continue_processing") or rule.get("continueProcessing"):
        return False

    def matches_all(node):
        if not node:
            return True
        if "conditions" in node:
            group = node.get("operator") or node.get("type") or "AND"
            return group in ("AND", "OR") and all(matches_all(c) for c in node["conditions"])
        return (node.get("field") == "has_position"
                and (node.get("op") or node.get("comparison")) == "is_true")

    return matches_all(rule.get("conditions"))


def _equity_market_exit_adjusts_stop_loss(rule) -> bool:
    return any((a.get("action_type") or a.get("action")) == "adjust_stop_loss"
              for a in (rule.get("actions") or []) if isinstance(a, dict))


def _insert_equity_market_exit_rules(exit_rules, new_rules) -> tuple:
    """Insert ``new_rules`` into an equity strategy's exit list AFTER the existing exits but
    BEFORE the first TERMINAL CATCH-ALL rule (mirrors ``exploration/market_conditions.py:
    attach_exits``): a catch-all placed first (S1-S3/S5/S7's floor stop) would otherwise shadow
    every rule appended strictly at the end, under the engine's first-match semantics. The market
    rules keep ``continue_processing`` on their adjust actions, so the catch-all still runs right
    after them -- except the STOP rule is DROPPED when the catch-all itself adjusts the stop-loss
    (S6 has no catch-all at all, so nothing is omitted there): the engine keeps only the LAST
    stop-loss action of a pass, and the always-matching catch-all would win that race every time,
    making a market stop ahead of it a searched-but-dead gene. Returns ``(rules, omitted)``.
    """
    rules = list(exit_rules or [])
    at = next((i for i, r in enumerate(rules) if _equity_market_exit_terminal_catch_all(r)),
             len(rules))
    omitted: dict = {}
    kept = list(new_rules)
    if at < len(rules) and _equity_market_exit_adjusts_stop_loss(rules[at]):
        why = (f"catch-all exit rule {rules[at].get('id')!r} adjusts the "
               f"stop-loss after it on every bar, and a pass keeps only its "
               f"last stop-loss action")
        stop_ids = [r["id"] for r in kept if "-mkt-stop" in r["id"]]
        if stop_ids:
            omitted["stop"] = why
            kept = [r for r in kept if r["id"] not in stop_ids]
        spy_ids = [r["id"] for r in kept if r["id"].endswith("-spy-stop")]
        if spy_ids:
            omitted["spy"] = why
            kept = [r for r in kept if r["id"] not in spy_ids]
    if kept:
        rules[at:at] = kept
    return rules, omitted


def _append_equity_market_exit_rules(strategy, kind: str):
    """Append the ``--market-exit`` rules (``[]`` when unselected) to an equity strategy's exit
    list, off by default behind their own rule-level toggle genes (design section 5.2).

    Skipped under the ``all-off`` control mode -- ``_resolve_market_exit_kinds`` already refuses
    that combination at parse time (``--market-exit`` requires the ``searched`` arm), so
    ``_MARKET_EXIT_KINDS_SELECTED`` is guaranteed empty whenever the mode is ``all-off``; the
    guard here is defensive, not load-bearing.
    """
    selected_kinds = _effective_market_exit_kinds(kind)
    if not selected_kinds:
        return strategy
    from ba2_common.core.market_condition_rules import assert_market_rule_actions
    from ba2_common.core.market_condition_templates import (
        INDEPENDENT_EXIT_KINDS, MARKET_EXIT_KINDS, SPY_UP_ENTRY_TAG, independent_exit_rules,
        market_exit_rules)
    from ba2_common.core.rule_models import normalize_trade_rules

    profile_kinds = tuple(k for k in selected_kinds if k in MARKET_EXIT_KINDS)
    independent_kinds = tuple(k for k in selected_kinds if k in INDEPENDENT_EXIT_KINDS)
    if profile_kinds and _MARKET_CONDITION_MODE != _MARKET_CONDITION_MODE_SEARCHED:
        raise ValueError(f"{kind}: market exit rules requested with a non-searched "
                         f"market-condition mode {_MARKET_CONDITION_MODE!r}")

    direction = _equity_strategy_direction(strategy, kind)
    prefix = kind.lower()
    rules = []
    if profile_kinds:
        profiles = _market_condition_setting_profiles()
        rules = market_exit_rules(prefix, profiles, direction, profile_kinds)
        if not rules:
            raise ValueError(f"{kind}: --market-exit {','.join(profile_kinds)} "
                             f"produced no rule for the selected profile(s) {','.join(profiles)}")
        # OPT-IN MARKER for the master gene -- see the matching comment in
        # _append_equity_market_condition_gates. Rule-level (these rules have no mode-gened leaves
        # to stamp anyway -- market_exit_rules' leaves are fixed/resolved, design section 5.2).
        for rule in rules:
            rule["market_master_gene"] = True
            if _SEARCH_MARKET_PROFILE:
                rule["market_profile_gene"] = True   # goal2027 2.2
    if independent_kinds:
        # rsi / spy read registries independent of the market-condition profile: NO master/profile marker.
        # With --regime-split-entry the spy stop is scoped to positions the SPY-UP section opened (entry_tag,
        # stamped by _append_equity_regime_split): the DOWN section opens while SPY is below its 200-day, so an
        # unscoped stop would pull every DOWN entry's stop to ~breakeven at once.
        rules = rules + independent_exit_rules(
            prefix, direction, independent_kinds,
            spy_up_tag=SPY_UP_ENTRY_TAG if _effective_regime_split(kind) else None)
    merged, omitted = _insert_equity_market_exit_rules(strategy.exit_rules, rules)
    if "spy" in omitted and not [r for r in rules if not r["id"].endswith("-spy-stop")]:
        raise ValueError(f"{kind}: --market-exit spy adds no rule: {omitted['spy']}")
    strategy.exit_rules = normalize_trade_rules(merged)
    assert_market_rule_actions(strategy.exit_rules, f"{kind} exit rules")
    if omitted:
        print(f"{kind}: market-exit omitted {sorted(omitted)}: {omitted}")
    return strategy


def _option_signal_gate(m: str, member: str) -> dict:
    """The entry rule's DIRECTION leaf for one structure (id ``<m>-signal``, unchanged).

    DIRECTIONAL members get a NUMERIC leaf on ``rec_direction`` -- the expert's grade centred
    on HOLD (SELL -2, UNDERWEIGHT -1, HOLD 0, OVERWEIGHT +1, BUY +2) -- with the threshold
    PINNED at 0 and a MODE gene over ``off``/``below``/``above``. Against a 0 threshold those
    three are exactly "no direction filter", "enter on the SELL signal" and "enter on the BUY
    signal", so the GA now chooses the DIRECTION and not merely whether to require one. The
    authored mode is the member's historical direction (``_ENTRY_GATE_MODE``), so the default
    genome is the flag leaf this replaced.

    ZERO NET GENES, which is the reason this is a mode leaf and not a second rule: the model
    forbids ``mode_optimize`` beside ``toggle_optimize`` (``off`` already removes the leaf),
    so the single ``cond:<id>:mode`` gene stands exactly where ``cond:<id>:enabled`` stood.
    ``optimize`` is False on purpose -- the threshold is the fixed point of a signed scale,
    not a quantity to search, and searching it would add the gene back. The degenerate
    ``value_min``/``value_max``/``value_step`` are NOT a search range: a mode leaf is
    classified NUMERIC (``rule_models.leaf_mode_kind``) precisely by carrying a threshold
    range, and a leaf classified CATEGORICAL may not offer ``below``/``above`` at all.

    NON-DIRECTIONAL members (``_NEUTRAL_ENTRY_MEMBERS``: the straddle, the strangle and the
    iron condor) KEEP the ``current_rating_neutral`` FLAG leaf with its ON/OFF toggle. Two
    reasons, both hard. (1) ``off``/``below``/``above`` cannot express ``== HOLD``: that is an
    equality on the interior of the scale, not an ordering, and ``below`` OR ``above`` is its
    complement rather than the thing itself. (2) They do not want a direction anyway -- they
    are bets on the SIZE of the move, so "the expert has no view" is the gate, and flipping it
    to a direction would be the category error the neutral override exists to undo.
    """
    if member in _NEUTRAL_ENTRY_MEMBERS:
        return {"id": f"{m}-signal", "field": _OPTION_ENTRY_GATE[member],
                "field_type": "flag", "toggle_optimize": True}
    from ba2_common.core.rule_models import NUMERIC_MODE_CHOICES

    mode = _ENTRY_GATE_MODE[_OPTION_ENTRY_GATE[member]]
    return {"id": f"{m}-signal", "field": "rec_direction", "field_type": "numeric",
            "op": _ENTRY_GATE_OP[mode], "value": 0.0, "optimize": False,
            "value_min": 0.0, "value_max": 0.0, "value_step": 1.0,
            "mode_optimize": True, "mode_choices": list(NUMERIC_MODE_CHOICES)}


def _option_entry_rule(member: str, *, toggleable: bool = False,
                       gates_off: "bool | None" = None) -> dict:
    """The entry TradeRule dict for one pure-option strategy key: directional signal gate
    (a ``rec_direction`` MODE gene authored to the member's historical direction -- bullish
    for every original key, bearish for O_LP; see _option_signal_gate) + flat +
    optimizable confidence gate + the iv_rank / relative-volume / iv-vs-realised-vol gates +
    ONE expected-profit gate, action = the member's option action config. Rule/condition ids
    are prefixed with the member key so a GROUP of these rules yields uniquely-keyed genes per
    member — EXCEPT the two expert-independent gates, and that exception is the point:
    ``shared-gate_confidence`` and ``shared-rel_volume`` carry the SAME id in every member, so
    a family searches ONE threshold for each instead of one per structure (OS1: 20 genes
    collapse to 4). They are shared because their semantics do not vary by structure — expert
    conviction in the symbol, and real participation behind the signal, read the same whichever
    way the premium flows. The same id is used in a SINGLE-structure job so a stage-1 winner's
    gene keys are still known in the stage-2 group space (``encode_params`` drops unknown keys
    silently). ``toggleable`` adds the rule-level enabled gene (group members only — a
    single-strategy job keeps its one entry always-on).

    Every gate except ``-flat`` is independently switchable off by the GA -- via
    ``toggle_optimize=True``, or (the ``-signal`` leaf) via its mode gene's ``off`` choice:
    ``-flat`` (``has_no_position``) is a correctness guard, not a strategy opinion, so the GA
    may not switch it off. Op is fixed per gate — the GA's gene space only ever searches a condition's
    threshold value and its enabled flag, never its operator (see
    docs/plans/2026-07-21-options-price-target-conditions.md's "Design reference"). That is why
    ``_iv_rank_gate`` and ``_iv_rv_gate`` are built PER MEMBER: their direction flips between
    the debit and credit halves, and one shared leaf could only ever express one of the two.

    SIGNAL STRENGTH is gated by ``_expected_profit_gate`` alone. It replaced four
    ``price_vs_target_*`` gates on 2026-08-27; see the tombstone comment above
    ``_iv_rank_gate`` for why those could never work under a non-FMPRating expert.

    ``gates_off`` (default: the module-level ``_OPTION_GATES_OFF``, set by --gates-off) REMOVES
    every optional gate for the smoke stage — see the block at the end of this function.
    """
    m = member.lower()
    rule = {
        "id": f"{m}-entry",
        "name": f"{member}-entry",
        "conditions": {"id": f"{m}-root", "type": "AND", "conditions": [
            _option_signal_gate(m, member),
            {"id": f"{m}-flat", "field": "has_no_position", "field_type": "flag"},
            # HIGH-conviction gate, for DIRECTIONAL members only. The non-directional members
            # get the `<=` mirror instead (below), a SWAP rather than an addition: it keeps
            # their genome at the same width -- the 31-gene grid-1 budget pinned by
            # test_option_grid_foundations::test_grid1_genomes_did_not_move -- and it drops a
            # gate that is close to arithmetically dead for them. A neutral-gated member only
            # fires when the action is HOLD, and on a scorer whose confidence is
            # 100*|composite| a HOLD by definition sits below the buy/sell threshold, so
            # `confidence > 40..75` and `current_rating_neutral` are nearly unsatisfiable
            # together. Asking a structure that wants NO view to also want STRONG conviction
            # is a contradiction, not a search dimension.
            *([] if member in _NEUTRAL_ENTRY_MEMBERS else [
                {"id": "shared-gate_confidence", "field": "confidence", "op": ">", "value": 50,
                 "optimize": True, "value_min": 40, "value_max": 75, "value_step": 5,
                 "toggle_optimize": True}]),
            _iv_rank_gate(m, member),
            _relative_volume_gate(),
            _iv_rv_gate(m, member),
            _expected_profit_gate(m),
            # EVENT-TIMED members only (O_ERN): the days-before-earnings window. Appended
            # rather than folded into an existing leaf so it keeps its own threshold gene,
            # and NOT toggle_optimize -- see _days_to_earnings_gate.
            *([_days_to_earnings_gate(m)] if member in _EVENT_ENTRY_MEMBERS else []),
            # NON-DIRECTIONAL members only (O_STRD/O_STRG/O_IC): the low-conviction gate, the
            # `<=` mirror of shared-gate_confidence that a no-movement thesis needs and the
            # fixed-operator shared leaf cannot express. Appended like the earnings gate, and
            # its own id keeps its threshold gene separate from the shared high-conviction
            # one -- a member can now search BOTH bounds and the GA may enable either, both
            # or neither. See _low_confidence_gate.
            *([_low_confidence_gate(m)] if member in _NEUTRAL_ENTRY_MEMBERS else []),
            # MARKET-CONDITION gates (--market-condition-profile; [] by default). LAST in the
            # AND list on purpose: appending keeps every existing leaf at its current index, so
            # profile `none` emits a byte-identical rule and an older gene key still names the
            # same gate. Design section 6: the initial-entry tree only -- never an exit rule.
            *_market_condition_gates(m),
            # SPY REGIME gates (--benchmark-regime-gates; [] by default), after the market
            # gates: appending keeps every existing leaf at its current index.
            *_benchmark_regime_gates(m),
        ]},
        "actions": [_option_entry_action_for(member)],
        "continue_processing": False,
    }
    # An explicit argument wins; None (the normal case) defers to the CLI-set module global.
    if _OPTION_GATES_OFF if gates_off is None else gates_off:
        # SMOKE MODE. Every OPTIONAL gate comes OUT of the tree so the run exercises the
        # pipeline rather than the strategy. ``toggle_optimize`` is precisely the marker for
        # "the GA may switch this off", which makes it the right discriminator: a leaf carrying
        # it is a strategy opinion, a leaf without it is a correctness guard (``has_no_position``)
        # that must stay on — with it off, a smoke run would stack duplicate positions and mask
        # the plumbing it is testing.
        #
        # REMOVED, not flagged ``enabled: False``, because a flag would be inert TWICE OVER:
        # ``ConditionLeaf.to_canonical_dict`` rebuilds a leaf from DECLARED fields only, so
        # ``normalize_trade_rules`` (which both option builders call) deletes an ``enabled``
        # key; and nothing reads one anyway — ``triggers_from_condition_tree`` seeds a trigger
        # for every leaf it walks, and the GA's own ON/OFF toggle works by DELETING the child
        # node (``strategy_param_space._apply_to_tree``). Removal also takes the gate's
        # ``cond:<id>:enabled`` gene with it, so the GA cannot switch a gate back on for half
        # the population — which no static flag could have prevented.
        #
        # ``mode_optimize`` is the SECOND marker of a strategy opinion: a market-condition leaf
        # carries no ``toggle_optimize`` (its own ``off`` mode already removes it), so the
        # toggle test alone would leave every market gate standing in a smoke run and the
        # "pipeline, not strategy" guarantee would quietly stop holding the moment a profile is
        # on. Both markers mean the same thing here -- the GA may switch this off -- so both
        # come out.
        rule["conditions"]["conditions"] = [
            leaf for leaf in rule["conditions"]["conditions"]
            if not (leaf.get("toggle_optimize") or leaf.get("mode_optimize"))]
    if toggleable:
        rule["toggle_optimize"] = True
    return rule


def _build_strategy_option_group(kind: str):
    """A GROUPED pure-option Strategy (OS1/OS2/...): one toggleable entry TradeRule per member
    structure, all sharing the option exit rules. First-match semantics pick the first ENABLED
    member whose gate matches, and the GA's per-rule enabled genes search which structure(s)
    to run — so one job explores the whole family and the persisted top-5 can differ in
    STRUCTURE, not just parameters. ``entry_action`` (the engine's option-entry-path flag) is
    set from the first member: every member is an option action, so the flag is identical
    whichever member fires."""
    from app.models.strategy import Strategy
    from ba2_common.core.rule_models import normalize_trade_rules, trade_rules_from_legacy

    members = _OPTION_GROUPS[kind]
    entry_rules = normalize_trade_rules(
        [_option_entry_rule(m, toggleable=True) for m in members])
    exit_rules = trade_rules_from_legacy(exit_conditions=_option_exit_rules(kind))["exit_rules"]
    s = Strategy(name=kind, entry_rules=entry_rules, exit_rules=exit_rules)
    s.entry_action = _option_entry_action_for(members[0])  # type: ignore[attr-defined]
    return s


# --- STAGE-2 STYLE GROUPS ---------------------------------------------------------------------
# docs/plans/2026-09-25-option-stage2-build.md, Tasks 3-7. ONE expert per trading style, built
# from a JSON style spec (``--style-config F --style NAME``) rather than from a hard-coded
# group: each member keeps its OWN single-job builder's entry rule, exit bands and genes, its
# entry becomes toggleable, and its exits are scoped to it by an ``entry_tag`` leaf. This
# section holds the spec side (the member -> tag table, what may be a member, the
# loader/validator) and the builder (``_build_strategy_style``: member-namespaced ids, tagged
# entries, tag-scoped exits, per-member id maps). Every check is a ``ValueError`` naming the
# style, the member and the reason; the CLI turns it into ``sys.exit`` (Task 7).

# ``_STYLE_KEY`` ("O_STYLE") is defined beside ``_PURE_OPTION_STRATEGIES``, which contains it.
#: Strategy keys whose builder needs a run input (a style spec) -- excluded from every test that
#: builds "every registered key" with no spec (Task 7 lists them).
_SPEC_DRIVEN_STRATEGIES = {_STYLE_KEY}
_GRID1_FAMILY_KEYS = {"OS1", "OS2", "OS3", "OS4"}

#: member -> entry_tag. APPEND-ONLY PERSISTED CONTRACT: the tag is written on live and backtest
#: order rows and read back by every deployed style ruleset. Never renumber, never reuse a value.
#: O_CC / O_PP joined on 2026-09-25 (plan revision E1: an equity entry is routed through the RM
#: per entry, so a stock-plus-option member can share an expert with option members).
_STYLE_MEMBER_TAGS = {
    "O_LC": 1, "O_LP": 2, "O_VERT": 3, "O_BULLCS": 4, "O_BF": 5, "O_BEARCS": 6, "O_BULLPS": 7,
    "O_IC": 8, "O_JL": 9, "O_RS": 10, "O_CSP": 11, "O_STRD": 12, "O_STRG": 13, "O_WHEEL": 14,
    "O_LEAP": 15, "O_PMCC": 16, "O_CONVEX": 17, "O_ERN": 18, "O_CBS": 19, "O_PBS": 20,
    "O_CC": 21, "O_PP": 22,
}
#: Tag VALUES of members retired from styles. A retired member stays in ``_STYLE_MEMBER_TAGS``
#: (order rows written with its tag still exist, and a deployed ruleset may still read it) and
#: its value is never reused; it is simply no longer admissible. Empty today.
_STYLE_RETIRED_TAGS: set = set()
#: Members whose short leg is assigned PER LEG (not unit-settled as a defined-risk combo --
#: BacktestAccount.defined_risk_combo_strategy returns None for them), so an assignment leaves
#: STOCK behind, on EITHER side: an assigned short PUT delivers LONG stock (O_CSP, O_WHEEL,
#: O_RS, O_PBS, O_JL's put) and an assigned short CALL delivers SHORT stock (O_CBS, O_PMCC,
#: O_JL's call -- the long call beside it is sold to close at expiry, never exercised, so it
#: does not cover the delivery). Since plan revision E2 the run holds that stock only for the
#: members listed in ``hold_assigned_stock_tags`` (the wheel) and liquidates the others' at the
#: next bar's open, so these members may share a style with O_WHEEL; the set stays the
#: statement of which members can put stock on the book at all. READ BY TASK 9's tests
#: (test_option_style_premium_wheel.py), which DERIVE it from BacktestAccount's per-leg
#: settlement path ("SHORT ITM: ALWAYS physical assignment at the strike, covered or naked")
#: and the legs each member's opening actions actually BUILD (a SELL / ``sell_to_open`` leg).
#: O_CBS / O_PBS / O_PMCC joined on 2026-09-26 (Task 9 found them missing): a backspread's single
#: short and the PMCC's short call are settled PER LEG like the jade lizard's -- neither
#: structure is in the unit-settled defined-risk combo sets -- so an ITM short at expiry is
#: assigned (the PMCC's only if its roll rules have not closed the short first).
_STYLE_ASSIGNS_STOCK = {"O_CSP", "O_JL", "O_RS", "O_WHEEL", "O_CBS", "O_PBS", "O_PMCC"}
#: Members whose ENTRY is an equity buy (the S2 baseline in round lots) with an option overlay
#: in their exits. Admissible (revision E1), but the option-entry ``action_overrides`` have
#: nothing to act on for them.
_STYLE_EQUITY_ENTRY = {"O_CC", "O_PP"}
#: ``mandatory_exits`` (owner decision 2026-11-11): a list of the member's OWN exit rule ids (as its single
#: builder authors them, e.g. ``opt_sl``) that are ALWAYS on inside the style: no ``exit:<rule>:enabled`` gene,
#: the rule is present in every decoded genome; its threshold genes stay searched.
#: ``mandatory_entry`` (true): the member's entry rule(s) are always on (no ``entry:<rule>:enabled`` gene); the
#: gates stay searched. ``structure_share``: the member's OWN share band, overriding the style-level one.
#: All three absent = exactly what every existing style builds.
_STYLE_MEMBER_FIELDS = {"key", "action_overrides", "exit_overrides", "note", "neutral_entry_mode",
                        "mandatory_exits", "mandatory_entry", "structure_share"}
#: Values of a member's ``neutral_entry_mode`` (the ``--neutral-entry-mode`` choices).
_STYLE_NEUTRAL_MODES = ("legacy", "hold", "low_confidence", "joint")
_STYLE_FIELDS = {"status", "note", "members", "price_cap_policy", "convex_fitness_waiver", "risk",
                 "structure_share"}
#: A style's own option risk manager (plan 2026-09-25 §3 items 8-9; job A values user 2026-11-03).
#: ``risk_manager_mode`` plus every rail, each either ``fixed`` (an expert setting) or searched
#: (``genes``: a float band). The per-instrument cap may be narrowed here too, replacing the
#: stage-1 ``_OPTION_RM_OVERRIDE`` 5..50 band for this style only. Absent = today's settings.
_STYLE_RISK_FIELDS = {"risk_manager_mode", "fixed", "genes"}
_STYLE_RISK_MODES = {"classic_options"}
#: ``OptionRiskManagement.REQUIRED_RAIL_SETTINGS`` (restated; a test pins the two together).
_STYLE_RISK_REQUIRED = ("max_concurrent_structures", "max_deployment_pct",
                        "max_notional_leverage", "circuit_breaker_pct")
_STYLE_RISK_KEYS = set(_STYLE_RISK_REQUIRED) | {"undefined_risk_max_pct",
                                                "max_virtual_equity_per_instrument_percent"}
_STYLE_RISK_GENE_FIELDS = {"min", "max", "step"}
#: ``draft``: written for the owner's review, not yet approved to run (stage-2 job P).
_STYLE_STATUSES = {"candidate", "draft", "approved"}
_STYLE_PRICE_CAP_POLICIES = {"group_min", "none"}
#: The DTE band, plus the member's searched SIZING band (``option_sizing_min/max/step``): a
#: full-notional member (CSP, wheel, jade lizard, ratio spread) can only use all the cash if its
#: own sizing band reaches the per-instrument cap (the budget is ``min(option_sizing%, cap%)``;
#: the authored band tops out at 50).
#: ``option_dte_half_width`` / ``option_dte_floor`` (fast_premium lane, 2026-12-21): the decode's
#: half-width (replacing its 7-day minimum) and the window's lowest start
#: (``strategy_param_space._apply_option_dte``). Absent = the old decode exactly.
_STYLE_DTE_SHAPE_KEYS = {"option_dte_half_width", "option_dte_floor"}
_STYLE_ACTION_OVERRIDE_KEYS = {"option_dte_min", "option_dte_max", "option_dte_min_range",
                               "option_dte_max_range", "option_dte_step",
                               "option_sizing_min", "option_sizing_max",
                               "option_sizing_step"} | _STYLE_DTE_SHAPE_KEYS
_STYLE_EXIT_OVERRIDE_FIELDS = {"value", "value_min", "value_max", "value_step"}
#: Members whose DTE band carries an invariant of its OWN that a moved band would silently
#: break, and that cannot be re-checked on a merged action (each is asserted only against the
#: authored ``_OPTION_STRATS`` table or pinned in tests). ``action_overrides`` are refused on them.
_STYLE_DTE_INVARIANT_MEMBERS = {
    "O_ERN": "its expiry must land after the earnings print: the decoded dte_min must exceed "
             "the entry gate's days-before-earnings ceiling "
             "(_assert_option_expiry_clears_event_window checks the authored table only)",
    "O_LEAP": "a LEAPS is opened at >= 365 DTE, and its own 90-240 DTE exit would close a "
              "shorter one at once",
    "O_PMCC": "its LEAPS leg is opened at >= 365 DTE against its own DTE exit and roll bands",
    "O_CONVEX": "the convex-harvest windows are sized against its own DTE exit band",
}
#: Condition-leaf ids two members may both carry: the deliberately SHARED gates (plan §0 --
#: ``shared-rel_volume`` / ``shared-gate_confidence`` are one gene in singles and groups alike).
_STYLE_SHARED_LEAF_PREFIX = "shared-"
_STYLE_PLAN = "docs/plans/2026-09-25-option-stage2-build.md"


def _style_admissible_members() -> set:
    """Derived from the builders, never restated: every launchable option key whose builder is
    a single, a non-grid-1 group (O_LEAP/O_CONVEX), the wheel, or a stock-plus-option overlay
    (O_CC/O_PP, revision E1), minus the risk and phase exclusions."""
    overlay_builders = (_build_strategy_covered_call, _build_strategy_protective_put)
    out = set()
    for k, b in _STRATEGY_BUILDERS.items():
        if (b is _build_strategy_option or b is _build_strategy_wheel
                or b in overlay_builders
                or (b is _build_strategy_option_group and k not in _GRID1_FAMILY_KEYS)):
            out.add(k)
    return out - _UNDEFINED_RISK_MEMBERS - set(_PHASE_GATED_OPTION_STRATEGIES)


def _style_tree_leaves(node, out=None) -> list:
    """Every condition LEAF (a dict with ``field``) of a rule's condition tree, in order."""
    out = [] if out is None else out
    if isinstance(node, dict):
        if "field" in node:
            out.append(node)
        for child in node.get("conditions") or []:
            _style_tree_leaves(child, out)
    elif isinstance(node, list):
        for child in node:
            _style_tree_leaves(child, out)
    return out


def _style_is_number(v) -> bool:
    """A real, FINITE number. NaN / Infinity are refused: every NaN comparison is False, so a
    NaN band would pass every ``min <= value <= max`` check it should fail."""
    import math
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


class _StylePairs(list):
    """A JSON object as its raw (key, value) pairs, so duplicate keys survive parsing and can be
    refused with their path (``json.load`` alone keeps the LAST value silently)."""


def _style_json_tree(node, path: str = ""):
    """``_StylePairs`` -> dict, refusing a repeated key by name and path."""
    if isinstance(node, _StylePairs):
        out: dict = {}
        for key, value in node:
            if key in out:
                raise ValueError(f"duplicate key {key!r} at {path or '<top level>'}: JSON keeps "
                                 f"only the last one, so one of them would be silently dropped")
            out[key] = _style_json_tree(value, f"{path}.{key}" if path else key)
        return out
    if isinstance(node, list):
        return [_style_json_tree(v, f"{path}[{i}]") for i, v in enumerate(node)]
    return node


def _style_refuse_json_constant(name: str):
    raise ValueError(f"non-finite JSON constant {name} (a NaN/Infinity band passes every "
                     f"comparison check it should fail)")


def _style_member_group_of(key: str) -> "str | None":
    """The group key an ARM belongs to (O_LEAPC -> O_LEAP), or None."""
    for group, members in _OPTION_GROUPS_ALL.items():
        if group not in _GRID1_FAMILY_KEYS and key in members:
            return group
    return None


def _validate_style_member_key(where: str, key, admissible: set) -> None:
    if not isinstance(key, str) or not key:
        raise ValueError(f"{where}: member 'key' must be a non-empty strategy key, got {key!r}")
    if key in _GRID1_FAMILY_KEYS:
        raise ValueError(
            f"{where}: {key} is a grid-1 FAMILY key, not a structure; list the members "
            f"({', '.join(_OPTION_GROUPS[key])}) as separate style members instead")
    group = _style_member_group_of(key)
    if group is not None and key not in admissible:
        raise ValueError(
            f"{where}: {key} is an arm of the group key {group}, never launchable on its own; "
            f"the member is {group} (both arms, each its own toggleable entry)")
    if key in _UNDEFINED_RISK_MEMBERS:
        raise ValueError(
            f"{where}: {key} has unbounded risk (_UNDEFINED_RISK_MEMBERS: a net-uncovered short "
            f"call) and left the searched set on 2026-08-31; it cannot be a style member")
    if key in _PHASE_GATED_OPTION_STRATEGIES:
        raise ValueError(
            f"{where}: {key} is phase-gated ({_PHASE_GATED_OPTION_STRATEGIES[key]}); it cannot "
            f"be a style member")
    if key == "O_STK":
        raise ValueError(
            f"{where}: O_STK is a plain equity long with no option structure; the stock-plus-"
            f"option members a style may hold are {sorted(_STYLE_EQUITY_ENTRY)}")
    if key in _STYLE_MEMBER_TAGS and _STYLE_MEMBER_TAGS[key] in _STYLE_RETIRED_TAGS:
        raise ValueError(f"{where}: {key} is RETIRED from styles (_STYLE_RETIRED_TAGS); its tag "
                         f"{_STYLE_MEMBER_TAGS[key]} is kept for existing rows, never reused")
    if key not in admissible:
        raise ValueError(
            f"{where}: {key!r} is not a style member (admissible: {sorted(admissible)})")


def _validate_style_action_overrides(where: str, key: str, overrides) -> None:
    if not isinstance(overrides, dict) or not overrides:
        raise ValueError(f"{where}: action_overrides must be a non-empty object, "
                         f"got {overrides!r}")
    if key in _STYLE_EQUITY_ENTRY:
        raise ValueError(
            f"{where}: {key}'s entry is an equity buy, so option action_overrides "
            f"{sorted(overrides)} would act on nothing (its option leg is an exit overlay)")
    if key in _STYLE_DTE_INVARIANT_MEMBERS:
        raise ValueError(
            f"{where}: action_overrides {sorted(overrides)} refused: {key} has a DTE invariant "
            f"of its own that a moved band would silently break -- "
            f"{_STYLE_DTE_INVARIANT_MEMBERS[key]}")
    unknown = sorted(set(overrides) - _STYLE_ACTION_OVERRIDE_KEYS)
    if unknown:
        raise ValueError(f"{where}: action_overrides may only move the DTE and sizing bands "
                         f"({sorted(_STYLE_ACTION_OVERRIDE_KEYS)}); refused {unknown}")
    for k, v in overrides.items():
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"{where}: action_overrides[{k!r}] must be a non-negative "
                             f"integer, got {v!r}")
    for step in ("option_dte_step", "option_sizing_step"):
        if step in overrides and overrides[step] == 0:
            raise ValueError(f"{where}: action_overrides {step} must be > 0")
    if overrides.get("option_dte_half_width") == 0:
        raise ValueError(f"{where}: action_overrides option_dte_half_width must be >= 1 (0 would ask "
                         f"for one exact expiry date, which a weekly chain rarely lists)")
    for lo, hi in (("option_dte_min", "option_dte_max"),
                   ("option_dte_min_range", "option_dte_max_range"),
                   ("option_sizing_min", "option_sizing_max")):
        if lo in overrides and hi in overrides and overrides[lo] > overrides[hi]:
            raise ValueError(f"{where}: action_overrides {lo}={overrides[lo]} > "
                             f"{hi}={overrides[hi]}")


def _validate_style_exit_overrides(where: str, overrides) -> None:
    """Field names and internal consistency only. Whether each id names a real exit condition
    of the member is checked where the member's exits are built (Task 6)."""
    if not isinstance(overrides, dict) or not overrides:
        raise ValueError(f"{where}: exit_overrides must be a non-empty object, got {overrides!r}")
    for cid, band in overrides.items():
        if not isinstance(band, dict) or not band:
            raise ValueError(f"{where}: exit_overrides[{cid!r}] must be a non-empty object of "
                             f"{sorted(_STYLE_EXIT_OVERRIDE_FIELDS)}, got {band!r}")
        unknown = sorted(set(band) - _STYLE_EXIT_OVERRIDE_FIELDS)
        if unknown:
            raise ValueError(f"{where}: exit_overrides[{cid!r}] may only set "
                             f"{sorted(_STYLE_EXIT_OVERRIDE_FIELDS)}; refused {unknown}")
        bad = sorted(f for f, v in band.items() if not _style_is_number(v))
        if bad:
            raise ValueError(f"{where}: exit_overrides[{cid!r}] {bad} must be finite numbers")
        if "value_step" in band and band["value_step"] <= 0:
            raise ValueError(f"{where}: exit_overrides[{cid!r}] value_step must be > 0")
        order = [f for f in ("value_min", "value", "value_max") if f in band]
        for a, b in zip(order, order[1:]):
            if band[a] > band[b]:
                raise ValueError(f"{where}: exit_overrides[{cid!r}] {a}={band[a]} > "
                                 f"{b}={band[b]}")


def _style_tree_nodes(node, out=None) -> list:
    """Every condition NODE (leaf or group, any dict) of a rule's condition tree, in order.
    Group ids matter as much as leaf ids: a group may carry a toggle gene, and O_CC / O_PP
    both author their entry root as ``root``."""
    out = [] if out is None else out
    if isinstance(node, dict):
        out.append(node)
        for child in node.get("conditions") or []:
            _style_tree_nodes(child, out)
    elif isinstance(node, list):
        for child in node:
            _style_tree_nodes(child, out)
    return out


def _style_member_prefixes(key: str) -> tuple:
    """The id prefixes ``key``'s own builder already owns: the member key, plus its arms for
    a group key (O_LEAP emits ``o_leapc-*`` / ``o_leapp-*``), lower-cased."""
    own = [key.lower()]
    if key in _OPTION_GROUPS_ALL and key not in _GRID1_FAMILY_KEYS:
        own += [arm.lower() for arm in _OPTION_GROUPS_ALL[key]]
    return tuple(own)


def _style_member_id(key: str, raw_id: str) -> str:
    """ONE id ``key``'s builder emits -> its id inside a style (user decision 2026-09-26).

    ``shared-*`` stays shared on purpose (plan §0: one gene in singles and groups alike). An id
    the builder already prefixes with one of the member's own prefixes is KEPT, so every option
    single's entry ids -- and so its stage-1 entry gene keys -- are the style's verbatim. Any
    other id is prefixed ``<member>-``: the wheel's reused ``o_csp-entry`` becomes
    ``o_wheel-o_csp-entry``, O_CC's S2 ``buy`` becomes ``o_cc-buy``, and every exit id
    (``opt_tp`` -> ``o_lc-opt_tp``). A pure function of the MEMBER, never of its siblings, so a
    member's style ids (and its seed translation) are the same in every style that holds it.
    Strategy keys carry no ``-``, so the text up to the first ``-`` names exactly one owner and
    two members can only collide if they own the same prefix."""
    if not isinstance(raw_id, str) or not raw_id:
        raise ValueError(f"{key}: a rule/condition id must be a non-empty string, got "
                         f"{raw_id!r}; an unkeyed node cannot be namespaced or mapped")
    if raw_id.startswith(_STYLE_SHARED_LEAF_PREFIX):
        return raw_id
    if any(raw_id.startswith(p + "-") for p in _style_member_prefixes(key)):
        return raw_id
    return f"{key.lower()}-{raw_id}"


def _style_member_ids(key: str) -> set:
    """Every NON-shared id ``key`` occupies inside a style, namespaced by ``_style_member_id``:
    entry and exit rule ids (``entry:`` / ``exit:``, their gene namespaces) and condition node
    ids (``cond:``, one global gene namespace). The per-rule tag leaves the exit scoping adds are
    named after their (already namespaced) rule, so they are covered by the rule ids."""
    built = _STRATEGY_BUILDERS[key](key)
    ids = set()
    for ns, rules in (("entry", built.entry_rules), ("exit", built.exit_rules)):
        for rule in rules or []:
            ids.add(f"{ns}:{_style_member_id(key, rule.get('id'))}")
            for node in _style_tree_nodes(rule.get("conditions")):
                cid = node.get("id")
                if cid and not cid.startswith(_STYLE_SHARED_LEAF_PREFIX):
                    ids.add(f"cond:{_style_member_id(key, cid)}")
    return ids


def _validate_style_price_caps(where: str, style: dict, keys: list) -> None:
    """One screener gate per job (Q3): members whose ``screener_gate_base`` differ need an
    explicit ``price_cap_policy``, and may differ on ``price_max`` only."""
    if "price_cap_policy" in style and style["price_cap_policy"] not in _STYLE_PRICE_CAP_POLICIES:
        raise ValueError(f"{where}: price_cap_policy must be one of "
                         f"{sorted(_STYLE_PRICE_CAP_POLICIES)}, got {style['price_cap_policy']!r}")
    bases = {k: _screener_gate_base_for_strategy(k) for k in keys}
    if all(b == bases[keys[0]] for b in bases.values()):
        return
    missing = object()
    for field in sorted({f for b in bases.values() for f in b} - {"price_max"}):
        vals = {k: b.get(field, missing) for k, b in bases.items()}
        if len({repr(v) for v in vals.values()}) > 1:
            shown = {k: (None if v is missing else v) for k, v in vals.items()}
            raise ValueError(
                f"{where}: members' screener gate bases differ on {field!r} ({shown}); a style "
                f"job has ONE screener gate and price_cap_policy only reconciles price_max")
    if "price_cap_policy" not in style:
        caps = {k: b.get("price_max") for k, b in bases.items()}
        raise ValueError(
            f"{where}: members carry different price caps {caps} and a style job has ONE "
            f"screener gate; set price_cap_policy to 'none' (no price gate, sizing refuses "
            f"unaffordable entries) or 'group_min' (every member capped at the lowest). "
            f"See Q3 in {_STYLE_PLAN}.")


def _style_risk_number(value) -> bool:
    return _style_is_number(value) and value >= 0


def _validate_style_risk(where: str, risk) -> None:
    """A style's ``risk`` block: a known mode, every required rail declared exactly once
    (fixed or searched), known keys only, non-negative finite numbers, decodable bands."""
    where = f"{where} risk"
    if not isinstance(risk, dict):
        raise ValueError(f"{where}: must be an object, got {risk!r}")
    unknown = sorted(set(risk) - _STYLE_RISK_FIELDS)
    if unknown:
        raise ValueError(f"{where}: unknown risk field(s) {unknown} "
                         f"(allowed: {sorted(_STYLE_RISK_FIELDS)})")
    if risk.get("risk_manager_mode") not in _STYLE_RISK_MODES:
        raise ValueError(f"{where}: risk_manager_mode must be one of {sorted(_STYLE_RISK_MODES)}, "
                         f"got {risk.get('risk_manager_mode')!r}")
    fixed, genes = risk.get("fixed", {}), risk.get("genes", {})
    if not isinstance(fixed, dict) or not isinstance(genes, dict):
        raise ValueError(f"{where}: fixed and genes must be objects")
    bad = sorted((set(fixed) | set(genes)) - _STYLE_RISK_KEYS)
    if bad:
        raise ValueError(f"{where}: unknown rail key(s) {bad} (allowed: {sorted(_STYLE_RISK_KEYS)})")
    both = sorted(set(fixed) & set(genes))
    if both:
        raise ValueError(f"{where}: {both} both fixed and searched; declare each rail once")
    missing = [k for k in _STYLE_RISK_REQUIRED if k not in fixed and k not in genes]
    if missing:
        raise ValueError(f"{where}: required rail(s) {missing} not declared; the option risk "
                         f"manager refuses every entry of an expert missing one")
    for key, value in fixed.items():
        if not _style_risk_number(value):
            raise ValueError(f"{where}: fixed {key}={value!r} must be a non-negative finite number")
    for key, band in genes.items():
        if not isinstance(band, dict) or set(band) != _STYLE_RISK_GENE_FIELDS:
            raise ValueError(f"{where}: gene {key} must be exactly "
                             f"{sorted(_STYLE_RISK_GENE_FIELDS)}, got {band!r}")
        if not all(_style_risk_number(band[f]) for f in _STYLE_RISK_GENE_FIELDS):
            raise ValueError(f"{where}: gene {key} {band} must be non-negative finite numbers")
        if band["min"] > band["max"] or band["step"] <= 0:
            raise ValueError(f"{where}: gene {key} {band} is undecodable (min > max or step <= 0)")


#: ``structure_share`` (plan 2026-11-06): the opt-in per-member share cap. {"min","max","step"} in
#: percent of the sleeve's equity; ONE searched value per member, the cap is always on.
_STYLE_STRUCTURE_SHARE_FIELDS = {"min", "max", "step"}


def _validate_share_band(where: str, band) -> None:
    """One ``structure_share`` band (style-level or a member's own): exactly min/max/step, plain numbers,
    0 < min <= max <= 100, step > 0."""
    import math

    if not isinstance(band, dict):
        raise ValueError(f"{where}: must be an object, got {band!r}")
    if set(band) != _STYLE_STRUCTURE_SHARE_FIELDS:
        raise ValueError(f"{where}: must be exactly {sorted(_STYLE_STRUCTURE_SHARE_FIELDS)}, "
                         f"got {sorted(band)}")
    for field in sorted(_STYLE_STRUCTURE_SHARE_FIELDS):
        v = band[field]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"{where}: {field}={v!r} must be a finite number")
    if not (0 < band["min"] <= band["max"] <= 100):
        raise ValueError(f"{where}: needs 0 < min <= max <= 100, got {band}")
    if band["step"] <= 0:
        raise ValueError(f"{where}: step must be > 0, got {band['step']}")
    if band["max"] > band["min"] and band["step"] > band["max"] - band["min"]:
        raise ValueError(f"{where}: step {band['step']} exceeds max - min "
                         f"({band['max'] - band['min']}); the gene would have a single value")


def _validate_style_structure_share(where: str, style: dict) -> None:
    """The style-level ``structure_share`` band (``_validate_share_band``); needs the option risk manager (the
    condition reads the sleeve rails' equity and the pending charges only that mode records) and at least one
    option-entry member (otherwise the field would be inert)."""
    where = f"{where} structure_share"
    _validate_share_band(where, style["structure_share"])
    if "risk" not in style:
        raise ValueError(f"{where}: needs a risk block (risk_manager_mode classic_options); "
                         f"without the option risk manager the share is never kept")
    if not any(mem["key"] not in _STYLE_EQUITY_ENTRY for mem in style["members"]):
        raise ValueError(f"{where}: the style has no option entry member to apply it to")


def _validate_style_member_structure_share(mwhere: str, key: str, band, style: dict) -> None:
    """A member's OWN ``structure_share`` band: it replaces the style-level band for this member (and opts the
    member in when the style has none). Same band rules; the style needs the option risk manager. An
    equity-entry member (O_CC / O_PP, which open by buying shares) may carry one too, and ONLY its own: the
    cap is then kept where the stock is SIZED (``TradeRiskManagement._calculate_order_quantities``, which
    counts what the same sizing pass already granted the member), the rule-time leaf being the cheap
    pre-check on holdings from earlier cycles."""
    where = f"{mwhere} structure_share"
    _validate_share_band(where, band)
    if "risk" not in style:
        raise ValueError(f"{where}: the style needs a risk block (risk_manager_mode classic_options); "
                         f"without the option risk manager the share is never kept")


def _style_risk(kind: "str | None") -> "dict | None":
    """The active style's ``risk`` block for the ``O_STYLE`` key; None for every other key, for
    a style that declares none, and while no style is loaded (generic per-key callers; an
    ``O_STYLE`` RUN cannot get that far without one -- the CLI and the builder refuse it)."""
    if kind != _STYLE_KEY or _STYLE_ACTIVE is None:
        return None
    return _STYLE_ACTIVE.get("risk")


def _style_member_neutral_mode(mem: dict) -> str:
    """A style member's neutral entry mode; absent = ``legacy`` (today's behaviour)."""
    return mem["neutral_entry_mode"] if "neutral_entry_mode" in mem else "legacy"


def _style_has_non_legacy_neutral(style: dict) -> bool:
    return any(_style_member_neutral_mode(m) != "legacy" for m in style["members"])


def _validate_style_mandatory_exits(where: str, ids) -> None:
    """The SHAPE of a member's ``mandatory_exits``: a non-empty list of distinct non-empty strings. Whether each
    id names a toggleable exit rule of the member needs the member's builder, so ``_style_scope_exits`` checks
    that at build time (still before any DB work: the optimize command builds the style first)."""
    if not isinstance(ids, list):
        raise ValueError(f"{where}: mandatory_exits must be a list of exit rule ids, got {ids!r}")
    if not ids:
        raise ValueError(f"{where}: mandatory_exits must be non-empty (drop the field instead)")
    seen: set = set()
    for rid in ids:
        if not isinstance(rid, str) or not rid:
            raise ValueError(f"{where}: mandatory_exits entries must be non-empty strings (exit rule ids), "
                             f"got {rid!r}")
        if rid in seen:
            raise ValueError(f"{where}: mandatory_exits names {rid!r} twice")
        seen.add(rid)


def _validate_style(name: str, style: dict) -> None:
    """Every rule of the style spec, refusing by name (plan Task 3, as revised 2026-09-25)."""
    where = f"style {name!r}"
    if not isinstance(style, dict):
        raise ValueError(f"{where}: must be an object, got {type(style).__name__}")
    unknown = sorted(set(style) - _STYLE_FIELDS)
    if unknown:
        raise ValueError(f"{where}: unknown style field(s) {unknown} "
                         f"(allowed: {sorted(_STYLE_FIELDS)})")
    if "status" not in style or style["status"] not in _STYLE_STATUSES:
        raise ValueError(f"{where}: status must be one of {sorted(_STYLE_STATUSES)}, got "
                         f"{style['status'] if 'status' in style else '<missing>'!r}")
    if "note" in style and not isinstance(style["note"], str):
        raise ValueError(f"{where}: note must be a string")
    if "convex_fitness_waiver" in style and not (
            isinstance(style["convex_fitness_waiver"], str)
            and style["convex_fitness_waiver"].strip()):
        raise ValueError(f"{where}: convex_fitness_waiver, when present, must be a non-empty "
                         f"string recording who accepted it and when (Q5)")
    if "risk" in style:
        _validate_style_risk(where, style["risk"])
    if "members" not in style or not isinstance(style["members"], list):
        raise ValueError(f"{where}: members must be a list of member objects")
    members = style["members"]
    if not members:
        raise ValueError(f"{where}: no members")
    admissible = _style_admissible_members()
    keys: list = []
    for i, mem in enumerate(members):
        mwhere = f"{where} member #{i + 1}"
        if not isinstance(mem, dict):
            raise ValueError(f"{mwhere}: must be an object, got {mem!r}")
        unknown = sorted(set(mem) - _STYLE_MEMBER_FIELDS)
        if unknown:
            raise ValueError(f"{mwhere}: unknown member key(s) {unknown} "
                             f"(allowed: {sorted(_STYLE_MEMBER_FIELDS)})")
        if "key" not in mem:
            raise ValueError(f"{mwhere}: no 'key'")
        key = mem["key"]
        _validate_style_member_key(mwhere, key, admissible)
        mwhere = f"{where} member {key}"
        if key in keys:
            raise ValueError(f"{mwhere}: listed twice; a member is one entry rule block and one "
                             f"tag, so it can appear once")
        keys.append(key)
        if "note" in mem and not isinstance(mem["note"], str):
            raise ValueError(f"{mwhere}: note must be a string")
        if "neutral_entry_mode" in mem:
            nmode = mem["neutral_entry_mode"]
            if nmode not in _STYLE_NEUTRAL_MODES:
                raise ValueError(f"{mwhere}: neutral_entry_mode must be one of "
                                 f"{list(_STYLE_NEUTRAL_MODES)}, got {nmode!r}")
            if key not in _NEUTRAL_ENTRY_MEMBERS:
                raise ValueError(f"{mwhere}: neutral_entry_mode applies only to the neutral "
                                 f"members {sorted(_NEUTRAL_ENTRY_MEMBERS)}; {key} is directional")
        if "action_overrides" in mem:
            _validate_style_action_overrides(mwhere, key, mem["action_overrides"])
        if "exit_overrides" in mem:
            _validate_style_exit_overrides(mwhere, mem["exit_overrides"])
        if "mandatory_exits" in mem:
            _validate_style_mandatory_exits(mwhere, mem["mandatory_exits"])
        if "mandatory_entry" in mem and mem["mandatory_entry"] is not True:
            raise ValueError(f"{mwhere}: mandatory_entry must be true when present (drop the field "
                             f"for an entry rule the GA may switch off), got {mem['mandatory_entry']!r}")
        if "structure_share" in mem:
            _validate_style_member_structure_share(mwhere, key, mem["structure_share"], style)
    if _style_has_non_legacy_neutral(style):
        legacy_neutral = [m["key"] for m in members if m["key"] in _NEUTRAL_ENTRY_MEMBERS
                          and _style_member_neutral_mode(m) == "legacy"]
        if legacy_neutral:
            raise ValueError(
                f"{where}: member(s) {legacy_neutral} use the legacy neutral gate, but another "
                f"member sets a non-legacy neutral_entry_mode, which turns "
                f"evaluate_entry_rules_on_hold on for the whole run and so changes what the "
                f"legacy gate means; give every neutral member an explicit neutral_entry_mode")
    # Inside a style every member's ids are namespaced (``_style_member_id``), which is what
    # lets O_CSP + O_WHEEL and O_CC + O_PP coexist. What can STILL collide is two members that
    # own the same id prefix (e.g. a group key beside one of its own arms): refused, because
    # two rules or conditions under one id are one gene.
    ids = {k: _style_member_ids(k) for k in keys}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            clash = sorted(ids[a] & ids[b])
            if clash:
                raise ValueError(
                    f"{where}: {a} and {b} build the SAME rule/condition ids {clash} even "
                    f"after member-prefixing (they own a common id prefix: "
                    f"{sorted(set(_style_member_prefixes(a)) & set(_style_member_prefixes(b)))}"
                    f"); one expert cannot carry two rules or conditions under one id -- their "
                    f"genes would be one gene")
    if "structure_share" in style:
        _validate_style_structure_share(where, style)
    _validate_style_price_caps(where, style, keys)


def _load_style_spec(path: str, name: str) -> dict:
    """Load a schema-1 style spec, validate EVERY style in it (a broken sibling is still a
    broken file), and return ``{"name", **style, "spec_sha256"}`` for ``name``. The sha is over
    the canonical JSON (sorted keys) of THIS style only, so it is the style's content identity
    and a sibling's edit does not move it."""
    import hashlib
    from copy import deepcopy
    try:
        with open(path, encoding="utf-8") as fh:
            data = _style_json_tree(json.load(fh, object_pairs_hook=_StylePairs,
                                              parse_constant=_style_refuse_json_constant))
    except (OSError, ValueError) as exc:     # JSONDecodeError, a duplicate key, NaN/Infinity
        raise ValueError(f"style spec {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"style spec {path}: top level must be an object")
    unknown = sorted(set(data) - {"schema", "styles"})
    if unknown:
        raise ValueError(f"style spec {path}: unknown top-level field(s) {unknown}")
    if "schema" not in data or data["schema"] != 1 or isinstance(data["schema"], bool):
        raise ValueError(f"style spec {path}: schema must be 1, got "
                         f"{data['schema'] if 'schema' in data else '<missing>'!r}")
    if "styles" not in data or not isinstance(data["styles"], dict) or not data["styles"]:
        raise ValueError(f"style spec {path}: styles must be a non-empty object")
    for style_name in sorted(data["styles"]):
        _validate_style(style_name, data["styles"][style_name])
    if name not in data["styles"]:
        raise ValueError(f"style spec {path}: no style {name!r} "
                         f"(styles: {sorted(data['styles'])})")
    style = data["styles"][name]
    sha = hashlib.sha256(
        json.dumps(style, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"name": name, **deepcopy(style), "spec_sha256": sha}


# --- the style BUILDER (plan Tasks 5-6) ---------------------------------------------------------
#: The resolved style (``_load_style_spec``) the ``O_STYLE`` builder builds; set from
#: ``--style-config F --style NAME`` at command entry (Task 7). None = no style loaded.
_STYLE_ACTIVE: "dict | None" = None


def _style_reid_rules(key: str, rules: list, ns: str, rule_map: dict, cond_map: dict) -> None:
    """Namespace (in place) every rule id and condition node id of ONE member's ``ns`` rule
    list through ``_style_member_id``, recording ``original -> style`` in the two maps. A rule
    whose id changed gets the same prefix on its name. ``value_offset_from`` (a reference to
    another condition's id, resolved against the GLOBAL gene map) is refused rather than left
    pointing at a pre-namespacing id: no builder uses it today."""
    from app.services.strategy_param_space import GENE_RULE_ID_MARKER

    for rule in rules:
        old = rule.get("id")
        if old in rule_map:
            raise ValueError(f"{key}: its builder emits two {ns} rules with id {old!r}")
        new = _style_member_id(key, old)
        rule_map[old] = rule["id"] = new
        # A shared rule-gene id names ANOTHER rule of the same list (the CSP roll's tested-out rule
        # keys its genes by ``csp_roll_out``; the regime split's DOWN rule by its UP twin): it is
        # namespaced exactly as that rule's own id is, so two members' rolls never share one gene
        # and the member's seed (``exit:csp_roll_out:...``) translates through that rule's entry.
        marker = rule.get(GENE_RULE_ID_MARKER)
        if marker is not None:
            rule[GENE_RULE_ID_MARKER] = _style_member_id(key, marker)
        if new != old and rule.get("name"):
            rule["name"] = f"{key.lower()}-{rule['name']}"
        for node in _style_tree_nodes(rule.get("conditions")):
            if node.get("value_offset_from") is not None or node.get("valueOffsetFrom") is not None:
                raise ValueError(
                    f"{key} {ns} rule {old!r}: condition {node.get('id')!r} uses "
                    f"value_offset_from, whose base id the style namespacing would not rewrite")
            cid = node.get("id")
            if cid is not None:          # an unkeyed node (a legacy exit root) carries no gene
                cond_map[cid] = node["id"] = _style_member_id(key, cid)


def _style_check_dte_band(key: str, rid: str, action: dict, overrides: dict) -> None:
    """An option entry action after its ``action_overrides``: still decodable, never inert.
    The validator checked the overrides on their own; this checks them MERGED with the
    member's authored band (a lone ``option_dte_min`` can pass the authored max)."""
    where = f"{key} entry rule {rid!r}: action_overrides"
    sizing = {"option_sizing_min", "option_sizing_max", "option_sizing_step"} & set(overrides)
    if sizing:
        smin, smax, sstep = (action.get("option_sizing_min"), action.get("option_sizing_max"),
                             action.get("option_sizing_step"))
        authored = action.get("option_sizing")
        if not action.get("option_sizing_optimize") or authored is None:
            raise ValueError(f"{where} set {sorted(sizing)} on an action that does not search "
                             f"its sizing (no option_sizing_optimize / option_sizing): inert")
        if smin is None or smax is None or sstep is None or smin > smax or sstep <= 0:
            raise ValueError(f"{where} leave an undecodable sizing range "
                             f"[{smin}, {smax}] step {sstep}")
        if not smin <= authored <= smax:
            raise ValueError(f"{where} leave the authored option_sizing {authored:g} outside "
                             f"the searched sizing range [{smin}, {smax}]")
    lo, hi = action.get("option_dte_min"), action.get("option_dte_max")
    if lo is None or hi is None:
        raise ValueError(f"{where} move a DTE band the action does not author "
                         f"(option_dte_min={lo!r}, option_dte_max={hi!r})")
    if lo > hi:
        raise ValueError(f"{where} leave option_dte_min={lo} > option_dte_max={hi}")
    searched = {"option_dte_min_range", "option_dte_max_range", "option_dte_step"} | _STYLE_DTE_SHAPE_KEYS
    if not action.get("option_dte_optimize"):
        if searched & set(overrides):
            raise ValueError(f"{where} set {sorted(searched & set(overrides))} on an action "
                             f"that does not search its DTE (no option_dte_optimize): inert")
        return
    rlo, rhi, step = (action.get("option_dte_min_range"), action.get("option_dte_max_range"),
                      action.get("option_dte_step"))
    if rlo is None or rhi is None or step is None or rlo > rhi or step <= 0:
        raise ValueError(f"{where} leave an undecodable DTE centre range "
                         f"[{rlo}, {rhi}] step {step}")
    centre = (lo + hi) / 2
    if _STYLE_DTE_SHAPE_KEYS & set(action):
        centre = (lo + hi) // 2         # the whole-day centre the decode and authored_genome use (4..7 -> 5)
    if not rlo <= centre <= rhi:
        raise ValueError(
            f"{where} leave the authored window's centre {centre:g} ({lo}..{hi}) outside the "
            f"searched centre range [{rlo}, {rhi}]: the template's own value would not be in "
            f"its gene's domain")
    if _STYLE_DTE_SHAPE_KEYS & set(action):
        _style_check_dte_shape(where, action, lo, hi, rlo, rhi)


def _style_check_dte_shape(where: str, action: dict, lo: int, hi: int, rlo: int, rhi: int) -> None:
    """An action carrying ``option_dte_half_width`` / ``option_dte_floor``: the authored window must
    be exactly what the decode makes of its own centre (``authored_genome`` reads the centre as
    ``(min + max) // 2``, so anything else would not round-trip), and no searched centre may open a
    window that lies wholly under the floor (the decode would collapse it onto the floor, a window
    the GA did not ask for)."""
    import app.services.strategy_param_space as _sps

    hw, floor = action.get("option_dte_half_width"), action.get("option_dte_floor")
    if hw is not None and hw < 1:
        raise ValueError(f"{where}: option_dte_half_width must be >= 1, got {hw}")
    probe = dict(action)
    _sps._apply_option_dte(probe, (lo + hi) // 2)
    if (probe["option_dte_min"], probe["option_dte_max"]) != (lo, hi):
        raise ValueError(
            f"{where}: the authored window {lo}..{hi} does not reproduce under the decode "
            f"(centre {(lo + hi) // 2}, half-width {hw}, floor {floor} -> "
            f"{probe['option_dte_min']}..{probe['option_dte_max']})")
    if floor is not None:
        low_hw = _sps.option_dte_half_width(action)   # the decode's own rule
        if rlo + low_hw < floor:
            raise ValueError(
                f"{where}: the searched centre {rlo} opens the window {rlo - low_hw}..{rlo + low_hw}, "
                f"wholly under the floor {floor}")


def _style_append_structure_share(key: str, rule: dict, band: dict) -> None:
    """Append the member's ``structure_share`` leaf LAST in the rule's root AND (after every
    gate the member's own builder authored, market-condition and SPY-regime gates included, so
    all their leaf indexes are unchanged). One id per MEMBER, reused by every arm of a group
    (O_CONVEX's two arms share one gene). ``optimize`` with the style's band gives the gene
    ``cond:<member>-structure_share:value``; there is deliberately NO ``toggle_optimize``: the
    cap is always on, only its value is searched. The authored value is the LOOSEST (max)."""
    from ba2_common.core.rule_models import normalize_tree

    root = rule.get("conditions")
    if not isinstance(root, dict) or root.get("type") != "AND":
        raise ValueError(f"{key} entry rule {rule['id']!r}: its root is not an AND group, so a "
                         f"structure_share leaf appended to it would not be ANDed")
    root.setdefault("conditions", []).append(normalize_tree({
        "id": f"{key.lower()}-structure_share", "field": "structure_share",
        "field_type": "numeric", "comparison": "<", "value": float(band["max"]),
        "optimize": True, "value_min": float(band["min"]), "value_max": float(band["max"]),
        "value_step": float(band["step"])}))


def _style_entry_rules(key: str, tag: int, src_rules, action_overrides,
                       structure_share=None, mandatory_entry: bool = False) -> "tuple[list, dict]":
    """ONE member's entry rules inside a style: a deep copy of its OWN builder's rules,
    namespaced, each made toggleable, and every opening action tagged with the member's
    ``entry_tag`` -- ``option_entry_tag`` on an option entry, ``entry_tag`` on the equity
    ``buy`` of O_CC / O_PP (the spellings ``rule_builders.checked_entry_tag`` reads). Returns
    ``(rules, {"entry_rules": map, "entry_conds": map})``."""
    from copy import deepcopy
    from ba2_common.core.trade_cycle import MixedEntryActionsRefused, entry_route
    from ba2_common.core.types import ExpertActionType, get_option_entry_action_values

    rules = deepcopy(list(src_rules or []))
    if not rules:
        raise ValueError(f"{key}: its builder emits no entry rule, so the member could never "
                         f"open a position")
    rule_map: dict = {}
    cond_map: dict = {}
    _style_reid_rules(key, rules, "entry", rule_map, cond_map)
    option_entries = set(get_option_entry_action_values())
    for rule in rules:
        if mandatory_entry:
            # ALWAYS ON: no toggle, so no ``entry:<rule>:enabled`` gene; the gates stay searched.
            if rule.get("enabled") is False:
                raise ValueError(f"mandatory_entry: {key} entry rule {rule['id']!r} is authored OFF; a "
                                 f"mandatory rule must be on")
            rule.pop("toggle_optimize", None)
            rule.pop("toggleOptimize", None)
        else:
            rule["toggle_optimize"] = True
            rule["toggleOptimize"] = True    # canonical rules carry the camelCase mirror
        actions = list(rule.get("actions") or [])
        types = [str(a.get("action_type") or a.get("action") or "") for a in actions]
        if not actions:
            raise ValueError(f"{key} entry rule {rule['id']!r}: no action")
        try:
            entry_route(types)               # a mixed option/equity rule is refused here
        except MixedEntryActionsRefused as e:
            raise MixedEntryActionsRefused(f"{key} entry rule {rule['id']!r}: {e}") from e
        # BEFORE tagging: a 'sell' beside a taggable 'buy' would otherwise pass untagged.
        if ExpertActionType.SELL.value in types:
            raise ValueError(
                f"{key} entry rule {rule['id']!r}: its 'sell' action opens a position but "
                f"cannot carry the member tag (only option entries and 'buy' write it), so "
                f"no member exit could ever match that position")
        tagged = 0
        for action, at in zip(actions, types):
            if at in option_entries:
                action["option_entry_tag"] = int(tag)
                if action_overrides:
                    action.update(action_overrides)
                    _style_check_dte_band(key, rule["id"], action, action_overrides)
                tagged += 1
            elif at == ExpertActionType.BUY.value:
                action["entry_tag"] = int(tag)
                tagged += 1
        if not tagged:
            raise ValueError(f"{key} entry rule {rule['id']!r}: none of its actions {types} "
                             f"opens a position that carries the member tag")
        if structure_share is not None and any(
                at in option_entries or at == ExpertActionType.BUY.value for at in types):
            _style_append_structure_share(key, rule, structure_share)
    return rules, {"entry_rules": rule_map, "entry_conds": cond_map}


#: ``exit_overrides`` field -> every spelling a condition leaf may carry it under. A canonical
#: leaf mirrors each band field in camelCase; moving only the snake_case copy would leave a
#: STALE mirror for any alias-first reader (the ActionCfg incident in rule_models).
_STYLE_EXIT_OVERRIDE_SPELLINGS = {"value": ("value",), "value_min": ("value_min", "valueMin"),
                                  "value_max": ("value_max", "valueMax"),
                                  "value_step": ("value_step", "valueStep")}


def _style_apply_exit_overrides(key: str, rules: list, overrides) -> None:
    """Apply ONE member's ``exit_overrides`` (in place, keyed by the ORIGINAL condition id,
    before namespacing). Refused by name: an id that names no exit condition of the member, a
    band on a condition the GA does not search (``optimize`` off: inert), and a merged band
    that is inconsistent (``value_min <= value <= value_max``, ``value_step > 0``), and any
    override of a FLAG condition (no threshold at all)."""
    from ba2_common.core.rule_models import infer_field_type

    if not overrides:
        return
    found = set()
    for rule in rules:
        for leaf in _style_tree_leaves(rule.get("conditions")):
            cid = leaf.get("id")
            if cid not in overrides:
                continue
            band = overrides[cid]
            if infer_field_type(leaf.get("field"), leaf.get("field_type")
                                or leaf.get("fieldType")) == "flag":
                raise ValueError(f"{key}: exit_overrides[{cid!r}] names a flag condition "
                                 f"({leaf.get('field')!r}), which has no threshold to move")
            search_fields = sorted(set(band) - {"value"})
            if search_fields and not leaf.get("optimize"):
                raise ValueError(
                    f"{key}: exit_overrides[{cid!r}] sets {search_fields} but the condition is "
                    f"not searched (no optimize): the band would be inert")
            for field, value in band.items():
                for spelling in _STYLE_EXIT_OVERRIDE_SPELLINGS[field]:
                    if spelling == field or spelling in leaf:
                        leaf[spelling] = value
            merged = [(f, leaf.get(f)) for f in ("value_min", "value", "value_max")
                      if leaf.get(f) is not None]
            for (fa, a), (fb, b) in zip(merged, merged[1:]):
                if a > b:
                    raise ValueError(f"{key}: exit_overrides[{cid!r}] leave {fa}={a:g} > "
                                     f"{fb}={b:g}")
            if leaf.get("value_step") is not None and leaf["value_step"] <= 0:
                raise ValueError(f"{key}: exit_overrides[{cid!r}] leave value_step="
                                 f"{leaf['value_step']} <= 0")
            found.add(cid)
    missing = sorted(set(overrides) - found)
    if missing:
        own = sorted({x.get("id") for r in rules
                      for x in _style_tree_leaves(r.get("conditions")) if x.get("id")})
        raise ValueError(f"{key}: exit_overrides name no exit condition of the member: "
                         f"{missing} (its exit conditions: {own})")


def _style_tag_leaf(leaf_id: str, tag: int) -> dict:
    """The ``entry_tag == <tag>`` leaf, in the canonical leaf shape (both spellings)."""
    from ba2_common.core.rule_models import normalize_tree
    return normalize_tree({"id": leaf_id, "field": "entry_tag", "field_type": "numeric",
                           "comparison": "==", "value": float(tag)})


def _style_make_exits_mandatory(key: str, rules: list, mandatory) -> None:
    """Make the member's ``mandatory`` exit rules (by the ORIGINAL rule id, in place, before namespacing) ALWAYS
    ON: the rule's ``toggle_optimize`` is removed, so ``collect_param_space`` emits no ``exit:<rule>:enabled``
    gene and ``_decode_rule_list`` (which drops a rule only on a gene of 0 or an authored ``enabled: False``)
    keeps it in every genome. Its threshold genes are untouched. Refused by name: an id that is not one of the
    member's exit rules, a rule with no on/off gene to remove (nothing to make mandatory: it is already always
    on) and a rule authored OFF (a mandatory rule must be on)."""
    if not mandatory:
        return
    own = [r.get("id") for r in rules]
    for rid in mandatory:
        if rid not in own:
            raise ValueError(f"mandatory_exits names {rid!r}, which is not an exit rule of {key} "
                             f"(its exit rules: {own})")
        rule = rules[own.index(rid)]
        if rule.get("enabled") is False:
            raise ValueError(f"mandatory_exits: exit rule {rid!r} of {key} is authored OFF; a mandatory rule "
                             f"must be on")
        if not (rule.get("toggle_optimize") or rule.get("toggleOptimize")):
            raise ValueError(f"mandatory_exits: exit rule {rid!r} of {key} has no on/off gene, so there is "
                             f"nothing to make mandatory (it is already always on)")
        rule.pop("toggle_optimize", None)
        rule.pop("toggleOptimize", None)


def _style_scope_exits(key: str, tag: int, src_rules, exit_overrides,
                       mandatory=None) -> "tuple[list, dict]":
    """ONE member's exit rules inside a style: a deep copy of its OWN builder's exits (its own
    debit/credit bands, authored-off rules, roll rules, overlay chain, in its own order), with
    ``exit_overrides`` applied by original condition id, every rule and condition id namespaced,
    and EVERY rule ANDed with an ``entry_tag == <tag>`` leaf -- appended LAST to the root AND,
    so each authored leaf keeps its trigger index.

    Every rule, the wheel's stock-phase rules (``has_assigned_shares`` / ``has_covered_call`` /
    ``covered_call_days_to_expiry``) and O_CC's / O_PP's guard+overlay pairs included: since
    plan revision E2 the assigned stock inherits the put's member tag and a CC/PP overlay the
    covered position's, so the tag is what keeps one member's overlay off another member's
    shares. The tag leaf is named after its rule (``<rule>-tag``), so it is unique per rule and
    carries no gene. A root that is not an AND group is refused: ANDing into an OR would scope
    nothing. Returns ``(rules, {"exit_rules": map, "exit_conds": map})``."""
    from copy import deepcopy

    rules = deepcopy(list(src_rules or []))
    _style_apply_exit_overrides(key, rules, exit_overrides)
    _style_make_exits_mandatory(key, rules, mandatory)
    originals = [r.get("id") for r in rules]
    rule_map: dict = {}
    cond_map: dict = {}
    _style_reid_rules(key, rules, "exit", rule_map, cond_map)
    for original, rule in zip(originals, rules):
        leaf = _style_tag_leaf(f"{rule['id']}-tag", tag)
        tree = rule.get("conditions")
        if tree is None:
            rule["conditions"] = {"operator": "AND", "type": "AND", "conditions": [leaf]}
        elif "field" in tree:            # a bare leaf root
            rule["conditions"] = {"operator": "AND", "type": "AND", "conditions": [tree, leaf]}
        else:
            op = str(tree.get("type") or tree.get("operator") or "AND").upper()
            if op != "AND":
                raise ValueError(f"{key} exit rule {original!r}: its condition root is {op}, "
                                 f"not AND; the member tag cannot scope it (tag {op} x would "
                                 f"fire for any member)")
            tree.setdefault("conditions", []).append(leaf)
    return rules, {"exit_rules": rule_map, "exit_conds": cond_map}


#: Gene-key namespaces that are not per-member: the run-level expert / schedule genes and the
#: per-half selection weights (``optsel:<half>:<w>``, shared by design). NOT ``screener``:
#: screener genes are run-level too, but a member's screener gene is that member's gate (a
#: stage-1 O_CSP seed carries its $100 ``price_max``), so passing it through would impose one
#: member's gate on the whole style and pre-empt Q3. It is refused until a policy decides.
_STYLE_IDENTITY_GENE_NAMESPACES = ("optsel", "model", "schedule")
#: Every field a ``cond:<id>:<field>`` gene can carry (strategy_param_space._walk_condition_nodes).
_STYLE_COND_GENE_FIELDS = {"value", "confirmation_bars", "enabled", "mode"}


def _style_translate_key(gene: str, id_map: dict, member: str,
                         style_space: "dict | None" = None) -> str:
    """ONE member-level gene key -> the style's key, through the member's id map (identity for
    ``shared-*`` conditions and the ``optsel`` / ``model`` / ``schedule`` namespaces). Raises
    ``ValueError`` naming the member and the key on anything it cannot place -- never a silent
    drop: an unknown namespace (``screener`` included, see _STYLE_IDENTITY_GENE_NAMESPACES), an
    id the member's map lacks, a ``cond`` field no gene carries. Given the style's gene space
    (``collect_param_space`` of the built style), a translated key that is not a gene of it is
    refused too -- the check Task 13's seed translator must always make."""
    ns, sep, rest = gene.partition(":")
    if not sep or not rest:
        raise ValueError(f"{member}: cannot place gene key {gene!r} (no namespace)")
    if ns in _STYLE_IDENTITY_GENE_NAMESPACES:
        out = gene
    elif ns == "screener":
        raise ValueError(
            f"{member}: cannot place gene key {gene!r}: screener genes are run-level, so one "
            f"member's screener gate would become the whole style's (Q3 in {_STYLE_PLAN})")
    else:
        ident, sep, tail = rest.partition(":")
        if not sep or not tail:
            raise ValueError(f"{member}: cannot place gene key {gene!r} (no id/field part)")
        if ns == "cond":
            if tail not in _STYLE_COND_GENE_FIELDS:
                raise ValueError(f"{member}: cannot place gene key {gene!r}: a condition gene "
                                 f"field is one of {sorted(_STYLE_COND_GENE_FIELDS)}")
            hits = {m[ident] for m in (id_map["entry_conds"], id_map["exit_conds"])
                    if ident in m}
            if len(hits) != 1:
                raise ValueError(f"{member}: cannot place gene key {gene!r}: condition "
                                 f"{ident!r} is not one of the member's conditions")
            out = f"cond:{hits.pop()}:{tail}"
        elif ns in ("entry", "exit"):
            table = id_map[f"{ns}_rules"]
            if ident not in table:
                raise ValueError(f"{member}: cannot place gene key {gene!r}: {ns} rule "
                                 f"{ident!r} is not one of the member's {ns} rules")
            out = f"{ns}:{table[ident]}:{tail}"
        else:
            raise ValueError(f"{member}: cannot place gene key {gene!r}: unknown namespace "
                             f"{ns!r}")
    if style_space is not None and out not in style_space:
        raise ValueError(f"{member}: cannot place gene key {gene!r}: it translates to {out!r}, "
                         f"which is not a gene of the style")
    return out


def _style_claim_ids(key: str, ns: str, rules, owners: dict, shared: dict) -> None:
    """Record which member owns each rule/condition id of the BUILT style, refusing an id two
    members claim (their genes would be one gene) and a ``shared-*`` condition two members
    author differently (``collect_param_space`` would keep the last one silently)."""
    def claim(gid: str) -> None:
        if gid in owners and owners[gid] != key:
            raise ValueError(f"{gid} is built by both {owners[gid]} and {key}")
        owners[gid] = key

    for rule in rules:
        claim(f"{ns}:{rule['id']}")
        for node in _style_tree_nodes(rule.get("conditions")):
            cid = node.get("id")
            if not cid:
                continue
            if cid.startswith(_STYLE_SHARED_LEAF_PREFIX):
                blob = json.dumps(node, sort_keys=True, default=str)
                if cid in shared and shared[cid][1] != blob:
                    raise ValueError(
                        f"shared condition {cid!r} is authored differently by "
                        f"{shared[cid][0]} and {key}; a shared id is ONE gene, so one "
                        f"definition would silently win")
                shared.setdefault(cid, (key, blob))
            else:
                claim(f"cond:{cid}")


class StyleBuildError(ValueError):
    """A style build refusal whose original exception type cannot be rebuilt from a message (a
    pydantic ``ValidationError`` takes line errors, not a string). Its message names the style
    and the member; the original is its ``__cause__``."""


def _style_refusal(e: ValueError, context: str) -> ValueError:
    """``e`` again, with ``context`` leading its MESSAGE, as the same type when that type can be
    rebuilt from a message, else as a :class:`StyleBuildError`. ``e``'s PEP-678 notes are
    carried over. The caller raises it ``from e``.

    WHY THE MESSAGE and not only a note (stage-2 Task 8 review M1): a note is invisible to
    ``str(e)``, which is what every consumer but the optimize command prints, so a refusal
    reached a log or an API response without saying which style or member it was about.
    "Can be rebuilt" is tested, not assumed: the constructor must accept the message and give
    back exactly that type and that text."""
    message = f"{context}: {e}"
    rebuilt = None
    try:
        candidate = type(e)(message)
        if type(candidate) is type(e) and str(candidate) == message:
            rebuilt = candidate
    except Exception:  # noqa: BLE001 -- any constructor that refuses a message: not rebuildable
        rebuilt = None
    out = rebuilt if rebuilt is not None else StyleBuildError(message)
    for note in getattr(e, "__notes__", []):
        out.add_note(note)
    return out


def _refusal_text(e: BaseException) -> str:
    """``str(e)`` plus any PEP-678 note it does not already say, for a one-line refusal."""
    text = str(e)
    extra = [n for n in getattr(e, "__notes__", []) if n not in text]
    return f"{text} [{'; '.join(extra)}]" if extra else text


def _build_strategy_style(kind: str):
    """``O_STYLE``: ONE Strategy from the loaded style (``_STYLE_ACTIVE``). Each member keeps
    its OWN single builder's entry rule(s) -- same gates, same action, same genes -- deep
    copied, namespaced (``_style_member_id``), made toggleable and tagged with the member's
    ``entry_tag``, in member order (member order is entry precedence, Q4).

    ``entry_action`` (the run-level options-run marker) is a copy of the FIRST option entry
    action in member order, never simply the first member's: an equity-entry member (O_CC /
    O_PP) may lead. A style with no option entry sets none, exactly like O_CC's single build.
    ``style_id_maps[member]`` records every ``original id -> style id``; seeding translates a
    member's genes through it (``_style_translate_key``)."""
    from copy import deepcopy
    from app.models.strategy import Strategy
    from ba2_common.core.types import get_option_entry_action_values

    style = _STYLE_ACTIVE
    if style is None:
        sys.exit(f"{kind}: no style loaded -- pass --style-config FILE --style NAME")
    where = f"style {style['name']!r}"
    entry: list = []
    exits: list = []
    id_maps: dict = {}
    owners: dict = {}
    shared: dict = {}
    mandatory_entries: dict = {}
    mandatory_exits: dict = {}
    style_non_legacy = _style_has_non_legacy_neutral(style)
    for mem in style["members"]:
        key = mem["key"]
        tag = _STYLE_MEMBER_TAGS[key]
        try:
            src = _STRATEGY_BUILDERS[key](key)
            nmode = _style_member_neutral_mode(mem)
            if nmode != "legacy":
                # The member's OWN build, exactly as the single job configures it, so its
                # entry rule ids and genes are the single job's (o_strd-entry-hold, ...).
                _configure_neutral_entry(src, key, nmode)
            elif style_non_legacy and key not in _NEUTRAL_ENTRY_MEMBERS:
                # evaluate_entry_rules_on_hold lets HOLD reach entry rules; this fixed
                # leaf (no gene) keeps a directional member's admission what it was.
                _append_directional_leaf(src, key)
            # the member's own share band beats the style-level one; neither = no share leaf
            # (a stock-entry member -- O_CC / O_PP -- is capped by its OWN band only: the style-level band
            # keeps meaning "every OPTION member", so a style holding them is unchanged by it)
            share = (mem["structure_share"] if "structure_share" in mem
                     else None if key in _STYLE_EQUITY_ENTRY
                     else style["structure_share"] if "structure_share" in style else None)
            if mem.get("mandatory_entry"):
                mandatory_entries[key] = [r.get("id") for r in src.entry_rules]
            e_rules, e_map = _style_entry_rules(
                key, tag, src.entry_rules, mem.get("action_overrides"), share,
                bool(mem.get("mandatory_entry")))
            x_rules, x_map = _style_scope_exits(key, tag, src.exit_rules,
                                                mem.get("exit_overrides"),
                                                mem.get("mandatory_exits"))
            _style_claim_ids(key, "entry", e_rules, owners, shared)
            _style_claim_ids(key, "exit", x_rules, owners, shared)
        except ValueError as e:
            # Every refusal names the style and the member IN ITS MESSAGE (``str(e)`` is all
            # most consumers print) and as a PEP-678 note, chained from the original. The type
            # is rebuilt where it can be (a MixedEntryActionsRefused stays one); a pydantic
            # ValidationError cannot be, and becomes a StyleBuildError (``_style_refusal``).
            context = f"{where} member {key}"
            e.add_note(context)
            raise _style_refusal(e, context) from e
        entry += e_rules
        exits += x_rules
        id_maps[key] = {**e_map, **x_map}
        if mem.get("mandatory_exits"):
            mandatory_exits[key] = list(mem["mandatory_exits"])
    s = Strategy(name=f"{kind}-{style['name']}", entry_rules=entry, exit_rules=exits)
    option_entries = set(get_option_entry_action_values())
    first_option = next((a for r in entry for a in r["actions"]
                         if str(a.get("action_type") or a.get("action") or "") in option_entries),
                        None)
    if first_option is not None:
        s.entry_action = deepcopy(first_option)  # type: ignore[attr-defined]
    s.style_id_maps = id_maps                     # type: ignore[attr-defined]
    # {member: [original rule ids]} whose on/off gene the style removed (seed translation retires them)
    s.style_mandatory_exits = mandatory_exits     # type: ignore[attr-defined]
    s.style_mandatory_entries = mandatory_entries  # type: ignore[attr-defined]
    return s


def _with_round_lot_entry(s, lot: int = 100):
    """Force the strategy's equity ENTRY to size in whole ``lot``-share lots (in place).

    Required by the option-OVERLAY strategies (O_CC / O_PP). ``SellCoveredCallAction`` and
    ``BuyProtectivePutAction`` both size as ``floor(held_shares / 100)`` — one contract per
    round lot — so an odd-lot equity position can never carry even ONE contract and the
    overlay silently no-ops, leaving a plain long-equity strategy behind.

    That is exactly what v8 shipped: O_CC and O_PP produced BYTE-IDENTICAL top-5 results
    (46.90% / 438.65% / 40.82% / 45.70% / 44.65%), ZERO trades carrying a contract_symbol,
    and a winning gene set with no covered-call/protective-put keys at all — both jobs were
    silently running the same plain S2 equity baseline. At $20k the RM sizes a position at
    5-25% of equity, i.e. 3-27 shares on a $180-320 name and 24-85 on a $30-40 name: never
    the 100 needed.

    With the lot constraint the RM floors to whole lots and rejects anything under one lot as
    unfunded, so O_CC/O_PP now trade ONLY where a round lot actually fits the per-instrument
    cap (at $20k: the cheap names, and only at the higher cap settings). Fewer entries, but
    they are real covered calls / protective puts instead of mislabelled equity."""
    for rule in (s.entry_rules or []):
        for action in (rule.get("actions") or []):
            # BUY only: the lot is what the overlay writes AGAINST (shares held long), and it is
            # carried by BuyAction alone -- SellAction takes no lot size and rules_convert emits
            # it on the buy only, so a sell-side lot here would be dropped without a word.
            if action.get("action_type") == "buy":
                action["lot_size"] = int(lot)
    return s


# --- THE WRITTEN CALL'S OWN EXIT (2026-09-03) -----------------------------------------------
#
# The keys whose ENTRY is the stock and whose call is an OVERLAY on it. They need their own DTE
# close and they cannot use ``opt_dte`` for it: both runtimes evaluate an OPEN_POSITIONS ruleset
# once per SYMBOL against the OLDEST entry order, which here is the STOCK, while
# ``SellCoveredCallAction`` writes the call on its own transaction -- so ``days_to_expiry``,
# which reads the evaluated transaction, is not merely wrong on these keys, it is INERT. It
# never fires in either direction while carrying a searched gene. MEASURED end to end in
# ``tests/backtest/test_covered_call_engine.py``.
#
# ``covered_call_days_to_expiry`` resolves the written call through the trade repository
# (expert + underlying), the way ``has_covered_call`` already does, and the close names the
# same target. See ``TradeConditions.CoveredCallDaysToExpiryCondition``.
#
# THE STANDING RULE: an option exit condition anchored on the evaluated transaction is inert
# for a stock-anchored overlay key; overlay keys must use repository-resolved conditions.
_COVERED_CALL_OVERLAY_KINDS = {"O_CC", "O_WHEEL"}

# Days before the written call's own expiry at which it is bought back. 0-14 step 2 (8 levels),
# default 7. It must REACH 0 -- "let it expire / be assigned" is the wheel's own thesis and the
# GA must be able to choose it -- and 14 is the natural cap against the 25-45-DTE window
# ``_option_overlay_action`` authors: a higher floor would buy the call back before it had
# earned the theta it was written for.
_COVERED_CALL_DTE_BAND = {"value": 7, "value_min": 0, "value_max": 14, "value_step": 2}


def _covered_call_exit_rule(kind: str):
    """Buy the WRITTEN CALL back a few days before it expires, leaving the shares held.

    AUTHORED ON, with its own on/off gene. On, because until 2026-09-03 the live lifecycle
    pass closed this call at its roll window and the backtest did not -- one strategy, two
    behaviours -- and the fix is that the RULE owns it in both runtimes; a default-off rule
    would simply move the asymmetry into the default genome. The gene is there because
    "never buy it back, let it be assigned" is a legitimate covered-call thesis (it is the
    wheel's), not because the exit is optional decoration.

    NOT ``continue_processing``: buying the call back IS the bar's action, and the guard
    behind it exists to stop a new one being written on the same bar as the close.
    """
    if kind not in _COVERED_CALL_OVERLAY_KINDS:
        return []
    return [
        {"id": "cc_dte", "action_type": "close_option", "close_target": "covered_call",
         "toggle_optimize": True,
         "conditions": {"type": "AND", "conditions": [
             {"id": "ccdte", "field": "covered_call_days_to_expiry", "op": "<=",
              "optimize": True, **_COVERED_CALL_DTE_BAND}]}},
    ]


def _prepend_covered_call_exit(kind: str, exit_rules):
    """Put the written call's DTE close at the FRONT of an overlay key's exit list.

    In front of ``cc_guard`` specifically, and that placement is the whole rule rather than a
    preference: the guard is a ``stop_processing`` rule on ``has_covered_call``, so it halts
    the ruleset for the ENTIRE time a call is open -- which is exactly when this close needs
    to fire. Behind the guard the rule would be emitted, carry its genes, and be unreachable
    on every bar it could ever apply to.

    In front of the equity closes too, on both key shapes: a bar on which the shares are
    being sold must buy the call back rather than leave it naked, and a first-match walk that
    reached ``exit_bearish`` first would break before it got here. (``_insert_option_overlay``
    makes the opposite call for the WRITING rule, for the mirror-image reason.)

    Converted to the TradeRule shape when the list is already in it: ``_build_strategy_S2``
    runs its rows through ``trade_rules_from_legacy``, and a legacy row spliced in afterwards
    keeps a top-level ``action_type`` with an EMPTY ``actions`` list -- which the shared
    exporter, reading ``actions``, turns into a rule with no action at all. The gene would
    then be searched and reach nothing. (Caught by ``test_gene_to_artefact_audit``.)
    """
    from ba2_common.core.rule_models import trade_rules_from_legacy

    rules = _covered_call_exit_rule(kind)
    if not rules:
        return exit_rules
    existing = list(exit_rules or [])
    if existing and "actions" in existing[0]:
        rules = trade_rules_from_legacy(exit_conditions=rules)["exit_rules"]
    return rules + existing


def _insert_option_overlay(exit_rules, guard, overlay, *, anchor: str = "adjust"):
    """Splice an option OVERLAY pair (guard + overlay) into an exit list so it is REACHABLE.

    The engine evaluates an OPEN_POSITIONS ruleset FIRST-MATCH: ``TradeActionEvaluator``
    breaks out of the rule loop as soon as one rule's conditions are met, unless that rule
    sets ``continue_processing`` (default False). S2's list ends with ``exit_stoploss``,
    conditioned only on ``has_position`` — which is true for every position the manage pass
    is invoked for — so an overlay APPENDED after it could NEVER run (OPT-B1). The GA could
    not route around it either: ``exit_stoploss`` declares no ``toggle_optimize``, so
    ``collect_param_space`` emits no ``exit:exit_stoploss:enabled`` gene and the shadow was
    unconditional in every genome. Every O_CC / O_PP number ever produced is therefore a
    mislabelled plain-equity run, and the two jobs were byte-identical to each other.

    Placement (``anchor="adjust"``, the EQUITY-entry default): AFTER the closing rules, BEFORE
    the first stop-adjusting rule.

      * a matched CLOSE still breaks first, so no option is written against shares that are
        being sold on that same bar (that would leave a naked short call);
      * the overlay carries ``continue_processing=True``, so the adjust rules behind it keep
        their own first-match priority intact — ``exit_belock``'s tighter break-even stop
        still beats the ``exit_stoploss`` floor, which it would not if the overlay let both
        run and the later (looser) one overwrote it (``adjust_sl`` overwrites, it does not
        ratchet);
      * the guard's ``stop_processing`` halts the chain while an overlay is already open,
        which is also what stops the stop-adjust rules re-arming a stop that would sell the
        shares out from under a live short call. The bracket levels already recorded on the
        transaction keep firing regardless — ``_apply_bracket_exits`` reads them directly,
        not through the rule chain.

    Fails loud when no stop-adjusting rule exists: the insertion point would then be a
    guess, and guessing is how the overlay got appended past the floor stop in the first
    place.

    ``anchor="front"`` is the PURE-OPTION exit list's placement (O_WHEEL), and it is opt-in
    precisely so the loud failure above still protects the equity lists. A pure-option exit
    list (``_option_exit_rules``) has NO ``adjust_*`` rule at all — every rule is a
    ``close_option`` — so "after the closes, before the adjusts" has no referent, and the two
    constraints resolve differently:

      * the "a matched close breaks first" constraint does NOT bind. Those closes act on the
        OPTION leg, not on shares, and the wheel's overlay gate (``has_assigned_shares``) can
        only be true once the short put is GONE. The two states are mutually exclusive by
        construction, so there is no bar on which a close and the overlay both want to act.
      * the REACHABILITY constraint binds, and points the other way. ``opt_tp``
        (``profit_loss_percent >``) and ``opt_time`` (``days_opened >``) compare fields an
        assigned-STOCK position also carries, so either can match on the very position the
        overlay exists to cover and break the walk with a ``close_option`` that has no option
        to close. Front placement removes that shadow outright rather than reasoning about
        when it bites.

    The guard still precedes the overlay in both modes — it is the codebase's NOT idiom and
    only works if it evaluates first.
    """
    rules = list(exit_rules or [])
    if anchor == "front":
        return [guard, overlay] + rules
    if anchor != "adjust":
        raise ValueError(f"_insert_option_overlay: unknown anchor {anchor!r}")
    for idx, rule in enumerate(rules):
        actions = [str(a.get("action_type") or a.get("action") or "")
                   for a in (rule.get("actions") or [])]
        if any(a.startswith("adjust_") for a in actions):
            return rules[:idx] + [guard, overlay] + rules[idx:]
    raise ValueError(
        "_insert_option_overlay: no adjust_* exit rule to anchor the overlay against; "
        f"got rule ids {[r.get('id') for r in rules]}. The overlay must sit after the "
        "closing rules and before the stop-adjusting rules — see this function's docstring."
    )


def _build_strategy_covered_call(kind: str):
    """O_CC — equity entry (the S2 baseline) + a ``sell_covered_call`` OPEN_POSITIONS overlay rule
    (sell a ~5% OTM call against the held shares). Equity-entry, so NO entry_action.

    The overlay is gated against re-firing every manage cycle (bug B2): rules evaluate in
    order, so a ``stop_processing`` guard rule ahead of it — the codebase's negation idiom
    (test_files/setup_option_rulesets.py; rules_documentation.py: "require NOT
    has_covered_call before sell_covered_call") — halts the ruleset whenever a covered call
    is ALREADY open, and ``cc_sell`` only fires while the held shares have no overlay.

    The pair is SPLICED into the exit list by ``_insert_option_overlay`` (after the closes,
    before the stop adjusts) rather than appended — appended, it sat behind S2's
    always-matching floor stop and could never fire at all (OPT-B1)."""
    from app.models.strategy import Strategy  # noqa: F401 — keep import parity with siblings
    s = _with_round_lot_entry(_build_strategy_S2(kind))  # equity entry in 100-share lots
    # Design section 6: the gate decides when to START the stock-plus-option strategy, so it
    # goes on the STOCK entry -- never on the overlay rule, which must stay free to write the
    # call / buy the put against shares that are already held.
    s = _append_market_condition_gates(s, kind)
    s.exit_rules = _insert_option_overlay(
        s.exit_rules,
        {"id": "cc_guard",
         "conditions": {"type": "AND", "conditions": [
             {"id": "cc_guard_has_cc", "field": "has_covered_call"}]},
         "actions": [{"action_type": "stop_processing"}],
         "continue_processing": False},
        {"id": "cc_sell",
         "conditions": {"type": "AND", "conditions": [{"id": "cc_hold", "field": "has_position"}]},
         "actions": [_option_overlay_action(
             "sell_covered_call", strike_param=5.0,
             strike_min=2.0, strike_max=12.0, strike_step=2.0)],
         # Writing the call must NOT consume the bar's single first-match slot: the exit
         # rules behind it (the break-even lock, the floor stop) still have to run.
         "continue_processing": True})
    s.exit_rules = _prepend_covered_call_exit(kind, s.exit_rules)
    return s


def _build_strategy_wheel(kind: str):
    """O_WHEEL — sell a cash-secured put; when it is ASSIGNED, write calls against the shares.

    A composition of two existing builders, not new machinery: ``O_CSP``'s pure-option entry
    rule plus ``O_CC``'s guard/overlay pair, with ONE deliberate change — the overlay is gated
    on ``has_assigned_shares`` rather than ``has_position``.

    That gate IS the wheel. ``has_position`` would write calls against any stock the expert
    happens to hold, including shares bought outright by some other rule; ``has_assigned_shares``
    writes them only against shares this strategy's own put delivered. The condition exists and
    is covered as a rule trigger by tests/test_wheel_assignment_order.py.

    THE ENTRY IS O_CSP'S, IDS INCLUDED (``o_csp-entry``, ``o_csp-signal``, ...). Deliberate: it
    is literally the same entry, so an O_CSP job and an O_WHEEL job produce IDENTICAL entry gene
    keys and a stage-1 O_CSP winner can be encoded into an O_WHEEL space without
    ``encode_params`` dropping anything. Only the exit list differs.

    SPLICED, never appended (OPT-B1). An overlay appended after an always-matching rule can
    never fire, and the GA cannot route around one that declares no toggle gene. That defect is
    why O_CC and O_PP — opposite strategies — once produced byte-identical top-5 results with
    zero trades carrying a contract symbol. Here the splice is ``anchor="front"``: the
    pure-option exit list has no ``adjust_*`` rule to sit in front of, and ``opt_tp`` /
    ``opt_time`` can match on an assigned-stock position and shadow the overlay. See
    ``_insert_option_overlay``.

    NOT round-lot constrained, unlike O_CC/O_PP: the shares arrive from assignment in exact
    100-share lots by construction, so there is no odd-lot entry to floor.

    THE ENGINE PRECONDITION, and how it is met. Until 2026-08-27 this builder REFUSED to run:
    ``BacktestAccount.settle_single_leg_expiry`` physically assigns every ITM short option and
    then scheduled the resulting stock for FULL liquidation at the next bar's open
    (``process_pending_assignment_liquidations``, the "no orphaned stock" policy) — and
    ``daily_engine`` runs the MANAGE pass (step 3) BEFORE that liquidation (step 4a-pre), so the
    overlay wrote a call against the assigned shares and the liquidation sold them out from
    under it on the same bar. Every wheel position the engine opened was a NAKED SHORT CALL.

    Plan Task 10 fixed that with the ``hold_assigned_stock`` account setting (DEFAULT OFF, so no
    existing option run moved). O_WHEEL is the one kind in ``_HOLDS_ASSIGNED_STOCK``, which is
    what puts the setting into its run config — see ``_hold_assigned_stock``. That wiring is not
    optional decoration: without it this strategy silently becomes a naked-call grid again, so
    ``test_option_grid_foundations.py`` asserts the run config carries it.

    KNOWN LIMIT of the composition: with the shares held, the only thing that CLOSES them is the
    covered call finishing ITM (the assignment delivers them). The exit list is all
    ``close_option`` and ``cc_guard`` halts the chain while a call is open, so a call that keeps
    expiring worthless leaves the stock held to the end of the run (reported ``open_at_end``).
    That is the wheel's real shape, not a defect of this builder — but it means an O_WHEEL run's
    capital efficiency depends on the strike gene, and it is pinned in
    ``tests/backtest/test_wheel_assignment.py``.
    """
    s = _build_strategy_option("O_CSP")
    s.name = kind
    # The entry rule is the CSP's verbatim, market leaves included -- re-prefix them so the
    # wheel searches its OWN regime genes (design section 5).
    s = _rename_market_condition_gates(s, "o_csp", "o_wheel")
    s.exit_rules = _insert_option_overlay(
        s.exit_rules,
        {"id": "cc_guard",
         "conditions": {"type": "AND", "conditions": [
             {"id": "cc_guard_has_cc", "field": "has_covered_call"}]},
         "actions": [{"action_type": "stop_processing"}],
         "continue_processing": False},
        {"id": "cc_sell",
         "conditions": {"type": "AND", "conditions": [
             {"id": "cc_assigned", "field": "has_assigned_shares"}]},
         "actions": [_option_overlay_action(
             "sell_covered_call", strike_param=5.0,
             strike_min=2.0, strike_max=12.0, strike_step=2.0)],
         # See O_CC's cc_sell: writing the call must not consume the bar's first-match slot.
         "continue_processing": True},
        anchor="front")
    s.exit_rules = _prepend_covered_call_exit(kind, s.exit_rules)
    s.exit_rules = _insert_wheel_stock_guard(s.exit_rules)
    return s


def _insert_wheel_stock_guard(exit_rules):
    """Halt the wheel's ruleset once the position is ASSIGNED STOCK, after the overlay pair.

    THE DEFECT THIS CLOSES (M7). ``O_WHEEL`` is one ruleset over a position that changes
    identity halfway through, and both runtimes evaluate it once per SYMBOL against the
    OLDEST entry order -- the put while the put is open, the STOCK once it has been assigned.
    The five exits inherited from ``O_CSP`` were written for the put, and three of them do not
    notice the swap: ``opt_tp`` and ``opt_sl`` re-anchor onto the assigned STOCK's P&L
    (``TradeConditions._get_pnl_for_condition`` falls through to equity pricing for a
    non-option order) and ``opt_time`` onto the stock transaction's ``open_date``. Each then
    FIRES -- against the wrong subject, on a threshold authored for a short put's credit --
    and its ``close_option`` resolves nothing, because there is no option on the evaluated
    transaction. It still consumes the bar's first-match slot on the way past. ``opt_dte`` and
    ``opt_sl_ml`` are inert there, but only by accident: one finds no option legs, the other
    no persisted ``max_loss_per_contract``.

    So the guard makes all five INERT BY CONSTRUCTION in the stock phase rather than
    evaluated-and-unmeasurable. It is the codebase's NOT idiom, the same shape as ``cc_guard``,
    reading the same condition ``cc_sell`` already uses.

    PLACEMENT is the whole design. AFTER ``cc_sell``, so the covered call is still written
    against the assigned shares; BEFORE the inherited closes, so none of them is ever reached
    with the stock as its subject. ``cc_dte`` sits ahead of both guards, so the written call's
    own exit keeps working -- it is repository-resolved and names its subject.

    NO ``toggle_optimize``, exactly as ``cc_guard`` carries none: a protection the GA can
    switch off is not a protection, and the shadow it prevents would be unconditional in half
    the population. This therefore adds no gene.

    The written call is NOT abandoned by the halt: ``cc_dte`` runs before it, and the shares
    themselves have no exit in this ruleset either way -- that is the wheel's documented shape
    (``_build_strategy_wheel``'s KNOWN LIMIT), not something this guard introduces.
    """
    from ba2_common.core.rule_models import trade_rules_from_legacy

    rules = list(exit_rules or [])
    # ALWAYS converted, not conditionally: the one caller is ``_build_strategy_wheel``, whose
    # list has been through ``trade_rules_from_legacy`` twice by now (``_build_strategy_option``
    # builds it, ``_prepend_covered_call_exit`` re-converts what it adds). A legacy-shaped row
    # spliced into that list keeps a top-level ``action_type`` with an EMPTY ``actions`` list,
    # and the shared exporter reads ``actions`` -- so the guard would export with no action at
    # all and halt nothing. A conditional here would only hide that.
    guard = trade_rules_from_legacy(exit_conditions=[
        {"id": "wheel_stock_guard",
         "conditions": {"type": "AND", "conditions": [
             {"id": "wheel_assigned", "field": "has_assigned_shares"}]},
         "actions": [{"action_type": "stop_processing"}],
         "continue_processing": False}])["exit_rules"][0]
    for idx, rule in enumerate(rules):
        if rule.get("id") == "cc_sell":
            return rules[:idx + 1] + [guard] + rules[idx + 1:]
    raise ValueError(
        "_insert_wheel_stock_guard: no cc_sell rule to anchor the stock guard behind; got "
        f"{[r.get('id') for r in rules]}. The guard must sit AFTER the overlay is written "
        "and BEFORE the put-phase closes -- see this function's docstring.")


def _build_strategy_stock(kind: str):
    """O_STK — plain equity long (the S2 baseline)."""
    return _build_strategy_S2(kind)


def _build_strategy_protective_put(kind: str):
    """O_PP — equity entry (the S2 baseline) + a ``buy_protective_put`` OPEN_POSITIONS overlay
    rule (buy a put ~8% OTM against the held shares). Mirrors _build_strategy_covered_call's
    shape exactly, swapping the overlay action; BuyProtectivePutAction sizes off the HELD
    equity quantity (1 contract per 100 shares), not option_sizing. Equity-entry, so NO
    entry_action. The overlay carries the same anti-stacking guard as O_CC (bug B2): a
    ``stop_processing`` guard rule on ``has_protective_put`` (a dedicated condition —
    TradeConditions.py ``HasProtectivePutCondition``) ahead of the overlay halts the ruleset
    once a protective put is already open. The pair is spliced in by
    ``_insert_option_overlay`` for the same reason O_CC's is (OPT-B1)."""
    from app.models.strategy import Strategy  # noqa: F401 — keep import parity with siblings
    s = _with_round_lot_entry(_build_strategy_S2(kind))  # equity entry in 100-share lots
    # Design section 6: the gate decides when to START the stock-plus-option strategy, so it
    # goes on the STOCK entry -- never on the overlay rule, which must stay free to write the
    # call / buy the put against shares that are already held.
    s = _append_market_condition_gates(s, kind)
    s.exit_rules = _insert_option_overlay(
        s.exit_rules,
        {"id": "pp_guard",
         "conditions": {"type": "AND", "conditions": [
             {"id": "pp_guard_has_pp", "field": "has_protective_put"}]},
         "actions": [{"action_type": "stop_processing"}],
         "continue_processing": False},
        {"id": "pp_buy",
         "conditions": {"type": "AND", "conditions": [{"id": "pp_hold", "field": "has_position"}]},
         "actions": [_option_overlay_action(
             "buy_protective_put", strike_param=8.0,
             strike_min=3.0, strike_max=15.0, strike_step=3.0)],
         # See cc_sell: buying the hedge must not consume the bar's first-match slot.
         "continue_processing": True})
    return s


_STRATEGY_BUILDERS = {
    "S1": _build_strategy_S1,   # (name, expert) — live "high conviction" ruleset + entry TP/SL
                                #                  bracket (target-anchored TP, merged from S4)
    "S2": _build_strategy_S2,   # (name)
    "S3": _build_strategy_S3,   # (name)
    "S4": _build_strategy_S4,   # (name) — structure-native explorer: multi-action trailing tiers
                                #          (SL ratchet + TP extension per tier) + continue_processing
                                #          TP-follow on target raises
    "S5": _build_strategy_S5,   # (name) — S2/S3 hybrid: signal exits + trailing ladder
    "S6": _build_strategy_S6,   # (name) — high-frequency quick-cycle (tight TP/SL AT ENTRY + time exit)
    "S7": _build_strategy_S7,   # (name) — tight refinement around the archived 186% S2-large winner
    "S8": _build_strategy_S8,   # (name) — S6 base + SPY-regime split scope "all" + rsi/spy market exits, all implied
                                #          by the key; REQUIRES --benchmark-regime-gates (see _IMPLIED_RULE_SHAPE)
    "S9": _build_strategy_S9,   # (name) — as S8 with split scope "entry"
    "SQM": _build_strategy_SQM, # (name) — DeterministicScorer only: exploration quality-momentum (stop/target/time exit)
    "MLH": _build_strategy_MLH, # (name) — MLForecast only: hold for a fixed time, no TP (custom-ML fair test)
    "MLF": _build_strategy_MLF, # (name) — MLForecast only: MLH + take-profit at the forecast's own target
    "MLR": _build_strategy_MLR, # (name) — MLForecast only: rotation over the top-N ranked symbols (selection track)
    # Option/equity strategies (dispatch by `kind`, not `name`; see _build_strategy):
    "O_LC": _build_strategy_option, "O_VERT": _build_strategy_option,
    "O_SSTG": _build_strategy_option, "O_SSTD": _build_strategy_option,
    "O_IC": _build_strategy_option, "O_JL": _build_strategy_option,
    "O_BF": _build_strategy_option, "O_RS": _build_strategy_option,
    "O_LP": _build_strategy_option,
    "O_BULLCS": _build_strategy_option, "O_BEARCS": _build_strategy_option,
    "O_BULLPS": _build_strategy_option,
    "O_CSP": _build_strategy_option, "O_STRD": _build_strategy_option,
    "O_STRG": _build_strategy_option,
    # GRID 2 phase 1 (design 2026-08-31 §2) — singles, no umbrella group key.
    # O_LEAP is a GROUP key (call arm + put arm; see _OPTION_GROUPS_ALL["O_LEAP"]). O_LEAPC/
    # O_LEAPP have no row of their own -- they are members only, never independently
    # launchable, exactly like O_CONVEXC/O_CONVEXP.
    "O_LEAP": _build_strategy_option_group,
    "O_ERN": _build_strategy_option,
    "O_CBS": _build_strategy_option, "O_PBS": _build_strategy_option,
    # CONVEX-HARVEST GRID (design 2026-08-31-convex-harvest-grid-design.md, plan Task 13) —
    # separate grid, GROUP builder (call arm + put arm, two toggleable entry rules; see
    # _OPTION_GROUPS_ALL["O_CONVEX"] and the row comments in _OPTION_STRATS). O_CONVEXC/
    # O_CONVEXP are NOT registered here -- they are group members only, never independently
    # launchable (mirrors OS1-OS4's members, which ARE independently launchable because they
    # pre-existed as grid-1 singles; O_CONVEXC/O_CONVEXP have no such standalone history).
    "O_CONVEX": _build_strategy_option_group,
    # O_PMCC joined phase 1 on 2026-09-02 (plan Task 6): the two-expiry lifecycle it was gated
    # behind now exists, so it builds like any other single. O_CAL stays phase 2 — registered so
    # the key is KNOWN to argparse and the operator gets the phase-gate reason instead of
    # argparse's "invalid choice"; its builder refuses (see _PHASE_GATED_OPTION_STRATEGIES).
    "O_PMCC": _build_strategy_option,
    "O_CAL": _build_strategy_phase_gated,
    "O_CC": _build_strategy_covered_call, "O_STK": _build_strategy_stock,
    "O_PP": _build_strategy_protective_put,
    # O_CSP's option entry + O_CC's covered-call overlay, gated on has_assigned_shares.
    "O_WHEEL": _build_strategy_wheel,
    # Grouped option families (one job searches the whole family; see _OPTION_GROUPS):
    "OS1": _build_strategy_option_group, "OS2": _build_strategy_option_group,
    "OS3": _build_strategy_option_group, "OS4": _build_strategy_option_group,
    # Stage-2 STYLE (plan 2026-09-25 Task 7): ONE expert built from a style spec's members
    # (``--style-config F --style NAME``, ``optimize`` only). Spec-driven, so every test that
    # builds "every registered key" with no spec skips ``_SPEC_DRIVEN_STRATEGIES``.
    _STYLE_KEY: _build_strategy_style,
}

# Per-strategy GA population multiplier applied on top of --population in optimize-batch. S1 is the
# richest strategy (live "high conviction" conditions + entry TP/SL bracket + target-anchored TP +
# exit rules => the largest gene space), so it gets a bit more population to search it; unlisted
# strategies use --population unchanged (factor 1.0).
_STRATEGY_POP_FACTOR = {"S1": 1.5}


# CONFIDENCE CEILINGS: the highest `confidence` an expert can ever emit.
#
# The strategy templates (S1-S7) gate on `confidence` with ranges sized for an expert that can
# reach 100. That is true of the analyst-driven experts, but NOT of a scorer whose confidence is a
# bounded function of its own composite: DeterministicScorer computes confidence = 100 * |final|
# where final = tanh(weighted sum / k_compress), and the score was MEASURED to top out at +0.562
# over 5,970 bars. A gate above that can never pass, so the GA spends population on genomes that
# are arithmetically incapable of trading -- `cond:gate_confidence:enabled` was the single
# strongest separator between trading and dead genomes in opt 333 (0.80 in dead vs 0.14 in
# traders). Clamping the RANGE is better than removing the gate: the gate is still useful below
# the ceiling, it just must not exceed it.
_EXPERT_CONFIDENCE_CEILING = {
    "DeterministicScorer": 50.0,   # measured max |final| 0.562 -> 56.2; 50 leaves headroom
    # MLForecast confidence = the probability used, in %: decile models clamp P(up) to [5, 95] (mapping.P_TAIL_CLAMP).
    "MLForecast": 95.0,
}


#: DeterministicScorer's ceiling under ``--search-ds-factor-weights``. The 50.0 above was MEASURED under the default
#: section weights (analyst <= 0.4 and a blended technical section), where the sections rarely agree. The dsfw gene
#: space reaches combinations the measurement never saw (w_analyst up to 0.8, a targets-only analyst leg, a single
#: technical component), so the measurement no longer bounds it. What does: confidence = 100 * |final|,
#: final = tanh(raw / k_compress) * m with m <= 1 and raw a weighted AVERAGE of section scores in [-1, 1], hence
#: |raw| <= 1 and |final| <= tanh(1 / k_compress). With ``DEF_K_COMPRESS`` = 0.6 (not a gene) that is
#: tanh(1.667) = 0.9311 -> 93.1, floored to 93.0. This is the supremum, not an observed maximum (not measured on
#: cached data); a gate between the observed maximum and 93 may be hard to pass, but none is arithmetically
#: impossible, which is all the clamp exists to guarantee. A test recomputes the number from combine.py.
_DS_FACTOR_CONFIDENCE_CEILING = 93.0


def _confidence_ceiling_for(expert: str):
    """The confidence ceiling of ``expert`` for the job being built (flag-off: ``_EXPERT_CONFIDENCE_CEILING``).

    ``--pin-ds-score-weights`` takes the theoretical bound too: the 50.0 was measured under the DEFAULT weights, and
    the pin (three correlated legs, no value/growth/RSI dilution) is a weighting that measurement never saw."""
    if (_SEARCH_DS_FACTOR_WEIGHTS or _PIN_DS_SCORE_WEIGHTS) and expert == _DS_FACTOR_EXPERT:
        return _DS_FACTOR_CONFIDENCE_CEILING
    return _EXPERT_CONFIDENCE_CEILING.get(expert)


def _clamp_confidence_genes(strat, expert: str):
    """Cap every `confidence` condition's value/range at the expert's reachable ceiling."""
    ceiling = _confidence_ceiling_for(expert)
    if ceiling is None or strat is None:
        return strat

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        if node.get("field") == "confidence":
            for k in ("value", "value_min", "value_max"):
                v = node.get(k)
                if isinstance(v, (int, float)) and v > ceiling:
                    node[k] = ceiling
            # a collapsed range (min == max) would make the gene a constant; drop the step so
            # the param space treats it as fixed rather than emitting a zero-width sweep
            if node.get("value_min") is not None and node.get("value_min") == node.get("value_max"):
                node.pop("optimize", None)
        for v in node.values():
            walk(v)

    for attr in ("entry_rules", "exit_rules"):
        walk(getattr(strat, attr, None))
    return strat


def _build_strategy(kind: str, name: str, expert: str, *, neutral_entry_mode="legacy", command: str = "optimize"):
    """Dispatch to the right strategy builder.

    Every S-strategy is EXPERT-AGNOSTIC (2026-08-17): S1 used to load a per-expert live/default
    JSON and died for any expert without one; it now builds from the same kind of code template as
    S2-S7, with the expert contributing its own default settings. The only expert-specific step
    left is clamping confidence gates to what the expert can actually emit."""
    _check_implied_strategy_flags(kind, command)          # S8/S9: needs the SPY gates, no contradicting split scope
    if kind == "S1":
        strat = _STRATEGY_BUILDERS[kind](name, expert)
    elif kind in _OPTION_STRATEGY_KEYS:
        strat = _STRATEGY_BUILDERS[kind](kind)
    else:
        builder = _STRATEGY_BUILDERS.get(kind)
        if builder is None:
            sys.exit(f"optimize: unknown strategy {kind!r}; have {sorted(_STRATEGY_BUILDERS)}")
        if kind == "S5" and _SEARCH_EXPLORATION_RANGES and expert == "FMPEarningsDrift":
            strat = builder(name, time_exit=True)       # goal2027 2.9: S5 gains a toggleable time exit
        else:
            strat = builder(name)
    if _SEARCH_EXPLORATION_RANGES:
        strat = _apply_exploration_time_exit_range(strat, kind, expert)
    if kind in _EQUITY_MARKET_CONDITION_STRATEGIES:
        # Equity market-condition gates/exits (design 2026-09-15 Task 11, lifted 2026-09-29):
        # a no-op with the profile off / no --market-exit, so every existing S1-S7 command stays
        # byte-identical. The option builders attach their own leaves internally (_option_entry_
        # rule, _append_market_condition_gates called from the O_CC/O_PP/O_WHEEL builders); S1-S7
        # attach here, once, generically, since every one of them returns a plain Strategy with no
        # further per-kind splicing to interact with.
        strat = _append_equity_market_condition_gates(strat, kind)
        strat = _append_equity_benchmark_regime_gates(strat, kind)   # goal2027 2.3; no-op flag off
        strat = _append_equity_pullback_gates(strat, kind)           # goal2027 part 3; no-op flag off
        strat = _append_equity_regime_split(strat, kind)             # --regime-split-entry; no-op flag off
        strat = _append_equity_market_exit_rules(strat, kind)
    if neutral_entry_mode != "legacy":
        _configure_neutral_entry(strat, kind, neutral_entry_mode)
    return _clamp_confidence_genes(strat, expert)


def _directional_leaf(kind):
    """The fixed (gene-less) ``rec_direction != 0`` leaf: the recommendation is not HOLD."""
    return {"id": f"{kind.lower()}-directional", "field": "rec_direction",
            "op": "!=", "value": 0}


def _append_directional_leaf(strategy, kind):
    """Append the fixed non-HOLD leaf to each entry rule's root AND list (in place)."""
    for rule in strategy.entry_rules:
        root = rule["conditions"]
        if root.get("type") != "AND":
            raise ValueError(f"{kind}: entry rule {rule.get('id')!r} root is not an AND, so "
                             f"the fixed directional leaf cannot be appended")
        root["conditions"].append(_directional_leaf(kind))


def _configure_neutral_entry(strategy, kind, mode):
    """Fixed or joint HOLD/low-confidence experiments; never an impossible AND."""
    if kind not in _NEUTRAL_ENTRY_MEMBERS or mode not in ("hold", "low_confidence", "joint"):
        raise ValueError("--neutral-entry-mode requires O_STRD, O_STRG or O_IC")
    if _OPTION_GATES_OFF:
        raise ValueError("--neutral-entry-mode cannot be combined with --gates-off")
    if mode == "joint":
        # Two ordinary rules with the existing rule-enabled genes. No new
        # expert mode, condition class or decoder behavior is needed.
        from copy import deepcopy
        rules = []
        for arm in ("hold", "low_confidence"):
            branch = deepcopy(strategy)
            _configure_neutral_entry(branch, kind, arm)
            for rule in branch.entry_rules:
                rule["id"] += "-" + arm
                rule["name"] += "-" + arm
                rule["toggle_optimize"] = True
                rule["toggleOptimize"] = True
                rules.append(rule)
        strategy.entry_rules = rules
        return
    m = kind.lower()
    for rule in strategy.entry_rules:
        leaves = rule["conditions"]["conditions"]
        if mode == "low_confidence":
            # Confidence alone also accepts HOLD. Make the directional arm explicit
            # using the existing condition, rather than filtering expert outputs.
            leaves.append(_directional_leaf(kind))
        if mode == "hold":
            # HOLD has no directional price target. Requiring expected_profit > N
            # would silently make this arm untradeable even after admitting HOLD.
            leaves = [c for c in leaves if c["id"] not in
                      (f"{m}-low_confidence", f"{m}-exp_profit")]
            for c in leaves:
                if c["id"] == f"{m}-signal":
                    c["toggle_optimize"] = False
                    c["toggleOptimize"] = False
        else:
            leaves = [c for c in leaves if c["id"] != f"{m}-signal"]
            for c in leaves:
                if c["id"] == f"{m}-low_confidence":
                    c["toggle_optimize"] = False
                    c["toggleOptimize"] = False
        rule["conditions"]["conditions"] = leaves


def _style_effective_neutral_mode(strategy_key, mode):
    """The mode ``_apply_neutral_entry_setting`` sees: a style's members own it (spec), so the
    run-level flag is on iff any member is non-legacy."""
    if strategy_key == _STYLE_KEY:
        if mode != "legacy":
            raise ValueError(f"--neutral-entry-mode cannot be combined with --strategy "
                             f"{_STYLE_KEY}: the style spec owns it (member 'neutral_entry_mode')")
        return "joint" if _style_has_non_legacy_neutral(_STYLE_ACTIVE) else "legacy"
    return mode


def _apply_neutral_entry_setting(backtest_block, mode):
    if mode != "legacy":
        for expert in backtest_block["experts"]:
            # Admission only, fixed for the experiment. The rules choose signals.
            expert["settings"]["evaluate_entry_rules_on_hold"] = True


def _resolve_style_args(args, spec: dict, command: str) -> "dict | None":
    """``--style-config FILE --style NAME`` -> the loaded style for ``--strategy O_STYLE``, or
    None for every other key. Refused by name: either flag without O_STYLE, O_STYLE without
    both, O_STYLE with a bypass expert (it ignores --strategy), and any spec the loader refuses."""
    path, name = getattr(args, "style_config", None), getattr(args, "style", None)
    if args.strategy != _STYLE_KEY:
        if path is not None or name is not None:
            sys.exit(f"{command}: --style-config/--style apply only with --strategy "
                     f"{_STYLE_KEY}, got --strategy {args.strategy}")
        return None
    if path is None or name is None:
        sys.exit(f"{command}: --strategy {_STYLE_KEY} needs both --style-config FILE and "
                 f"--style NAME (the style spec it builds)")
    if spec.get("bypass"):
        sys.exit(f"{command}: expert {args.expert!r} is a bypass expert and ignores --strategy; "
                 f"a style job needs a ruleset expert")
    try:
        return _load_style_spec(path, name)
    except ValueError as e:
        sys.exit(f"{command}: {e}")
def _resolve_chain_seed_source(db, name: str, warm_start_from) -> int:
    """``--chain-seed-from NAME`` -> the id of the ONE completed optimization of that name.

    Walk-forward chain seeding (docs/plans/2026-10-25-goal2027-walk-forward-plan.md): the handler
    reads that row's stored final population. Refused here, before any row is created, when the
    name is unknown, ambiguous or not completed, or when --warm-start-from is also given.
    """
    from app.models.strategy_optimization import StrategyOptimization
    if warm_start_from is not None:
        sys.exit("optimize: --chain-seed-from and --warm-start-from are mutually exclusive")
    rows = db.query(StrategyOptimization.id, StrategyOptimization.status).filter(
        StrategyOptimization.name == name).order_by(StrategyOptimization.id).all()
    if not rows:
        sys.exit(f"optimize: --chain-seed-from {name!r}: no optimization has that name")
    if len(rows) > 1:
        sys.exit(f"optimize: --chain-seed-from {name!r}: {len(rows)} optimizations share that name "
                 f"({', '.join(f'id={i} {st}' for i, st in rows)}). Seed from the completed one "
                 f"by giving up the others with `ba2-test abandon-interrupted --id <id> --reason "
                 f"'...'` (each COSTS that row's finished trials; its checkpoint is retired, payload "
                 f"kept), or retrain the source under a new name")
    if rows[0][1] != "completed":
        sys.exit(f"optimize: --chain-seed-from {name!r}: optimization {rows[0][0]} is "
                 f"{rows[0][1]!r}, not completed")
    return int(rows[0][0])


def _style_owned_gene_keys(strat, space: dict) -> dict:
    """``{member: the space keys that member owns}`` for a built style: a ``cond:``/``entry:``/``exit:`` gene
    belongs to the member whose id map has its rule/condition id as a VALUE. ``shared-*`` conditions (one gene
    for every member) and the ``optsel``/``model``/``schedule``/``screener``/``market`` genes are shared and in
    nobody's list."""
    maps = strat.style_id_maps
    owner: dict = {}
    for member, mp in maps.items():
        for table in ("entry_rules", "exit_rules", "entry_conds", "exit_conds"):
            for new in mp[table].values():
                if new.startswith(_STYLE_SHARED_LEAF_PREFIX):
                    continue
                if owner.setdefault(new, member) != member:
                    raise ValueError(f"id {new!r} belongs to both {owner[new]} and {member}")
    keys: dict = {m: [] for m in maps}
    for k in space:
        ns, _, rest = k.partition(":")
        if ns in ("cond", "entry", "exit"):
            ident = rest.partition(":")[0]
            if ident in owner:
                keys[owner[ident]].append(k)
    return keys


def _load_seed_bundle(path: str, style_name: str) -> "tuple[dict, str]":
    """The bundle file and the sha256 of its bytes; refused (SystemExit) when unreadable, malformed or built for
    another style."""
    import hashlib
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        bundle = json.loads(raw)
    except (OSError, ValueError) as e:
        sys.exit(f"optimize: --seed-population {path}: cannot read the bundle: {e}")
    if not isinstance(bundle, dict) or not isinstance(bundle.get("individuals"), list) or not bundle["individuals"]:
        sys.exit(f"optimize: --seed-population {path}: not a seed bundle (no 'individuals')")
    if bundle.get("style") != style_name:
        sys.exit(f"optimize: --seed-population {path}: the bundle was built for style "
                 f"{bundle.get('style')!r}, this job is --style {style_name!r}")
    return bundle, hashlib.sha256(raw).hexdigest()


def _screener_seed_fill(space: dict, bundle_fill: "dict | None" = None) -> "tuple[dict, list]":
    """``(fill, notes)``: the fill dict for ``assemble_individual`` = the BUNDLE's own ``fill`` patterns first (they win,
    ``from_fill`` takes the first match) followed by ``{screener:<gene>: loosest value}`` for every screener gene of the
    space that no bundle pattern covers.  Needed because stage-1 seeds carry no screener gene (backtested on a fixed
    list; ``_style_translate_key`` refuses a member's own screener gene since screener genes are run-level), so a
    ``--screener`` style job would otherwise refuse every seed.

    LOOSEST screen of each declared range, so a seed starts as near as the screen allows to the fixed-list behaviour it
    was selected on and the GA moves from there:
      * lower-bound filters (market_cap_min, relative_volume_min, price_drop_pct, price_min ...) and the on/off flag
        (weinstein_stage2_only): the range minimum, or 0 (= filter off) when the range reaches 0.  A lower-bound range
        whose minimum is > 0 cannot switch the filter off: the minimum is taken and a NOTE says so;
      * upper-bound filters (market_cap_max, price_max, volume_max, float_max): the range maximum, or 0 (= no ceiling)
        when the range reaches 0;
      * window selector (price_drop_days): the range minimum (inert while price_drop_pct is 0);
      * max_stocks: the range maximum (the largest cut).
      * sort_metric (categorical): market_cap (no loosest ordering exists; today's fixed behaviour; a bundle fill overrides);
    Any other categorical gene, an ordering gene other than max_stocks, a gene with no declared role or a
    malformed range refuses, naming the gene: never a guess, never a KeyError."""
    from fnmatch import fnmatch
    from ba2_providers.screener import universe_superset as _usr
    bundle_fill = dict(bundle_fill or {})
    seed: dict = {}
    notes: list = []
    for key, cfg in space.items():
        if not key.startswith("screener:") or any(fnmatch(key, pat) for pat in bundle_fill):
            continue
        gene = key[len("screener:"):]
        full = gene if gene.startswith("screener_") else f"screener_{gene}"
        ref = (f"optimize: seed bundle refused: screener gene {key!r} has no loosest-value rule for a seed fill "
               f"({{why}}); state it in the bundle's fill")
        if full == "screener_sort_metric":
            # An ORDERING has no "loosest" value; the sensible default is today's fixed behaviour, market_cap.  Stated here, not
            # guessed: a bundle's own fill (checked above) still wins.
            if not isinstance(cfg, dict) or "market_cap" not in (cfg.get("choices") or ()):
                raise SystemExit(ref.format(why="a sort gene without market_cap among its choices"))
            seed[key] = "market_cap"
            notes.append(f"{key}: an ordering has no loosest value; seeds start at market_cap (today's fixed behaviour)")
            continue
        if not isinstance(cfg, dict) or cfg.get("type") == "choice" or cfg.get("min") is None or cfg.get("max") is None:
            raise SystemExit(ref.format(why="categorical or without a numeric min/max range"))
        lo, hi = cfg["min"], cfg["max"]
        if full in _usr._LOWER or full in _usr._FLAG:
            seed[key] = 0 if lo <= 0 else lo
            if lo > 0 and full in _usr._LOWER and full != "screener_market_cap_min":
                notes.append(f"{key}: range minimum {lo} > 0, so the filter cannot be switched off; seeds start at {lo}")
        elif full in _usr._SELECTOR:
            seed[key] = lo
        elif full in _usr._UPPER:
            seed[key] = 0 if lo <= 0 else hi
        elif full == "screener_max_stocks":
            seed[key] = hi
        else:
            raise SystemExit(ref.format(why="no role in universe_superset"))
    return {**bundle_fill, **seed}, notes


def _iv_seed_fill(space: dict, fill: dict) -> dict:
    """``fill`` + ``{<iv gate gene>: gate OFF / authored threshold}`` for every iv-v1 gate gene of the space that no
    ``fill`` pattern covers (``from_fill`` takes the first match, so the bundle's own patterns win).

    Needed because no stage-1 seed carries an iv-v1 gene (the profile came later and the sources ran on ThetaData), and
    ``assemble_individual`` refuses a SEEDED member's gene that neither its contribution nor a fill pattern answers: an
    ``iv-v1`` style job (``option_style_job.sh``, Alpha Vantage store) would refuse every bundle whose policy has no
    ``cond:*-market-*`` fill (jobPstop, jobAshare, jobNdx, jobCheap). OFF is exactly the gate the source genome was
    selected without; the GA moves from there. A space without iv-v1 genes gets ``fill`` back unchanged."""
    from fnmatch import fnmatch

    from app.services.style_seeding import FILL_AUTHORED
    from ba2_common.core.market_conditions import PROFILES

    shorts = [f.short for f in PROFILES["iv-v1"].fields if f.searched]
    added: dict = {}
    for key, cfg in space.items():
        if not key.startswith("cond:") or not any(f"-market-{s}:" in key for s in shorts):
            continue
        if any(fnmatch(key, pat) for pat in fill):
            continue
        if key.endswith(":mode"):
            if not isinstance(cfg, dict) or "off" not in (cfg.get("choices") or ()):
                raise SystemExit(f"optimize: seed bundle refused: iv-v1 gene {key!r} has no 'off' choice to seed; "
                                 f"state it in the bundle's fill")
            added[key] = "off"
        else:
            added[key] = FILL_AUTHORED
    return {**fill, **added}



def _assemble_genome_seeds(path: str, strat, space: dict, anchor: str, population: int,
                           expert: str) -> "tuple[list, list]":
    """``--seed-genomes``: complete each seed against the job's gene space and strict-check it.

    Per gene: the seed's value, else the strategy template's authored value (cond/entry/exit), else the
    expert's declared default (model:*), else -- screener genes only -- the loosest screen of the range
    (``_screener_seed_fill``). Numeric values are clipped and snapped to the range lattice; a choice value
    that is not one of the choices refuses. Every clip, snap, fill and dropped gene is printed. A gene none
    of those answers refuses the launch (SystemExit), naming the seed and the gene."""
    from app.services.genetic import GeneticOptimizer, snap_to_lattice
    from app.services.strategy_param_space import authored_genome
    from ba2_experts import get_expert_class
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read())
    except (OSError, ValueError) as e:
        sys.exit(f"optimize: --seed-genomes {path}: cannot read: {e}")
    inds = data.get("individuals") if isinstance(data, dict) else None
    if not isinstance(inds, list) or not inds or not all(
            isinstance(i, dict) and isinstance(i.get("genes"), dict) for i in inds):
        sys.exit(f"optimize: --seed-genomes {path}: expected {{'individuals': [{{'genes': {{...}}}}]}}")
    if len(inds) > population:
        sys.exit(f"optimize: --seed-genomes: {len(inds)} seeds exceed --population {population}")
    try:
        authored = authored_genome(strat, space, lattice_anchor=anchor)
    except ValueError as e:
        sys.exit(f"optimize: --seed-genomes refused: authored genome: {e}")
    defs = get_expert_class(expert).get_settings_definitions()
    screener_fill = None
    opt = GeneticOptimizer(param_ranges=space, population_size=population, n_generations=1, lattice_anchor=anchor)
    seeds, provenance = [], []
    for i, ind in enumerate(inds):
        genes, label = ind["genes"], ind.get("label", f"seed{i}")
        notes = {"seed": [], "authored": [], "default": [], "screener_fill": [], "changed": [],
                 "dropped": sorted(k for k in genes if k not in space)}
        out = {}
        for key, cfg in space.items():
            if key in genes:
                v, src = genes[key], "seed"
            elif key in authored:
                v, src = authored[key], "authored"
            elif key.startswith("model:") and key[6:] in defs and defs[key[6:]].get("default") is not None:
                v, src = defs[key[6:]]["default"], "default"
            elif key.startswith("screener:"):
                if screener_fill is None:
                    screener_fill = _screener_seed_fill(space)[0]
                v, src = screener_fill[key], "screener_fill"
            else:
                sys.exit(f"optimize: --seed-genomes refused: seed {label!r}: no value for gene {key!r} "
                         f"(not in the seed, the template or the expert's defaults)")
            if cfg["type"] == "choice":
                if v not in cfg["choices"]:
                    alt = next((c for c in cfg["choices"]
                                if str(c).lower() == str(v).lower()
                                or (isinstance(v, bool) and not isinstance(c, bool)
                                    and isinstance(c, (int, float)) and c == int(v))), None)
                    if alt is None:
                        sys.exit(f"optimize: --seed-genomes refused: seed {label!r}: {key}={v!r} ({src}) is not "
                                 f"one of {cfg['choices']!r}")
                    notes["changed"].append(f"{key}: {v!r} -> {alt!r}")
                    v = alt
            else:
                try:
                    raw = float(v)
                except (TypeError, ValueError):
                    sys.exit(f"optimize: --seed-genomes refused: seed {label!r}: {key}={v!r} ({src}) is not a number")
                snapped = snap_to_lattice(min(max(raw, cfg["min"]), cfg["max"]), cfg, anchor)
                snapped = int(round(snapped)) if cfg["type"] == "int" else float(snapped)
                if abs(snapped - raw) > 1e-9 * max(1.0, abs(raw)):
                    notes["changed"].append(f"{key}: {raw!r} -> {snapped!r} (range {cfg['min']}..{cfg['max']} "
                                            f"step {cfg.get('step')})")
                v = snapped
            out[key] = v
            notes[src].append(key)
        try:
            opt.encode_params_strict(out)
        except ValueError as e:
            sys.exit(f"optimize: --seed-genomes refused: seed {label!r}: {e}")
        print(f"optimize: seed {label!r}: {len(notes['seed'])} genes from the seed, {len(notes['authored'])} authored, "
              f"{len(notes['default'])} expert defaults, {len(notes['screener_fill'])} screener fills; "
              f"{len(notes['changed'])} clipped/snapped; {len(notes['dropped'])} seed genes not in this space",
              flush=True)
        for c in notes["changed"]:
            print(f"optimize:   changed {c}", flush=True)
        for k in notes["dropped"]:
            print(f"optimize:   dropped (not in this job's space) {k}={genes[k]!r}", flush=True)
        for k in notes["default"] + notes["screener_fill"]:
            print(f"optimize:   filled {k}={out[k]!r}", flush=True)
        seeds.append(out)
        provenance.append({"label": label, "source": path, "from_seed": len(notes["seed"]),
                           "authored": len(notes["authored"]), "default": notes["default"],
                           "screener_fill": notes["screener_fill"], "changed": notes["changed"],
                           "dropped": notes["dropped"]})
    print(f"optimize: --seed-genomes: {len(seeds)} seed(s) accepted; {population - len(seeds)} random individuals",
          flush=True)
    return seeds, provenance


def _assemble_seed_population(bundle: dict, strat, space: dict, anchor: str, population: int) -> "tuple[list, list]":
    """-> ``(seed gene dicts, provenance list)`` for a bundle against the job's own gene space; every
    refusal is a ``SystemExit`` naming the seed (and the gene, where there is one). Each assembled
    genome is also checked with the optimizer's ``encode_params_strict`` -- exactly what the handler
    will do at generation 0, so a seed that passes here cannot fail the job there."""
    from app.services.genetic import GeneticOptimizer
    from app.services.strategy_param_space import authored_genome
    from app.services.style_seeding import SeedRefused, assemble_individual

    inds = bundle["individuals"]
    if len(inds) > population:
        sys.exit(f"optimize: seed bundle refused: {len(inds)} seeds exceed --population {population}")
    try:
        member_keys = _style_owned_gene_keys(strat, space)
        authored = authored_genome(strat, space, lattice_anchor=anchor)
    except ValueError as e:
        sys.exit(f"optimize: seed bundle refused: authored genome: {e}")
    opt = GeneticOptimizer(param_ranges=space, population_size=population, n_generations=1,
                           lattice_anchor=anchor)
    seed_fill, fill_notes = _screener_seed_fill(space, bundle.get("fill"))
    n_fill = len(seed_fill)
    seed_fill = _iv_seed_fill(space, seed_fill)
    if len(seed_fill) > n_fill:
        print(f"optimize: seed iv-v1 fill: {len(seed_fill) - n_fill} iv gate gene(s) the seeds do not carry start OFF "
              f"(mode) at their authored threshold (value)", flush=True)
    if any(k.startswith("screener:") for k in space):
        print("optimize: seed screener fill (loosest screen of the declared ranges, for genes the seeds do not carry): "
              + json.dumps({k: v for k, v in seed_fill.items() if k.startswith("screener:") and k not in (bundle.get("fill") or {})},
                           sort_keys=True), flush=True)
        for note in fill_notes:
            print(f"optimize: seed screener fill NOTE: {note}", flush=True)
    seeds, provenance = [], []
    dropped_dead: dict = {}
    dropped_mandatory: dict = {}
    for i, ind in enumerate(inds):
        contributions = []
        for c in ind["contributions"]:
            member = c["member"]
            if member not in strat.style_id_maps:
                sys.exit(f"optimize: seed bundle refused: seed #{i}: {member!r} is not a member of the style "
                         f"({sorted(strat.style_id_maps)})")
            # A stage-1 source still carries the genes pinned dead for a style job (_STYLE_DEAD_GENES):
            # they are not in the style's space, so they are dropped HERE, by name, and reported.
            dead = sorted(g for g in c["genes"] if g not in space and g in _style_dead_gene_keys())
            if dead:
                dropped_dead.setdefault(i, []).extend(f"{member}:{g}" for g in dead)
            # A MANDATORY rule of the member has no on/off gene in the style: the source's toggle for it is
            # retired HERE, by name. ON (1) is exactly what the style does, so it is dropped and reported; OFF
            # (0) would seed a threshold for a rule the style never lets switch off, so it is refused (fold it
            # in the bundle's policy: a ``mandatory`` entry on the contribution).
            retired = {}
            for ns, table in (("exit", strat.style_mandatory_exits), ("entry", strat.style_mandatory_entries)):
                for rid in (table[member] if member in table else ()):
                    retired[f"{ns}:{rid}:enabled"] = rid
            for g in sorted(g for g in c["genes"] if g in retired):
                if c["genes"][g] != 1:
                    sys.exit(f"optimize: seed bundle refused: seed #{i}: {member}: gene {g!r}="
                             f"{c['genes'][g]!r} switches the member's {retired[g]!r} rule OFF, but this style "
                             f"makes it mandatory (always on); build the bundle with a policy 'mandatory' entry "
                             f"for {g!r} so the other genes describe a rule that is on")
                dropped_mandatory.setdefault(i, []).append(f"{member}:{g}")
            try:
                genes = {_style_translate_key(g, strat.style_id_maps[member], member, space): v
                         for g, v in c["genes"].items() if g not in dead and g not in retired}
            except ValueError as e:
                sys.exit(f"optimize: seed bundle refused: seed #{i}: {e}")
            r = c["resolved"]
            contributions.append({"member": member, "genes": genes,
                                  "label": f"opt {r['opt_id']} {r['pick']}"
                                           + (f" rank {r['rank']}" if r["rank"] else "")})
        try:
            genes, prov = assemble_individual(
                space, authored, member_keys, contributions, shared_from=ind.get("shared_from", 0),
                other_members=ind.get("other_members", "authored"),
                fill=seed_fill,
                out_of_range=bundle.get("out_of_range", "clamp"), lattice_anchor=anchor,
                set_values=ind["set"] if "set" in ind else None)
            opt.encode_params_strict(genes)
        except (SeedRefused, ValueError) as e:
            sys.exit(f"optimize: seed bundle refused: seed #{i}: {e}")
        counts: dict = {}
        for o in prov["origin"].values():
            counts[o.split(":")[0]] = counts.get(o.split(":")[0], 0) + 1
        seeds.append(genes)
        provenance.append({
            "index": i, "shared_from": ind.get("shared_from", 0),
            "other_members": ind.get("other_members", "authored"),
            "contributions": [{"member": c["member"], "resolved": cc["resolved"]}
                              for c, cc in zip(contributions, ind["contributions"])],
            "origin_counts": counts, "clamped": prov["clamped"], "conflicts": prov["conflicts"],
            "fills": sorted(k for k, o in prov["origin"].items() if o == "fill"),
            "dropped_dead": sorted(set(dropped_dead.get(i, []))),
            "dropped_mandatory": sorted(set(dropped_mandatory.get(i, [])))})
    return seeds, provenance


def _print_seed_report(provenance: list, space: dict, anchor: str, fill: dict) -> None:
    nc = sum(len(p["clamped"]) for p in provenance)
    nx = sum(len(p["conflicts"]) for p in provenance)
    nf = sum(len(p["fills"]) for p in provenance)
    print(f"optimize: seed population: {len(provenance)} seeds over {len(space)} genes "
          f"(lattice anchor {anchor!r}); {nc} clamps, {nx} shared-gene conflicts, {nf} filled genes")
    for p in provenance:
        members = ",".join(c["member"] for c in p["contributions"])
        print(f"  seed #{p['index']}: members={members} other_members={p['other_members']} "
              f"clamps={len(p['clamped'])} conflicts={len(p['conflicts'])} fills={len(p['fills'])} "
              f"origins={p['origin_counts']}")
        for c in p["clamped"]:
            print(f"    clamp {c['key']}: {c['from']!r} -> {c['to']!r}")
        for c in p["conflicts"]:
            print(f"    conflict {c['key']}: values {c['values']!r}, used contribution {c['used']}")
    dead = sorted({k.split(":", 1)[1] for p in provenance for k in p["dropped_dead"]})
    if dead:
        print(f"  stage-1 genes dropped (pinned dead for a style job, not in its space): {dead}")
    retired = sorted({k.split(":", 1)[1] for p in provenance for k in p["dropped_mandatory"]})
    if retired:
        print(f"  stage-1 toggles retired (the style makes the rule mandatory, always on; seeded ON): {retired}")
    filled = sorted({k for p in provenance for k in p["fills"]})
    if filled:
        print(f"  filled genes ({len(filled)}), policy fill patterns {json.dumps(fill, sort_keys=True)}:")
        for k in filled:
            print(f"    {k}")


def _cmd_optimize(args) -> int:
    """Create a Strategy + StrategyOptimization and run a joint genetic optimization headless.

    Optimizes the expert's numeric decision settings + the 5 classic-RM params (sizing/stop
    'conditions & actions') + TP/SL, scored by --fitness, with parallel trials and suppressed
    per-trial logging. Persists the best trial as a tagged Backtest (optimization_id) and writes
    the HTML report.
    """
    global _OPTION_MIN_VOLUME, _OPTION_GATES_OFF
    _OPTION_MIN_VOLUME = int(getattr(args, "option_min_volume", _OPTION_MIN_VOLUME_DEFAULT))
    # Read BEFORE _build_strategy below — the option builders consult the module global.
    _OPTION_GATES_OFF = bool(getattr(args, "gates_off", False))
    # Read BEFORE _build_strategy too: the market gates are appended by the same builders.
    _resolve_market_condition_profiles(getattr(args, "market_condition_profile", None), "optimize")
    _resolve_benchmark_regime_gates(getattr(args, "benchmark_regime_gates", False), "optimize")
    _resolve_pullback_gates(getattr(args, "pullback_gates", False), "optimize")
    _resolve_regime_split_entry(getattr(args, "regime_split_entry", None), "optimize")
    _resolve_market_condition_manifests(getattr(args, "market_condition_manifest", None), "optimize")
    _resolve_iv_quality(args)
    _resolve_market_condition_mode(getattr(args, "market_condition_mode", None), "optimize")
    _resolve_market_exit_kinds(getattr(args, "market_exit", None), "optimize")
    _resolve_search_sl_loosen(getattr(args, "search_sl_loosen", False), "optimize")
    _resolve_search_sizing_mode(getattr(args, "search_sizing_mode", False),
                                getattr(args, "sizing_mode", None), "optimize")
    _resolve_search_market_profile(getattr(args, "search_market_profile", False), "optimize")
    _resolve_search_ds_factor_weights(getattr(args, "search_ds_factor_weights", False), "optimize", args.expert)
    _resolve_pin_ds_score_weights(getattr(args, "pin_ds_score_weights", False), "optimize", args.expert)  # AFTER search
    _resolve_search_exploration_ranges(getattr(args, "search_exploration_ranges", False), "optimize", args.expert)
    if getattr(args, "screen_preset", None):
        _screener_launch_inputs(args)       # refuse a bad preset combination up front (before any DB work)
    _screener_universe_restriction(args)    # refuse a restriction flag without --screener / an empty file up front
    from datetime import datetime as _dt
    import app.models  # noqa: F401 — register ORM models
    from app.models.database import SessionLocal, init_db
    from app.models.backtest import Backtest
    from app.models.strategy import Strategy
    from app.models.strategy_optimization import StrategyOptimization
    from app.services.backtest.daily_backtest_handler import derive_warmup_days
    from app.services.strategy_optimization_handler import handle_strategy_optimization

    expert = args.expert
    spec = _EXPERT_OPT.get(expert)
    if spec is None:
        sys.exit(f"ba2-test: optimize not configured for expert {expert!r}; have {sorted(_EXPERT_OPT)}")
    spec = _apply_ml_model_keys(spec, getattr(args, "ml_model_keys", None), expert, "optimize")
    spec = _apply_ml_rank_top_n(spec, getattr(args, "ml_rank_top_n", None), expert, args.strategy, "optimize")
    spec = _apply_ds_score_pin(spec, expert, "optimize")      # flag off: the same spec object
    ml_hold_range = _ml_hold_from_horizon_range(getattr(args, "ml_hold_from_horizon", False),
                                                getattr(args, "ml_model_keys", None), expert, args.strategy, "optimize")
    # BEFORE the fitness checks and the build: both read the style's members.
    global _STYLE_ACTIVE
    _STYLE_ACTIVE = _resolve_style_args(args, spec, "optimize")
    seed_path = getattr(args, "seed_population", None)
    seed_check_only = bool(getattr(args, "seed_check_only", False))
    seed_bundle = seed_sha = None
    seed_genomes_path = getattr(args, "seed_genomes", None)
    if seed_genomes_path:
        if seed_path:
            sys.exit("optimize: --seed-genomes and --seed-population are mutually exclusive")
        if args.strategy == _STYLE_KEY:
            sys.exit(f"optimize: --seed-genomes is for classic strategies; an {_STYLE_KEY} job uses --seed-population")
        if getattr(args, "warm_start_from", None) is not None or getattr(args, "chain_seed_from", None):
            sys.exit("optimize: --seed-genomes is mutually exclusive with --warm-start-from and --chain-seed-from")
    if seed_check_only and not (seed_path or seed_genomes_path):
        sys.exit("optimize: --seed-check-only needs --seed-population BUNDLE or --seed-genomes JSON")
    if seed_path:
        if args.strategy != _STYLE_KEY:
            sys.exit(f"optimize: --seed-population applies only to --strategy {_STYLE_KEY}")
        if getattr(args, "warm_start_from", None) is not None or getattr(args, "chain_seed_from", None):
            sys.exit("optimize: --seed-population is mutually exclusive with --warm-start-from and "
                     "--chain-seed-from")
        seed_bundle, seed_sha = _load_seed_bundle(seed_path, _STYLE_ACTIVE["name"])
    _refuse_unbounded_strategy_request("optimize", [args.strategy])
    _refuse_phase_gated_strategy("optimize", [args.strategy])
    # --rm-toggle-policy (design atr_grid_2027 §3.2). "pinned" (default) is byte-identical to
    # today; "atr-searched" unpins use_atr_stop for this run only, persisted on the run config
    # so every path that rebuilds a trial from it sees the same policy. Resolved and validated
    # BEFORE anything is built: a refusal here must cost nothing.
    rm_toggle_policy = getattr(args, "rm_toggle_policy", "pinned") or "pinned"
    _refuse_atr_policy_without_job_name(rm_toggle_policy, args.name)
    rm_toggles_unpinned = _rm_toggles_unpinned_for_policy(rm_toggle_policy)
    # --decision-times: the decision-time gene. Validated (and every refusal taken) before
    # anything is built; None leaves the run byte-identical to one without the flag.
    decision_times = _resolve_decision_times(
        getattr(args, "decision_times", None), "optimize", interval=getattr(args, "interval", None),
        name=args.name,
        bypass_jobs=([expert] if spec.get("bypass") else []),
        option_jobs=([f"{expert}/{args.strategy}"]
                     if (spec.get("options") or args.strategy in _OPTION_STRATEGY_KEYS
                         or args.strategy in _OPTION_GROUPS_ALL) else []))
    # Pure-option kinds AND options experts (spec key `options` — --strategy is ignored)
    # default to the ~30%/yr goal metric; stock kinds keep sharpe_ratio.
    fitness = _resolve_fitness(args.fitness, args.strategy,
                               "consistent_annual_return" if spec.get("options") else "sharpe_ratio")
    _refuse_convex_fitness_mismatch("optimize", args.strategy, fitness)
    _assert_option_window_excludes_holdout([args.strategy], args.end)
    universe = [s.strip().upper() for s in args.universe.split(",") if s.strip()]
    if not universe:
        sys.exit("ba2-test: --universe must list at least one symbol")
    run_sched = None
    if args.run_schedule == "weekly":
        # --run-schedule-day accepts a comma-separated list (e.g. "monday,thursday") so a
        # signal that decays fast (e.g. FMPEarningsDrift's ~10-day freshness window) can scan
        # more than once/week without going fully daily. A single day still works unchanged.
        sched_days = {d.strip().lower() for d in args.run_schedule_day.split(",") if d.strip()}
        days = {d: (d in sched_days) for d in
                ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}
        # `times` pins the ANALYSIS to the scheduled time-of-day so on a 5min fill clock the
        # expert analyses ONCE/day instead of every intraday bar. FMP bars are stamped in
        # market-local 09:30-15:55 at the START of the bar and the decision price is the close of
        # the latest bar that has ENDED, so the time is DEFAULT_DECISION_TIME (>= first bar + one
        # bar), not the session's first bar: a decision there sees only the PRIOR close.
        from ba2_common.core.knowability import DEFAULT_DECISION_TIME
        run_sched = {"days": days, "times": [DEFAULT_DECISION_TIME]}
    run_sched = _entry_run_schedule(spec, run_sched)
    # Open-positions MANAGEMENT runs DAILY (mirrors live, which schedules open_positions far more
    # often than enter_market): every weekday at the open bar, regardless of the (weekly) entry day.
    # So trailing-SL / close / days_opened exit rules are evaluated each trading day, not weekly.
    manage_sched = _daily_manage_schedule()
    # The OHLCV history source, resolved (and an option job on alpaca refused) before anything is built.
    history_source = _resolve_history_source(args, "optimize", spec, args.strategy)
    estimates_source = _resolve_estimates_source(args, "optimize")

    init_db()

    # ALREADY DONE? SKIP IT.
    #
    # A grid that loops over jobs and calls this command directly had no idempotence
    # of its own, so every restart re-ran the jobs that had already finished. The
    # Senate phase of tools/grid_goal2020_matrix3.sh did exactly that:
    # sen-S1-goal2020-risk_atr completed as optimization 434, again as 442 with the
    # same fitness to fourteen decimal places, and a third copy was a quarter of the
    # way through ~6h of remote work before it was spotted. Nothing deduped it either
    # -- each launch mints a fresh Strategy row -- and a duplicate completed run is
    # indistinguishable from a first one after the fact.
    #
    # The matrix DRIVER has checked this by NAME since it was written
    # (tools/run_screener_capband_matrix.py:_completed_names), which is why phase B
    # never had the problem; and this command's own --sizing-mode help already
    # promises the behaviour ("or the second is SKIPped as an already-completed run"),
    # which until now was true only when the driver happened to be in the middle. The
    # check belongs HERE, where every caller gets it -- a bash loop cannot be given
    # the guard while it is running (see the "NEVER EDIT A RUNNING SHELL SCRIPT"
    # header of grid_goal2020_matrix3.sh), and the next grid to call the launcher
    # directly would have needed its own copy.
    #
    # EXIT 0, deliberately: a skip is not a failure, and a caller that treats a
    # non-zero rc as "the job broke" would turn a correctly-skipped job into a red
    # grid. The line says WHICH optimization already answered, so a skip can be
    # audited rather than taken on trust.
    #
    # --rerun repeats one on purpose (a code change, a reproducibility check). Opt-in,
    # because the accident this prevents is silent and costs hours of cluster time
    # while the inconvenience it causes is one flag.
    _opt_name = args.name or f"opt-{expert}"
    _refuse_reused_timegene_name(_opt_name, decision_times, "optimize",
                                 split=_decision_times_is_split(getattr(args, "decision_times", None)))
    _refuse_reused_history_source_name(_opt_name, history_source, "optimize")
    _refuse_reused_estimates_source_name(_opt_name, estimates_source, "optimize")
    # --resume-interrupted: what to do with the row a KILLED runner left under this name
    # (app.services.optimization_resume). "resume" continues below (identity check + retire
    # before the new row is created), "topn" finishes a cut-off TOP-N persist, "done" is the
    # SKIP below, "none" an ordinary run; anything else is refused before any work.
    _resume_stale = None
    if getattr(args, "resume_interrupted", False):
        if getattr(args, "rerun", False) or getattr(args, "submit", False) or seed_check_only:
            print("optimize: --resume-interrupted cannot be combined with --rerun, --submit or "
                  "--seed-check-only", flush=True)
            return 2
        from app.services import optimization_resume as _R
        _db = SessionLocal()
        try:
            _assessed = _R.assess(_db, _opt_name)
        except _R.ResumeRefused as e:
            print(f"optimize: --resume-interrupted REFUSED: {e}", flush=True)
            return 2
        finally:
            _db.close()
        if _assessed.kind == "topn":
            return _complete_interrupted_topn(_assessed.opt_id, expert, args)
        if _assessed.kind == "resume":
            _resume_stale = _assessed.opt_id
            print(f"optimize: RESUMING interrupted {_opt_name} (optimization #{_resume_stale}: "
                  f"{_assessed.detail})", flush=True)
    if not getattr(args, "rerun", False) and not seed_check_only:
        _db = SessionLocal()
        try:
            _prior = (_db.query(StrategyOptimization)
                      .filter(StrategyOptimization.name == _opt_name,
                              StrategyOptimization.status == "completed")
                      .order_by(StrategyOptimization.id.desc()).first())
            _prior = (_prior.id, _prior.best_fitness) if _prior is not None else None
        finally:
            _db.close()
        if _prior is not None:
            print(f"optimize: SKIP {_opt_name} — already completed as optimization "
                  f"#{_prior[0]} (best fitness {_prior[1]}). Pass --rerun to run it "
                  f"again.", flush=True)
            return 0
    # A launch WITHOUT --resume-interrupted (other grids, a hand launch) never runs beside a
    # non-terminal row of its name: a dead one is CLAIMED and resumed exactly as with the flag
    # (identity check included), a live / paused / unprovable one is refused.
    _supersede = None
    if _resume_stale is None and not seed_check_only and not getattr(args, "resume_interrupted", False):
        from app.services import optimization_resume as _R
        _db = SessionLocal()
        try:
            _gate, _stale = _R.plain_launch_gate(_db, _opt_name)
        except _R.ResumeRefused as e:
            print(f"optimize: REFUSED: {e}", flush=True)
            return 2
        finally:
            _db.close()
        if _gate == "supersede":
            _supersede, _stale = _stale, None
            print(f"optimize: optimization #{_supersede} of {_opt_name} never ran (its launcher "
                  f"died first): the new row supersedes it", flush=True)
        if _stale is not None:
            if getattr(args, "submit", False):
                print(f"optimize: REFUSED: {_opt_name} has an interrupted row (optimization "
                      f"#{_stale}); resume it with `ba2-test optimize` (not --submit: the claim "
                      f"needs the process that runs it) or give it up with {_R.ABANDON_CMD} --id "
                      f"{_stale} --reason '...'.", flush=True)
                return 2
            _resume_stale = _stale
            print(f"optimize: RESUMING interrupted {_opt_name} (optimization #{_stale}; its "
                  f"runner is dead)", flush=True)

    db = SessionLocal()
    try:
        bypass = bool(spec.get("bypass"))
        _refuse_sl_loosen_on_bypass("optimize", args.strategy, bypass)
        _refuse_sizing_gene_unsupported("optimize", args.strategy, bypass)
        _refuse_market_profile_gene_unsupported("optimize", args.strategy, bypass)
        _refuse_ds_only_strategy("optimize", args.strategy, expert)
        _refuse_exploration_ranges_unsupported("optimize", expert, args.strategy)
        _sname = args.name or f"opt-{expert}-{args.strategy}"
        # Bypass experts (FactorRanker) have no S1-S4 variants — they size their own portfolio, so
        # they use the minimal strategy and ignore --strategy. Classic experts build the chosen variant.
        neutral_mode = getattr(args, "neutral_entry_mode", "legacy")
        if args.strategy == _STYLE_KEY and neutral_mode != "legacy":
            sys.exit(f"optimize: --neutral-entry-mode {neutral_mode} cannot be combined with "
                     f"--strategy {_STYLE_KEY}: the style spec owns it (set "
                     f"'neutral_entry_mode' on a member)")
        if bypass and neutral_mode != "legacy":
            raise ValueError("Neutral option entry experiments require a ruleset expert")
        try:
            strat = _build_strategy_minimal(_sname) if bypass else _build_strategy(
                args.strategy, _sname, expert, neutral_entry_mode=neutral_mode)
        except ValueError as e:
            if args.strategy != _STYLE_KEY:
                raise
            # The builder's message names the style and the member (also a PEP-678 note).
            sys.exit(f"optimize: {_refusal_text(e)}")
        strat = _apply_ml_hold_range(strat, ml_hold_range)
        # Pure-option strategies carry a transient `entry_action` (the option ENTRY action config).
        # Capture it BEFORE commit/refresh so a db.refresh (which reloads only mapped columns) can't
        # affect it, then thread it into the run config below so the handler's _build_experts (and
        # the optimization handler's _build_daily_trial_config) seed the enter ruleset with it.
        strat_entry_action = getattr(strat, "entry_action", None)
        if seed_bundle is None and not seed_genomes_path:     # a seeded job writes its Strategy only AFTER the seeds are accepted (below)
            db.add(strat); db.commit(); db.refresh(strat)

        backtest_block = {
            "engine": "daily",
            "enabled_instruments": universe,
            "experts": [{"class": expert, "settings": _new_job_expert_run_settings(
                expert, spec, universe, _sizing_overrides(args),
                strategy_kind=None if bypass else args.strategy,
                rm_toggles_unpinned=rm_toggles_unpinned,
                sizing_mode_searched=_SEARCH_SIZING_MODE)}],
            "start_date": args.start, "end_date": args.end,
            "initial_capital": float(args.initial_capital),
            "account_settings": {
                "starting_cash": float(args.initial_capital),
                "commission_per_trade": float(args.commission),
                "slippage_bps": float(args.slippage),
                "spread_bps": float(getattr(args, "spread_bps", 0.0)),
                # Borrow cost on open short equity positions (see --short-borrow-rate-pa).
                "short_borrow_rate_pa": _short_borrow_account_setting(args),
                # The option spread model + its legacy knobs (plan Part F): see
                # _option_spread_account_settings.
                **_option_spread_account_settings(args),
                # Order-time sizing within the fill-volume cap (Task 11), only when asked.
                **_option_sizing_account_settings(args),
                "fill_model": args.fill_model,
                # RUN-LEVEL, never a gene (see --equity-cap): every individual in the
                # population must face the same capital, or they are scored against
                # different denominators. None = off.
                "equity_cap": getattr(args, "equity_cap", None),
                # PER-STRATEGY (see _hold_assigned_stock): True only for kinds whose own
                # rules manage assigned stock -- the wheel. False everywhere else keeps the
                # no-orphaned-stock liquidation, so every non-wheel run is unchanged. A STYLE
                # adds ``hold_assigned_stock_tags`` (its wheel member's tag) instead of the flag
                # (_hold_assigned_stock_tags); no other run writes that key.
                **_hold_assigned_stock_account_settings(None if bypass else args.strategy),
            },
            "warmup_days": derive_warmup_days([expert]),
            "seed": int(args.seed),
            "subtype": "daily_expert",
            "run_schedule_override": run_sched,
            "manage_schedule_override": manage_sched,
            "execution_interval": args.interval,
            # Which OHLCV history every trial of this job reads (also in the checkpoint fingerprint).
            "ohlcv_history_source": history_source,
            # Where the trials' analyst estimates come from (no default; also in the fingerprint).
            "estimates_source": estimates_source,
            "profit_cap_pct": (float(args.profit_cap_pct) if args.profit_cap_pct else None),
            "profit_share_cap_pct": (float(args.profit_share_cap_pct) if args.profit_share_cap_pct else None),
            "stress_spread_bps": (float(args.stress_spread_bps) if getattr(args, "stress_spread_bps", 0) else 0.0),
            "robust_fitness": bool(getattr(args, "robust_fitness", True)),
            "fitness_trade_scale": bool(getattr(args, "fitness_trade_scale", False)),
            "fitness_trade_scale_cap": (float(args.fitness_trade_scale_cap)
                                        if getattr(args, "fitness_trade_scale_cap", None) else None),
            "fitness_trade_scale_target": (float(args.fitness_trade_scale_target)
                                        if getattr(args, "fitness_trade_scale_target", None) else None),
            "fitness_win_rate_factor": bool(getattr(args, "fitness_win_rate_factor", False)),
            "labels": [t.strip() for t in getattr(args, "labels", "").split(",") if t.strip()],
            "backtest_id": int(_dt.now().timestamp()),
            "name": f"opt-{expert}-trial",
        }
        # Persisted with the run (never an env var) so every consumer of this stored config --
        # GA trials via _build_daily_trial_config, top-N persist, re-runs, robustness variants,
        # tools/recover_missing_topn.py, tools/rerun_dev_deployed_on_worker.py -- sees the same
        # policy. Absent (pinned policy) keeps this block byte-identical to before the policy
        # existed; only written when non-empty.
        if rm_toggles_unpinned:
            backtest_block["rm_toggles_unpinned"] = rm_toggles_unpinned
        # --fr-top-n-below-pool / --no-fr-top-n-below-pool (operator decision 2026-09-29,
        # DEFAULT ON as of the same day -- see the flag's own help). ONLY ever written for a
        # BYPASS expert (FactorRanker) job -- "Non-FactorRanker jobs never get the key" (operator
        # decision): a classic expert's backtest_block never carries this key, whatever the CLI
        # flag says, since the repair is meaningless (and a no-op) outside FactorRanker's
        # top_n/screener_max_stocks settings. Persisted with the run (never an env var) so every
        # consumer of this stored config -- GA trials via _build_daily_trial_config, top-N
        # persist, re-runs, robustness variants, the export/deploy payload -- sees the same
        # repair (or its absence). --no-fr-top-n-below-pool (or a non-bypass expert) leaves the
        # key ABSENT, not False: _build_daily_trial_config and derive_export_payload both read a
        # missing key as off, so a re-run of any FactorRanker row from BEFORE this default
        # existed (goal2020, goal2027atr -atr27-fr/-fr2/-fr3, ...) still decodes byte-identically
        # -- only a NEW run's config is affected by this default.
        if bypass and getattr(args, "fr_top_n_below_pool", True):
            backtest_block["fr_top_n_below_pool"] = True
        # Options experts get the offline options-cache seam (no-op for equity experts).
        _apply_options_seam(spec, backtest_block)
        # WHICH store the run reads, resolved and recorded here rather than left to whatever
        # environment each trial process happens to have. Applies to every run, not just the
        # options-EXPERT ones above: a pure-option STRATEGY (--strategy O_LC) runs a classic
        # expert, so _apply_options_seam is a no-op for it while it is exactly the kind of job
        # that needs the parquet store.
        _apply_options_store(args, backtest_block)
        # GRID 2: the long-dated keys' lower trade-frequency objective (no-op elsewhere).
        _apply_option_trade_floor(None if bypass else args.strategy, backtest_block)
        _apply_neutral_entry_setting(
            backtest_block, _style_effective_neutral_mode(args.strategy, neutral_mode))
        # STAGE 2: the resolved style (content + sha + the path it came from) on the run config.
        # Only style jobs write the key, so every other stored config keeps its shape; the
        # handler carries it into every trial config (_build_daily_trial_config).
        if args.strategy == _STYLE_KEY:
            from copy import deepcopy as _deepcopy
            backtest_block["option_style"] = {**_deepcopy(_STYLE_ACTIVE),
                                              "spec_path": args.style_config}

        # Screener-settings optimization: when --screener, attach a screener_opt block to the
        # backtest config (store + base settings + scan cadence — an OPTIMIZATION config option,
        # default weekly) and merge the screener genes into expert_params (pre-namespaced so the
        # param-space router sends them to the screener namespace). The run-level universe becomes
        # the metric store's FULL symbol union so the engine has OHLCV for any per-day pick.
        screener_genes: dict = {}
        _uncached_exclusions: list = []   # --screener-exclude-uncached: merged into --exclude-symbols below
        if getattr(args, "screener", False):
            if not args.screener_store:
                sys.exit("optimize: --screener requires --screener-store")
            # The launch preparation is ONE function shared with the web API
            # (app.services.backtest.screener_launch): base settings, the daily-panel gate (classic jobs; the bypass
            # expert FactorRanker keeps the weekly store gate), the superset static universe, the hermetic cache
            # check.  Every refusal is a ScreenerLaunchRefused whose CLI text is the historical one.
            from app.services.backtest import screener_launch as _sl
            _sbase, _sopt, _scap = _screener_launch_inputs(args)
            _sreq = _sl.ScreenerLaunchRequest(
                store=args.screener_store, start=args.start, end=args.end, interval=args.interval,
                base_settings=_sbase,
                scr_opt=_sopt, cadence_days=int(args.screener_cadence_days),   # default 7 = weekly
                history_source=history_source,
                bypass=bool(spec.get("bypass")), surface=_sl.CLI,
                cap_band=_scap,
                panel=(os.path.abspath(args.screener_panel) if getattr(args, "screener_panel", None) else None),
                exclude_uncached=bool(getattr(args, "screener_exclude_uncached", False)),
                universe_restriction=_screener_universe_restriction(args),
                universe_allow_uncovered=bool(getattr(args, "screener_universe_allow_uncovered", False)),
                # applied right after the launch (_apply_exclude_symbols): the cache check skips them
                excluded_symbols=_resolve_exclude_symbols_arg(getattr(args, "exclude_symbols", None)))
            try:
                _prep = _sl.prepare_screener_launch(_sreq)
                if getattr(args, "print_universe", False):
                    # DRY RUN for preflights (grid scripts): the job's static universe through the SAME function the
                    # launch uses, and the symbols a launch would refuse on; nothing is submitted.
                    _uncached, enabled = _prep.uncached, _prep.enabled
                    _cov = _coverage_report([x for x in enabled if x not in set(_uncached)], args.interval, args.start, args.end,
                                            history_source)
                    from ba2_providers.screener import intraday_coverage as _icm
                    _cov_probs = _icm.problems(_cov) if _cov else []
                    print("PRINT-UNIVERSE " + json.dumps({"static_universe_size": len(enabled),
                                                          "intraday_missing_coverage_share": (_cov["missing_coverage_share"] if _cov else None),
                                                          "intraday_no_file": (_cov["no_intraday_file"] if _cov else None),
                                                          "universe_restriction": (
                                                              {"symbols": len(_prep.screener_opt["universe_restriction"]["symbols"]),
                                                               "uncovered": _prep.screener_opt["universe_restriction"]["uncovered"],
                                                               "sha256": _prep.screener_opt["universe_restriction"]["sha256"]}
                                                              if "universe_restriction" in _prep.screener_opt else None),
                                                          "uncached": _uncached, "interval": args.interval,
                                                          "rule": _us.RULE_ID,
                                                          "criteria_version": _prep.criteria_version}),
                          flush=True)
                    sys.exit(0 if (not _uncached or getattr(args, "screener_exclude_uncached", False)) and not _cov_probs else 3)
                _launch = _sl.apply_uncached_policy(_prep)
            except _sl.ScreenerLaunchRefused as _e:
                sys.exit(_e.text)
            backtest_block["screener_opt"] = _launch.screener_opt
            if getattr(args, "screen_preset", None):
                backtest_block["screener_opt"]["screen_preset"] = args.screen_preset     # provenance on the run
            if getattr(args, "screener_wheel_genes", False):
                backtest_block["screener_opt"]["gene_profile"] = _us.WHEEL_GENE_PROFILE   # provenance on the run
            backtest_block["enabled_instruments"] = _launch.enabled_instruments
            backtest_block["screener_universe_rule"] = _launch.universe_rule
            _uncached_exclusions = list(_launch.uncached_exclusions)
            universe = _launch.enabled_instruments  # for the progress line / submit description below
            screener_genes = dict(_launch.genes)

        # GATE-ONLY screener (--screener-gate-store): attach the metric store PURELY as a
        # per-bar entry gate (the options grid's max-stock-price cap) — the run universe stays
        # the static --universe and NO screener genes enter the search. The optimization
        # handler reads gate_only to skip its candidate-bound universe restriction.
        _gate_opt = _screener_gate_opt_block(args, args.strategy)
        if _gate_opt:
            backtest_block["screener_opt"] = _gate_opt
            from ba2_providers.screener import metric_store as _gate_ms
            from app.services.backtest.history_source import load_job_store as _load_job_store_g
            _gate_df = _load_job_store_g(_gate_opt["store"], {"ohlcv_history_source": history_source})
            if _gate_df.empty:
                sys.exit(f"optimize: --screener-gate-store {_gate_opt['store']!r} has no symbols")
            # Coverage guard: a symbol with no store row can NEVER pass the per-bar gate, so a
            # store that doesn't cover the static universe silently starves those names. Warn
            # loud instead of trading a quietly-shrunk universe.
            _covered = set(_gate_df["symbol"].unique())
            _static = list(backtest_block["enabled_instruments"])
            _uncovered = [s for s in _static if s not in _covered]
            if len(_uncovered) > max(1, len(_static) // 10):
                print(f"optimize: WARNING screener-gate store covers only "
                      f"{len(_static) - len(_uncovered)}/{len(_static)} universe symbols; the "
                      f"uncovered {len(_uncovered)} can NEVER enter — rebuild/extend the store "
                      f"(ba2-test build-screener-metrics) for this universe.")
            # --screener-gate-wheel-panel: the trend / quality genes (the option matrix's default, 2026-12-04)
            _check_gate_wheel_coverage(_gate_opt, _static, history_source)
            _wheel_g = _gate_wheel_genes(_gate_opt)
            if _wheel_g:
                screener_genes.update(_wheel_g)
                print(f"optimize: gate-only wheel genes ON: {sorted(_wheel_g)} searched {{0,1}}, read from the daily "
                      f"panel {_gate_opt['wheel_panel']} ({_gate_opt['wheel_panel_fingerprint']}); the weekly gate's "
                      f"price cap and the static universe are unchanged")

        # Target-anchored variant (S4): the TP-on-target anchoring lives on the Strategy row itself
        # (strat.entry_actions, seeded by _build_strategy_S4 with reference_value=
        # "expert_target_price") — nothing to thread onto the run config here.
        # Pure-option strategy: thread the option ENTRY action onto the run config. The optimization
        # handler's _build_daily_trial_config forwards backtest['entry_action'] into every trial
        # config, and daily_backtest_handler._build_experts reads config['entry_action'] to seed the
        # enter ruleset with the option action (no equity leg). Equity strategies leave it unset.
        if strat_entry_action:
            backtest_block["entry_action"] = strat_entry_action
        # --exclude-symbols: AFTER the screener/gate-only blocks (which can still rewrite
        # enabled_instruments) and BEFORE _apply_market_conditions (whose coverage check reads
        # enabled_instruments and must be checked against the REDUCED universe, same ordering
        # reason as that check documents below).
        _exclude_symbols = _resolve_exclude_symbols_arg(getattr(args, "exclude_symbols", None))
        _exclude_symbols = _exclude_symbols + [s for s in _uncached_exclusions if s.upper() not in _exclude_symbols]
        _apply_exclude_symbols("optimize", backtest_block, _exclude_symbols)
        if _exclude_symbols:
            universe = list(backtest_block["enabled_instruments"])
        # Cross-interval basis: refuse a universe with a symbol whose 5-minute cache is on another price
        # level than its daily cache (decision price from one, history from the other).
        _refuse_intraday_basis_mismatch("optimize", backtest_block)
        universe = list(backtest_block["enabled_instruments"])      # the reviewed exclusion list may have removed some
        _apply_ml_rank_universe("optimize", backtest_block, args.strategy,   # AFTER the last universe rewrite
                                spec["expert_params"]["model_key"]["choices"] if args.strategy == "MLR" else ())
        # the FINAL universe's intraday coverage (threshold + report); the price-basis cross-check is the shared function of
        # fix/ohlcv-cross-interval-basis, not duplicated here
        _coverage_preflight("optimize", list(backtest_block["enabled_instruments"]), args, history_source)
        # Market-condition gates: record the profile + the pinned manifest on the run config
        # (persisted, so every _build_daily_trial_config consumer of this run -- trials, re-runs,
        # robustness variants, top-N persist, tools/backtest_parity.py -- carries the digest), and
        # refuse a manifest that does not cover this universe. No-op with the profile off.
        #
        # AFTER the screener blocks ON PURPOSE: a --screener run REPLACES enabled_instruments with
        # the screened candidate union, which is the universe the gates are actually asked about.
        # Checked before that rewrite, a run whose real universe the snapshot does not cover would
        # pass -- exactly the silent miss this check exists to prevent.
        _apply_market_conditions("optimize", backtest_block, strat, args.strategy)
        _apply_benchmark_regime("optimize", backtest_block, strat, args.strategy)
        _check_pullback_gates("optimize", strat, args.strategy)
        _check_market_exit_independent("optimize", strat, args.strategy)
        _check_regime_split_entry("optimize", strat, args.strategy)
        _apply_regime_split(backtest_block, args.strategy)
        # Per-weekday entry-scan toggle genes (schedule:<day>) for every non-bypass strategy
        # (S1-S7) — FactorRanker (bypass) has no per-day entry-scan gate, so it never gets these.
        # Weekdays only under EVERY policy (_WEEKDAY_SCHEDULE_DAY_OPT drops the 2 weekend genes:
        # no session, so they never change a daily-clock trial).
        schedule_genes = {} if bypass else _weekday_schedule_genes(spec)
        schedule_genes.update(_decision_time_gene(          # after the days: no index shift
            decision_times, split=_decision_times_is_split(getattr(args, "decision_times", None))))
        cfg = {
            "populationSize": int(args.population),
            "generations": int(args.generations),
            "crossoverProb": 0.6, "mutationProb": float(args.mutation_prob),
            "earlyStoppingGenerations": int(args.early_stop),
            "elitismPercent": float(args.elitism_percent), "seed": int(args.seed),
            "parallelIndividuals": int(args.parallel),
            # Expert decision params (+ classic-RM sizing for ruleset experts; bypass experts size
            # their own portfolio so they carry only the narrow _BYPASS_RM_OPT block — unless the
            # spec opts out via no_bypass_rm — not the full _RM_OPT). Screener genes (screener:*
            # namespace) are merged in ONLY when --screener is set. _rm_opt_for's atr_searched
            # swaps in _RM_OPT_ATR_SEARCHED under the ATR-searched policy (no-op otherwise).
            "expert_params": ({**_bypass_gene_space(spec), **screener_genes} if bypass
                              else _pin_style_dead_genes(args.strategy, spec=spec, expert_params={**_with_estimates_methods(spec["expert_params"], estimates_source),
                                    **_rm_opt_for(args.strategy, _effective_sizing_mode(spec, args),
                                                 atr_searched=_policy_searches_atr(rm_toggle_policy),
                                                 regime_searched=_policy_searches_regime(rm_toggle_policy)),
                                    **screener_genes, **schedule_genes, **_sl_loosen_gene_space(),
                                    **_sizing_mode_gene_space(), **_ds_factor_gene_space()})),
            "backtest": backtest_block,
        }
        # --pin-ds-score-weights: refuse a job whose gene space still carries a pinned key or whose run settings lost
        # one (no-op without the flag).
        _check_ds_score_pin_applied("optimize", expert, cfg["expert_params"],
                                    backtest_block["experts"][0]["settings"])
        _apply_lattice_anchor(cfg, args.strategy, getattr(args, "lattice_anchor", None))
        _apply_early_stop_min_rel(cfg, getattr(args, "early_stop_min_rel", None))
        if getattr(args, "warm_start_from", None) is not None:
            cfg["warmStartFromOptimizationId"] = int(args.warm_start_from)
        if getattr(args, "chain_seed_from", None):
            cfg["chainSeedFromOptimizationId"] = _resolve_chain_seed_source(
                db, args.chain_seed_from, getattr(args, "warm_start_from", None))
        if getattr(args, "persist_final_population", False) or getattr(args, "chain_seed_from", None):
            cfg["requireFinalPopulation"] = True
        if args.strategy == _STYLE_KEY:
            # A style's random generation 0 can draw every member's entry toggle off (21 of 28 pilot
            # genomes made no trade); the handler repairs it. Set for every O_STYLE job, seeded or not.
            cfg["requireAnEntryRule"] = True
        if seed_genomes_path:
            from app.services.strategy_optimization_handler import _resolve_lattice_anchor, job_param_space
            _space = job_param_space(strat, cfg["expert_params"], bypass)
            _seeds, _prov = _assemble_genome_seeds(seed_genomes_path, strat, _space, _resolve_lattice_anchor(cfg),
                                                   int(args.population), expert)
            cfg["seedPopulation"] = _seeds
            cfg["seedProvenance"] = _prov
            if seed_check_only:
                print("optimize: --seed-check-only: genome seeds accepted; nothing was written")
                return 0
            db.add(strat); db.commit(); db.refresh(strat)
        if seed_bundle is not None:
            from app.services.strategy_optimization_handler import _resolve_lattice_anchor, job_param_space
            _space = job_param_space(strat, cfg["expert_params"], bypass)
            _anchor = _resolve_lattice_anchor(cfg)
            _seeds, _prov = _assemble_seed_population(seed_bundle, strat, _space, _anchor, int(args.population))
            _print_seed_report(_prov, _space, _anchor, seed_bundle.get("fill") or {})
            cfg["seedPopulation"] = _seeds
            cfg["seedProvenance"] = _prov
            backtest_block["seed_bundle_sha256"] = seed_sha
            if seed_check_only:
                print("optimize: --seed-check-only: bundle accepted; nothing was written")
                return 0
            db.add(strat); db.commit(); db.refresh(strat)
        _worker_ids = _worker_ids_from_args(args)
        if _resume_stale is not None:
            from app.services import optimization_resume as _R
            try:
                opt = _create_resumed_row(db, _resume_stale, _opt_name, cfg, strat, fitness,
                                          _worker_ids)
            except _R.ResumeRefused as e:
                print(f"optimize: --resume-interrupted REFUSED: {e}", flush=True)
                db.rollback()
                db.delete(strat); db.commit()
                return 2
        else:
            opt = StrategyOptimization(
                strategy_id=strat.id, name=args.name or f"opt-{expert}",
                fitness_metric=fitness, optimization_type="genetic",
                optimization_config=cfg, worker_ids=(_worker_ids or None), status="pending",
            )
            db.add(opt)
            if not getattr(args, "submit", False):
                # This process runs the handler: record it with the row, so a kill before the
                # handler starts leaves a resumable row, not an ownerless one. (Never for --submit:
                # the serve process runs that row, and this one exits at once.)
                from app.services import optimization_resume as _R
                db.flush()
                try:
                    _R.register_runner(db, opt.id, commit=False)
                    if _supersede is not None:      # same transaction, guarded like a claim
                        _R.claim_and_retire(db, _supersede, _opt_name,
                                            f"never ran; superseded by optimization #{opt.id}")
                except _R.ResumeRefused as e:
                    print(f"optimize: REFUSED: {e}", flush=True)
                    db.rollback()
                    db.delete(strat); db.commit()
                    return 2
            db.commit(); db.refresh(opt)
        opt_id = opt.id
        if _worker_ids:
            print(f"optimize: distributing across worker ids {_worker_ids} + local")
        # The objective is printed IN FULL -- metric AND robustness -- so a log tail answers
        # "what was this ranked on" without a database query. Robustness is default-ON and
        # rescales the score, so a line naming only the metric is only half the objective.
        print(f"optimize: strategy #{strat.id} + StrategyOptimization #{opt_id} "
              f"({expert} x {len(universe)} syms, pop={args.population} gen={args.generations} "
              f"parallel={args.parallel} fitness={fitness} "
              f"robust_fitness={'ON' if bool(getattr(args, 'robust_fitness', True)) else 'OFF (--no-robust-fitness)'})")
    finally:
        db.close()

    if getattr(args, "submit", False):
        # Enqueue on the SERVE process's DB-backed task queue (the running `ba2-test serve`
        # worker picks it up) so the job shows live in the UI's Running-jobs strip with
        # per-generation progress. NOTE: the serve handler does NOT yet persist the top-N as
        # tagged Backtests (that is the CLI in-process path's _persist_top_backtests / task #37),
        # so UI-launched runs land their result on the StrategyOptimization row; History
        # persistence of the top-N is a follow-up.
        from app.services.task_queue import get_task_queue
        task_id = get_task_queue().queue_task(
            task_type="strategy_optimization",
            name=args.name or f"opt-{expert}",
            payload={"optimization_id": opt_id},
            description=f"{expert} x {len(universe)} syms, {fitness}, pop={args.population} gen={args.generations}",
        )
        print(f"optimize: SUBMITTED to serve queue (task {task_id}, optimization_id={opt_id}). "
              f"Watch it in the UI: Backtesting -> History -> Running jobs.")
        return 0

    try:
        res = handle_strategy_optimization(
            "cli-optimize", {"optimization_id": opt_id, "topn_by_launcher": True,
                             **({"resume_of": _resume_stale} if _resume_stale is not None else {})})
    finally:
        _end_launcher_run(opt_id)
    if res.get("failure_kind") == "no_measurements" or res.get("status") == "no_measurements":
        # Stall-only search (2026-09-21 review, G2): nothing was measured, so there is no winner to
        # export (and _persist_top_backtests would find no candidate anyway). The row is `failed`
        # with a marker that tools/run_options_matrix.py reads to SKIP this job rather than stop the
        # campaign; its checkpoint was preserved for a retry.
        print(f"ba2-test: optimization {opt_id} produced NO measured trials (every trial stalled or "
              f"failed). Checkpoint PRESERVED; the matrix skips this job and continues.")
        sys.exit(1)
    if res.get("status") != "completed":
        print(json.dumps(res, indent=2, default=str))
        sys.exit(f"ba2-test: optimization {opt_id} did not complete")

    # Re-run the best params as ONE tracked, tagged Backtest so it lands in runs/report.
    db = SessionLocal()
    try:
        opt = db.query(StrategyOptimization).filter(StrategyOptimization.id == opt_id).first()
        print(f"optimize: done. best_fitness={opt.best_fitness} best_params={json.dumps(opt.best_params, default=str)}")
    finally:
        db.close()
    from app.services.strategy_optimization_handler import _last_gen_full_results_by_opt
    _ids: list = []
    _owed: list = []
    nsaved = _persist_top_backtests(opt_id, expert, n=int(args.save_top), parallel=int(args.parallel),
                                     last_gen_full_results=_last_gen_full_results_by_opt.pop(opt_id, None),
                                     persisted_ids=_ids, expected_ranks=_owed)
    _finish_topn_persist(opt_id, _opt_name, _owed, _ids)
    print(f"optimize: top {nsaved} persisted as tagged, saved Backtests (optimization_id={opt_id}); "
          f"run `ba2-test runs list --group {opt_id}` or `ba2-test report`.")
    return 0


def _create_resumed_row(db, stale_id: int, name: str, cfg: dict, strat, fitness: str,
                        worker_ids) -> "StrategyOptimization":
    """``optimize --resume-interrupted``: create the row that continues interrupted optimization
    ``stale_id`` under ``name``, or raise ``ResumeRefused``.

    SAME JOB? Everything that decides the search must equal the interrupted row's: the whole config
    (GA settings, gene declarations, pins, the run block with its window, data digests, universe,
    exclusions), the chain-seed source it used, the decoded gene space, the strategy rules and the
    code versions (BA2_RESUME_ACROSS_CODE_CHANGE=1 lifts only the last).

    CLAIM, atomically: the INSERT of the new row and ONE guarded UPDATE that renames the dead row
    only while it still carries ``name`` and an interruptible status run in ONE transaction. Two
    starters that both passed the checks serialise on SQLite's write lock; the second one's UPDATE
    matches no row and the whole transaction (its INSERT included) is rolled back and refused."""
    from app.models.strategy_optimization import StrategyOptimization
    from app.services import optimization_resume as _R
    from app.services.strategy_optimization_handler import _is_bypass_expert, job_param_space
    diffs = _R.identity_differences(
        db, stale_id, new_cfg=cfg, fitness_metric=fitness, optimization_type="genetic",
        param_space=job_param_space(strat, cfg.get("expert_params"), _is_bypass_expert(cfg["backtest"])),
        entry_rules=strat.entry_rules, exit_rules=strat.exit_rules, versions=_R.code_versions(),
        allow_code_change=os.environ.get(_R.ACROSS_CODE_CHANGE_ENV) == "1")
    if diffs:
        raise _R.ResumeRefused(
            f"{name} (optimization #{stale_id}) is NOT the job this command describes:\n  - "
            + "\n  - ".join(diffs)
            + "\n  Run the command the job was started with (it resumes, nothing is lost), or use a "
              "new name, or give the old job up: " + _R.abandon_hint(name, stale_id))
    db.commit()            # end any read: the claim's transaction starts with its first write
    opt = StrategyOptimization(
        strategy_id=strat.id, name=name, fitness_metric=fitness, optimization_type="genetic",
        optimization_config=cfg, worker_ids=(worker_ids or None), status="pending")
    try:
        db.add(opt)
        db.flush()
        # The new row's runner (this process, which runs its handler) and the link to the row it
        # continues are written IN the claim transaction: a kill at any point after the claim
        # leaves a row that is itself resumable (dead runner, resumed_from_id recorded).
        _R.register_runner(db, opt.id, resumed_from_id=stale_id, commit=False)
        _R.claim_and_retire(db, stale_id, name, f"resumed as optimization #{opt.id}")
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(opt)
    return opt


def _cmd_abandon_interrupted(args) -> int:
    """Give up an interrupted / failed optimization (or a half-written re-run Backtest) cleanly,
    instead of deleting it by hand: see optimization_resume.abandon_optimization."""
    import app.models  # noqa: F401
    from app.models.database import SessionLocal, init_db
    from app.models.strategy_optimization import StrategyOptimization
    from app.services import optimization_resume as _R
    init_db()
    db = SessionLocal()
    try:
        try:
            if args.backtest_id is not None:
                new = _R.abandon_backtest(db, args.backtest_id, args.reason, args.confirm_not_running)
                print(f"abandon-interrupted: backtest {args.backtest_id} retired as {new!r} (kept); "
                      f"its genome is re-run on the next start.")
                return 0
            opt_id = args.id
            if opt_id is None:
                rows = db.query(StrategyOptimization.id).filter(
                    StrategyOptimization.name == args.name,
                    StrategyOptimization.status != "completed").all()
                if len(rows) != 1:
                    print(f"abandon-interrupted: {len(rows)} non-completed optimizations are named "
                          f"{args.name!r}; pass --id", flush=True)
                    return 2
                opt_id = rows[0][0]
            out = _R.abandon_optimization(db, opt_id, args.reason, args.confirm_not_running)
        except _R.ResumeRefused as e:
            print(f"abandon-interrupted: REFUSED: {e}", flush=True)
            return 2
    finally:
        db.close()
    if out.get("already"):
        print(f"abandon-interrupted: optimization #{out['optimization_id']} is already abandoned "
              f"({out['renamed']!r}); nothing changed.")
        return 0
    print(f"abandon-interrupted: optimization #{out['optimization_id']} ({out['name']!r}) is now "
          f"{out['renamed']!r}; {out['trials_lost']} finished trial(s) will NOT be reused; "
          + (f"checkpoint {out['checkpoint']} retired as {out['retired_as']} (payload kept)"
             if out["retired_as"] else "it had no checkpoint of its own")
          + f". The next start of {out['name']!r} trains from generation 0.")
    return 0


def _end_launcher_run(opt_id: int) -> None:
    """The handler call this launcher made for ``opt_id`` returned (or raised): end this process's
    run record if the handler did not (it does on every real path; a stubbed one does not), so the
    row is never judged LIVE after it. A paused end is kept."""
    from app.models.database import SessionLocal
    from app.services import optimization_resume as _R
    db = SessionLocal()
    try:
        run = _R.runner_of(db, opt_id)
        if run is not None and run.ended_at is None and run.pid == os.getpid()                 and run.host == _R.this_host():
            _R.mark_runner_ended(db, opt_id, run.run_token)
    finally:
        db.close()


def _mark_topn_done(opt_id: int) -> None:
    """The end-of-job TOP-N persist saved every rank it owed: a later --resume-interrupted leaves it alone."""
    from app.models.database import SessionLocal
    from app.services import optimization_resume as _R
    db = SessionLocal()
    try:
        _R.mark_topn_done(db, opt_id)
    finally:
        db.close()


def _record_topn_outcome(opt_id: int, record: Dict[str, Any]) -> None:
    """Merge ``record`` into the optimization's ``optimization_config[TOPN_RECORD_KEY]`` (an exempt key, not the
    job's identity): the persistent note of an incomplete TOP-N persist and of its one retry."""
    from datetime import datetime as _dt
    from app.models.database import SessionLocal
    from app.models.strategy_optimization import StrategyOptimization
    from app.services import optimization_resume as _R
    db = SessionLocal()
    try:
        opt = db.get(StrategyOptimization, opt_id)
        cfg = dict(opt.optimization_config or {})
        cfg[_R.TOPN_RECORD_KEY] = {**dict(cfg.get(_R.TOPN_RECORD_KEY) or {}), **record,
                                   "recorded_at": _dt.now().isoformat(timespec="seconds")}
        opt.optimization_config = cfg
        db.commit()
    finally:
        db.close()


def _finish_topn_persist(opt_id: int, name: str, expected: List[int], persisted_ids: List[tuple], *,
                         retry: bool = False, error: Optional[str] = None) -> List[int]:
    """Close a TOP-N persist that owed ``expected`` ranks and saved ``persisted_ids`` (``(rank, backtest_id)``);
    returns the ranks still missing.

    THE END-OF-JOB PERSIST (``retry=False``): complete -> stamped done. A rank whose re-run failed, raised or
    timed out (``_persist_top_backtests`` prints each) leaves the job UNSTAMPED, with the ranks recorded on the
    optimization (``optimization_config[TOPN_RECORD_KEY].missing_after_persist``) and logged at ERROR, so the next
    ``optimize --resume-interrupted`` (the walk-forward driver's next start) retries exactly those ranks.

    THE RETRY (``retry=True``, ``_complete_interrupted_topn``) happens ONCE: whatever it leaves missing, or if it
    RAISED (``error``), the job is stamped done anyway, with ``retried`` / ``incomplete_after_retry`` /
    ``retry_error`` recorded and an ERROR naming the ranks. No later start retries it, and the chain uses the job
    (its selection reads all_results, not the TOP rows): one TOP row must not block a grid on every restart nor
    cost a multi-hour export each time.

    The EXIT CODE STAYS 0: the GA completed and its result (all_results, best params) is stored, and the
    callers treat a non-zero optimize exit as a failed JOB -- tools/run_options_matrix.py stops the whole
    campaign, the walk-forward runner ERRORs the cell and stops its chain (whose selection reads all_results,
    not these rows) -- so a missing TOP row would cost far more than it is worth. Nothing owed (no measured
    candidate) is a complete persist."""
    import logging as _logging
    saved = {int(rank) for rank, _bid in persisted_ids}
    missing = sorted({int(r) for r in expected} - saved)
    if retry:
        _record_topn_outcome(opt_id, {"retried": sorted(int(r) for r in expected),
                                      "incomplete_after_retry": missing,
                                      **({"retry_error": error} if error else {})})
        _mark_topn_done(opt_id)
        if missing:
            msg = (f"TOP-N persist of optimization #{opt_id} ({name}) incomplete after retry: ranks {missing}"
                   + (f" (the retry raised {error})" if error else "") + ". The job is stamped done with this "
                   f"record (optimization_config.topnPersist) and is NOT retried again; its GA result is complete "
                   f"and stored, the missing TOP rows are not.")
            print(f"optimize: ERROR: {msg}", flush=True)
            _logging.getLogger("ba2test_launcher").error(msg)
        return missing
    if not missing:
        _mark_topn_done(opt_id)
        return []
    _record_topn_outcome(opt_id, {"missing_after_persist": missing})
    msg = (f"TOP-N persist of optimization #{opt_id} ({name}) is INCOMPLETE: rank(s) {missing} of "
           f"{sorted(int(r) for r in expected)} were NOT saved (re-run failed, raised or timed out: see the lines "
           f"above). The job is left UNSTAMPED: `ba2-test optimize <the same command> --resume-interrupted` "
           f"re-runs exactly these ranks ONCE (the walk-forward driver does so on its next start); after that "
           f"retry it is stamped done whatever the outcome. Exit code stays 0 (the GA result is complete and "
           f"stored).")
    print(f"optimize: ERROR: {msg}", flush=True)
    _logging.getLogger("ba2test_launcher").error(msg)
    return missing


def _complete_interrupted_topn(opt_id: int, expert: str, args) -> int:
    """Finish the end-of-job TOP-N persist of a COMPLETED job whose launcher was killed during it.

    The same ranking as the uninterrupted persist (``_rank_measured_candidates`` over the stored
    all_results, ``--save-top``), the same names (``TOP<rank>-<job>``); a rank whose completed row
    exists is kept, a half-written (non-completed) one is retired (renamed, never deleted) and
    re-run with the rest. The final generation's buffered results died with the process, so every
    missing rank is RE-RUN (its fidelity gate compares it with the GA score)."""
    from app.models.database import SessionLocal
    from app.models.backtest import Backtest
    from app.models.strategy_optimization import StrategyOptimization
    from app.services import optimization_resume as _R
    db = SessionLocal()
    try:
        opt = db.get(StrategyOptimization, opt_id)
        ranked, _skipped = _rank_measured_candidates(opt.all_results, int(args.save_top),
                                                     opt.best_params, opt.best_fitness)
        job = opt.name or expert
        names = {r: f"TOP{r}-{job}" for r in range(1, len(ranked) + 1)}
        rows = (db.query(Backtest.id, Backtest.name, Backtest.status)
                .filter(Backtest.optimization_id == opt_id, Backtest.name.in_(list(names.values())))
                .order_by(Backtest.id).all())
        done = {n for _bid, n, st in rows if st == "completed"}
        for bid, n, st in rows:
            if st != "completed" and n not in done:
                # only once its recorded writer is proven dead (it may still be saving it)
                try:
                    _R.retire_dead_backtest(db, bid, n, "the end-of-job TOP-N persist")
                except _R.ResumeRefused as e:
                    print(f"optimize: --resume-interrupted REFUSED: {e}", flush=True)
                    return 2
                print(f"optimize: retired half-written {n} (backtest {bid}, {st})", flush=True)
        missing = [r for r in names if names[r] not in done]
    finally:
        db.close()
    print(f"optimize: completing the cut-off TOP-N persist of optimization #{opt_id}: "
          f"{len(names) - len(missing)} of {len(names)} rank(s) already persisted, re-running "
          f"{missing or 'none'}", flush=True)
    ids: list = []
    error = None
    if missing:
        try:
            _persist_top_backtests(opt_id, expert, n=len(missing), parallel=int(args.parallel),
                                   candidates=[ranked[r - 1] for r in missing], ranks=missing, persisted_ids=ids)
        except Exception as e:  # noqa: BLE001 -- the ONE retry: recorded and stamped below, never a failed job
            error = f"{type(e).__name__}: {e}"
            print(f"optimize: the TOP-N retry of optimization #{opt_id} raised {error}", flush=True)
    _finish_topn_persist(opt_id, job, missing, ids, retry=True, error=error)
    return 0


def _cmd_optimize_batch(args) -> int:
    """Self-advancing optimization batch driver.

    Submits each expert's optimization to the RUNNING serve queue (so it shows live in the UI
    Running tab with per-generation progress), polls it to completion, then persists its top-N as
    tagged Backtests AND regenerates the HTML report before advancing to the next expert. Jobs run
    ONE AT A TIME (each gets the full process pool) to avoid oversubscribing the CPU. The serve
    process must be running (`ba2-test serve`); this driver only enqueues + polls + persists.
    """
    global _OPTION_MIN_VOLUME
    _OPTION_MIN_VOLUME = int(getattr(args, "option_min_volume", _OPTION_MIN_VOLUME_DEFAULT))
    import time as _time
    from datetime import datetime as _dt
    from types import SimpleNamespace
    import app.models  # noqa: F401
    from app.models.database import SessionLocal, init_db
    from app.models.strategy import Strategy  # noqa: F401
    from app.models.strategy_optimization import StrategyOptimization
    from app.models.task_queue import TaskQueue
    from app.services.backtest.daily_backtest_handler import derive_warmup_days
    from app.services.task_queue import get_task_queue

    # Same module-level toggle _cmd_optimize sets. Without this, --gates-off parses on the
    # batch command and then does NOTHING -- the worst kind of flag, because the run completes
    # and reports "no trades" for a reason the operator has just tried to rule out.
    global _OPTION_GATES_OFF
    _OPTION_GATES_OFF = bool(getattr(args, "gates_off", False))
    _resolve_market_condition_profiles(getattr(args, "market_condition_profile", None),
                                       "optimize-batch")
    _resolve_benchmark_regime_gates(getattr(args, "benchmark_regime_gates", False),
                                    "optimize-batch")
    _resolve_pullback_gates(getattr(args, "pullback_gates", False), "optimize-batch")
    _resolve_regime_split_entry(getattr(args, "regime_split_entry", None), "optimize-batch")
    _resolve_market_condition_manifests(getattr(args, "market_condition_manifest", None),
                                        "optimize-batch")
    _resolve_iv_quality(args)
    _resolve_market_condition_mode(getattr(args, "market_condition_mode", None), "optimize-batch")
    _resolve_market_exit_kinds(getattr(args, "market_exit", None), "optimize-batch")
    _resolve_search_sl_loosen(getattr(args, "search_sl_loosen", False), "optimize-batch")
    _resolve_search_sizing_mode(False, None, "optimize-batch")   # the gene is optimize-only; reset the global
    _resolve_search_market_profile(False, "optimize-batch")      # likewise
    _resolve_search_ds_factor_weights(False, "optimize-batch")   # likewise
    _resolve_pin_ds_score_weights(False, "optimize-batch")       # likewise
    _resolve_search_exploration_ranges(False, "optimize-batch")  # likewise
    experts = [e.strip() for e in args.experts.split(",") if e.strip()]
    strategies = [s.strip() for s in args.strategies.split(",") if s.strip()]
    batch_worker_ids = _worker_ids_from_args(args)  # resolved once; applied to every job
    if batch_worker_ids:
        print(f"optimize-batch: distributing across worker ids {batch_worker_ids} + local")
    universe = [s.strip().upper() for s in args.universe.split(",") if s.strip()]
    if not universe:
        sys.exit("optimize-batch: --universe must list at least one symbol")
    for e in experts:
        if e not in _EXPERT_OPT:
            sys.exit(f"optimize-batch: expert {e!r} not configured; have {sorted(_EXPERT_OPT)}")
    _refuse_unbounded_strategy_request("optimize-batch", strategies)
    _refuse_phase_gated_strategy("optimize-batch", strategies)
    if _STYLE_KEY in strategies:
        sys.exit(f"optimize-batch: {_STYLE_KEY} is spec-driven (--style-config/--style) and "
                 f"runs through `optimize`, one style per command; the stage-2 driver loops it")
    # --rm-toggle-policy (see _cmd_optimize). Resolved ONCE for the whole batch: every job in a
    # batch run shares one policy, and the name guard checks the prefix every job name is built
    # from.
    rm_toggle_policy = getattr(args, "rm_toggle_policy", "pinned") or "pinned"
    _refuse_atr_policy_without_job_name(rm_toggle_policy, args.name_prefix or "phase1")
    rm_toggles_unpinned = _rm_toggles_unpinned_for_policy(rm_toggle_policy)
    # Build the (expert, strategy) job grid. Bypass experts (FactorRanker) have no enter/exit
    # rulesets, so they run ONCE (their factor-model params), not per strategy variant.
    jobs = []  # (expert, strategy_kind)
    for e in experts:
        if _EXPERT_OPT[e].get("bypass"):
            jobs.append((e, "FACTOR"))
        else:
            jobs.extend((e, k) for k in strategies)
    # --decision-times (see _cmd_optimize): one list for the whole batch, refused up front if ANY
    # job of the batch cannot carry the gene (a partial application would score some jobs on a
    # time search and others not, under one flag).
    decision_times = _resolve_decision_times(
        getattr(args, "decision_times", None), "optimize-batch",
        interval=getattr(args, "interval", None),
        name=args.name_prefix or "phase1",
        bypass_jobs=[e for e, _k in jobs if _EXPERT_OPT[e].get("bypass")],
        option_jobs=[f"{e}/{k}" for e, k in jobs
                     if (_EXPERT_OPT[e].get("options") or k in _OPTION_STRATEGY_KEYS
                         or k in _OPTION_GROUPS_ALL)])
    run_sched = None
    if args.run_schedule == "weekly":
        # --run-schedule-day accepts a comma-separated list (e.g. "monday,thursday") so a
        # signal that decays fast can scan more than once/week without going fully daily.
        sched_days = {d.strip().lower() for d in args.run_schedule_day.split(",") if d.strip()}
        # `times` pins ANALYSIS to one bar so a 5min fill clock analyses once/day, not per bar;
        # the shared default decision time (>= first bar + one bar), see _cmd_optimize.
        from ba2_common.core.knowability import DEFAULT_DECISION_TIME
        run_sched = {"days": {d: (d in sched_days) for d in
                              ("monday", "tuesday", "wednesday", "thursday", "friday",
                               "saturday", "sunday")},
                     "times": [DEFAULT_DECISION_TIME]}
    if any(_k == "MLR" for _e, _k in jobs):
        sys.exit("optimize-batch: strategy MLR needs --ml-rank-top-n and the job's rank_universe; run it with `optimize`")
    _assert_option_window_excludes_holdout([k for _e, k in jobs], args.end)
    # every job's history source resolved up front: an option job stated as alpaca refuses the whole
    # batch BEFORE the first job is enqueued, not midway
    for _e, _k in jobs:
        _resolve_history_source(args, "optimize-batch", _EXPERT_OPT[_e], _k)
    _resolve_estimates_source(args, "optimize-batch")      # refuse the batch up front when it is not stated
    init_db()
    tq = get_task_queue()
    print(f"optimize-batch: {len(jobs)} job(s) {jobs} x {len(universe)} syms, "
          f"fitness={args.fitness or 'auto (car for pure-option, calmar_ratio otherwise)'}, "
          f"robust_fitness={'ON' if bool(getattr(args, 'robust_fitness', True)) else 'OFF (--no-robust-fitness)'}, "
          f"pop={args.population} gen={args.generations} parallel={args.parallel}")

    for n, (expert, strat_kind) in enumerate(jobs, 1):
        spec = _EXPERT_OPT[expert]
        bypass = bool(spec.get("bypass"))
        _refuse_sl_loosen_on_bypass("optimize-batch", strat_kind, bypass)
        prefix = args.name_prefix or "phase1"
        # Per-job resolution: pure-option kinds AND options experts (spec key `options` — a
        # bypass one's strat_kind is "FACTOR" and carries no option-kind default) default to
        # consistent_annual_return; stock kinds keep this command's historical calmar_ratio
        # default.
        fitness = _resolve_fitness(args.fitness, strat_kind,
                                   "consistent_annual_return" if spec.get("options") else "calmar_ratio")
        _refuse_convex_fitness_mismatch("optimize-batch", strat_kind, fitness)
        name = f"{prefix}-{expert}-{strat_kind}-{fitness}"
        history_source = _resolve_history_source(args, "optimize-batch", spec, strat_kind)
        _refuse_reused_history_source_name(name, history_source, "optimize-batch")
        estimates_source = _resolve_estimates_source(args, "optimize-batch")
        _refuse_reused_estimates_source_name(name, estimates_source, "optimize-batch")
        db = SessionLocal()
        try:
            neutral_mode = getattr(args, "neutral_entry_mode", "legacy")
            if bypass and neutral_mode != "legacy":
                raise ValueError("Neutral option entry experiments require a ruleset expert")
            strat = _build_strategy_minimal(name) if bypass else _build_strategy(
                strat_kind, name, expert, neutral_entry_mode=neutral_mode, command="optimize-batch")
            # Pure-option kinds carry a transient `entry_action`; capture before commit/refresh.
            strat_entry_action = getattr(strat, "entry_action", None)
            db.add(strat); db.commit(); db.refresh(strat)
            backtest_block = {
                "engine": "daily",
                "enabled_instruments": universe,
                "experts": [{"class": expert, "settings": _new_job_expert_run_settings(
                    expert, spec, universe, _sizing_overrides(args),
                    strategy_kind=None if bypass else strat_kind,
                    rm_toggles_unpinned=rm_toggles_unpinned,
                    sizing_mode_searched=_SEARCH_SIZING_MODE)}],
                "start_date": args.start, "end_date": args.end,
                "initial_capital": float(args.initial_capital),
                "account_settings": {
                    "starting_cash": float(args.initial_capital),
                    "commission_per_trade": float(args.commission),
                    "slippage_bps": float(args.slippage),
                    "spread_bps": float(getattr(args, "spread_bps", 0.0)),
                    # Borrow cost on open short equity positions (see --short-borrow-rate-pa).
                    "short_borrow_rate_pa": _short_borrow_account_setting(args),
                    # The option spread model + its legacy knobs (plan Part F).
                    **_option_spread_account_settings(args),
                    # Order-time sizing within the fill-volume cap (Task 11), only when asked.
                    **_option_sizing_account_settings(args),
                    "fill_model": args.fill_model,
                    # RUN-LEVEL, never a gene (see --equity-cap). None = off.
                    "equity_cap": getattr(args, "equity_cap", None),
                    # PER-STRATEGY (see _hold_assigned_stock): the wheel manages its
                    # assigned stock, so it must not be liquidated at the next bar's open.
                    "hold_assigned_stock": _hold_assigned_stock(None if bypass else strat_kind),
                },
                "warmup_days": derive_warmup_days([expert]),
                "seed": int(args.seed),
                "subtype": "daily_expert",
                "run_schedule_override": _entry_run_schedule(spec, run_sched),
                "manage_schedule_override": _daily_manage_schedule(),
                "execution_interval": args.interval,
                # Which OHLCV history every trial of this job reads (see _cmd_optimize).
                "ohlcv_history_source": history_source,
                "estimates_source": estimates_source,
                "profit_cap_pct": (float(args.profit_cap_pct) if args.profit_cap_pct else None),
                "profit_share_cap_pct": (float(args.profit_share_cap_pct) if args.profit_share_cap_pct else None),
            "stress_spread_bps": (float(args.stress_spread_bps) if getattr(args, "stress_spread_bps", 0) else 0.0),
                "robust_fitness": bool(getattr(args, "robust_fitness", True)),
                "fitness_trade_scale": bool(getattr(args, "fitness_trade_scale", False)),
                "fitness_trade_scale_cap": (float(args.fitness_trade_scale_cap)
                                            if getattr(args, "fitness_trade_scale_cap", None) else None),
                "fitness_trade_scale_target": (float(args.fitness_trade_scale_target)
                                            if getattr(args, "fitness_trade_scale_target", None) else None),
                "fitness_win_rate_factor": bool(getattr(args, "fitness_win_rate_factor", False)),
                "labels": [t.strip() for t in getattr(args, "labels", "").split(",") if t.strip()],
                "backtest_id": int(_dt.now().timestamp()),
                "name": f"{name}-trial",
            }
            # Persisted with the run (see _cmd_optimize). Absent (pinned policy) keeps this
            # block byte-identical to before the policy existed.
            if rm_toggles_unpinned:
                backtest_block["rm_toggles_unpinned"] = rm_toggles_unpinned
            # --fr-top-n-below-pool / --no-fr-top-n-below-pool: see _cmd_optimize. DEFAULT ON,
            # written ONLY for this job's bypass expert (FactorRanker) -- never for a classic
            # expert's job in the same batch.
            if bypass and getattr(args, "fr_top_n_below_pool", True):
                backtest_block["fr_top_n_below_pool"] = True
            # Options experts get the offline options-cache seam (no-op for equity experts).
            _apply_options_seam(spec, backtest_block)
            # The store decision, resolved once and recorded on the block. THIS driver is the one
            # that fans out to remote workers, so it is the one for which "the store came from an
            # exported env var" is a silent lie (see _apply_options_store).
            _apply_options_store(args, backtest_block)
            # GRID 2: the long-dated keys' lower trade-frequency objective (no-op elsewhere).
            _apply_option_trade_floor(None if bypass else strat_kind, backtest_block)
            _apply_neutral_entry_setting(backtest_block, neutral_mode)
            # Target-anchored variants (S4): the TP-on-target anchoring lives on the Strategy row
            # itself (strat.entry_actions, seeded by _build_strategy_S4) — nothing to thread onto
            # the run config here.
            # Pure-option strategy: thread the option ENTRY action onto the run config so every trial
            # seeds the enter ruleset with the option action (forwarded by _build_daily_trial_config).
            if strat_entry_action:
                backtest_block["entry_action"] = strat_entry_action
            # --exclude-symbols (see _cmd_optimize for the full rationale/ordering note). The
            # outer `universe` var is SHARED across every job of this batch loop, so it is left
            # untouched here -- only this job's own backtest_block is reduced.
            _apply_exclude_symbols(
                "optimize-batch", backtest_block,
                _resolve_exclude_symbols_arg(getattr(args, "exclude_symbols", None)))
            _refuse_intraday_basis_mismatch("optimize-batch", backtest_block)
            _coverage_preflight("optimize-batch", list(backtest_block["enabled_instruments"]), args, history_source)
            # Market-condition gates (no-op with the profile off) — see _cmd_optimize for why this
            # sits after every block that can still rewrite enabled_instruments.
            _apply_market_conditions("optimize-batch", backtest_block, strat, strat_kind)
            _apply_benchmark_regime("optimize-batch", backtest_block, strat, strat_kind)
            _check_pullback_gates("optimize-batch", strat, strat_kind)
            _check_market_exit_independent("optimize-batch", strat, strat_kind)
            _check_regime_split_entry("optimize-batch", strat, strat_kind)
            _apply_regime_split(backtest_block, strat_kind)
            pop_for_strat = int(round(args.population * _STRATEGY_POP_FACTOR.get(strat_kind, 1.0)))
            cfg = {
                "populationSize": pop_for_strat,
                "generations": int(args.generations),
                "crossoverProb": 0.6, "mutationProb": float(args.mutation_prob),
                "earlyStoppingGenerations": int(args.early_stop),
                "elitismPercent": float(args.elitism_percent), "seed": int(args.seed),
                "parallelIndividuals": int(args.parallel),
                # Bypass experts (FactorRanker) size their own portfolio and skip
                # the full RM block + per-day schedule genes, but carry _BYPASS_RM_OPT
                # (risk_per_trade_pct, which prices FactorRanker's resting protective stop)
                # UNLESS the spec opts out via no_bypass_rm (a manager that owns its exits
                # leaves the gene dead weight — no current spec); ruleset experts get the full
                # RM sizing/stop params + per-weekday entry-scan toggle genes.
                "expert_params": (_bypass_gene_space(spec) if bypass
                                  else _pin_style_dead_genes(strat_kind, spec=spec, expert_params={**_with_estimates_methods(spec["expert_params"], estimates_source),
                                        **_rm_opt_for(strat_kind, _effective_sizing_mode(spec, args),
                                                     atr_searched=_policy_searches_atr(rm_toggle_policy),
                                                     regime_searched=_policy_searches_regime(rm_toggle_policy)),
                                        **_weekday_schedule_genes(spec),
                                        **_decision_time_gene(
                                            decision_times,
                                            split=_decision_times_is_split(getattr(args, "decision_times", None))),
                                        **_sl_loosen_gene_space()})),
                "backtest": backtest_block,
            }
            _apply_lattice_anchor(cfg, strat_kind, getattr(args, "lattice_anchor", None))
            _apply_early_stop_min_rel(cfg, getattr(args, "early_stop_min_rel", None))
            opt = StrategyOptimization(
                strategy_id=strat.id, name=name, fitness_metric=fitness,
                optimization_type="genetic", optimization_config=cfg,
                worker_ids=(batch_worker_ids or None), status="pending",
            )
            db.add(opt); db.commit(); db.refresh(opt)
            opt_id = opt.id
        finally:
            db.close()

        task_id = tq.queue_task(
            task_type="strategy_optimization", name=name,
            payload={"optimization_id": opt_id},
            description=f"{expert} {strat_kind} x {len(universe)} syms, {fitness}, pop={pop_for_strat}",
        )
        print(f"[{n}/{len(jobs)}] SUBMITTED {expert}/{strat_kind} opt#{opt_id} (task {task_id}); polling every {args.poll}s...")

        last_msg = None
        st = "queued"
        while True:
            _time.sleep(int(args.poll))
            db = SessionLocal()
            try:
                t = db.query(TaskQueue).filter(TaskQueue.task_id == task_id).first()
                st = t.status if t else "missing"
                pr = round((t.progress or 0), 1) if t else 0.0
                msg = ((t.progress_message if t else "") or "")
            finally:
                db.close()
            if msg != last_msg:
                print(f"    [{expert} opt#{opt_id}] {st} {pr}% {msg}")
                last_msg = msg
            if st in ("completed", "failed", "cancelled", "missing"):
                break

        if st != "completed":
            print(f"[{n}/{len(jobs)}] {expert} opt#{opt_id} ended status={st}; moving on.")
            continue

        try:
            # NOTE: this batch driver submits each optimization to the RUNNING serve queue and
            # polls it (it never calls handle_strategy_optimization in THIS process), so
            # _last_gen_full_results_by_opt here is process-local to the CLI, not the serve
            # process that actually ran the GA -- this pop is a no-op (always None) until the
            # serve process's own buffer is collected too (tracked separately; see the "KNOWN
            # GAP" comment on _last_gen_full_results_by_opt's declaration). Harmless: falls back
            # to the existing full re-run path exactly like today.
            from app.services.strategy_optimization_handler import _last_gen_full_results_by_opt
            nsaved = _persist_top_backtests(opt_id, expert, n=int(args.save_top), parallel=int(args.parallel),
                                             last_gen_full_results=_last_gen_full_results_by_opt.pop(opt_id, None))
            print(f"[{n}/{len(jobs)}] {expert} opt#{opt_id} COMPLETE; persisted top {nsaved} backtests.")
        except Exception as exc:  # noqa: BLE001
            print(f"[{n}/{len(jobs)}] persist top-N failed for opt#{opt_id}: {exc}")
        try:
            _cmd_report(SimpleNamespace(out=None))
            print(f"    report regenerated.")
        except Exception as exc:  # noqa: BLE001
            print(f"    report regen failed: {exc}")

    print("optimize-batch: all jobs complete.")
    return 0


# How long to wait before the ONE retry in _remote_then_local. Short: the failure this covers
# (a worker mid self-update returning 503 for its still-restarting endpoints, or a dropped
# connection) typically clears within seconds, not minutes.
_REMOTE_RETRY_BACKOFF_S = 5.0


def _remote_then_local(worker: Dict[str, Any], trial_cfg: Dict[str, Any], fitness_metric: str,
                       deadline: Optional[float] = None) -> Dict[str, Any]:
    """Try *worker* for a top-N re-run, retrying once after a short backoff, then fall back to
    running the trial directly (the same path a "local" slot uses) rather than permanently
    losing this rank.

    Before this, a remote-dispatched top-N re-run got exactly one shot: a leaked pool slot
    (opt 361/362) or a worker mid self-update returning 503 for its still-restarting endpoints
    (opt 364) both silently dropped that rank, and someone had to notice the gap and recover it
    by hand. Both were transient -- a retry a few seconds later, or falling back to a box that's
    definitely not restarting, gets the row on the first attempt instead."""
    import time
    from app.services.worker_client import run_trial_full
    last_exc: Optional[Exception] = None

    def _past_deadline() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    for attempt in range(2):
        if _past_deadline():
            # The caller has already dropped this rank. Starting anything now would run a backtest
            # nobody is waiting for (2026-09-21 recheck, H1).
            raise TimeoutError(
                f"export deadline passed before the remote attempt to {worker.get('name')} finished")
        try:
            if deadline is None:
                return run_trial_full(worker, trial_cfg, fitness_metric)
            # The attempt may use what is left of the export bound, not run_trial_full's fixed
            # 1800 s: under GA load a TOP-N re-run outlasts 30 min (opt 40 TOP1/TOP3, 2026-11-05).
            return run_trial_full(worker, trial_cfg, fitness_metric,
                                  timeout=max(1.0, deadline - time.monotonic()))
        except Exception as e:  # noqa: BLE001 -- transient remote failure; retry/fallback below
            last_exc = e
            if attempt == 0:
                print(f"    remote {worker.get('name')} failed ({e!r}); retrying once...")
                if deadline is not None and time.monotonic() + _REMOTE_RETRY_BACKOFF_S >= deadline:
                    print(f"    no budget left for the retry (export deadline) -- going straight to "
                          f"the fallback decision")
                    break
                time.sleep(_REMOTE_RETRY_BACKOFF_S)
    if _past_deadline():
        raise TimeoutError(
            f"export deadline passed after {worker.get('name')} failed twice ({last_exc!r}) -- "
            f"NOT starting a local fallback")
    print(f"    remote {worker.get('name')} failed twice ({last_exc!r}); falling back to local")
    return _run_local_fallback_bounded(trial_cfg, deadline)


def _new_local_pool(max_workers: int = 1):
    """A spawn-based local pool built EXACTLY like the export phase's.

    Shared so the remote fallback runs the same way a `local` slot does: same interpreter, same
    worker env, same backend dir. (2026-09-21 recheck, H1.)
    """
    # Self-contained imports: the export block reaches these through LOCAL aliases of its own
    # (`_os`, `_mp`, and a local `from ... import _WORKER_ENV_KEYS`), which do not exist at module
    # scope. A helper that borrowed them raised NameError the moment it was called from anywhere
    # else -- caught by the persist-top tests, which exercise the fallback path directly.
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor
    from app.services.strategy_optimization_handler import _WORKER_ENV_KEYS, _worker_init
    env = {k: os.environ[k] for k in _WORKER_ENV_KEYS if os.environ.get(k)}
    return ProcessPoolExecutor(
        max_workers=max_workers, mp_context=mp.get_context("spawn"),
        initializer=_worker_init, initargs=(_BACKEND_DIR, env),
    )


def _submit_daemon(fn, *args, **kwargs):
    """Run one attempt in a DAEMON thread and return a real ``Future`` for it.

    WHY NOT A ThreadPoolExecutor (2026-09-21 recheck, H1): Python 3.9+ registers an atexit hook
    that JOINS a ThreadPoolExecutor's threads. `shutdown(wait=False, cancel_futures=True)` cannot
    stop a thread that is already running, so a remote call that never returns kept the WHOLE
    launcher alive at interpreter exit -- the export deadline dropped the rank and the process
    still hung. Daemon threads are abandoned at exit, which is the only behaviour that makes a
    bounded export actually bounded. The Future is a plain one, so `as_completed(futs, timeout=...)`
    and `fut.done()` keep working unchanged.
    """
    import threading
    from concurrent.futures import Future
    fut: Future = Future()

    def _run() -> None:
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 -- handed to the caller through the Future
            fut.set_exception(exc)

    threading.Thread(target=_run, name=f"remote-{getattr(fn, '__name__', 'attempt')}",
                     daemon=True).start()
    return fut


def _run_local_fallback_bounded(trial_cfg: Dict[str, Any], deadline: Optional[float] = None) -> Dict[str, Any]:
    """Run the remote fallback in a KILLABLE process pool, bounded by what is left of the export.

    Inline -- what this used to do -- a wedged fallback ran in a thread that cannot be terminated
    and, worse, STARTED FRESH WORK after the export deadline had already dropped the rank: nobody
    was waiting for that backtest any more (2026-09-21 recheck, H1). Now it runs where it can be
    killed, its wait is bounded, and past the deadline it refuses to start at all.
    """
    import time
    from concurrent.futures import TimeoutError as _FutureTimeout
    from app.services.strategy_optimization_handler import _persist_trial_worker

    budget = None if deadline is None else deadline - time.monotonic()
    if budget is not None and budget <= 0:
        raise TimeoutError(
            "the export deadline passed before the local fallback could start -- not starting a "
            "backtest that nothing is waiting for")
    pool = _new_local_pool(1)
    try:
        fut = pool.submit(_persist_trial_worker, trial_cfg)
        return fut.result(timeout=budget)
    except _FutureTimeout:
        raise TimeoutError("the local fallback exceeded the remaining export budget") from None
    finally:
        # Terminate then kill, never wait: the whole point is that a wedged worker cannot hold
        # this process open.
        _kill_executor(pool)
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001 -- teardown must never mask the export result
            pass


def _kill_executor(ex) -> None:
    """Terminate a ProcessPoolExecutor's workers WITHOUT waiting for their work (best effort).

    Mirrors the GA's stall recovery: ``shutdown(wait=True)`` -- what a ``with`` block does -- blocks
    on a wedged worker, which is exactly the thing being walked away from. SIGTERM first, a bounded
    grace period, then SIGKILL (uncatchable), so a worker that ignores SIGTERM still cannot hold the
    process open.
    """
    procs = list((getattr(ex, "_processes", None) or {}).values())
    import time  # local, like the rest of this module's stdlib use
    for p in procs:
        try:
            p.terminate()
        except Exception:  # noqa: BLE001
            pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and any(p.is_alive() for p in procs):
        time.sleep(0.05)
    for p in procs:
        if p.is_alive():
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass


def _rank_measured_candidates(all_results, n: int, best_params, best_fitness):
    """Top-N candidates by DISTINCT fitness, EXCLUDING non-measurements (stalled records).

    Returns ``(ranked, skipped)``: ``ranked`` is a list of ``(params, key, fitness)`` and
    ``skipped`` counts the diagnostic records that were dropped.

    Dedup is on fitness, not raw params: a converged GA yields many param sets that differ only in
    INERT genes (e.g. ``exit:<id>:action_value`` while ``exit:<id>:enabled=0``) yet score the same
    and produce identical backtests -- keying on params would persist N behaviourally-identical rows.

    WHY NON-MEASUREMENTS ARE EXCLUDED (2026-09-21 review, G1): a stalled record carries a sentinel
    score and has NO buffered result, so selecting it here makes the export RE-RUN -- with no
    timeout of its own -- the very trial the stall guard just abandoned. That can hang the grid
    again AFTER a successful recovery. Diagnostics stay in ``all_results`` so the frequency stays
    countable; they are not candidates. Fewer saved backtests is the correct answer when the search
    is thin.
    """
    from app.services.strategy_fitness import is_measured_result
    seen, ranked, skipped = set(), [], 0
    measured = []
    for record in all_results or []:
        if is_measured_result(record) and isinstance(record.get("params"), dict):
            measured.append(record)
        else:
            skipped += 1
    # Filter before sorting: malformed diagnostic records must never enter comparisons.
    for r in sorted(measured, key=lambda record: record["fitness"], reverse=True):
        fit = r["fitness"]
        dedup_key = round(fit, 6)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        # Carry the FITNESS, not just the params. It is the only record of how the GA actually
        # ranked these rows -- the persisted metric columns are its inputs, and re-deriving the
        # order from any one of them drops the other three terms.
        ranked.append((r["params"], r.get("key"), fit))
        if len(ranked) >= n:
            break
    if (not ranked and isinstance(best_params, dict) and best_params
            and is_measured_result({"fitness": best_fitness})):
        # No trial key known -> always falls back to re-run. best_fitness is the score of exactly
        # this genome (it is what made it `best`), so it is the right value here -- UNLESS the
        # search never measured anything, in which case there is no winner to export at all.
        ranked = [(best_params, None, best_fitness)]
    return ranked, skipped


# The TOP-N export's own bound, separate from the GA's per-trial stall bound
# (BT_LOCAL_STALL_TIMEOUT_S, 5400 s): a top-N re-run records every option trade and persists its
# trading DB, so it is slower than a GA trial, and 5400 s dropped TOP1/3/5 of stage-2 opt 40.
_TOPN_EXPORT_TIMEOUT_DEFAULT_S = 14400.0


def _topn_export_timeout_s() -> float:
    return float(os.environ.get("BT_TOPN_EXPORT_TIMEOUT_S", str(_TOPN_EXPORT_TIMEOUT_DEFAULT_S)))


def _topn_export_slots(parallel, n_specs: int, remote_workers: list) -> tuple:
    """``(n_local, slots)`` for the TOP-N re-runs, round-robined over ``slots``.

    A job run with ``--parallel 0`` and remote workers is REMOTE-ONLY: its re-runs go to the
    workers alone. It used to get one local slot anyway (``parallel or 1``), so three of five
    re-runs queued one after another on the master and missed the export bound (opt 40)."""
    if remote_workers and int(parallel or 0) <= 0:
        return 0, list(remote_workers)
    n_local = max(1, min(int(parallel or 1), n_specs))
    return n_local, ["local"] * n_local + list(remote_workers)


def _test_window_static_universe(bt_block: dict, parameter_ranges, opt_id, name_prefix: str) -> dict:
    """``bt_block`` (window already overridden) with the screener static universe of ITS OWN window.

    A screener job's ``enabled_instruments`` is the loosest-filter superset over the scans visible in the
    job's window (rule superset-v1): the TRAIN window's for a stored optimization. A re-run on another
    window (a walk-forward out-of-sample test) can select names that only became selectable there (a 2024
    listing tested after a 2022-2023 train); with the train superset they are not loaded and the gate
    refuses the whole run (``ScreenerGateRefusal``: "candidates but have no bars in this run's price
    source"). The superset is therefore recomputed for the test window by the SAME function the launch
    uses (``rerun_handler.recompute_static_universe``: declared gene ranges, stored base settings, panel
    and exclusions). A symbol without cached bars is excluded from the screen and NAMED here and on the
    row (``screener_universe_recompute_note``) -- one uncached name does not void the test.

    A FIXED screen (``--screen-preset``: no screener genes, ``screener_opt.declared_ranges == {}``) is recomputed
    the same way from its stored preset criteria with no gene ranges (``rerun_handler.is_fixed_screen``); it
    used to refuse ("stores no screener gene ranges"), which ERRORed the cell after fold 1 had trained.

    Untouched: a non-screener block, and a block from before the superset rule (its legacy list is kept,
    as every re-run of such a row does)."""
    from ba2_providers.screener import universe_superset as _us
    if not bt_block.get("screener_opt") or bt_block.get("screener_universe_rule") != _us.RULE_ID:
        return bt_block
    from app.services.backtest.rerun_handler import recompute_static_universe
    out = recompute_static_universe(bt_block, parameter_ranges, row_id=f"opt {opt_id} {name_prefix}")
    note = out["_universe_recompute_note"]
    print(f"    {name_prefix}: static universe recomputed for the test window "
          f"{str(out['start_date'])[:10]}..{str(out['end_date'])[:10]}: {note['previous_size']} (train window) -> "
          f"{note['static_universe_size']} symbols (rule {_us.RULE_ID})")
    if note["excluded_for_missing_cache"]:
        print(f"    !! {name_prefix}: {len(note['excluded_for_missing_cache'])} selectable symbol(s) have no cached "
              f"bars and are EXCLUDED from this test (recorded on the row): "
              f"{', '.join(note['excluded_for_missing_cache'])}")
    return out


def _persist_top_backtests(opt_id: int, expert: str, n: int = 5, parallel: int = 1,
                            last_gen_full_results: Optional[Dict[str, Any]] = None, *,
                            candidates: Optional[List[tuple]] = None,
                            ranks: Optional[List[int]] = None,
                            name_prefix: str = "TOP",
                            extra_labels: Optional[List[str]] = None,
                            use_remote_workers: bool = True,
                            persisted_ids: Optional[List[tuple]] = None,
                            window: Optional[tuple] = None,
                            data_rebase: Optional[dict] = None,
                            expected_ranks: Optional[List[int]] = None) -> int:
    """Re-run the optimization's TOP-N distinct param sets and persist each as a tagged,
    saved Backtest (best params + their metrics) so the top performers are kept for
    comparison and to warm-start future optimizations. Returns how many were persisted.

    The keyword-only arguments let another SELECTION reuse this exact re-run + persist path
    (tools/persist_distinct_topn.py, the behaviour-distinct TOP-N). All default to the end-of-job
    behaviour, so the grid's own call is unchanged:
      * ``candidates`` -- ``(params, key, ga_fitness)`` tuples to persist INSTEAD of
        ``_rank_measured_candidates``' fitness-distinct top ``n``;
      * ``ranks`` -- the rank shown in each row's name, parallel to ``candidates`` (default
        1..len); ``name_prefix`` -- the name prefix (``TOP`` -> ``TOP3-<opt name>``);
      * ``extra_labels`` -- appended to the optimization's own labels on every persisted row;
      * ``use_remote_workers=False`` -- re-run on the local pool only, even when the
        optimization used remote workers;
      * ``persisted_ids`` -- a list this appends ``(rank, backtest_id)`` to per persisted row;
      * ``expected_ranks`` -- a list this extends with EVERY rank it owes (the measured candidates' ranks):
        with ``persisted_ids`` the caller sees which ranks a failed / raised / timed-out re-run left unsaved
        (``_finish_topn_persist``);
      * ``window`` -- ``(start, end)`` ISO dates that REPLACE the optimization's own run window
        for every re-run (walk-forward out-of-sample tests, tools/run_walk_forward.py). Nothing
        else about the trial changes (same ``decode_params`` + ``_build_daily_trial_config``,
        the screener hoisted state is derived from the overridden window), except that a screener
        job's static universe is recomputed for that window (``_test_window_static_universe``). The GA-fitness
        fidelity gate is skipped: it compares against a score earned on a DIFFERENT window.
        NOT an optimize path -- ``_assert_option_window_excludes_holdout`` guards only the
        optimize CLI handlers and is deliberately not consulted here (a re-run is a single
        measurement, not a search).
      * ``data_rebase`` -- the current command's data choices (``_data_rebase_from_optimize_args``),
        applied by ``_rebase_run_data`` after ``window``: a phase-A train job tested in phase B on the
        new data (goal2027 two-phase walk-forward); its market-condition snapshots are then validated
        by ``_check_rebased_market_conditions`` on the final (test-window universe) block. None keeps
        the stored data.

    The re-runs are the slow post-GA phase (~minutes each at 5min/multi-year). They are
    INDEPENDENT, so with ``parallel`` > 1 they fan out across a bounded local process pool
    (each worker returns the full results blob; the master does all the DB writes through its
    single session). Bounded to ``parallel`` to respect the per-run ~2.5GB universe-memo
    footprint — the same local cap the GA uses."""
    import json as _json
    from datetime import datetime as _dt
    import app.models  # noqa: F401
    from app.models.database import SessionLocal
    from app.models.backtest import Backtest
    from app.models.strategy import Strategy
    from app.models.strategy_optimization import StrategyOptimization
    from app.services.strategy_optimization_handler import _build_daily_trial_config, _build_hoisted_state  # noqa: SLF001
    from app.services.backtest.daily_backtest_handler import _persist_results  # re-run via _persist_trial_worker
    from app.services.strategy_param_space import decode_params

    # The top-N re-runs invoke the full run_daily_backtest per saved backtest — the same
    # per-bar ruleset/RM/order INFO spam the GA loop already suppresses. Nobody reads those
    # logs during a headless optimize, so silence them here too (global disable short-circuits
    # before LogRecord creation; floor is INFO so a failed re-run still surfaces at WARNING+).
    import logging as _logging
    _prior_disable = _logging.root.manager.disable
    _logging.disable(_logging.INFO)

    db = SessionLocal()
    try:
        opt = db.query(StrategyOptimization).filter(StrategyOptimization.id == opt_id).first()
        strat = db.query(Strategy).filter_by(id=opt.strategy_id).first()
        cfg = opt.optimization_config or {}
        bt_block = dict(cfg["backtest"])
        if window is not None:
            bt_block["start_date"], bt_block["end_date"] = str(window[0]), str(window[1])
        if data_rebase is not None:
            bt_block = _rebase_run_data(bt_block, data_rebase)
        if window is not None:
            bt_block = _test_window_static_universe(bt_block, opt.parameter_ranges, opt_id, name_prefix)
        if data_rebase is not None:
            # The new snapshots, checked on the block as it will run (test universe, window and clock).
            bt_block = _check_rebased_market_conditions(bt_block, data_rebase)
        # Apply the SAME screener hoisted state the GA scored each individual with, so the persisted
        # top-N are the actual optimized SCREENER runs (universe_source=screener + the per-individual
        # screener genes) — not static-universe runs. Without this the persisted top-N silently
        # diverge from their fitness (and from the UI "Load + run" / the in-place re-run).
        hoisted = _build_hoisted_state(bt_block) if bt_block.get("screener_opt") else None

        # Fixed (non-GA-tunable) settings this optimization pinned for the expert, e.g.
        # sizing_mode=risk_atr (see _EXPERT_OPT[...]["fixed_settings"]). These live only in
        # bt_block["experts"][i]["settings"], sourced from StrategyOptimization.optimization_config
        # -- a row that can be pruned by `server db-cleanup` long after this Backtest is "starred"
        # and kept. Stash them directly onto each persisted Backtest.strategy_params so a later
        # export/deploy (_derive_export_payload) doesn't depend on the optimization row surviving;
        # without this, a pruned optimization silently drops sizing_mode from the deploy and the
        # live instance ends up with zero safeguard stop-loss protection (see the PKE/CALX incident).
        _fixed_settings = {}
        for _spec in (bt_block.get("experts") or []):
            if isinstance(_spec, dict) and _spec.get("class") == expert:
                _fixed_settings = dict(_spec.get("settings") or {})
                break

        # Top-N param sets by DISTINCT fitness (fall back to best_params if all_results is thin).
        # The selection itself lives in _rank_measured_candidates so that excluding
        # non-measurements (stalled records) is unit-testable -- see the 2026-09-21 review, G1.
        last_gen_full_results = last_gen_full_results or {}
        if candidates is not None:
            ranked, _skipped_non_measured = list(candidates), 0
        else:
            ranked, _skipped_non_measured = _rank_measured_candidates(
                opt.all_results, n, opt.best_params, opt.best_fitness)
        if ranks is not None and len(ranks) != len(ranked):
            raise ValueError(f"ranks ({len(ranks)}) must match the candidates ({len(ranked)})")
        if expected_ranks is not None:
            expected_ranks.extend(list(ranks) if ranks is not None else range(1, len(ranked) + 1))
        _labels = list(bt_block.get("labels") or [])
        for _lab in extra_labels or []:
            if _lab not in _labels:
                _labels.append(_lab)
        if _skipped_non_measured:
            print(f"    top-N: skipped {_skipped_non_measured} non-measured (stalled) record(s) "
                  f"-- a stall is a diagnostic, not a candidate")
        if not ranked:
            print("    top-N: nothing to persist -- no MEASURED candidate (every trial stalled or "
                  "failed). No backtest was exported; the optimization row carries the reason.")
            return 0

        # 1) Build every re-run's spec in the MASTER (cheap: decode + config + display params).
        #    Store the raw optimized genes (for the "Optimized Parameters" display) AND the CONCRETE
        #    decoded ruleset that actually ran (buy/sell/exit trees + TP/SL) so Load/export can
        #    restore the optimized conditions directly. Keys mirror what _derive_export_payload reads.
        ready = []  # (rank, trial_cfg, strategy_params, full_results) -- no re-run needed
        specs = []  # (rank, trial_cfg, strategy_params) -- must be re-run (existing path)
        for _i, (params, trial_key_, ga_fitness_) in enumerate(ranked):
            rank = ranks[_i] if ranks is not None else _i + 1
            decoded = decode_params(strat, params)
            trial_cfg = _build_daily_trial_config(bt_block, decoded, hoisted,
                                                  option_trade_records=True)  # persisted top-N
            trial_cfg["name"] = f"{name_prefix}{rank}-{opt.name or expert}"
            if bt_block.get("_universe_recompute_note"):      # a test window's own superset: on the row's results
                trial_cfg["screener_universe_recompute_note"] = bt_block["_universe_recompute_note"]
            # Persist this top-N run's trading DB (orders/transactions/recommendations) to disk
            # for post-mortem inspection — the GA trials run RAM-only for speed. The path is keyed
            # by the trial's UNIQUE backtest_id, so concurrent re-runs never collide.
            trial_cfg["persist_trading_db"] = True
            # Carried onto the persisted row (migration 030) so the GA ranking is a stored
            # fact rather than something re-derived from one component metric.
            trial_cfg["ga_fitness"] = ga_fitness_
            strategy_params = dict(params)
            if _fixed_settings:
                strategy_params["expertFixedSettings"] = _fixed_settings
            # Unified rule model (migration 028): the CONCRETE decoded TradeRule lists that
            # actually ran (genes applied, disabled rules/actions pruned) — what Load/export
            # restores.
            if decoded.get("entry_rules") is not None:
                strategy_params["entryRules"] = decoded["entry_rules"]
            if decoded.get("exit_rules") is not None:
                strategy_params["exitRules"] = decoded["exit_rules"]
            buffered = last_gen_full_results.get(trial_key_) if trial_key_ else None
            if buffered is not None:
                ready.append((rank, trial_cfg, strategy_params, buffered))
            else:
                specs.append((rank, trial_cfg, strategy_params))
        if ready:
            print(f"    {len(ready)}/{len(ranked)} top individual(s) available from the GA's "
                  f"last generation (no re-run); re-running the remaining {len(specs)}.")

        # 2) Run the re-runs (the slow part) and persist each as a tagged, saved Backtest the moment
        #    it finishes — MASTER-only DB writes. Committing INCREMENTALLY (not collect-then-commit)
        #    keeps progress visible (1/N, 2/N, ...) so the persist phase doesn't look stalled, lets a
        #    crash keep the done ones, frees each (large) result blob as we go, and unblocks the next
        #    matrix job as soon as the last one lands. Fan the re-runs across a bounded local process
        #    pool (parallel > 1) AND, if the optimization used remote workers, THOSE workers too --
        #    reusing the same worker_ids the GA phase already resolved+synced, via the worker's
        #    ``/run-trial-full`` endpoint (which runs the identical ``_persist_trial_worker`` on the
        #    remote box, so a top-N re-run is byte-identical whether it lands local or remote). Only
        #    the trading-db post-mortem file lands on whichever box actually ran it -- the master
        #    still gets the full results blob either way.
        from app.services.strategy_optimization_handler import _persist_trial_worker, _resolve_workers
        from app.services.sync_client import push_backtest

        def _persist_one(rank, trial_cfg, strategy_params, out) -> bool:
            if not out or not out.get("ok"):
                print(f"    {name_prefix}{rank} re-run failed: {(out or {}).get('error', 'no result')}")
                return False
            if trial_cfg.get("screener_universe_recompute_note") and isinstance(out.get("results"), dict):
                out["results"]["screener_universe_recompute_note"] = trial_cfg["screener_universe_recompute_note"]
            bt = Backtest(
                name=trial_cfg["name"], model_id=None, engine_type="daily_expert",
                expert_name=expert, optimization_id=opt_id,
                labels=_labels or None,
                strategy_params=strategy_params,
                start_date=_dt.fromisoformat(str(bt_block["start_date"])),
                end_date=_dt.fromisoformat(str(bt_block["end_date"])),
                initial_capital=float(bt_block["initial_capital"]),
                status="running", started_at=_dt.now(),
            )
            # The row and WHO writes it, in one commit: a resume retires a half-written row only
            # once this writer is proven dead (optimization_resume.retire_dead_backtest).
            from app.services import optimization_resume as _R
            db.add(bt); db.flush()
            _R.register_backtest_writer(db, bt.id)
            db.commit(); db.refresh(bt)
            # Record BOTH fitness views onto the results blob before it is mapped to the row.
            # compute_fitness writes fitness_raw / fitness_robust / robustness INTO the dict it is
            # given, and _persist_results copies everything that is not a curve/trade list into
            # bt.results -- so this is what makes a persisted row decomposable ("was this genome
            # ranked up by its raw CAR, or did the concentration factor cut it?").
            # It runs on the MASTER because _persist_trial_worker deliberately returns the raw
            # engine blob and computes no fitness; doing it here covers the local pool, the remote
            # /run-trial-full path and the no-re-run (final-generation) rows identically.
            try:
                from app.services.strategy_fitness import compute_fitness as _cf
                from app.services.strategy_optimization_handler import rerun_fitness_divergence
                _rerun_fit = _cf(opt.fitness_metric, out["results"])
                # FIDELITY GATE. This row was chosen for `ga_fitness`; it is being saved with the
                # metrics of a run performed LATER, from a config rebuilt out of the stored
                # optimization_config with the screener hoisted state re-derived. If those two
                # scores disagree, the row is not the strategy that earned its rank -- and a row
                # that reads as finished, with plausible numbers, is exactly what somebody
                # deploys. Say so on the row and in the log rather than persisting it silently.
                _div = (None if window is not None
                        else rerun_fitness_divergence(trial_cfg.get("ga_fitness"), _rerun_fit))
                if _div is not None:
                    _pct = "n/a" if _div["pct"] is None else f"{_div['pct']:+.1f}%"
                    print(f"    !! {name_prefix}{rank} RE-RUN DIVERGED from its GA score: "
                          f"ga={_div['ga_fitness']:.6g} rerun={_div['rerun_fitness']:.6g} "
                          f"({_pct}). This row is NOT the strategy that earned that rank -- "
                          f"the stored optimization_config or the re-derived screener state has "
                          f"moved since the run. Re-verify before deploying it.")
                    # Onto the row: _persist_results copies non-curve keys into bt.results, so
                    # the warning survives the log and travels with the Backtest.
                    out["results"]["rerun_fitness"] = _div["rerun_fitness"]
                    out["results"]["ga_fitness_divergence"] = _div["delta"]
            except Exception as _e:  # noqa: BLE001 -- never lose a persisted row over telemetry
                print(f"    {name_prefix}{rank} fitness annotation failed: {_e!r}")
            _persist_results(db, bt, out["results"])
            # The GA's composite score for this genome (migration 030). It comes from the
            # OPTIMIZER, not the engine, so _persist_results (which maps `results`) cannot
            # supply it. Without this the TOP<n> name prefix is the only record of the ranking.
            if trial_cfg.get("ga_fitness") is not None:
                bt.ga_fitness = float(trial_cfg["ga_fitness"])
            bt.status = "completed"; bt.completed_at = _dt.now()
            bt.is_saved = True  # top performers of a job are kept
            db.commit()
            push_backtest(bt, db)
            if persisted_ids is not None:
                persisted_ids.append((rank, bt.id))
            return True

        persisted = 0
        for rank, trial_cfg, strategy_params, full_results in ready:
            if _persist_one(rank, trial_cfg, strategy_params, {"ok": True, "results": full_results}):
                persisted += 1
                print(f"    persisted {name_prefix}{rank} ({persisted}/{len(ranked)}) [no re-run]")
        remote_workers = (_resolve_workers(db, getattr(opt, "worker_ids", None))
                          if use_remote_workers else [])
        if remote_workers:
            from app.services.self_update import master_sync_policy
            from app.services.worker_client import ensure_synced
            _master_info = master_sync_policy()  # raises PackageGatingError: refuse, never gate silently off
            master_version = _master_info.get("app_version")
            _drift_seen: set = set()
            remote_workers = [w for w in remote_workers if ensure_synced(
                w, master_version, log=print,
                required_packages=_master_info.get("required_package_versions"),
                master_packages=_master_info.get("package_versions"), drift_seen=_drift_seen)]

        if not specs:
            return persisted
        import multiprocessing as _mp
        import os as _os
        from concurrent.futures import as_completed
        from concurrent.futures import TimeoutError as _FutureTimeout
        from app.services.strategy_optimization_handler import (
            _BACKEND_DIR, _WORKER_ENV_KEYS, _worker_init,
        )
        env = {k: _os.environ[k] for k in _WORKER_ENV_KEYS if _os.environ.get(k)}
        fitness_metric = opt.fitness_metric or "consistent_annual_return"
        # BOUND THE EXPORT (2026-09-21 review, G1). A re-run of an otherwise VALID candidate can
        # hang exactly like a GA trial, and this phase used to wait on it FOREVER: as_completed had
        # no timeout, and the `with` block's shutdown(wait=True) would block on the hung worker even
        # if the loop had returned. Same policy as the GA's stall recovery -- bounded window, drop
        # what has not finished, kill the pool rather than wait on it. This also removes the old
        # synchronous single-candidate branch, which had no bound at all.
        export_timeout = _topn_export_timeout_s()
        n_local, slots = _topn_export_slots(parallel, len(specs), remote_workers)
        print(f"    persisting top {len(specs)} across {n_local} local + "
              f"{len(remote_workers)} remote worker(s) (export bound {export_timeout:.0f}s)...")
        local_ex = _new_local_pool(n_local) if n_local else None
        # NO ThreadPoolExecutor for the remote attempts: its threads cannot be killed and Python
        # joins them at exit, which is how a timed-out remote call kept this launcher alive
        # (2026-09-21 recheck, H1). Daemon threads are abandoned instead.
        import time as _time
        export_deadline = _time.monotonic() + export_timeout
        try:
            # Round-robin each spec across every available slot (_topn_export_slots) -- with
            # n <= save-top (default 5) this just spreads a handful of re-runs across whatever
            # capacity is on hand, no need for real load balancing.
            futs = {}
            for idx, (rk, tc, sp2) in enumerate(specs):
                slot = slots[idx % len(slots)]
                fut = (local_ex.submit(_persist_trial_worker, tc) if slot == "local"
                       else _submit_daemon(_remote_then_local, slot, tc, fitness_metric,
                                           export_deadline))
                futs[fut] = (rk, tc, sp2)
            try:
                for fut in as_completed(futs, timeout=export_timeout):
                    rk, tc, sp2 = futs[fut]
                    try:
                        out = fut.result()
                    except Exception as exc:  # noqa: BLE001 — a dead remote/local worker must not abort the rest
                        print(f"    {name_prefix}{rk} re-run raised: {exc!r}")
                        continue
                    if _persist_one(rk, tc, sp2, out):
                        persisted += 1
                        print(f"    persisted {name_prefix}{rk} ({persisted}/{len(ranked)})")
            except _FutureTimeout:
                stuck = [rk for f, (rk, _, _) in futs.items() if not f.done()]
                print(f"    TOP-N export exceeded {export_timeout:.0f}s -- DROPPING {name_prefix}{stuck} "
                      f"(persisted {persisted}/{len(ranked)}). A hung re-run must not stop the "
                      f"matrix; the pool is killed rather than waited on.")
        finally:
            if local_ex is not None:
                _kill_executor(local_ex)
                try:
                    local_ex.shutdown(wait=False, cancel_futures=True)
                except Exception:  # noqa: BLE001 — teardown must never mask the export result
                    pass
        return persisted
    finally:
        db.close()
        _logging.disable(_prior_disable)


def _cmd_runs(args) -> int:
    from app.models.backtest import Backtest
    db = _runs_db()
    try:
        if args.runs_cmd == "prune":
            # Keep the best --keep runs per expert (by --metric, completed only); delete the
            # rest. Saved runs (is_saved) are ALWAYS kept and never counted against the budget.
            col = _METRIC_COL.get(args.metric)
            if col is None:
                sys.exit(f"ba2-test: unknown metric {args.metric!r}; use {sorted(_METRIC_COL)}")
            q = db.query(Backtest).filter(Backtest.status == "completed")
            if args.expert:
                q = q.filter(Backtest.expert_name == args.expert)
            rows = q.all()
            by_expert: dict = {}
            for r in rows:
                by_expert.setdefault(r.expert_name or "(none)", []).append(r)
            deleted = 0
            for expert, group in by_expert.items():
                keepers = [r for r in group if r.is_saved]
                cands = [r for r in group if not r.is_saved]
                cands.sort(key=lambda r: (getattr(r, col) if getattr(r, col) is not None else -1e9),
                           reverse=True)
                survivors = cands[: max(0, args.keep)]
                losers = cands[args.keep:]
                for r in losers:
                    db.delete(r)
                    deleted += 1
                print(f"{expert}: kept {len(survivors)} top + {len(keepers)} saved, "
                      f"deleted {len(losers)} (by {args.metric})")
            db.commit()
            print(f"-- pruned {deleted} run(s) total")
            return 0

        if args.runs_cmd == "stats":
            q = db.query(Backtest).filter(Backtest.status == "completed")
            if args.expert:
                q = q.filter(Backtest.expert_name == args.expert)
            if args.group is not None:
                q = q.filter(Backtest.optimization_id == args.group)
            rows = q.all()
            buckets: dict = {}
            key = (lambda r: r.optimization_id) if args.group is not None else (lambda r: r.expert_name or "(none)")
            for r in rows:
                buckets.setdefault(key(r), []).append(r)
            for k, group in sorted(buckets.items(), key=lambda kv: str(kv[0])):
                def _vals(c):
                    return [getattr(r, c) for r in group if getattr(r, c) is not None]
                shp = _vals("sharpe_ratio"); ret = _vals("total_return")
                best = max(shp) if shp else None
                avg = (sum(shp) / len(shp)) if shp else None
                label = ("opt#" + str(k)) if args.group is not None else str(k)
                print(f"{label}: n={len(group)} best_sharpe={best if best is None else round(best,2)} "
                      f"avg_sharpe={avg if avg is None else round(avg,2)} "
                      f"best_return={max(ret) if ret else None}")
            print(f"-- {len(rows)} run(s)")
            return 0

        if args.runs_cmd == "list":
            q = db.query(Backtest)
            if args.saved_only:
                q = q.filter(Backtest.is_saved == True)  # noqa: E712 (SQLAlchemy needs ==)
            if args.engine:
                q = q.filter(Backtest.engine_type == args.engine)
            if getattr(args, "expert", None):
                q = q.filter(Backtest.expert_name == args.expert)
            if getattr(args, "group", None) is not None:
                q = q.filter(Backtest.optimization_id == args.group)
            rows = q.order_by(Backtest.created_at.desc()).limit(args.limit).all()
            print(f"{'id':>5}  {'expert':<16} {'opt':>5} {'status':<10} {'ret%':>8} {'sharpe':>7} "
                  f"{'saved':<5} name")
            for r in rows:
                ret = f"{r.total_return:.2f}" if r.total_return is not None else "-"
                shp = f"{r.sharpe_ratio:.2f}" if r.sharpe_ratio is not None else "-"
                opt = str(r.optimization_id) if r.optimization_id is not None else "-"
                print(f"{r.id:>5}  {(r.expert_name or '-'):<16} {opt:>5} {(r.status or ''):<10} "
                      f"{ret:>8} {shp:>7} {('yes' if r.is_saved else 'no'):<5} {r.name}")
            print(f"-- {len(rows)} run(s)")
            return 0

        if args.runs_cmd == "save":
            r = db.query(Backtest).filter(Backtest.id == args.id).first()
            if r is None:
                sys.exit(f"ba2-test: run {args.id} not found")
            if args.name:
                r.name = args.name
            r.is_saved = True
            db.commit()
            print(f"saved run {r.id}: {r.name}")
            return 0

        if args.runs_cmd == "delete":
            r = db.query(Backtest).filter(Backtest.id == args.id).first()
            if r is None:
                sys.exit(f"ba2-test: run {args.id} not found")
            db.delete(r)
            db.commit()
            print(f"deleted run {args.id}")
            return 0

        if args.runs_cmd == "clear-unsaved":
            unsaved = db.query(Backtest).filter(Backtest.is_saved == False).all()  # noqa: E712
            n = len(unsaved)
            for r in unsaved:
                db.delete(r)
            db.commit()
            print(f"deleted {n} unsaved run(s)")
            return 0
        return 0
    finally:
        db.close()


# --- remote worker (PUSH model: the master dispatches trials to this server) ----------------
def _resolve_worker_names(names: list) -> list:
    """Resolve worker NAMES to {id,name,url,password} dicts against the local Worker table.

    The CLI runs on the master, so it reads the same DB the serve process configured. Exits if a
    name is unknown or has no URL/password (a worker must be added in the UI/API first)."""
    import app.models  # noqa: F401 — register ORM models
    from app.models.database import SessionLocal, init_db
    from app.models import Worker
    init_db()
    db = SessionLocal()
    try:
        out = []
        for n in names:
            w = db.query(Worker).filter(Worker.name == n, Worker.is_local == False).first()  # noqa: E712
            if not w:
                sys.exit(f"ba2-test: worker '{n}' not found (add it in Settings/the API first).")
            out.append({"id": w.id, "name": w.name, "url": w.url, "password": w.password})
        return out
    finally:
        db.close()


def _worker_ids_from_args(args) -> list:
    """Collect --worker (repeatable) + --workers a,b,c into a list of Worker ids (or [])."""
    names: list = []
    for n in (getattr(args, "worker", None) or []):
        names.append(n.strip())
    if getattr(args, "workers_csv", None):
        names.extend(s.strip() for s in args.workers_csv.split(",") if s.strip())
    names = [n for n in names if n]
    if not names:
        return []
    return [w["id"] for w in _resolve_worker_names(names)]


def _cmd_sync_cache(args) -> int:
    """Push the master's cache (diff, one tar stream) to a configured remote worker."""
    from app.services import worker_client
    worker = _resolve_worker_names([args.worker])[0]
    res = worker_client.push_cache(
        worker, history_source=args.ohlcv_history_source, log=print)
    print(json.dumps(res, indent=2, default=str))
    return 0


def _cmd_worker(args) -> int:
    """Run THIS machine as a remote worker SERVER the master pushes trials to.

    DB-less: exposes /run-trial (runs the hermetic backtest in a local process pool), /cache/push
    (receive the master's cache as a tar), /version + /update (stay in lock-step with the master),
    all gated by --password. The master dispatches trials and pushes cache to it.
    """
    from app.worker_server import run_worker_server
    password = args.password or os.getenv("BA2_WORKER_PASSWORD")
    if not password:
        sys.exit("ba2-test worker: --password (or $BA2_WORKER_PASSWORD) is required.")
    n_workers = args.workers or max(1, (os.cpu_count() or 2) - 1)
    run_worker_server(host=args.host, port=args.port, password=password, n_workers=n_workers)
    return 0


def _cmd_ml_search(args) -> int:
    """Stage-A custom ML model search on the MAG7 point-in-time panels (task type ``ml_model_search``; design
    docs/plans/2026-10-27-custom-ml-models-design.md). Trains on the 2025 folds only; writes trials.jsonl,
    predictions/ and result.json under --out."""
    from datetime import date as _date
    from pathlib import Path
    from ba2_common import config as _bc
    from app.services.ml_search import ensure_panels, handle_ml_model_search
    panels = ensure_panels(Path(args.panel_dir), _date.fromisoformat(args.panel_start),
                           _date.fromisoformat(args.panel_end), _bc.CACHE_FOLDER)
    res = handle_ml_model_search("cli-ml-search", {
        "panels": panels, "out_dir": args.out, "population": args.population, "generations": args.generations,
        "early_stop": args.early_stop, "early_stop_min_rel": args.early_stop_min_rel, "seed": args.seed,
        "parallel": args.parallel, "top_n": args.top_n,
        "darts_archs": [a.strip() for a in args.darts_archs.split(",") if a.strip()]})
    print(f"ml-search: {res['n_trials']} trials ({res['n_refused']} refused), {res['generations_run']} generations")
    for r in res["top"]:
        print(f"  {r['fitness']:+.4f}  excess {r['excess']:+.4f} naive {r['naive_excess']:+.4f} "
              f"cal {r['calibration']:.3f}  {r['label']}")
    return 0


def _ml_grid_report_only(directory: str) -> int:
    """``ba2-test ml-grid --report-only DIR``: rebuild report.md and dashboard.html from DIR/results.jsonl (the gate
    included) without running anything."""
    from pathlib import Path as _Path
    from app.services import ml_grid_report
    d = _Path(directory)
    if not (d / "results.jsonl").exists():
        print(f"ml-grid --report-only: {d / 'results.jsonl'} not found")
        return 2
    st = ml_grid_report.build_outputs(d, report=True)
    g = st["gate"]
    # No same-quote nesting inside an f-string: that is Python 3.12+ and the masters run 3.11.
    per_track = ", ".join(f"{t} {len(g['by_track'][t])}" for t in ("selection", "timing"))
    print(f"ml-grid --report-only: {st['n_rows']} rows, {st['n_errors']} unresolved errors, "
          f"{len(g['survivors'])} survivors ({per_track})")
    print(f"  report:    {d / ml_grid_report.REPORT_NAME}")
    print(f"  dashboard: {d / ml_grid_report.DASHBOARD_NAME}")
    return 0


#: The default groups of ``ba2-test ml-features`` - every registered group of ``ml_features.GROUPS`` (a test pins that).
ML_FEATURES_DEFAULT_GROUPS = "t,mtf,m,x,mac,f,ag,at,i,s"


def _ml_features_sector_overrides(items, no_sector: bool, symbols) -> dict:
    """The ``{symbol: sector}`` overrides of ``ml-features``: ``--sector-override SYM=Sector`` (repeatable), or ``--no-sector``
    (every symbol is an index / ETF); the two cannot be combined and an item without ``=`` is refused."""
    from app.services import ml_features as _mf
    items = list(items or [])
    if no_sector and items:
        raise SystemExit("ba2-test ml-features: --no-sector declares every symbol sectorless; it cannot be combined with "
                         "--sector-override")
    overrides = {}
    for item in items:
        sym, sep, sector = item.partition("=")
        if not sep or not sym.strip() or not sector.strip():
            raise SystemExit(f"ba2-test ml-features: --sector-override must be SYM=Sector, got {item!r}")
        overrides[sym.strip().upper()] = sector.strip()
    if no_sector:
        overrides = {s: _mf.NO_SECTOR for s in symbols}
    return overrides


def _ml_grid_eval_settings(args):
    """``{"eval_start": ..., "eval_end": ...}`` (only the given ones) from ``--eval-start`` / ``--eval-end``, None when
    neither is given. Dates must be ISO ``YYYY-MM-DD``, inside (DATA_START, EVAL_END] -- the evaluation starts after the
    history does and never past the last day of the data -- and the start before the end."""
    from datetime import date as _date
    from app.services import ml_grid_bounds as _g
    raw = {"eval_start": getattr(args, "eval_start", None), "eval_end": getattr(args, "eval_end", None)}
    given, parsed = {}, {}
    for key, text in raw.items():
        if text is None:
            continue
        flag = "--" + key.replace("_", "-")
        try:
            parsed[key] = _date.fromisoformat(text)
        except ValueError:
            raise SystemExit(f"ml-grid: {flag} must be a date YYYY-MM-DD, got {text!r}")
        if not _g.DATA_START < parsed[key] <= _g.EVAL_END:
            raise SystemExit(f"ml-grid: {flag} {text} is outside the allowed range: after {_g.DATA_START} (the data "
                             f"start) and up to {_g.EVAL_END}")
        given[key] = text
    start, end = parsed.get("eval_start", _g.EVAL_START), parsed.get("eval_end", _g.EVAL_END)
    if given and not start < end:
        raise SystemExit(f"ml-grid: --eval-start ({start}) must be before --eval-end ({end})")
    return given or None


def _cmd_ml_grid(args) -> int:
    """Stage-1 grid of the ML exploration v2 (task type ``ml_grid``, app/services/ml_grid.py): every cell of --config x
    its seeds as out-of-sample walk-forward signals, scored per track with shuffle controls. Resumes: finished
    (cell_key, seed) rows of --out/results.jsonl are skipped."""
    if getattr(args, "report_only", None):                       # before the grid runner is imported
        return _ml_grid_report_only(args.report_only)
    from app.services.ml_grid import factor_effects, handle_ml_grid, read_results
    if args.config is None or args.out is None or args.cpu_slots is None:
        raise SystemExit("ml-grid: --config, --out and --cpu-slots are required unless --report-only DIR is given")
    payload = {"config_path": args.config, "cells": None, "out_dir": args.out, "cpu_slots": args.cpu_slots,
               "gpu_slots": args.gpu_slots, "limit_cells": args.limit_cells, "cache_root": args.cache_root,
               "settings": _ml_grid_eval_settings(args), "cores": args.cores if args.cores is not None else (os.cpu_count() or 1),
               "rerun_mismatched": args.rerun_mismatched,
               "retry_timeouts": args.retry_timeouts}
    try:
        res = handle_ml_grid("cli-ml-grid", payload)
    except KeyboardInterrupt:
        print("ml-grid: interrupted (Ctrl-C). The rows already written are kept; run the same command to resume.")
        return 130
    if res["cancelled"]:
        print("ml-grid: cancelled; run the same command to resume.")
    print(f"ml-grid: {res['done']} rows written, {res['errors']} errors, {res['skipped_existing']} already finished "
          f"-> {res['out_dir']}")
    rows = read_results(f"{args.out}/results.jsonl")
    for track in ("selection", "timing"):
        if any(r.get("track") == track for r in rows):
            fx = factor_effects(rows, track)
            print(f"  top cells ({track}, mean - std of the primary over seeds; {len(fx['excluded'])} excluded for "
                  f"coverage / near-constant models; deterministic families ran once, their std of 0 is built in):")
            for _, c in fx["cells"].head(5).iterrows():
                print(f"    {c['score']:+.4f}  mean {c['mean']:+.4f} std {c['std']:.4f}  {c['cell_key']} "
                      f"{c['target']} h{c['horizon']} {c['family']} {c['train_months']} {c['groups']}")
    return 1 if res["errors"] else 0


def _cmd_ml_features(args) -> int:
    """Build (or find up to date) the point-in-time DAILY feature store (ML exploration v2, app/services/ml_features.py):
    features.parquet + meta + coverage report under --out. With --membership-top-n the X ranks and the breadth use the
    per-session universe of the metric store (survivor-only, 2020+); without it the symbols file IS the universe (NDQ30)."""
    from datetime import date as _date
    from ba2_common import config as _bc
    from app.services import ml_features as _mf
    from app.services import ml_panel as _mp
    from app.services import ml_universe as _mu
    import pandas as _pd

    symbols = _parse_symbols_arg("@" + args.symbols_file)
    first, last = _date.fromisoformat(args.start), _date.fromisoformat(args.end)
    groups = [g.strip() for g in args.groups.split(",") if g.strip()]
    overrides = _ml_features_sector_overrides(args.sector_override, args.no_sector, symbols)
    membership = None
    if args.membership_top_n:
        sessions = _pd.DatetimeIndex(_pd.to_datetime(_mp.regular_sessions(first, last)["session"]))
        membership = _mu.membership_from_universe(sessions, args.membership_top_n, args.purpose,
                                                   store_dir=_mu.store_dir_for(_bc.CACHE_FOLDER))
    res = _mf.ensure_feature_store(args.out, symbols, first, last, groups, membership, cache_root=_bc.CACHE_FOLDER,
                                   chunk_size=args.chunk_size, sector_overrides=overrides, min_share=args.min_share,
                                   force=args.force, holdout=args.holdout)
    print(f"ml-features: {res['status']} -> {res['out_dir']} ({len(res['symbols'])} symbols"
          + (f", {res['rows']} rows in {res['seconds']}s" if res["status"] == "built" else "") + ")")
    for sym, reason in res["refused"].items():
        print(f"  refused {sym}: {reason}")
    for sym, reason in res["transient"].items():
        print(f"  transient (may clear after a cache refresh; informational) {sym}: {reason}")
    return 1 if res["refused"] else 0                       # a permanently refused symbol is not silently dropped


def _add_robust_fitness_args(p) -> None:
    """``--robust-fitness`` / ``--no-robust-fitness`` on an optimize command. DEFAULT: ON.

    Shared by `optimize` and `optimize-batch` so the two can never drift -- a driver that
    dispatches through the batch command must not be ranking on a different objective from the
    same driver's per-job `optimize` calls.

    DEFAULT-ON since 2026-09-17. It was opt-in for a year and no grid driver passed it, so the
    option stage-1 discovery run ranked its whole search on the RAW metric: its elite reached
    43-58%%/yr at 61-94%% drawdown with nothing asking whether that was an edge or two trades
    carrying the book -- the same concentration the 2026-08-16 audit found in 81 of 84 goal2020
    results. Turning it on by default is what makes that mistake structurally impossible; the
    companion guard is in strategy_optimization_handler (a checkpoint may not be resumed under a
    different setting, see _assert_checkpoint_robustness_matches).
    """
    p.add_argument("--robust-fitness", dest="robust_fitness", action="store_true", default=True,
                   help="Rank on the ROBUSTNESS-ADJUSTED fitness rather than the raw metric -- "
                        "ON BY DEFAULT since 2026-09-17, so this flag is now only an explicit "
                        "restatement of the default. The metric is multiplied by a concentration "
                        "factor (how much of net P&L came from the top 1/5 trades), a Monte-Carlo "
                        "factor (1000-path bootstrap of the trade sequence; penalises a genome "
                        "whose 5th-percentile path loses money) and a spread factor (fraction of "
                        "profit surviving a wider spread), so a big winner that is not "
                        "reproducible stops being rewarded. BOTH numbers are stored "
                        "(fitness_raw + fitness_robust + every robustness component), but scores "
                        "are NOT comparable across this setting.")
    p.add_argument("--no-robust-fitness", dest="robust_fitness", action="store_false",
                   help="Rank on the RAW metric (the pre-2026-09-17 default). Use it to reproduce "
                        "or resume a run scored without the robustness adjustment -- resuming a "
                        "checkpoint under a different setting is REFUSED, and this is one of the "
                        "two ways out of that refusal (the other is a new job name). Scores "
                        "produced with and without it are NOT comparable.")


def _add_market_condition_args(p) -> None:
    """``--market-condition-profile`` / ``--market-condition-manifest`` on an optimize command.

    Both default to OFF: an existing command line keeps emitting exactly today's rules, today's
    genes and today's stored config. The manifest is required whenever a profile is on -- see
    ``_apply_market_conditions`` for why a per-trial computation is not an acceptable fallback.
    """
    p.add_argument("--market-condition-profile", default=_MARKET_CONDITION_NONE,
                   metavar="none|<profile>[,<profile>...]",
                   help="Append the market-condition entry gates of one or more REGISTERED "
                        "profiles (ba2_common.core.market_conditions.PROFILES, e.g. "
                        "ohlcv-v1,ta-structure-v1) to every option structure's INITIAL-ENTRY "
                        "tree: one mode gene per searched field (off/below/above, or "
                        "off/<value> for a categorical one) plus the threshold gene of a numeric "
                        "one. Default 'none' = exactly today's rules and genes. "
                        "Population/generations are NOT scaled by the profile(s).")
    p.add_argument("--market-condition-manifest", default=None,
                   metavar="DIGEST[,DIGEST...]|<profile>=DIGEST,...",
                   help="The prepared snapshot every trial reads, ONE PER PROFILE "
                        "(tools/warm_market_conditions.py plan/build/verify/prepare-host prints "
                        "each). Bare digests are matched to --market-condition-profile in order; "
                        "profile=digest pairs are explicit. REQUIRED with a profile: without it "
                        "each worker would compute the indicators from whatever cache it "
                        "happened to hold. Refused at launch when it does not cover the run's "
                        "universe.")
    p.add_argument("--iv-quality-max-run", type=int, default=None, metavar="SESSIONS",
                   help="iv-v1 only: refuse a symbol whose IV30/IV60 is unknown for more than this many "
                        "consecutive sessions of the run while the stock trades (default "
                        "market_condition_iv_quality.MAX_RUN = 20).")
    p.add_argument("--iv-quality-max-rate", type=float, default=None, metavar="SHARE",
                   help="iv-v1 only: ... or on more than this share of them (default MAX_RATE = 0.40).")
    p.add_argument("--iv-quality-accept", default=None, metavar="SYM[,SYM...]",
                   help="iv-v1 only: symbols whose chain-quality breach is ACCEPTED explicitly (reported "
                        "and recorded on the run, not refused).")
    p.add_argument("--benchmark-regime-gates", action="store_true", default=False,
                   help="OPT-IN, option structures (O_*, groups, O_WHEEL) and the equity S1-S7 "
                        "(goal2027; refused for any other key). Append two SPY-regime entry gates "
                        "to every member's / equity entry rule's "
                        "INITIAL-ENTRY tree: <member>-spy-trend (off/up/pullback/bear_rally/down/"
                        "above_200/below_200) and <member>-spy-vol (off/calm/normal/stressed/"
                        "not_stressed/not_calm), one categorical mode gene each (2 added genes "
                        "per member; population/generations are NOT scaled). The SPY series is "
                        "the job's own ohlcv history source. Folds into the job identity in "
                        "tools/run_options_matrix.py. Absent = today's rules and genes.")
    p.add_argument("--pullback-gates", action="store_true", default=False,
                   help="OPT-IN, equity S1-S7 only (goal2027 design 2026-11-10 part 3; refused for any "
                        "other key). Append the per-symbol pullback entry gates to every entry tree: "
                        "<kind>-pb-rsi (period 2-5 gene; Wilder RSI of finished daily closes), <kind>-pb-below-high "
                        "(percent below the 20-day high) and <kind>-pb-vs-sma200 (price vs SMA200 in "
                        "percent), each with an off/below/above mode gene and a threshold gene (7 "
                        "added genes per strategy; S1's tiers share them). Absent = today's rules.")
    p.add_argument("--regime-split-entry", default=None, choices=_REGIME_SPLIT_SCOPES, metavar="SCOPE",
                   help="OPT-IN, equity S1-S7 only; REQUIRES --benchmark-regime-gates. ONE ruleset with TWO "
                        "sections: every initial-entry rule becomes an UP rule (spy-trend pinned to above_200) "
                        "followed by a DOWN rule (pinned to below_200), mutually exclusive, the DOWN copy with "
                        "its own '-dn' genes. SCOPE: 'context' = the market/spy-vol/pullback leaves; 'entry' = "
                        "also the expert's own signal-threshold leaves; 'all' = also the entry rule's own "
                        "toggle and action parameters (exits stay shared). Absent = today's rules.")
    p.add_argument("--market-exit", default=None, metavar="KIND[,KIND...]",
                   help="EQUITY (S1-S7) ONLY. Append market-condition EXIT/STOP/TP rules "
                        "(kinds: exit,stop,tp -- ba2_common.core.market_condition_templates."
                        "MARKET_EXIT_KINDS) to the strategy's exit list, AFTER its existing "
                        "exits (but before a terminal catch-all floor stop, which would "
                        "otherwise shadow them). Each rule is off by default behind its own "
                        "rule-level toggle gene. exit,stop,tp require --market-condition-profile and "
                        "--market-condition-mode searched (the default). Two more kinds need neither: "
                        "'rsi' (close when the pullback RSI, period searched, has recovered above 50..90; shorts "
                        "mirror) and 'spy' (REQUIRES --benchmark-regime-gates: while SPY is below its 200-day, "
                        "adjust the stop from the open price by -2..0%%; shorts mirror; with --regime-split-entry "
                        "it only touches positions the SPY-up section opened).")
    p.add_argument("--market-condition-mode", default=_MARKET_CONDITION_MODE_SEARCHED,
                   choices=(_MARKET_CONDITION_MODE_SEARCHED, _MARKET_CONDITION_MODE_ALL_OFF),
                   help="'searched' (default): the market entry gates and any --market-exit "
                        "rules are GA genes. 'all-off': the matched CONTROL arm for a "
                        "--market-condition-profile run -- every market gene is frozen off (no "
                        "leaf/rule is appended at all), byte-identical to profile 'none' for "
                        "both the entry gates and the exits, while the run still pins/validates "
                        "the same manifest and writes the same market_condition_profile expert "
                        "setting, so the control pays the same data-supply cost as the "
                        "treatment. Run the SAME seed/population/generations as the matched "
                        "'searched' job to isolate what the market conditions add.")
    p.add_argument("--search-sl-loosen", action="store_true", default=False,
                   help="Search allow_ruleset_sl_loosen (MarketExpertInterface, default False) "
                        "as ONE model:* gene (int 0/1, decoded through coerce_bool to a real "
                        "bool by every reader). NOT a market-condition gene (design D6) -- it is "
                        "added in BOTH the searched and all-off arms, so the market-condition "
                        "comparison isolates one variable. Refused on a bypass expert "
                        "(FactorRanker): it has no classic ruleset stop-loss to loosen.")


def main(argv: "list | None" = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    _enter_backend()

    # Default cache locations for the data-build commands. Resolved from the shared
    # ba2_common config so NOTHING is cached inside the repo: screener caches under
    # the trade bucket, options under common. All remain overridable via the flags.
    try:
        from ba2_common.config import (
            SCREENER_STORE_DIR as _DEFAULT_SCREENER_STORE_DIR,
            OPTIONS_CACHE_DB as _DEFAULT_OPTIONS_CACHE_DB,
        )
    except Exception:  # pragma: no cover - ba2_common always installed in practice
        _DEFAULT_SCREENER_STORE_DIR = None
        _DEFAULT_OPTIONS_CACHE_DB = None

    # The two option READERS a run can be served by (backtest/options_store.py). Taken from the
    # seam rather than spelled out here so a third store cannot exist without the CLI offering it.
    from app.services.backtest.options_store import OPTIONS_STORES as _OPTIONS_STORES
    from app.services.backtest.options_store import STORE_ALIASES as _STORE_ALIASES
    # Superseded names ('parquet' -> 'tastytrade') stay ACCEPTED on the CLI: every archived
    # optimization_config, the older drivers and the runbooks say 'parquet', and
    # _apply_options_store resolves the alias before it reaches the run.
    _STORE_CHOICES = list(_OPTIONS_STORES) + sorted(_STORE_ALIASES)

    p = argparse.ArgumentParser(prog="ba2-test", description="BA2 Test Platform CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)

    ab = sub.add_parser("abandon-interrupted",
                        help="Give up an interrupted / failed optimization (or a half-written re-run "
                             "Backtest) cleanly: renamed and kept, checkpoint retired (payload kept), "
                             "run marked ended. COSTS the finished trials: the next start trains from "
                             "generation 0. Refused while its run is live or paused.")
    _abt = ab.add_mutually_exclusive_group(required=True)
    _abt.add_argument("--name", help="the job name (its single non-completed optimization)")
    _abt.add_argument("--id", type=int, help="the optimization id")
    _abt.add_argument("--backtest-id", type=int, help="a non-completed re-run Backtest row")
    ab.add_argument("--reason", required=True, help="recorded on the row")
    ab.add_argument("--confirm-not-running", action="store_true",
                    help="you checked that no process runs it (needed when its run cannot be judged)")
    s = sub.add_parser("serve", help="Launch the API and/or the React frontend.")
    s.add_argument("--mode", default="both", choices=["both", "back", "front"],
                   help="What to start: both (default), back (API only), front (Vite UI only).")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8000, help="Backend API port (default 8000).")
    s.add_argument("--frontend-port", type=int, default=5173, help="Vite dev-server port (default 5173).")
    s.add_argument("--reload", action="store_true")

    # backtest: parse_known_args so the rest passes through to run_daily_backtest.
    sub.add_parser("backtest", help="Run a daily expert backtest (args forwarded to run_daily_backtest).",
                   add_help=False)

    fc = sub.add_parser("fetch-cache", help="Populate the as-of OHLCV cache.")
    fc.add_argument("--symbols", required=True, help="Comma-separated symbols, or @file.")
    fc.add_argument("--timeframes", default="1d", help="Comma-separated intervals (default 1d).")
    fc.add_argument("--start", required=True, help="ISO start date.")
    fc.add_argument("--end", required=True, help="ISO end date.")
    fc.add_argument("--provider", default="fmp", help="OHLCV provider (default fmp).")
    fc.add_argument("--workers", type=int, default=5)

    pw = sub.add_parser("prewarm",
                        help="Pre-build the per-symbol FMP history disk cache for the grid experts "
                             "(ratings/earnings/insider) before the GA pool spawns.")
    pw.add_argument("--symbols", default=None,
                    help="Comma-separated symbols, or @file. Optional with --screener-panel.")
    pw.add_argument("--screener-panel", action="store_true",
                    help="Also build / refresh the SCREENER SIMULATION data (criteria live-daily-v2) for the universe "
                         "of --screener-store: the vendor's share table (1 call) and per-symbol share history, the "
                         "market-cap / float caches, and the daily criteria panel under <cache>/screener/daily_panel "
                         "(~0.8 GB; remote workers receive it with `cache push`). Uses --start/--end as the job "
                         "window (the panel always covers 2019-03-01..today). Resumable.")
    pw.add_argument("--screener-store", default=None,
                    help="Metric-store directory whose symbols are the screener universe (with --screener-panel).")
    _add_estimates_source_arg(pw)
    _add_option_history_source_arg(pw)
    pw.add_argument("--ohlcv-history-source", choices=["fmp", "alpaca"], default=None,
                    help="OHLCV history the --screener-panel is built from (REQUIRED with --screener-panel, no default): "
                         "a derived store names its history and a job refuses a panel built from the other one.")
    pw.add_argument("--force-panel", action="store_true",
                    help="Re-fetch the vendor share table and rebuild the panel even if they look fresh.")
    pw.add_argument("--experts", default="FMPRating,FMPEarningsDrift,FMPInsiderClusterBuy",
                    help="Comma-separated experts to pre-warm. Supported (from the shared "
                         f"fetcher table): {', '.join(EXPERT_NAMES)}. Default: the 3 core "
                         "rating/signal experts (pass the others explicitly).")
    pw.add_argument("--workers", type=int, default=5, help="Parallel fetch threads (default 5).")
    pw.add_argument("--end", default=None,
                    help="ISO end date for the earnings/insider in-Python filter (default today).")
    pw.add_argument("--start", default=None,
                    help="ISO start date. Only consumed by FMPSenateTraderWeight, to proactively "
                         "compute trader-skill scores for every trading day in [start, end] instead "
                         "of leaving them to lazy per-trial computation (see _do_senate_scores). "
                         "Ignored by the other experts.")
    pw.add_argument("--fractionable-max-age-hours", type=float, default=24.0,
                    help="Refresh the on-disk fractional-share eligibility map (one bulk Alpaca "
                         "/v2/assets call) only when it is older than this (default 24h, the live "
                         "account's cache TTL). Read by experts with allow_fractional_shares on.")
    pw.add_argument("--fred-max-age-hours", type=float, default=24.0,
                    help="Refresh a FRED macro series only when its cache file is older than "
                         "this (default 24h, matching the API handler). Only consumed when "
                         "DeterministicScorer is being warmed.")

    bm = sub.add_parser("build-screener-metrics", help="Build/extend the screener METRIC store (parquet).")
    bm.add_argument("--store", default=_DEFAULT_SCREENER_STORE_DIR,
                    help=f"Path to the parquet metric-store dir (default {_DEFAULT_SCREENER_STORE_DIR}).")
    bm.add_argument("--ohlcv-history-source", required=True, choices=["fmp", "alpaca"],
                    help="OHLCV history the store (and its --daily-panel) is built from. REQUIRED, no default: the "
                         "store records it in build_manifest.json and a job refuses a store built from the other one.")
    bm.add_argument("--start", required=True)
    bm.add_argument("--end", required=True)
    bm.add_argument("--market-cap-min", type=float, required=True, help="LOOSEST cap bound (shortlist superset).")
    bm.add_argument("--price-min", type=float, default=0.0)
    bm.add_argument("--volume-min", type=float, default=0.0)
    bm.add_argument("--cadence-days", "--cadence", dest="cadence_days", type=int, default=7,
                    help="Scan cadence in days (default 7 = weekly; use 1 for a DAILY store, e.g. for "
                         "FactorRanker byte-identical daily ranking). Match the analysis schedule.")
    bm.add_argument("--drop-days", type=int, default=5,
                    help="Lookback window (trading days) for the price_drop_pct metric = drop from the "
                         "trailing-window peak. MUST be >= 2 — with 1 the peak window is just today, so "
                         "price_drop_pct is always 0 and any price_drop_pct>0 screen selects nothing "
                         "(default 5 ~= 1 week).")
    bm.add_argument("--max-lookback", type=int, default=30,
                    help="Max lookback window (trading days) for the OPTIMIZABLE price-drop metric: "
                         "stores price_drop_pct_2..max columns so the GA can search the window Y<=max "
                         "from ONE store (no rebuild per value). Default 30 (~6 weeks).")
    bm.add_argument("--workers", type=int, default=8,
                    help="Parallel per-symbol fetch threads (default 8). Historical market-cap + "
                         "float fetches are disk-cached, so re-builds are fast regardless.")
    bm.add_argument("--daily-panel", action="store_true",
                    help="After the store is built, also produce the screener-simulation data for its universe "
                         "(vendor share table + history, daily criteria panel): same as "
                         "`ba2-test prewarm --screener-panel --screener-store <store>`.")
    bm.add_argument("--symbols-file", default=None, metavar="PATH",
                    help="Build EXACTLY the symbols in this file (one per line): no market-cap/price/"
                         "volume floors, no live-screener universe. Static metadata comes from one "
                         "screener call restricted to the list; the file path + sha256 are recorded "
                         "in build_manifest.json so the build is reproducible.")
    bm.add_argument("--allow-stale-symbols", default=None, metavar="SYM[,SYM...]|@FILE",
                    help="EXPLICIT opt-in for symbols whose cached last OHLCV bar is >10 days before "
                         "--end (the build otherwise REFUSES, listing them). Only for genuinely "
                         "delisted names; they are recorded in <store>/build_manifest.json and "
                         "their rows still stop 7 days after the last bar.")

    rs = sub.add_parser("recompute-screener-drops",
                        help="CACHE-ONLY rebuild of an existing store's price-drop columns (no FMP).")
    rs.add_argument("--store", default=_DEFAULT_SCREENER_STORE_DIR,
                    help=f"Path to the parquet metric-store dir (default {_DEFAULT_SCREENER_STORE_DIR}).")
    rs.add_argument("--max-lookback", type=int, default=30,
                    help="Max lookback window for the price_drop_pct_2..max columns (default 30).")
    rs.add_argument("--drop-days", type=int, default=5,
                    help="Window for the legacy price_drop_pct column (default 5; MUST be >= 2).")

    fo = sub.add_parser("fetch-options", help="Build the offline options cache from Alpaca.")
    fo.add_argument("--underlyings", required=True, help="Comma-separated symbols, or @file.")
    fo.add_argument("--start", required=True, help="ISO start date (>= 2024-01-18, Alpaca options-history floor).")
    fo.add_argument("--end", required=True, help="ISO end date.")
    fo.add_argument("--cache-db", default=_DEFAULT_OPTIONS_CACHE_DB,
                    help=f"Path to the options-history SQLite cache (default {_DEFAULT_OPTIONS_CACHE_DB}).")
    fo.add_argument("--feed", default="indicative", help="Option chain feed (default indicative).")
    fo.add_argument("--workers", type=int, default=None,
                    help="Parallel underlyings (ThreadPoolExecutor; default $OPTIONS_FETCH_WORKERS or 6). "
                         "Each Alpaca call backs off + retries on transient drops.")
    fo.add_argument("--no-resume", action="store_true",
                    help="Re-fetch every underlying even if already cached (default: resume — skip "
                         "underlyings already in option_chain).")
    fo.add_argument("--live", action="store_true",
                    help="Authenticate contract discovery against the LIVE Alpaca environment "
                         "instead of paper — required when the resolved key is a live-only "
                         "account's (paper=True gets 40110000 'request is not authorized'). "
                         "Read-only (GetOptionContractsRequest), places no orders.")

    cc = sub.add_parser("cache-clear", help="Clear cache (all, or one type).")
    cc.add_argument("--type", default=None, help="Cache type to clear (omit = all).")
    cc.add_argument("--before", default=None, help="Only clear entries older than this ISO date.")

    sub.add_parser("cache-usage", help="Show cache disk usage per type.")

    # replay: offline replay of an exported live-capture session (spec step 3).
    rpl = sub.add_parser("replay", help="Offline replay of a recorded live session bundle.")
    rplsub = rpl.add_subparsers(dest="replay_cmd", required=True)
    rpi = rplsub.add_parser("inventory",
                            help="What the session contains (counts, coverage, gaps).")
    rpi.add_argument("--bundle", required=True, help="Exported session directory.")
    rpi.add_argument("--out", default=None, help="Write inventory.json/.md here.")
    rpc = rplsub.add_parser(
        "checkout",
        help="Create a git worktree at the recorded revision with the recorded uncommitted "
             "patch applied, so the recording can be replayed on its own code.")
    rpc.add_argument("--bundle", required=True, help="Exported session directory.")
    rpc.add_argument("--into", required=True, help="New worktree path (must not exist/be empty).")
    rpc.add_argument("--repo", default=None,
                     help="Repository to add the worktree to (default: this checkout).")
    rpc.add_argument("--allow-capped-untracked", action="store_true",
                     help="Proceed even when an untracked file's content was too large to store.")
    rpx = rplsub.add_parser(
        "export",
        help="Export one session of a replay store as a bundle. READ-ONLY on the store.")
    rpx.add_argument("--store", required=True, help="Replay store directory (has index.sqlite).")
    rpx.add_argument("--session", required=True, help="Session id to export.")
    rpx.add_argument("--out", required=True, help="Bundle directory to write.")
    rpp = rplsub.add_parser(
        "prune",
        help="Delete the sessions of a replay store older than --keep-days, then the object files no "
             "remaining session reaches. A PREVIEW unless --yes is given. Operator-run, never automatic; safe while the live app writes "
             "(open sessions and young objects are never touched).")
    rpp.add_argument("--store", required=True, help="Replay store directory (has index.sqlite).")
    rpp.add_argument("--keep-days", required=True, type=int, help="Keep sessions that ended within this many days.")
    rpp.add_argument("--dry-run", action="store_true",
                     help="Print what would be deleted; delete nothing (this is the default without --yes).")
    rpp.add_argument("--yes", action="store_true", help="Actually delete. Without it the command only previews.")
    rpe = rplsub.add_parser("experts",
                            help="Re-run _process on each recorded bundle and diff the result.")
    rpe.add_argument("--bundle", required=True, help="Exported session directory.")
    rpe.add_argument("--out", default=None, help="Write the report here.")
    rpg = rplsub.add_parser("gather",
                            help="Re-run the live _gather against the recorded provider tape.")
    rpg.add_argument("--bundle", required=True, help="Exported session directory.")
    rpg.add_argument("--out", default=None, help="Write the report here.")
    rpo = rplsub.add_parser(
        "option-selection",
        help="Re-run each recorded option entry / close action on its tape of broker reads "
             "and compare contracts, limit, quantity, trade record and refusal exactly.")
    rpo.add_argument("--bundle", required=True, help="Exported session directory.")
    rpo.add_argument("--out", default=None,
                     help="Write option_selection.md/.json into this directory.")
    rpd = rplsub.add_parser(
        "decision",
        help="Re-run each recorded stock decision pass (enter-market / open-positions) on its tape: "
             "selection, rules and gates, sizing, order build, TP/SL and account effects, compared "
             "exactly.")
    rpd.add_argument("--bundle", required=True, help="Exported session directory.")
    rpd.add_argument("--out", default=None, help="Write decision.md/.json into this directory.")
    rph = rplsub.add_parser(
        "historical",
        help="Re-run each recorded analysis through analyze_as_of against a PINNED cache "
             "root and diff the inputs and the recommendation. Offline.")
    rph.add_argument("--bundle", required=True, help="Exported session directory.")
    rph.add_argument("--cache-root", required=True,
                     help="The pinned cache root to reconstruct from (what `replay warm` "
                          "filled). Read-only; a root with no pin manifest answers "
                          "revision_unknown, because nothing recorded its revisions.")
    rph.add_argument("--out", default=None, help="Write the report here.")
    rph.add_argument("--timeout", type=float, default=None,
                     help="Seconds the reconstruction child may take (default: scales with "
                          "the number of analyses). A child that runs out of time still "
                          "reports everything it committed; the rest name the timeout.")
    rpw = rplsub.add_parser(
        "warm-plan",
        help="What a bundle's analyses need that a cache root does not hold. NO network.")
    rpw.add_argument("--bundle", required=True, help="Exported session directory.")
    rpw.add_argument("--cache-root", required=True, action="append", dest="cache_root",
                     help="Cache root to inspect READ-ONLY. Repeatable; the FIRST is the "
                          "writable root a warm would fill, the rest are shared roots that "
                          "can satisfy a requirement but are never written to.")
    rpw.add_argument("--as-of-now", default=None,
                     help="ISO instant to measure staleness against (default: now, UTC). Pass "
                          "the session's own time to reproduce an earlier plan exactly.")
    rpw.add_argument("--out", default=None, help="Write the plan JSON here.")
    rpm = rplsub.add_parser(
        "warm", help="Execute a warm plan: download only what it lists as missing or stale.")
    rpm.add_argument("--plan", required=True, help="A plan JSON written by `replay warm-plan`.")
    rpm.add_argument("--workers", type=int, default=2,
                     help="Warm worker threads (default 2, the pilot value).")
    rpm.add_argument("--allowance-mib", type=float, default=100.0,
                     help="Daily download allowance in MiB (default 100, the pilot value).")
    rpm.add_argument("--indicator-ohlcv-provider", default="yfinance",
                     help="Registry name of the OHLCV provider the INDICATOR stack reads "
                          "(default yfinance, the live host's wiring). Price-series "
                          "requirements name their own provider and ignore this.")

    # runs: manage tracked backtest runs (the shared `backtests` results table).
    rp = sub.add_parser("runs", help="List / save / delete tracked backtest runs.")
    rsub = rp.add_subparsers(dest="runs_cmd", required=True)
    rl = rsub.add_parser("list", help="List tracked runs (newest first).")
    rl.add_argument("--limit", type=int, default=50)
    rl.add_argument("--saved-only", action="store_true", help="Only runs marked saved.")
    rl.add_argument("--engine", default=None, help="Filter by engine_type (ml/daily_expert).")
    rl.add_argument("--expert", default=None, help="Filter by expert_name.")
    rl.add_argument("--group", type=int, default=None, help="Filter by optimization_id.")
    rs = rsub.add_parser("save", help="Mark a run saved (survives clear-unsaved).")
    rs.add_argument("id", type=int)
    rs.add_argument("--name", default=None, help="Optionally rename the run.")
    rd = rsub.add_parser("delete", help="Delete one run by id.")
    rd.add_argument("id", type=int)
    rsub.add_parser("clear-unsaved", help="Delete all runs not marked saved.")
    rpr = rsub.add_parser("prune", help="Keep best N runs per expert (by metric); delete the rest.")
    rpr.add_argument("--keep", type=int, default=10, help="How many top runs to keep per expert.")
    rpr.add_argument("--metric", default="sharpe", help="Ranking metric (sharpe/calmar/return/...).")
    rpr.add_argument("--expert", default=None, help="Only prune this expert (else all).")
    rst = rsub.add_parser("stats", help="Per-expert (or per opt-job) summary stats.")
    rst.add_argument("--expert", default=None, help="Filter to one expert.")
    rst.add_argument("--group", type=int, default=None, help="Group by optimization_id (this job).")

    rep = sub.add_parser("report", help="Write an HTML summary of tracked backtests.")
    rep.add_argument("--out", default=None,
                     help="Output HTML path (default: <repo>/reports/ba2_backtest_report.html, "
                          "tracked in git so it syncs across machines).")

    op = sub.add_parser("optimize", help="Joint genetic optimization (expert + RM params + TP/SL).")
    _add_market_condition_args(op)
    op.add_argument("--expert", required=True, help="Expert class (FMPRating/FMPEarningsDrift/...).")
    op.add_argument("--strategy", choices=sorted(_STRATEGY_BUILDERS), default="S2",
                    help="Strategy/exit variant for a ruleset expert: S1 live-import / S2 bracket / "
                         "S3 trailing / S4 target-anchored; or an option/equity strategy "
                         "(O_LC long-call, O_VERT bear-put, O_IC iron-condor, O_JL jade-lizard, "
                         "O_BF call-butterfly, O_RS put-ratio-spread, O_CC covered-call, "
                         "O_STK equity). O_SSTG/O_SSTD are UNBOUNDED-risk and refuse "
                         "(operator decision 2026-08-31). Ignored for bypass experts "
                         "(FactorRanker).")
    op.add_argument("--style-config", default=None, metavar="FILE",
                    help="Stage-2 style spec (JSON, schema 1; e.g. "
                         "tools/option_styles.candidates.json). Required with --strategy O_STYLE, "
                         "refused otherwise.")
    op.add_argument("--style", default=None, metavar="NAME",
                    help="The style of --style-config to build (--strategy O_STYLE only).")
    op.add_argument("--universe", required=True, help="Comma-separated symbols.")
    op.add_argument("--start", required=True, help="ISO start date.")
    op.add_argument("--end", required=True, help="ISO end date.")
    op.add_argument("--fitness", default=None,
                    help="Fitness metric. Default: 'option_consistent_annual_return' (aliases "
                         "'option_car'/'ocar') for pure-option strategies (OS1-OS4 + O_* option "
                         "entries) AND the equity-entry overlays O_CC/O_PP (F4(b), 2026-08-30 "
                         "-- rank on the same metric as the rest of the option grid, not "
                         "O_STK's), 'sharpe_ratio' for O_STK and stock strategies. "
                         "'consistent_annual_return' (aliases 'car'/'goal') targets ~30%%/yr "
                         "EVERY year: (adjusted) annualized return, hard >=30 trades/yr gate, "
                         "soft drawdown penalty beyond 20%%, x worst-year/mean-year consistency "
                         "(--fitness-trade-scale is a no-op for it); the option default is that "
                         "shape applied to an option book. 'option_car_over_risk' is the "
                         "~50%%/yr OPTION objective WITH a drawdown tolerance (annualized "
                         "return / sqrt(max(dd,10%%)), full credit to 40%% dd then a "
                         "(40/dd)^1.5 penalty, x consistency x the same trade gate) -- never a "
                         "default, name it explicitly; it ranks a 50%%/30%% genome ABOVE a "
                         "25%%/10%% one, which 'option_consistent_annual_return' ranks the "
                         "other way, so their scores are NOT comparable. 'option_car_target' is "
                         "the THIRD option objective, the operator's targets stated as targets: "
                         "CAR > 35%%/yr AND CAR > drawdown, as two SOFT ramps "
                         "(x min(CAR/35,1) x min((CAR/DD)/1,1), neither paying anything above "
                         "its target so over-safety earns nothing) plus the same (40/dd)^1.5 "
                         "penalty past 40%% dd, x consistency x the same trade gate. It is the "
                         "only one of the three that prices the CAR/DD RATIO -- "
                         "'option_car_over_risk' divides by sqrt(dd) and scores a 40%%/40%% "
                         "genome and a 20%%/10%% one identically. Never a default, name it "
                         "explicitly, and its scores are NOT comparable with either other "
                         "option metric's. 'option_car_target_soft30' replaces its annual "
                         "trade floor/ramp with min(completed structures / 30, 1) across "
                         "the whole backtest, keeping positive-count runs scoreable. "
                         "Use a new job name when changing objectives. 'option_convex' is the "
                         "CONVEX-HARVEST metric (end-of-window total return, drawdown free "
                         "below 50%%, breadth floor >=30 tickets/yr AND >=20 underlyings, hit "
                         "rate/concentration recorded not scored) -- never a default, name it "
                         "explicitly, and never compare its scores with a CAR-family score. "
                         "'option_long' is the LONG-HORIZON option-book metric (LEAPS, call "
                         "backspreads, PMCC, convex): end-of-window total return x a drawdown "
                         "factor (free to 25%%, 0 at 60%%) x a negative-calendar-year factor "
                         "(max(0.5, 1 + r) per losing year), breadth floor >=12 structures/yr "
                         "AND >=10 underlyings -- never a default; accepted for O_STYLE "
                         "with a convex member WITHOUT a convex_fitness_waiver; scores are NOT "
                         "comparable with any CAR-family or option_convex score. "
                         "'option_long_dd40_50' is option_long with the drawdown free to "
                         "40%% and 0 at 50%% (its own scores, never compared with "
                         "option_long's).")
    op.add_argument("--generations", type=int, default=6)
    op.add_argument("--population", type=int, default=10)
    op.add_argument("--parallel", type=int, default=4, help="Parallel trials (ThreadPoolExecutor).")
    op.add_argument("--early-stop", type=int, default=4)
    op.add_argument("--early-stop-min-rel", type=_early_stop_min_rel_arg, default=None,
                    help="Minimum RELATIVE improvement (a fraction: 0.01 = 1%%) a generation's "
                         "best must make over the best at the last counted improvement to reset "
                         "the --early-stop patience; a smaller gain still updates the best "
                         "individual but counts as no improvement. Negative bests use the "
                         "magnitude (-10 needs -9.9 at 0.01); a zero best needs any strict gain. "
                         "Omitted: the legacy rule, any strict improvement resets (the stored "
                         "optimization_config is then unchanged).")
    op.add_argument("--mutation-prob", type=float, default=0.3,
                    help="Per-gene mutation probability (higher = more exploration). Default 0.3.")
    op.add_argument("--elitism-percent", type=float, default=10.0,
                    help="Percent of the population preserved unchanged each generation "
                         "(genetic.py/genetic_optimizer_base.py engine default: 10.0). F4, "
                         "2026-08-30: this used to be hardcoded to 0.1 here -- floor(0.1%% of "
                         "population, min 1) is exactly ONE elite regardless of population "
                         "size, not the intended 10%%.")
    op.add_argument("--lattice-anchor", choices=["zero", "min"], default=None,
                    help="Where the GA counts each numeric gene's step lattice from. 'zero' is "
                         "the legacy decode (round(v/step)*step; can land below a gene's min when "
                         "min is not a multiple of step), 'min' counts levels from the gene's "
                         "min and never leaves [min, max]. Default: 'min' for the grid-2 (LEAPS) "
                         "keys, 'zero' for everything else -- see _lattice_anchor_for.")
    op.add_argument("--save-top", type=int, default=5,
                    help="Persist the top-N distinct param sets as saved Backtests (default 5).")
    op.add_argument("--seed", type=int, default=42, help="RNG seed (determinism).")
    op.add_argument("--warm-start-from", type=int, default=None,
                    help="StrategyOptimization id to seed this job's STARTING population from "
                         "(that job's evaluated individuals, most-recent -- i.e. approx. its "
                         "final generation -- first). This is a warm start, NOT a resume: this "
                         "job still runs its own fresh --generations budget from generation 0, "
                         "and --seed still applies (so a different seed explores differently "
                         "from the same starting point). Use to keep evolving a converged/"
                         "plateaued run instead of re-searching from scratch. Default: off "
                         "(fresh random population).")
    op.add_argument("--chain-seed-from", default=None, metavar="JOB_NAME",
                    help="Walk-forward CHAIN SEEDING: seed this job's STARTING population from the "
                         "stored FINAL population (last evaluated generation) of the completed "
                         "optimization of this exact name. Unlike --warm-start-from it refuses "
                         "(fails the job) on a gene-space mismatch, a source without a stored "
                         "final population, or a source whose window ends after this job's "
                         "(look-ahead); a short population is padded randomly (count logged and "
                         "recorded as optimization_config.seededFrom). Mutually exclusive with "
                         "--warm-start-from.")
    op.add_argument("--seed-population", default=None, metavar="BUNDLE",
                    help="O_STYLE only: seed generation 0 from a bundle built by "
                         "tools/build_style_seed_bundle.py. Every seed is translated into the style's genes, "
                         "completed (authored defaults, policy fills, clamps), and checked with the GA's own "
                         "strict encoder at launch; any refusal stops the launch before a row is written. "
                         "Mutually exclusive with --warm-start-from / --chain-seed-from.")
    op.add_argument("--seed-genomes", default=None, metavar="JSON",
                    help="Classic (non-O_STYLE) jobs: seed generation 0 with these genomes, e.g. the settings an "
                         "expert runs LIVE (tools/build_live_seed_genomes.py). File: {'individuals': [{'label': .., "
                         "'genes': {gene: value}}]}. Each seed is completed against THIS job's gene space -- a gene "
                         "the seed lacks takes the strategy template's authored value, else the expert's declared "
                         "default, else (screener genes) the loosest screen -- clipped and snapped to the gene's range "
                         "(every change printed), then checked with the GA's strict encoder; the rest of the "
                         "population is random. Mutually exclusive with --seed-population / --warm-start-from / "
                         "--chain-seed-from.")
    op.add_argument("--seed-check-only", action="store_true",
                    help="With --seed-population: assemble and check the seeds, print the report and exit 0 "
                         "without writing a Strategy or StrategyOptimization row.")
    op.add_argument("--persist-final-population", action="store_true",
                    help="Fail the job at completion unless its final evaluated population was "
                         "stored (strategy_optimization_populations). Implied by --chain-seed-from; "
                         "the walk-forward engine passes it to fold 1, which seeds fold 2.")
    op.add_argument("--initial-capital", type=float, default=10000.0)
    op.add_argument("--equity-cap", type=float, default=None,
                    help="Optional FIXED equity the risk manager sizes against, in dollars "
                         "(default: off, i.e. the account compounds). With a cap set, profits "
                         "above it are not deployed and losses below it are real, so every year "
                         "faces the same capital -- use this to test whether a setting is stable "
                         "across years independent of its start date. Run-level, never a gene.")
    op.add_argument("--profit-cap-pct", type=float, default=2000.0,
                    help="Cap each trade's gain at this %% of its cost basis when computing the "
                         "ADJUSTED fitness/return (2000 = a trade can't count as more than 20x its "
                         "cost). Stops one lucky mega-winner dominating the GA. DEFAULT-ON since 2026-07-31: the senate grid ran uncapped and its S5 TOP5 reached rank 5 with 96.9%% of net P&L in ONE trade (370%% total return, ~flat without it) -- the capband matrix driver had defaulted these to 2000/25 for ages, the senate scripts never passed them, and nobody noticed until the concentration was checked by hand. Pass 0 to disable.")
    op.add_argument("--profit-share-cap-pct", type=float, default=25.0,
                    help="Cap each trade's gain at this %% of the run's NET profit for the ADJUSTED "
                         "fitness/return (25 = no single trade may contribute >25%% of total return). "
                         "Complements --profit-cap-pct: a trade can pass the cost-basis cap yet still "
                         "dominate the book's return; this bounds that. Stops one lucky mega-winner dominating the GA. DEFAULT-ON since 2026-07-31: the senate grid ran uncapped and its S5 TOP5 reached rank 5 with 96.9%% of net P&L in ONE trade (370%% total return, ~flat without it) -- the capband matrix driver had defaulted these to 2000/25 for ages, the senate scripts never passed them, and nobody noticed until the concentration was checked by hand. Pass 0 to disable.")
    op.add_argument("--stress-spread-bps", type=float, default=0.0,
                    help="Also score every genome as if the spread were this many bps "
                         "WIDER and rank on the WORSE of the two. Selects against configs "
                         "whose per-trade edge barely clears the modelled cost. 0 = off "
                         "(default). NOTE: a non-zero value RESCALES fitness, so scores "
                         "are not comparable with runs made at a different level.")
    _add_robust_fitness_args(op)
    op.add_argument("--neutral-entry-mode", choices=("legacy", "hold", "low_confidence", "joint"),
                    default="legacy", help="Separate neutral-option experiment; HOLD-only or "
                    "low-confidence directional signals, or joint to evolve the choice in one job. "
                    "Requires O_STRD/O_STRG/O_IC and a new job name.")
    op.add_argument("--fitness-trade-scale", action="store_true",
                    help="Multiply each trial's fitness by min(avg_trades_per_year, cap)/target, so "
                         "statistically thin (few-trade) configs are down-weighted (~target trades/yr "
                         "= break-even, default 100). The cap (--fitness-trade-scale-cap) bounds the "
                         "factor so the GA is NOT rewarded for over-trading (scalping). Stops a "
                         "16-trade lottery winner from topping the search on calmar. Default: off.")
    op.add_argument("--fitness-trade-scale-cap", type=float, default=100.0,
                    help="Cap (trades/year) for --fitness-trade-scale: avg_trades_per_year is clamped "
                         "to this before scaling, so above it the factor stops growing (no scalper "
                         "incentive). Default 100 = factor maxes at 1.0 (pure thinness penalty); a "
                         "higher value allows some up-weighting up to that rate.")
    op.add_argument("--fitness-trade-scale-target", type=float, default=100.0,
                    help="Trades/year that earns FULL credit (factor 1.0) for --fitness-trade-scale. "
                         "Default 100 (matches equities cadence); lower it (e.g. 50) for an asset "
                         "class/strategy that naturally trades less often (options), so a healthy "
                         "config there isn't crushed just for not hitting an equities-scale trade "
                         "count. Independent of --fitness-trade-scale-cap, which bounds the numerator, "
                         "not the target denominator.")
    op.add_argument("--fitness-win-rate-factor", action="store_true",
                    help="Multiply each trial's (positive) fitness by 2 * win_rate_fraction, so "
                         "50%% win rate is break-even (1.0x), 100%% win rate doubles the fitness, and "
                         "0%% win rate zeroes it out. Applies to every fitness metric including "
                         "consistent_annual_return (win rate isn't part of its own formula). "
                         "Default: off.")
    op.add_argument("--labels", default="",
                    help="Comma-separated free-form tags stored on every persisted top-N Backtest "
                         "(e.g. 'goal5,S4' — one for the grid/batch id, one for the strategy). Lets "
                         "runs be filtered by ANY one of these tags via GET /api/backtests?label=..., "
                         "independent of cap-band or optimization_id. Default: none.")
    op.add_argument("--commission", type=float, default=0.1,
                    help="Flat $ commission per FILL (charged twice per round trip). Default 0.1. "
                         "WAS 1.0 until 2026-08-16: at the $10k account size these runs use, $1 a "
                         "fill is ~0.07%% of a typical position against an average trade of "
                         "+0.19%% -- i.e. the assumed commission alone consumed roughly a third "
                         "of the modelled edge, which is not what a real commission-free equity "
                         "broker charges. Scores are NOT comparable across a change to this "
                         "value: every stored result before that date carries the 1.0 cost model.")
    op.add_argument("--slippage", type=float, default=0.0)
    op.add_argument("--spread-bps", type=float, default=0.0,
                    help="Round-trip bid-ask spread in basis points, modeled properly at the "
                         "fill-engine level (widens LIMIT/TP trigger thresholds + degrades "
                         "MARKET/STOP fill prices) -- see BacktestAccount._slip/"
                         "_limit_trigger_price. Default 0.0 (off).")
    _add_short_borrow_args(op)
    _add_option_spread_args(op)
    op.add_argument("--option-min-volume", type=int, default=_OPTION_MIN_VOLUME_DEFAULT,
                    help="Minimum DAILY TRADED VOLUME for an option contract to be selectable. "
                         "The fill engine caps an order at 10%% of a bar's volume, so a contract "
                         "trading below ~10x the order size can never fill -- without this the "
                         "selector hands the filler candidates it rejects, and the order just sits "
                         "pending. Cached-bar distribution: p25=3, p50=14, p75=71. A tradability "
                         "floor, NOT a GA gene (exposed, the GA would drive it to 0). 0 disables.")
    op.add_argument("--options-store", default=None, choices=_STORE_CHOICES,
                    help="WHICH option store the run reads, and therefore whose history floor "
                         "applies: 'sqlite' (default -- the Alpaca-built OptionsHistoryCache, "
                         "floor 2024-01-18, the store every recorded backtest number came from) "
                         "or 'parquet' (the TastyTrade/dxfeed tree, floor 2022-10-01, the only "
                         "one holding 2023). Omitted -> $BACKTEST_OPTIONS_STORE, then sqlite. "
                         "State it on the command line for a DISTRIBUTED run: the env var is "
                         "read on whichever process resolves it, and no environment travels "
                         "with a trial shipped to a remote worker.")
    op.add_argument("--gates-off", action="store_true",
                    help="SMOKE RUNS: drop every OPTIONAL option-entry condition gate (the "
                         "directional signal, confidence, iv_rank, relative volume, "
                         "iv_to_realized_vol and expected profit), genes included. iv_rank and "
                         "iv_to_realized_vol fail CLOSED when IV is unmeasurable, so on a cache "
                         "without greeks a gated individual trades nothing and scores the "
                         "zero-trade sentinel; with the gates off, 'traded nothing' can only mean "
                         "data or wiring. Correctness guards (has_no_position) and the EXIT rules "
                         "stay on, and so do the equity gates of the overlay kinds (O_CC/O_PP), "
                         "which do not enter through the option rule. Not for a real grid: the "
                         "entry then fires on every evaluated symbol.")
    op.add_argument("--fill-model", default="next_bar_open")
    _add_history_source_arg(op)
    _add_estimates_source_arg(op)
    _add_option_history_source_arg(op)
    op.add_argument("--interval", default="5min", help="Execution/fill clock interval (default 5min for "
                    "precise intraday TP/SL; analysis cadence is set by --run-schedule).")
    op.add_argument("--run-schedule", default="weekly", choices=["daily", "weekly"])
    op.add_argument("--run-schedule-day", default="monday",
                    help="Comma-separated day(s) for weekly --run-schedule (e.g. 'monday,thursday' "
                         "for a fast-decaying signal). Default 'monday' (single day). NOTE: for a "
                         "non-bypass expert this only seeds the static fallback (time-of-day + a "
                         "starting point) — every strategy (S1-S7) searches WHICH day(s) itself "
                         "via the schedule:<day> GA genes; this flag has no effect on the day "
                         "selection for those runs. Bypass experts (FactorRanker) don't get the "
                         "schedule genes, so this flag still fully controls their day(s).")
    op.add_argument("--decision-times", default=None, metavar="default|split|fixed|HH:MM,HH:MM,...",
                    help="Search the DECISION TIME as a GA gene (schedule:time): a choice among "
                         "exactly these exchange-local times, applied to BOTH the entry and the "
                         "open-positions schedule. Each must be on the --interval bar grid, "
                         "after the session's first bar and before its last (e.g. "
                         "09:35,09:40,09:45,10:00,15:30); >= 2 values; 'default' = the shared "
                         "DEFAULT_DECISION_TIME_CHOICES. Without the flag (or with 'fixed') a "
                         "plain optimize decides at the single shared DEFAULT_DECISION_TIME "
                         "(only the grid DRIVERS default the gene ON). Refused for daily-clock, "
                         "option and bypass (FactorRanker) jobs. REQUIRES --name to contain "
                         "'timegene'. 'split' (goal2027 2.4) searches the ENTRY time "
                         "(schedule:entry_time) and the MANAGE time (schedule:manage_time) as two "
                         "genes over the default seven values instead of one shared gene; REQUIRES "
                         "--name to contain 'timesplit'. When both fire in the same minute, manage "
                         "runs before entry. Sessions that lack a scheduled time (15:30 on a 13:00 half "
                         "day) get no decision; they are counted and logged.")
    op.add_argument("--name", default=None)
    op.add_argument("--ml-model-keys", default=None, metavar="ALIAS,ALIAS",
                    help="MLForecast only: the forecast stores (aliases or 16-hex keys) the model_key gene chooses "
                         "among for this job, replacing _EXPERT_OPT's list (e.g. one store, or a naive/placebo "
                         "control store). Omit: the spec's list.")
    op.add_argument("--ml-rank-top-n", default=None, metavar="N,N",
                    help="MLForecast with strategy MLR only, and REQUIRED there (without it the command exits: MLR "
                         "without a ranking is no rotation): the rank_top_n gene chooses among these N (distinct "
                         "integers >= 1): BUY only the N most bullish symbols of the store at the decision date, "
                         "SELL a held long that drops out of them. Any other expert / strategy refuses the flag.")
    op.add_argument("--ml-hold-from-horizon", action="store_true",
                    help="MLForecast with strategy MLH or MLF only (needs --ml-model-keys): the days_opened gene "
                         "becomes {d-1, d, d+1} clipped at 0 with d = round(H x 7/5) - 1, H = the (single, shared) "
                         "horizon of the --ml-model-keys stores, instead of the 0..6 range.")
    op.add_argument("--resume-interrupted", action="store_true",
                    help="Continue a job of this --name whose runner was KILLED (row left "
                         "'running'/'pending'): the runner must be provably dead (same host, pid "
                         "gone), and the job identical (config, gene space, data digests, strategy "
                         "rules, code versions; BA2_RESUME_ACROSS_CODE_CHANGE=1 lifts the last). The "
                         "dead row is renamed <name>~interrupted-<id> and kept; the new row resumes "
                         "from the checkpoint with all of the dead row's trials. A COMPLETED job "
                         "whose end-of-job TOP-N persist was killed gets its missing TOP rows. Any "
                         "other case is refused (exit 2). Rendered by tools/run_walk_forward.py.")
    op.add_argument("--rerun", action="store_true",
                    help="Run even if an optimization with this --name has already "
                         "COMPLETED. Without it the run is skipped (exit 0) and the "
                         "prior optimization id is printed — which is what stops a "
                         "restarted grid loop from re-running the jobs it already "
                         "finished. Use it for a deliberate repeat: a code change to "
                         "re-measure against, or a reproducibility check.")
    op.add_argument("--sizing-mode", choices=("notional", "risk_atr"), default=None,
                    help="Override the expert spec's pinned sizing_mode for this run. Omit to "
                         "keep the spec default (risk_atr for the classic experts). Exists so "
                         "notional vs risk_atr can be compared as TWO separate optimizations "
                         "instead of one gene: under notional only atr_risk_budget_pct (the "
                         "risk_atr size budget) is inert; the safeguard-stop genes "
                         "(risk_per_trade_pct, atr_multiplier, atr_period, min_stop_loss_pct, "
                         "use_atr_stop) act in both modes. To search the mode as ONE gene instead, "
                         "use --search-sizing-mode (exclusive with this flag). No effect "
                         "on bypass experts (FactorRanker) — they skip "
                         "TradeRiskManagement entirely, so sizing_mode is never read. ALWAYS "
                         "give the two runs different --name suffixes, or the second is SKIPped "
                         "as an already-completed run.")
    op.add_argument("--search-sizing-mode", action="store_true", default=False,
                    help="Search sizing_mode (risk_atr | notional) as ONE model:sizing_mode choice gene "
                         "instead of pinning it (goal2027 item 2.1). Mutually exclusive with "
                         "--sizing-mode. Genes with no effect under notional (atr_risk_budget_pct, the "
                         "risk_atr size budget) decode to one canonical value (absent) so the trial memo "
                         "dedups them; the stop-distance genes and "
                         "max_virtual_equity_per_instrument_percent stay searched in both modes. "
                         "Classic S1-S7 only: refused for bypass experts (FactorRanker) and option "
                         "strategies. Name the job distinctly ('sizegene'): its gene space differs from a "
                         "pinned run's.")
    op.add_argument("--search-market-profile", action="store_true", default=False,
                    help="Search the market-condition PROFILE as ONE market:profile choice gene (off | ohlcv-v1 | "
                         "ta-structure-v1 | both) instead of the on/off market:enabled master gene (goal2027 "
                         "item 2.2). Requires --market-condition-profile ohlcv-v1,ta-structure-v1 with BOTH "
                         "manifests pinned (--market-condition-manifest ohlcv-v1=D1,ta-structure-v1=D2) and the "
                         "'searched' arm. The leaf genes and the --market-exit rules of a profile that is not "
                         "selected decode to off (a profile you did not pick cannot drive an exit); 'off' is "
                         "exactly market:enabled=0. Equity S1-S7 only: refused for bypass experts and option "
                         "strategies. Name the job distinctly ('mktprof').")
    op.add_argument("--search-ds-factor-weights", action="store_true", default=False,
                    help="DeterministicScorer jobs only (goal2027 item 2.8): search the technical sub-weights "
                         "(tw_mom/tw_d200/tw_rsi/tw_don), the fundamental sub-weights (fw_quality/fw_piotroski/"
                         "fw_value/fw_growth; each 0..1 step 0.1), mom_lookback_days (63|126|252), "
                         "analyst_target_window_days (30..90) and analyst_min_targets (3|5), and widen w_analyst "
                         "to 0.8. DS normalises weights, so only ratios matter; a section whose sub-weights are all "
                         "zero is switched OFF (section weight 0), never scored as a silent 0. Refused for any "
                         "other expert. Name the job distinctly ('dsfw'): its gene space differs.")
    op.add_argument("--pin-ds-score-weights", action="store_true", default=False,
                    help="DeterministicScorer jobs only (owner 2026-11-14): FIX the DS score coefficients instead of "
                         "searching them -- momentum, 200-day trend and Piotroski one third each of the "
                         "technical+fundamental score, plus a grades-dominant analyst section at 10%% "
                         "(w_technical 0.6, w_fundamental 0.3, w_analyst 0.1, w_earnings 0, tw_mom = tw_d200 = 0.5, "
                         "fw_piotroski 1, aw_grades 0.75, aw_targets 0.25, macro weights at their defaults). The "
                         "section-weight genes leave the search space; thresholds, exits, sizing and every other gene "
                         "stay. Mutually exclusive with --search-ds-factor-weights; refused for any other expert. "
                         "Name the job distinctly ('dspin').")
    op.add_argument("--search-exploration-ranges", action="store_true", default=False,
                    help="goal2027 item 2.9: close the gaps between the exploration phase-1 families and the "
                         "searched genes (design doc 2.9 holds the audit). The time-exit threshold of "
                         "FMPInsiderClusterBuy S1 (up to 210), DeterministicScorer S1/S2/SQM (from 15, step 5), "
                         "FMPRating S2 and FMPEarningsDrift S2 (step 10) gets a lattice holding every exploration "
                         "timeout and its control, and FMPEarningsDrift S5 gains a toggleable time exit (off = "
                         "unlimited hold). Refused for an expert/strategy pair it would not change. Name the job "
                         "distinctly ('explr'): its gene space differs.")
    op.add_argument("--rm-toggle-policy", choices=_RM_TOGGLE_POLICIES, default="pinned",
                    help="'pinned' (default): use_atr_stop/regime_overlay_enabled are pinned OFF "
                         "for this run, exactly as every run on record -- byte-identical to "
                         "before this flag existed. 'atr-searched': unpins ONLY use_atr_stop for "
                         "this run, searched "
                         "0/1 with a widened atr_multiplier floor, the 3 regime_*_scale genes "
                         "dropped, and weekday-only schedule genes (see "
                         "docs/strategy_research/atr_grid/atr_grid_2027_design.md §3.2). "
                         "Persisted on the run (optimization_config.backtest.rm_toggles_unpinned), "
                         "never an env var, so re-runs/top-N/robustness variants of THIS run stay "
                         "under the same policy. Requires --name to contain '-atr27'. "
                         "'atr-regime-searched' (goal2027): atr-searched PLUS the SPY-stress regime "
                         "overlay -- regime_overlay_enabled unpinned and searched 0/1, the 3 "
                         "regime_*_scale genes kept. Requires --name to contain '-atr27' and '-rgov'.")
    op.add_argument("--screener", action="store_true",
                    help="Optimize a screener-selected dynamic universe (screener:* genes). "
                         "Requires --screener-store; the run universe becomes the store's full "
                         "symbol union and entries are gated to each day's screened picks.")
    op.add_argument("--screener-store", default=None,
                    help="Path to the parquet metric store (build-screener-metrics).")
    op.add_argument("--screener-base-json", default=None,
                    help="JSON file of base (non-optimized) screener settings merged under the genes.")
    op.add_argument("--screener-cadence-days", type=int, default=7,
                    help="Scan cadence in days (default 7 = weekly). Must match the metric store's "
                         "build cadence; align with --run-schedule.")
    op.add_argument("--screener-cap-band", choices=["small", "mid", "large"], default=None,
                    help="Constrain the screener universe to a cap band (small $50M-$2B / mid $2B-$10B "
                         "/ large >=$10B): overrides the market-cap gene range + pins market_cap_max so "
                         "each band optimizes a smaller, disjoint universe (keeps 5min feasible). Other "
                         "genes unchanged. Run one job per band.")
    op.add_argument("--screen-preset", choices=sorted(_SCREEN_PRESETS), default=None,
                    help="--screener with a FIXED screen instead of the searched genes: pins every selection key of "
                         "the named preset ('xl' = liquid large caps, cap >= $10B, price >= $10, volume >= 500k, 50 "
                         "names; goal2027 design 2.8) in the run's screener base settings, with no screener genes. "
                         "Recorded on the run (screener_opt.screen_preset), carried into the deploy export so live "
                         "gets the same keys. Mutually exclusive with --screener-cap-band and --screener-base-json; "
                         "needs --screener. Name the job with the preset ('xl').")
    op.add_argument("--screener-panel", default=None,
                    help="Directory of the DAILY screener-criteria panel (default <cache>/screener/daily_panel). "
                         "Classic --screener jobs are gated by it (criteria live-daily-v2); build it with "
                         "`ba2-test prewarm --screener-panel` or `build-screener-metrics --daily-panel`.")
    op.add_argument("--print-universe", action="store_true",
                    help="--screener dry run: print the job's static universe size and the symbols without cached "
                         "bars (JSON line 'PRINT-UNIVERSE {...}') through the launch's own function, then exit "
                         "(0 = launchable, 3 = would refuse on uncached symbols). For grid preflights.")
    op.add_argument("--screener-exclude-uncached", action="store_true",
                    help="--screener: a static-universe symbol with no cached OHLCV (execution interval or "
                         "daily) REFUSES the launch by default. With this flag such names are instead "
                         "EXCLUDED from the screen, listed in the output and recorded on the run as "
                         "backtest.excluded_instruments (so the per-decision gate never selects them and "
                         "a re-run reproduces the exclusion).")
    op.add_argument("--screener-universe-file", default=None,
                    help="--screener: RESTRICT the screen to the symbols of this file (one per line, '#' comments) BEFORE the "
                         "max_stocks cut: the static universe, the per-decision gate and every trial pick from this list only "
                         "(option jobs: the names that have chain data). Recorded on the run (screener_opt.universe_restriction, "
                         "symbols + sha256) so re-runs, workers and the deploy export carry it; live reads it as the setting "
                         "screener_symbol_universe. A listed symbol the panel cannot select REFUSES the launch.")
    op.add_argument("--screener-universe-allow-uncovered", action="store_true",
                    help="--screener-universe-file: accept (and record) restriction symbols the panel cannot select instead "
                         "of refusing the launch.")
    op.add_argument("--screener-wheel-genes", action="store_true",
                    help="--screener: OPT IN to the wheel / cash-secured-put screener genes (2026-12): "
                         "screener_trend_filter {0,1} (close > SMA50 > SMA200, 126-session return > 0), "
                         "screener_quality_filter {0,1} (point-in-time annual FCF > 0, revenue growth > 5%%, net margin "
                         "> 5%%, debt/equity < 1, ROE > 10%%) and 'volatility_1m' as an extra (last) choice of the "
                         "screener_sort_metric gene. Without it the screener search space is unchanged. A fixed "
                         "N-session average-volume floor goes in --screener-base-json "
                         "({\"avg_volume_min\": 2000000, \"avg_volume_days\": 30}). Not with --screen-preset (no genes) "
                         "nor a bypass expert (its weekly store gate cannot apply them).")
    op.add_argument("--screener-gate-store", default=None,
                    help="GATE-ONLY screener mode: path to the parquet metric store used PURELY "
                         "as a per-bar entry gate — the run universe stays the static "
                         "--universe and no screener:* genes enter the search. Pairs with "
                         "--max-stock-price so the options grid skips underlyings a $20k "
                         "account cannot structure. Cannot be combined with --screener.")
    op.add_argument("--screener-gate-wheel-panel", default=None,
                    help="With --screener-gate-store: ALSO search the wheel screener genes screener_trend_filter and "
                         "screener_quality_filter {0,1} (2026-12; the option matrix's default), read from this DAILY "
                         "panel (a directory, absolute or under <cache>/screener/daily_panel). The gate's own "
                         "selection (static universe, each structure's price cap at the weekly scan) is unchanged; "
                         "the filters drop, at the decision, the names that fail them (live's functions). Stamped on "
                         "the run (screener_opt.wheel_panel + fingerprint).")
    op.add_argument("--max-stock-price", type=float, default=_MAX_STOCK_PRICE_DEFAULT,
                    help="Max UNDERLYING price admitted by the gate-only screener entry gate "
                         "(default 100 — the $20k-account cap for the options grid). "
                         "Point-in-time: a name above the cap is only excluded while above it. "
                         "0 disables the price filter. Per-strategy overrides live in "
                         "_OPTION_STRATS[].screener_gate_base.")
    op.add_argument("--fr-top-n-below-pool", action=argparse.BooleanOptionalAction, default=True,
                    help="Constraint for a bypass expert's (FactorRanker) genome (operator "
                         "decision 2026-09-29, DEFAULT ON as of 2026-09-29 -- a later operator "
                         "decision than the flag's own introduction): when a trial's decoded "
                         "top_n >= screener_max_stocks, long_only_top_n's ranked[:top_n] slice "
                         "discards nothing -- every screened name is held and the factor "
                         "weights (momentum/value/quality/pead) have NO effect on selection "
                         "(the 'ranking inert' trap; see "
                         "FactorRanker.validate_deployed_settings). This repairs such a trial's "
                         "top_n to the next 5-step below the pool (max(5, screener_max_stocks - "
                         "5)) instead of scoring the inert genome. Applies ONLY to a bypass "
                         "expert (FactorRanker) job -- never written for any other expert, "
                         "whatever this flag says. Pass --no-fr-top-n-below-pool to opt OUT and "
                         "reproduce a FactorRanker run exactly as it behaved before this "
                         "default flipped (e.g. to re-run/compare against an old goal2027atr "
                         "-atr27-fr/-fr2/-fr3 row under the OLD, un-repaired behaviour -- though "
                         "note those rows already predate this flag and decode unchanged "
                         "regardless, since a STORED config with no fr_top_n_below_pool key is "
                         "always read as off; --no-fr-top-n-below-pool only affects a NEW run's "
                         "config). Persisted on the run "
                         "(optimization_config.backtest.fr_top_n_below_pool), never an env var, "
                         "so every path that rebuilds a trial from this run's stored config -- "
                         "GA trials, top-N persist, re-runs, robustness variants, the export/"
                         "deploy payload -- sees the same repair (or its absence). A run "
                         "launched before this flag existed, or any run whose stored config "
                         "carries no fr_top_n_below_pool key, is unaffected: KEY ABSENT ALWAYS "
                         "MEANS OFF, independent of this CLI default.")
    op.add_argument("--exclude-symbols", default=None, metavar="SYM,SYM,...|@file",
                    help="Remove these symbols from the run's tradable universe -- AFTER "
                         "--screener rewrites it to the band's screened union and BEFORE the "
                         "market-condition coverage check, so a symbol with defective source "
                         "data (e.g. FMP mixed-basis split history) can never enter this run, "
                         "however it is screened. A comma list, or '@path' to a file (one "
                         "symbol per line, blank lines and '#' comments skipped -- see "
                         "docs/strategy_research/atr_grid/excluded_symbols.txt). "
                         "Persisted on the run (optimization_config.backtest.excluded_instruments) "
                         "so re-runs/top-N/robustness variants apply the same exclusion, "
                         "including a screener-driven bypass expert's OWN per-day screen (which "
                         "does not otherwise consult enabled_instruments). An excluded symbol "
                         "absent from this run's universe is fine; an exclusion that empties the "
                         "universe is refused. Absent -> byte-identical to before this flag "
                         "existed.")
    op.add_argument("--submit", action="store_true",
                    help="Enqueue on the running serve queue (live in the UI Running-jobs strip) "
                         "instead of running in-process. Submit jobs one at a time to avoid "
                         "process-pool oversubscription (the serve queue has 4 workers).")
    op.add_argument("--worker", action="append", default=None, metavar="NAME",
                    help="Remote worker NAME to fan trials out to (repeatable). Default: local only.")
    op.add_argument("--workers", dest="workers_csv", default=None, metavar="A,B,C",
                    help="Comma-separated remote worker names (alternative to repeated --worker).")

    ob = sub.add_parser("optimize-batch",
                        help="Self-advancing batch: submit each expert's optimization to the serve "
                             "queue, poll to completion, persist top-N + refresh report, then next.")
    ob.add_argument("--experts", default="FMPRating,FMPEarningsDrift,FMPInsiderClusterBuy",
                    help="Comma-separated expert classes (default: the 3 in-scope equity experts).")
    ob.add_argument("--strategies", default="S1,S2,S3",
                    help="Comma-separated strategy variants per ruleset expert (S1 live-import / "
                         "S2 bracket / S3 trailing / S4 target-anchored; or option/equity strategies "
                         "O_LC,O_VERT,O_IC,O_JL,O_BF,O_RS,O_CC,O_STK -- O_SSTG/O_SSTD are "
                         "UNBOUNDED-risk and refuse, operator decision 2026-08-31). Each is "
                         "dispatched through _build_strategy. Bypass experts (FactorRanker) ignore this.")
    ob.add_argument("--universe", required=True, help="Comma-separated symbols (shared by all jobs).")
    ob.add_argument("--exclude-symbols", default=None, metavar="SYM,SYM,...|@file",
                    help="Remove these symbols from --universe for every job (see `ba2-test "
                         "optimize --help` for the exact semantics/format; same flag, same "
                         "_apply_exclude_symbols behaviour). Persisted per-job on "
                         "optimization_config.backtest.excluded_instruments. Absent -> "
                         "byte-identical to before this flag existed.")
    ob.add_argument("--start", required=True, help="ISO start date.")
    ob.add_argument("--end", required=True, help="ISO end date.")
    ob.add_argument("--gates-off", action="store_true",
                    help="Disable every OPTIONAL option-entry condition gate (smoke runs). Same "
                         "flag as `optimize --gates-off`; without it on THIS command the module "
                         "toggle stays False and a batch smoke run silently keeps its gates ON, "
                         "which produces exactly the ambiguous 'traded nothing' the smoke stage "
                         "exists to eliminate.")
    ob.add_argument("--fitness", default=None,
                    help="Fitness metric, resolved PER JOB when omitted: "
                         "'option_consistent_annual_return' for pure-option kinds "
                         "(OS1-OS4/O_*) AND the equity-entry overlays O_CC/O_PP, "
                         "'calmar_ratio' for O_STK and stock kinds (the historical batch "
                         "default). Pass 'option_car_over_risk' to rank the whole batch on the "
                         "~50%%/yr-with-drawdown-tolerance objective instead, or "
                         "'option_car_target' to rank it on the CAR > 35%%/yr AND CAR > "
                         "drawdown objective -- the only one of the three that prices the "
                         "CAR/DD ratio (never a default; no two of these three metrics' scores "
                         "are comparable with each other or with the resolved one's). See optimize "
                         "--fitness for what those metrics mean; matches _resolve_fitness / "
                         "_OPTION_CAR_STRATEGIES.")
    ob.add_argument("--generations", type=int, default=8)
    ob.add_argument("--population", type=int, default=40)
    ob.add_argument("--parallel", type=int, default=6, help="Process-pool workers per job.")
    ob.add_argument("--early-stop", type=int, default=4)
    ob.add_argument("--early-stop-min-rel", type=_early_stop_min_rel_arg, default=None,
                    help="See optimize --early-stop-min-rel (omitted: legacy rule).")
    ob.add_argument("--mutation-prob", type=float, default=0.3,
                    help="Per-gene mutation probability (higher = more exploration). Default 0.3.")
    ob.add_argument("--elitism-percent", type=float, default=10.0,
                    help="Percent of the population preserved unchanged each generation "
                         "(engine default: 10.0). See optimize --elitism-percent.")
    ob.add_argument("--lattice-anchor", choices=["zero", "min"], default=None,
                    help="See optimize --lattice-anchor (per-strategy default).")
    ob.add_argument("--rm-toggle-policy", choices=_RM_TOGGLE_POLICIES, default="pinned",
                    help="See optimize --rm-toggle-policy. Applies to every job in this batch; "
                         "--name-prefix must contain '-atr27' under 'atr-searched', and also "
                         "'-rgov' under 'atr-regime-searched'.")
    ob.add_argument("--fr-top-n-below-pool", action=argparse.BooleanOptionalAction, default=True,
                    help="See `optimize --fr-top-n-below-pool` -- DEFAULT ON, written only onto a "
                         "bypass expert's (FactorRanker) job in this batch (never a classic "
                         "expert's, whatever this flag says). Pass --no-fr-top-n-below-pool to "
                         "opt out.")
    ob.add_argument("--save-top", type=int, default=5)
    ob.add_argument("--seed", type=int, default=42)
    ob.add_argument("--initial-capital", type=float, default=10000.0)
    ob.add_argument("--equity-cap", type=float, default=None,
                    help="Optional FIXED equity the risk manager sizes against, in dollars "
                         "(default: off). See `optimize --equity-cap`. Run-level, never a gene.")
    ob.add_argument("--profit-cap-pct", type=float, default=2000.0,
                    help="Cap each trade's gain at this %% of its cost basis for the ADJUSTED "
                         "fitness/return (2000). Default-on; see `optimize --profit-cap-pct`.")
    ob.add_argument("--profit-share-cap-pct", type=float, default=25.0,
                    help="Cap each trade's gain at this %% of the run's NET profit for the ADJUSTED "
                         "fitness/return (25). Default-on; see `optimize --profit-share-cap-pct`.")
    _add_robust_fitness_args(ob)
    ob.add_argument("--neutral-entry-mode", choices=("legacy", "hold", "low_confidence", "joint"),
                    default="legacy", help="Neutral option experiment (O_STRD/O_STRG/O_IC only).")
    ob.add_argument("--commission", type=float, default=0.1,
                    help="Flat $ commission per FILL (see optimize --commission; default lowered "
                         "from 1.0 on 2026-08-16). Kept in step with the optimize default so a "
                         "single backtest and a GA trial price the same trade identically.")
    ob.add_argument("--slippage", type=float, default=0.0)
    ob.add_argument("--spread-bps", type=float, default=0.0,
                    help="Round-trip bid-ask spread in basis points (see optimize --spread-bps).")
    _add_short_borrow_args(ob)
    _add_option_spread_args(ob)
    ob.add_argument("--option-min-volume", type=int, default=_OPTION_MIN_VOLUME_DEFAULT,
                    help="Minimum DAILY TRADED VOLUME for an option contract to be selectable. "
                         "The fill engine caps an order at 10%% of a bar's volume, so a contract "
                         "trading below ~10x the order size can never fill -- without this the "
                         "selector hands the filler candidates it rejects, and the order just sits "
                         "pending. Cached-bar distribution: p25=3, p50=14, p75=71. A tradability "
                         "floor, NOT a GA gene (exposed, the GA would drive it to 0). 0 disables.")
    ob.add_argument("--options-store", default=None, choices=_STORE_CHOICES,
                    help="WHICH option store every job in the batch reads: 'sqlite' (default, "
                         "Alpaca, floor 2024-01-18) or 'parquet' (TastyTrade/dxfeed, floor "
                         "2022-10-01, the only one holding 2023). Omitted -> "
                         "$BACKTEST_OPTIONS_STORE, then sqlite. THIS is the driver that fans "
                         "trials out to remote workers, and no environment travels with a "
                         "trial -- state the store here.")
    ob.add_argument("--fill-model", default="next_bar_open")
    _add_history_source_arg(ob)
    _add_estimates_source_arg(ob)
    _add_option_history_source_arg(ob)
    ob.add_argument("--interval", default="5min",
                    help="Fill-clock interval (default 5min for precise intraday TP/SL).")
    ob.add_argument("--run-schedule", default="weekly", choices=["daily", "weekly"])
    ob.add_argument("--run-schedule-day", default="monday",
                    help="Comma-separated day(s) for weekly --run-schedule (e.g. 'monday,thursday'). "
                         "NOTE: for a non-bypass expert this only seeds the static fallback — every "
                         "strategy searches WHICH day(s) itself via the schedule:<day> GA genes.")
    ob.add_argument("--decision-times", default=None, metavar="HH:MM,HH:MM,...|default|split",
                    help="Search the DECISION TIME as a GA gene for every job of the batch "
                         "(see `optimize --decision-times`). REQUIRES --name-prefix to contain "
                         "'timegene' ('split': 'timesplit'); refused if any job is an option or bypass job.")
    ob.add_argument("--name-prefix", default=None, help="Strategy/opt name prefix (default phase1-).")
    ob.add_argument("--poll", type=int, default=15, help="Poll interval seconds (default 15).")
    ob.add_argument("--worker", action="append", default=None, metavar="NAME",
                    help="Remote worker NAME to fan trials out to (repeatable). Default: local only.")
    ob.add_argument("--workers", dest="workers_csv", default=None, metavar="A,B,C",
                    help="Comma-separated remote worker names (alternative to repeated --worker).")
    _add_market_condition_args(ob)

    # worker: run THIS machine as a worker SERVER the master pushes trials to.
    wk = sub.add_parser("worker", help="Run a worker server the master pushes GA trials to.")
    wk.add_argument("--host", default="0.0.0.0", help="Bind host (default 0.0.0.0).")
    wk.add_argument("--port", type=int, default=8100, help="Worker server port (default 8100).")
    wk.add_argument("--password", default=None,
                    help="Auth password the master must present (else $BA2_WORKER_PASSWORD).")
    wk.add_argument("--workers", type=int, default=None,
                    help="Trial process slots / capacity (default: CPU count - 1).")

    # ml-search: stage-A custom ML model search (GPU, local only).
    ms = sub.add_parser("ml-search", help="Stage-A custom ML model search (MAG7 H1/M15 panels, 2025 folds).")
    ms.add_argument("--out", required=True, help="Output directory (trials.jsonl, predictions/, result.json).")
    ms.add_argument("--panel-dir", required=True, help="Directory of the MAG7 panels (built when missing/stale).")
    ms.add_argument("--panel-start", default="2023-01-03", help="Panel first day (warm-up before 2024-01).")
    ms.add_argument("--panel-end", default="2026-10-12", help="Panel last day (the cache end).")
    ms.add_argument("--population", type=int, default=24)
    ms.add_argument("--generations", type=int, default=30)
    ms.add_argument("--early-stop", type=int, default=5)
    ms.add_argument("--early-stop-min-rel", type=float, default=0.01)
    ms.add_argument("--seed", type=int, default=42)
    ms.add_argument("--parallel", type=int, default=3, help="Trial processes sharing the GPU.")
    ms.add_argument("--top-n", type=int, default=10)
    ms.add_argument("--darts-archs", default="tft,nhits",
                    help="Darts architectures the forward-return genes may pick (tft is 20-55 min per trial).")

    # ml-grid: ML exploration v2 stage-1 grid (cells x seeds, out-of-sample walk-forward signals).
    mg = sub.add_parser("ml-grid", help="Stage-1 grid of the ML exploration v2 (cells x seeds, signal-level scoring).")
    mg.add_argument("--config", default=None, help="JSON file: a list of cells (or {\"cells\": [...]}). Required unless --report-only.")
    mg.add_argument("--out", default=None, help="Output directory (results.jsonl, predictions/, errors.jsonl, report.md, dashboard.html). Required unless --report-only.")
    mg.add_argument("--cpu-slots", type=int, default=None, help="Worker processes for the tabular families. Required unless --report-only.")
    mg.add_argument("--report-only", default=None, metavar="DIR",
                    help="Rebuild report.md and dashboard.html (gate included) from DIR/results.jsonl and exit; runs nothing.")
    mg.add_argument("--gpu-slots", type=int, default=3,
                    help="Worker processes of the GPU pool (tsai-* / darts-* families), separate from --cpu-slots (default 3).")
    mg.add_argument("--limit-cells", type=int, default=None, help="Run only the first N cells of the config.")
    mg.add_argument("--cache-root", default=None, help="Cache folder holding AlpacaHistoryOHLCVProvider (default: the platform cache).")
    mg.add_argument("--rerun-mismatched", action="store_true",
                    help="Rows in --out/results.jsonl made under other settings or data are moved to results.stale.jsonl "
                         "and recomputed (default: refuse).")
    from app.services import ml_grid_bounds as _bounds                      # stdlib-only: the help must not load the runner
    mg.add_argument("--eval-start", default=None, metavar="YYYY-MM-DD",
                    help=f"First day of the out-of-sample evaluation (default {_bounds.EVAL_START}); after the data start "
                         f"({_bounds.DATA_START}) and before --eval-end.")
    mg.add_argument("--eval-end", default=None, metavar="YYYY-MM-DD",
                    help=f"Last day of the evaluation (default and latest {_bounds.EVAL_END}).")
    mg.add_argument("--retry-timeouts", action="store_true",
                    help="Run again the (cell, seed) tasks that timed out in an earlier run (default: skip them).")
    mg.add_argument("--cores", type=int, default=None,
                    help="Logical cores to share between all workers of BOTH pools (cpu and gpu slots): n_jobs per "
                         "fit = cores // total workers (default: all).")

    # ml-features: the point-in-time daily feature store of the ML exploration v2.
    mf = sub.add_parser("ml-features", help="Build the point-in-time daily feature store (ML exploration v2).")
    mf.add_argument("--symbols-file", required=True, help="Symbols to build rows for (one per line / whitespace).")
    mf.add_argument("--start", required=True, help="First day (YYYY-MM-DD).")
    mf.add_argument("--end", required=True, help="Last day (YYYY-MM-DD).")
    mf.add_argument("--groups", default=ML_FEATURES_DEFAULT_GROUPS, help="Comma list of feature groups.")
    mf.add_argument("--out", required=True, help="Store directory (features.parquet, meta, coverage report).")
    mf.add_argument("--membership-top-n", type=int, default=None,
                    help="Use the metric store's per-session top-N universe for X ranks and breadth (2020+, survivors only).")
    mf.add_argument("--purpose", default="dev", choices=("dev", "holdout"), help="Membership split (default dev).")
    mf.add_argument("--chunk-size", type=int, default=25, help="Symbols per build chunk.")
    mf.add_argument("--no-sector", action="store_true", help="The symbols are indices / ETFs: they have no sector.")
    mf.add_argument("--sector-override", action="append", metavar="SYM=Sector",
                    help="Sector for a symbol the metric store has none for (repeatable).")
    mf.add_argument("--min-share", type=float, default=0.7,
                    help="Coverage share under which a (group, year) is masked when the store is loaded (default 0.7).")
    mf.add_argument("--force", action="store_true", help="Rebuild even when the inputs are unchanged.")
    mf.add_argument("--holdout", action="store_true",
                    help="Build the HOLDOUT store: allow locked holdout symbols (refused otherwise) and record "
                         "purpose=holdout in the meta. The stage-1 grid refuses such a store.")

    # sync-cache: push the master's cache (diff, one tar) to a configured remote worker.
    sc = sub.add_parser("sync-cache", help="Push the master's cache to a configured worker.")
    sc.add_argument("--worker", required=True, help="Worker NAME (as configured on the master).")
    sc.add_argument("--ohlcv-history-source", required=True, choices=("fmp", "alpaca"),
                    help="Which OHLCV history to replicate. Required: only that history's folder "
                         "is pushed; the other source's history folder is neither copied nor "
                         "pruned.")

    # Split out the backtest passthrough before full parsing.
    if argv and argv[0] == "backtest":
        return _cmd_backtest(argv[1:])

    args = p.parse_args(argv)
    return {
        "serve": lambda: _cmd_serve(args),
        "fetch-cache": lambda: _cmd_fetch_cache(args),
        "prewarm": lambda: _cmd_prewarm(args),
        "build-screener-metrics": lambda: _cmd_build_screener_metrics(args),
        "recompute-screener-drops": lambda: _cmd_recompute_screener_drops(args),
        "fetch-options": lambda: _cmd_fetch_options(args),
        "cache-usage": lambda: _cmd_cache_usage(args),
        "cache-clear": lambda: _cmd_cache_clear(args),
        "runs": lambda: _cmd_runs(args),
        "replay": lambda: _cmd_replay(args),
        "report": lambda: _cmd_report(args),
        "optimize": lambda: _cmd_optimize(args),
        "abandon-interrupted": lambda: _cmd_abandon_interrupted(args),
        "optimize-batch": lambda: _cmd_optimize_batch(args),
        "worker": lambda: _cmd_worker(args),
        "ml-search": lambda: _cmd_ml_search(args),
        "ml-grid": lambda: _cmd_ml_grid(args),
        "ml-features": lambda: _cmd_ml_features(args),
        "sync-cache": lambda: _cmd_sync_cache(args),
    }[args.cmd]()


if __name__ == "__main__":
    raise SystemExit(main())
