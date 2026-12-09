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
(SHOE_1d from 2016, identical to SCVL_1d up to 2026-06-11). Of the 62 verified renames, **9 are in today's universe files and
panel twice** (ETHM/DYNC, IAC/PPLI, IPOD/CCAQ, ODV/OGG, SCVL/SHOE, STSS/SKYA, VACH/VRXA, VBIX/QXL, VSCO/VSXY; SATS/ECHO too,
refused below). For BK/BNY, MMC/MRSH, SQ/XYZ, PSTG/P, FI/FISV the universe already lists only the new ticker: prices are
fine, but fundamentals warmed under the old ticker are not seen. **GOLD/B is not a rename pair**: Barrick GOLD -> B
(2025-05-09), then Gold.com AMRK -> GOLD (2025-12-02); today's GOLD file is Gold.com (overlap ratio wanders 0.2..2.5).
OP is in the universe files without its new ticker SVRN.

## 2. The rename table

**Candidates** = the split-table step's `_meta/rename_successors.csv` (a store symbol whose last real daily bar is <= 15 days
before an Alpaca `name_changes` action of it; `new` = the chain's final ticker). The chain links and CUSIPs are re-read from the
pinned corporate actions of the daily store. FMP's symbol-change list is NOT an input (no CUSIPs; Alpaca's actions are pinned).

**Verdicts** (module docstring of `renames.py`; every refusal carries its reason). The old bars are first *normalized*: the split
table maps each split / spin-off to the last ticker whose bars cover its date, so the old file can lack events the new one applies
(AGAE/AIFA 1:6, OP/SVRN 1:20, NCR/VYX the NATL spin-off, IAC/PPLI); prices x F_old/F_new, volume x S_new/S_old.

| Verdict | Rule | Effect |
|---|---|---|
| `duplicate` | common bars identical after normalization (Open/Close within 1e-6; High/Low too except days in `bar_repairs.csv`; 5-minute High/Low: <= 1 in 10,000 bars may differ, recorded), new covers every old bar from its first day | old dropped, new files unchanged |
| `merge_prepend` | as duplicate, old starts earlier, new series not cut on purpose (break / reused drop) | rebased old bars prepended to new |
| `concat` | no common bar, <= 3 sessions between, same CUSIP on every link, seam Open/Close within 15 % | rebased old bars + new bars |
| `otc_destination` | successor has no bars and an OTC/bankruptcy form (5 letters ending F/Y/Q, or not alphabetic) | a delisting, nothing merged |
| refused | `successor_missing`, `successor_5min_missing`, `chain_cusip_break`, `successor_collision`, `no_overlap_gap`, `cusip_changed_no_overlap`, `seam_jump`, `coverage_gap`, `overlap_mismatch(_5min)`, `fmp_cik_mismatch`, `fmp_unknown_namespace`, `fmp_merge_refused` | both tickers stay separate; `apply` needs a REVIEWED `rename_decisions.json` entry per refusal |

A CUSIP change does not block a `duplicate`: identical bars under both tickers prove Alpaca serves one series (11 accepted pairs
changed CUSIP, all SPAC mergers / redomiciliations: CEPT, DRQ, EKSO, FLT, HHC, LITM, LOKV, MOGO, ODV, SVAC, VACH).

**Scratch run 2026-12-09** (read-only, `tools/merge_renames.py plan`): 137 candidates.

| Verdict | n | Pairs |
|---|---|---|
| duplicate | 61 | incl. SCVL/SHOE (2,625 days + 138,423 5-min bars identical), BK/BNY, SQ/XYZ, MMC/MRSH, PSTG/P, FI/FISV, IAC/PPLI |
| merge_prepend | 1 | USEG/BSIN (+118 daily bars 2016-01..06) |
| otc_destination | 21 | ABB->ABBNY, LESL->LESLQ, CONN->208ESC012, ... |
| successor_missing | 38 | DOMO->HUCK, EQR->VMRK, HLX->HOS, BBBY->NXH, ...: download runs 4/5 were not run after the 2026-11-04 split table |
| successor_5min_missing | 10 | CDAY->DAY, GRAF->TONT, ...: daily bars identical (GRAF/TONT 407 days), new has no 5-minute file (run 4) |
| overlap_mismatch | 3 | LBYAV/LBTYA (when-issued), PRMW/PRMB (merger), VIAC/PARA (reused PARA) |
| no_overlap_gap / cusip_changed_no_overlap | 1 / 1 | SVII->NUCL (86 sessions), RAAQ->IQMX (SPAC, adjacent) |
| fmp_cik_mismatch | 1 | SATS/ECHO: bars identical, FMP CIK 1920406 vs 1415404 |

