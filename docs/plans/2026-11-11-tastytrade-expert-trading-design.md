# TastyTrade expert trading: market-open wait + protective legs (design)

Date: 2026-11-11. Branch `feat/tastytrade-expert-trading`. Nothing here was run against a real
TastyTrade account: every test drives the real adapter methods against fakes
(`tests/allocator_protection_fakes.py`, the `_bare_account` doubles in
`tests/test_tastytrade_account.py`).

## 1. Problem

An expert whose ruleset sets TP/SL could not open a position on TastyTrade:

* `supports_protective_legs = False`, so `AccountInterface.submit_order` refused any
  `tp_price`/`sl_price`, and the ruleset's own `adjust_tp`/`adjust_sl` actions raised
  `NotImplementedError`;
* TastyTrade refuses an OPENING market order outside the regular session
  (`tif_no_after_hours_opening_market_orders`), and expert analyses decide trades out of hours.

## 2. What Alpaca and the backtest do today (the parity target)

* **Alpaca** accepts a DAY market order out of hours and queues it at the broker: it fills at the
  next regular open.
* **Backtest** (`BacktestAccount`, default `fill_model = next_bar_open`): a MARKET order fills at
  `PriceService.next_bar(symbol, as_of)`'s open. A decision taken after the close (or before the
  open) therefore fills at the next session's first bar, i.e. at the open.
* Both: the protective exit becomes live only once the entry has filled
  (`TradeManager._check_all_waiting_trigger_orders` live, `_apply_bracket_exits` in the backtest).

"Wait for the open" is therefore what the two other runtimes already do. TastyTrade must hold the
order itself because its broker will not.

## 3. Decision: a new status `OrderStatus.WAITING_MARKET_OPEN`

Chosen over "a trigger kind on WAITING_TRIGGER" because:

* `WAITING_TRIGGER` means "a dependent row waiting on a PARENT ORDER's status": the sweep selects
  `depends_on_order IS NOT NULL AND depends_order_status_trigger IS NOT NULL`, and many readers
  (`is_resting_protection`, `_cancel_waiting_trigger_dependents`, exposure maths, the UI's
  "waited status" column) treat such a row as a protective leg. A market-open wait has no parent and
  is an ENTRY. Overloading the status would need a new column (a migration) and a second meaning in
  every reader.
* The platform already has the exact precedent: `WASHTRADE_LOCKED`, an entry held in our DB, never
  sent, retried by a TradeManager refresh step. The new status mirrors it: it is **unsent** and
  **active** (not unfilled, not terminal, not in `WORKING_ORDER_STATUSES`).

**No migration.** `tradingorder.status` is a plain `TEXT` column (alembic
`0d97964e8ad8`) with no CHECK constraint; `WASHTRADE_LOCKED` was added the same way
(commit 1e6423bf) without one.

## 4. Which orders wait (broker-generic, opt-in per broker)

The gate lives in `AccountInterface.submit_order` (shared package), after validation and persistence
and before the wash-trade gate. An order waits when ALL hold:

1. the broker class sets `waits_for_market_open_before_opening_market_orders = True`
   (TastyTrade only; Alpaca/IBKR/backtest keep `False`, so their behaviour is byte-identical);
2. it is a `MARKET` order, not `is_closing_order`, not a dependent leg (`depends_on_order` None),
   not an option;
3. it opens an EXPERT position: its transaction has an `expert_id`, is still `WAITING`
   (nothing filled yet) and points the same way as the order;
4. `self.is_market_open()` is False. That call fails CLOSED (an unreadable market status reads as
   closed), so an unknown status waits rather than sends.

Kept OUT on purpose (today's behaviour unchanged, the broker refuses loudly): manual UI entries,
the allocator's orders (they have no expert transaction, and the allocator only submits while the
market is open), add-to-position orders (transaction already `OPENED`: deferring them would let
`TransactionHelper` cancel the live TP/SL around an add that has not happened), closing market
orders (TastyTrade's refusal code names OPENING orders; whether it also refuses closing ones out of
hours is unverified), limit/stop entries (rest at the broker as DAY/GTC).

The pure predicate is `ba2_common.core.market_open_wait.is_market_open_wait_candidate`.

## 5. TP/SL legs behind a waiting entry

`submit_order` does NOT return early for a waiting entry (unlike `WASHTRADE_LOCKED`): it skips only
the broker call and then runs the normal `initial_setup` TP/SL block. With
`ProtectiveLegsMixin`, an entry in an unsent status gets ONE DB-only `WAITING_TRIGGER` exit row
(`OCO` for TP+SL, limit for TP only, stop for SL only) chained on the entry reaching `FILLED`
(`_handle_unfilled_entry_exit`). The ruleset's own `adjust_tp`/`adjust_sl` actions, which run in
`evaluator.execute()` before the submit, take the same path. Nothing reaches the broker until the
entry fills; the legs then go through the existing `_check_all_waiting_trigger_orders` and its
fill-time re-base, as on Alpaca.

## 6. Who submits at the open

`TradeManager.refresh_accounts` gets a new step after the wash-trade step:
`_check_all_market_open_waits()`. For each `WAITING_MARKET_OPEN` row, oldest first:

* **stale?** The order was meant for the FIRST regular session that closes after it was created
  (`market_open_wait.wait_session_close`, from the offline NYSE calendar). If that session has
  closed (the app was down for the whole day, or the broker reported closed all session), the order
  is given up: `_fail_unsent_entry` cancels it and its WAITING_TRIGGER legs and fails the WAITING
  transaction, at WARNING. A calendar failure leaves the row waiting with an ERROR log (it is never
  sent while its staleness is unknown).
