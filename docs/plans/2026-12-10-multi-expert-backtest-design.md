# Multi-expert backtest: design

Date: 2026-12-10. Status: design agreed with the owner, not built.

## Goal

Replay a deployment: several experts sharing ONE account, each with its live share of the account
(`virtual_equity_pct`), its reserve (`overalloc_min_res_pct`) and its priority, so the result shows what
the account would have done, including the experts' competition for cash and symbols. A later share
optimizer (GA over the members' fractions) can sit on top; it is out of scope here.

Members in v1: stock experts and option experts. The portfolio allocator is out of scope.

## Starting point (2026-12-10, dev 5acba38f)

- Live: an expert's slice is `virtual_equity_pct` x account figure (`MarketExpertInterface._virtual_share`,
  `packages/common/ba2_common/core/interfaces/MarketExpertInterface.py:1939`). Available balance =
  slice - the expert's capital in use (WAITING/OPENED/CLOSING transactions), clamped to the broker's
  buying power, minus the other experts' unspent reserve (`overalloc_reserved_by_others`, `:500`), and
  clamped to the margin exposure headroom (`_available_balance_breakdown`, `:2069`). The per-instrument cap
  is a share of the slice (`ba2_common/core/per_instrument_cap.py`).
- Live order: experts due at the same time run as one cohort in descending `priority`; a lower-priority
  expert waits for higher ones on the same account, entry before manage
  (`ba2_trade_platform/core/ExpertPriority.py`, `JobManager._execute_scheduled_group`).
- Option rails (`max_deployment_pct` etc.) measure the WHOLE account, not the slice
  (`OptionRiskManagement.py:1160-1200`). Owner decision: reproduce this as-is in the backtest.
- Backtest: `DailyBacktestEngine` (`testplatform/backend/app/services/backtest/daily_engine.py:533`)
  already loops over an `experts` list on one `BacktestAccount`, but every seeded instance gets
  `virtual_equity_pct = 100` and the default priority (`backtest_db.seed_expert_instance`), entry/exit rules
  and the buy tree are run-level (shared by all experts), the wash-trade gate is disabled
  (`backtest_account.py:3275`), and experts run in list order. The 2026-06-15 interface spec ruled
  multi-expert runs out ("decided single-expert").

## Approach

One engine, one shared account. Rejected alternatives:

- Run each member alone at its slice and add the curves: cheap, but it skips cash competition, priority,
  same-symbol netting and shared margin, the things the replay exists to show. Kept only as a
  diagnostic (the standalone sum; see Output).
- Record each member's orders separately, then re-fill them on one account: more complex, and wrong
  whenever one member's sizing depends on cash another member already used.

## Components

1. **Run spec** (`multi_expert` config): `start`, `end`, `initial_cash`, `margin_factor`, `members[]`.
   A member: `source` (`{live: {db, instance_id}}` or `{backtest: {id}}`), `virtual_equity_pct`,
   `overalloc_min_res_pct`, `priority`, optional `label`. Shares may total more than 100 %; the spec
   reports the total and whether it is over-subscribed.
2. **Member resolver**: turns each source into one frozen member (expert class, settings, entry/exit
   rules, buy tree, schedule, risk-manager mode, data needs).
   - A live instance is read from that trade DB, read-only, with its CURRENT settings.
   - A stored backtest row is rebuilt through the existing re-run path, so stored row pins still beat
     the genome (see `reference-stored-backtest-row-pins-beat-the-genome`).
   - A member that cannot be rebuilt exactly (unknown class, missing ruleset, unreadable settings)
     refuses the run.
3. **Seeding**: every member becomes its own seeded `ExpertInstance` on the one backtest account, with its
   share, reserve, priority and `enabled=True`. The live functions (`_virtual_share`,
   `overalloc_reserved_by_others`, the per-instrument cap) then work unchanged; there is no backtest
   branch.
