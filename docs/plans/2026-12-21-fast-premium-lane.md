# fast_premium: a short-expiry premium-selling option lane (draft, 2026-12-21)

**OWNER DECISION 2026-12-21: 4..7 days only** (section 9). Section 3 shows the current bands; the smoke numbers of
section 5 were run on the earlier 2..7 bands and have not been repeated.

Owner request 2026-12-21. Branch `feat/fast-premium`, built on `feat/csp-roll` (bd559236, the credit-only CSP
rolls). Nothing is launched by this branch: the job is queued below, for remote227 after goal2027, inside the
option grid re-run (walk-forward, DeterministicScorer only, Alpha Vantage store, $20k, sized by risk;
`project-option-grid-rerun-walk-forward-ds-only`).

## 1. The trader pattern

The model is a TastyTrade trader who sells out-of-the-money puts and calls on volatile large caps (MU, NVDA,
AMD, PLTR, DELL, SNDK, INTC, AAPL, AMZN, SPY, QQQ):

- Mostly 1-3 days to expiry, some around 25 days.
- Credit of $0.17-$2.44 a contract.
- Bought back at $0.01-$0.03, so 95-99 % of the credit is kept.
- When a short strike is tested, it is rolled out (later expiry) or up (higher strike) for a net credit.

## 2. What was built