The known traps behave: GRAF and IPOD's earlier companies are already cut by the build's reused-ticker rule (files start
2024-08-16 / 2025-06-12); IAC/PPLI verifies as one series, so the reviewed IAC exclusion (spliced 2020-07-01) must move to PPLI;
SVII/NUCL refused; the OTC moves are delistings; HLX/HOS cannot be judged until HOS is downloaded (and FMP's HOS is Hornbeck: the
CIK check refuses it if FMP still serves Hornbeck's statements).

## 3. Where the merge happens

| Data family | Where | Rule |
|---|---|---|
| Alpaca 1d / 5min (`AlpacaHistoryOHLCVProvider/<SYM>_{1d,5min}.parquet`) | `merge_renames.py apply`, after `build` | new file kept (duplicate) or rebuilt (prepend/concat); old files moved to `_meta/renamed_out/<run_id>/` |
| Splits / spin-offs | split table (unchanged) | events already map to the new ticker; old bars are rebased onto it |
| FMP fundamentals (`fmp_history/<ns>__<SYM>.json`: statements, estimates, grades, price targets, past earnings, insider, congress per-symbol trades, historical prices, `mc_stock_split/dividend`) | apply | union per key, new wins, conflicts counted; old records only inside the dates the old ticker named this company (GRAF before 2024-08-16 dropped; FI before 2023-06-07 = Frank's International dropped); `symbol` rewritten; a CIK mismatch refuses the pair |
| Alpha Vantage `av_eps_consensus` | apply | same, keyed `(date, horizon)` / `fiscalDateEnding` |
| Screener fundamentals (`screener_fundamentals/{shares,float,market_cap}/<SYM>.parquet`, `splits/<SYM>.json`) | apply | union by date, new wins; SHOE gains SCVL's 1,700 market-cap and 1,755 float rows |
| Universe files | not rewritten | `merge_renames.py plan` reports old tickers they list; the metric store and panel drop them |
| Metric store | `build_store` (alpaca, exact universe) | drops old tickers of the installed table; manifest `universe.rename_table`, `renamed_dropped` |
| Daily panel | `build_daily_panel` (alpaca) | drops them, refuses a `panel_exclusions.json` entry naming one, fingerprint includes the table sha256; manifest `rename_table`, `renamed_dropped` |
| Gate certificate | `verify` | certifies `rename_table_sha256`; a table installed after the gate invalidates it |
| Market-condition manifests | rebuilt over the universe file | no code change (no old tickers in the rebuilt universe) |

Scratch numbers: 274 overlay files: 1 OHLCV file (BSIN_1d), 221 fmp_history files (45,823 records added), 27 screener
fundamentals files; 95 old OHLCV files to move out.

## 4. The universe on each date

For an accepted rename the backtest universe holds ONLY the new ticker on every date, before and after the rename, with the
merged history (a 2020 backtest trades Block as XYZ). The old ticker is in no universe. A refused pair stays as today: two
tickers, the old one ending at the rename like a delisting (closed at its last close, no re-entry). A universe listing the old
ticker without the new one loses the company (reported by `plan`: OP must be replaced by SVRN).

## 5. Identities that change in January

Everything downstream of the Alpaca cache: the gate certificate (rename table sha), the metric store (`renamed_dropped`, symbols
sha), the daily panel fingerprint (symbols, file stats, rename table), the market-condition manifest digests (universe and the
merged files), the allow-stale list (old tickers drop out), and `panel_exclusions.json` (bytes are in the panel fingerprint).
Existing caches are untouched until `apply`: without a table the panel fingerprint and every build are byte-identical to
today's (no BUILD_REV bump). Workers receive the merged files and the table with `cache push`. The metric store is built
month by month and skips months it has: after `apply`, build into a NEW store directory (an extended old store keeps the old
tickers in its earlier months; the panel drops them anyway, the store's own rows would not).

January order (REPRODUCE-BACKTESTS 4.0): download (runs 4/5 fetch the 38 missing successors and 10 missing 5-minute successors)
-> split-table -> ipo-dates -> build -> **all FMP / AV / screener-fundamentals warm-ups** -> `merge_renames.py plan --out X`
(fix every `REVIEW` line, review the refusals into `rename_decisions.json`) -> `apply --overlay X` -> verify (gate) ->
metric store + panel -> market conditions -> `merge_renames.py check` before each grid. A warm-up after `apply` can overwrite a
merged file (the vendor refetch has only the new ticker): `check` fails, re-run plan + apply.

## 6. What `apply` will need from the owner (current data)

- `panel_exclusions.json`: IAC -> PPLI (spliced; PPLI holds the same series), IPOD (exclude) and ETHM (delisted) name old
  tickers -> move or drop (the panel refuses until done). After the January download GRAF (exclude) joins this list; SATS
  (delisted) too if SATS/ECHO is accepted.
- The 6 standing refusals in `rename_decisions.json` (proposed, `pending owner review`): LBYAV, PRMW, VIAC, SVII, RAAQ, SATS.
- OP -> SVRN in the universe files.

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

- Market-wide congress feeds (`congress_{house,senate}_latest__ALL*`) keep the old ticker on pre-rename disclosures.
- The legacy FMP OHLCV source (`FMPOHLCVProvider`) is not merged (the table applies to the Alpaca source only).
- `historical_price_full` conflicts (BK/BNY: 9,138 dates where the two FMP payloads differ in some field) are resolved new-wins
  and counted, not inspected.
