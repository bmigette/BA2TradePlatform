# Multi-expert backtest (`ba2-test multi-expert run`)

Replays a deployment: several experts trade ONE backtest account, each with its live share
(`virtual_equity_pct`), reserve (`overalloc_min_res_pct`) and priority. Members compete for the same cash
and buying power, run in priority order on every bar, and can hold the same symbol. The run never touches the
GA. Design: [plans/2026-12-10-multi-expert-backtest-design.md](plans/2026-12-10-multi-expert-backtest-design.md).

```
ba2-test multi-expert run --spec spec.json --out report.json
```

The command runs the combined account, then each member ALONE on the full initial cash at its slice (the
standalone sum). A three-member spec therefore costs four backtests. Relative paths are resolved against the
directory you run from. Exit codes: 0 means the report was written; 2 means the spec was refused (the reason
is printed on stderr after `REFUSED:` and no report is written). Any other error aborts the run with a
traceback.

## Spec

```json
{
  "start": "2025-03-01",
  "end": "2025-06-30",
  "initial_cash": 1000.0,
  "margin_factor": 1.0,
  "run": {
    "execution_interval": "5min",
    "ohlcv_history_source": "alpaca",
    "estimates_source": "alphavantage",
    "subtype": "daily_expert",
    "stress_spread_bps": 13.5,
    "account_settings": {"commission_per_trade": 0.1, "slippage_bps": 0.0, "spread_bps": 9.0,
                         "short_borrow_rate_pa": 0.005, "option_spread_model": "pow-2026-09-22",
                         "fill_model": "next_bar_open", "hold_assigned_stock": false},
    "seed": 42
  },
  "members": [
    {"label": "DS live", "source": {"live": {"db": "C:/Users/me/Documents/ba2/trade/db.sqlite", "instance_id": 7}},
     "virtual_equity_pct": 50, "overalloc_min_res_pct": 10, "priority": 2},
    {"label": "ICB TOP4", "source": {"backtest": {"id": 2191}},
     "virtual_equity_pct": 50, "overalloc_min_res_pct": 0, "priority": 1}
  ]
}
```

- **`source`**: `{"live": {"db", "instance_id"}}` reads an expert instance from a live trade DB through a
  read-only snapshot copy (credentials are dropped). `{"backtest": {"id"}}` rebuilds a stored row of the test
  platform DB through the re-run path, so the row's stored pins apply.
- **`run`**: the data and account settings every member runs on. Live members carry none of these; every
  stored-row member must equal the block. The keys it compares: `execution_interval`,
  `ohlcv_history_source`, `estimates_source`, `subtype`, `stress_spread_bps`, `intraday_basis_exclusions`,
  `account_settings` (all but `starting_cash`), and for option members the option data keys
  (`options_cache_db`, `options_store`, `options_parquet_root`, `options_risk_free_rate`). Copy the values
  from a member row's rebuilt config. Omit `equity_cap`: the run has none.
- **Live screener members** are replayed on the canonical local metric store and this machine's newest
  daily panel unless the run block names `screener_store` / `screener_panel`.
- Shares may total more than 100 %; the report states the total and `oversubscribed`. The reserve binds
  only then.

## Refusals you will meet

- **`margin_factor` other than 1.0**: the backtest account is unlevered. To model a levered live account,
  set `initial_cash` to its equity times the factor.
- **A key differs from the run block**, e.g. `subtype is 'daily_expert', the run's is None`,
  `stress_spread_bps is 25.5, the run's is 0.0`, or `account settings differ from the run's on
  ['equity_cap']`. Add or correct the key in `run`; members on different data sources cannot share one
  account.
- **Stored rows**: a standalone row (not from an optimization) re-run on a window other than its own; a row
  with more than one expert; a config that still carries `_ga_trial`; an unsupported expert class; an
  empty universe.
- **Live instances**: no such DB or instance; unreadable settings; a missing or unreadable ruleset; a classic
  expert with no enter ruleset; entries disabled (`allow_automated_trade_opening` off);
  `instrument_selection_method` `dynamic` (AI picks) or `expert` (the class picks its own symbols live); a
  screener other than FMP; a metric store with no scan on or before the window start.
- **Option members** without the option data keys in the run block.
- **A source listed twice**, or a share/reserve outside 0..100, or a priority that is not a positive integer.

## Report

`spec`, `combined` (total return, max drawdown, CAR, profit, final equity, trades, equity curve), `members`
(P&L, trades, average and peak capital in use, share, reserve, priority), `conflicts` (every entry shrunk or
refused by shared cash, buying power or another member's reserve), `shared_symbols`, `margin_events`,
`reconciliation`, `standalone` (each solo run, their date-by-date `sum`, and `gap` = combined minus sum) and
`notes`.

## Caveats (also stated in every report's `notes`)

- Live members run with TODAY's settings for the whole window; there is no settings history.
- Option rails (`max_deployment_pct`, ...) measure the WHOLE account, not a member's slice (live behaviour).
- Equal priorities: live processes them concurrently; this run orders them by spec position.
- No equity cap: slices are a percent of the real, compounding account equity, so per-member figures are
  attribution. A stored row's `equity_cap` is dropped (its member notes say so).
- Leverage is not simulated (`margin_factor` 1.0).
- The standalone `gap` is what sharing one account changed. It is not zero for two TRADING members even
  when they never compete for cash: every slice is a percent of the shared equity.