| Piece | Where |
|---|---|
| Style `fast_premium` (status `draft`), with a full `note` covering the bands and limits | `tools/option_styles.stage2.json` |
| Optional DTE decode keys `option_dte_half_width` / `option_dte_floor` (absent: today's rule, byte for byte) | `testplatform/backend/app/services/strategy_param_space.py` `_apply_option_dte`; launcher validation `_style_check_dte_shape` |
| Engine probe of 0..3 DTE short puts on the daily clock | `testplatform/backend/tests/backtest/test_short_tenor_engine.py` |
| Decode equality for every existing style, and tests of the new keys and their refusals | `testplatform/backend/tests/test_option_dte_half_width.py` |
| Style tests: definition, gene space, windows, first-check bands, authored genome, job script, walk-forward driver, `--seed-check-only` | `testplatform/backend/tests/test_option_style_fast_premium.py` |
| Gene-to-artefact audit: honours the new keys; adds a per-gene fourth base for narrow bands shared by several genes | `testplatform/backend/tests/test_gene_to_artefact_audit.py` |
| Smoke backtest script (not collected by pytest) | `test_files/fast_premium_smoke.py` |

The style is NOT added to `tools/grid_option_small_accounts.sh`. That chain's style list is pinned by
`test_every_style_the_chain_names_is_defined_in_the_styles_file`, and nothing launches it automatically.

## 3. The style

Members are tried in precedence order. The first rule that passes wins, and an underlying holds one structure
at a time.

1. **O_CSP**: the short put, cash secured. The CSP rolls are searchable genes: out (a later expiry, for a
   strict credit) and up (same expiry, higher strike).
2. **O_BULLPS**: the put credit vertical, with defined risk.
3. **O_BEARCS**: the call side. It must have defined risk, because Alpaca live is options level 3 (no naked
   calls). The catalogue has a bear call credit vertical, so O_IC is not used.

| Gene / setting | Band (authored) | Why |
|---|---|---|
| DTE centre `entry:<m>-entry:a0:option_dte` | 4..5 step 1 (5) | Half-width 2, floor 4: the windows are 4..6 and 4..7 |
| take-profit `cond:<m>-tp:value`, MANDATORY | 70..95 step 5 (80) | % of the credit kept; 95-99 % in practice means holding to settlement (section 4) |
| premium loss stop `cond:<m>-sl:value`, MANDATORY | -400..-100 step 50 (-200) | A loss of 1x-4x the credit. Wide, because the style rolls instead of stopping |
| DTE exit `cond:<m>-dte:value`, toggle | -1..0 step 1 (0) | 0 = close on the bar before the expiry day; -1 = never (only the expiry bar, where nothing fills). The CSP out roll reads the same gene |
| time exit `cond:<m>-td:value`, toggle | 3..7 step 1 (5) | Above a fresh entry's age at its first check (at most 3 over a weekend) |
| CSP up-roll life floor `cond:o_csp-roll_up_dte:value` | 4..6 step 1 (4) | The up roll keeps the expiry inside the entry's box, whose floor is 4 |
| other CSP roll genes | as in the CSP design | roll delta 0.40..1.10, captured 30..80, count 0..2, minimum credit 5..50 % |
| strike method | percent_otm / delta 0.05..0.50 | Covers the trader's ~0.05..0.30 delta. Style overrides cannot move strike bands |
| CSP sizing | 5..100 step 5 (20) | A $100 strike needs 50 % of a $20k book |
| structure_share | 10..60 step 10 | Per member |
| risk | premium_stop's block | `undefined_risk_max_pct` fixed 100 (a CSP counts as undefined risk); `max_concurrent_structures` fixed 20; `max_deployment_pct` searched 30..100 |
| universe | large-cap screener with the wheel screener genes (`volatility_1m` sort) | No price cap; $20k initial capital plus a $20k equity cap |

No exit band can close a fresh entry on its first check. A DTE-4 entry's first managed bar reads DTE 3 and
age 1 to 3 days, which every band clears (`test_no_exit_band_can_close_a_fresh_entry_on_its_first_check`).

## 4. What the backtest can represent (measured, not assumed)

### The daily clock at 0..3 DTE

Pinned end to end by `test_short_tenor_engine.py`, under `next_bar_open`, the fill model of every option grid.

- **When things happen.** The decision on bar D stages a DAY limit. That limit fills at the NEXT session's
  option print or not at all. A close decided on bar X fills at X+1. Expiry settles at the expiry bar's close,
  after the manage pass, so a close decided on the expiry bar cannot fill.
- **How DTE is counted.** DTE is counted from the decision label N(D), the session the order fills in. It is
  not counted from the bar that decided.

What each tenor can do:

| DTE | Result |
|---|---|
| 0 | Refused by the credit entry's return-on-collateral gate (0 days cannot be annualised) |
| 1 | Fills, but is always held to settlement. On the Alpha Vantage store (open = close = the day's last print) the first managed bar's mark is the fill premium. The next bar is the expiry bar, where a close cannot fill |
| 2 or more | The first tenor where the take-profit and the loss stop can act: decided on the bar before the expiry day, filled at the expiry day's print |
| assignment | An ITM short-tenor put is assigned correctly |

**The clock's own floor is therefore 2** (the style's is 4 since the owner decision). The DTE floor is not broken, but the lane is biased by what the daily clock can
represent:

- **Expiry calendar.** Every name had only Friday expiries in 2024. A Thursday fill finds none: 1 is under the
  floor and 8 is above every window. A Friday fill finds only the 3..7 window's 7. So two decision days in five
  find an empty chain (smoke: 111 "Empty option chain" refusals).
- **Fill trap (adverse selection).** The entry is a SELL limit at the decision bar's premium, less part of the
  half-spread. It fills only if the next day's print has not decayed below it. At 2..7 days, overnight theta is
  tens of percent, so the entries that do fill lean toward days the premium ROSE, that is, days the stock moved
  toward the strike (smoke: 4 of 24 submitted entries filled).
- **The intraday path is invisible.** The trader's intraday buy-back at $0.01-$0.03 and intraday rolls cannot
  happen: one print per day, and none on the expiry day for a close.

### Pricing

- The `pow-2026-09-22` model charges every fill the decision bar's real Alpha Vantage half-spread. A $0.20 put
  quoted 0.15/0.25 pays 0.05 a side, which is 25 % of the credit each way. At these premiums the spread model
  decides most of the result. The pessimistic job below re-prices with the legacy model.
- The selector refuses any contract under $0.10 (`_MIN_TRADEABLE_PREMIUM`), so far-OTM strikes are mostly
  unavailable at this tenor. This floor also applies to a vertical's protective leg.

### Verticals

- **Strikes.** The verticals take ONE strike target. The selector picks the contract nearest the target, then
  the nearest remaining one, and the short leg is whichever is nearer the money. Combined with the $0.10 floor,
  the short leg can sit a strike inside the target. Smoke, 2024-09-03: a SNAP bear call aimed at delta 0.20
  sold the 8.5 call at delta 0.83.
- **Sizing.** Risk-based sizing on a low-priced name with $0.50 strikes asks for tens of contracts, and
  `max_notional_leverage` (at most 5x) refuses most of them (smoke: 99 refusals).

### Precedence and signals

- An O_CSP refused at EXECUTE time does not fall through to O_BULLPS on that bar. Example: a $250 stock, whose
  strike x 100 exceeds the per-instrument budget.
- O_BEARCS enters on the expert's bearish reading by default, which DeterministicScorer rarely gives (SELL was
  2.3 % of stage-1 signals). The gate's mode gene (off/below/above) is searchable.

### Universe and live

- **Universe.** The universe file `tools/options_universe_stage2.txt` has MU, NVDA, AMD, PLTR, DELL, SNDK, INTC
  and AMZN. It lacks AAPL, and no ETF is covered: the SPY and QQQ chains are not downloaded.