* **still closed** (`account.is_market_open()` False): left waiting (DEBUG).
* **open**: the row is set `PENDING` and re-submitted through `account.submit_order(order)`. That
  re-runs validation (balances and exposure as of the open), the market gate (a race with the close
  simply re-parks it) and the wash-trade gate, then sends the market order. A raise (validation,
  broker) is compensated by `_fail_unsent_entry` with the reason; a `None` (broker refused, row
  `ERROR` with the broker's words) is left to the existing stranded-entry sweep, which fails the
  transaction. After any release the account's orders are refreshed and the WAITING_TRIGGER sweep
  runs again, so a market entry that filled at once gets its exit order in the same pass.

**Stale waits.**
* *Signal superseded*: NOT cancelled. Alpaca would already hold the order at the broker and the
  backtest fills it at the next bar regardless of the next analysis; cancelling here would make
  TastyTrade the only runtime that drops it. The enter_market safety check already refuses a second
  entry for a symbol+expert while its transaction is WAITING.
* *Cancelled by the user*: "Close" on the transaction (`AccountInterface.close_transaction`) marks
  every unsent row (this status included) CLOSED without a broker call. The Pending Orders tab
  lists the new status.

## 7. TastyTrade protective legs for expert transactions

`TastyTradeAccount` adopts `ProtectiveLegsMixin` (as IBKR does) and drops the
`supports_protective_legs = False` pin and the three `NotImplementedError` stubs.
`_submit_order_impl` learns the exit rows the mixin creates:

* **OCO row** -> ONE TastyTrade OCO complex order (`NewComplexOrder(type=OCO)`): a GTC LIMIT at TP
  and a GTC plain STOP at SL (no stop-limit: same as the allocator layer, the backtest's gap-fill
  model and the owner's 2026-11-03 Alpaca decision). DB shape = Alpaca/IBKR: the parent row is the
  TP leg (`broker_order_id` = its order id), a child row (`parent_order_id`, `SELL_STOP`/`BUY_STOP`,
  comment `<ts>-OCO-SL-[PARENT:..]`) is the stop leg. Each leg's `external_identifier` is its own
  row id, so the existing `refresh_orders` syncs each leg onto its own row. The complex order id is
  kept in `parent.data["tastytrade"]["complex_order_id"]`.
* **TP-only / SL-only rows** go out as plain GTC limit / stop orders (already supported).
* **Open/close action**: TastyTrade encodes open/close in the leg action, and the mixin submits its
  exit rows without `is_closing_order`. An order whose transaction points the OTHER way is therefore
  sent `*_TO_CLOSE` regardless of the flag (never `SELL_TO_OPEN`, which would open a short).
* **Cancel**: `cancel_order` on either OCO row deletes the COMPLEX order and marks both rows
  `PENDING_CANCEL`; `refresh_orders` promotes them once the broker confirms, which is what the
  mixin's chained replacement (trigger `CANCELED`) waits for. `modify_order` stays unsupported, so
  a price change is cancel-then-replace (the stop is absent between the two, exactly as on Alpaca).
* **Fractional**: TastyTrade accepts fractional quantities only on market orders. An OCO with a
  fractional quantity is refused before any broker call (ValueError -> row ERROR, loud). The classic
  risk manager sizes whole shares, so expert entries are whole.
* **Margin at the trigger**: TastyTrade margin-checks a STOP as if filled at its trigger, so a deep
  stop reserves buying power and can be refused `margin_check_failed`; an OCO counts its quantity
  once. Such a refusal is classified `INSUFFICIENT_FUNDS` and the row goes ERROR with the broker's
  words: the position is then unprotected, loudly (no retry: retrying cannot create buying power).

## 8. Remaining asymmetries (explicit)

1. **Fill time.** Alpaca and the backtest fill at the open; TastyTrade sends at the first account
   refresh after the open (default interval 5 min), so the fill is up to one interval later, at the
   market price then.
2. **Validation runs twice** for a waiting entry: at the decision (as everywhere) and again at the
   open, against open-time balances and exposure. Out of hours a waiting entry carries no broker id,
   so the decision-time exposure ceiling does not count it (Alpaca's queued order would count); the
   open-time check enforces the ceiling instead and refuses, loudly, an entry that no longer fits.
3. **Gap through the stop on the entry bar.** Unchanged from Alpaca: live protection exists only
   once the fill is seen by a refresh.
4. **TastyTrade-only unknowns** (UNVERIFIED, no live account here): whether a closing market order
   is accepted out of hours; whether cancelling one OCO member cancels the pair (we always delete the
   complex order); what an OCO partner leg does after a PARTIAL fill of the other (the allocator
   fakes assume it stays live for the full size, assumption A4).

## 9. Out of scope

* Alpaca behaviour (unchanged; its flag stays False) and moving Alpaca onto `ProtectiveLegsMixin`.
* Native bracket/OTO entries on TastyTrade (`use_complex_order` still raises). Consequence: an
  expert entry WITH TP/SL that meets an opposite-side working market/stop order on the same symbol
  (for example another expert's protective stop) is refused loudly instead of being sent as a
  complex order. Whether TastyTrade enforces Alpaca's wash-trade rule at all is an owner question.
* The interaction between an expert OCO and the allocator's own protection on the same symbol: every
  SELL on TastyTrade still passes `allocator_protection_service.before_sale` (unchanged), which
  cancels the allocator's resting protection first.
* Options, modify-in-place, trailing stops.
