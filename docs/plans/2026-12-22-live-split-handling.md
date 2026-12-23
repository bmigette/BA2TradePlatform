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

## State x evidence -> action

One pure function (`split_day.decide`) holds this table; `tests/test_split_day_table.py` walks every combination.

**Evidence, broker** (always against its OWN figures noted before the split, never against the market):
* BOOKED: its average price moved by the listed ratio, or its share count did and the market price agrees. With an unknown ratio, or
  one that does not fit: share count and average price moved together in opposite directions (cost unchanged); a clean ratio
  (8, 3/2, 1/10) then becomes THE ratio. "Applicable" when it also fits the app's positions and no option is open on the symbol.
* NOT_BOOKED: anything else that can be read. UNREADABLE: no answer.

**Evidence, price** (not asked for a small ratio):
* SPLIT: jumped by the ratio; ratio unknown: moved by 1.2 or more and through a resting level.
* NONE: a LIVE price (changed since the first look after 04:00, not the evening's) that did not jump; ratio unknown, or no evening price
  noted: a live price at which no resting level can fire. UNKNOWN: anything else, but when the
  last thing the price said was SPLIT it still counts as SPLIT (stored, `split_shown`): a missing quote does not bring an old exit back.

**Phases**: EVE (from the close before the split day), MORNING (its midnight to 09:00), OPENING (09:00), RESTORING (09:20), SESSION (09:30 to
midnight), LATER, LIMIT (three sessions finished). The split day is the first SESSION on or after the listed date.

**States**: WATCHING = undecided, old exits in the market. PULLED = undecided, old exits out. RESTORED = a live price showed no split.
HELD = booked, but the owner has to decide. RESCALED = applied, exits being placed. APPLIED, NOT_TAKEN = final.

First matching row wins:

| Broker | State | Phase | Price | Ratio | Action |
|---|---|---|---|---|---|
| booked, applicable | any | any | any | any | APPLY: rescale, then the exits at the new prices |
| booked, not applicable; or HELD before | any | EVE | any | any | HOLD, nothing cancelled |
| same | any | later | any | small | HOLD, nothing cancelled, nothing blocked |
| same | any | later | any | other | HOLD_OUT: old exits cancelled, asked again at every pass |
| not booked | any | LIMIT | any | small | DROP |
| not booked | RESTORED | LIMIT | any | other | DROP once every exit is back at its old price |
| not booked | any | LIMIT | NONE, UNKNOWN | other | same |
| not booked / unreadable | any | any | any | small | WAIT |
| same | RESTORED | any | any | other | RESTORE: the exits stay, a price can never reopen it |
| same | WATCHING | EVE, MORNING | any | other | WAIT |
| same | PULLED | EVE, MORNING, OPENING | any | other | STAY_OUT |
| same | any | RESTORING, SESSION, LATER | NONE | other | RESTORE |
| same | PULLED | RESTORING, SESSION, LATER | other | other | STAY_OUT |
| same | WATCHING | OPENING, RESTORING | other | other | PULL |
| same | WATCHING | SESSION | SPLIT | other | PULL |
| same | WATCHING | SESSION, LATER | other | other | WAIT |

At LIMIT with an unreadable broker the phase counts as LATER: nothing is dropped unseen. A small listing whose broker figures moved by
1.2 or more is treated as one without a ratio. HELD never goes back by itself; a dismissal or a repair by hand ends it.

An unknown ratio is "other". It is pulled at 09:00 like a known one: waiting for a price to show the jump would leave the stop in the
market whenever there is no pre-market quote, which is the SNDK case.

Invariants (asserted for every combination):
1. no exit at an old price works after the broker booked the split (from the split day on; not for a small ratio);
2. during a session no position is left without an exit AND without an alarm: one shared check at the end of every pass, whatever the
   state, every 15 minutes; no final state while an exit is missing;
3. no exit is cancelled after the listed session on the price alone; RESTORED is reopened by the broker only;
4. nothing changes for a symbol without a listing, and nothing is cancelled for a small one;
5. every listing the broker can be read for and has not booked ends after three sessions, unless the price shows the split: then it
   stays open, exits out and alarm on, until the broker books it, the price shows none, or the owner dismisses it;
6. no exit is ever placed at an old price while the price shows the split, in any state and phase.

Before the EVE only the broker's figures are noted. Which exits are "old": placed before the split day, or at a stored level that is not
dated on it or later (the app dates a level when it rescales it or the owner saves it), so an exit put back on the split day counts.
A placement that is refused is tried at 3 passes, then every 15 minutes of the session (in the night once, then from 09:00).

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

* The look "is it applied already?" and the write are one `BEGIN IMMEDIATE` transaction in `rescale_lot`, so the repair tool and a
  running app cannot both apply a split. The tool still asks to stop the app: its other steps are not protected.

* PULLED is stored BEFORE the first cancel, so a crash in between is finished by the next pass. An exit the owner cancelled in the
  app stays cancelled.

* While a split is listed for today and undecided, neither the sweeps nor the exit rules nor the Smart Risk Manager act on that symbol,
  and at Alpaca no rule or expert moves a stop. A position opened on or after the split day is managed as usual.
* No automatic order is sized on the old share count meanwhile. `AccountInterface.submit_order` asks a hook that only the live app sets
  (`stock_splits.set_live_split_state`, in `seam_wiring`); a backtest never does. The owner's orders (MANUAL) go out with a warning, and
  so do the close of a position already being closed and the exit of a position on the new shares. What acts before an order is
  submitted asks first: the partial close (it cancels the stops), both rule passes, the stuck-close retry, opening an option.
* FactorRanker leaves such a symbol as it is: a target keeps its weight unspent; a name that should go keeps its place, at cost, and the
  others share the rest. This had to be in the expert: it cancels stops and writes positions before `submit_order` could refuse, and
  only it knows the other weights.
  The owner's close button is never blocked: it first tries to settle the split, then closes, whatever the answer.
* Backtest: prices and shares are split-adjusted over the whole history, so a split changes nothing there. After the rescale live
  shows the same entry, stop and profit percent. Left: whole-share rounding at entry, cash for fractions.
* `tools/split_position.py` shows and, with `--apply` (backup first, app stopped), repairs one transaction.