- **Live.** Only the Alpaca adapter (level 3) can trade this lane. The TastyTrade adapter has no option
  trading, and naked calls are not available live.

### KNOWN BT/LIVE ASYMMETRY (owner decision pending)

This must be accepted by the owner before any live deploy of a fast_premium genome.

- **The DTE floor of 2 is a daily-clock artefact.** So is the hold-to-settlement at DTE 0 and DTE 1: the
  backtest refuses DTE 0 and can never close a DTE 1 position, because it has one print a day and none after
  the expiry-day decision.
- **Live exits can act earlier.** A live instance runs intraday. It could take profit or stop out a position on
  DTE 1 or on the expiry day itself, which the backtest never does. Live exits would therefore differ from
  every backtested trade that reached its last two days.
- **The entry fill is backtest-side selection.** In the backtest the entry is a sell limit at the decision
  day's premium, filled at the next day's print. It fills mostly when the premium rose (the stock moved toward
  the strike). A live limit placed during the session sees a different price path and fills on different days.
  The backtest's 4-in-24 fill rate and its tilt toward adverse days are not what live would do.

These are code paths that differ between BT and live by construction (`feedback-bt-live-100pct-identical`).
They are listed here so that the owner decides on them, not so that they pass silently.

## 5. Smoke backtest (2024-09-03 .. 2024-10-31, daily clock, AV store, DeterministicScorer, $20k + cap)

`test_files/fast_premium_smoke.py` runs the job's own backtest block (built by `ba2-test optimize` with the GA
stubbed) on a static universe and a private cache copy.

- **Authored genome, 16 names: 0 trades.** The authored entry gates (confidence > 50, IV rank > 60, and so on)
  admitted nothing in this window. Searching them is the GA's job.
- **"Loose" variant:** entry gates off, strikes at delta 0.20, CSP sizing 60, both CSP rolls on, same 16 names
  (MU NVDA AMD INTC DELL PLTR SOFI HOOD UBER RIVN F SNAP MARA SMCI AAL CCL):

| | pow-2026-09-22 | legacy-pct 20 % / $0.05 (pessimistic) |
|---|---|---|
| total return | +3.52 % | +3.06 % |
| max drawdown | -1.14 % | -1.14 % |
| entries submitted / filled | 24 / 4 (16 CSP, 8 bear call) | same |
| DAY limits expired unfilled | 29 entry SELL, 12 BUY | same |
| refused at creation | 111 empty chain, 99 sleeve rails (leverage/deployment), 27 CSP budget | same |
| entry DTE (from the decision label) | 2, 2, 3, 4 (structures) | same |
| how positions ended | 2 take-profit (PLTR CSP, +$104.6); 2 bear-call spreads settled at expiry with assignment/exercise (net about +$190) | take-profit +$86.6 |

Three names (PLTR, SNAP, SOFI) add a DTE exit firing on the bar before expiry (PLTR CSP, +$11.8). These
figures exercise the mechanics only. They are not a performance estimate: 4 structures over 2 months.

## 6. Job commands (QUEUED, not launched; remote227 after goal2027, owner go required)

Dry run first (add `--dry-run`). The recipe is pinned by `tools/option_style_job.sh`: DeterministicScorer,
2020-2025, daily clock, $20k + `--equity-cap 20000`, `pow-2026-09-22`, fitness `option_car_target_soft30`,
large-cap screener with the wheel genes, and iv-v1 gates on the AV store. The cell name is
`optwf-DeterministicScorer-O_STYLE-fast_premium-fp1-optalphavantage-whl-iv-d<digest>`.

```bash
# Phase A, as the other option cells:
# OPTION_HISTORY_SOURCE=alphavantage bash tools/option_style_job.sh fast_premium fp1 none --estimates-source fmp \
#   --walk-forward --wf-defer-last-test --wf-data-end 2025-12-31 \
#   --wf-top-n 3 --wf-report-dir $BA2_HOME/reports/option_style_wf \
#   --pass-min-oos-return 0 --pass-max-dd-mult 2.5 --pass-max-oos-dd 35 --pass-min-folds 2

# The same cell under the PESSIMISTIC spread model. The overrides come after the recipe's
# --option-spread-model pow-2026-09-22, and argparse keeps the last value. The recipe differs, so the
# digest and cell differ too:
# OPTION_HISTORY_SOURCE=alphavantage bash tools/option_style_job.sh fast_premium fp1pess none --estimates-source fmp \
#   --option-spread-model legacy-pct --option-spread-pct 20 --option-spread-min-tick 0.05 \
#   --walk-forward --wf-defer-last-test --wf-data-end 2025-12-31 \
#   --wf-top-n 3 --wf-report-dir $BA2_HOME/reports/option_style_wf \
#   --pass-min-oos-return 0 --pass-max-dd-mult 2.5 --pass-max-oos-dd 35 --pass-min-folds 2
```

