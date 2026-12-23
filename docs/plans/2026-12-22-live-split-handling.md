# Stock splits of open expert positions (live)

Owner decision 2026-12-22 ("Build the split handle"). Case: dev SNDK, transaction 465, 1 share bought at 1,119.99, 8-for-1 on
2026-11-20. Alpaca showed 8 shares that morning; the stop resting at 632.98 was neither cancelled nor adjusted, it fired at 09:31
New York and sold 1 share at 89.67. 7 shares were left unknown to the app, the booked result was -1,030.32.

## What is known about the broker

* Positions: Alpaca applies a split before the open of its first day (the SNDK morning).
* Resting stops: neither cancelled nor adjusted (order 1552). Resting GTC LIMIT orders: the SDK's `TimeInForce` text says
  "subject to price adjustments to offset corporate actions". So a stop must be replaced, and a limit may already have moved:
  both are cancelled and placed again at the app's own rescaled price.
* Stops and limits of the app trigger only 09:30-16:00. Between two sessions a position loses nothing by having no resting order.
* UNKNOWN: the exact hour Alpaca applies it, whether a cancel is confirmed at once before the open, TastyTrade's and IBKR's hours.
  The code never relies on an hour: it acts when the broker's figures have moved.

## Timeline (New York)

| When | What |
|---|---|
| once a day | ONE market-wide FMP request (`stock_split_calendar`, 10 days back, 14 ahead), stored on disk. The per-symbol calendars the app already keeps are read too |
| until the close before the split day | the broker's share count and average price are noted (`position_split`, WATCHING) |
| from that close on, every refresh | CONFIRMED = listed AND the broker's average price moved by that ratio, or its share count did and the market price agrees (shares bought by hand can double a count too). Then at once: rescale, cancel the old exit, place the new one. A refused cancel is asked again at every pass |
| 09:00 to the open, still unconfirmed, ratio of at least 1.2 | the old exits are cancelled so they cannot fire (PULLED), ERROR + activity entry |
| 09:20 to the open | still unconfirmed AND a live price says no split: the old exits go back (RESTORED). A live price has changed since the first look after 04:00 and is not the price of the evening before |
| from 09:30:30, every minute of that session until settled | first live price without a jump: the old exits go back. Price jumped by the ratio: nothing is placed at a guessed price. While a position has no exit: ERROR and activity entry every 15 minutes. The breached-stop check works on a live price of the old shares |
| after three sessions | a split that shows neither at the broker nor in the price is dropped (NOT_TAKEN); so is one with a ratio under 1.2 or an unknown ratio the broker did not book |
| app was off | the first refresh does the same. A stop that fired meanwhile counts as sold AFTER the split |

Jobs: the 5-minute refresh (before the transactions are recomputed, or the fired stop would close the position with 7 shares left)
plus a small job at 09:00, 09:10, 09:20, 09:25 and every minute from 09:30:30 on (one query when nothing is unsettled; only the
accounts concerned). If the refresh keeps its lock for 20 s the job says so (ERROR) and tries again 30 s later.

## Where a split is written

One commit per transaction, under its expert's exit lock and its own lock. Proof that it was done = the split row in the orders
table, inserted in the same commit; `position_split` (new table, revision a7c3e52b9d14) holds the state per account, symbol and day.

The original fills keep their quantity and price. Two things are added:
* each fill from before the split gets `data["split_factor"]` (new shares per old share, multiplied by later splits);
* one `EXTERNAL` row, FILLED, no price, `data["stock_split"]`, carries the shares the split added (or, reverse, removed). So every
  sum over the orders gives the new share count without knowing about splits.
`ba2_common.core.stock_splits` is the one reader of both: price / factor, quantity x factor.

## Every stored price or share count

