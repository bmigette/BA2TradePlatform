# Single ticker per company: the rename merge (backtest side)

Owner decision 2026-10-21, confirmed 2026-12-09 for the January 2027 data rebuild: **a backtest carries one ticker per
company**. A rename table is kept; at build time the OLD ticker's data (Alpaca prices + FMP fundamentals) is merged into the
NEW ticker, and the old ticker leaves the universe. Live detects renames and moves its cache and transactions (design only, §7).

Code: `ba2_providers/ohlcv/alpaca_history/renames.py` (verdicts, OHLCV, table), `rename_build.py` (plan / apply / check I/O),
`ba2_providers/rename_merge_fmp.py` (fundamentals), CLI `tools/merge_renames.py`, reviewed refusals
`ba2_providers/ohlcv/alpaca_history/rename_decisions.json`. Tests: `packages/providers/tests/test_single_ticker_renames.py`.
No earlier rename design exists in docs/plans (the CUSIP-only predecessor merge, TEVA, is in REPRODUCE-BACKTESTS 4.0).

## 1. The problem, measured (2026-12-09, local cache, split-table run 20261104T193527Z-5773e25c)

Alpaca keys history by the CURRENT ticker: fetched as of the store asof (2026-10-12), a renamed company's whole history sits under
the new ticker, while the old ticker's series (fetched separately) ends at the rename. The built cache therefore holds both files
(SHOE_1d from 2016, identical to SCVL_1d up to 2026-06-11). Before this work, 9 verified renames were in the universe files and
panel twice (ETHM/DYNC, IAC/PPLI, IPOD/CCAQ, ODV/OGG, SCVL/SHOE, STSS/SKYA, VACH/VRXA, VBIX/QXL, VSCO/VSXY; plus SATS/ECHO).
For BK/BNY, MMC/MRSH, SQ/XYZ, PSTG/P, FI/FISV the universe already listed only the new ticker: prices were fine, fundamentals
warmed under the old ticker were not seen. **GOLD/B is not a rename pair**: Barrick GOLD -> B (2025-05-09), then Gold.com
AMRK -> GOLD (2025-12-02); today's GOLD file is Gold.com (overlap ratio wanders 0.2..2.5).

## 2. The rename table

**Candidates** = the split-table step's `_meta/rename_successors.csv` (a store symbol whose last real daily bar is <= 15 days
before an Alpaca `name_changes` action of it; `new` = the chain's final ticker). The chain links and CUSIPs are re-read from the
pinned corporate actions of the daily store. FMP's symbol-change list is NOT an input (no CUSIPs; Alpaca's actions are pinned).

**Verdicts** (module docstring of `renames.py`; every refusal carries its reason). The old bars are first *normalized*: the split
table maps each split / spin-off to the last ticker whose bars cover its date, so the old file can lack events the new one applies
(AGAE/AIFA 1:6, OP/SVRN 1:20, NCR/VYX the NATL spin-off, IAC/PPLI); prices x F_old/F_new, volume x S_new/S_old.

