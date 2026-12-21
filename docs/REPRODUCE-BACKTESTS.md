# Reproducing our backtest results (equity and options)

The entry point for anyone who needs to reproduce a stored backtest, a GA optimization or a whole
grid from scratch. It links to the detailed runbooks and plans rather than repeating them.

Written 2026-09-26 against dev `d8a30842` (`APP_VERSION 2026.09.1200`, `TEST_APP_VERSION
2026.09.0095`). Every command, flag, path and env var below was checked against that tree by grep
or `--help`. A number marked **measured** comes from a run; one marked **estimate** says where it
comes from. **(unverified)** marks what could not be checked from the repository.

**Updated 2026-11-11** on top of `feat/premium-mandatory-loss-exit` (`2c933332`: `TEST_APP_VERSION
2026.11.0199`, `APP_VERSION 2026.11.1283`, `ba2_common 2026.11.00050`; after the rebase onto dev `f8f065a2` on 2026-11-12 the branch's own changes carry `TEST_APP_VERSION 2026.11.0200`, `APP_VERSION 2026.11.1287`, `ba2_common 2026.11.00051`, because dev had reached 0199 / 1286 / 00050 with other work). Added: §4.7 (Alpha Vantage analyst
estimates), §4.6 (repair of a truncated option-download day), §5.6 (the goal2027 stock grid), §5.7 (stage-2 option
style jobs) and §5.8 (the small-account chain); §6.3 gained the boundaries from 2026-11-07 to 2026-11-11. A fact that
exists only in the owner's or operator's records, not in the repository, is marked **operator record 2026-11-11**.
Commands of §4.1, §4.2 and §5.3 now state `--estimates-source` (required since 2026-11-07, §4.7).
2026-11-12: the `burst10k` style, its `jobBurst` seed policy and job 5 of the small-account chain (§5.7, §5.8); the
`wheel50k_ndx` style, `jobNdx`, the NASDAQ universe, the `ndx30` screen preset and job 6 (§5.7, §5.8); the whole
small-account chain moved to the Alpha Vantage option store (§4.6, §5.8, §6.3).
2026-11-13: the `cheap10k` style (the wheel at $10k on large caps priced $10..$50), its `jobCheap` seed policy, the
`cheap50` screen preset and job 7 of the small-account chain (§5.7, §5.8, §6.3).
2026-12-16: §4.0.2 (recorded data cuts, `prepare_history.py --data-cut`: every cut is a new pair of Alpaca stores) and
§4.8 (the 2026-12-01 refresh for goal2027 phase B and the next option grid: per-source needs, the commands started, the
steps after them); §4.7 states the 7-day refetch age of the estimates cache.

---

## 0. Status of each result family

| Family | Where it stands (2026-11-11) | Runbook |
|---|---|---|
| Equity GA grid `goal2020` | 45 jobs, 2020-01-01..2025-12-31, scored on `consistent_annual_return` (status of 2026-09-26, not re-checked) | [RUNBOOK-goal2020-grid.md](RUNBOOK-goal2020-grid.md) |
| Equity walk-forward grid `goal2027` | Restarted 2026-11-11 15:11 UTC on dev `c96b00bd`, 47 cells, remote227 (**operator record 2026-11-11**). Phase A (data to 2025-12-31); phase B waits for January 2027 data. The per-calendar-year trade floor, the SPY-regime split and the S8/S9 strategies are in this restart. Never compare its fitness with goal2020 rows. | §5.6, [plans/2026-10-25-goal2027-grid-design.md](plans/2026-10-25-goal2027-grid-design.md) |
| Option stage 1 (`-st1fix`) | 16 DeterministicScorer jobs on 97 names on remote227 (status of 2026-09-26, not re-checked) | §5.3 below, `tools/stage1_run.sh` header |
| Option stage 2 (style jobs, 750 names) | Five jobs finished on remote227: A (mid), P (premium), P50k (premium at $50k), C (long), L10 (long10k) (**operator record 2026-11-11**). All ran BEFORE the 1-contract floor was removed (TEST 0187) and before the cap-drawdown stop (TEST 0200): redo them on the current code. The small-account chain (premium_stop, mid_share, redo of L10 and C, since 2026-11-12 the $10k burst10k and the $50k wheel50k_ndx, and since 2026-11-13 the $10k cheap10k; all seven on the Alpha Vantage option store, owner 2026-11-12, waiting for the AV download) is prepared and NOT launched. | §5.7, §5.8, `docs/plans/2026-09-25-option-stage2-plan.md` |
| Option data preparation | One-command pipeline `tools/prepare_option_universe.py` (merged) | §4.4, [RUNBOOK-option-universe-data.md](RUNBOOK-option-universe-data.md) |
| Alpha Vantage option store | Download still running, about 14 days in total at the rate limit (**operator record 2026-11-11**) | §4.6 |
| Alpha Vantage analyst estimates | Tool and `--estimates-source` flag merged 2026-11-07; the goal2027 restart uses `alphavantage` (**operator record 2026-11-11**) | §4.7 |

**All option grid results produced before the 2026-09-24/25 engine fixes are void** (§6.3). §6.3 lists every later
boundary; the ones that void or split a family are: estimates look-ahead and price-target split basis (2026-11-07),
the Senate House-disclosure gap (TEST 0181), the 1-contract floor (TEST 0187), the per-year trade floor (TEST 0192)
and the equity-cap wipe-out stop (TEST 0200).

---

## 1. Overview

### 1.1 Terms

| Term | Meaning here |
|---|---|
| **Backtest** | One run of one expert with fixed settings and rulesets over a universe and a date window, replayed day by day through the same expert, ruleset and risk-manager code that trades live. It produces trades, an equity curve and metrics. Engine: `daily_expert` (`testplatform/backend/app/services/backtest/`). |
| **GA optimization** | A genetic search over expert settings, risk-manager/TP/SL parameters, ruleset toggles and thresholds, screener ranges and the entry weekday. One job evolves one population. The search scores every individual (a "trial", i.e. one backtest) with a fitness metric (`testplatform/backend/app/services/strategy_fitness.py`). |
| **Grid** | A driver script that runs many GA jobs one after another: `tools/run_screener_capband_matrix.py` (equity), `tools/run_options_matrix.py` (options). |
| **Hermetic** | A backtest reads **pre-warmed caches only** and makes 0 network calls (`hermetic_fmp_history()` and `cached_only=True`, `daily_backtest_handler.py:928-956`). A cache miss aborts the run rather than fetching. API keys are therefore needed to **warm** data, not to run a backtest. |

### 1.2 The two platforms

| | Trade app (`ba2_trade_platform/`) | Test platform (`testplatform/`, CLI `ba2-test`) |
|---|---|---|
| Purpose | Live and paper trading | Backtests, GA optimization, robustness |
| DB | `~/Documents/ba2/trade/db.sqlite` | `~/Documents/ba2/test/dl_forecasting.db` |
| Shared | Both import `packages/common`, `packages/providers` and `packages/experts`, and share the raw provider cache `~/Documents/ba2/common/cache` (`CACHE_FOLDER`) |
| Needed to reproduce results? | No (only to forward-test a winner) | Yes |

Everything lives under `BA2_HOME` (default `~/Documents/ba2`). See
[testplatform/README.md](../testplatform/README.md#data-and-cache-layout) for the layout and the
path overrides (`CACHE_FOLDER`, `DATABASE_URL`, `LOG_FOLDER`, ...).

### 1.3 Where results land (test DB)

| Table | Content |
|---|---|
| `strategy_optimizations` | One row per GA job: `name` (the resume key, §5.5), config, status (`running`/`completed`/`failed`), per-generation history, best params |
| `backtests` | Every persisted backtest: `trades`, `equity_curve` and `drawdown_curve` blobs, metrics, `ga_fitness`, `labels`, `optimization_id` |

At the end of a job the launcher re-runs and persists its **TOP-N** (`--save-top`, default 5) as
`TOP<rank>-<job name>` rows. The TOP-N is distinct by *fitness*, not by *behaviour*: a converged
job's top ranks are often inert-gene clones of one strategy. To get the best N that trade
differently, run `tools/persist_distinct_topn.py` after the job (rows `DTOP<rank>-<job>`, label
`TopNDistinct`; it prints per-year returns and top-1/top-5 concentration). Report the economics
(profit, CAR, max drawdown) next to fitness with `tools/report_grid_results.py`.

```bash
python tools/persist_distinct_topn.py --opt-id <id> --dry-run            # selection table only
python tools/persist_distinct_topn.py --opt-id <id> --n 10 --skip-already-persisted
python tools/report_grid_results.py --like %<job-name-fragment>% --top 3
ba2-test runs list --group <optimization_id>                             # the rows of one job
ba2-test report                                                          # HTML summary
```

`persist_distinct_topn.py` runs outside any grid memory governor. Next to a live grid keep
`--parallel 1`; it refuses below `--min-free-gb` (default 20) free RAM.

---

## 2. Required APIs and keys

### 2.1 Reproducing backtests vs trading live

| Service | Reproduce backtests | Live trading | Used for |
|---|---|---|---|
| **FMP** (Financial Modeling Prep) | **Required** to warm the cache (not at run time) | Required | OHLCV, split/dividend calendars, statements, grades, price targets, earnings, insider, Senate/House, market cap |
| **ThetaData** | **Required for option grids** (backfill only) | No | 2020+ option EOD history with greeks and open interest |
| **Alpha Vantage** (premium, 75 calls/minute for the KEY) | **Required for two things, both warm-only**: (1) the second option store, `tools/download_av_option_chains.py` (§4.6); (2) point-in-time analyst estimates, `tools/backfill_av_estimates.py` or `ba2-test prewarm --estimates-source alphavantage` (§4.7). Not needed to run a backtest. | `ba2_providers/alpha_vantage_common.py` (news, fundamentals) only | `HISTORICAL_OPTIONS` chains; `EARNINGS_ESTIMATES` + `EARNINGS` |
| **FRED** | Required to warm DeterministicScorer's macro series **and `DGS3MO`, the risk-free rate every option backtest prices with** (not at run time) | Required for DS live | `VIXCLS`, `UNRATE`, `BAA10Y`, `T10Y3M` (`DeterministicScorer/data.py:74`); `DGS3MO` (option Black-Scholes rate, `ba2_providers/macro/risk_free_rate.py`) |
| **Finnhub** | Only for `FinnHubRating` | Only for `FinnHubRating` | Recommendation trends |
| **Alpaca** | No (only the legacy `sqlite` option store, `ba2-test fetch-options`, floor 2024-01-18) | **Required** (the broker) | Orders, positions, live option snapshots |
| **TastyTrade / dxfeed** | No (older `tastytrade` store, floor 2022-10-01) | No | Superseded by ThetaData for 2020 windows |
| **LLM keys** (OpenAI etc.) | **No** — every backtestable expert is LLM-free | Only for TradingAgents and the AI news/overview/social providers | — |

With a warmed cache imported from another machine (§4.5), a backtest or a grid runs with **no
key at all**, because runs are hermetic. That holds as long as nothing is missing: a cache miss
aborts the run.

### 2.2 What each backtestable expert reads

Source: `_SUPPORTED_EXPERTS` in `testplatform/backend/app/services/backtest/daily_backtest_handler.py:234`
and the prewarm table `FETCHER_METHODS` in `testplatform/backend/app/services/prewarm_fetchers.py:45`.

| Expert | Data read in a backtest (all from the FMP cache unless noted) | Prewarm with `ba2-test prewarm --experts` |
|---|---|---|
| `FMPRating` | Grades history (`stable/grades-historical`, `stable/grades`), price targets (`api/v4/price-target`, `api/v4/price-target-consensus`), `api/v4/upgrades-downgrades-consensus`. **Starts 2022-01-01**: FMP's price-target history is empty before ~2021-04. | `FMPRating` |
| `FMPEarningsDrift` | `past_earnings_quarterly` (earnings calendar) | `FMPEarningsDrift` |
| `FMPInsiderClusterBuy` | Insider trades (`api/v4/insider-trading`, namespace `insider_v2`) and the price-target model inputs. No large-cap insider data. | `FMPInsiderClusterBuy` |
| `FactorRanker` | Statements, past earnings and estimates, 1d OHLCV (12-1 momentum; 252-bar warmup) | `FactorRanker` |
| `DeterministicScorer` | 1d OHLCV (260-bar warmup), annual income/balance/cash-flow statements, grades history, past earnings, price targets, **FRED** macro | `DeterministicScorer` (also refreshes FRED) |
| `FMPSenateTraderWeight` / `FMPSenateTraderCopy` | `stable/senate-trades-by-name`, `stable/house-trades-by-name`, `api/v3/historical-price-full` for ~1,800 disclosed tickers | `FMPSenateTraderWeight` |
| `FinnHubRating` | Finnhub recommendation trends (`finnhub_api_key`) | `FinnHubRating` |
| `ETFTrend`, `PullbackReversion` | 1d OHLCV only | (no prewarm entry; `fetch-cache`) |
| `FMPEarningsEvent` | Past earnings × OHLCV (620-bar warmup) | (no prewarm entry) |

Screener runs and the option gate also need the **screener metric store** (FMP historical market
cap, `api/v3/historical-market-capitalization`). The option split-basis checks need the FMP split
calendar (`api/v3/stock_split_calendar`) and dividend calendars.

**Estimates (since 2026-11-07).** The experts that read analyst estimates (FactorRanker's SUE; the price-target model of
DeterministicScorer, FMPEarningsDrift, FMPInsiderClusterBuy and FMPSenateTraderWeight) read them through the run's
`--estimates-source` (4.7): FMP's snapshot cannot be read at a historical date in a backtest, so a point-in-time run needs the
Alpha Vantage cache (`av_eps_consensus`, `mc_stock_split`). `PullbackReversion` (goal2027, 5.6) reads 1d OHLCV only.

**FMP plan tier: (unverified).** No document or code names the plan. The endpoints above include
v4 price-target history, insider trading, and Senate/House disclosures. Check that your plan
serves them before you warm. `fmp_common.py` rate-limits and backs off globally; it does not
encode a quota.

**ThetaData:** the provider uses the official cloud `thetadata` Python library with an API key.
**No local Theta Terminal is needed any more.** The terminal transport on `127.0.0.1:25503` was
replaced on 2026-09-02 (`packages/providers/ba2_providers/options/thetadata.py:1-9`). One
session per key, so concurrency is threads in one process. The subscription tier is
**(unverified)**. The backfill assessment
([2026-09-03-thetadata-eod-backfill-assessment.md](2026-09-03-thetadata-eod-backfill-assessment.md))
lists "4 (Standard limit)" concurrent requests and measured runs at 6 and 10. The data needed is
EOD option history with greeks (`option_history_greeks_eod`) and open interest back to 2020.

### 2.3 Where keys are configured

| Key | Test platform (reproducing) | Trade app (live) |
|---|---|---|
| FMP | AppSetting `FMP_API_KEY` in the test DB, or env `FMP_API_KEY`. The launcher mirrors the DB value into the env at startup (`ba2test_launcher.py:112-117`). Scripts that bypass the launcher need `DB_FILE`/`DATABASE_URL` pointed at the test DB, or they fail with "FMP API key not configured". | AppSetting `FMP_API_KEY` (Settings page) |
| FRED | AppSetting **`fred_api_key`** (the Settings -> API Keys page saves it under that name). Env `FRED_API_KEY` overrides it when set. Every reader in both apps goes through `ba2_common.core.fred_api_key`. | AppSetting `fred_api_key` (env `FRED_API_KEY` overrides) |
| Alpha Vantage | AppSetting **`alpha_vantage_api_key`** (premium) in the DB passed as `--db` to `tools/download_av_option_chains.py` and `tools/backfill_av_estimates.py`; `ba2-test prewarm` reads it from the test DB (`ba2_common.config.get_app_setting`). Never printed; error text is redacted. | AppSetting `alpha_vantage_api_key` (Settings page) |
| ThetaData | `tools/warm_options_history.py --api-key`, else env `THETADATA_API_KEY`, else AppSetting `thetadata_api_key` read from `--db <sqlite>` (`warm_options_history.py:416-440`) | — |
| Finnhub | AppSetting `finnhub_api_key` | AppSetting / `.env` `FINNHUB_API_KEY` |
| Alpaca | AppSettings `alpaca_market_api_key`/`_secret` (only for `fetch-options`) | Per account: `api_key`, `api_secret`, `paper_account` in the account's settings (`AlpacaAccount.py:486-488`) |
| LLM | — | `.env` `OPENAI_API_KEY` and the Settings page |

The FRED key has one canonical name, `fred_api_key`. Before 2026-09-26 the test platform's
Settings page saved it as `FRED_API_KEY`, which nothing read (AppSetting lookups are exact). A
row left under that name is now refused with a pointer to
`python tools/migrate_fred_api_key.py --db <db>`, which moves it (idempotent). A backtest host
needs **no** FRED key: runs read the synced `<CACHE_FOLDER>/fred/*.json` files only.

**Option risk-free rate.** Every option backtest inverts its bars' greeks and prices its
Black-Scholes marks at the **as-of 3-month Treasury (FRED `DGS3MO`)**, read cache-only from
`<CACHE_FOLDER>/fred/DGS3MO.json`; a run refuses to start when that file is missing or does not
cover `[start - warmup_days, end]`, and records the source in its results
(`options_risk_free_rate_source`). `options_risk_free_rate` in the run config or env
`BACKTEST_OPTIONS_RISK_FREE_RATE` set an explicit constant instead (recorded as `explicit`).
**Option results produced before 2026-09-26 used a flat 4.5%** and do not reproduce on current
code; the trade popup still shows their greeks at the 4.5% they used.

---

## 3. Hardware

### 3.1 Memory per trial slot

| Workload | RAM per slot | Source |
|---|---|---|
| Light equity experts, large-cap band (~105 screened symbols) | ~2.5-3.5 GB | measured 2026-08-20 (DS), memory note on distributed worker sizing |
| Equity mid band (~580 symbols) | ~6.3 GB | same |
| Equity small band (~1,320 symbols) | 7.4-13.0 GB; **size on the peak child** | same |
| FMPSenateTraderWeight | ~11-12 GB steady (12.3 GB measured after the 2026-09-06 fix) | measured; runbook §3 |
| Option trial, 2020 ThetaData window, **before** shared arrays | ~15.6 GB private (OOM at 20 and at 16 slots on remote227) | measured 2026-09-14, `stage1_run.sh` header |
| Option trial **with** shared arrays (since `c608ac05`) | ~1-3 GB private per consumer. The columns are mapped once per host from `<CACHE_FOLDER>/_derived`. | measured; `stage1_run.sh` header, `docs/plans/2026-09-14-shared-arrays-across-workers.md` |
| Derived-array build transient | ~2.3x the frame; ~7-8 GB for ThetaData TSLA. Build at `--jobs 3-4`. | measured; `build_shared_arrays.py --help` |
| ThetaData backfill (`warm_options_history.py`) | ~6 GB for the plan phase alone; 17.9 GB at concurrency 6. **Run at 3.** | measured 2026-09-03 (857 symbols) |

Measure option consumers by **private** bytes (`/proc/<pid>/smaps_rollup`
Private_Clean+Private_Dirty). RSS counts shared mapped pages and overstates them.

### 3.2 Reference hosts

| Host | RAM | Use | Notes |
|---|---|---|---|
| Local Windows workstation | 64 GB (63.7 GB reported) | Data prep, equity master, 4 local slots max | Shared with the live platforms on 8080-8082 |
| remote227 (Linux) | 251 GB | Option stage 1 at **28 slots at ~65-70 % RAM**; equity grid worker | Derived cache ~58 GB. CPU count **(unverified)**. |
| remote150 | 32 GB | Equity worker, 6 slots | — |

### 3.3 Minimum and recommended specs (estimates)

These are **estimates** derived from the figures above, not tested configurations.

| Goal | Minimum | Recommended |
|---|---|---|
| Re-run single stored backtests (equity or option) | 16 GB RAM, 4 cores | 32 GB |
| Equity grid, large band | 32 GB (4 slots × ~3.5 GB + master) | 64 GB + a remote worker |
| Equity grid, mid/small bands or Senate | 64 GB at 4 slots (small band peaks 13 GB/slot) | 128-256 GB |
| Option stage 1 (97 names) | 64 GB at ~8 slots after the prewarm (**estimate**: ~3 GB private × 8 + mapped columns + master) | 256 GB at 28 slots (remote227) |
| Option stage 2 (750 names), a style job | The 2026-11-05..08 jobs ran on remote227 with 24 worker slots (**operator record 2026-11-11**); the memory per trial of 750 names is **(unverified)** | — |
| Worker slots | `ba2-test worker --workers N`; default CPU count - 1 | Size N from RAM: `(total × 0.85 - server RSS) / peak child RSS` |

### 3.4 Disk

| Item | Size | Source |
|---|---|---|
| ThetaData option store, local workstation | ~15.6 GB | local measurement (operator, 2026-09) |
| ThetaData option store, remote227 (819 of the 820 large-cap names) | ~18 GB | stage-2 plan §2 |
| Alpha Vantage option store (856 names, 2020-2026-11) | 45-80 GB, central 63 GB (**estimate**, section 4.6) | measured 55.5 B/row on AAPL/HOG |
| FMP OHLCV cache | ~16 GB | local measurement |
| `fmp_history` | ~8 GB | local measurement |
| `market_conditions` | ~2 GB | local measurement |
| Screener metric store | ~1.5 GB | local measurement |
| Derived `.npy` cache (`_derived`) | ~58 GB on remote227 | measured |
| Test DB | 24 GB on 2026-08-04, and it grows with every persisted row | goal2020 runbook §8 |
| Logs | not rotated; one `serve` log reached 20 GB | goal2020 runbook §9 |

Budget **~150-250 GB free** for a full option setup plus the test DB (**estimate**: the sum
above plus headroom).

---

## 4. Data preparation

Run everything from the repo root with the test venv (`~/ba2-venvs/test`, installed by
`install.ps1 -TestOnly -Editable` / `install.sh --test-only --editable`). `ba2-test` is that
venv's console script for `testplatform/ba2test_launcher.py`.

### 4.0 Price history: the Alpaca-built OHLCV cache (equity backtests from 2026-10-20)

*Status 2026-11-11: merged. A new equity backtest or GA job is stamped `ohlcv_history_source: alpaca` by default
(`DEFAULT_BT_HISTORY_SOURCE`, `ba2_common/core/ohlcv_history.py`); an option job stays on `fmp` unless it states
`--ohlcv-history-source alpaca` (the stage-2 style jobs do, §5.7). The FMP cache of step 1 of §4.1 is what
`--ohlcv-history-source fmp` reads. `grid_goal2020.sh` and `grid_goal2027.sh` pass no such flag, so their jobs take the
equity driver default, `alpaca` (checked with `run_screener_capband_matrix.py --help`); a goal2020 relaunch therefore
needs the Alpaca cache of this section, not only step 1 of §4.1. Plan: [plans/2026-10-20-alpaca-history-source.md](plans/2026-10-20-alpaca-history-source.md).*

One command, resumable, stops for a human at the split review:

```bash
python tools/prepare_history.py --source alpaca --steps download,split-table,ipo-dates,build,verify [--dry-run] [--from-step X]
python tools/prepare_history.py --source fmp --steps download,verify      # the FMP cache, same layout
# last step of BOTH sources: market-condition manifests on that cache (needs --universe-file --start --end, see 4.3)
python tools/prepare_history.py --source alpaca --steps market-conditions --universe-file <universe.txt> --start 2020-01-02 --end 2025-12-31
```

| # | Step | What it does | Inputs -> outputs |
|---|---|---|---|
| 1 | `download` | `tools/alpaca_history_download.py` with the recorded arguments: RAW (unadjusted) SIP bars + market-wide corporate actions, resumable chunk by chunk | -> `~/Documents/ba2/alpaca_store` (1Day + 5Min from 2019-01-01, 7,048 symbols) and `~/Documents/ba2/alpaca_store_daily2016` (1Day + corporate actions from 2016-01-01, 11,621 symbols); both `asof 2026-10-12`, `--end 2026-10-13`, `--max-gap-days 5`, dev account-1 market-data keys; run 4 (5-minute store, phases `daily,intraday`) and run 5 (daily store) fetch the rename successors, i.e. the NEW tickers of name changes (Alpaca keys history by the current ticker), each into the store that lacks them (`_meta/rename_successors_missing_5min.txt` / `_daily.txt`, per store: a successor can have daily bars and no 5-minute ones) and only when its list is non-empty; a first `split-table` run writes the lists, then `download`, then `split-table` and `build` again; runs 6 (5-minute store, phases `daily,intraday`) and 7 (daily store, phase `daily`) fetch the **CUSIP-change predecessors** (rules below; lists `cusip_predecessors_missing_5min.txt` / `_daily.txt`, same cycle) |
| 2 | `split-table` | Judges every split listed by Alpaca or FMP (FMP splits calendar, cached) against prices; rule set in `ba2_providers/ohlcv/alpaca_history/split_table.py` | -> `<cache>/AlpacaHistoryOHLCVProvider/_meta/split_table.json`, `split_accepted.csv`, `split_review.csv`, `split_vs_fmp.csv`; also `rename_successors.csv` (old, new, process_date, old_last_bar, new_in_store, new_in_5min: store symbols whose real series ended <= 15 days before a name change) and `rename_successors_missing_daily.txt` / `rename_successors_missing_5min.txt` (the new tickers each store lacks, fetched by the next `download`; the spin-off analogue is `spinco_symbols_missing.txt`) |
| 3 | `ipo-dates` | Caches the FMP company-profile `ipoDate` of every store symbol (`/api/v3/profile`, 100 symbols per request, key from `--db` read only when a symbol is missing; a rerun is OFFLINE, `--refresh-ipo-dates` fetches again). It is the evidence the build needs to tell a REUSED ticker from a long suspension of the same company | -> `<cache>/AlpacaHistoryOHLCVProvider/_meta/ipo_dates.json` (`{SYM: "YYYY-MM-DD" or null}`; null = FMP has no profile or no ipoDate) |
| 4 | `build` | Applies the table (prices / factor, volume x factor), New York-naive dates, 5-min regular session only, same files and columns as the FMP cache. **Drops Alpaca's placeholder daily bars** (`v == 0` and `n == 0`: a flat no-trade day; no backfill, counted per symbol as `dropped_placeholders` in the manifest and in the run summary; the split-table step drops them too). Repairs bad daily High/Low prints against the 5-min envelope (`_meta/bar_repairs.csv`, witness `fmp`, `yahoo` or `override`; unsettled prints that every available witness also carries beyond the envelope are `_meta/consolidated_prints.csv`). Records exchange suspensions and delistings in `_meta/suspensions.json` (every run of >= 20 NYSE sessions with no Alpaca bar is an event, owner decision 2026-10-22: `otc_suspension` when the FMP file covers the run and traded on >= 80% of its sessions, `exchange_gap` otherwise; `delisted` is a last bar > 5 sessions before the store's last session); the backtest closes a held position at its last exchange close and blocks re-entry until the symbol resumes, for all three kinds. **Reused tickers** (the series joins two companies, e.g. VG = Vonage until 2022-07, Venture Global from its 2025-01-24 IPO): when the FMP profile `ipoDate` falls after the last bar before a >= 20-session gap and no later than 7 calendar days after the gap's END (the current company listed after the old series ended: the earlier bars predate it, so dropping them only loses data, never mixes companies), the bars BEFORE that gap (daily and 5-minute) are dropped and the symbol is listed in `_meta/reused_tickers.json` (`reused`: gap, dropped range and counts, evidence); a gap whose ipoDate is missing or more than 7 days after its end is `ambiguous` (`no_ipo_date`, `ipo_after_resume`, `no_ipo_dates_file`) (nothing dropped, listed in the same file and in the run summary `gaps_for_review` for a human to decide; never a guess); an ipoDate on/before the last bar before the gap is the same company (history kept, the gap stays an event). Needs `ipo_dates.json` (step 3); without it every gap is listed `no_ipo_dates_file` | -> `<cache>/AlpacaHistoryOHLCVProvider/<SYM>_1d.parquet`, `<SYM>_5min.parquet`, `_meta/build_manifest.json`, `_meta/suspensions.json`, `_meta/reused_tickers.json` |
| 5 | `verify` | Data-quality gate: structure, coverage, 5-min last close vs daily close, residual jumps, High/Low envelope, Yahoo, `intraday_outage` (liquid names' regular 5-min bars vs FMP's per session), comparison with the FMP cache; known vendor-event days and the screener's excluded symbols (below) | -> `<report>/verify/*.csv`, exit 1 on any FAIL; a full run (no `--symbols`) writes `<cache>/AlpacaHistoryOHLCVProvider/_meta/gate_certificate.json` (PASS/FAIL + build manifest sha256), which the `market-conditions` step requires. **Always pass `--panel-symbols ~/Documents/ba2/common/cache/screener/daily_panel/<panel>/symbols.json`** (the current screener daily panel, 03d21a4a2f176c69 since 2026-10-22): without it the thresholds judge every built symbol, not the panel, and `residual_jumps` / `yahoo` FAIL (seen 2026-11-04) |
| 6 | `market-conditions` | `warm_market_conditions.py plan -> build --cache-only -> verify -> prepare-host` for `ohlcv-v1` and `ta-structure-v1` on this source's cache (§4.3); refused without `--universe-file --start --end`; exit 1 if any profile fails | -> `<cache>/market_conditions/` manifests; digests per profile in the JSON report |

