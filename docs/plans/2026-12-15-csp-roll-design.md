# Rolling a cash-secured put (CSP) — design

Date: 2026-12-15. Branch `feat/csp-roll` (from origin/dev 5acba38f). Owner request: roll a short put
instead of closing it, as ONE shared action used by live trading and the backtest, with no change to any
existing setting or strategy, and with the next option grid able to search it.

## 0. Invariants (read these first)

1. **A CSP roll is ALWAYS for a strict net credit.** In the house signed convention (positive = net
   debit, negative = net credit) the roll ticket's limit, AFTER the `entry_cross` concession AND the
   rounding to the combo tick (`option_lifecycle.csp_roll_limit`: 0.01, rounded TOWARD THE FILL, i.e. toward
   less credit), must be a credit of at least one tick (`<= -0.01`). The check runs on that rounded price,
   which is the price both brokers send unchanged, so no broker rounding can turn it into an even-money
   or debit order (review 2026-12-15 C1; IBKR's `_combo_limit` and Alpaca's `_round_option_limit` also
   refuse, as a second line, a credit that rounds to `>= 0`). A debit roll and an even-money roll are refused by the action itself, whatever any gene or setting
   says. The `roll_min_credit_pct` parameter can only RAISE the bar: its domain starts above 0, and a
   value `<= 0` (or a missing one) is refused as misconfigured rather than read as "no minimum".
2. **One ticket.** A roll is one multi-leg order on the SAME transaction: `buy_to_close` the held short
   put, then `sell_to_open` the new put. Never two separate orders. Alpaca sends it as `order_class=mleg`
   (`AlpacaAccount._build_option_order_request`), IBKR as a BAG combo (`ibkr_options`), the backtest
   through the shared `OptionsAccountInterface.submit_option_order`.