- **Phase B** (January 2027): the same commands without `--wf-data-end 2025-12-31`, with the 2026 data
  (see `2026-11-02-goal2027-two-phase-walk-forward.md`).
- **Plain job** (needs a real seed bundle; `--seed-check-only` validates one without writing):
  `bash tools/option_style_job.sh fast_premium fp1 <bundle.json> --estimates-source fmp [--seed-check-only]`.
- **Seeds.** Walk-forward folds are unseeded: any bundle other than `none` is refused.

## 7. Versions owed at the merge (goal2027 boundary; not bumped on this branch)

- **`TEST_APP_VERSION`** (`testplatform/version.py`): +1. `testplatform/` changed: the launcher validation and
  the `_apply_option_dte` decode. Workers must run the decode with the new keys, or they would decode
  fast_premium windows by the old rule.
- **Packages: none.** No code under `packages/` changed, so there is no `PACKAGE_VERSION` bump and no
  `REQUIRED_PACKAGE_VERSIONS` raise. `tools/check_package_versions.py` should pass.
- **Merge order.** `feat/csp-roll` first (it carries its own bumps), then this branch.
- **Effect on existing results.** For every existing style the decode is unchanged, proven by
  `test_every_existing_style_decodes_its_dte_windows_exactly_as_before`.

## 8. Owner decisions

0. **The BT/live asymmetry in section 4 ("KNOWN BT/LIVE ASYMMETRY").** It must be accepted before any live
   deploy.

1. **Fill model.** `next_bar_open` selects adverse fills at 2..7 DTE (4 of 24 filled in the smoke). Accept, or
   study a later-print entry?
2. **Vertical legs.** With one strike target and the $0.10 floor, the short leg can land inside the target, and
   the leverage rail refuses most verticals on low-priced names. Options: give the verticals a per-leg target
   (`{"long": .., "short": ..}` is supported by `_spread_params` but no gene emits it), or accept.
3. **CSP precedence.** An unaffordable CSP blocks O_BULLPS on that bar. Keep the order, or put O_BULLPS first?
4. **Strike bands.** The percent bands (CSP 5..20, verticals 4..16) are wide for 2..7 days. Narrowing them needs
   a launcher change, because style overrides cannot move strike bands.
5. **Universe.** AAPL is not in the stage-2 universe file. SPY/QQQ chains are not downloaded, but Alpha Vantage serves both
   (probed 2026-12-21: SPY 2020-03-16, 2024-04-12, 2026-11-30; QQQ 2020-03-16, 2026-11-30), no ThetaData plan needed.
6. **`opt_dte` -1.** It means "no DTE exit" (it fires only on the expiry bar, where nothing fills). Keep that,
   or replace it with the toggle alone?
7. **Status.** The style is `draft` (informational: the launcher accepts candidate, draft and approved alike). Promote it to `approved` when signed off.

## 9. Entry-rule study (2026-12-21, answers owner decision 1)

`test_files/fast_premium_entry_study.py <SYM,SYM,..> es_<n>.parquet`, then `fast_premium_entry_study_report.py` in the same
folder. 49 names, 2020-2025, Alpha Vantage quotes, short put nearest delta -0.20, decided on session D, sold at the bid,
held to settlement. No stop, no roll, no take-profit, no commission, survivors only (names chosen today).

| Volatile names (25), 2..7 DTE | fills | mean $ per contract | win | worst (% of strike) |
|---|---|---|---|---|
| current rule: limit at D's bid, next session | 33 % | +3.9 | 74 % | -28 |
| always sell at the next session's bid | 99 % | +1.3 | 84 % | -39 |
| limit adjusted for one day of theta | 54 % | -1.5 | 78 % | -38 |
| sell at D's close | 100 % | +5.4 | 83 % | -41 |

- The current rule's fills do follow a fall in the stock (-3.7 % that day), but they are NOT worse trades: the higher premium
  pays for it. No alternative that a backtest can apply next session beats it. Keep the rule.
- Tenor matters more than the fill rule. Current rule on the volatile names: 2-3 DTE -$16.7 per contract, 4-7 DTE +$25.4.
- The edge is thin: 1 to 4 % of the premium sold is kept after the losses, 2022 is negative under every rule tabulated by year.