Rules to know:
- **Same `--end` on every resume** of the download, or every daily file is fetched again. The download refuses
  an end after today 00:00 UTC (no unfinished day is ever stored). Never mix stores with a different `asof`
  (the ticker-mapping date: a renamed company's history sits under its current symbol).
- An intraday symbol-year missing at most 5 traded days is stored with the days listed
  (`days_without_intraday_bars`, kept empty by the build); more is refused. Zero-trade daily bars are Alpaca
  placeholders and expect no intraday bars.
- **CUSIP-only change that restarts Alpaca history (TEVA 2026-09-14, found 2026-11-04).** A `name_changes` row with
  `old_symbol == new_symbol` and different CUSIPs (an ADR becoming ordinary shares) is a new security under the same ticker;
  `build_rename_map` skips it (no ticker moves), and fetched as of the store's `asof` Alpaca returns only the NEW security's bars
  (TEVA: 21 daily bars, 2026-09-14..2026-10-12, instead of 2,709 from 2016). Fetched as of the day BEFORE the change it returns the
  whole old series (verified 2026-11-04: `asof=2026-09-13` -> 2,709 daily bars from 2016-01-04). The mechanism: (1) `split-table` derives
  the rows from the pinned corporate actions plus the stores (`cusip_predecessors.csv`, columns symbol, process_date, CUSIPs,
  first_bar, key, in_daily, in_5min): a change qualifies when the symbol's first real daily bar is on/after `process_date` and at most
  7 days after it (a series that starts before the change, e.g. an IPO the week before, holds the old security already and is NOT
  listed). The list is DERIVED, not hand-kept: a hand list goes stale at the next `asof` refresh, and the build re-checks each key
  against the same actions anyway. 220 CUSIP-only changes exist in the daily2016 store's actions; today exactly one qualifies (TEVA).
  (2) `download` runs 6/7 fetch the store key `SYMBOL@<asof>` (here `TEVA@2026-09-13`: folder `symbol=TEVA@2026-09-13`, own manifest,
  every chunk records its own `asof`; the symbol is requested from Alpaca without the suffix; the window ends at the change date, so
  nothing at/after it is fetched). The store's pinned `asof` is untouched for every ordinary symbol (`open_store` still refuses to mix),
  and the key cannot collide with the symbol's own chunks. Existing chunks are never altered. (3) `split-table` / `build` /
  `ipo-dates` ignore the key as a symbol; `build` merges it into the symbol's series: old bars STRICTLY before the change (daily and
  5-minute), then the current series. It REFUSES (`BuildError`) when the key matches no CUSIP-only name change dated asof+1 in the actions,
  when a chunk was fetched with another asof or is empty/refused, when the current series already has a bar before the change (overlap),
  when the seam does not line up (median of Alpaca raw close / FMP close over the last 10 sessions before vs the first 10 from the change
  differs by more than 2%, i.e. the old and new security are not 1:1; FMP is the witness only, and no FMP file or fewer than 3 common
  sessions per side also refuses), or when Alpaca lists a split / spin-off inside the old range that the split table never judged
  (it sees the current series only; decide it in `split_overrides.json`). The merged symbol's build-manifest entry carries `predecessor`
  (key, cut, bars, dropped bars, seam statistics) and the old chunks' hashes enter `inputs_sha256`.
- Adjusted: splits, reverse splits, same-symbol unit splits, stock dividends, and spin-offs (factor 1 + rate x
  spun-off close / parent close on the ex-date, prices only: the engine does not credit spun-off shares, so an
  unadjusted parent would show a fake loss, e.g. IAC 2020-07-01). Not adjusted: cash dividends. Reused tickers and
  bankruptcy re-listings (an unexplained overnight jump beyond x5) are series breaks: only the segment after the last
  break is kept.
- Split decision, per event with factor f: proven by the raw overnight jump (within x1.15 of f, |ln f| >= ln 1.25)
  or by the **FMP step** (FMP adjusted close / Alpaca raw close steps by f within 2% across the date: the market
  move cancels out, so it measures exactly what FMP applied). Small factors only when both vendors list them.
  Undecided events are NOT applied and land in `split_review.csv`; owner decisions go in
  `ba2_providers/ohlcv/alpaca_history/split_overrides.json` (a `pending` reviewer refuses the run). Override
  `kind`s: `split` (default: accept with a `ratio` / reject a listing), `spinoff` (ratio = the factor prices before the
  date are divided by; composes with a split override on the same day, e.g. ENOV 2022-04-05) and `bar_cap`
  (`field` High|Low: the build caps that daily value at the 5-min all-session envelope bound, a row of
  `bar_repairs.csv` with witness `override`; KORE 2023-05-23 Low, SHMD 2024-04-23 High). The file is hashed into the
  split table (`overrides_sha256`); the build refuses when it changed since `split-table`.
- **`verify` classes that do not block** (all listed, never silent): `known_vendor_event` days
  (`KNOWN_VENDOR_EVENT_DAYS` in `verify.py`: the 2019-08-12 Argentine ADR crash, the 2020-03 circuit-breaker days,
  2021-04-19 / 2021-10-25 / 2022-01-24 / 2022-03-08 where Alpaca history misses most of the session for ~60% of
  liquid names, the 2023-01-24 NYSE auction glitch) in `hl_envelope`, `residual_jumps`, the Yahoo mismatch runs and
  `intraday_outage` -> `verify/known_vendor_events.csv`; every other day keeps the blocking rules. An `intraday_outage`
  day outside that list (>= 20 liquid symbols with < 50% of FMP's >= 60 bars) FAILs. Symbols excluded from the
  universe (`screener/panel_exclusions.json`, kind `exclude`: IAC, ADEA, IPEXR, ...; the same list the screener
  reads) are never panel symbols in the gate and are listed in its `excluded` summary.
- Vendor list defects this guards against: Alpaca lists spurious events (HON, NVS, IR, DRS) and misses splits (KOD,
  UHAL, SNX, RTX); FMP has CRWD mixed basis, META before 2022-06, and adjusts spin-offs (HON, IAC).
- **Known limitation, accepted (owner 2026-10-25): some Alpaca daily closes are not the official close.** On a few
  days the 1Day bar's close is a print from outside regular hours (late or after-hours), not the closing auction.
  Example: SPY 2020-03-12, Alpaca daily close 255.24, its own last regular-session 5-min close 248.10, FMP / official
  248.11 (+2.9%). Measured 2026-10-24 on 99 symbols (SPY, QQQ, the 97-name option universe), 2020-2025: the daily
  close differs from the last regular 5-min close by > 0.1% on a median 2.3% of days and by > 0.5% on 0.27%; the
  worst are the 2020-03 crash days (SPY 2.9%, TTE 8.8%, BAC 4.2%) and ADRs (SAN: 53% of days > 0.1%). The build does
  NOT replace them and `verify` does not block on them (they sit under its blocking threshold). Effect: logic that
  reads daily closes (indicators, SMA/RV regimes, ATR) is slightly off on those days; the SPY regime calendar built
  on Alpaca vs FMP closes differs on 0.07% (trend) / 0.80% (vol) of 2020-2025 sessions
  (`test_files/probe_spy_regime_source_disagreement.py`, arrives with the SPY-gate merge). Intraday decision prices (the 5-min bar that ended) are
  unaffected.

Why the switch (measured 2026-10-20 on the 4,465 screener-panel symbols with data, 2020-2025): days with 5-min
bars FMP 84% / 93% / 97% vs Alpaca 94% / 97% / 98% (2020 / 2023 / 2025); symbols whose 5-min close misses the same
vendor's daily close by > 2% on > 50% of days (wrong split basis, e.g. AMC x5/x10): FMP 144 (435 symbol-years),
Alpaca 0. The free Alpaca plan only refuses SIP data from the last 15 minutes, so finished-session history is the
full SIP tape.

Runs of record:

| Date | Step | Result |
|---|---|---|
| 2026-10-13..16 | download (`alpaca_store`) | 7,048 symbols, 0 failed, 232 refused chunks, 7.6 GB |
| 2026-10-20 | download (`alpaca_store_daily2016`) | 11,621 symbols: 7,984 written, 3,767 empty (funds/OTC without Alpaca bars), 0 failed, 12,075 requests, 425 MB, 1 h 31 min |
| 2026-10-20 | split-table (raw jump only) | 7,854 symbols, 1,620 events accepted, 2,311 review rows; superseded by the FMP-step run |
| 2026-12-16 (started) | download, cut `2026-12-01` (4.0.2), pass 1 | new stores `alpaca_store_asof20261201` (8,626 symbols) and `alpaca_store_daily2016_asof20261201` (13,101), seeded from the 2026-10-12 stores + the dated universe; log `~/Documents/ba2/logs/data-refresh-2026-12-01/alpaca_download.*.log` (**operator record 2026-12-16**) |

#### 4.0.1 The DATED, survivorship-free stock universe (owner decision 2026-11-07)

A symbol is eligible from its listing until its delisting. `tools/screener_store_universe.txt` (4,733 names) is today's
listing plus 144 delisted names that happened to be in a scratch file; it misses SIVB, FRC, TWTR, ATVI, XLNX, CTXS, SPLK,
PXD, HES, ANSS, CERN and ~1,600 more delistings of 2019-03..2026-11. **The January data rebuild MUST use the dated
universe**, not the committed survivor file:

```
python tools/build_screener_universe.py --keys-db ~/Documents/ba2/trade/db.sqlite --account-id 1            # dry run: report only
python tools/build_screener_universe.py --keys-db ... --account-id 1 --end <rebuild end> --write           # writes the files below
```

Output: `tools/screener_store_universe_dated.txt` (base order, additions appended sorted),
`tools/screener_store_universe_dated.dates.tsv` (symbol, first month, **last bar = the delisting date**, source, name) and
`<work-dir>/report.json` (counts by reason; every rejection with its detail). The work dir (`--work-dir`, default
`~/Documents/ba2/common/cache/_universe_build`) caches every API response, so a re-run costs nothing. Cost of a cold run
(measured 2026-11-07): ~300 Alpaca requests (assets x2, one corporate-actions call per month, batched monthly bars, batched
last-month daily bars) and ~200 FMP profile calls. Credentials: an account's `api_key`/`api_secret` (a PAPER account is fine,
asset list and SIP history are public) from `--keys-db`, the FMP key from its `appsetting.FMP_API_KEY`; nothing is printed.

Sources and rules (full list in the tool's docstring): Alpaca inactive assets, the ACQUIREE of every cash/stock/stock-and-cash
merger and every worthless removal in the span (Alpaca drops many dead tickers from its asset list; TWTR, ATVI, SPLK, PXD, HES
exist only there), FMP delisted-companies page 0 (our plan returns only the newest 100), plus
`tools/screener_universe_extra_delisted.txt` (reviewed bankruptcies with no merger record: SIVB, FRC, ...). Kept: NYSE / NASDAQ /
AMEX common shares and ADSs. Rejected, counted by reason: ETFs and funds (FMP flag), warrants / units / rights / preferreds /
notes (name and five-letter-series rules), OTC and ARCA/BATS rows, class-share symbols with `.`/`-`, CUSIP-like ids,
**renames** (old side of a name change whose new symbol is listed: the rename machinery of `rename_successors.csv` carries the
history; a successor on OTC such as RAD -> RADCQ after a bankruptcy is a delisting), **reused tickers** (two inactive assets with
one ticker, an FMP ipoDate after the last bar, a month without any bar between first and last, FMP "actively trading" while
Alpaca bars ended): those go to the report for a human, never guessed. Each kept name has Alpaca daily bars in the span and
its delisting date is its last daily bar. SPAC common shares are kept (the base file holds 272 SPAC names); `--exclude-spacs`
drops them.

Rebuild order with the dated file (replaces `tools/screener_store_universe.txt` in rows 3 and 3b of 4.1 and in the Alpaca download
and `prepare_history.py` steps): (1) download (`alpaca_history_download.py` / `prepare_history.py --steps download`,
`--symbols-file tools/screener_store_universe_dated.txt`); (2) `split-table,build,verify` (the build writes
`_meta/suspensions.json`: every added name must appear there as `delisted` with the same last session);
(3) **regenerate the allow-stale list** from that `suspensions.json` (delisted events whose last bar is > 10 days before `--end`;
the old 144-name file is far too short, expect ~1,700 names) and pass it as `--allow-stale-symbols`; (4) metric store and daily
panel (`build-screener-metrics ... --daily-panel`): delisted names drop out of the metric store 7 calendar days after their last bar
(`staleness_max_days`) and out of the panel from the morning after their last session (BUILD_REV 4, see below);
(5) consistency check, no network: `python tools/build_screener_universe.py --out tools/screener_store_universe_dated.txt --check-cache
<cache>/AlpacaHistoryOHLCVProvider/_meta/suspensions.json` (exit 1 on any added name without a matching `delisted` event).
The snapshot of 2026-11-07 is committed for review; regenerate it in January with the rebuild's `--end`.

How the backtest treats a name that delists mid-run (tests: `testplatform/backend/tests/backtest/test_suspension_liquidation.py`,
`packages/providers/tests/test_live_sim_build.py`): the daily engine closes a held position at the last exchange close on the first
session after the last bar (`delisting_liquidation`, a synthetic FILLED order, logged WARNING), cancels its working orders, never
fills after the last bar and blocks re-entry; the screener panel masks the symbol from the morning after its last session (before
BUILD_REV 4 an unreviewed delisting lingered up to 35 days as a candidate the engine then refused). **Exit price of a delisting (2026-11-07):** a worthless removal, a bankruptcy ticker (RAD -> RADCQ) or an extras-file name tagged `worthless` (SIVB, FRC, ...) liquidates at **0** (`delisting_worthless`); a cash merger at the corporate action's per-share cash (`delisting_cash_merger`); stock-for-stock mergers and unknown reasons at the last close (`delisting_liquidation`, WARNING logged, counted in `BacktestAccount.delisting_exit_counts`). The table is `<cache>/AlpacaHistoryOHLCVProvider/_meta/delisting_terminals.json`, installed after the cache rebuild with `build_screener_universe.py --out ... --install-terminals <cache>/_meta/suspensions.json` (stamped with the suspensions build; a terminal recorded for another last session is ignored). Without the file every delisting closes at the last close, as before. It is NOT covered by the gate certificate: every worker's cache must carry the same file (`cache push` after installing), or master and worker price delistings differently. A delisting within the last 5 sessions before the store's end is not yet a
`delisted` event (build slack).

#### 4.0.2 Data cuts: the history to a later date (`--data-cut`, from 2026-12-16)

A **data cut** is a recorded name for "the raw Alpaca stores through session X". It is a code constant,
`DATA_CUTS` in `tools/prepare_history.py`, and every step takes it as `--data-cut` (default `2026-10-12`, the
stores of record above, so every older command still means what it meant).

| Cut | `--end` (first day not fetched) | `asof` | Stores (under `~/Documents/ba2`) | Symbols (seed) | `--verify-years` default |
|---|---|---|---|---|---|
| `2026-10-12` | 2026-10-13 | 2026-10-12 | `alpaca_store` (5-minute), `alpaca_store_daily2016` (daily) | each store's `symbols.txt` (7,048 / 11,621) | 2019-2025 |
| `2026-12-01` | 2026-12-02 | 2026-12-01 | `alpaca_store_asof20261201`, `alpaca_store_daily2016_asof20261201` | the 2026-10-12 store's `symbols.txt` + `tools/screener_store_universe_dated.txt` (4.0.1): 8,626 (5-minute) / 13,101 (daily) | 2019-2026 |

**Every cut is a NEW pair of stores, never an extension of an older one.** The build manifest's `store_asof` is read
everywhere as "the date the build runs to": the market-condition warmup (a series ending before it), the live corporate
actions (sessions since the build), the option split basis, and the build's own `delisted` events (a last bar more than 5
sessions before the asof). Extending a store with its old asof would therefore mis-date all of them, and a ticker renamed
after the old asof would keep its history under the OLD name while the screener and FMP know the new one (the class of the
2026 OGG / NSLR / SHOE / VIVO failures, 5.6). The cost: a cut re-downloads the whole history (about 3.5 days for the
5-minute store at the recorded `--rpm 150`).