| Verdict | Rule | Effect |
|---|---|---|
| `duplicate` | common bars identical after normalization: daily Open/Close always (1e-6); daily High/Low except on days either build repaired or a known vendor-outage day (EQR's old fetch has a partial 2021-04-19 bar), plus at most 2 other days; at most max(5, 1e-4 x common) differing 5-minute bars (tape corrections between two fetches: DOMO/HUCK 2 of 148,259). New covers every old bar from its first day | old dropped, new files unchanged |
| `merge_prepend` | as duplicate, old starts earlier, new series not cut on purpose (break / reused drop) | rebased old bars prepended to new |
| `concat` | no common bar, <= 3 sessions between, same CUSIP on every link, seam Open/Close within 15 % | rebased old bars + new bars |
| `otc_destination` | successor has no bars and an OTC/bankruptcy form (5 letters ending F/Y/Q, or not alphabetic) | a delisting, nothing merged |
| refused | `successor_missing`, `successor_5min_missing`, `chain_cusip_break`, `successor_collision`, `no_overlap_gap`, `cusip_changed_no_overlap`, `seam_jump`, `coverage_gap`, `overlap_mismatch(_5min)`, `fmp_cik_mismatch`, `fmp_unknown_namespace`, `fmp_merge_refused` | both tickers stay separate; `apply` needs a REVIEWED `rename_decisions.json` entry per refusal |

A CUSIP change does not block a `duplicate`: identical bars under both tickers prove Alpaca serves one series (SPAC mergers /
redomiciliations such as CEPT, DRQ, EKSO, FLT, HHC, LITM, LOKV, MOGO, ODV, SVAC, VACH, HVII, IPCX, IPEX, NHIC).

**Final counts** (2026-12-09 18:03Z, `plan` read-only, after the successor download of §6, 137 candidates):

| Verdict | n | Notes |
|---|---|---|
| duplicate | 88 | SCVL/SHOE (2,625 days + 138,423 5-min bars), BK/BNY, SQ/XYZ, GRAF/TONT (407 days), IAC/PPLI, DOMO/HUCK, EQR/VMRK, HLX/HOS, SATS/ECHO (prices only, §6) |
| merge_prepend | 1 | USEG/BSIN (+118 daily bars 2016-01..06) |
| concat | 1 | CDAY/DAY (merged 1,954 daily / 137,992 5-min bars) |
| otc_destination | 21 | ABB->ABBNY, LESL->LESLQ, CONN->208ESC012, ... |
| keep separate (reviewed) | 5 | LBYAV/LBTYA, PRMW/PRMB, VIAC/PARA (overlap_mismatch); SVII/NUCL (no_overlap_gap); RAAQ/IQMX (cusip_changed_no_overlap) |
| successor_missing | 16 | downloaded but NOT built: their pre-rename splits / spin-offs sit under the OLD ticker in today's split table (DRK, CNSY, VIP, YARW, MLRG, MSML, NXH, NXAT, XTND, FGC, BTLN) or an unexplained overnight jump needs judging (IA, PAAI, SAIQ, OGGWZ); GWHT has no Alpaca bars |
| successor_5min_missing | 3 | HSPT/SLBT, YOOV/CIGL (unexplained jumps in the new 5-min build), MBAVU/VLOSU (37-session gap) |
| open, needs a decision | 2 | BBCQ/PSQL (6 differing 5-min bars around the 2026-08-27 merger, limit 5), FCT/FFLX (CUSIP change, no common bar) |

Merged layout: 90 accepted pairs, 145 old OHLCV files to move out, 3 merged OHLCV files (BSIN_1d, DAY_1d, DAY_5min), 353
fmp_history files (80,165 records), 81 screener-fundamentals files. The 19 not-yet-built successors resolve in January, when
`split-table` sees them in the store; the 2 open ones need a reviewed entry then.

## 3. Where the merge happens

| Data family | Where | Rule |
|---|---|---|
| Alpaca 1d / 5min (`AlpacaHistoryOHLCVProvider/<SYM>_{1d,5min}.parquet`) | `merge_renames.py apply`, after `build` | new file kept (duplicate) or rebuilt (prepend/concat); old files moved to `_meta/renamed_out/<run_id>/` |
| Splits / spin-offs | split table (unchanged) | events map to the new ticker once it is in the store; old bars are rebased onto it |
| FMP fundamentals (`fmp_history/<ns>__<SYM>.json`: statements, estimates, grades, price targets, past earnings, insider, congress per-symbol trades, historical prices, `mc_stock_split/dividend`) | apply | union per key, new wins, conflicts counted; old records only inside the dates the old ticker named this company (GRAF before 2024-08-16 dropped; FI before 2023-06-07 = Frank's International dropped); `symbol` rewritten; a CIK mismatch refuses the pair unless reviewed (§6) |
| Alpha Vantage `av_eps_consensus` | apply | same, keyed `(date, horizon)` / `fiscalDateEnding`. AV is keyed by the CURRENT ticker, so old-ticker AV files are mostly empty: carried for IPEX->GOW and NHIC->NWCL; 35 accepted new tickers have AV data under neither ticker (a later AV warm under the new ticker, if an expert needs it) |
| Screener fundamentals (`screener_fundamentals/{shares,float,market_cap}/<SYM>.parquet`, `splits/<SYM>.json`) | apply | union by date, new wins; SHOE gains SCVL's 1,700 market-cap and 1,755 float rows |
| Universe files | edited by hand (§6) | `plan` reports old tickers listed without their new one |
| Metric store | `build_store` (alpaca, exact universe) | drops old tickers of the installed table; manifest `universe.rename_table`, `renamed_dropped` |
| Daily panel | `build_daily_panel` (alpaca) | drops them, refuses a `panel_exclusions.json` entry naming one, fingerprint includes the table sha256; manifest `rename_table`, `renamed_dropped` |
| Gate certificate | `verify` | certifies `rename_table_sha256`; a table installed after the gate invalidates it |
| Market-condition manifests | rebuilt over the universe file | no code change (no old tickers in the rebuilt universe) |

## 4. The universe on each date

For an accepted rename the backtest universe holds ONLY the new ticker on every date, before and after the rename, with the
merged history (a 2020 backtest trades Block as XYZ). The old ticker is in no universe. A refused / keep-separate pair stays as
before: two tickers, the old one ending at the rename like a delisting (closed at its last close, no re-entry).

## 5. January order of operations (REPRODUCE-BACKTESTS 4.0)

1. `prepare_history.py --source alpaca --steps download` (runs 4/5 fetch rename successors; the 2026-12-09 download already holds
   the current ones), then `split-table` (judges the successors' events: clears most of the 19 unbuilt), `ipo-dates`, `build`.
2. Every FMP / AV / screener-fundamentals warm-up (`prewarm`, `prewarm --screener-panel` share/split/market-cap fetches).
3. `python tools/merge_renames.py plan --out <new dir>`: fix every `REVIEW` line (exclusions, universe files), add a reviewed
   `rename_decisions.json` entry for each remaining refusal; exit 0 required.
4. `python tools/merge_renames.py apply --overlay <dir>` (installs merged files + `_meta/rename_table.json`, moves old files out).
5. `prepare_history.py --steps verify` (the gate certificate now covers the table).
6. Metric store into a NEW directory (`build-screener-metrics --store <new dir> ... --daily-panel`): the store skips months it has,
   so an extended old store would keep old tickers in its earlier months. The panel rebuild follows (new fingerprint).
7. Allow-stale list from the new `suspensions.json`; `prepare_history.py --steps market-conditions` (MC manifests).
8. `python tools/merge_renames.py check` before every grid: exit 1 = a later fetch / rebuild undid part of the merge (re-run 3-4).

Identities that change: gate certificate, metric store (`renamed_dropped`, symbols sha), panel fingerprint (symbols, file stats,
rename table, `panel_exclusions.json` bytes), MC manifest digests, the allow-stale list. Without a table the code changes nothing
(no BUILD_REV bump). Workers receive the merged files and the table with `cache push`.

## 6. Owner decisions 2026-12-09 ("yes to all") and what was done

| # | Decision | Recorded in |
|---|---|---|
| 1 | SATS/ECHO: a rename for PRICES (SATS dropped), fundamentals NOT merged: bars identical (2,632 days, same CUSIP), but FMP's SATS statements name CIK 1920406 (post-DISH registrant, 2020-2025) and ECHO's CIK 1415404 (2006-2025); merging would mix two filers' numbers for the same years | `rename_decisions.json` decision `accept_prices_skip_fundamentals` (new kind, valid for `fmp_cik_mismatch` only); table entry `fundamentals_merge: skipped` |
| 2 | LBYAV/LBTYA, PRMW/PRMB, VIAC/PARA, SVII/NUCL, RAAQ/IQMX: not renames, keep separate | `rename_decisions.json` `keep_separate` |
| 3 | Exclusions follow the verdicts: IAC moved to PPLI (PPLI holds the spliced series); dropped because the successor's series is clean and verified: IPOD (CCAQ holds only the 2025 listing), ETHM (delisted entry; DYNC continues), GRAF (TONT holds only the 2024 listing; the build cut the earlier company), SATS (delisted entry; ECHO continues), HLX (Alpaca HOS = Helix, identical 2016-2026; a later FMP warm-up serving Hornbeck under HOS is refused by the CIK check), HVII, IPCX, IPEX, NHIC (successors now in the store, bars identical) | `screener/panel_exclusions.json` (27 -> 20 entries) |
| 4 | New tickers added after their old one wherever it is listed, so the company stays in: SVRN (OP) and, by the same rule after the download, SVIA, IPXG, HUCK, VMRK, TONT, HOS, ONEN, WATR, GOW, ATLQU, VLOS, NWCL, FRNM, SKYD, STLN, TRNI, TRNZ | `tools/screener_store_universe.txt` (4,751), `_dated.txt` (6,350) |
| 5 | Successor download now (runs 4/5, store-pinned settings, prod DB keys read-only, no Alpha Vantage): 5-min store 72 symbols (271 symbol-years written, 10 refused for > 5 days without bars), daily store 59 (38 written, 19 empty OTC, 208ESC012 refused). Built per symbol (`build.build_symbol`, today's split table, read-only) into a scratch dir and verified (RTH-only bars; 5-min coverage >= 96.5 % of daily sessions; daily vs last 5-min close: the gate's selfcons rule, blocking for liquid names; no >= 20-session daily gap; no corporate action the split table did not judge; no unexplained x1.8 overnight jump; a new 5-min file must agree with the cache's existing 1d): 32 verified, 19 refused, 21 without bars. Copied 52 files the cache did not have (21 symbols 1d+5min, GTOH 1d, 9 symbols 5min only: DAY FRNM GRSD LBTYA SKHY TONT TRNI TRNZ VLOS); nothing overwritten; `split_table.json` / `build_manifest.json` unchanged (sha256 checked) | this section; scratch report `build_verify_copy.json` |

**Merge this branch at the January boundary.** The exclusion and universe edits assume the table is installed: on a cache
without one, a panel build would see IAC and the dropped entries' old tickers unexcluded and the new tickers next to their old
ones (the copied successor files carry no `build_manifest.json` / `suspensions.json` entry until the January build).

## 7. Live (design only, not built)

Detect: the daily Alpaca corporate-actions pull (`name_changes`, the same source as the table) for every symbol with an open
transaction, an expert instance universe entry or a cache file; a change dated today or earlier is a rename when the old
ticker's asset is inactive and the new one is active with the same CUSIP (else alert, no action). Act, in one DB transaction per
rename, logged as an activity: rewrite `symbol` on open `Transaction`s and their `TradingOrder`s (broker order ids unchanged;
Alpaca/IBKR report the position under the new ticker after the effective date), on expert recommendations / instruments
(`Instrument` row renamed or a new row with the old one disabled), and move the live caches (`AlpacaHistoryOHLCVProvider`
live top-up files, fmp_history) with the same merge functions as the backtest (`renames.merged_frames`,
`rename_merge_fmp.merge_payload`): one shared function, two callers. Refuse (alert, no rewrite) on a CUSIP change or an
unverifiable successor. Until built, a rename in live shows as a stale quote on the old ticker (the account price check fails).

## 8. Known gaps

- Static universes still name old tickers (not edited, `plan` checks only the screener universe files): `tools/options_universe_{full,large_cap,stage2}.txt` (EQR, PSKY, SATS) and `tools/senate_universe.txt` (BK, CDAY, FI, MMC, PEAK, SQ). After `apply` their old price files are moved out; switching an option universe to the new ticker also needs the option chains under it. Decide before the January grids.
- Market-wide congress feeds (`congress_{house,senate}_latest__ALL*`) keep the old ticker on pre-rename disclosures.
- The legacy FMP OHLCV source (`FMPOHLCVProvider`) is not merged (the table applies to the Alpaca source only).
- `historical_price_full` conflicts (BK/BNY: 9,138 dates where the two FMP payloads differ in some field) are resolved new-wins
  and counted, not inspected.
