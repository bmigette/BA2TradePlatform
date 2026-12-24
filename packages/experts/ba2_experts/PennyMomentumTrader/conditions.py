"""
Structured Condition Schema and Evaluator for PennyMomentumTrader.

Defines condition types for entry/exit signals and provides a deterministic
evaluator that checks conditions against live market data without LLM calls.


Unknown is never a value
------------------------
Every handler here used to answer ``False`` when it could not measure -- no OHLCV
bar, no RVOL history, no entry price, an unknown condition type, any exception at
all -- and ``evaluate`` ran the builtin ``all()``/``any()`` over those. Measured
before the fix, on one and the same hard stop::

    price known, -10% vs entry -> stop fires : True
    price UNKNOWN              -> stop fires : False
    feed RAISES                -> stop fires : False
    no entry price recorded    -> stop fires : False
    unparseable condition type -> stop fires : False
    consecutive blind ticks with no exit: 1000 (and counting -- forever)

Every one of those ``False`` values is the SAME answer as "measured, and the stop
has not been hit", so on the exact tick the feed breaks a live protective stop
silently does not fire and the position is held blind indefinitely. The debug line
even read ``unmet (price=N/A, ...)``.

So handlers now return ``Optional[bool]`` -- ``None`` means "we could not measure
this" and is never coerced -- and the composites use KLEENE (three-valued) logic,
because the builtins get this exactly wrong: ``all([True, None])`` is ``False`` and
``any([False, None])`` is ``False``, which is how an unmeasurable leg turned into a
measured one.

The asymmetry between entries and exits is the whole point:

* ``evaluate`` is the ENTRY policy: unknown -> ``False``. An entry that cannot be
  measured must not fire, and that is the safe direction there.
* ``evaluate_exit`` is the EXIT policy: unknown ESCALATES. A stop we cannot evaluate
  is not a stop that passed, so after ``max_unknown_ticks`` CONSECUTIVE unmeasurable
  ticks the position is flattened rather than held forever. A tick we CAN measure
  resets the streak, so the escalation can never fire on a measurable bar.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
import pytz

from ba2_common.core.failure_modes import VendorUnavailable
from ba2_common.logger import logger


#: Consecutive ticks an EXIT may go unmeasurable before it is forced. The monitor
#: loop's default cadence is 60s (``monitoring_interval_seconds``), so 3 ticks is
#: about three minutes: long enough to ride out a single flaky vendor call or one
#: timed-out request (the overwhelmingly common case), short enough that a penny
#: stock -- which can lose a fifth of its value in that time -- is never held with an
#: unevaluable stop for longer. 1 would flatten good positions on ordinary API noise;
#: "never" is the defect this constant exists to remove.
DEF_MAX_UNKNOWN_EXIT_TICKS = 3


def kleene_all(values: Iterable[Optional[bool]]) -> Optional[bool]:
    """Three-valued AND. ``False`` beats everything; otherwise any ``None`` wins.

    NOT ``all()``: the builtin answers ``False`` for ``[True, None]`` because
    ``None`` is falsy, which silently converts "one leg is unmeasurable" into "the
    condition is definitely not met".
    """
    unknown = False
    for v in values:
        if v is None:
            unknown = True
        elif not v:
            return False          # a definite False decides regardless of the rest
    return None if unknown else True


def kleene_any(values: Iterable[Optional[bool]]) -> Optional[bool]:
    """Three-valued OR. ``True`` beats everything; otherwise any ``None`` wins.

    NOT ``any()``: the builtin answers ``False`` for ``[False, None]``, which is the
    shape of a multi-leg stop with one blind leg.
    """
    unknown = False
    for v in values:
        if v is None:
            unknown = True
        elif v:
            return True           # a definite True decides regardless of the rest
    return None if unknown else False


@dataclass(frozen=True)
class ExitEvaluation:
    """The decision about ONE exit condition set on ONE tick.

    ``verdict``        True/False as measured, or ``None`` for unmeasurable.
    ``fire``           act now: exit the position.
    ``escalated``      ``fire`` is because we have been blind too long, NOT because
                       the condition was met. Never both.
    ``unknown_streak`` the consecutive-unmeasurable count to PERSIST for next tick.
                       0 whenever the tick was measurable, at all.
    ``detail``         human-readable, naming the condition that could not be
                       measured -- the ``option_lifecycle`` discipline.
    """
    verdict: Optional[bool]
    fire: bool
    escalated: bool
    unknown_streak: int
    detail: str


# ---------------------------------------------------------------------------
# Condition Types Registry
# ---------------------------------------------------------------------------

CONDITION_TYPES: Dict[str, Dict[str, Any]] = {
    # Price-based
    "price_above": {
        "params": {"value": {"type": "float", "required": True, "description": "Price threshold"}},
        "description": "Current price is above the given value",
    },
    "price_below": {
        "params": {"value": {"type": "float", "required": True, "description": "Price threshold"}},
        "description": "Current price is below the given value",
    },
    "price_above_ema": {
        "params": {
            "period": {"type": "int", "required": True, "description": "EMA period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe (e.g. '1m', '5m', '15m', '1d')"},
        },
        "description": "Current price is above the EMA of the given period and timeframe",
    },
    "price_below_ema": {
        "params": {
            "period": {"type": "int", "required": True, "description": "EMA period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "Current price is below the EMA of the given period and timeframe",
    },
    "price_above_sma": {
        "params": {
            "period": {"type": "int", "required": True, "description": "SMA period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "Current price is above the SMA of the given period and timeframe",
    },
    "price_below_sma": {
        "params": {
            "period": {"type": "int", "required": True, "description": "SMA period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "Current price is below the SMA of the given period and timeframe",
    },
    "price_above_vwap": {
        "params": {
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "Current price is above the VWAP",
    },
    "price_below_vwap": {
        "params": {
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "Current price is below the VWAP",
    },
    "opening_range_breakout": {
        "params": {
            "minutes": {"type": "int", "required": True, "description": "Number of minutes for the opening range"},
        },
        "description": "Current price is above the high of the first N minutes of trading",
    },
    # Volume-based
    "volume_above_avg": {
        "params": {
            "multiplier": {"type": "float", "required": True, "description": "Multiplier above average volume"},
            "window": {"type": "int", "required": True, "description": "Lookback window in bars for average"},
        },
        "description": "Current volume is above the average volume by the given multiplier",
    },
    "rvol_above": {
        "params": {
            "threshold": {"type": "float", "required": True, "description": "Minimum RVOL ratio (e.g. 2.0 means 2x normal volume for this time of day)"},
        },
        "description": "Relative Volume (RVOL) is above the threshold. RVOL normalizes today's cumulative volume by elapsed market time so it works correctly at any point during the trading day.",
    },
    "volume_spike": {
        "params": {
            "multiplier": {"type": "float", "required": True, "description": "Multiplier above recent average volume"},
            "minutes": {"type": "int", "required": True, "description": "Number of recent minutes to compare"},
        },
        "description": "Recent volume spike compared to average volume in the given minutes window",
    },
    # Indicator-based
    "rsi_above": {
        "params": {
            "threshold": {"type": "float", "required": True, "description": "RSI threshold"},
            "period": {"type": "int", "required": True, "description": "RSI period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "RSI is above the given threshold",
    },
    "rsi_below": {
        "params": {
            "threshold": {"type": "float", "required": True, "description": "RSI threshold"},
            "period": {"type": "int", "required": True, "description": "RSI period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "RSI is below the given threshold",
    },
    "rsi_between": {
        "params": {
            "min": {"type": "float", "required": True, "description": "Minimum RSI value"},
            "max": {"type": "float", "required": True, "description": "Maximum RSI value"},
            "period": {"type": "int", "required": True, "description": "RSI period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "RSI is between the given min and max values",
    },
    "macd_bullish_cross": {
        "params": {
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "MACD line has crossed above the signal line (bullish crossover)",
    },
    "macd_bearish_cross": {
        "params": {
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "MACD line has crossed below the signal line (bearish crossover)",
    },
    "ema_cross_above": {
        "params": {
            "fast_period": {"type": "int", "required": True, "description": "Fast EMA period"},
            "slow_period": {"type": "int", "required": True, "description": "Slow EMA period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "Fast EMA has crossed above the slow EMA",
    },
    "ema_cross_below": {
        "params": {
            "fast_period": {"type": "int", "required": True, "description": "Fast EMA period"},
            "slow_period": {"type": "int", "required": True, "description": "Slow EMA period"},
            "timeframe": {"type": "str", "required": True, "description": "Candle timeframe"},
        },
        "description": "Fast EMA has crossed below the slow EMA",
    },
    # Percentage-based
    "percent_above_entry": {
        "params": {
            "percent": {"type": "float", "required": True, "description": "Percentage above entry price"},
        },
        "description": "Current price is the given percentage above the entry price",
    },
    "percent_below_entry": {
        "params": {
            "percent": {"type": "float", "required": True, "description": "Percentage below entry price"},
        },
        "description": "Current price is the given percentage below the entry price",
    },
    # Time-based
    "time_after": {
        "params": {
            "time": {"type": "str", "required": True, "description": "Time in HH:MM format (market timezone)"},
        },
        "description": "Current time is after the given time in market timezone",
    },
    "time_before": {
        "params": {
            "time": {"type": "str", "required": True, "description": "Time in HH:MM format (market timezone)"},
        },
        "description": "Current time is before the given time in market timezone",
    },
}


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------

def get_condition_types_for_llm() -> str:
    """Return a formatted description of all condition types for LLM prompts."""
    lines = ["Available condition types:\n"]
    for name, info in CONDITION_TYPES.items():
        params_str = ", ".join(
            f"{p}({details['type']})" for p, details in info["params"].items()
        )
        lines.append(f"- {name}({params_str}): {info['description']}")
    lines.append("")
    lines.append("Conditions can be composed with 'all' (AND) and 'any' (OR):")
    lines.append('  {"all": [<condition>, ...]}  -- all must be true')
    lines.append('  {"any": [<condition>, ...]}  -- at least one must be true')
    lines.append("")
    lines.append("Each condition is a dict with 'type' key plus required params.")
    lines.append('Example: {"type": "price_above_ema", "period": 9, "timeframe": "15m"}')
    return "\n".join(lines)


def validate_condition(condition: dict) -> Tuple[bool, str]:
    """
    Validate a single condition dict has a valid type and all required params.

    Returns (is_valid, error_message). error_message is empty string when valid.
    """
    if not isinstance(condition, dict):
        return False, "Condition must be a dict"

    ctype = condition.get("type")
    if not ctype:
        return False, "Condition missing 'type' field"

    if ctype not in CONDITION_TYPES:
        return False, f"Unknown condition type: {ctype}"

    type_def = CONDITION_TYPES[ctype]
    for param_name, param_def in type_def["params"].items():
        if param_def.get("required", False) and param_name not in condition:
            return False, f"Condition '{ctype}' missing required param: {param_name}"

    return True, ""


def _validate_composite(composite: Any, path: str, errors: List[str]) -> None:
    """Internal helper for recursive composite condition validation."""
    if not isinstance(composite, dict):
        errors.append(f"{path}: composite must be a dict, got {type(composite).__name__}")
        return

    if "all" in composite:
        items = composite["all"]
        if not isinstance(items, list):
            errors.append(f"{path}.all: must be a list")
            return
        for i, item in enumerate(items):
            if "all" in item or "any" in item:
                _validate_composite(item, f"{path}.all[{i}]", errors)
            else:
                valid, msg = validate_condition(item)
                if not valid:
                    errors.append(f"{path}.all[{i}]: {msg}")
    elif "any" in composite:
        items = composite["any"]
        if not isinstance(items, list):
            errors.append(f"{path}.any: must be a list")
            return
        for i, item in enumerate(items):
            if "all" in item or "any" in item:
                _validate_composite(item, f"{path}.any[{i}]", errors)
            else:
                valid, msg = validate_condition(item)
                if not valid:
                    errors.append(f"{path}.any[{i}]: {msg}")
    else:
        # Single condition at composite level
        valid, msg = validate_condition(composite)
        if not valid:
            errors.append(f"{path}: {msg}")


def validate_condition_set(conditions: dict) -> Tuple[bool, List[str]]:
    """
    Validate a full condition set with entry/stop_loss/take_profit sections.

    Returns (is_valid, list_of_errors).
    """
    errors: List[str] = []

    if not isinstance(conditions, dict):
        return False, ["Condition set must be a dict"]

    # Validate entry
    if "entry" in conditions:
        _validate_composite(conditions["entry"], "entry", errors)

    # Validate stop_loss
    if "stop_loss" in conditions:
        _validate_composite(conditions["stop_loss"], "stop_loss", errors)

    # Validate take_profit (list of {condition, exit_pct})
    if "take_profit" in conditions:
        tp = conditions["take_profit"]
        if not isinstance(tp, list):
            errors.append("take_profit: must be a list")
        else:
            for i, item in enumerate(tp):
                if not isinstance(item, dict):
                    errors.append(f"take_profit[{i}]: must be a dict")
                    continue
                if "condition" not in item:
                    errors.append(f"take_profit[{i}]: missing 'condition' key")
                else:
                    cond = item["condition"]
                    if "all" in cond or "any" in cond:
                        _validate_composite(cond, f"take_profit[{i}].condition", errors)
                    else:
                        valid, msg = validate_condition(cond)
                        if not valid:
                            errors.append(f"take_profit[{i}].condition: {msg}")
                if "exit_pct" not in item:
                    errors.append(f"take_profit[{i}]: missing 'exit_pct' key")

    return len(errors) == 0, errors


# ---------------------------------------------------------------------------
# Condition Evaluator
# ---------------------------------------------------------------------------

# Mapping from timeframe string to approximate lookback days for data fetching
_TIMEFRAME_LOOKBACK: Dict[str, int] = {
    "1m": 5,
    "5m": 10,
    "15m": 15,
    "30m": 30,
    "1h": 60,
    "4h": 120,
    "1d": 365,
}


class ConditionEvaluator:
    """
    Evaluates structured conditions against live market data.

    Uses an OHLCV provider for data fetching and caches indicator
    computations within each evaluation cycle.
    """

    def __init__(self, ohlcv_provider, market_timezone: str = "US/Eastern"):
        """
        Args:
            ohlcv_provider: Object with get_ohlcv_data(symbol, interval, lookback_days)
                returning a pandas DataFrame with columns: open, high, low, close, volume.
            market_timezone: Timezone string for time-based conditions.
        """
        self.ohlcv_provider = ohlcv_provider
        self.market_timezone = market_timezone
        self._indicator_cache: Dict[str, Any] = {}
        #: this tick's quote per symbol, as the monitor already read it
        self._live_prices: Dict[str, float] = {}
        #: a read of this cycle failed because the vendor is down or throttling us (not "no data")
        self._vendor_failed = False

    def clear_cache(self) -> None:
        """Clear the indicator cache between evaluation cycles."""
        self._indicator_cache.clear()
        self._live_prices.clear()
        self._vendor_failed = False

    def set_live_price(self, symbol: str, price: Optional[float]) -> None:
        """The quote the monitor read for this tick: what a price condition uses when the bars fail."""
        if price is not None:
            self._live_prices[symbol] = float(price)

    # -------------------------------------------------------------------
    # Public evaluation methods
    # -------------------------------------------------------------------

    def evaluate(self, conditions: dict, symbol: str, entry_price: Optional[float] = None) -> bool:
        """ENTRY policy: True only if the conditions were MEASURED and met.

        Unknown collapses to False here on purpose -- an entry we cannot measure
        must not open a position. That collapse is a POLICY, applied once, at the
        edge; the measurement itself (``evaluate_tristate``) keeps unknown distinct.
        Exits must NOT use this: see ``evaluate_exit``.
        """
        return self.evaluate_tristate(conditions, symbol, entry_price) is True

    def evaluate_tristate(self, conditions: dict, symbol: str,
                          entry_price: Optional[float] = None) -> Optional[bool]:
        """Evaluate a composite condition (with 'all'/'any' logic), three-valued.

        Args:
            conditions: Composite condition dict with 'all' or 'any' key,
                or a single condition dict with 'type' key.
            symbol: Ticker symbol.
            entry_price: Entry price for percent-based conditions.

        Returns:
            True (met), False (not met) or None (at least one leg could not be
            measured and the measured ones did not decide it).
        """
        if "all" in conditions:
            return kleene_all(
                self.evaluate_tristate(c, symbol, entry_price) for c in conditions["all"]
            )
        if "any" in conditions:
            return kleene_any(
                self.evaluate_tristate(c, symbol, entry_price) for c in conditions["any"]
            )
        # Single condition
        return self.evaluate_single(conditions, symbol, entry_price)

    def evaluate_exit(self, conditions: dict, symbol: str,
                      entry_price: Optional[float] = None,
                      unknown_streak: int = 0,
                      max_unknown_ticks: int = DEF_MAX_UNKNOWN_EXIT_TICKS) -> ExitEvaluation:
        """EXIT policy: unknown escalates instead of quietly holding.

        ``unknown_streak`` is how many CONSECUTIVE ticks this exit has already been
        unmeasurable; the caller persists ``ExitEvaluation.unknown_streak`` and hands
        it back next tick (0/absent is a genuinely fresh position, not an unknown).

        Two properties this must have, and both are pinned by tests:

        * **it cannot deadlock.** Each consecutive unmeasurable tick increments the
          streak by exactly 1 and ``max_unknown_ticks`` is clamped to >= 1, so the
          exit is forced by tick N. There is no path that holds a position with an
          unevaluable stop forever -- which is exactly what the old ``False`` did.
        * **it cannot fire on a measurable bar.** Escalation requires
          ``verdict is None``, and the verdict is None only when a handler could not
          measure. Any measurable tick -- including a plain "not hit" -- resets the
          streak to 0. Firing on a healthy position would exit good trades, which is
          the expensive inverse of the defect.

        A tick that is blind because the data VENDOR is down or rate limiting us is neither: the
        streak is carried over unchanged. FMP throttles us every day at the open; counted, those
        ticks would market-close every position on a busy morning. Only "FMP has no data for this
        symbol" counts.
        """
        window = max(1, int(max_unknown_ticks))
        verdict = self.evaluate_tristate(conditions, symbol, entry_price)
        if verdict is not None:
            return ExitEvaluation(
                verdict, bool(verdict), False, 0,
                "exit condition met" if verdict else "exit condition not met")

        if self._vendor_failed:
            return ExitEvaluation(
                None, False, False, int(unknown_streak or 0),
                "the data vendor is not answering or is rate limiting us; the tick is not counted "
                f"({int(unknown_streak or 0)}/{window} consecutive blind ticks)")

        streak = int(unknown_streak or 0) + 1
        blind = ", ".join(self._unmeasurable_conditions(conditions, symbol, entry_price)) \
            or "the exit conditions"
        if streak >= window:
            return ExitEvaluation(
                None, True, True, streak,
                f"could not evaluate {blind} for {streak} consecutive ticks "
                f"(limit {window}) — forcing the exit rather than holding a position "
                f"whose stop cannot be measured")
        return ExitEvaluation(
            None, False, False, streak,
            f"could not evaluate {blind} ({streak}/{window} consecutive blind ticks)")

    def _unmeasurable_conditions(self, conditions: dict, symbol: str,
                                 entry_price: Optional[float]) -> List[str]:
        """The condition types that came back unknown -- so the log names the input
        that is missing rather than shrugging. Cheap: the per-cycle indicator cache
        means re-walking the tree does no extra fetching."""
        out: List[str] = []
        for key, value in self.get_condition_status(conditions, symbol, entry_price).items():
            if value is None:
                out.append(key)
        return out

    def evaluate_single(self, condition: dict, symbol: str,
                        entry_price: Optional[float] = None) -> Optional[bool]:
        """
        Evaluate a single condition dict.

        Returns None (and logs a warning) if the condition type is unknown, the
        handler raised, or the data it needs is unavailable -- "we could not measure
        this" is NOT the same answer as "this condition is not met", and an exit rule
        we cannot even parse is a stop that will never fire.
        """
        ctype = condition.get("type")
        handler = self._handlers.get(ctype)
        if handler is None:
            logger.warning(f"Unknown condition type: {ctype}")
            return None
        try:
            result = handler(self, condition, symbol, entry_price)
        except Exception as e:
            logger.warning(f"Error evaluating condition {ctype} for {symbol}: {e}")
            return None
        return None if result is None else bool(result)

    def get_condition_status(
        self, conditions: dict, symbol: str, entry_price: Optional[float] = None
    ) -> Dict[str, Optional[bool]]:
        """
        Return per-condition evaluation status for UI display.

        For composite conditions, returns a flat dict keyed by condition description.
        A value of None means the condition could not be measured this tick (the UI
        renders that distinctly from a red "not met" cross).
        """
        result: Dict[str, Optional[bool]] = {}
        self._collect_status(conditions, symbol, entry_price, result)
        return result

    def _collect_status(
        self, conditions: dict, symbol: str, entry_price: Optional[float],
        result: Dict[str, Optional[bool]]
    ) -> None:
        if "all" in conditions:
            for c in conditions["all"]:
                self._collect_status(c, symbol, entry_price, result)
        elif "any" in conditions:
            for c in conditions["any"]:
                self._collect_status(c, symbol, entry_price, result)
        else:
            # Single condition
            ctype = conditions.get("type", "unknown")
            params = {k: v for k, v in conditions.items() if k != "type"}
            key = f"{ctype}({params})" if params else ctype
            result[key] = self.evaluate_single(conditions, symbol, entry_price)

    def get_condition_details(
        self, conditions: dict, symbol: str, entry_price: Optional[float] = None
    ) -> Dict[str, str]:
        """
        Return per-condition evaluation detail strings for debug logging.

        Must be called after get_condition_status() so the indicator cache
        is already populated. Returns a flat dict: condition_key -> detail_str.
        E.g. "volume_above_avg(...)" -> "unmet (vol=123k < avg=456k × 1.5 = 684k)"
        """
        result: Dict[str, str] = {}
        self._collect_details(conditions, symbol, entry_price, result)
        return result

    def _collect_details(
        self,
        conditions: dict,
        symbol: str,
        entry_price: Optional[float],
        result: Dict[str, str],
    ) -> None:
        if "all" in conditions:
            for c in conditions["all"]:
                self._collect_details(c, symbol, entry_price, result)
        elif "any" in conditions:
            for c in conditions["any"]:
                self._collect_details(c, symbol, entry_price, result)
        else:
            ctype = conditions.get("type", "unknown")
            params = {k: v for k, v in conditions.items() if k != "type"}
            key = f"{ctype}({params})" if params else ctype
            met = self.evaluate_single(conditions, symbol, entry_price)
            detail = self._explain_single(conditions, symbol, entry_price, met)
            result[key] = detail

    def _fmt(self, v: Optional[float]) -> str:
        """Format a float for display (4 sig figs, no trailing zeros)."""
        if v is None:
            return "N/A"
        if abs(v) >= 1_000_000:
            return f"{v/1_000_000:.2f}M"
        if abs(v) >= 1_000:
            return f"{v/1_000:.1f}k"
        return f"{v:.4g}"

    def _explain_single(
        self,
        cond: dict,
        symbol: str,
        entry_price: Optional[float],
        met: Optional[bool],
    ) -> str:
        """Return a human-readable detail string for a single condition.

        Three labels, not two: the old one printed ``unmet (price=N/A, ...)`` -- an
        admission that the price was missing, filed under "the condition is not met".
        """
        label = "met" if met is True else ("unmet" if met is False else "unknown")
        ctype = cond.get("type", "")
        try:
            if ctype in ("price_above", "price_below"):
                price = self._get_current_price(symbol)
                op = ">" if ctype == "price_above" else "<"
                return f"{label} (price={self._fmt(price)} {op} {self._fmt(cond['value'])})"

            if ctype in ("price_above_ema", "price_below_ema"):
                price = self._get_current_price(symbol)
                ema = self._get_ema(symbol, cond["period"], cond["timeframe"])
                op = ">" if ctype == "price_above_ema" else "<"
                return f"{label} (price={self._fmt(price)} {op} ema{cond['period']}={self._fmt(ema)} [{cond['timeframe']}])"

            if ctype in ("price_above_sma", "price_below_sma"):
                price = self._get_current_price(symbol)
                sma = self._get_sma(symbol, cond["period"], cond["timeframe"])
                op = ">" if ctype == "price_above_sma" else "<"
                return f"{label} (price={self._fmt(price)} {op} sma{cond['period']}={self._fmt(sma)} [{cond['timeframe']}])"

            if ctype in ("price_above_vwap", "price_below_vwap"):
                price = self._get_current_price(symbol)
                vwap = self._get_vwap(symbol, cond["timeframe"])
                op = ">" if ctype == "price_above_vwap" else "<"
                return f"{label} (price={self._fmt(price)} {op} vwap={self._fmt(vwap)} [{cond['timeframe']}])"

            if ctype == "volume_above_avg":
                lookback = _TIMEFRAME_LOOKBACK.get("1d", 365)
                df = self._get_ohlcv(symbol, "1d", lookback)
                if df is not None and len(df) >= cond["window"]:
                    avg = df["volume"].iloc[-cond["window"]:].mean()
                    cur = df["volume"].iloc[-1]
                    required = avg * cond["multiplier"]
                    return (
                        f"{label} (today_vol={self._fmt(cur)} "
                        f"{'≥' if met is True else ('<' if met is False else '?')} "
                        f"need≥{self._fmt(required)} "
                        f"[{cond['multiplier']}× avg{cond['window']}d={self._fmt(avg)}])"
                    )

            if ctype == "rvol_above":
                rvol = self._get_rvol(symbol)
                op = '≥' if met is True else ('<' if met is False else '?')
                return f"{label} (rvol={self._fmt(rvol)} {op} {cond['threshold']}x)"

            if ctype in ("rsi_above", "rsi_below", "rsi_between"):
                rsi = self._get_rsi(symbol, cond["period"], cond["timeframe"])
                if ctype == "rsi_between":
                    return f"{label} (rsi={self._fmt(rsi)} in [{cond['min']}, {cond['max']}] [{cond['timeframe']}])"
                op = ">" if ctype == "rsi_above" else "<"
                return f"{label} (rsi={self._fmt(rsi)} {op} {cond['threshold']} [{cond['timeframe']}])"

            if ctype in ("percent_above_entry", "percent_below_entry"):
                price = self._get_current_price(symbol)
                if entry_price:
                    pct = cond["percent"]
                    target = entry_price * (1.0 + pct / 100.0 if "above" in ctype else 1.0 - pct / 100.0)
                    return f"{label} (price={self._fmt(price)}, target={self._fmt(target)} [{pct}% from entry={self._fmt(entry_price)}])"

            if ctype in ("time_after", "time_before"):
                import pytz as _pytz
                tz = _pytz.timezone(self.market_timezone)
                now = datetime.now(tz)
                return f"{label} (now={now.strftime('%H:%M')}, threshold={cond['time']})"

            if ctype == "opening_range_breakout":
                minutes = cond.get("minutes", "?")
                price = self._get_current_price(symbol)
                return f"{label} (orb{minutes}m, price={self._fmt(price)})"

            if ctype == "volume_spike":
                return f"{label} (volume_spike multiplier={cond.get('multiplier')}x over {cond.get('minutes')}m)"

            if ctype in ("macd_bullish_cross", "macd_bearish_cross"):
                tf = cond.get("timeframe", "?")
                return f"{label} ({ctype} [{tf}])"

            if ctype in ("ema_cross_above", "ema_cross_below"):
                tf = cond.get("timeframe", "?")
                fast = cond.get("fast_period", "?")
                slow = cond.get("slow_period", "?")
                return f"{label} (ema{fast}/ema{slow} cross [{tf}])"

        except Exception as e:
            logger.debug(f"_explain_single failed for {ctype}: {e}")
        params = {k: v for k, v in cond.items() if k != "type"}
        return f"{label} ({ctype}: {params})" if params else f"{label} ({ctype})"

    # -------------------------------------------------------------------
    # Data fetching helpers (cached per evaluation cycle)
    # -------------------------------------------------------------------

    def _get_current_price(self, symbol: str) -> Optional[float]:
        cache_key = f"price:{symbol}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        # Try 1m data first, fallback to 1d
        for tf in ("1m", "1d"):
            if self._vendor_failed and symbol in self._live_prices:
                return self._live_prices[symbol]          # the bars failed: this tick's quote, not an old close
            try:
                df = self._get_ohlcv(symbol, tf, _TIMEFRAME_LOOKBACK.get(tf, 5))
                if df is not None and not df.empty:
                    price = float(df["close"].iloc[-1])
                    self._indicator_cache[cache_key] = price
                    return price
            except Exception:
                continue
        return None

    def _get_ohlcv(self, symbol: str, timeframe: str, lookback_days: int) -> Optional[pd.DataFrame]:
        cache_key = f"ohlcv:{symbol}:{timeframe}:{lookback_days}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        try:
            df = self.ohlcv_provider.get_ohlcv_data(
                symbol, interval=timeframe, lookback_days=lookback_days,
            )
            if df is not None and not df.empty:
                df.columns = [c.lower() for c in df.columns]
            self._indicator_cache[cache_key] = df
            return df
        except Exception as e:
            logger.warning(f"Failed to get OHLCV for {symbol} ({timeframe}): {e}")
            if isinstance(e, (VendorUnavailable, OSError)):
                self._vendor_failed = True
            self._indicator_cache[cache_key] = None       # not asked again within this cycle
            return None

    def _get_ema(self, symbol: str, period: int, timeframe: str) -> Optional[float]:
        cache_key = f"ema:{symbol}:{period}:{timeframe}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        lookback = _TIMEFRAME_LOOKBACK.get(timeframe, 30)
        df = self._get_ohlcv(symbol, timeframe, lookback)
        if df is None or len(df) < period:
            return None

        ema = df["close"].ewm(span=period, adjust=False).mean().iloc[-1]
        self._indicator_cache[cache_key] = float(ema)
        return float(ema)

    def _get_sma(self, symbol: str, period: int, timeframe: str) -> Optional[float]:
        cache_key = f"sma:{symbol}:{period}:{timeframe}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        lookback = _TIMEFRAME_LOOKBACK.get(timeframe, 30)
        df = self._get_ohlcv(symbol, timeframe, lookback)
        if df is None or len(df) < period:
            return None

        sma = df["close"].rolling(window=period).mean().iloc[-1]
        self._indicator_cache[cache_key] = float(sma)
        return float(sma)

    def _get_rsi(self, symbol: str, period: int, timeframe: str) -> Optional[float]:
        cache_key = f"rsi:{symbol}:{period}:{timeframe}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        lookback = _TIMEFRAME_LOOKBACK.get(timeframe, 30)
        df = self._get_ohlcv(symbol, timeframe, lookback)
        if df is None or len(df) < period + 1:
            return None

        # Wilder's RSI
        delta = df["close"].diff()
        gain = delta.where(delta > 0, 0.0)
        loss = (-delta).where(delta < 0, 0.0)

        avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()

        rs = avg_gain / avg_loss
        rsi = 100.0 - (100.0 / (1.0 + rs))

        value = float(rsi.iloc[-1])
        self._indicator_cache[cache_key] = value
        return value

    def _check_macd_cross(self, symbol: str, timeframe: str,
                          bullish: bool) -> Optional[bool]:
        cache_key = f"macd_cross:{symbol}:{timeframe}:{bullish}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        lookback = _TIMEFRAME_LOOKBACK.get(timeframe, 30)
        df = self._get_ohlcv(symbol, timeframe, lookback)
        if df is None or len(df) < 35:  # Need enough data for MACD(12,26,9)
            self._indicator_cache[cache_key] = None
            return None

        close = df["close"]
        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        signal_line = macd_line.ewm(span=9, adjust=False).mean()

        # Check crossover on the last two bars
        if len(macd_line) < 2:
            self._indicator_cache[cache_key] = None
            return None

        prev_diff = macd_line.iloc[-2] - signal_line.iloc[-2]
        curr_diff = macd_line.iloc[-1] - signal_line.iloc[-1]

        if bullish:
            result = prev_diff <= 0 and curr_diff > 0
        else:
            result = prev_diff >= 0 and curr_diff < 0

        self._indicator_cache[cache_key] = result
        return result

    def _check_ema_cross(
        self, symbol: str, fast: int, slow: int, timeframe: str, above: bool
    ) -> Optional[bool]:
        cache_key = f"ema_cross:{symbol}:{fast}:{slow}:{timeframe}:{above}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        lookback = _TIMEFRAME_LOOKBACK.get(timeframe, 30)
        df = self._get_ohlcv(symbol, timeframe, lookback)
        if df is None or len(df) < slow + 1:
            self._indicator_cache[cache_key] = None
            return None

        fast_ema = df["close"].ewm(span=fast, adjust=False).mean()
        slow_ema = df["close"].ewm(span=slow, adjust=False).mean()

        if len(fast_ema) < 2:
            self._indicator_cache[cache_key] = None
            return None

        prev_diff = fast_ema.iloc[-2] - slow_ema.iloc[-2]
        curr_diff = fast_ema.iloc[-1] - slow_ema.iloc[-1]

        if above:
            result = prev_diff <= 0 and curr_diff > 0
        else:
            result = prev_diff >= 0 and curr_diff < 0

        self._indicator_cache[cache_key] = result
        return result

    def _filter_today_session(self, df: pd.DataFrame) -> pd.DataFrame:
        """Filter DataFrame to today's regular market session (9:30-16:00)."""
        if df.empty or not isinstance(df.index, pd.DatetimeIndex):
            return df

        tz = pytz.timezone(self.market_timezone)
        now = datetime.now(tz)
        today = now.date()

        # Convert index to market timezone
        if df.index.tz is not None:
            idx = df.index.tz_convert(tz)
        else:
            try:
                idx = df.index.tz_localize(tz)
            except Exception:
                return df

        market_open = tz.localize(datetime(today.year, today.month, today.day, 9, 30))
        market_close = tz.localize(datetime(today.year, today.month, today.day, 16, 0))

        mask = (idx >= market_open) & (idx <= market_close)
        filtered = df.loc[mask]
        return filtered if not filtered.empty else df

    def _get_vwap(self, symbol: str, timeframe: str) -> Optional[float]:
        cache_key = f"vwap:{symbol}:{timeframe}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        lookback = _TIMEFRAME_LOOKBACK.get(timeframe, 5)
        df = self._get_ohlcv(symbol, timeframe, lookback)
        if df is None or df.empty:
            return None

        # Filter to today's session for proper intraday VWAP
        df = self._filter_today_session(df)
        if df.empty:
            return None

        typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
        cum_tp_vol = (typical_price * df["volume"]).cumsum()
        cum_vol = df["volume"].cumsum()

        # Avoid division by zero
        if cum_vol.iloc[-1] == 0:
            return None

        vwap = cum_tp_vol.iloc[-1] / cum_vol.iloc[-1]
        self._indicator_cache[cache_key] = float(vwap)
        return float(vwap)

    def _check_opening_range_breakout(self, symbol: str, minutes: int) -> Optional[bool]:
        cache_key = f"orb:{symbol}:{minutes}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        df = self._get_ohlcv(symbol, "1m", 1)
        if df is None or len(df) < minutes:
            self._indicator_cache[cache_key] = None
            return None

        # Filter to today's regular session to get the actual opening range
        df = self._filter_today_session(df)
        if len(df) < minutes:
            self._indicator_cache[cache_key] = None
            return None

        # Take first N minutes of today's session
        opening_high = df["high"].iloc[:minutes].max()
        current_price = self._get_current_price(symbol)

        if current_price is None:
            self._indicator_cache[cache_key] = None
            return None

        result = current_price > opening_high
        self._indicator_cache[cache_key] = result
        return result

    def _get_rvol(self, symbol: str) -> Optional[float]:
        """
        Compute Relative Volume (RVOL) using 30-minute bars.

        RVOL = current_30m_bar_volume / avg_30m_bar_volume_at_same_time_slot

        Compares the most recent 30-minute bar's volume against the historical
        average for that same time slot across the last 20 trading days. This
        approach works correctly at any time of day including pre-market, and
        avoids the fraction_elapsed amplification issue of the daily method.

        Returns None if data is unavailable.
        """
        cache_key = f"rvol:{symbol}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        df = self._get_ohlcv(symbol, "30m", 30)
        if df is None or df.empty:
            return None

        # Ensure datetime index in market timezone
        tz = pytz.timezone(self.market_timezone)
        df = df.copy()
        if not isinstance(df.index, pd.DatetimeIndex):
            # Try to find a datetime column and use it as index
            for col in ("date", "Date", "datetime", "Datetime", "timestamp", "Timestamp"):
                if col in df.columns:
                    df.index = pd.to_datetime(df[col])
                    df.index.name = col
                    break
            else:
                self._indicator_cache[cache_key] = None
                return None
        idx = df.index
        if idx.tz is None:
            idx = idx.tz_localize("UTC").tz_convert(tz)
        else:
            idx = idx.tz_convert(tz)
        df.index = idx

        if len(df) < 2:
            return None

        # Current bar: most recent completed or in-progress 30m bar
        current_bar = df.iloc[-1]
        current_vol = float(current_bar["volume"])
        current_time = df.index[-1]

        # Time slot = (hour, minute) of the bar open
        slot_hour = current_time.hour
        slot_minute = current_time.minute

        # Historical bars at the same time slot (excluding today's bar)
        today_date = current_time.date()
        historical = df.iloc[:-1]
        same_slot = historical[
            (historical.index.hour == slot_hour)
            & (historical.index.minute == slot_minute)
            & (historical.index.date != today_date)
        ]

        if len(same_slot) < 1:
            # No history at all for this slot — fall back to None
            self._indicator_cache[cache_key] = None
            return None

        avg_slot_vol = float(same_slot["volume"].mean())
        if avg_slot_vol <= 0:
            self._indicator_cache[cache_key] = None
            return None

        rvol = current_vol / avg_slot_vol
        self._indicator_cache[cache_key] = rvol
        return rvol

    def _check_volume_spike(self, symbol: str, multiplier: float,
                            minutes: int) -> Optional[bool]:
        cache_key = f"vol_spike:{symbol}:{multiplier}:{minutes}"
        if cache_key in self._indicator_cache:
            return self._indicator_cache[cache_key]

        df = self._get_ohlcv(symbol, "1m", 5)
        if df is None or len(df) < minutes + 20:
            self._indicator_cache[cache_key] = None
            return None

        recent_vol = df["volume"].iloc[-minutes:].mean()
        avg_vol = df["volume"].iloc[:-minutes].mean()

        if avg_vol == 0:
            # No baseline to compare against (a halted name): the RATIO is undefined,
            # which is not the same fact as "the volume test failed".
            self._indicator_cache[cache_key] = None
            return None

        result = recent_vol >= avg_vol * multiplier
        self._indicator_cache[cache_key] = result
        return result

    # -------------------------------------------------------------------
    # Condition handler methods
    # -------------------------------------------------------------------

    def _handle_price_above(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        if price is None:
            return None
        return price > cond["value"]

    def _handle_price_below(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        if price is None:
            return None
        return price < cond["value"]

    def _handle_price_above_ema(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        ema = self._get_ema(symbol, cond["period"], cond["timeframe"])
        if price is None or ema is None:
            return None
        return price > ema

    def _handle_price_below_ema(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        ema = self._get_ema(symbol, cond["period"], cond["timeframe"])
        if price is None or ema is None:
            return None
        return price < ema

    def _handle_price_above_sma(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        sma = self._get_sma(symbol, cond["period"], cond["timeframe"])
        if price is None or sma is None:
            return None
        return price > sma

    def _handle_price_below_sma(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        sma = self._get_sma(symbol, cond["period"], cond["timeframe"])
        if price is None or sma is None:
            return None
        return price < sma

    def _handle_price_above_vwap(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        vwap = self._get_vwap(symbol, cond["timeframe"])
        if price is None or vwap is None:
            return None
        return price > vwap

    def _handle_price_below_vwap(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        price = self._get_current_price(symbol)
        vwap = self._get_vwap(symbol, cond["timeframe"])
        if price is None or vwap is None:
            return None
        return price < vwap

    def _handle_opening_range_breakout(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        return self._check_opening_range_breakout(symbol, cond["minutes"])

    def _handle_volume_above_avg(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        lookback = _TIMEFRAME_LOOKBACK.get("1d", 365)
        df = self._get_ohlcv(symbol, "1d", lookback)
        if df is None or len(df) < cond["window"]:
            return None
        avg_vol = df["volume"].iloc[-cond["window"]:].mean()
        current_vol = df["volume"].iloc[-1]
        if avg_vol == 0:
            # No baseline: the multiple is undefined, not unmet.
            return None
        return current_vol >= avg_vol * cond["multiplier"]

    def _handle_rvol_above(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        rvol = self._get_rvol(symbol)
        if rvol is None:
            return None
        return rvol >= cond["threshold"]

    def _handle_volume_spike(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        return self._check_volume_spike(symbol, cond["multiplier"], cond["minutes"])

    def _handle_rsi_above(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        rsi = self._get_rsi(symbol, cond["period"], cond["timeframe"])
        if rsi is None:
            return None
        return rsi > cond["threshold"]

    def _handle_rsi_below(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        rsi = self._get_rsi(symbol, cond["period"], cond["timeframe"])
        if rsi is None:
            return None
        return rsi < cond["threshold"]

    def _handle_rsi_between(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        rsi = self._get_rsi(symbol, cond["period"], cond["timeframe"])
        if rsi is None:
            return None
        return cond["min"] <= rsi <= cond["max"]

    def _handle_macd_bullish_cross(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        return self._check_macd_cross(symbol, cond["timeframe"], bullish=True)

    def _handle_macd_bearish_cross(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        return self._check_macd_cross(symbol, cond["timeframe"], bullish=False)

    def _handle_ema_cross_above(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        return self._check_ema_cross(
            symbol, cond["fast_period"], cond["slow_period"], cond["timeframe"], above=True
        )

    def _handle_ema_cross_below(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        return self._check_ema_cross(
            symbol, cond["fast_period"], cond["slow_period"], cond["timeframe"], above=False
        )

    def _handle_percent_above_entry(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        if entry_price is None:
            return None
        price = self._get_current_price(symbol)
        if price is None:
            return None
        target = entry_price * (1.0 + cond["percent"] / 100.0)
        return price >= target

    def _handle_percent_below_entry(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        # THE hard stop. Without an entry price or a current price the move cannot be
        # measured at all -- and answering False there is what made this stop silently
        # skip on the exact tick the feed broke.
        if entry_price is None:
            return None
        price = self._get_current_price(symbol)
        if price is None:
            return None
        target = entry_price * (1.0 - cond["percent"] / 100.0)
        return price <= target

    def _handle_time_after(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        tz = pytz.timezone(self.market_timezone)
        now = datetime.now(tz)
        parts = cond["time"].split(":")
        target_hour, target_minute = int(parts[0]), int(parts[1])
        return (now.hour, now.minute) >= (target_hour, target_minute)

    def _handle_time_before(self, cond: dict, symbol: str, entry_price: Optional[float]) -> Optional[bool]:
        tz = pytz.timezone(self.market_timezone)
        now = datetime.now(tz)
        parts = cond["time"].split(":")
        target_hour, target_minute = int(parts[0]), int(parts[1])
        return (now.hour, now.minute) < (target_hour, target_minute)

    # Handler dispatch table
    _handlers: Dict[str, Any] = {
        "price_above": _handle_price_above,
        "price_below": _handle_price_below,
        "price_above_ema": _handle_price_above_ema,
        "price_below_ema": _handle_price_below_ema,
        "price_above_sma": _handle_price_above_sma,
        "price_below_sma": _handle_price_below_sma,
        "price_above_vwap": _handle_price_above_vwap,
        "price_below_vwap": _handle_price_below_vwap,
        "opening_range_breakout": _handle_opening_range_breakout,
        "volume_above_avg": _handle_volume_above_avg,
        "rvol_above": _handle_rvol_above,
        "volume_spike": _handle_volume_spike,
        "rsi_above": _handle_rsi_above,
        "rsi_below": _handle_rsi_below,
        "rsi_between": _handle_rsi_between,
        "macd_bullish_cross": _handle_macd_bullish_cross,
        "macd_bearish_cross": _handle_macd_bearish_cross,
        "ema_cross_above": _handle_ema_cross_above,
        "ema_cross_below": _handle_ema_cross_below,
        "percent_above_entry": _handle_percent_above_entry,
        "percent_below_entry": _handle_percent_below_entry,
        "time_after": _handle_time_after,
        "time_before": _handle_time_before,
    }