The download step **seeds** a new store before its first run: `symbols.txt` = the union of the cut's recorded files (order
kept, de-duplicated, `#` lines skipped), the daily store's spin-off list (`symbols_spinco_20261020.txt`) copied from the
older store, and `SEED.json` with the path and sha256 of every source. A rerun with the store already seeded checks that
`symbols.txt` still equals the seed and REFUSES otherwise (a cut holds exactly its seed; another universe is another cut).
Runs 3-7 of the table above then work as before; their lists (`spinco_symbols_missing.txt`, `rename_successors_missing_*`,
`cusip_predecessors_missing_*`) live in `<cache>/AlpacaHistoryOHLCVProvider/_meta` and are rewritten by each `split-table`,
so the FIRST download of a cut also fetches the previous cut's leftovers (harmless: they are current tickers or predecessor
keys) and the cut's own lists are fetched by the second download after its first `split-table`.

The whole sequence for a cut (each command resumable; `--data-cut` on every step selects the stores and the verify years;
`split-table` needs no `--fmp-to`: its default, the store's asof + 1 day, is the cut's end):

```bash
P="python tools/prepare_history.py --source alpaca --data-cut 2026-12-01 --report-dir <dir>"
$P --steps download                         # pass 1: seeds the stores, runs 1-3 (+ old leftovers in 4-7)
$P --steps split-table                      # writes the cut's rename / CUSIP / spin-off lists (and replaces the cache's split table!)
$P --steps download                         # pass 2: the cut's own successors / predecessors / spin-offs
$P --steps split-table                      # final table; review split_review.csv, decide pending rows in split_overrides.json
$P --steps ipo-dates,build --workers 6      # build REWRITES <cache>/AlpacaHistoryOHLCVProvider in place
$P --steps verify --workers 6 --panel-symbols ~/Documents/ba2/common/cache/screener/daily_panel/03d21a4a2f176c69/symbols.json
```

**What `split-table` and `build` replace.** Both write into the ONE Alpaca cache folder of the host
(`<cache>/AlpacaHistoryOHLCVProvider`): from the first `split-table` of a cut until its `build` and `verify` finish, the cache's split
table no longer matches its build manifest and gate certificate, so jobs and live readers on that host refuse the cache
(split basis, market-condition `plan`). Run them only when no local job reads the cache, and never on a grid host while a job
there runs (copy the finished cache over at a job boundary, 5.4). After `verify`: the allow-stale list and the dated-universe
check of 4.0.1 (steps 3-5), the metric store and panel (4.1 row 3) and the manifests (4.3), all with the cut's end.