3. **Buy back at the ASK, sell at the BID**, never the mid; then the `entry_cross` concession the entry
   itself conceded (the PMCC roll's rule). Only then is the credit test applied, so the test is on the
   price actually sent.
4. **Refuse, never adjust.** Every guard refuses with the greppable marker `csp not rolled` and the
   position is left to the exits it had before: `days_to_expiry` close (`opt_dte`), profit/stop closes,
   assignment, and O_WHEEL's covered-call phase.
5. **After a roll the position is still ONE single-leg short put** on the original transaction.
6. **Backward compatible.** A ruleset without the new rules behaves byte-identically, live and
   backtest. A genome without the new genes builds no roll rule at all.

## 1. Two actions (explicit names, AI-friendly API rule)

| action | when | new contract | extra check |
|---|---|---|---|
| `roll_short_put_out` (DEFENSIVE) | near expiry, or the put is tested | LATER expiry (strictly), strike re-selected by the entry's box against today's spot (so same or lower when the stock fell) | if the new strike is HIGHER than the old one, the reserve-increment check below |
| `roll_short_put_up` (OFFENSIVE) | the trade is going well | SAME expiry, STRICTLY HIGHER strike, re-selected by the entry's box against today's spot | always the reserve-increment check |

Both are `_RollShortPutAction` subclasses (`TradeActions.py`), which shares the PMCC roll's helpers
(`_entry_order`-style lookup, `_roll_in_flight`, `roll_legs_are_fail_closed`, `build_exit_record`,
`stamp_order_data`, `_quote_with_concession`, `_entry_record_or_refusal`). `RollPMCCShortAction` itself
is NOT changed (its results stay byte-identical); the CSP roll is a sibling, not a refactor of it. A
shared base would have had to move code the PMCC tests pin line-for-line; the shared pieces are already
module functions or `_OptionEntryAction` methods, so a sibling class reuses them without touching PMCC.

### Guards, in order (each refuses)

1. account does not support options;
2. no open position / transaction unreadable / transaction is not `cash_secured_put`
   (the wheel's covered call lives on its own transaction and is never rolled);
3. a CSP roll ticket is still working on the transaction (reported as
   `roll_pending_transaction_ids`, so the same pass's `close_option` is skipped too, §3), or any other
   option order is still working;
4. `roll_max_count` missing / not a whole number >= 1, or the position already has that many executed
   rolls (the action's own HARD CAP, independent of any `option_roll_count` condition);
5. the position was already rolled TODAY (one roll per position per day; the decision date is stamped as
   `csp_roll_label` on the roll parent — `created_at` is not the simulated clock in every backtest path);
6. the entry order carries no selection box (`csp_roll_spec`, §4), or the box lacks any of
   `CSP_ROLL_SPEC_KEYS` — pre-existing positions;
7. `roll_min_credit_pct` missing or `<= 0` (misconfigured);
8. the structure has no single held short put (a partly filled roll holds old AND new puts: logged at
   error and left to the close, §7) / size unreadable;
9. no chain / no liquid replacement in the recorded box;
10. the replacement is the same contract;
11. expiry rule: OUT must be strictly later; UP must be the same expiry and needs at least 1 day to
    expiry (`MIN_UP_ROLL_DTE`; refused on the expiry day);
12. strike rule: UP must be strictly higher; OUT may be anything the box picks;
13. quotes unpriceable (no ask on the held put, no positive bid on the new one), a side missing, a
    CROSSED quote (bid > ask) on either leg, or the two quotes' instants more than 5 minutes apart when
    both carry one. A LOCKED quote (bid == ask) is accepted: the backtest's historical store synthesizes
    bid == ask == the bar's close for every row, so refusing it would make every backtest roll impossible;
14. legs not fail-closed (`roll_legs_are_fail_closed`: buy back first);
15. the rounded limit (§0.1) is not a credit of at least one tick, or is below `roll_min_credit_pct` % of
    the position's ORIGINAL entry credit;
16. reserve increment (new strike above the level already reserved) cannot be afforded: buying power,
    and in `classic_options` mode the sleeve rails (§6).

Once the broker accepts the ticket the position IS rolled: a failure in the bookkeeping after it (trade
records, stamps) is logged at error and returned in `data["bookkeeping_error"]`, but the result stays a
success carrying `rolled_transaction_ids`, so the same pass never closes the put the ticket is already
buying back (review I2).

## 2. Minimum credit: % of the original credit (decision)

`roll_min_credit_pct` = minimum net credit per share as a percentage of the ENTRY order's fill credit
per share. Chosen over "dollars per contract" because it is scale-free: the same gene means the same
thing on a $20 and a $400 underlying, which a per-contract dollar floor cannot. Domain 5..50 step 5
(default 10). The strict-credit invariant (§0.1) holds independently of it.

## 3. Fall-through (the evaluator question, settled)

`TradeActionEvaluator.evaluate()` walks rules in `order_index`; a matching rule's actions are generated
and, if its `continue_processing` is False, the walk STOPS. `execute()` runs the generated actions later.
So an action that REFUSES at execute time does NOT make the walk continue: the decision to stop was made
at evaluate time. That is why the roll rules carry `continue_processing: True` (as the PMCC roll rules
already do): the close rules behind them are evaluated on the same bar exactly as if the roll rules were
absent.

That alone would close a position the roll just rolled, so execute Phase 1 gains one rule: a CSP roll
whose ticket reached the broker carries `data["rolled_transaction_ids"]` (even if its bookkeeping failed
afterwards), one refused because an earlier roll ticket is still working carries
`data["roll_pending_transaction_ids"]`, and a later `close_option` in the SAME pass on one of those
transactions is skipped (result `success=False`, message "superseded by the roll"). Any other REFUSED
roll sets nothing, so the close runs as it would have without the roll rule — that is the fall-through.
Only CSP roll results set the key, so PMCC and every other ruleset are unchanged. Order inside Phase 1 is
the rules' own order (both priority 2, stable sort), and the roll rules are placed FIRST. The same skip
applies to a SECOND roll action on a transaction already rolled in the pass (the up rule and an out rule
can match on one bar): the fresh put is never rolled again on the bar that sold it.

On the next pass the working roll ticket is a non-terminal root order, so
`entry_order.positions_to_manage` (`has_pending_closing_order`) excludes the transaction until the ticket
resolves — the same guard that stops a close from being resubmitted every cycle. As defence in depth
(review C2), `CloseOptionAction` itself also refuses on a `cash_secured_put` while a CSP roll ticket is
working on its transaction (`OptionRiskManagement.working_csp_roll_ticket`): the ticket's buy_to_close
already covers the held put, and a second buy could leave the account long the old put. Every other
position's close is unchanged.

A consequence worth stating: if the stop-loss and the roll both match on one bar, a successful roll wins
that bar. The next pass evaluates the rolled position again and the stop fires then if it still holds.

## 4. The selection box (pre-existing positions)

`SellCashSecuredPutAction` stamps `data["csp_roll_spec"]` on its entry order through `extra_entry_facts`
(keys `CSP_ROLL_SPEC_KEYS`: strike_method, strike_param, dte_min, dte_max, min_open_interest,
max_spread_pct, min_volume — the PMCC overlay spec's shape). The roll re-selects with `select_single`
under exactly that box against today's spot. One thesis per genome: no second strike/DTE gene on the
roll rule.

**Positions opened before this change carry no stamp and are refused** with "the entry order carries no
selection box". Re-deriving a box from current settings would roll a position under a thesis it was not
opened with; refusing leaves it to its existing exits. Prod effect: nothing (no prod ruleset rolls).

The stamp is one extra key on new CSP entry orders' `data`. Nothing reads it except the roll, so P&L,
decisions and stored results are unchanged.

## 5. Multi-expiry admission (out roll)

The single-expiry guard lives ONLY in shared `OptionsAccountInterface.submit_option_order`; Alpaca's,
IBKR's and the backtest's `_submit_option_order_impl` have no expiry check of their own (verified). The
guard admits two expiries when the strategy is declared multi-expiry. It now ALSO admits, narrowly:
`option_strategy == "csp_roll"` AND the transaction's strategy is `cash_secured_put` AND exactly two PUT
legs AND intents `buy_to_close` then `sell_to_open`. Nothing else is widened. `csp_roll` is added to
`NON_INTENT_STRATEGIES`, so the ticket never re-labels the transaction.

**TastyTrade.** `TastyTradeAccount` subclasses `AccountInterface`, not `OptionsAccountInterface`; its own
docstring says option orders are unsupported. A roll there refuses with "this account does not support
options" (guard 1). Building option support for TastyTrade is out of scope here.

## 6. Max loss, reserve, increment

* Max loss stamp: a rolled CSP's `max_loss_per_contract` on the entry order is re-derived from EXECUTED
  fills in `refresh_transactions` (`ReadOnlyAccountInterface._restamp_rolled_short_put_max_loss`, called
  next to the PMCC restamp, so both runtimes run it): `(K_held + signed_cash/contracts) x 100`, clamped at
  0, where `signed_cash` is BUY-positive over every executed contract row. An unfilled ticket contributes
  nothing; a no-op (no row touched) unless the transaction carries an executed `csp_roll`.
* Reserve, OUT roll to the same or lower strike: the entry's reserve (`K_old x 100 x qty`) stays as is —
  conservative, no double charge, no re-admission.
* Reserve increment (UP roll, or an OUT roll that picked a higher strike): `delta = (K_new - K_reserved) x
  multiplier x contracts`, where `K_reserved` is the strike the reserve already covers — the entry's
  strike, raised by each executed roll that reserved an increment — NOT the held strike: after an OUT
  roll down the entry's reserve still stands, so a later UP roll back to it adds nothing (review M1). The
  multiplier is the position's (`OptionStructure.multiplier`), not a literal 100 (M2). It is stamped as `data["option_reserve"]` on the roll parent (a non-reserving tag that records
  a positive reserve counts in `reserved_option_buying_power_detail`), and the action refuses unless
  `check_option_buying_power(delta - credit_cash)` passes. In `classic_options` mode the increment is also
  checked against the sleeve rails by `OptionRiskManagement.admit_option_increment`: the rails run on a
  candidate of size `delta - credit_cash` with the slot rails (max concurrent, one per underlying)
  neutralised — the position already holds its slot; only capital, leverage and assignment capacity are
  asked. The whole position is never re-admitted. Once the ticket is sent the increment is recorded as a
  PENDING charge on the sleeve (`record_submitted_increment`, keyed by the roll ticket's order id), so a
  second roll-up or an entry later in the same cycle is charged for it; the charge is dropped when the
  ticket fills (the book then holds the new strike and its reserve) or dies (review I5).

## 7. Readers made roll-aware (only when the transaction HAS an executed `csp_roll`)

* `build_structure`: the structure's declared expiry is dropped (the legs are the record), so the roll
  window reads the held put.
* `DaysToExpiryCondition`: declared expiries (the transaction's and the stale entry order's) are dropped;
  the held leg decides.
* `profit_loss_percent`: routed through the spread path (all executed legs netted), not the stale entry
  contract.
* `CloseOptionAction`: closes every HELD put by its own net quantity, one single-leg close per contract,
  not the entry order's contract and size. After a partly filled roll of N contracts (old x (N-k) + new
  x k) that is two closes; anything but short puts held is refused loudly (review I1).
* `executed_option_orders` (and so `build_structure`): also counts the legs of a CSP roll ticket that
  filled part of its contracts and was then cancelled/expired — Alpaca copies each leg's own status onto
  the child row, so such a leg is CANCELED with a `filled_qty`. Scoped to CSP roll tickets; every other
  structure is measured as before. `executed_roll_orders` counts such a ticket as a roll.
* `Transaction.get_current_open_qty`: on a `cash_secured_put`, a `csp_roll` ticket's PARENT row (no
  contract) is skipped — its legs are the record. Without it the parent's quantity was a phantom contract
  in every consumer of the open quantity (overview, live trades, Smart-RM toolkit, the backtest's
  `opened_position_snapshot`) (review M6).
* `refresh_transactions`: max-loss restamp (§6).
* Backtest `get_option_positions`: a rolled CSP is netted PER CONTRACT (as a multi-leg structure is)
  instead of from the transaction's net open qty, which would sum the roll parent AND its legs. Found by
  the engine test: without it the expiry pass "settled" a phantom -4 lot of the bought-back put. Live
  reads positions from the broker and reconciles per contract (`option_contract_net`) already.

## 8. Conditions (first-class, searchable)

* `credit_decayed_pct` (existing): % of the held short leg's own credit captured. Works on a single-leg
  short put (pinned by a test).
* `short_leg_delta` (NEW, `N_SHORT_LEG_DELTA`): |delta| of the held short leg — the "tested" trigger. A
  |delta| above 1 is invalid data and unevaluable.
* `option_roll_count` (NEW, `N_OPTION_ROLL_COUNT`): executed roll tickets (`csp_roll` / `pmcc_roll`) on
  the transaction, derived from order history.
* `days_to_expiry` (existing, made roll-aware) for the out-roll window.

All registered in `types`, `TradeConditions.CONDITION_MAP`, `rule_builders`, `rules_export_import`,
`trigger_catalog`, `rules_documentation`.

## 9. Rules and genes (launcher)

O_CSP (and therefore O_WHEEL's put phase, which is built from O_CSP) gains three rules, placed BEFORE
`opt_tp`/`opt_time`/`opt_dte`/`opt_sl` (O_WHEEL: after `wheel_stock_guard`, so the stock phase never sees
them). Separate rules because nested OR is silently ANDed:

1. `csp_roll_up`: `credit_decayed_pct >= G_up_pct` AND `days_to_expiry >= G_up_min_dte` AND
   `option_roll_count <= G_made` -> `roll_short_put_up`
2. `csp_roll_out`: `days_to_expiry <= <opt_dte's gene>` AND `option_roll_count <= G_made` ->
   `roll_short_put_out`
3. `csp_roll_out_tested`: `short_leg_delta >= G_out_delta` AND `option_roll_count <= G_made` ->
   `roll_short_put_out`

All three: `continue_processing: True`, authored `enabled: False` + `toggle_optimize` — the EXISTING
authored-off toggle convention (`opt_sl_ml`). Rule 3 carries `gene_rule_id: "csp_roll_out"`, the id of
rule 2 (the regime-split idiom: a shared gene id always names a real rule), so the two out rules share ONE
toggle and ONE credit floor.

| gene | domain | default | note |
|---|---|---|---|
| `exit:csp_roll_out:enabled` | 0/1 | 0 (and ABSENT = 0) | the two OUT rules |
| `exit:csp_roll_up:enabled` | 0/1 | 0 (and ABSENT = 0) | the UP rule |
| `cond:dte:value` | REUSED: `opt_dte`'s own gene | — | the out roll fires exactly where the DTE close would; refused -> the close runs |
| `cond:roll_delta:value` | 0.40..1.10 step 0.10 | 1.10 | 1.10 = off (|delta| <= 1) |
| `cond:roll_up_captured:value` | 30..80 step 10 | 50 | % of the held put's credit captured |
| `cond:roll_up_dte:value` | 7..28 step 7 | 14 | minimum life left for an up roll |
| `cond:roll_count:value` | 0..2 step 1 | 1 | `option_roll_count <= N`: at most N+1 = 1..3 rolls, shared by all three rules |
| `exit:csp_roll_out:a0:option_roll_min_credit_pct` | 5..50 step 5 | 10 | the out rolls' floor |
| `exit:csp_roll_up:a0:option_roll_min_credit_pct` | 5..50 step 5 | 10 | the up roll's floor |

Eight new genes. The two toggles give exactly the owner's four choices: off (0,0) / out (1,0) / up (0,1) /
both (1,1). Inert genes of a rule whose toggle is off are decoded and ignored (the rule is not emitted), and
`neutralise_csp_roll_genes` removes them from the trial MEMO KEY (never from the config the trial runs), so
genomes that differ only in a dead roll gene share one trial. `cond:dte:value` is never neutralised: it is
`opt_dte`'s gene too. In a style each member's roll is namespaced like its rules (`o_csp-csp_roll_out`,
`o_wheel-csp_roll_up`, `cond:o_csp-roll_count:value` ...), the shared gene id with it, and the member seed
translation maps `exit:csp_roll_out:*` through rule 2's own id-map entry. A group key (OS2 ...) gets no roll
rules: its exit list is shared by structures a put roll cannot act on.

**Why toggles and not one mode gene** (revised 2026-12-15): a rule-level choice gene
(`exit:csp_roll:roll_mode`) fits no gene-name convention — rule-level genes are `exit:<rid>:enabled`,
action-level ones `exit:<rid>:a<i>:<field>` — and its shared id `csp_roll` named no real rule, so gene
readers that follow the convention (the gene-to-artefact audit) could not place it. Two toggles over the
existing authored-off convention express the same four choices with no special case in any parser. The
cost is one more gene (the up roll's own credit floor), which is also the more honest search: an up roll
and an out roll do not earn the same credit.

**Why the cap is `<=` from 0, not `<` from 1**: the same N+1 = 1..3 rolls, but a band that shares no level
with the toggles (1), so the audit can tell this gene's value from theirs.

**Why absent = off**: the rules are authored `enabled: False`, so every consumer that does not know the
toggles — `action_from_rule`, `live_actions_from_trade_rule`, a template seeded without decoding — drops
them (the existing fail-closed authored-off convention), and `_decode_rule_list` drops an authored-off rule
unless its toggle decodes to 1. A stored genome without the genes therefore decodes to the exact
pre-change ruleset.

**Trial config / deploy**: the toggles are resolved inside the decoded `exit_rules`, which
`_build_daily_trial_config` passes wholesale, so no run-level whitelist key is needed; the export
(`trade_rules_to_live_export`) converts the kept rules like any other rule, with
`roll_min_credit_pct` and `roll_max_count` carried through `_OPTION_ACTION_PARAM_KEYS`.

**The action's hard cap** (`option_roll_max_count`, review I6) is AUTHORED at 3 on every roll action and
is not a gene: 3 is the top of the `roll_count` band (`<= 2`), so the searched condition is always the
binding cap and the gene count stays at eight. It only bites on a hand-edited rule that drops the count
condition.

**Next grid**: O_CSP / O_WHEEL jobs and the styles holding them (`premium`, `premium_stop`,
`wheel50k_ndx`, `cheap10k`) pick the genes up with no flag. Their gene-space fingerprints change, so in-flight jobs of those kinds must not
be resumed across this change (none is running from this branch). The style GA-neutral goldens were
regenerated deliberately for that reason.

## 10. Prod effect

None until a ruleset carrying a roll rule is deployed to 8081/8082:
* no prod ruleset contains `roll_short_put_*`, so no roll is ever generated;
* the roll-aware readers (§7) switch on only for a transaction with an executed `csp_roll` order, of
  which prod has none;
* the submit-guard admission applies only to `option_strategy == "csp_roll"`;
* the one visible change is the `csp_roll_spec` key on NEW CSP entry orders' `data`.