| Field | Read by | Treatment |
|---|---|---|
| `transaction.quantity` | sizing, P/L, UI | x ratio; `refresh_transactions` recomputes it from the orders, same result |
| `transaction.open_price` | rules (profit %), P/L, expert balance | / ratio; `refresh_transactions` re-derives it from the oldest fill: now fill / factor |
| `transaction.stop_loss`, `take_profit` | rules, exits, sweeps | / ratio, dated so the hold ends |
| `transaction.close_price` | reports | / ratio when a partial exit had set it; at the close from the rebased fills |
| `meta_data.tpsl_anchor`, `max_loss_stop`, `TradeConditionsData.current_target_price` | stop re-base, stop floor, target rules | / ratio |
| `meta_data.exit_levels_set_at` | split hold | the split day. A level the owner entered on the split day and that fits today's price is kept, not divided |
| `meta_data.no_market_exit_before` (new) | order submission | the open of the split day. A broker may still compare a new stop with a price from before the split and call it "through the market"; until then such a stop is refused and tried again, never sent as a market order |
| `meta_data.partial_fill_reconciliations`, `exit_cancelled_by_owner`, `exit_put_back` | audit notes, no price read back | unchanged |
| filled orders: `quantity`, `filled_qty`, `open_price`, `limit_price` | facts | unchanged; readers go through `stock_splits` |
| ... read by rules as "order open price" (`TradeActions`), TP floor, TP/SL percent and anchor of a new exit (`AlpacaAccount`, `protective_legs`), fill-time re-base (`TradeManager`), floating P/L, heatmap lots, closed prices, external close fill | | patched |
| unsent orders (staged exit, staged close, wash-trade lock): `quantity`, `limit_price`, `stop_price`, `data.tpsl_reference_price`, `parent_filled_price` | trigger sweep | exits and closes rescaled; an unsent buy or add is cancelled |
| working orders at the broker | broker | exits replaced; adds, reduces and a working close cancelled (a CLOSING position is closed again by the stuck-close sweep) |
| a waiting entry (no position) | broker | cancelled on the split day, the expert decides again |
| `expertrecommendation.price_at_date`, `target_price`, `data.FMPRating.target_*` | target rules, expert-target TP/SL | / ratio for the symbol, last 30 days plus those linked to the position; the old values are kept in `data.before_split` |
| allocator tables | their own code (`allocator_split_basis`) | not touched |
| option rows | adjusted by the exchange | the symbol is held and reported |
| trade action results, activity log, risk runs, market analyses | history, never read back into a decision | unchanged |

## Confirmation

Per symbol: `expected = shares before x ratio + what traded after the split`. "Before" is the noted broker count, else the app's own.
Equal within the cash paid for a fraction, or the average price moved by the ratio (5 %) and the broker holds at least the app's shares.
More shares than the app's = shares it does not know, left alone. Fewer = refused and reported. A fill whose side of the split is
unclear is settled by the count; if neither reading fits, refused.
Fraction lost in a reverse split: taken off the positions with a fractional rest, booked as an exit at the price of that moment.

## Other decisions

* A ratio under 1.2 never blocks, cancels or holds anything: it is applied when the broker's figures show it, else dropped.
* PULLED is stored BEFORE the first cancel, so a crash in between is finished by the next pass. An exit the owner cancelled in the
  app stays cancelled.

* While a split is listed for today and undecided, neither the sweeps nor the exit rules nor the Smart Risk Manager act on that symbol,
  and at Alpaca no rule or expert moves a stop. A position opened on or after the split day is managed as usual.
  Not covered: a FactorRanker rebalance that runs in that window sizes on the old share count.
  The owner's close button is never blocked: it first tries to settle the split, then closes, whatever the answer.
* Backtest: prices and shares are split-adjusted over the whole history, so a split changes nothing there. After the rescale live
  shows the same entry, stop and profit percent. Left: whole-share rounding at entry, cash for fractions.
* A new exit refused in the night is tried again from 09:00 on, 12 passes at most, then the lost-exit sweep owns it.
* `tools/split_position.py` shows and, with `--apply` (backup first, app stopped), repairs one transaction.