Known gaps of the `2026-12-01` cut: a listing after 2026-10-12 is in no seed file (the dated universe is the 2026-11-07
snapshot of today's listing plus delistings), so IPOs of 2026-10-13..12-01 are absent; the next cut can add a newer
`build_screener_universe.py --end <cut> --write` snapshot as a seed file. `verify` knows NYSE sessions through 2026-12-31
only (`verify._sessions`): a cut in 2027 needs that range extended first.

**The next cut (December, owner 2026-12-16).** Add one `DATA_CUTS` entry (end = cut + 1 day, asof = the cut, two new store
names, the seed, `verify_years`), commit it, and run the same sequence with `--data-cut <new cut>`; the other sources (4.6,
4.7, 4.8) take the new date as their `--end`.

### 4.1 Equity (goal2020 and single equity backtests)

| Step | Command | Notes |
|---|---|---|
| 1. OHLCV | `ba2-test fetch-cache --provider fmp --timeframes 5min,1d --start 2020-01-01 --end 2025-12-31 --symbols @<universe.txt> --workers 5` | goal2020 prices on **5min** bars. `grid_goal2020.sh` refuses to start below 75 % coverage per band (`tools/check_window_coverage.py`). Fetch the warmup before `--start` for FactorRanker (252 bars) and DeterministicScorer (260 bars). |
| 2. Expert histories | `ba2-test prewarm --symbols @<universe.txt> --experts FMPRating,FMPEarningsDrift,FMPInsiderClusterBuy,FactorRanker --end 2025-12-31 --estimates-source fmp` | **`--estimates-source {fmp,alphavantage}` is required** (no default; since 2026-11-07 the command refuses without it). `alphavantage` also warms the Alpha Vantage estimate namespace per symbol (§4.7). Add `FMPSenateTraderWeight` with `--start` to pre-compute Senate scores. Since TEST 0181 (2026-11-08) the Senate prewarm also warms a trader roster, the tickers it names in `[start - 300 d, end]` and the pre-cap House backfill (§6.3); a Senate cache warmed before it is incomplete. |
| 3. Screener metric store | `ba2-test build-screener-metrics --start 2020-01-01 --end 2025-12-31 --market-cap-min <loosest cap> --cadence-days 7` | Default path `~/Documents/ba2/common/cache/screener/metric_store`. It **must reach `ym=2020-01`**; `grid_goal2020.sh` checks this. The small-band floor is $50M (`--screener-cap-band` help); the exact `--market-cap-min` of the existing store is **(unverified)**. Build time **(unverified)**. **On the Alpaca history source (from 2026-10-21)**, rows 3 and 3b in one command (`--symbols-file` and `@FILE` now resolve against the directory you run from, so relative paths work; before this fix only absolute ones did): `ba2-test build-screener-metrics --store ~/Documents/ba2/common/cache/screener/metric_store_alpaca_20261021 --ohlcv-history-source alpaca --start 2020-01-01 --end 2026-10-12 --market-cap-min 0 --cadence-days 7 --drop-days 5 --max-lookback 30 --symbols-file tools/screener_store_universe.txt --allow-stale-symbols @tools/screener_store_allow_stale_alpaca.txt --daily-panel`. The allow-stale list = the universe symbols the build's `_meta/suspensions.json` records as `delisted` (event `[last bar date, end, kind, n, ...]`) whose last bar is more than 10 days before `--end` (the build refuses any other stale symbol); regenerate it whenever the universe or the cache changes (the current 144-name file reproduces from the 2026-10-12 build, BDCIU removed). The universe file (4,733 symbols) dropped BDCIU (a SPAC unit whose real 100-share prints repeat exactly, tripping the frozen-run gate). Of record (2026-10-22, local, on Alpaca cache build `20261022T161730Z-94bd45e0`): store `metric_store_alpaca_20261022`, daily panel `03d21a4a2f176c69` (4,723 symbols, 2019-03-01..2026-10-12, the 23 reviewed exclusions of `panel_exclusions.json` incl. the 11 reused-ticker / unclean-rename entries of the 2026-10-21 rename audit and the 5 `ipo_after_resume` tickers of the 2026-10-22 gap/reuse audit; allow-stale list unchanged at 144). Previous: `metric_store_alpaca_20261021` / panel `c51b6cd21e67a890` (cache build `20261021T135237Z-4de54841`). | **Frozen-run gate (2026-10-22):** >= 3 consecutive scans with identical close / 20-day volume / RVOL fail the build only when they are served by >= 3 DISTINCT bars that are identical in Open/High/Low/Close/Volume (a feed repeating complete bars); one bar carried over several scans, or two identical real prints (a thin SPAC unit such as BDCIU: 100 shares at 10.25 twice), pass. Measured on BDCIU: old rule 1 run, new rule 0 on every weekly alignment. |

| 3b. Screener simulation data (criteria `live-daily-v2`, classic `--screener` jobs) | `ba2-test prewarm --screener-panel --screener-store ~/Documents/ba2/common/cache/screener/metric_store --start 2020-01-01 --end 2025-12-31` (or `ba2-test build-screener-metrics ... --daily-panel`) | For the store's universe: the vendor's bulk share table (1 call, refreshed weekly), the vendor's dated **share history** per symbol (1 call/symbol, ~4.7k first time, ~45 min at 3/s, resumable), the **split calendar** per symbol (1 call for each symbol without one, ~2.3k first time), the market-cap/float caches where missing, then the **daily criteria panel** `<cache>/screener/daily_panel/<fingerprint>/` (~1 GB, ~13 min). Every fetch failure ends the run with an ERROR (re-run resumes). `optimize --screener` resolves the newest panel once, stamps `screener_opt.panel` (path relative to the cache root) and `panel_fingerprint` on the job, and REFUSES when the panel is missing, does not cover `[start - 260 d, end]`, was built under another `criteria_version`, lists a symbol that is in the vendor's current listing but has stale bars (or no share source, or no split calendar). Older panel directories are kept until removed by hand (the build prints their sizes). Remote workers receive the panel directory and `screener_fundamentals/{shares,splits}` with `cache push` (a new directory per build: `cache push` compares path and size, so rebuilding in place would never ship). Design and validation: [docs/plans/2026-10-08-screener-live-sim.md](plans/2026-10-08-screener-live-sim.md). |

The screened universe of each band is derived from the store, so step 1 needs the union of
symbols the store can ever screen in. `grid_goal2020.sh` prints each band's union in its
preflight.

### 4.2 Options (stage 1: 97 names)

Universe: `tools/options_universe_top100.txt` (**97 symbols**; SPCX was removed on 2026-09-16).
Window 2020-01-01..2025-12-31 on the `thetadata` store (history floor 2018-09-14).

| # | Step | Command | Measured cost |
|---|---|---|---|
| 1 | ThetaData backfill | `python tools/warm_options_history.py --provider thetadata --wide --symbols-file tools/options_universe_top100.txt --start 2020-01-01 --concurrency 3 [--db <sqlite with thetadata_api_key>]` | 857-name projection: ~6 days (**estimate**, assessment doc §3). 97 names: **(unverified)**. Run at concurrency 3 under a memory cap. The plan phase alone is ~6 GB. |
| 2 | FMP 1d OHLCV | `ba2-test fetch-cache --provider fmp --timeframes 1d --start 2018-12-01 --end 2025-12-31 --symbols @tools/options_universe_top100.txt` | Start ~13 months early: DS needs 260 bars of warmup (×1.45 calendar days per bar, `daily_backtest_handler.py`) |
| 3 | DS prewarm | `ba2-test prewarm --symbols @tools/options_universe_top100.txt --experts DeterministicScorer --end 2025-12-31 --estimates-source fmp` | `--estimates-source` is required (see 4.1). |
| 3b | Risk-free rate | `python tools/refresh_fred_cache.py --series DGS3MO` (needs the FRED key), then on every grid host `python tools/refresh_fred_cache.py --check-rate-window 2020-01-01 2025-12-31` (cache only) | `stage1_run.sh` runs the check and refuses to launch without the series |
| 4 | Screener gate store | `ba2-test build-screener-metrics --start 2020-01-01 --end 2025-12-31 --market-cap-min 10000000000 --cadence-days 7` | `stage1_run.sh` refuses to launch without it |
| 5 | Market-condition manifests | `stage1_run.sh` runs `plan -> build --cache-only -> verify -> prepare-host` per profile (§4.3) | 45-70 min for both profiles cold (753 names, data runbook) |
| 6 | Shared-array prewarm, **run twice** | `python tools/build_shared_arrays.py --options-store thetadata --universe-file tools/options_universe_top100.txt --ohlcv-provider FMPOHLCVProvider --interval 1d --start 2020-01-01 --end 2025-12-31 --warmup-days 60 --jobs 4` | The second run must report **0 built** and every symbol opened. Mandatory before a cold launch: 24 cold consumers building different keys can OOM the host. |

**Split-basis repair.** ThetaData strikes are as-traded; FMP spot is split-adjusted. The option
path now uses the as-traded basis with overrides (`ba2_common.core.split_basis_overrides`) and a
guard. `warm_market_conditions.py plan` runs the split-basis preflight and refuses a name whose
basis it cannot settle. Repair it with `build --plan <plan> --fetch-missing --concurrency 3`,
which replaces the file wholesale. On 2026-09-16, 13 symbols took ~6 s and 13 provider calls.
See the goal2020 runbook, "Published snapshots".

**Holiday-Thursday repair re-run.** A store backfilled before `expiry_calendar` learned the
holiday shift holds `exp=<Friday>` partitions with zero contracts and no `exp=<Thursday>`
partition for every expiry the exchange moved off a closed Friday: 2020-04-09, 2020-07-02,
2020-12-24, 2020-12-31, 2021-04-01, 2021-12-23, 2022-04-14, 2023-04-06, 2024-03-28,
2025-04-17, 2025-07-03 (the Thursdays of Good Friday and the July 4 / Christmas / New Year
Fridays; 11 per symbol). The vendor streamed those rows and the old wide loop dropped them. The
planner now adds the calendar expiries a cached synthetic contract list lacks (using the strike
ladder already cached), so re-running the same command plans exactly those 11 expiries per
symbol: every COMPLETE/EMPTY partition is skipped and the few pending ones fall below
`--wide-min-pending`, so they are fetched per expiry, not by a wide re-fetch. Check first with
`--dry-run` (no vendor request; it prints the per-symbol pending counts):

```bash
python tools/warm_options_history.py --provider thetadata --wide --symbols-file tools/options_universe_stage2.txt     --start 2020-01-01 --end 2025-12-31 --concurrency 3 --dry-run     # then the same without --dry-run
```

The wide loop now also prints one `WARNING ... DROPPED` line per symbol when a stream carries
bars for an in-window expiry that is neither owed nor already finished, so a future gap of this
kind shows in the log. `cache_health_check.py` reports the missing Thursdays as expiry gaps
until the repair is done.

**Not run for stage 2 (known BT limit).** The ThetaData account was on the FREE tier on 2026-11-05 (every option-history request refused: "requires a standard subscription"), so the repair re-run above was not done; the owner chose to proceed without it. Stage 1, 1.5 and 2 therefore all lack these 11 holiday-Thursday expiries (including the April 2022 and April 2025 MONTHLIES): in those weeks a backtest selects the neighbouring Friday expiries (monthly-only names: May), while live has the Thursday. Run the re-run when a Standard subscription is active, and treat April 2025 results (tariff crash week) with that caveat until then.

**Option basis guard sweep (stage 2, 2026-11-05).** Before a stage-2 launch, replay the guard over the universe from every month start (a screener job admits a symbol on any date, and its first read is checked every session):

```bash
python tools/option_universe_preflight.py --universe-file tools/options_universe_stage2.txt --start 2020-01-02 --end 2025-12-31 \
    --sections guard --ohlcv-history-source alpaca --procs 6 --guard-phases 5 \
    --guard-starts <the first session of every month 2020-01..2025-12> --out preflight_guard.json
```

Result on the 752 names (~80 s): HARD (job-fatal) PRMB and AMC, removed from `tools/options_universe_stage2.txt` (750 names; reasons in `tools/options_universe_stage2_excluded.txt`); SOFT (entries withheld, recorded in the trial's `option_basis_guard.soft_skips`) AM, CIB, LW, PBR, RKLB, SMMT, SMR, STLA, SYM. A HARD finding blocks the launch; SOFT ones are review items.

### 4.3 Market-condition manifests

A manifest pins the immutable feature objects every trial reads (profiles `ohlcv-v1` and
`ta-structure-v1`). The **digest** is content-addressed and differs per host whenever the price
caches differ. Each host warms and verifies its own, and a job pins the digest in its name.

```bash
python tools/warm_market_conditions.py plan --profile ohlcv-v1 --ohlcv-history-source fmp \
    --universe-file tools/options_universe_top100.txt --start 2020-01-01 --end 2025-12-31 --out plan.ohlcv-v1.json
python tools/warm_market_conditions.py build --plan plan.ohlcv-v1.json --cache-only --print-digest --ohlcv-history-source fmp
python tools/warm_market_conditions.py verify --manifest <digest> --ohlcv-history-source fmp
python tools/warm_market_conditions.py prepare-host --manifest <digest> --profile ohlcv-v1 --ohlcv-history-source fmp
```

Repeat for `ta-structure-v1`. **Every `warm_market_conditions.py` subcommand needs
`--ohlcv-history-source {fmp,alpaca}`** (required, no default: an omission or a typo exits 2, so a vendor is
never picked silently). It selects the manifest's source profile and the price folder: `fmp` =
`<CACHE>/FMPOHLCVProvider` (profile `fmp-daily-split-adjusted-v1`), `alpaca` = `<CACHE>/AlpacaHistoryOHLCVProvider`
(profile `alpaca-daily-split-verified-v1`). `build` refuses a plan of the other source, `verify` and `prepare-host`
refuse a digest of the other source, and a job pinned to a manifest of another source profile refuses to start.
For `alpaca`, `build --fetch-missing` is refused (that cache is built only by `tools/prepare_history.py`) and `plan`
requires the gate's PASS certificate of the current build (`_meta/gate_certificate.json`, written by the full
`verify` step with the build manifest's sha256; none, a FAIL, or a manifest rebuilt since -> exit 1). The gate is what
certifies this cache's split basis. `plan` still runs the split-basis check against the splits the build applied
(`_meta/build_manifest.json`) and records it per symbol, but only a split the build lists that the stored series did
not absorb (`drift` on the `unadjusted` basis) makes the plan actionable; `undetectable` (factors below x1.5, stock
dividends), `mixed_basis` and `mixed` drift ask for a re-fetch, which this cache never does, so they are informational
(54 of the 753 stage-2 names on 2026-10-21, every one on FMP's basis across the date).

For `--source alpaca` the step plans with `--gap-fill previous` (the `fmp` path keeps its default, no fill): the
build drops Alpaca's placeholder daily bars, so thin names have real gaps in their series, and the previous valid bar
is carried forward inside the market-condition calculation only (the history files keep the gaps).

The command for an Alpaca job, per source, both profiles, with the universe (`tools/options_universe_top100.txt`
for the 97-name option universe; the 753-name stage-2 universe file for stage 2, see 4.4):

```bash
python tools/prepare_history.py --source alpaca --steps market-conditions \
    --universe-file tools/options_universe_top100.txt --start 2020-01-02 --end 2025-12-31
python tools/prepare_history.py --source alpaca --steps market-conditions \
    --universe-file <universe_stage2.txt> --start 2020-01-02 --end 2025-12-31
python tools/prepare_history.py --source fmp --steps market-conditions --universe-file <universe.txt> --start ... --end ...
```

It runs the four commands above for `ohlcv-v1` then `ta-structure-v1` (with `--ohlcv-history-source alpaca`), writes
each plan under `<report-dir>/market_conditions/`, and records both digests in
`prepare_history_alpaca_report.json` (`steps[-1].result.digests`). Digests differ **per source** (the manifest records
its source profile, and the prices differ) **and per host** whenever the price caches differ; feature objects are
content-addressed, so the two sources never overwrite or reuse each other's rows. Option jobs may run on either source since dev de90560c (Task 12: on `alpaca` the as-traded split basis comes from
the verified split table); stage 1 stays on `fmp`, stage 1.5 runs on `alpaca` (owner 2026-10-22). Pinned digests of record:

| Universe / host | `ohlcv-v1` (fmp) | `ta-structure-v1` (fmp) | `ohlcv-v1` (alpaca) | `ta-structure-v1` (alpaca) |
|---|---|---|---|---|
| 97 names, remote227, stage 1 since 2026-09-23 | `ca4d65d4…` (full digest in the job config, **not recorded in the repo**) | `2b6e8ca8…` (same) | `2b958769b8a44539d90b4f9b3e156a3e9a5461c425cb717c118400eb999c275f` | `7e1904763ec74ca61aa6f580f1328630c160e4de141bd93a4252fb71bdc42070` |
| 753 names (stage 2), local, synced to remote227 | `105278717aecf5471e9c01ef365a436eeaa917248e34c44e2af10643cf2489bd` | `dbac2c668a9a398c5efe000a6c260e81ee3a32279d2b7d0087862c7f4faf494e` | `59f8826b7381baa6039c8b5c2467c785aa0770e2435cf717537880183fa78d65` | `8fac4e9de1d2b68669d34b87ed121765979ae3f51a22e7eeefd8ea40869859d7` |
| 753 names (stage 2), local, Alpaca build `20261104T193527Z-5773e25c` (TEVA predecessor merge), synced to remote227 | (fmp unchanged) | (fmp unchanged) | `f0fe573aa4c92ca0f3a6cb88553c085f43b6dfe93b4994ab6c0a8d21e5db337a` | `e2ff85f617671c4b5ff8fde1e0375ecf7a4424b13ed9a12918c69df7624d1be4` |

Stage 2 (2026-11-04 on) uses the `20261104T193527Z-5773e25c` row: `prepare_history.py --source alpaca --steps split-table,build,verify,market-conditions --panel-symbols <screener daily panel 03d21a4a2f176c69 symbols.json> --universe-file tools/options_universe_stage2.txt --start 2020-01-02 --end 2025-12-31 --workers 6`; its window check leaves only PS (listed 2026-04-29, no 2020-2025 bars), so PS was removed from `tools/options_universe_stage2.txt` (752 names). The alpaca digests are those of the local workstation on the Alpaca cache build `20261022T161730Z-94bd45e0` (gate
certificate PASS, 2026-10-22: exchange_gap events, reused-ticker truncation, the TIGO rights-offering override), window
2020-01-02..2025-12-31, `--gap-fill previous`; a worker that holds the pushed cache reproduces them. The previous build
(`20261021T135237Z-4de54841`, 2026-10-21) gave `32b94b83…` / `61ea5c16…` (97 names) and `d00d1c52…` / `1b627b4c…` (753).

The 98-name workstation digests in the goal2020 runbook (`c9ba981f…`, `3c3020d0…`) predate the
2026-09-23 data repairs. To reproduce a specific job, read the digests from that job's
`strategy_optimizations` config.

### 4.4 Options (stage 2: 753 names) — the one-command pipeline

Follow [RUNBOOK-option-universe-data.md](RUNBOOK-option-universe-data.md). The universe is the
committed `tools/options_universe_stage2.txt`. The command is:

```bash
python tools/prepare_option_universe.py --universe-file tools/options_universe_stage2.txt \
    --start 2020-01-01 --end 2025-12-31 --report-dir reports/prep-<date> [--db <sqlite with the ThetaData key>] \
    [--dry-run] [--steps a,b] [--from-step X] [--procs 2] [--theta-concurrency 1]
```

| # | Step | What it does |
|---|---|---|
| 1 | `split-check` | `warm_market_conditions.py plan --profile ohlcv-v1 --ohlcv-history-source fmp`: split calendars plus the split-basis check per FMP file |
| 2 | `dividends` | `warm_dividend_calendars.py`: FMP dividend calendars for the guard's carry separation |
| 3 | `fmp-repair` | Force-refetches refused names, then re-checks (`repair --ohlcv-history-source fmp`; FMP only, the Alpaca cache is built by `prepare_history.py`). **Refuses while the US session is open.** |
| 4 | `thetadata` | `warm_options_history.py --provider thetadata --wide`: missing partitions, plus partitions made stale by a `ROOT_HISTORY` alias |
| 5 | `ds-prewarm` | `prewarm --experts DeterministicScorer` |
| 6 | `gate-check` | Screener gate-store rows per name |
| 7 | `manifests` | `plan` + `build --cache-only` for both profiles; the digests go into the report |
| 8 | `preflight` | `option_universe_preflight.py`: coverage, split basis, guard replay, DS inputs, gate store -> `preflight.json` |

The pipeline stops for a human at each decision: a still-refused name, a guard refusal, and
review findings. The runbook says how to resolve each (override, `ROOT_HISTORY` entry, or
exclusion). `prepare-host` on each grid host and syncing the tree are **not** part of it, and
neither is the option risk-free rate: run `tools/refresh_fred_cache.py --series DGS3MO` and
`--check-rate-window` (step 3b above) and sync `<CACHE_FOLDER>/fred/DGS3MO.json` to every host.

The universe `tools/options_universe_stage2.txt` (750 names since 2026-11-05) is the 820-name
`tools/options_universe_large_cap.txt` minus 70 recorded exclusions (PS, PRMB and AMC since 2026-11-04/05): 55 with no usable option chain
2020-2025, CBUS, BNT, BMNR, QXO, RGC and 7 ex-SPACs. The 67 names and the reason for each are in
`tools/options_universe_stage2_excluded.txt` (`SYMBOL<TAB>reason`, one per line).

Measured on 2026-09-25/26 (local box, from the data runbook and the repair log):

| Operation | Measured |
|---|---|
| Split-basis preflight over 820 names | ~2.5 h wall-clock; 820 FMP split-calendar requests |
| Preflight over 753 names at `--procs 2` | 28 min, peak 0.56 GB |
| ThetaData alias re-fetch (7 root groups) | 9,019 requests, 3.66 M rows, 1 h 12 min; each group 20-35 min, peak RSS < 0.4 GB |
| ThetaData full tree for one symbol (XYZ) | 1,851 requests, 55 min |
| FMP forced refetch | 94 names, ~120 MB |
| Dividend calendars | 796 requests, 12.6 MB |
| Both manifests, cold, cache-only, concurrency 1 | 45-70 min |

### 4.6 Alpha Vantage option history (second store, beside ThetaData; owner decision 2026-11-07)

`CACHE_FOLDER/AlphaVantageOptionsProvider/` is a SECOND parquet store with the ThetaData layout
(`<SYM>/exp=<DATE>/<SYM>_<DATE>_1d.parquet` + `_manifest.json`), read by the same `ParquetOptionsProvider`.
The ThetaData store is never touched; a job picks one with `--option-history-source {thetadata,alphavantage}`.
Code: `packages/providers/ba2_providers/options/alphavantage.py` (mapping, store), downloader
`tools/download_av_option_chains.py`. Needs the premium `alpha_vantage_api_key` AppSetting (75 calls/minute for the
KEY, shared with `tools/backfill_av_estimates.py`).

**Download.** One AV call (`HISTORICAL_OPTIONS&symbol=X&date=D`) is one end-of-day chain, so the unit is (symbol, NYSE
session). Resumable and crash-safe: a fetched day is staged in `<SYM>/_days/` and then recorded in
`<SYM>/_ledger.jsonl` (an empty chain is recorded too and never re-requested); staged days are compacted into the
`exp=` partitions every 200 days, at the end of each symbol and on Ctrl-C. A failed day is not recorded: it is in the
`--report` JSON with its reason and is retried by the next run. The API key is never printed (error text is redacted).

```bash
# the owner universe: 820 large caps + the top-100 list = 856 names, 2020-01-01 .. latest completed session
python tools/download_av_option_chains.py --symbols-file tools/options_universe_large_cap.txt     --symbols-file tools/options_universe_top100.txt --start 2020-01-01     --db ~/Documents/ba2/test/dl_forecasting.db --calls-per-minute 70 --report av_options_report.json
# --dry-run prints the calls still owed; --limit N is a smoke run; --root/--budget-file relocate the store/limiter
```

A refresh to a data cut is the same command over every option universe with `--end <cut>`: the ledger is per (symbol,
session), so it fetches only the sessions after the last run (the 2026-12-01 command is in 4.8).

Rate budget: `--calls-per-minute` is this process's own cap; `--key-limit` (75) is the ceiling over every process sharing
`--budget-file` (default `<cache>/_av_rate_budget.json`), so several downloaders coexist. `backfill_av_estimates.py` does
NOT use the file (it sleeps ~45 calls/min on its own): while it runs pass `--calls-per-minute 25`, then restart with 70
(resume loses nothing).

**Time.** 856 names x 1,722 sessions (2020-01-02..2026-11-06) = 1,474,032 calls: 13.7 days at 75/min, 14.6 at 70/min,
17.1 at 60/min (**estimate**; names listed after 2020 spend one call per empty session; the transfer is ~0.7 MB per call).

**Disk (measured 2026-11-07 on AAPL and HOG, 3 sessions each).** AAPL 2022-03: 1,716-1,764 contracts per chain; HOG 591. Parquet
zstd, one file: 55.5 bytes per contract-row with the greeks/size/mark columns (20.2 B AAPL / 14.5 B HOG for the 15 ThetaData-shaped
columns alone; the five greeks are ~31 B of the 55). Tiny 3-day partitions measure ~125-155 B/row (file overhead), so the figure
for a full store is the dense one. **Estimate**: 856 names x 1,722 sessions x 600-1,000 contracts = 0.9-1.5 G rows = **45-80 GB (central 63 GB)**,
against ~18 GB for the ThetaData store; staged days add <1 GB transiently per symbol.

**Mapping decisions** (module docstring has the evidence):

| AV field | Store column | Rule |
|---|---|---|
| `last` | `close` | ONLY on a day the contract traded (`volume > 0` and `last > 0`), else null: AV carries a stale `last` on no-trade rows (1,841 of 9,496 NVDA 2024-05-31 contracts had volume 0 and last > 0). Same rule as ThetaData (`close > 0` iff `volume > 0`). The backtest marks a no-trade row from its quote. |
| (none) | `open`, `high`, `low` | AV has no OHLC. Set = `close` on a traded day, else null. A `next_bar_open` fill reads `open` and refuses to fill on null, so null everywhere would make the store untradeable; the fill reference is the fill day's LAST print instead of its first (on the fill day, not look-ahead for decisions; coarser than a true open). Manifests say `ohlc: close-only`. |
| `bid`, `ask` | `bid`, `ask` | ThetaData's `_quote` rule: ask <= 0 means no quote; bid 0 with an ask is a real "nobody bids". |
| `volume`, `open_interest`, `implied_volatility` | `volume`, `open_interest`, `iv` | Int64 / Int64 / decimal; IV 0 or > 100 is null (ThetaData's `_clean_iv`). A row with neither a trade nor a quote is dropped. |
| `mark`, `bid_size`, `ask_size`, `delta`, `gamma`, `theta`, `vega`, `rho` | same names | Extra columns, kept for the record. The reader ignores them: it inverts its own greeks from `close`, as for every parquet store. |
| `strike`, `contractID` | `strike`, `occ_symbol` | **As-traded** strikes, like ThetaData: NVDA 2024-05-31 (10:1 split 2024-06-10) lists 1,005..1,165 around a ~$1,100 spot. The Part E split-basis machinery therefore applies unchanged. |

**Switching a job.** `--option-history-source alphavantage` on `optimize`, `optimize-batch`, `prewarm` (read-only coverage report of the AV store) and
`scripts/run_daily_backtest.py` (and `OPTION_HISTORY_SOURCE=alphavantage` for `tools/option_style_job.sh`, 5.7); it selects `options_store=alphavantage` and is recorded on the run config as `option_history_source`
(stating it with a contradicting `--options-store` is refused). The drivers `run_options_matrix.py`, `run_options2_matrix.py`,
`run_convex_matrix.py` take `--option-history-source` too (default `thetadata`, which is what they always did through `--options-store thetadata`):
`alphavantage` adds `--options-store alphavantage --option-history-source alphavantage` to every job, an `-optalphavantage` name suffix, and
joins the digest, the discovery name and the checkpoint fingerprint. `thetadata` adds nothing anywhere, so every existing job keeps its name, completion
row and checkpoint. History floor of the store: 2020-01-01. Warm the derived arrays for it with
`python tools/build_shared_arrays.py --options-store alphavantage --universe-file ...` like step 6 of 4.2.

Caveats: AV is queried by the CURRENT ticker only; renamed names (META before 2022-06, ...) may return nothing for the old period and are recorded
empty. Compare a job on the two vendors only after checking close/quote agreement on a sample (not done yet).

**What a row carries and what the backtest reads (from the code, 2026-11-12).** Both parquet stores have the same base
columns (`open high low close volume bid ask iv open_interest` per contract and day: ThetaData's EOD NBBO is real too, it is
not a close proxy). The AV store adds `mark`, `bid_size`, `ask_size` and the vendor's `delta gamma theta vega rho`, and has NO
open/high/low (they equal the close on a traded day, null otherwise). The reader (`parquet_options_provider.py`) maps
`bid`/`ask` onto every chain contract and every bar, keeps the vendor IV only as `vendor_iv` (selection uses its own IV), and
IGNORES the five vendor greeks and `mark`/`*_size`: greeks are Black-Scholes-inverted from the row's own close, on both stores.
**Fills do not trade at the stored bid/ask.** Under `next_bar_open` the reference price is the FILL day's `open`
(`BacktestAccount`, option fill path), which on the AV store is that day's last print (no print = no fill that day, the order
retries); the order then crosses half a spread: with `--option-spread-model pow-2026-09-22` (the job default) that half spread is
the DECISION bar's real quoted `(ask - bid) / 2` when the quote is valid (`bid > 0`, `ask > bid`), else the power law fitted on
ThetaData EOD quotes (`ba2_common/core/option_spread_model.py`). The model is store-agnostic: it reads `bid`/`ask`/`close`/`volume`
of whatever store the run reads, so it is the right one for the AV store as for ThetaData, and the only non-legacy model there is
(`legacy-pct` ignores quotes). Entry LIMIT prices are quoted from the chain contract's real bid/ask (the entry-cross gene concedes a
fraction of that spread).

**Status and a crash (operator record 2026-11-11).** The download of the owner universe is still running; about 14 days in
total at the rate limit (the estimate above). On 2026-11-12 it was at symbol 247 of 856, about 12 more days at 62 calls/min
(**operator record 2026-11-12**). A crash on 2026-11-10 left three TRUNCATED days for CGNX (2026-04-30,
2026-05-01, 2026-05-04). The cause is not recorded in the repository.

**Repairing a truncated or corrupt day. The tool has no command for this**; the procedure below is what the operator did,
and it relies only on the resume rule (a day not in the ledger is fetched again; `compact` dedupes on
`(occ_symbol, bar_date)` keeping the LAST row, `alphavantage.py`). Do it with NO downloader running on that symbol:

1. Stop the downloader (Ctrl-C compacts what it holds; a kill is also safe).
2. Back up `<cache>/AlphaVantageOptionsProvider/<SYM>/_ledger.jsonl`, then delete the lines whose `"d"` is a bad date
   (one JSON object per line: `{"d": "2026-04-30", "s": "ok", "rows": N, ...}`).
3. Delete `<SYM>/_days/<date>.parquet` for each bad date (a day already compacted has no staged file; step 4 replaces
   its rows).
4. Start the same download command again. Each removed day is owed, is fetched (one AV call) and is staged, ledgered
   and compacted; its rows replace the old rows of the same contracts. A contract that only the truncated copy lacked is
   simply added; there is no code path that deletes a row of a compacted partition, so if a bad day also put WRONG rows
   (not just missing ones) into `exp=` partitions, delete that symbol's `exp=*` partitions and its ledger and re-download
   the symbol (**untested**).
5. Check with `--dry-run` (the calls still owed: none for that symbol afterwards) and, for the read-only coverage report,
   `ba2-test prewarm --option-history-source alphavantage` (arguments as in its `--help`).

**Completeness check (2026-11-12).** `--require-complete` makes the downloader a launch guard (implies `--dry-run`: reads only the
ledgers, fetches nothing, needs no key): exit 0 when every session of `[--start, --end]` is recorded for every listed symbol (an
empty chain counts), exit 3 and the symbols that still owe sessions otherwise:

```bash
python tools/download_av_option_chains.py --symbols-file tools/options_universe_stage2.txt --start 2020-01-02 --end 2025-12-31 \
    --require-complete --db ~/Documents/ba2/test/dl_forecasting.db
```

On the owner PC on 2026-11-12: exit 3 for both small-account universes (531 of the 750 stage-2 names and 153 of the 201 NASDAQ
names still owe sessions). `tools/option_universe_preflight.py` reads only the ThetaData tree and is not the check for an AV job.

**The ten NASDAQ names outside the owner universe** (`tools/options_universe_nasdaq_av_extra.txt`: ADBE ADP ATVI CDNS CHTR INTU ISRG
REGN SNPS VRTX, needed by small-account job 6) are downloaded separately into the same store. With the main download running at
62 calls/min, give this one the rest of the key's 75 (the shared budget file keeps the sum under `--key-limit`); never run two
downloaders on the SAME symbol (one ledger, one staging directory):

```bash
python tools/download_av_option_chains.py --symbols-file tools/options_universe_nasdaq_av_extra.txt --start 2020-01-01 \
    --db ~/Documents/ba2/test/dl_forecasting.db --calls-per-minute 13 --report av_options_nasdaq_extra_report.json
```

About 17,300 calls (10 x ~1,730 sessions), ~22 h at 13 calls/min (**estimate**).

How a truncated day is recognised is **(unverified)**: the repository has no detector (the ledger records `rows` and, when
the mapping dropped rows, `in` and `dropped`), so the three CGNX days were found by the operator, not by a tool.

### 4.5 Alternative: import a warmed cache

```bash
# on the source machine (skip rebuildable/retired folders)
python tools/ba2_cache_export.py export --dest-dir <dir> --scope cache --exclude _derived --exclude "_stale-*"
python tools/ba2_cache_export.py export --dest-dir <dir> --scope bt-ga    # backtests + GA jobs, no cache
# on the target
python tools/ba2_cache_export.py import --archive <cache.zip> [--cache-dir <dir>] [--db-path <db>] [--overwrite] [--force]
```

Then rebuild the host-local pieces on the target: `build_shared_arrays.py` (twice) and
`warm_market_conditions.py prepare-host` per digest. `_derived` is per host. A digest resolves
only if the imported price cache is byte-identical to the one it was built from, so run
`verify` first. Export/import time for the full cache **(unverified)**.

### 4.7 Analyst estimates without look-ahead: `--estimates-source` and the Alpha Vantage cache

**The defect it fixes.** FMP's `/analyst-estimates` returns only TODAY's consensus. A backtest decision in 2021 that read it
saw the estimates as revised later, close to the actuals: look-ahead (`ba2_common/core/estimates_pit.py`, module docstring).
Since 2026-11-07 (TEST 0172-0177, merged in dev `e9b34dfb` and its follow-ups) every job names where its estimates come from:

| `--estimates-source` | Meaning |
|---|---|
| `fmp` | The FMP snapshot. An estimate read at a historical date RAISES `EstimatesNotPointInTime` in a backtest (the FMP price-target methods `forward` and `trailing` refuse; FactorRanker keeps the symbol with `estimate_std` empty and logs it). `reported` and `reported_2y` need no estimate (point-in-time from reported EPS). |
| `alphavantage` | The point-in-time quarterly EPS consensus: Alpha Vantage `EARNINGS_ESTIMATES` keeps per fiscal quarter a frozen value and its 7/30/60/90-day-ago values; `quarterly_consensus` anchors them on the REPORT date (the look-ahead-safe reading), divides by every split after the freeze date (FMP split calendar, namespace `mc_stock_split`) and drops label-shifted rows (compared with the `EARNINGS` endpoint). Read from the prewarmed cache only. The price-target method `consensus` is offered to the GA only on these runs. |

The flag is **required with no default** on `ba2-test optimize`, `optimize-batch` and `prewarm`, and on the grid drivers
(`run_screener_capband_matrix.py`, `run_options_matrix.py`, `run_options2_matrix.py`, `run_convex_matrix.py`); `grid_goal2020.sh` and
its siblings pass `fmp`, `grid_goal2027.sh` needs `ESTIMATES_SOURCE=fmp|alphavantage` in the environment. It is stamped on the
run config (`estimates_source`) and in the checkpoint fingerprint. **Job names:** `alphavantage` adds `-estalphavantage`; `fmp`
is the legacy implicit source and is kept OUT of names, digests and fingerprints, so every older job keeps its name, completion
row and checkpoint. A run whose name is a COMPLETED optimization stamped with the other source is refused. A stored row that
predates the flag re-runs on `fmp`; `tools/rerun_stored_row.py <id> --estimates-source ...` states it.

**Cache.** One payload per symbol, `<CACHE_FOLDER>/fmp_history/av_eps_consensus__<SYM>.json` (the two raw AV responses; the key is
never stored) plus `mc_stock_split__<SYM>.json`. A symbol AV has NO estimates for is stored as the empty sentinel (`[]`) so a
backtest can tell "checked, none" from "never downloaded"; measured 2026-11-07: about 1,640 of 6,381 universe symbols, mostly small
caps, and the empty answer is sometimes transient (a retry recovered about 5%). In a backtest such a symbol's estimate-based analysis
FAILS (`EstimatesUnavailable`); it never falls back to a non-estimate answer and the symbol stays in the universe for every expert
that reads no estimates. The engine counts these apart (`af.eu` per trial and job), outside the 5% failed-share refusal; a symbol
that was never downloaded is an ordinary prewarm gap and still counts.

**Command** (sequential, 2 AV calls per symbol, paced at <= 70 calls/minute, resumable: a symbol with a cached file is not asked
again; needs the `alpha_vantage_api_key` AppSetting of `--db` and `FMP_API_KEY` for the split calendars):

```bash
python tools/backfill_av_estimates.py --symbols-file tools/screener_store_universe_dated.txt \
    --symbols-file docs/strategy_research/atr_grid/senate_universe_2020_2025.txt \
    --db ~/Documents/ba2/test/dl_forecasting.db --report av_estimates_report.json
# --limit N is a smoke run; --retry-empty asks AV again for every symbol cached as "no estimates"
```

Run it with the checkout whose provider the backtests use (editable install). Time: the two files give 6,416 distinct
symbols (measured with the tool's own reader: 6,332 + 723, overlapping) x 1.71 s = **about 3 hours at the cap (estimate** from the
tool's pacing constant, empties paced like hits). The reader skips `#` comment lines since this update; before it, a universe
file with a comment header (the Senate file has 42) would have been read as symbols. It does not use the shared
rate-budget file of 4.6: while it and the option downloader run together, start the option downloader with `--calls-per-minute 25`.
The senate file named in the tool's own docstring (`~/Documents/ba2/senate_universe.csv`) is the operator's copy; the committed one
above is the same purpose. Then ship the namespace to the workers: the master's pre-flight pushes missing cache files (5.4), or
`ba2-test sync-cache --worker <name> --ohlcv-history-source alpaca` (the tool's docstring says `ba2-test cache push`, which is not a
subcommand). `ba2-test prewarm --estimates-source alphavantage --experts ...` warms the same namespace for the symbols and experts
you name.

**Not comparable across it** (also in 6.3): results of experts that read estimates (FactorRanker SUE; the DS, EarningsDrift,
InsiderClusterBuy and Senate price-target model) from before 2026-11-07; and any two runs on different sources, which is why the
name carries the source.

**Refetch age.** The backfill writes through the prewarm disk cache, which re-fetches a payload older than 7 days
(`_FMP_HISTORY_DISK_MAX_AGE_DAYS`, `fmp_common.py`; age is ignored only by a hermetic backtest). "Resumable" therefore holds
within 7 days: a rerun a week later asks AV again for every symbol (2 calls each), which is how a refresh brings the cache to
a later date. The payload records `fetched_on`; a backtest reads it point in time (`as_of`), so a later fetch adds quarters
and never moves an older decision.

### 4.8 The 2026-12-01 data refresh (goal2027 phase B and the next option grid; started 2026-12-16)

Owner 2026-12-16: download everything the next runs need through **2026-12-01 inclusive** (a Tuesday, a full session: the
last completed session the data holds), December to follow as the next cut about two weeks later. Consumers:

- **goal2027 phase B** (5.6): wf3's 2026 test, the verdict, the refit (2020-2026), full chains for the cells phase A did not
  reach; `ESTIMATES_SOURCE=alphavantage`; the dated universe (4.0.1) per the January rule.
- **The next option grid** (stage-1 walk-forward `tools/stage1_wf_run.sh`, stage-2 / small-account style cells
  `tools/option_style_job.sh` with `OPTION_HISTORY_SOURCE=alphavantage`): DeterministicScorer only, the AV option store, iv-v1
  gates, Alpaca history, the 2026 fold included (owner 2026-12-09: no 2026 holdout). It reads NO ThetaData (`--options-store
  alphavantage` everywhere; `option_universe_preflight.py` reads only the ThetaData tree and is not its check), so no ThetaData
  top-up is part of this refresh.

What each needs, per source (the date the data runs to is 2026-12-01 wherever a tool takes an end; the caches marked
"fetch-time" hold what the vendor serves on the fetch day, and backtests read them point in time / clamp by knowability):

| Source | Data | goal2027 B | option grid | Universe | Tool (section) |
|---|---|---|---|---|---|
| Alpaca | raw daily + 5-minute bars, corporate actions -> the Alpaca-built cache | yes | yes (daily) | the cut's seed: 8,626 / 13,101 | `prepare_history.py --data-cut 2026-12-01` (4.0.2) |
| Alpha Vantage | `HISTORICAL_OPTIONS` EOD chains, 2020-01-01..2026-12-01 | no | yes | 866: `options_universe_large_cap` + `top100` + `nasdaq` + `nasdaq_av_extra` | `download_av_option_chains.py` (4.6) |
| Alpha Vantage | EPS consensus (fetch-time) + FMP split calendars | yes | no (`--estimates-source fmp`) | 6,416: dated universe + Senate 2020-2025 | `backfill_av_estimates.py` (4.7) |
| FMP | DS fundamentals / price targets / earnings (fetch-time) | DS cells | yes | option universes; dated universe | `ba2-test prewarm --experts ...` (4.1, 4.2) |
| FMP | FMPRating, EarningsDrift, InsiderClusterBuy, FactorRanker histories (fetch-time) | yes | no | dated universe (6,332) | `ba2-test prewarm` (4.1) |
| FMP | dividend calendars (option basis guard) | no | yes | option universes | `warm_dividend_calendars.py` (4.4) |
| FMP | 1d OHLCV 2026 (the split-table / build / verify witness) | yes | yes | the 5-minute seed (8,626) | `ba2-test fetch-cache --provider fmp` |
| FMP | share history, split calendars, market cap / float -> metric store + daily panel | yes | yes (gate store, wheel panel) | dated universe | `build-screener-metrics --daily-panel` (4.1 row 3), after the Alpaca build |
| FMP | Senate / House trades, trader roster | Senate cells | no | Senate universe | `ba2-test prewarm --experts FMPSenateTraderWeight --start ...` (4.1) |
| FRED | DGS3MO (option risk-free rate), DS macro series (fetch-time) | DS | yes | - | `refresh_fred_cache.py`, `prewarm` (DS) |

**Rates.** Alpaca: the recorded `--rpm 150 --min-remaining 60` (one key, account 1 of the trade DB). Alpha Vantage: one premium
key, 75 calls/minute; `backfill_av_estimates.py` paces itself at up to 70/minute and does not use the shared budget file, so it
runs FIRST and the option downloader after it at `--calls-per-minute 70` (sequential, never together). FMP: the platform's rate
gate, one FMP process at a time. Keys: the test DB `~/Documents/ba2/test/dl_forecasting.db` holds the working premium AV key
(smoke 2026-12-16: one `HISTORICAL_OPTIONS` call, AAPL 2026-12-01, 3,532 rows; the trade DB holds another AV key), the FMP and
FRED keys; the Alpaca market-data keys come from `--keys-db` (default the trade DB, read-only). No key is printed.

**Started 2026-12-16 ~10:12 CET** (operator record 2026-12-16), from the worktree of branch `data/refresh-2026-12-01` with the
test venv (`PYTHONPATH` = the worktree's `packages/*`, `testplatform/backend`, `testplatform`; `DB_FILE` / `DATABASE_URL` = the
test DB), logs under `~/Documents/ba2/logs/data-refresh-2026-12-01/`:

```bash
# 1. Alpaca (detached; ~3.5 days for the 5-minute store, then ~2 h for the daily store)
python tools/prepare_history.py --source alpaca --data-cut 2026-12-01 --steps download --report-dir <logs>/reports
# 2. Alpha Vantage, in this order (one key)
python tools/backfill_av_estimates.py --symbols-file tools/screener_store_universe_dated.txt \
    --symbols-file docs/strategy_research/atr_grid/senate_universe_2020_2025.txt \
    --db ~/Documents/ba2/test/dl_forecasting.db --report <logs>/reports/av_estimates_report.json        # ~3-4 h
python tools/download_av_option_chains.py --symbols-file tools/options_universe_large_cap.txt \
    --symbols-file tools/options_universe_top100.txt --symbols-file tools/options_universe_nasdaq.txt \
    --symbols-file tools/options_universe_nasdaq_av_extra.txt --start 2020-01-01 --end 2026-12-01 \
    --db ~/Documents/ba2/test/dl_forecasting.db --calls-per-minute 70 --report <logs>/reports/av_options_report.json
    # dry run 2026-12-16: 12,990 calls owed (866 symbols x 1,738 sessions; the store held every name to ~2026-11-06), ~3.1 h at 70/min
# 2b. SPY and QQQ option chains (owner 2026-12-21, for index premium selling; no ThetaData plan needed)
python tools/download_av_option_chains.py --symbols-file tools/options_universe_index_etf.txt --start 2020-01-01 \
    --end 2026-12-01 --db ~/Documents/ba2/test/dl_forecasting.db --calls-per-minute 70 \
    --report <logs>/reports/av_options_index_etf_report.json                                            # 3,476 calls
# 3. FMP / FRED, one after the other
python tools/refresh_fred_cache.py --series DGS3MO
ba2-test prewarm --symbols @tools/options_universe_large_cap.txt --experts DeterministicScorer --end 2026-12-01 --estimates-source fmp --workers 2
ba2-test prewarm --symbols @tools/options_universe_top100.txt    --experts DeterministicScorer --end 2026-12-01 --estimates-source fmp --workers 2
ba2-test prewarm --symbols @tools/options_universe_nasdaq.txt    --experts DeterministicScorer --end 2026-12-01 --estimates-source fmp --workers 2
python tools/warm_dividend_calendars.py --universe-file tools/options_universe_large_cap.txt      # then top100, nasdaq
ba2-test prewarm --symbols @tools/screener_store_universe_dated.txt \
    --experts FMPRating,FMPEarningsDrift,FMPInsiderClusterBuy,DeterministicScorer,FactorRanker --end 2026-12-01 --estimates-source fmp --workers 2
ba2-test fetch-cache --provider fmp --timeframes 1d --start 2026-01-01 --end 2026-12-01 \
    --symbols @~/Documents/ba2/alpaca_store_asof20261201/symbols.txt --workers 2
```

**FMP at 2 workers, not the default 5.** The live trade apps (prod 8081, 8082, dev 8080) use the SAME FMP key. At 5 workers the
first DS prewarm drew FMP `Limit Reach` answers within a minute (2026-12-16 10:13 CET; retried, nothing lost), which a live
analysis at the US open would also get. The chain was restarted at `--workers 2` after that first step (**operator record
2026-12-16**); keep FMP bulk work at 2 workers whenever a live app trades on the key.

The goal2027 prewarm states `--estimates-source fmp` on purpose: with `alphavantage` the parallel prewarm would also fetch the
AV namespace unpaced, beside the backfill; the backfill of step 2 writes that namespace (and the split calendars) instead.

**After the downloads (in order; each with the cut's end):**

1. Alpaca: the rest of the 4.0.2 sequence (`split-table`, download pass 2, `split-table`, `ipo-dates,build`, `verify`), when no
   local job reads `<cache>/AlpacaHistoryOHLCVProvider`. Then 4.0.1 steps 3-5: regenerate the allow-stale list from the new
   `suspensions.json` (delisted events whose last bar is > 10 days before 2026-12-01; **no committed tool does this yet**, the
   rule is in 4.0.1 / 4.1 row 3), `build_screener_universe.py --out tools/screener_store_universe_dated.txt --check-cache
   <cache>/AlpacaHistoryOHLCVProvider/_meta/suspensions.json`, and `--install-terminals` with the same file.
2. Metric store + daily panel on the new cache, a NEW store directory (never rebuild one a job names):
   `ba2-test build-screener-metrics --store ~/Documents/ba2/common/cache/screener/metric_store_alpaca_20261201
   --ohlcv-history-source alpaca --start 2020-01-01 --end 2026-12-01 --market-cap-min 0 --cadence-days 7 --drop-days 5
   --max-lookback 30 --symbols-file tools/screener_store_universe_dated.txt --allow-stale-symbols @<new allow-stale file>
   --daily-panel` (FMP: share history, split calendars, market cap / float for the new names).
3. Market-condition manifests on the new cache, window `--start 2020-01-02 --end 2026-12-01`, per universe:
   `prepare_history.py --source alpaca --data-cut 2026-12-01 --steps market-conditions --universe-file <file> --start 2020-01-02
   --end 2026-12-01` for `tools/options_universe_top100.txt`, `options_universe_stage2.txt`, `options_universe_nasdaq.txt` and the
   goal2027 band union (the new panel's selectable set plus the Senate universe: **the phase-A list of 4,796 names exists only on
   remote227**, 5.6, so it must be regenerated from the new panel and committed); then iv-v1 per option universe on the AV store
   with `--end 2026-12-01` (the `warm_market_conditions.py plan --profile iv-v1 --option-source alphavantage ...` commands in
   `tools/grid_option_small_accounts.sh`, "IV GATES"), and the chain-quality accept lists re-judged over 2020-2026.
4. Completeness guards: `download_av_option_chains.py ... --start 2020-01-02 --end 2026-12-01 --require-complete` per option
   universe (exit 0); `refresh_fred_cache.py --check-rate-window 2020-01-01 2026-12-01`.
5. Senate (goal2027 Senate cells): the Senate universe for 2026 (`tools/build_senate_universe.py`; the committed file is
   2020-2025) and `ba2-test prewarm --symbols @<senate universe> --experts FMPSenateTraderWeight --start 2020-01-01 --end
   2026-12-01 --estimates-source alphavantage` (hours of skill-score computation). Owner decision pending: not started.
6. Pin the new digests / store / panel names in the phase-B and option-grid environments (`MC_OHLCV`, `MC_TA`, `IV_MANIFEST`,
   `STORE`, `SCREENER_STORE`, `SCREENER_PANEL`).
7. The grid host (remote227): only at the goal2027 boundary, after phase A's reruns COMPLETE there (owner rule: a train job
   finishes before new data replaces its data on its host): `ba2-test sync-cache` / `cache push` (5.4), `prepare-host` per
   digest and `build_shared_arrays.py --options-store alphavantage` (twice) per option universe on that host.

---

## 5. Running

### 5.1 A single backtest

```bash
# a new backtest from the CLI (args pass through to scripts/run_daily_backtest.py)
ba2-test backtest --expert FMPRating --universe AAPL,MSFT,NVDA --start 2024-01-01 --end 2024-12-31 \
    --interval 1d --run-schedule weekly --run-schedule-day monday --save
```

To reproduce a **stored** row (its full config, rulesets and genes), do not rebuild it by hand:

- UI: select the row in **Backtesting -> BT History** and rerun it in place, or call the API
  `POST /api/backtests/{id}/rerun`.
- CLI: `python tools/backtest_parity.py --bt <id>` re-runs the row twice (private and
  shared arrays), compares the two byte for byte, and compares both against the stored row. It
  writes two new `PARITY-*` rows; pass `--label` for a second pair.

An option backtest needs the §4.2 data. No standalone backtest duration is recorded
**(unverified)**; one run costs about one GA trial. A small-band equity trial is typically
~600 s, with a range of 200-6,400 s (`docs/plans/2026-08-20-mid-generation-checkpoint.md`). A
stage-1 option trial takes ~16-19 min (**estimate**: 110-130 min per generation of 200 at 28 slots
≈ 7 batches).

### 5.2 Equity GA grid: goal2020

Follow [RUNBOOK-goal2020-grid.md](RUNBOOK-goal2020-grid.md). In short:

```bash
git push origin dev                                   # workers sync by git pull
bash tools/grid_goal2020.sh --dry-run
nohup bash tools/grid_goal2020.sh > grid_goal2020.log 2>&1 &
bash tools/grid_status.sh
```

- 45 jobs in two sizing matrices (`risk_atr` 24, `notional` 21) × 3 cap bands. Fitness
  `consistent_annual_return`, window 2020-01-01..2025-12-31, FMPRating from 2022, per-band spread
  3/10/40 bps. Population 40, generations 8.
- Defaults: `WORKERS=remote227`, `PARALLEL=0` (remote-only).
- Duration: job 1 took 31.8 min/generation × 8 ≈ 4.2 h (**measured**). The runbook projects
  **5-7 days** for all 45 (**estimate**); local-only is ~2.5x slower.

### 5.3 Option stage 1

`tools/stage1_run.sh` wraps `tools/run_options_matrix.py --profile discovery`. **It is written for
remote227**: it `cd`s to `/home/debian/ba2-grid/repo`, uses `/opt/ba2worker/ba2-venvs/test/bin/python`
and reads the FMP key from that host's test DB. On another host, copy it and edit those lines, or
call the driver directly (below). Its header comments are the operational reference: parallelism,
prewarm, fitness and robustness choices, and market-condition pinning.

What the discovery profile runs:

- 16 structures: `O_LC O_LP O_VERT O_BULLCS O_BULLPS O_BEARCS O_BF O_IC O_JL O_RS O_CSP O_STRD O_STRG O_CC O_PP O_WHEEL`.
  `O_SSTG`/`O_SSTD` are refused by risk policy.
- One job per structure and expert. The discovery default is FMPRating and DeterministicScorer
  (32 jobs). The current run is **DeterministicScorer only (16 jobs)**. FMPRating produced no
  bearish signal on large caps.
- Population 200, generations 60, early stop 8, seed 42, $20k capital, 97 names.

| Setting | How it is set | Where |
|---|---|---|
| Fitness `option_car_target_soft30` (CAR > 35 %/yr and CAR > DD, trade ramp `min(structures/30, 1)`) | `STAGE1_FITNESS=option_car_target_soft30` (needs a non-default `STAGE1_SUFFIX`) | env |
| Job-name suffix | `STAGE1_SUFFIX=-st1fix` (the current run) | env |
| Robust fitness (concentration × Monte Carlo × spread) | on by default; `STAGE1_ROBUST=0` opts out and needs its own suffix | env |
| Fill-volume sizing | `--option-size-within-fill-volume` (always passed by the script) | flag |
| 1-contract floor | `option_min_one_contract=True` on every entry except `O_CONVEX*` for runs launched before TEST 2026.11.0187; OFF for every entry from TEST 0187 (2026-11-09), when the 5% sizing band went 1-10 -> 1-15 | code default, `ba2test_launcher.py` `_option_entry_action_for` |
| Entry cross 0.75-1.0 (step 0.05) | `_OPTION_ENTRY_CROSS_BAND` gene | code default, `ba2test_launcher.py:3682` |
| DS `macro_short_side="mirror"` on option jobs | spec `option_fixed_settings` (part of the job digest) | code, `ba2test_launcher.py:1363` |
| Market-condition gates | `MARKET_CONDITION_PROFILE=ohlcv-v1,ta-structure-v1`, `MARKET_CONDITION_MANIFEST=ohlcv-v1=<d>,ta-structure-v1=<d>` | env |
| Slots | `PARALLEL=28` (script default 24) | env |
| Store | `STAGE1_STORE=thetadata` (default) | env |
| Window | `STAGE1_START`/`STAGE1_END` (default 2020-01-01..2025-12-31) | env |
| Gate store | `SCREENER_STORE` (default `$BA2_HOME/common/cache/screener/metric_store`), always `--max-stock-price 0` | env |

The remote227 launch (the exact argv of the current run is in its launch log,
`/home/debian/ba2-grid/stage1_obtfix_20260925T043250Z.log`; the `--experts` passthrough is
**(unverified)** here):

```bash
cd /home/debian/ba2-grid/repo
export MARKET_CONDITION_PROFILE="ohlcv-v1,ta-structure-v1"
export MARKET_CONDITION_MANIFEST="ohlcv-v1=<digest>,ta-structure-v1=<digest>"
export STAGE1_FITNESS=option_car_target_soft30 STAGE1_SUFFIX=-st1fix PARALLEL=28
bash tools/stage1_run.sh --experts DeterministicScorer --dry-run        # prints every command
nohup bash tools/stage1_run.sh --experts DeterministicScorer --estimates-source fmp > /home/debian/ba2-grid/stage1.log 2>&1 &
```

**`--estimates-source fmp` is required for a real run** (since 2026-11-07, 4.7): the driver refuses without it, and a `--dry-run`
prints commands without the token. The script forwards its arguments to the driver (`"$@"`); `fmp` keeps the legacy job names, so a
launch with it resumes the older `-st1fix` jobs.

The equivalent direct call on any host (verified with `--dry-run` on 2026-09-26: 16 jobs):

```bash
python tools/run_options_matrix.py --profile discovery --experts DeterministicScorer \
  --launcher testplatform/ba2test_launcher.py --start 2020-01-01 --end 2025-12-31 \
  --options-store thetadata --population 200 --generations 60 --early-stop 8 --parallel 28 \
  --screener-gate-store <metric_store> --max-stock-price 0 --name-suffix=-st1fix \
  --option-size-within-fill-volume --fitness option_car_target_soft30 --estimates-source fmp \
  --market-condition-profile ohlcv-v1,ta-structure-v1 \
  --market-condition-manifest "ohlcv-v1=<d>,ta-structure-v1=<d>" [--dry-run]
```

Jobs are named `optm-DeterministicScorer-<structure>-spow0922-st1fix-d<12 hex>` (`-spow0922` is
the spread model). The digest (`discovery_name` in `run_options_matrix.py`) covers every
`optimize` argument except `--name/--parallel/--workers/--labels` (so the universe, window,
store, manifests, fitness and flags), the **absolute launcher path**, `BA2_HOME`, a few option
store env vars and `option_fixed_settings`. So **the same setup on another host or checkout path
yields different job names**; match runs by their config, not by name. The digest does **not**
cover code or cache content: after a code or data change at the same paths, give the run a new
`--name-suffix`.

**Linux host traps** (goal2020 runbook, "remote227 traps"): `loginctl enable-linger` and
`RemoveIPC=no` (semaphores), `LimitNOFILE=524288` (every mapped array holds an fd), cache
directory ownership, and `pgrep -f multiprocessing.spawn`, never `spawn_main`.

**Measured pace (remote227, 28 slots):** ~80-180 min per generation, rising as genomes trade more.
The stage-2 plan records 110-130 min for `-st1fix` O_LC; gen 1 took ~130 min. Job 1 (O_LC) was
past 30 h at generation 16.

**Estimate for the 16 jobs.** A job runs until generation 60 or until 8 generations pass without
improvement (at least 9 generations).

| Scenario | Assumed generations per job (average) | Minutes per generation | Per job | 16 jobs |
|---|---|---|---|---|
| Fast (many bearish jobs converge early, near zero fitness) | 12 | 90 | 18 h | ~12 days |
| Middle | 25 | 120 | 50 h | ~33 days |
| Slow | 40 | 150 | 100 h | ~67 days |
| Ceiling (every job runs all 60) | 60 | 180 | 180 h | ~120 days |

The realistic range is **~2-10 weeks** (**estimate**: the table's assumptions, not a
measurement). Re-derive it from the per-generation log lines after 3-4 jobs.

### 5.4 Distributed workers

```bash
ba2-test worker --port 8100 --password <secret> [--workers N]    # on each worker host (or $BA2_WORKER_PASSWORD)
ba2-test optimize ... --workers remote227,remote150              # on the master
```

Register workers under **Settings -> Workers** on the master. At pre-flight the master compares
the worker's **`TEST_APP_VERSION`** (not the git commit) and triggers `/update` (git pull,
reinstall, restart) on a mismatch. It then pushes missing cache files and prepares the pinned
market-condition snapshot. A worker that fails pre-flight is excluded and re-admitted if it
recovers. So:

- **Push before launching.** A worker can only reach a version that `git pull` gets.
- **Never bump `version.py` mid-run.** The master snapshots its version at job start, and a bump
  desyncs it from the workers.
- A shared-package change must bump `TEST_APP_VERSION`, or workers keep running old
  `ba2_common` while they report themselves as synced (CLAUDE.md, "Versioning").
- **A master and a worker sharing one cache must both be able to write what the other builds.** The derived-array build takes a
  lock file inside each key directory (`_derived/<key>/...lock`). Until 2026-11-11 a lock the user could not create (the directory
  belonged to another user and lacked group write) read as "somebody else is building": four re-runs spun silently for 1 h 45 on
  remote227. Since `adc18215` (ba2_common 00048) it raises `PermissionError` naming the directory ("Give the directory group write").
  The requirement behind it (**operator record 2026-11-11**): every tree a master builds on a shared worker cache (`_derived`,
  `market_conditions`, `screener/_derived`) must be writable by the worker user too, e.g. `chmod g+ws` on the directories (group
  `ba2worker`, the convention of the parent cache directory, goal2020 runbook, remote227 trap 3) and `chmod g+w` on the files.
  Check it before a launch, not after a stall.

### 5.5 Resume semantics

- **Job level:** a driver skips any job whose `strategy_optimizations` row with the same **name**
  is `completed`. The name is the resume key. A `failed` row is re-attempted on the next launch.
- **Generation level:** the GA checkpoints each generation. An interrupted job resumes at its last
  completed generation. A resumed row's `all_results` holds only post-resume trials.
- Resume **restarts from generation 0** when the gene space, population or generation count
  changed. It **fails** when the robustness setting differs from the checkpoint's.
- Changing the fitness, robustness, flags, window, manifests or code-level fixed settings needs a
  **new suffix**. The discovery digest enforces this for the digest-covered parts. Never mix
  objectives in one population.
- **Never merge into, edit or bump the checkout a grid runs from.** Merge at a job boundary.
  See the goal2020 runbook, operator checklist item 1.
- There is no pause. Stop and relaunch (`tools/grid_stop.sh`, then the same launch command).

### 5.6 Equity walk-forward grid: goal2027

Design: [plans/2026-10-25-goal2027-grid-design.md](plans/2026-10-25-goal2027-grid-design.md) (cells, genes, cost),
[plans/2026-11-02-goal2027-two-phase-walk-forward.md](plans/2026-11-02-goal2027-two-phase-walk-forward.md) (phases A and B) and
[plans/2026-11-10-goal2027-pullback-downmarket-design.md](plans/2026-11-10-goal2027-pullback-downmarket-design.md) (the per-year
trade floor, the down-trend overlay, the pullback entries). Its results start a new baseline: **never compare its fitness with
goal2020, matrix3 or atr27 rows** (design, top).

**What a cell is.** `tools/run_screener_capband_matrix.py --walk-forward` turns each (expert, band, strategy) into a chain:
`<cell>-wf1` trains 2020-01-01..2023-12-31 cold (30 generations) and tests 2024; `-wf2` trains to 2024-12-31 seeded from wf1's
final population (20 generations) and tests 2025; `-wf3` trains to 2025-12-31 seeded from wf2 and tests 2026; `-refit` trains to
2026-12-31 for PASSING cells only. A cell passes with `--pass-min-oos-return 0 --pass-min-oos-return-exclusive
--pass-max-dd-mult 1.5 --pass-min-folds 2 --pass-require-fold 2026` (the wrapper's values). A cell that can no longer pass stops
early as FAIL (`--wf-run-all-folds` turns that off). Each job resumes by name; a completed fold is skipped. Out-of-sample re-runs
run on the MASTER one at a time (about 14 GB each; a 20 GB free-RAM floor). One walk-forward of any optimize job (stock or option)
can also be run alone with `tools/run_walk_forward.py`; explicit folds use `--fold`:

```bash
python tools/run_walk_forward.py --prefix wf-x --fold 2020-01-01:2023-12-31:2024-01-01:2024-12-31 \
    --top-n 3 --pass-min-oos-return 0 --pass-max-dd-mult 1.5 --pass-min-folds 1 --dry-run -- --expert FMPRating --strategy S2 ...
# --fold TRAIN_START:TRAIN_END:TEST_START:TEST_END (repeatable; instead of --train-start/--test-years), --chain-seed, --only-fold K, --skip-train
```

**Two phases (`PHASE` is required, never defaulted).** A (Nov-Dec 2026, data to 2025-12-31): wf1 and wf2 whole, wf3 TRAINED
only (the cell is PENDING; `--wf-defer-last-test` is passed in BOTH phases because it is part of the cell names and makes the
tests read the current data). B (January 2027, data to 2026-12-31): wf3's 2026 test, the verdict, the refit, and full chains
for the cells A did not reach. Since TEST 0191 (2026-11-10) an out-of-sample re-run recomputes the screener static universe for
its own test window; before it every phase-A cell failed on a name that became selectable only in the test year (commit
`a577103f`), so no phase-A result from before TEST 0191 exists to compare.

**Data prerequisites** (each is a step elsewhere in this document; the wrapper's preflight checks the metric store span, the
5-minute cache coverage at the window start and end, and refuses without `MC_OHLCV` / `MC_TA`): the Alpaca OHLCV cache (4.0); the
metric store and daily panel on it (4.1 row 3; `STORE`); the two market-condition manifests covering the cap bands to the data end
(4.3); the Alpha Vantage estimate cache when `ESTIMATES_SOURCE=alphavantage` (4.7); the FRED cache;
`docs/strategy_research/atr_grid/excluded_symbols.txt` (passed as `--exclude-symbols`). Pushing to workers: 5.4.

**Launch.** `tools/grid_goal2027.sh start|run|dry-run|status|stop|setup`. `PHASE`, `ESTIMATES_SOURCE` (`fmp` or `alphavantage`),
`MC_OHLCV` and `MC_TA` are required and have no default. The restart of 2026-11-11 15:11 UTC (**operator record 2026-11-11**, on
dev `c96b00bd`, TEST 2026.11.0198, ba2_common 00048, master on remote227) used this environment (`g27_env.sh`; the manifest
digests belong to the goal2027 data of that host):

```bash
export PHASE=A
export ESTIMATES_SOURCE=alphavantage
export MC_OHLCV=e74b41b5b005754733d07d5efb7ecdbaf4c138d759ba1e9976ffe6ffe7ca2f69
export MC_TA=5f99589b0446f055bddbbe3f526bd1a4941823259d23f7812e40ac697f2ad667
export STORE=/opt/ba2worker/Documents/ba2/common/cache/screener/metric_store_alpaca_20261022
export BA2_HOME=/home/debian/ba2-grid/home-goal2027     # the master's OWN home; its common/ links to the workers' cache
export STEPS="fr-large ds-large pb-large fr-mid ds-mid pb-mid ed-mid icb-mid ed-small icb-small fr-small ds-small pb-small sqm-xl rank-large rank-mid rank-small s9-fr-large s9-ds-large s9-fr-mid s9-ds-mid s9-fr-small s9-ds-small s8-fr-large s8-ds-large s8-fr-mid s8-ds-mid s8-fr-small s8-ds-small"
. ./g27_env.sh && WORKERS=remote227 PARALLEL=0 BA2_MAX_REMOTE_SLOTS=28 bash tools/grid_goal2027.sh dry-run    # then `start`
```

That `STEPS` list is the operator's: it leaves out `senate` (its universe and snapshots were not final, per the comment in the
env file) and puts each `pb-*` step after the matching `ds-*` step. The script's own default `ALL_STEPS` is `fr-large ds-large
fr-mid ds-mid ed-mid icb-mid ed-small icb-small fr-small ds-small sqm-xl rank-large rank-mid rank-small senate pb-large pb-mid
pb-small`, then the late steps `s9-{fr,ds}-{large,mid,small}`, then `s8-...`. **The step list in the script's header comment is older
than the code** (it stops at `pb-small`); trust `ALL_STEPS`. The operator's list is **47 cells**: FMPRating and DeterministicScorer
x {S1, S2, S6} x 3 bands (18), FMPEarningsDrift x {S1, S2, S3, S5} and FMPInsiderClusterBuy x {S1} on mid and small (10), SQM on
`xl` (1), FactorRanker x 3, PullbackReversion S2 x 3, and the late S9 and S8 cells of FMPRating and DeterministicScorer x 3 bands
(12). Every other cell runs first, then S9, then S8 last, so S8 and S9 can still be vetoed.

The master runs from a DEDICATED checkout and venv, never the owner PC's main clone (`FORBIDDEN_CHECKOUTS`) nor the fleet worker's
tree: `setup` creates the venv on Windows; on Linux the fleet venv plus `PYTHONPATH` isolation is used, and `check_venv` asserts
every module imports from THIS checkout. `start` on Linux runs a systemd transient unit (`ba2-goal2027`, `MemoryMax` 80G; the FMP
key is read from the master's own DB and never put on a command line). **Trap:** that unit receives only the variables in
`unit_env_args` (`PHASE`, `ESTIMATES_SOURCE`, `MC_*`, `WORKERS`, `PARALLEL`, `STEPS`, the budget and verdict variables,
`G27_MARKET_EXIT`, `G27_REGIME_SPLIT` since `ef83f094`, `G27_BAND_LATTICE_MIN` since 2026-12-09, ...). A NEW wrapper setting must be
added to that list (and to `WRAPPER_VARS` in `testplatform/backend/tests/grid_wrapper_harness.py`), or `start` silently drops it.

**Budget** (design 2026-11-10): `POPULATION=300`, `WF_FIRST_GENERATIONS=30`, `WF_NEXT_GENERATIONS=20`, `WF_TOP_N=3`, `EARLY_STOP=5`
with `EARLY_STOP_MIN_REL=0.01`, fitness `consistent_annual_return`, `--robust-fitness`, per-band spread 3 / 9 / 17 bps
(large / mid / small; `xl` 3, Senate 9) with a stress widening of +4 / +13 / +28 bps. The restart runs 47 cells at population 300;
the design's estimate (about 10 weeks for 36 cells at population 200, "could be off by 2x") was not redone, and no duration of the
restarted grid is recorded in the repository.

**The flags that define the down-market design.** All are matrix-driver flags forwarded to every job; each adds a name token, so a
flag never resumes a job built without it.

| Flag | What it does | Name token |
|---|---|---|
| `--benchmark-regime-gates` | SPY regime ENTRY gates (`spy-trend`, `spy-vol` mode genes with an off value) on every S1-S7 job | `spyreg` |
| `--rm-toggle-policy atr-regime-searched` | ATR searched, plus the SPY-stress overlay (`rgov`: on/off and size/stop/TP scales) and, since TEST 0192, a second trigger, SPY below its 200-day, with its own scales 0.5-2.0 step 0.25 (default OFF live) | `atr27`, `rgov` |
| `--pullback-gates` | per-symbol pullback leaves on every S1-S7 entry tree: ONE `pb-rsi` leaf with a searched period 2-5 (TEST 0193), `pb-below-high`, `pb-vs-sma200`; each can be searched to off | `pullback` |
| `--pullback-strategies S2` | runs PullbackReversion (long only) on the cap bands; entries scanned every weekday, screener cadence 1 day (TEST 0194) | expert name |
| `--market-exit exit,stop,tp[,rsi][,spy]` | market-condition exit rules behind rule toggles; `rsi` closes a long when the pullback RSI has recovered above 50..90; `spy` adjusts the stop while SPY is below its 200-day (needs `--benchmark-regime-gates`) | `-mx-<kinds>` when not the default |
| `--market-exit-per-strategy` | widens `--market-exit` per strategy: S1 and S2 add `rsi`, S6 adds `rsi,spy` (`MARKET_EXIT_EXTRA_BY_STRATEGY`); needs `--market-exit` and `--benchmark-regime-gates` | `-mx-...` |
| `--regime-split-entry {context,entry,all}` | ONE ruleset with a SPY-above-200 entry rule and a SPY-below-200 copy (own `-dn` genes), mutually exclusive. `context` splits the market, spy-vol and pullback leaves; `entry` also the expert's signal thresholds; `all` also the entry toggle and action parameters (exits stay shared). Needs `--benchmark-regime-gates`. Wrapper: `G27_REGIME_SPLIT`. Unset = today's commands and names. | `regsplit-<scope>` |
| `--late-strategy {S9,S8}` | runs ONLY that strategy for the experts the plan's `late_strategies` section lists (DeterministicScorer, FMPRating) | the strategy key |

**S8 and S9** are S6's rules with the split and the exits implied by the KEY (`_IMPLIED_RULE_SHAPE` in the launcher): S8 = split scope
`all` + `rsi,spy` exits; S9 = scope `entry` + `rsi,spy` exits. They need `--benchmark-regime-gates` and refuse a contradicting
`--regime-split-entry`, so the late wrapper steps carry no `regsplit` / `mx` token and refuse `G27_REGIME_SPLIT`. Test:
`testplatform/backend/tests/test_equity_strategy_s8.py`.

**Per-calendar-year trade floor (TEST 0192).** `consistent_annual_return` gains `year_gate = clamp(min over calendar-year buckets of
structures opened / (12 x the fraction of a year the bucket covers), 0, 1)`, a soft factor on a positive base; results carry
`fitness_year_gate` and `trades_by_year`. Reason: FMPRating S2/S6 genomes that scored well on 2022-2023 opened ZERO trades in the
2024 test year. Related: the stress pass now keeps the unstressed run's year buckets (TEST 0196, `68a3bb2d`; before it a zero-length
bucket divided by zero and a year could vanish silently).

**Why the classic lanes run ONE ruleset and only S8/S9 split** (**operator record 2026-11-11**: DeterministicScorer S1 large, train
2020-01-02..2023-12-31, population 150, 8 generations; no committed script or plan records the measurement):

| Arm | Fitness | Return | Max drawdown | 2024 out-of-sample, top-3 genomes |
|---|---|---|---|---|
| `all` | 4.23 | +52% | -12.7% | -5.5 / +15.6 / -9.8% (failed) |
| single ruleset | 3.45 | +43% | -13.6% | +20.7 / +22.3 / +21.4% |
| `context` | 2.74 | +29% | -8.6% | +2.3 / +17.7 / +6.7% |
| `entry` | 1.93 | +35% | -16.0% | +30.3 / +1.6 / +24.7% |

Limits: one expert, three genomes per arm, and 2024 was an up year. The highest in-sample fitness (`all`) did not survive out of
sample, hence the single ruleset for the classic lanes and the split kept only in the late, vetoable S8/S9 cells.

**`strategy_plan.json` and regeneration.** `docs/strategy_research/atr_grid/strategy_plan.json` lists each expert's strategies; its
`late_strategies` block (`S8` and `S9` -> DeterministicScorer, FMPRating) was **added by hand** in `d0d73af7`.
`tools/strategy_research/atr_grid/select_strategies.py` writes only `experts` and `evidence`, so **regenerating the plan drops
`late_strategies`**, and `--late-strategy` then refuses ("has no 'late_strategies' section"). Re-add the block after any
regeneration and commit it.

**Phase-A retries and fixes, 2026-12-06..09 (operator record).** The main run ended 2026-12-07 12:29 UTC; small-band and some
pullback cells had failed and were retried by watcher scripts on remote227 (`home-goal2027/g27_retry_small{2,3}.sh`, logs next to
them). What failed, and what fixed it:

| Failure | Cause | Fix (where) |
|---|---|---|
| every small cell refused on TRIB, although it is on `excluded_symbols.txt` | the launcher applied `--exclude-symbols` AFTER the screener's hermetic cache check | TRIB_5min built and installed (2026-12-06); the cache check now skips the job's own exclusions (dev `0d505e1b`) |
| ed-small, icb-small: `ScreenerGenomeOutOfRange: screener_market_cap_min=0.0` at generation 1 | the small band's market-cap gene (5e7..2e9 step 1e8) decoded on the legacy ZERO lattice: a mutation clamped to 5e7 and `round(0.5)*1e8` gave 0.0 | driver flag `--band-lattice-min` (small band only: `--lattice-anchor min`, new job names), wrapper env `G27_BAND_LATTICE_MIN=1` (dev `eb79aef0`). Mid, large, xl, senate keep their argv and names |
| fr-small, s8/s9-fr-small: OGG uncached; ds-small, s8/s9-ds-small: FMP fundamentals "not pre-warmed" (NSLR, SHOE, VIVO) | 2026 ticker renames (ODV->OGG, SSSS->NSLR, SCVL->SHOE, VVPR->VIVO): the Alpaca rebuild keys the whole history under the NEW ticker, while the fundamentals and the 5-minute successor download covered only the old one | OGG_5min built per symbol; FMP prewarm of 20 renamed tickers; both copied to the 227 cache without overwriting (2026-12-09). The general fix is the single-ticker merge ([plans/2026-12-09-single-ticker-renames.md](plans/2026-12-09-single-ticker-renames.md)) |
| pb-small training, pb-mid out-of-sample re-run: "Stale OHLCV history for SIM" | SIM (thin ADR) prints no daily bar for days at a time but has a bar on the decision day | PullbackReversion skips such a symbol for the decision (`stale_history`), live and backtest alike; still aborts when SPY is stale too or the history is corrupt (dev `007c29aa`, ba2_experts minimum raised) |

The retry (`g27_retry_small3.sh`) waits for icb-mid, checks out dev `85996e4e` (the commit the worker pulls: a worker updates with
`git pull --ff-only`, so the master must run the dev head or it excludes its worker) and reruns pb-mid and every small cell, ed/icb-small
last. That commit carries the audit fixes, so `goal2027_env.sh` also sets `PASS_MIN_OOS_TRADES_PER_YEAR=12` (the wrapper refuses
`WF_VERDICT=set-score` without it) and `G27_BAND_LATTICE_MIN=1`. Names checked on the host with `dry-run` at that commit: pb-mid and
the completed large/mid cells keep theirs, small cells get new ones. Caveat: pb-mid's training ran on the older PullbackReversion
(bar price), its out-of-sample re-runs on the newer one (decision-time price). The ICB S5/S6 and TRIB edits made on 227 are on dev
since `85996e4e`. Alpha Vantage estimate files for 10 renamed tickers were still missing on 2026-12-09 (the key answered with the
25-a-day free limit); the earnings-drift and insider-cluster cells read those (`--estimates-source alphavantage`), everything else is FMP.

**Monitoring.** `bash tools/grid_goal2027.sh status [-v]` (alive?, current step, the grid summary); reports under
`reports/goal2027_wf/` (`summary.md`, per cell `report.md`); `tools/report_grid_results.py` for the economics. `stop` stops the
wrapper, the driver and the optimize processes in that order (a killed driver would let its wrapper start the next step), then the
unit; a job stopped mid-way resumes from its last completed generation with the same name and gene space. A wf3 interrupted in
phase A must COMPLETE before January's data replaces phase A's, or be deleted and retrained. `tools/merge_remote_test_db.py` merges
a remote master's test DB into the local one (ids remapped, incremental).

### 5.7 Option stage 2: the style jobs (O_STYLE x DeterministicScorer, 750 names)

Plans: [plans/2026-09-25-option-stage2-plan.md](plans/2026-09-25-option-stage2-plan.md) (styles, run order),
[plans/2026-11-04-stage2-jobA-seeding-and-gate-counter.md](plans/2026-11-04-stage2-jobA-seeding-and-gate-counter.md) (seed bundles,
the per-gate counter) and [plans/2026-11-06-structure-share-condition-design.md](plans/2026-11-06-structure-share-condition-design.md) (+ `-plan.md`).
The data is 4.4 (750 names, ThetaData, Alpaca history); the market-condition digests are the stage-2 row of 4.3. A style job is
`ba2-test optimize --strategy O_STYLE --style-config tools/option_styles.stage2.json --style <name> --seed-population <bundle> ...`:
ONE job evolves a book of several option structures ("members") under one risk block, with member order as precedence (first
passing entry rule wins, one structure per underlying).

**Styles** (`tools/option_styles.stage2.json`, schema 1; the file's own `status` says approved or draft):

| Style | Status | Members in precedence order | Share cap |
|---|---|---|---|
| `mid` | approved | O_STRG/O_STRD (joint), O_BULLCS, O_BF, O_LC (job A) | none |
| `mid_share` | draft (owner 2026-11-11) | `mid` verbatim | style-level 10..60 step 10 on every member, the LAST leaf of each entry rule |
| `premium` | approved | O_WHEEL, O_CSP, O_BULLPS, O_JL, O_RS, O_CC, O_PP, O_IC (job P) | none |
| `premium_stop` | draft (owner 2026-11-11) | `premium`, plus the three guarantees below | style 10..60; wheel 30..60; O_CC / O_PP own band 10..60 (246 genes) |
| `long` | approved | O_CBS, O_LEAP, O_PMCC, O_CONVEX (job C) | style 20..60 step 10 |
| `long10k` | draft (owner 2026-11-08) | O_LC, O_BULLCS, O_CONVEX, O_LEAP, for a $10k account (job L10) | style 20..80 step 10 |
| `burst10k` | draft (owner idea 2026-11-12) | O_LC, O_BULLCS, short-dated momentum burst for a $10k account, exits always on (job Burst) | style 20..60 step 10 (68 genes without the job's gate flags) |
| `wheel50k_ndx` | draft (owner 2026-11-12) | O_WHEEL, O_CSP: `premium_stop` reduced to the wheel family, $50k, 30 largest NASDAQ names (job Ndx) | wheel 30..60, CSP 10..60 step 10 (84 genes without the job's gate flags) |
| `cheap10k` | draft (owner 2026-11-13) | O_WHEEL, O_CSP (wheel50k_ndx's), O_BULLPS (premium_stop's), O_LC (long10k's): the wheel at $10k on large caps priced $10..$50 (job Cheap) | wheel 30..60, CSP / BULLPS 10..60, LC 20..80 step 10 (136 genes without the job's gate flags) |

The member fields added on 2026-11-11 (commits `d8f51138`, `237bdc9c`, `66c769f0` after the 2026-11-12 rebase; validated loudly at load, absent from every
earlier style, whose rules and gene space are pinned by a fingerprint golden): `mandatory_exits` (named exit rules ALWAYS ON, no
on/off gene, threshold still searched), `mandatory_entry` (entry rule always on, its gates still searched) and a per-member
`structure_share` band overriding the style-level one. **`premium_stop`** = `premium` plus: (1) the premium-based loss exit `opt_sl`
(close when `profit_loss_percent` < X, X searched -200..-50 step 25, i.e. 0.5x to 2x the credit) mandatory for O_WHEEL, O_CSP, O_RS
and O_JL, the members that post full or near-full collateral on a short put; (2) the wheel entry mandatory; (3) a share gene on every
member. **`structure_share`** passes while `member committed capital / sleeve equity` is below X (open option structures plus the
stock lots the member opened at cost, wheel-assigned lots excluded); for option members it is checked before an entry, so a member
can overshoot by one entry. For the stock-entry members O_CC and O_PP an equity entry is a quantity-0 candidate until the risk manager
sizes the batch, so the rule-time leaf cannot see same-cycle candidates: the cap is ALSO enforced inside
`TradeRiskManagement._calculate_order_quantities`, the one sizing loop live and backtest share (room = cap x sleeve equity - the
member's committed capital - what the pass already granted it; the entry is clamped to the room in whole lots or refused, logged
and recorded as binding `member_share`). It is opt-in: only a candidate carrying `member_share_cap` is touched (ba2_common
2026.11.00051, APP 2026.11.1287 after the rebase). Why: in an earlier $50k run the covered-call member bought stock 139 times (the style's own note).

**`burst10k`** (2026-11-12, pure configuration, no engine change): a $10k momentum-burst book, short-dated, high reward-to-risk,
quick exits. Members O_LC then O_BULLCS (existing structures). DTE: `action_overrides` author the window 7..21 and search its centre
14..18 step 2; the decode keeps a half-width of at least 7, so the window is 7..21, 9..23 or 11..25 and never starts below 7 (daily
bars cannot represent shorter tenors). Sizing: `option_sizing` 3..5 step 1 (% of equity per structure). Exits, ALWAYS ON on both
members (`mandatory_exits`): `opt_tp` (`profit_loss_percent` > X, X 60..200 step 20 % of the premium), `opt_sl_ml`
(`loss_pct_of_max_loss` > X, X 30..70 step 5: for a debit structure the measured max loss is the debit paid, so this IS the
premium-based loss exit; `opt_sl` exists only on credit members) and `opt_time` (`days_opened` > X, X 3..7 step 1, calendar days);
the levels are set with `exit_overrides`. `opt_dte` keeps its on/off gene with its band moved to 0..6 step 3, so it can never close
a fresh 7+ DTE entry at once. Entry: each member's own gates (signal, confidence, iv_rank, ...) plus the market-condition leaves of
the job's two profiles, all searched: `close_vs_prior_high_20_atr` (breakout), `underlying_realized_vol_ratio_5_20`,
`underlying_trend_slope_50_atr14`, `structure_state` and the rest. Concurrency: `max_concurrent_structures` fixed 10, a
`structure_share` gene per member 20..60 step 10, `max_deployment_pct` 20..60, per-instrument cap 5..15. Two limits of the existing
members, recorded in the style note and NOT worked around: O_BULLCS selects both legs from ONE strike target (percent OTM 0..6 or one
delta), so its short leg is the adjacent listed strike, not 5-10% above the long leg (a wide spread needs a per-leg percent or
long-leg delta gene on the vertical, which does not exist); and a style can move only the DTE and sizing bands, so the strike bands
are the authored ones (O_LC 0..8% OTM or delta 0.05..0.50). A **post-earnings** variant (enter after the print) is a possible second
burst style, pending a check of earnings-date coverage on the option universe; it is not built.

**`wheel50k_ndx`** (2026-11-12, owner-approved; job 6 of 5.8): a $50k cash-secured-put / wheel book on the 30 largest NASDAQ-listed
names. `premium_stop` reduced to the wheel family: O_WHEEL first, then O_CSP; covered calls only as the wheel's own continuation
after an assignment (its `cc_*` exit overlay), so O_CC / O_PP (which buy stock) and O_BULLPS, O_JL, O_RS, O_IC are left out (no
style-format or seed-builder assumption needed them). Both members are premium_stop's verbatim: `opt_sl` mandatory on both (X searched
-200..-50 step 25, 0.5x to 2x the credit), the wheel entry mandatory, the wheel's own share band 30..60 step 10; O_CSP takes the
style-level band 10..60 step 10 (the mid_share convention); DTE window centre 12..30 step 2 (5..37 DTE) and `option_sizing` 5..100 step
5; premium_stop's risk block. No price cap: the members' $100 `screener_gate_base` is read only by gate-only
(`--screener-gate-store`) jobs, never by a `--screener` job, and the screen states no `price_max`; a put the account cannot secure is
refused by sizing. **Universe and screen** (launch arguments, not style fields): `UFILE=tools/options_universe_nasdaq.txt` (201
names; `--universe` and `--screener-universe-file`) and `SCREEN="--screen-preset ndx30"`, a FIXED screen added to the launcher's
`_SCREEN_PRESETS` beside `xl` (the xl floors: cap >= $10B, price >= $10, volume >= 500k, float >= 10M; `max_stocks` 30,
`sort_metric` market_cap; no screener genes): at each weekly scan the restricted list is ranked by market cap, point in time through
the metric store, and cut to 30 (the restriction applies BEFORE the cut). Caveats: (a) the list is NASDAQ-listed large caps, a PROXY
for the Nasdaq-100, because FMP's index-constituent endpoints are not in our plan (HTTP 402): 200 names of FMP's company-screener
(exchange NASDAQ, cap > $10B, no ETFs or funds, retrieved 2026-11-12) plus GOOGL; (b) the exchange is as of 2026-11-12, so names that
moved to NASDAQ in 2023-2025 (WMT, PLTR, LIN, SHOP) can be selected before they really listed there; (c) ten names had NO option data
on 2026-11-12: ADBE, CHTR, INTU, ISRG, ADP, REGN, VRTX, SNPS, CDNS, ATVI. Since the owner decision of 2026-11-12 every small-account
job reads the **Alpha Vantage** store (5.8), and these ten are outside the AV owner download, so they are downloaded separately into
the same store (4.6, `tools/options_universe_nasdaq_av_extra.txt`). **The job must not be launched before the AV store holds all 201
names over 2020-01-02..2025-12-31**: the check is `download_av_option_chains.py --symbols-file tools/options_universe_nasdaq.txt
--start 2020-01-02 --end 2025-12-31 --require-complete --db ...` (exit 0 = complete), which the chain runs and SKIPS job 6 on
anything else. ATVI was delisted in 2023: the `--print-universe` dry
run of the job shows whether the screener panel can select every listed name (a name it cannot select refuses the launch).

**`cheap10k`** (2026-11-13, owner; job 7 of 5.8): the wheel at $10k. One contract of a $170 stock needs $17,000 of
collateral, so a $10k account cannot sell a cash-secured put on a normally priced name; restricting the screen to large caps
priced at most $50 makes one contract reserve at most about $5,000. Members, in precedence order: O_WHEEL and O_CSP verbatim
from `wheel50k_ndx` (the mandatory `opt_sl`, the mandatory wheel entry, the wheel's 30..60 share, 5..37 DTE, `option_sizing`
5..100), O_BULLPS verbatim from `premium_stop` (its authored sizing band 5..30) and O_LC with `long10k`'s DTE override and
`long10k`'s 20..80 share as its own member band, so the search can choose a spread or a long call where a put does not fit.
Risk block: `wheel50k_ndx`'s with TWO bands narrowed, `max_virtual_equity_per_instrument_percent` 50..100 (was 10..100) and
`max_deployment_pct` 50..100 (was 30..100); every other rail is unchanged. **Sizing arithmetic** on the $10k account (the
sizing budget is `equity x min(option_sizing, per-instrument cap)`; a cash-secured put reserves `strike x 100`): one put on a
$50 name reserves at most $5,000 = 50% of $10k, so every per-instrument value of the band admits it when `option_sizing` is
at least 50 (a smaller sizing gene restricts the member to cheaper names, which the search may prefer); the deployment rail
admits one $5,000 put at its floor of 50% and two at 100%; the notional rail needs only 1x for two (2 x $5,000 = $10,000)
and the naked sub-cap is fixed at 100% (two $5,000 puts = 100%); the assignment-cash rail compares $10,000 owed with $10,000
of cash plus the credits. The wheel's 30..60 share is tested before an entry, so the first $5,000 wheel put always opens (the
wheel then holds 50%, and a second one opens only under a share of 60). The O_CSP strike is 5..20% OTM (or a delta), so a put
on a name at exactly $50 is struck at about $40..47.50 ($4,000..4,750). `min_one_contract` stays off. A test runs the
production sizer and `option_book.admit` on these numbers (`test_option_style_cheap10k.py`).
**The screen** is a launch argument, not a style field: `SCREEN="--screen-preset cheap50"` on the default `UFILE`
(`tools/options_universe_stage2.txt`, the list jobs 1-5 use), a FIXED screen in the launcher's `_SCREEN_PRESETS` (the xl
floors: cap >= $10B, price >= $10, volume >= 500k, float >= 10M; plus `price_max` 50; `max_stocks` 50, `sort_metric`
market_cap; no screener genes). **The $50 ceiling is evaluated through time**: at every weekly scan the backtest gate
(`live_sim.select_from_columns`, the function that reproduces the live screener) tests `now x fac <= 50`, where `now` is the
price knowable at the decision (daily clock: the close of the decision bar) on the split-ADJUSTED Alpaca history and `fac` is
the daily panel's as-traded factor (the product of the split ratios dated after that morning). A name enters and leaves as its
price crosses $50; the launch's static superset keeps only names that were at or under $50 at some point in the window (the
loosest variant keeps `price_max` 50). **Price-basis caveats, not verified on data:** (1) the panel's `fac` comes from the
FMP split calendar (`screener_fundamentals/splits`, else `fmp_history/mc_stock_split__*`), while the Alpaca history is
adjusted by our own split table, which also applies spin-offs and stock dividends (`option_split_basis` module docstring);
the option path converts its spot to the as-traded basis with that split table. For a spin-off parent (or a name whose FMP
calendar misses an event) the screen's price before the event is therefore the adjusted one, LOWER than it traded, and the
name can pass $50 while its puts were struck above $50 (the sizer then refuses what it cannot secure; nothing fills at a wrong
price, but the screen's list is not exactly "traded at or under $50"). (2) A symbol with no split calendar has `fac` NaN and
is never selected. (3) The screen is weekly, so a name selected at $49 can be entered later in the week above $50; one put
then reserves slightly more than $5,000 and the rails above decide. The fitness is the premium family's default
`option_car_target_soft30` (as jobs 2 and 6); the $10k flags are `long10k`'s without its long-book fitness.

**Seed bundles.** Generation 0 is seeded from stage-1 / stage-1.5 winners so the search starts from known behaviour. A POLICY
(`tools/stage2_seed_policy.job<X>.json`: which optimization id or backtest id and which behaviour-distinct rank feeds which member,
`fill` values, the shared genes) is resolved into a BUNDLE by a READ-ONLY extraction from the test DB (`mode=ro`; refuses a source
job still running unless `--allow-running`); exit 2 on a refusal. The bundle names below are the ones the grid host used:

```bash
DB=~/Documents/ba2/test/dl_forecasting.db
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobA.json      --out bundle_jobA.json      --db $DB   # style mid
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobP.json      --out bundle_jobP.json      --db $DB   # style premium
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobC.json      --out bundle_jobC.json      --db $DB   # style long
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobL10.json    --out bundle_jobL10.json    --db $DB   # style long10k
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobPstop.json  --out bundle_jobPstop.json  --db $DB   # style premium_stop
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobAshare.json --out bundle_jobAshare.json --db $DB   # style mid_share
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobBurst.json  --out bundle_jobBurst.json  --db $DB   # style burst10k
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobNdx.json    --out bundle_jobNdx.json    --db $DB   # style wheel50k_ndx
python tools/build_style_seed_bundle.py --policy tools/stage2_seed_policy.jobCheap.json  --out bundle_jobCheap.json  --db $DB   # style cheap10k
```

`jobPstop` and `jobAshare` (2026-11-11) re-use jobP's and jobA's individuals unchanged, with the style swapped; the new style's
mandatory exits are folded in by the policy's `mandatory` entry (a retired stage-1 toggle that was ON keeps its threshold, one that
was OFF becomes the off value), and seeded members start at the loosest share (fill 60, since the stage-1 sources had no cap; in `jobPstop` a seed that does not
contribute the wheel sets the wheel's share to 30, the tightest, because the wheel is always on). Both files are DRAFTS awaiting
the owner. `jobBurst` (2026-11-12, draft) seeds `burst10k` from the DS stage-1 winners job L10 used (O_LC opt 117, O_BULLCS opt 119;
ranks 1-4 alone and together) plus six copies whose `set` turns the breakout (`close_vs_prior_high_20_atr` above 0) and
vol-expansion (`underlying_realized_vol_ratio_5_20` above 1.0) gates on; each contribution folds the three stage-1 exit toggles
(`opt_tp`, `opt_sl_ml`, `opt_time`) with the loosest burst level as the off value (200, 70, 7), and the stage-1 tenor, sizing and
time-stop genes clamp into the burst bands. Its `set` keys exist only with the job's market-condition profiles on. `jobNdx` (2026-11-12, draft) is jobPstop's WHEEL and CSP individuals (O_WHEEL opt 121, O_CSP opt 127, ranks 1-4 alone and together, the same `opt_sl` fold with off value -100, the SPY pullback gate set ON for the rank 1-2 CSP and combined seeds, a CSP-only seed setting the always-on wheel's share to 30) with jobPstop's fill; the stage-2 premium winners are NOT sources (a style genome carries member-namespaced, other members' and screener genes, which the seed translator refuses and the bundle tool cannot rename). `jobCheap` (2026-11-13, draft) re-uses the sources the existing policies already use for the same members (O_WHEEL opt 121, O_CSP opt 127, O_BULLPS opt 134, O_LC opt 117): 19 individuals, WHEEL ranks 1-4 alone, CSP and BULLPS ranks 1-4 alone (pullback gate ON for ranks 1-2), LC ranks 1-3 alone and ranks 1-4 of all four together; jobNdx's `opt_sl` fold on WHEEL and CSP and jobNdx's fill; out-of-range genes clamp, so a stage-1 per-instrument cap below 50 becomes 50. **The policies name stage-1 / 1.5 optimization ids that exist only in the test DB** that ran
them: a bundle is not reproducible from the repository alone (carry those rows with `ba2_cache_export.py --scope bt-ga`, 4.5).
`optimize --seed-population BUNDLE` translates every seed into the style's genes, completes it (authored defaults, policy fills,
clamps) and checks it with the GA's own strict encoder before any row is written (it refuses a bundle built for another style);
`--seed-check-only` runs that and exits 0 without writing a Strategy or an optimization row.

**The launch is `tools/option_style_job.sh`** (committed 2026-11-11; it is the host script of the 2026-11-05..08 jobs, with the host
paths turned into environment variables whose defaults are the remote227 values, so the behaviour is unchanged):

```bash
bash tools/option_style_job.sh <style> <name-suffix> <bundle> [extra optimize args ...]
bash tools/option_style_job.sh premium_stop s3P20 bundle_jobPstop.json --estimates-source fmp --seed-check-only   # check first, writes nothing
OPTION_HISTORY_SOURCE=alphavantage UFILE=tools/options_universe_nasdaq.txt SCREEN="--screen-preset ndx30" \
    bash tools/option_style_job.sh wheel50k_ndx s3N50 bundle_jobNdx.json \
    --estimates-source fmp --initial-capital 50000 --equity-cap 50000 --seed-check-only                         # job 6
OPTION_HISTORY_SOURCE=alphavantage SCREEN="--screen-preset cheap50" \
    bash tools/option_style_job.sh cheap10k s3W10 bundle_jobCheap.json \
    --estimates-source fmp --initial-capital 10000 --equity-cap 10000 --seed-check-only                         # job 7
```

It pins: `--strategy O_STYLE`, `DeterministicScorer`, 750 names (`tools/options_universe_stage2.txt`), 2020-01-02..2025-12-31, daily
clock, `--initial-capital 20000` and `--equity-cap 20000`, population 200 x 30 generations (`--early-stop 5 --early-stop-min-rel
0.01`, seed 42, elitism 10%, mutation 0.3), `--options-store thetadata --option-spread-model pow-2026-09-22`,
`--ohlcv-history-source alpaca`, `--option-size-within-fill-volume`, `--benchmark-regime-gates`, both market-condition profiles on the
digests of 4.3, `--profit-cap-pct 2000 --profit-share-cap-pct 25`, fitness `option_car_target_soft30`, trials on one remote worker
(`--parallel 0 --worker remote227`). The **screener restriction** (backtest only): `--screener --screener-cap-band large
--screener-universe-file tools/options_universe_stage2.txt` on the metric store `metric_store_alpaca_20261022` and daily panel
`03d21a4a2f176c69`, cadence 7 days: the large band is cut to the option names BEFORE the `max_stocks` cut (a listed symbol the panel
cannot select refuses the launch; the list and its sha256 are recorded on the run). Three environment variables (2026-11-12, defaults unchanged): `UFILE` (the list, read with `#` comments skipped), `SCREEN`
(default `--screener-cap-band large`; job 6 passes `--screen-preset ndx30`, job 7 `--screen-preset cheap50`) and `OPTION_HISTORY_SOURCE` (default `thetadata`:
`BACKTEST_OPTIONS_STORE=thetadata --options-store thetadata` and the plain name, byte-identical to the stage-2 jobs, pinned by a
stub-interpreter test against the script before the change; `alphavantage`: `BACKTEST_OPTIONS_STORE=alphavantage --options-store
alphavantage --option-history-source alphavantage` and the name suffix `-optalphavantage`, the 4.6 mechanism; anything else exits
2). `--option-spread-model pow-2026-09-22` stays for both stores (4.6: it charges the decision bar's real quote when valid). Extra arguments go last and override. The FMP key
is read from the master's test DB at start, never written anywhere; the job refuses to start unless
`refresh_fred_cache.py --check-rate-window 2020-01-02 2025-12-31` passes. **`optimize` refuses a run that does not state
`--estimates-source`**: since 2026-11-07 every job needs it in the extra arguments (`fmp` so far).

**Fitness keys per job:** A, P, P50k, the two new $20k styles, `wheel50k_ndx` and `cheap10k`: `option_car_target_soft30` (the script default); C and the $20k
redo: `option_long`; L10, the $10k redo and `burst10k`: `option_long_dd40_50` (drawdown free to 40%, 0 at 50%). The three families are mutually
incomparable (6.3).

**The 227 master pattern.** One master per data home on the grid host (own test DB: never two masters on one DB), run from a
DETACHED checkout of the dev commit of record (`/home/debian/ba2-grid/repo`; never the fleet worker's tree under `/opt/ba2worker`, a
worker re-sync git-pulls it, and never the owner PC's main clone), with the fleet venv's interpreter
(`/opt/ba2worker/ba2-venvs/test/bin/python`; the host has no venv of its own) and the checkout put first on `PYTHONPATH`
(`packages/common`, `providers`, `experts`, `testplatform/backend`, `testplatform`), so the editable finders of the fleet venv cannot
load fleet code. `BT_MAX_TASKS_PER_CHILD=32`, `BA2_MAX_REMOTE_SLOTS` (default 24 here). Run it DETACHED: a systemd transient unit
(`tools/grid_goal2027.sh start` shows the pattern: `systemd-run --unit ... -p MemoryMax=... -p User=...`; the stage-2 chains were
started the same way with `--unit ba2-s3small` etc., **operator record 2026-11-11**) or `nohup setsid`. The 24 slots are the fleet
worker's; a second master on another TEST version makes the worker re-sync back and forth, so run masters one after another.

**Past jobs (operator record 2026-11-11).** All on 24 worker slots, all BEFORE the 1-contract floor was removed (TEST 0187) and the
cap-drawdown stop (TEST 0200): A (style `mid`, started 2026-11-05, optimization 40), P (`premium`, opt 41, 8.5 h), P50k (`premium`
at $50k initial capital and cap, opt 42, about 16 h), C (`long`, 4.5 h, `--fitness option_long --estimates-source fmp`, opt 43), L10
(`long10k`, 7.5 h, `--fitness option_long_dd40_50 --estimates-source fmp --initial-capital 10000 --equity-cap 10000`, opt 44). The
host chain scripts (A then P on 2026-11-05; C on 2026-11-07 after a relaunch, because a 12/yr trade floor refused every LEAPS seed;
L10 on 2026-11-08) were one-line wrappers of the job script and are not committed: each is the command above with the style, suffix
(`s2A`, `s2P`, `s2C`, `s2L10`), bundle (`bundle_jobA.json`, `jobP`, `jobC`, `jobL10`) and the extra arguments given here. The extra
arguments of P50k are not recorded in the repository (**unverified**; `--initial-capital 50000 --equity-cap 50000` is what its
description says).

**TOP-N of a `--parallel 0` job.** Job A's TOP1/3/5 were dropped by the old shared 5,400 s bound and re-persisted by a one-off script.
That is obsolete: since TEST 0170 / 0171 (2026-11-05, `482c1d1c`, `8eeeb987`) a job with `--parallel 0` and remote workers sends its
TOP-N re-runs to the workers only, under their own bound `BT_TOPN_EXPORT_TIMEOUT_S` (default 14,400 s), and a remote attempt waits for
the remaining bound instead of a fixed 1,800 s. The one-off driver (`rerun_topn.py`) is therefore not committed; for a row a job still
lost, use `tools/recover_missing_topn.py <worker> <opt>:<ranks>` (its name in the matrix driver's header; not re-checked here).

### 5.8 The small-account option chain (prepared, not launched)

`tools/grid_option_small_accounts.sh` runs seven `option_style_job.sh` jobs one after the other (owner decisions 2026-11-11, jobs 5
and 6 added 2026-11-12, job 7 on 2026-11-13): the $10k `long10k` redo of L10, the $20k `premium_stop`, the $20k `mid_share`, the $20k `long` redo of C, and the
$10k `burst10k` (suffix `s3B10`, bundle `bundle_jobBurst.json`, the long10k flags: `--fitness option_long_dd40_50 --estimates-source
fmp --initial-capital 10000 --equity-cap 10000`), the $50k `wheel50k_ndx` (suffix `s3N50`, bundle `bundle_jobNdx.json`, `UFILE=$REPO/tools/options_universe_nasdaq.txt SCREEN="--screen-preset ndx30"`, `--estimates-source fmp --initial-capital 50000 --equity-cap 50000`, default fitness), and the $10k `cheap10k` (suffix `s3W10`, bundle `bundle_jobCheap.json`, `SCREEN="--screen-preset cheap50"` on the default stage-2 list, `--estimates-source fmp --initial-capital 10000 --equity-cap 10000`, default fitness); the exact command of each is in its header. **All seven read the Alpha Vantage option store** (owner decision
2026-11-12, "Use alpha for opt data"): the script exports `OPTION_HISTORY_SOURCE=alphavantage`, so every job runs with
`--options-store alphavantage --option-history-source alphavantage` under the name `optm-DeterministicScorer-O_STYLE-<style>-<suffix>-optalphavantage`.
A completeness check of the AV store (4.6, `--require-complete`) runs on the grid host before jobs 1-5 (the 750 stage-2 names) and
before job 6 (the 201 NASDAQ names) and again before job 7 (the stage-2 names); an incomplete universe SKIPS its jobs, with the reason in the status file. The scratchpad host
copy of the chain is the same file (it calls `tools/option_style_job.sh`, not the host wrapper `s2job_run.sh`, which hard-codes
the ThetaData store, the stage-2 list and the large band). It differs from the 2026-11-05..08 jobs in four ways: the option store,
the 1-contract floor is off (a contract the budget cannot
afford is refused; the long-premium sizing gene widens to 1-15%), a capped run that gives back its whole cap is stopped as wiped out
(TEST 0200), and the new styles of 5.7. Pre-launch checklist: (1) the branch is on dev and the master checkout of the grid host
is detached at that commit (TEST >= 0200, ba2_common >= 00051; the worker follows at pre-flight); (2) the goal2027 grid has ended or
is on the same commit, because both use the one worker and a second TEST version makes it re-sync back and forth (the reason this
chain is not launched now: **operator record 2026-11-11**); (3) the AV download is COMPLETE for both universes over
2020-01-02..2025-12-31 (on 2026-11-12 it was at symbol 247 of 856, about 12 more days at 62 calls/min; the ten extra NASDAQ names
are downloaded separately, 4.6), checked with `download_av_option_chains.py --symbols-file <list> --start 2020-01-02 --end
2025-12-31 --require-complete --db <test DB>`; (4) the AV store is in the cache the grid host's master and worker share
(`$BA2_HOME/common/cache/AlphaVantageOptionsProvider/`): from the machine holding the complete store, `ba2-test sync-cache --worker
remote227 --ohlcv-history-source alpaca` (5.4; it also PRUNES worker files that machine's cache does not list, so compare the two
manifests first: on 2026-11-12 the owner PC's ThetaData tree held only 2025-06..12 partitions for 37 large names, per its coverage
preflight); then the host-local shared arrays of the AV store, run twice per list on the grid host (the second run must report 0
built): `python tools/build_shared_arrays.py --options-store alphavantage --universe-file tools/options_universe_stage2.txt
--ohlcv-provider AlpacaHistoryOHLCVProvider --interval 1d --start 2020-01-02 --end 2025-12-31 --jobs 4`, and the same with
`tools/options_universe_nasdaq.txt`; (5) the bundles of 5.7 the chain names (jobL10, jobPstop, jobAshare, jobC, jobBurst, jobNdx, jobCheap)
are built and uploaded; (6) every job passes `--seed-check-only` first, with `OPTION_HISTORY_SOURCE=alphavantage`. Its `premium_stop` and `mid_share` steps pass `--estimates-source fmp`, which the host's earlier draft of
the chain omitted (that run would have been refused).

---

## 6. Reproducibility requirements

### 6.1 Pin the code

| What | Where to read it |
|---|---|
| Commit | the dev SHA the run's checkout was on (for remote227 stage 1: job 1 on `3b3465c8`, TEST 0089; jobs 2-16 on `7fc918ee`, TEST 0092) |
| goal2027 grid | dev `c96b00bd`, TEST 2026.11.0198, ba2_common 00048 for the 2026-11-11 15:11 UTC restart (**operator record 2026-11-11**); a grid keeps that checkout until it ends: never merge into it or bump it (5.5) |
| Stage-2 style jobs | the detached checkout of the grid host at the dev commit of record; the small-account chain needs TEST >= 0200 and ba2_common >= 00051 (5.8) |
| `TEST_APP_VERSION` / `APP_VERSION` | `testplatform/version.py`, `ba2_trade_platform/version.py`; also on each row's config |
| Launcher defaults | code constants such as the entry-cross band, `option_min_one_contract` and `option_fixed_settings` are part of the commit, not of the CLI |

### 6.2 Pin the data

- Market-condition manifest digests (§4.3), verified with `warm_market_conditions.py verify` on
  the host that runs.
- The universe file content (`options_universe_top100.txt` = 97 names; the 753-name file once
  committed).
- The same warmed cache: `ba2_cache_export.py` export/import (§4.5), or the §4 pipeline at the
  same code. The split-basis overrides and `ROOT_HISTORY` entries are code; see §6.1.
- The options store (`--options-store thetadata`, or `--option-history-source alphavantage`) on the command line, never only in the
  env: distributed trials carry no environment.
- The estimates source (`--estimates-source`, 4.7) and, for `alphavantage`, the `fmp_history/av_eps_consensus__*.json` and
  `mc_stock_split__*.json` files of the symbols the run reads; the OHLCV history source and the Alpaca build id (4.0, 4.3).
- For the stage-2 style jobs also the seed bundle (`policy_sha256` in it), the styles file and the screener restriction list: they
  are recorded on the run (5.7).

### 6.3 Comparability boundaries: never compare across these

| Boundary | Effect |
|---|---|
| CAR fitness change, **2026-08-04** | `dd_guard` went from a cliff to a gradient. CAR numbers before and after are on different scales. |
| ATR fix, **app 2026.07.989** | ATR was silently dead in every classic-expert GA run before it (live unaffected; FactorRanker unaffected) |
| Senate lookahead fix, **TEST 2026.09.0018** | Earlier Senate runs read execution dates as public. They are void. |
| Commission default 1.0 -> 0.1, **2026-08-16** | Scores are not comparable across it |
| Robust fitness default ON, **2026-09-17** | Raw and robust scores are not comparable. Checkpoints record the setting. |
| BT/live option parity, **2026-09-23** (`799663e7`) | New session clock, split basis and spread model `pow-2026-09-22` |
| Option engine fixes, **2026-09-24/25** (`3b3465c8`, TEST 0089) | Split-crossing lots, DD refinement, option activity stepping, the <2-trade loophole. **Every option grid result before them is void.** |
| Option fitness family | `option_consistent_annual_return`, `option_car_over_risk`, `option_car_target`, `option_car_target_soft30`, `option_convex`, `option_long` and `option_long_dd40_50` are mutually incomparable |
| FMPRating window | Starts 2022; never mix it with full-window rows in per-year comparisons |
| OHLCV history source fmp -> alpaca, **2026-10-20** (§4.0) | Equity jobs stamp `ohlcv_history_source`; a row without the stamp ran on the FMP cache. Different price history, so never compare across it |
| Robust x stress double count fixed, **2026-11-09** (TEST 0188) | With BOTH `robust_fitness` and `stress_spread_bps` on, the stressed re-score applied concentration × Monte Carlo itself and the outer adjustment applied them again. Fitness is now min(raw, stressed) × concentration × Monte Carlo × spread. Runs with both flags on are not comparable across it; runs with only one flag on are unchanged |
| DeterministicScorer `yc_scale` 0.005 -> 0.5, **2026-11-09** | Every DS backtest, GA run and live instance before it used `yc_scale` 0.005, which saturates the yield-curve tanh (a near-binary input). Macro-on DS results (`macro_mode` multiply/gate/input) before and after are not comparable; `macro_mode=off` is unaffected. A job created after it states `yc_scale` in its expert settings; a stored config without the key re-runs and deploys at 0.005 (`ba2_common.core.legacy_setting_defaults`) |
| O_ERN `opt_dte` band 0..21 -> 0..1, **2026-11-09** (TEST 0189) | O_ERN inherited the default DTE exit (default 21, authored ON) while entering at 7..~22 DTE, so the straddle was closed on the first manage pass and never held through the print; the exit is now an expiry-week safety close only (default 0, band 0..1, guarded at import against the 5-day pre-print lead). Every earlier O_ERN result measured a no-hold strategy and is void; the event exit (`days_after_event` 0-2) is the real exit. |
| Long ITM single-leg option expiry at intrinsic, **2026-11-09** (`TEST 0189`) | A long ITM call or put without a combo settled at the expiry bar's premium close (floored at intrinsic, capped at spot/strike), so a print with time value left in it paid more than the option was worth at expiry. It now settles at intrinsic from the expiry close, the same formula the defined-risk combos use. Option runs that hold a long leg outside a defined-risk combo to expiry (long call/put, LEAPS, the long legs of straddles, strangles, jade lizards and ratio spreads) are not comparable across it; defined-risk combos, short legs and equity-only runs are unchanged |
| Assignment liquidation pays fill costs, **2026-11-09** (`TEST 0189`) | The next-bar sale of stock from an assigned short put (or buy-back of short stock from an assigned naked call) filled at the raw open with no slippage, no spread and no commission, and its trade row skipped the commission. It now pays what an equity market fill of that side pays: `slippage_bps` plus half of `spread_bps`, adverse, and `commission_per_trade`, in cash and in the row. Option runs with short-option assignments that are not held (`hold_assigned_stock` off) are not comparable across it when any of those costs is non-zero; held assignments, zero-cost configs and equity-only runs are unchanged |
| Entry fill bar tested against the stop/target, **2026-11-09** (`TEST 0190`) | An equity entry filled at the next bar's open, but its transaction was still WAITING when that bar's TP/SL check ran, and the next check read the bar after. So the bar the entry filled on was never tested: on the daily clock the whole first session, on the 5-minute clock one 5-minute bar. Live, the stop rests from the fill. The fill bar is now tested through the same bracket function (gap rule, stop wins when the bar spans both levels); results carry `fill_bar_exits`. Equity results before it are not comparable, daily clock most of all (measured on 20 symbols over 2024 with a -5%/+8% bracket: 53 of 427 entries left on their fill bar, return 40.7% -> 32.9%). On the 5-minute clock the same run changed by 0 trades. Option fills do not take this path and are unchanged; a stock entry in an option run that carries a stop/target (e.g. the `O_STK` arm) is covered |
| Analyst-estimates look-ahead, **2026-11-07** (TEST 0172-0177, §4.7) | FMP's `/analyst-estimates` holds only today's consensus; a historical read saw later revisions. The price-target methods `forward` and `trailing` now refuse in a backtest, `reported` / `reported_2y` are point-in-time, `consensus` exists only on `--estimates-source alphavantage` runs, and every job states its source (`-estalphavantage` in the name, `fmp` keeps the legacy name). Results before it of experts that read estimates (FactorRanker SUE; the DS, EarningsDrift, InsiderClusterBuy and Senate price-target model) are not comparable, nor are two runs on different sources |
| Price-target split basis, grades knowability, earnings-date horizon, **2026-11-07** (`91e6f088`) | Every price-target consumer reads `adjPriceTarget` (rows without it are skipped and logged; the live FMPRating consensus is rebuilt from dated rows by the same function as the backtest), FMPRating applies `published_known` on the intraday clock, and `days_to_earnings` / FMPEarningsEvent see a report date only within 30 days. FMPRating, the DS analyst section and FMPEarningsEvent results before it are not comparable (its commit message gives no TEST number) |
| Senate disclosures, **2026-11-08** (TEST 0181) | House-latest was capped at 100 pages x 250 rows (back to about 2023-05): older House disclosures were silently missing from every Senate backtest. The prewarm now keeps a trader roster and backfills the pre-cap disclosures. **Senate results before it are void** (2020-2023 House disclosures are now included); a Senate cache warmed before it is incomplete (4.1) |
| Screener panel exclusions ETHM / MMTXU / SATS, **2026-11-08** (TEST 0186) | Three stale-listed names (bars end in 2026 H1) left the screener universe; a screener run that could pick them is not identical across it (small) |
| 1-contract floor OFF, **2026-11-09** (TEST 0187) | Until then the launcher authored `option_min_one_contract=True` on every entry except `O_CONVEX*`: a sizing budget that rounded to 0 contracts bought 1 up to the per-instrument cap (live: one floored MU bull call spread took 39% of the instrument's equity). Now an unaffordable contract is refused and the 5% sizing band widened 1-10 -> 1-15. Every option grid job launched before it (stage 1, 1.5 and the stage-2 jobs A, P, P50k, C, L10) is not comparable with one after it; a stored row that carries the key explicitly keeps it |
| Fitness metrics `option_long` (TEST 0174, 2026-11-07) and `option_long_dd40_50` | New metrics for long option books (drawdown free to 25% / dead at 60%, and free to 40% / dead at 50%); incomparable with each other and with every other option metric (the family row above) |
| Per-calendar-year trade floor, **2026-11-10** (TEST 0192) | `consistent_annual_return` gained `year_gate` (min over calendar-year buckets of structures opened / (12 x fraction of a year), a soft factor on a positive base). A genome that went quiet for a whole year is now cut. Every `consistent_annual_return` score, equity and option, before it is not comparable with one after it (rankings within one run are); rows carry `fitness_year_gate` / `trades_by_year` only after it |
| Pullback leaves and PullbackReversion cadence, **2026-11-10/11** (TEST 0193, 0194, 0195) | TEST 0192 built the pullback entry gate as four ANDed RSI leaves; TEST 0193 replaced them with one `pb-rsi` leaf with a searched period (different gene space: a job built on 0192 does not resume). PullbackReversion in goal2027 scanned weekly with weekday genes until 0194 (11 of 11 smoke genomes opened nothing over 2022-2023); it now scans every weekday. 0195: a symbol with no bar on SPY's last session is skipped under `sma200_and_spy` instead of aborting the run |
| Equity-cap wipe-out stop, **2026-11-11** (TEST 0200, `0f3c6fef`; numbered 0199 before the 2026-11-12 rebase, a number dev's walk-forward change `f8f065a2` also carries) | With `--equity-cap`, a run whose cap-denominated drawdown (cumulative real P&L down from its peak, divided by the cap) reaches 100% stops and is scored wiped out (`account_wiped_out_reason = equity_cap_drawdown`, `account_wiped_out_date`); `consistent_annual_return` returns the wipe-out sentinel at a measured drawdown >= 100%, checked first (it used to cost only `dd_guard`). Capped results before and after TEST 0200 are not comparable (every stage-2 style job was capped) |
| Small-account chain on the Alpha Vantage store, **2026-11-12** (owner decision; §5.8) | The seven jobs of `tools/grid_option_small_accounts.sh` (long10k, premium_stop, mid_share, long, burst10k, wheel50k_ndx, cheap10k; names ending `-optalphavantage`) are a NEW RESULT FAMILY: not comparable with any ThetaData result (stage 1, stage 1.5, the stage-2 jobs A, P, P50k, C, L10) nor with the 2026-11-05..09 small-account runs. Their seeds are stage-1 genomes optimised on ThetaData data: starting points only, never evidence that a seeded configuration works on the AV store |
| Alpha Vantage option store vs ThetaData (§4.6) | `--option-history-source alphavantage` is a different store (close-only OHLC, AV greeks, `-optalphavantage` in matrix job names); never compare a job on it with a ThetaData job before the close/quote agreement sample is done |

**Fixes of 2026-11-09..11 that are NOT result boundaries** (listed so nobody searches for them). Live and broker paths, no
backtest effect expected (not measured here; their package minimums were raised conservatively): breached-stop close never
oversells and replacement stops keep their size (`4427249e`, `5c0d97cd`; `BacktestAccount` has its own `submit_order`), a covered
call suspends the platform's own resting stop on the pledged shares (`ae5af819`; the backtest already did, `_pledged_share_lock`),
the allocator freeze (APP 1280). Performance only: the per-session memo of finished-history measures (TEST 0197; live is never
memoised). Opt-in features with new names, so they cannot silently mix: `--regime-split-entry`, `--market-exit rsi,spy`, S8/S9,
`--pullback-gates`, the down-trend overlay (default off), style `mandatory_exits` / `mandatory_entry` / `structure_share` (the
share condition itself was GA-neutral, TEST 0172). **Package minimum:** the share cap in the shared equity sizing pass touches a candidate only when it carries `member_share_cap`, i.e. only `premium_stop` jobs, so an older worker would size those differently: `testplatform/required_package_versions.py` asks for `ba2_common` 2026.11.00051, the version that carries it (CLAUDE.md "Versioning").

### 6.4 Determinism caveats

- The GA is seeded (`--seed`, default 42, part of the discovery digest) and each trial is
  hermetic and seeded, so the host that runs it does not matter. A different seed is a different
  search.
- **A persisted TOP-N row can differ from the GA fitness of the same genome.** 31 % of persisted
  rows contradicted it in one audit; only re-run (`specs`) rows diverged. Rows flagged
  `ga_fitness_divergence` are not used for fingerprint matching by `persist_distinct_topn.py`.
  Trust the persisted row's own metrics, and re-run it (§6.6) before relying on it.
- 12 stored rows carry `_atr_swap_migration` / `_inert_toggle_pin`. Re-running them from the GA
  genome silently uses different genes than the stored row.
- The option 2020-03-09 start is accepted for 24 names with an early-2020 ThetaData vendor gap.
  Do not "fix" it by refetching.

### 6.5 Before trusting a result

1. **Concentration:** the top-1 and top-5 trade share of net P&L, from the persisted `trades`
   JSON. `persist_distinct_topn.py` prints it. On the sen5min3 grid only S6 was clean; the others
   rode never-exited winners.
2. **Economics, not only fitness:** `tools/report_grid_results.py` (profit, CAR, max DD). For
   options, the per-year returns (2020 and 2022) as well, because the soft30 consistency floor is
   ×0.25.
3. **Spread sweep and Monte Carlo:** `POST /api/backtests/robustness`
   ([robustness suite](../testplatform/docs/robustness-suite.md)).
4. Check whether the edge is only the regime gene picking up 2022.

### 6.6 Verifying a reproduced result

The acceptance standard used for engine changes is **byte-identical**: trades, equity curve,
drawdown curve and every metric, compared as canonical JSON with only run-clock keys stripped.

- **Shared vs private arrays, and vs the stored row:** `python tools/backtest_parity.py --bt <id>`.
  It prints PASS only when the two re-runs match byte for byte and the shared path actually mapped
  data. Used on bt 1681, 1688, 1645 and 1695 (2026-09-14).
- **Old vs new code:** the 2026-09-25 engine-fix gate re-ran stored equity backtests **1225
  (DeterministicScorer) and 1578 (FMPRating)** on the old and new trees, each in a subprocess
  that put only its own tree on `sys.path`, and rebuilt each config through
  `app.services.backtest.rerun_handler.rebuild_config_for_backtest`. Both were byte-identical. The
  probe (`test_files/probe_backcompat_20260925.py`) is **not committed**; the procedure is in
  `docs/plans/2026-09-24-option-bt-engine-bug-fixes.md` ("Backward-compatibility acceptance").
- **Across machines:** re-run a stored row on the new host with the imported cache and compare
  it with the stored row. Any difference is a data or code difference to explain, never a
  tolerance to widen.

---

## 7. Estimated total time, from zero to results

| Phase | Time | Basis |
|---|---|---|
| Install venv + import a warmed cache (§4.5) | hours (copy-bound) | **(unverified)** |
| Equity data prep from scratch (5min + 1d OHLCV, prewarm, metric store to 2020) | **(unverified)**; plan in days | no measurement recorded |
| Option data prep, 97 names, from scratch | ThetaData backfill **(unverified)** for 97; the 857-name projection is ~6 days, so ~0.7 day for 97 by proportion (**estimate**). Manifests < 1 h, shared-array prewarm **(unverified)**. | assessment doc; data runbook |
| Option data prep, 753 names, repair on an existing tree | Preflight 28 min; split check over 820 ~2.5 h; alias re-fetch 72 min; manifests 45-70 min; **~5-6 h of steps plus the pass-A/pass-B wait for the US close** (**estimate**, sum of measured steps) | data runbook, repair log |
| Option data prep, 753 names, from scratch | ThetaData ~6 days (857-name projection) plus the repair above | assessment doc |
| One backtest | equity: minutes (typical trial ~600 s, range 200-6,400 s); option stage-1 trial: ~16-19 min (**estimate**) | §5.1 |
| Equity grid goal2020 (45 jobs, remote worker) | **5-7 days** (estimate from the measured job 1); local-only ~2.5x | goal2020 runbook |
| Option stage 1 (16 jobs, 28 slots, 97 names) | **~2-10 weeks** (**estimate**, §5.3) | measured pace 80-180 min/gen |
| Option stage 2 (750 names), one style job (population 200, up to 30 generations, 24 slots) | **Measured (operator record 2026-11-11): 4.5 h (C), 7.5 h (L10), 8.5 h (P), about 16 h (P50k)**; A's duration is not recorded here. This replaces the plan's earlier estimate of 1-3 weeks per job. For the small-account chain (L10 + premium + mid + C redo) the measured jobs sum to 20-36 h without the mid-style job, whose duration is not recorded here (**estimate**; the new floor and wipe-out rules can change the pace). | §5.7, stage-2 plan §4 |
| Alpha Vantage analyst estimates, 6,416 symbols | **~3 h** at the tool's 70 calls/minute cap (**estimate**, `tools/backfill_av_estimates.py` pacing constant) | §4.7 |
| Alpha Vantage option store, 856 names x 1,722 sessions | **13.7-17.1 days** at 75 to 60 calls/minute (**estimate**, §4.6); the running download is about 14 days in total (**operator record 2026-11-11**) | §4.6 |
| Equity grid goal2027 (47 cells, remote227, 28 slots) | **Not measured.** The design estimated about 10 weeks for 36 cells at population 200, "off by 2x either way"; the restart has more cells and population 300 (about 1.5x per job by the design's own figure). No duration of the restarted grid is recorded in the repository. | §5.6, design 4.1 |

---

## 8. Reading list

| Doc | For |
|---|---|
| [RUNBOOK-goal2020-grid.md](RUNBOOK-goal2020-grid.md) | Equity grid operations, the market-condition store, remote227 traps, backups |
| `tools/stage1_run.sh` header | Option stage-1 operations |
| `tools/run_options_matrix.py` header | Option grid operator checklist, discovery naming |
| [RUNBOOK-option-universe-data.md](RUNBOOK-option-universe-data.md) | Option universe data pipeline |
| [plans/2026-09-25-option-stage2-plan.md](plans/2026-09-25-option-stage2-plan.md) and [`-build.md`](plans/2026-09-25-option-stage2-build.md) | Stage 2 |
| [plans/2026-11-04-stage2-jobA-seeding-and-gate-counter.md](plans/2026-11-04-stage2-jobA-seeding-and-gate-counter.md), [plans/2026-11-06-structure-share-condition-design.md](plans/2026-11-06-structure-share-condition-design.md) | Seed bundles, the per-gate counter, the structure-share condition (§5.7) |
| `tools/option_style_job.sh`, `tools/grid_option_small_accounts.sh` headers | The stage-2 style job and the small-account chain (§5.7, §5.8) |
| [plans/2026-10-25-goal2027-grid-design.md](plans/2026-10-25-goal2027-grid-design.md), [plans/2026-11-02-goal2027-two-phase-walk-forward.md](plans/2026-11-02-goal2027-two-phase-walk-forward.md), [plans/2026-11-10-goal2027-pullback-downmarket-design.md](plans/2026-11-10-goal2027-pullback-downmarket-design.md) | The goal2027 stock grid (§5.6) |
| `tools/grid_goal2027.sh` (header is older than the code: read `ALL_STEPS`), `tools/run_walk_forward.py` header | goal2027 operations, standalone walk-forward |
| `tools/backfill_av_estimates.py`, `ba2_common/core/estimates_pit.py` docstrings | Alpha Vantage estimates and the point-in-time rules (§4.7) |
| `tools/download_av_option_chains.py` docstring, `ba2_providers/options/alphavantage.py` | Alpha Vantage option store, ledger and layout (§4.6) |
| [docs/superpowers/specs/2026-08-27-option-ga-grid-design.md](superpowers/specs/2026-08-27-option-ga-grid-design.md) | Option grid design (stages, fitness, universe) |
| [docs/plans/2026-09-14-shared-arrays-across-workers.md](plans/2026-09-14-shared-arrays-across-workers.md) | Derived cache, prewarm, parity tool |
| [docs/plans/2026-09-24-option-bt-engine-bug-fixes.md](plans/2026-09-24-option-bt-engine-bug-fixes.md) | The engine fixes that voided earlier option results |
| [docs/plans/2026-09-15-option-market-condition-genes-design.md](plans/2026-09-15-option-market-condition-genes-design.md) | Market-condition profiles and manifests |
| [2026-09-03-thetadata-eod-backfill-assessment.md](2026-09-03-thetadata-eod-backfill-assessment.md) | ThetaData request shapes and backfill cost |
| [testplatform/README.md](../testplatform/README.md), [grid & fitness guide](../testplatform/docs/grid-and-fitness-guide.md) | Test platform CLI, API, workers, fitness metrics |