4. **Engine**: per-member entry/exit rules and buy tree. On each bar, members run in descending priority
   (ties by instance id; check the live tie-break and match it), entry before manage, sequentially, so
   the cash one member uses is visible to the next, as live. Schedules stay per member.
5. **Data preparation**: the union of every member's needs (symbols, market-condition manifests,
   estimates source, OHLCV source), pre-warmed once. Members that need different data sources (e.g. FMP vs
   Alpaca history, or different estimates sources) refuse the run.
6. **Output**:
   - Combined equity curve, drawdown, CAR, profit.
   - Per member: P&L, trades, average and peak capital in use.
   - Conflict log: every entry shrunk or refused by the shared cash, the buying power or another
     member's reserve (with reason and member), symbols held by two members, margin events.
   - Standalone sum: each member run alone at its slice, curves added. The gap to the combined result is
     the cost (or benefit) of the members interacting.

## Parity with live

- **No equity cap**: as live, slices are a percent of the real, compounding account equity; per-member
  curves are attribution only.
- **Wash-trade gate ON** when there is more than one member: one member may sell a symbol while another
  has a buy working. Apply live's rule (OCO bracket when the order has a TP/SL, else
  `WASHTRADE_LOCKED` and retry; `docs/WASHTRADE-LOCK.md`).
- **Shared symbols**: one position per symbol, each member's own transactions, each member's own TP/SL
  against its own quantity. FIRST implementation task: a test proving that one member's exit never
  sells another member's shares; fix the engine before anything else if it fails.
- **Option rails** measure the whole account (live behaviour, owner decision 2026-12-10).
- **Reserve** (`overalloc_min_res_pct`): a percent of the account, capped at the member's own share; it
  binds only when the shares total more than 100 %.

## Failure handling

- Refuse to start on: a member that cannot be rebuilt, a data source mismatch, a share or reserve outside
  0..100.
- Log every shrunk or refused entry with its reason and member; nothing is dropped silently.
- A data or cache error in any member aborts the whole run (one crippled member distorts the shared
  account), as single-expert runs do.
- The report states that live members run with today's settings for the whole window, and that option
  rails measure the whole account.

## GA performance and results must not change

- Everything new runs only when a run has more than one member. A one-member run takes today's path:
  run-level rules, wash-trade gate off, no priority sort, no extra DB reads per bar
  (`overalloc_reserved_by_others` already returns 0.0 early with no reserving expert).
- **Same results**: a golden test runs fixed single-expert backtests (a stock expert, FactorRanker, an
  option strategy) before and after and requires identical trades and curves; the existing flag-off
  golden-name tests stay green.
- **Same speed**: a timing benchmark on a standard single-expert GA trial batch stays within noise
  (about +-2 %); the figures go in the PR.
- **Versions**: with the golden test unchanged, package minimums are NOT raised (workers do not re-sync,
  running grids are undisturbed). If a shared fix does change results, raise the minimum only at a grid
  boundary (CLAUDE.md boundary checklist).

## Testing the new path

- Two members: correct slices; the higher-priority member uses the cash first; the reserve holds money
  back when shares total more than 100 %; a refused entry is logged with its reason.
- Shared symbol: two members hold one symbol, one exits; the other's shares and orders are untouched;
  the wash-trade gate behaves as live.
- Resolver: a live instance and a stored backtest row rebuild to the settings and rules they show today;
  broken sources are refused.
- Parity: a one-member multi-expert run equals the plain single-expert run exactly.
- Standalone sum: members that never interact give a combined result equal to the sum of their solo runs.

## Where it runs

First a CLI (`ba2-test multi-expert run --spec spec.json`) writing a report file; then a backtest type in
the test platform UI. It never runs inside the GA.

## Out of scope (v1)

Share optimization (GA over the fractions), the portfolio allocator as a member, settings history for
live members (settings are frozen at today's values), a fix of the account-wide option rails.
