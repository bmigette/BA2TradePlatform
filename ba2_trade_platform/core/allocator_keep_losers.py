"""DON'T SELL AT A LOSS: a per-rebalance option of the manual Portfolio Allocation. LIVE side, run-only.

When the operator ticks it in the dry run, a position the plan would SELL is sold only when its TOTAL result is
not negative::

    total result = (quantity x current price - cost basis) + cash dividends received for the symbol

A would-be seller below that line is KEPT exactly as it is for this run. The mechanism is the engine's existing
freeze seam (``compute_allocation(frozen_symbols=)`` / ``compute_label_rebalance(frozen_symbols=)``): a kept
symbol's current value is fixed money and the other symbols share what remains. NOTHING is stored -- no
``allocator_frozen`` row, no weight, no config; the option is OFF on every dry run that opens.

Keeping a loser takes money away from the others, which can turn ANOTHER symbol into a seller, so the solve is
repeated until no losing symbol is sold (``solve_keeping_losers``). The kept set only grows, so it terminates.

THE DIVIDEND FIGURE is the page's own "w/ div" one: ``unrealised_pnl([state], dividends=...)`` over
``cash_dividends_by_symbol`` of the broker's history -- ALL cash dividends ever received for the symbol on this
account (an earlier, closed lot of the same symbol included), and never below 0 (``unrealised_pnl`` clamps it).
The test, the dry run and the stored run all use that one figure (``UnrealisedPnL.dividends``).

A would-be seller whose result cannot be measured (no price, no cost basis) is KEPT and flagged: not selling is the
safe side, and it is said, never silent. Dividend data that cannot be read makes the test use the price result
alone, and the dry run says so. The result is measured when the plan is computed and checked again at Submit
(``recheck_planned_sells``, called by ``portfolio_allocation_service``): a sale that has turned into a loss since
blocks the submission.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set

from ..logger import logger
from .portfolio_allocation import (
    MONEY_EPSILON, QUANTITY_EPSILON, REASON_FROZEN, VALUATION_MODE_COST,
    WARNING_FROZEN_EXCEEDS_FMT, WARNING_FROZEN_NOTE_FMT,
    AllocationPlan, PositionState, current_value, unrealised_pnl,
)

#: The checkbox in the dry run, and its tooltip.
KEEP_LOSERS_LABEL = "Don't sell at a loss"
KEEP_LOSERS_TOOLTIP = (
    "For this dry run only (not saved): a position the plan would SELL is kept as it is when its total result - "
    "price P/L (quantity x price - cost basis) plus all cash dividends ever received for the symbol on this "
    "account - is negative. The other symbols share the money that remains. A position whose result cannot be "
    "measured is kept too. Measured when the plan is computed and checked again at Submit.")

#: What the dividend part of the result IS, said in the tooltip, the kept section and the stored record.
DIVIDENDS_DEFINITION = ("all cash dividends ever received for the symbol on this account (an earlier, closed lot "
                        "of the same symbol included; reinvested dividends excluded; never below 0)")

#: How the rule is written into the recorded run.
KEEP_RULE_TEXT = ("a position the plan would sell is kept when (quantity x price - cost basis) + dividends < 0, "
                  "or when that result cannot be measured; dividends = " + DIVIDENDS_DEFINITION
                  + "; measured when the plan is computed and checked again at Submit")

#: Why a would-be seller was kept.
WHY_TOTAL_NEGATIVE = "total result negative"
WHY_NO_POSITION = "no held position to measure"
WHY_NO_PRICE = "no price"
WHY_NO_COST_BASIS = "no cost basis"

#: Replaces the engine's ``REASON_FROZEN`` on a kept row: the row is a no-op through the freeze seam, but it was
#: NOT frozen by the operator, and the dry run must not say it was.
KEEP_REASON_FMT = "kept - not sold at a loss: total result {total}"
KEEP_REASON_UNMEASURABLE_FMT = "kept - result not measurable ({why}), so not sold"

#: The summary line (the kept section's header and a plan warning).
KEEP_SUMMARY_FMT = (
    "Don't sell at a loss: {count} position(s) kept as they are, worth {value:,.2f} ({basis}); their planned "
    "sales ({sold:,.2f}) are not made, and that money is NOT redistributed - the other symbols share what remains.")
KEEP_NOTHING_KEPT = "Don't sell at a loss: on - no planned sale is at a loss, nothing was kept."
KEEP_UNMEASURABLE_FMT = ("Don't sell at a loss: {count} position(s) kept because their result could not be "
                         "measured ({symbols}) - not selling is the safe side; check them before relying on it.")
#: The kept section's line when keeping is what pushed the fixed money over what is being allocated.
KEEP_EXCEEDS_CONSEQUENCE_FMT = (
    "Because these positions are kept, the fixed money ({fixed:,.2f}) exceeds the {investable:,.2f} being "
    "allocated: every other symbol's target is 0, so the plan SELLS the other positions in full to make room for "
    "the kept ones.")

#: The dividend sentence.
DIVIDENDS_STORED_FMT = ("Dividends: " + DIVIDENDS_DEFINITION + ", from the broker's history - stored copy of "
                        "{as_of:%Y-%m-%d %H:%M} UTC ({age} min old).")
DIVIDENDS_BROKER_FMT = ("Dividends: " + DIVIDENDS_DEFINITION + ", read from the broker at {as_of:%Y-%m-%d %H:%M} "
                        "UTC ({age} min ago), once for this dry run and reused on its re-solves.")
DIVIDENDS_MISSING_FMT = ("Dividends: NOT available ({why}) - the loss test used the price result alone "
                         "(quantity x price - cost basis).")

#: Replaces ``WARNING_FROZEN_EXCEEDS_FMT`` when kept positions are part of the fixed money.
KEEP_FROZEN_EXCEEDS_FMT = (
    "frozen and kept (not sold at a loss) positions are worth {frozen:,.2f}, which exceeds the {investable:,.2f} "
    "being allocated - every other member's target is clamped to 0")
#: Shown (Notices tab) when one of the engine's frozen texts could not be rewritten, so it names kept symbols.
KEEP_REWRITE_MISSED_FMT = ("kept positions are shown as frozen: {symbols} - a dry-run text could not be rewritten; "
                           "they were kept by \"Don't sell at a loss\", not frozen by you")

#: Submit's refusal when a planned sale has become a loss since the dry run (``recheck_planned_sells``).
KEEP_RECHECK_BLOCK_FMT = (
    "\"Don't sell at a loss\": re-measured at Submit on fresh prices, {details} would now be sold at a loss or "
    "cannot be measured - refresh the dry run so it is kept")

#: A run that asks for it in an invest run (which never sells) is refused, not ignored.
KEEP_LOSERS_INVEST_REFUSED = "Don't sell at a loss applies to a rebalance; an invest run never sells"


def _norm(symbol: Optional[str]) -> str:
    return (symbol or "").strip().upper()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class DividendFacts:
    """The cash dividends the loss test may add, and where they came from.

    ``available`` False means the history could not be read (``why``): ``by_symbol`` is then empty and the test
    uses the price result alone. ``by_symbol`` holds the RAW per-symbol sums (``cash_dividends_by_symbol``); the
    figure used is ``unrealised_pnl``'s, which never goes below 0.
    """
    available: bool
    by_symbol: Dict[str, float] = field(default_factory=dict)
    source: Optional[str] = None          # 'stored' | 'broker' | None
    as_of: Optional[datetime] = None
    why: Optional[str] = None

    @classmethod
    def unavailable(cls, why: str) -> "DividendFacts":
        return cls(available=False, why=why)

    def for_symbol(self, symbol: str) -> Optional[float]:
        """The raw cash dividends of ``symbol``; ``None`` when there is no dividend data at all (not 0.0)."""
        if not self.available:
            return None
        return float(self.by_symbol.get(_norm(symbol), 0.0))

    def note(self, now: Optional[datetime] = None) -> str:
        """The dry run's sentence about the dividends, with their age at ``now``."""
        if not self.available:
            return DIVIDENDS_MISSING_FMT.format(why=self.why)
        age = int(max(0.0, ((now or _utc_now()) - self.as_of).total_seconds()) // 60)
        fmt = DIVIDENDS_STORED_FMT if self.source == 'stored' else DIVIDENDS_BROKER_FMT
        return fmt.format(as_of=self.as_of, age=age)

    def to_dict(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        return {"available": self.available, "source": self.source,
                "as_of": self.as_of.isoformat() if self.as_of is not None else None,
                "why": self.why, "definition": DIVIDENDS_DEFINITION,
                "by_symbol": {k: float(v) for k, v in sorted(self.by_symbol.items())},
                "note": self.note(now)}

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> "DividendFacts":
        """The dividends a plan was solved with, back from its ``keep_losers['dividends']`` entry."""
        as_of = record["as_of"]
        return cls(available=bool(record["available"]), by_symbol=dict(record["by_symbol"]),
                   source=record["source"], as_of=datetime.fromisoformat(as_of) if as_of else None,
                   why=record["why"])


@dataclass
class TotalResult:
    """One holding's result for the loss test. Money is ``None`` when it cannot be measured, never 0.0."""
    price_result: Optional[float]
    price_result_pct: Optional[float]
    dividends: Optional[float]            # None: no dividend data (the test used the price result alone)
    total: Optional[float]
    total_pct: Optional[float]
    measurable: bool
    why: str

    @property
    def keep(self) -> bool:
        """Kept when unmeasurable or strictly negative. A total within ``MONEY_EPSILON`` of 0 is break-even."""
        return (not self.measurable) or (self.total is not None and self.total < -MONEY_EPSILON)


def total_result(state: Optional[PositionState], dividends: DividendFacts) -> TotalResult:
    """The loss test's figure for one holding. Pure; never raises.

    ONE figure, the page's: the price part is ``unrealised_pnl`` (quantity x price - cost basis, on the given
    quote) and the dividend part is the same call's ``dividends`` (never below 0), exactly what the page's P/L
    column adds for "w/ div". Unmeasurable: no position, no price, or a cost basis of 0 (a held position the
    platform cannot state the cost of) -- never treated as a profit.
    """
    raw = None if state is None else dividends.for_symbol(state.symbol)
    if state is None or (abs(float(state.quantity)) <= QUANTITY_EPSILON
                         and abs(float(state.cost_basis)) <= MONEY_EPSILON):
        return TotalResult(None, None, None if raw is None else max(0.0, raw), None, None, False, WHY_NO_POSITION)
    pnl = unrealised_pnl([state], dividends=0.0 if raw is None else raw)
    div = None if raw is None else pnl.dividends
    if pnl.amount is None:
        return TotalResult(None, None, div, None, None, False, WHY_NO_PRICE)
    if pnl.pct is None:
        return TotalResult(pnl.amount, None, div, None, None, False, WHY_NO_COST_BASIS)
    total = pnl.amount + (0.0 if div is None else div)
    return TotalResult(pnl.amount, pnl.pct, div, total, total / pnl.abs_cost_basis * 100.0, True,
                       WHY_TOTAL_NEGATIVE)


@dataclass
class KeptPosition:
    """A would-be seller the option kept, with the figures the dry run and the recorded run show."""
    symbol: str
    quantity: float
    price: Optional[float]
    cost_basis: float
    market_value: Optional[float]
    #: Its current value in the plan's valuation mode: the money fixed in it (the freeze seam's figure).
    value: float
    price_result: Optional[float]
    price_result_pct: Optional[float]
    dividends: Optional[float]
    total_result: Optional[float]
    total_result_pct: Optional[float]
    measurable: bool
    why: str
    #: The sale the plan wanted when the symbol was caught (quantity, estimated value).
    would_sell_quantity: float
    would_sell_value: float

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _signed(amount: float) -> str:
    return f"{amount:+,.2f}"


def _pct(pct: Optional[float]) -> str:
    return "" if pct is None else f" ({pct:+.2f}%)"


def kept_reason(kept: KeptPosition) -> str:
    """The row reason that replaces ``REASON_FROZEN`` on a kept row."""
    if not kept.measurable:
        return KEEP_REASON_UNMEASURABLE_FMT.format(why=kept.why)
    return KEEP_REASON_FMT.format(total=_signed(kept.total_result) + _pct(kept.total_result_pct))


def _is_planned_sell(row) -> bool:
    return row.is_sell and float(row.delta_quantity) < -QUANTITY_EPSILON


def _state_of(current: Dict[str, PositionState], symbol: str) -> Optional[PositionState]:
    state = current.get(symbol)
    if state is None:
        state = current.get(_norm(symbol))
    return state


def solve_keeping_losers(solve: Callable[[Set[str]], AllocationPlan], current: Dict[str, PositionState],
                         dividends: DividendFacts, *, operator_frozen: Set[str], valuation_mode: str,
                         excluded: Optional[Set[str]] = None) -> AllocationPlan:
    """Solve until no losing symbol is sold, then mark what was kept. Pure over ``solve``.

    ``solve(frozen)`` is the caller's solver (one of the engine's, with everything but ``frozen_symbols`` bound);
    it is called with the operator's freezes UNION the kept set, and nothing else changes between rounds, so
    every round sees the same positions and prices. Only would-be SELLS are tested: a losing symbol the plan buys
    or leaves alone is untouched, and so is an operator-EXCLUDED symbol (``excluded``; the exclusion handling
    owns it -- ``mark_excluded_rows_skipped`` and the submit boundary). A symbol kept in a round stays kept, so
    the set only grows and the loop ends after at most one round per row (a round that keeps nothing is the last).

    Raises:
        RuntimeError: if a kept symbol still trades in a re-solve (the freeze seam did not hold) -- loud, because
            the only alternative is selling a loser the operator asked to keep.
    """
    frozen = {_norm(s) for s in (operator_frozen or ())}
    skip = {_norm(s) for s in (excluded or ())}
    kept: Dict[str, KeptPosition] = {}
    rounds = 0
    while True:
        rounds += 1
        plan = solve(set(frozen) | set(kept))
        caught: Dict[str, KeptPosition] = {}
        for row in plan.rows:
            symbol = _norm(row.symbol)
            if symbol in frozen or symbol in skip or not _is_planned_sell(row):
                continue
            if symbol in kept:
                raise RuntimeError(f"Don't sell at a loss: {symbol} was kept but the re-solve still sells it; "
                                   f"refusing the plan rather than selling it")
            state = _state_of(current, row.symbol)
            result = total_result(state, dividends)
            if not result.keep:
                continue
            caught[symbol] = KeptPosition(
                symbol=symbol,
                quantity=float(state.quantity) if state is not None else 0.0,
                price=state.price if state is not None else None,
                cost_basis=float(state.cost_basis) if state is not None else 0.0,
                market_value=(float(state.quantity) * float(state.price)
                              if state is not None and state.price is not None and state.price > 0 else None),
                value=current_value(state, valuation_mode),
                price_result=result.price_result, price_result_pct=result.price_result_pct,
                dividends=result.dividends, total_result=result.total, total_result_pct=result.total_pct,
                measurable=result.measurable, why=result.why,
                would_sell_quantity=abs(float(row.delta_quantity)),
                would_sell_value=float(row.estimated_value))
        if not caught:
            break
        logger.info(f"Don't sell at a loss: round {rounds} keeps {', '.join(sorted(caught))}; re-solving")
        kept.update(caught)
        if rounds > len(plan.rows) + 1:          # cannot happen: every round that continues adds a symbol
            raise RuntimeError("Don't sell at a loss: the re-solve did not settle")
    return mark_kept_losers(plan, kept, dividends, operator_frozen=frozen, valuation_mode=valuation_mode,
                            rounds=rounds)


def mark_kept_losers(plan: AllocationPlan, kept: Dict[str, KeptPosition], dividends: DividendFacts, *,
                     operator_frozen: Set[str], valuation_mode: str, rounds: int) -> AllocationPlan:
    """Make the solved plan SAY what the option did. Mutates and returns ``plan``.

    * each kept row: ``REASON_FROZEN`` (the seam's reason) is replaced by the kept reason with its result;
    * the engine's frozen note (which would list the kept symbols as "frozen") is rewritten to name the
      operator's freezes only, and its "frozen exceeds the money" warning to name both; a text that cannot be
      rewritten is an ERROR log AND a visible notice (``KEEP_REWRITE_MISSED_FMT``);
    * the summary sentence, the unmeasurable sentence (when any) and the dividend sentence are added;
    * ``plan.keep_losers`` carries the record that ``run_allocation`` stores in ``plan_json`` and re-checks.

    Raises:
        RuntimeError: when a kept symbol's row is not the seam's no-op (it would still trade).
    """
    frozen = {_norm(s) for s in (operator_frozen or ())}
    rows_by_symbol = {_norm(r.symbol): r for r in plan.rows}
    for symbol, position in kept.items():
        row = rows_by_symbol.get(symbol)
        if row is None or not row.frozen or row.side is not None or abs(float(row.delta_quantity)) > 0:
            raise RuntimeError(f"Don't sell at a loss: the kept row of {symbol} is not a no-op; refusing the plan")
        row.reasons = [kept_reason(position) if reason == REASON_FROZEN else reason for reason in row.reasons]

    investable = plan.investable_notional
    operator_value = sum(r.target_notional for r in plan.rows if r.frozen and _norm(r.symbol) not in kept)
    exceeds_because_kept = bool(kept) and investable - plan.frozen_notional <= 0 < investable - operator_value
    if kept:
        _rewrite_frozen_warnings(plan, kept)
    kept_list = [kept[s] for s in sorted(kept)]
    record = {
        "enabled": True,
        "rule": KEEP_RULE_TEXT,
        "valuation_mode": valuation_mode,
        "rounds": rounds,
        "dividends": dividends.to_dict(),
        "kept": [k.to_dict() for k in kept_list],
        "kept_count": len(kept_list),
        "kept_value": sum(k.value for k in kept_list),
        "would_sell_value": sum(k.would_sell_value for k in kept_list),
        "operator_frozen": sorted(frozen),
        "investable": investable,
        "fixed_value": plan.frozen_notional,
        "kept_exceeds_money": exceeds_because_kept,
    }
    plan.warnings.append(keep_summary_line(record))
    unmeasurable = [k.symbol for k in kept_list if not k.measurable]
    if unmeasurable:
        plan.warnings.append(KEEP_UNMEASURABLE_FMT.format(count=len(unmeasurable),
                                                          symbols=", ".join(unmeasurable)))
    plan.warnings.append(record["dividends"]["note"])
    plan.keep_losers = record
    logger.info(f"Don't sell at a loss: {len(kept_list)} kept after {rounds} round(s)"
                + (f": {', '.join(k.symbol for k in kept_list)}" if kept_list else ""))
    return plan


def _rewrite_frozen_warnings(plan: AllocationPlan, kept: Dict[str, KeptPosition]) -> None:
    """Replace the engine's two frozen warnings, which count the kept symbols as frozen. The texts are rebuilt
    exactly as ``compute_allocation`` wrote them (same constants, same inputs). One that is expected and not found
    is an ERROR log and a visible notice: the dry run would otherwise name a kept symbol "frozen" in silence."""
    frozen_rows = [r for r in plan.rows if r.frozen]
    engine_note = WARNING_FROZEN_NOTE_FMT.format(symbols=", ".join(sorted(r.symbol for r in frozen_rows)),
                                                 frozen=plan.frozen_notional)
    operator_rows = [r for r in frozen_rows if _norm(r.symbol) not in kept]
    replacement = ([WARNING_FROZEN_NOTE_FMT.format(symbols=", ".join(sorted(r.symbol for r in operator_rows)),
                                                   frozen=sum(r.target_notional for r in operator_rows))]
                   if operator_rows else [])
    missed = []
    if engine_note in plan.warnings:
        at = plan.warnings.index(engine_note)
        plan.warnings[at:at + 1] = replacement
    else:
        missed.append("frozen note")
    investable = plan.investable_notional
    exceeds = WARNING_FROZEN_EXCEEDS_FMT.format(frozen=plan.frozen_notional, investable=investable)
    if exceeds in plan.warnings:
        plan.warnings[plan.warnings.index(exceeds)] = KEEP_FROZEN_EXCEEDS_FMT.format(
            frozen=plan.frozen_notional, investable=investable)
    elif investable - plan.frozen_notional <= 0 and any(not r.frozen for r in plan.rows):
        missed.append("exceeds warning")
    if missed:
        symbols = ", ".join(sorted(kept))
        logger.error(f"Don't sell at a loss: the engine's {' and '.join(missed)} was not found to rewrite; the dry "
                     f"run may name kept symbols as frozen ({symbols})")
        plan.warnings.append(KEEP_REWRITE_MISSED_FMT.format(symbols=symbols))


def keep_summary_line(record: Optional[Dict[str, Any]]) -> Optional[str]:
    """The one-line summary of a plan's ``keep_losers`` record; ``None`` when the option was off."""
    if not record:
        return None
    if not record["kept"]:
        return KEEP_NOTHING_KEPT
    basis = "cost basis" if record["valuation_mode"] == VALUATION_MODE_COST else "market value"
    return KEEP_SUMMARY_FMT.format(count=record["kept_count"], value=record["kept_value"], basis=basis,
                                   sold=record["would_sell_value"])


def kept_exceeds_line(record: Optional[Dict[str, Any]]) -> Optional[str]:
    """The kept section's line when keeping made the fixed money exceed what is allocated; else ``None``."""
    if not record or not record.get("kept_exceeds_money"):
        return None
    return KEEP_EXCEEDS_CONSEQUENCE_FMT.format(fixed=record["fixed_value"], investable=record["investable"])


def kept_display_rows(record: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """One display dict per kept position (strings, ready to draw), in symbol order. Pure."""
    out: List[Dict[str, str]] = []
    for k in (record or {}).get("kept", []):
        price_part = ("-" if k["price_result"] is None
                      else _signed(k["price_result"]) + _pct(k["price_result_pct"]))
        dividend_part = "n/a (no data)" if k["dividends"] is None else _signed(k["dividends"])
        total_part = ("not measurable" if not k["measurable"]
                      else _signed(k["total_result"]) + _pct(k["total_result_pct"]))
        out.append({
            "symbol": k["symbol"],
            "held": f"{k['quantity']:,.4f}".rstrip("0").rstrip("."),
            "value": f"{k['value']:,.2f}",
            "would_sell": (f"{k['would_sell_quantity']:,.4f}".rstrip("0").rstrip(".")
                           + f" ({k['would_sell_value']:,.2f})"),
            "price_result": price_part,
            "dividends": dividend_part,
            "total_result": total_part,
            "why": k["why"] if k["measurable"] else f"result not measurable: {k['why']}",
        })
    return out


def kept_symbols(record: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``{SYMBOL: kept entry}`` of a plan's ``keep_losers`` record (empty when the option was off)."""
    return {_norm(k["symbol"]): k for k in (record or {}).get("kept", [])}


def recheck_planned_sells(plan: AllocationPlan, fresh: Dict[str, PositionState]) -> Optional[str]:
    """Submit's re-check: every planned SELL re-measured on ``fresh`` states, with the dividends the plan was
    solved with. The block reason (``KEEP_RECHECK_BLOCK_FMT``, naming each symbol and its fresh figures) when one
    now has a negative total result or cannot be measured; ``None`` when all still may be sold, or when the plan
    carries no record (option off: nothing is re-checked). Pure.

    A sale cannot just be dropped instead: the buys it funds were sized on its proceeds, and the kept set would
    no longer be the fixed point the plan was solved to.
    """
    record = plan.keep_losers
    if record is None:
        return None
    dividends = DividendFacts.from_record(record["dividends"])
    bad: List[str] = []
    for row in plan.rows:
        if not _is_planned_sell(row):
            continue
        result = total_result(_state_of(fresh, row.symbol), dividends)
        if not result.keep:
            continue
        if result.measurable:
            div = "" if result.dividends is None else f" + dividends {_signed(result.dividends)}"
            bad.append(f"{_norm(row.symbol)} (total {_signed(result.total)}{_pct(result.total_pct)} = price "
                       f"{_signed(result.price_result)}{div})")
        else:
            bad.append(f"{_norm(row.symbol)} (not measurable: {result.why})")
    if not bad:
        return None
    return KEEP_RECHECK_BLOCK_FMT.format(details=", ".join(bad))
