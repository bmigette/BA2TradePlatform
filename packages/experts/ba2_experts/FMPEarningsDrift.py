"""
FMPEarningsDrift Expert (post-earnings-announcement drift, PEAD)

Signal: a company that just reported a meaningful positive EPS surprise tends
to keep drifting upward for the following weeks (one of the most persistent
documented anomalies). BUY when the latest quarterly report is fresh (within
``max_days_since_report``) and beat estimates by at least ``surprise_min_pct``.

The exit is time-boxed by the paired ruleset (close after the drift window),
not by this expert: it keeps emitting HOLD once the report is stale.

Data: FMPCompanyDetailsProvider.get_past_earnings (quarterly, dict format).

LIVE-ONLY optimization: a screener universe scan schedules one analysis per symbol, and
today each one makes its own per-symbol ``historical_earning_calendar`` call regardless of
whether that symbol reported recently at all. ``fmpsdk.earning_calendar(from_date, to_date)``
is a market-wide, DATE-RANGE call (no symbol parameter, no batching/chunking needed) that
returns every company reporting in the window in ONE request; a module-level TTLCache shares
that single fetch across every symbol analyzed within the window. Most symbols either aren't
in the result at all (definitively no signal, zero per-symbol calls) or are, and about ~30%
of the time the calendar row already carries both actual + estimated EPS (no per-symbol call
needed either) — only the remainder falls back to the existing per-symbol detail fetch.
Backtest (``as_of`` set) is completely unchanged: same per-symbol fetch as before.
"""

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import fmpsdk

from ba2_common.core.interfaces import (
    ExpertDataExportInterface, ExpertMetric, MarketExpertInterface,
)
from ba2_common.core.models import AnalysisOutput, ExpertRecommendation, MarketAnalysis
from ba2_common.core.db import add_instance, get_db, update_instance
from ba2_common.core.types import (
    MarketAnalysisStatus, OrderRecommendation, Recommendation, RiskLevel, TimeHorizon,
)
from ba2_common.core.backtest_context import BacktestContext, ProviderBundle
from ba2_common.core.replay import (
    ReplayMiss, ReplayStatus, observe_provider, record_branch_flag, record_observation,
    replay_now,
)
from ba2_common.logger import get_expert_logger
from ba2_experts.expert_mixins import AnalysisStatusRenderMixin
from ba2_experts.earnings_surprise import surprise_percent as _surprise_percent
from ba2_experts.analyst_target_model import estimate_price_target, fetch_estimator_inputs
from ba2_providers.cache.cached_get import past_earnings_get
from ba2_providers.fmp_common import _MISSING, FMPError, TTLCache, fmp_list_call
from ba2_providers.fundamentals.details.FMPCompanyDetailsProvider import FMPCompanyDetailsProvider

# 4h TTL: long enough that every symbol in one scheduled scan cycle (all analyzed within
# minutes of each other) shares the SAME calendar fetch, short enough to pick up same-day
# report updates on the next cycle. Keyed on (from_date, to_date), so a new calendar day
# naturally busts the cache without needing explicit invalidation.
_CALENDAR_CACHE_TTL_SECONDS = 4 * 3600
_CALENDAR_CACHE = TTLCache(_CALENDAR_CACHE_TTL_SECONDS)
# A FAILED calendar read is never cached as a calendar; only the fact that it failed is remembered,
# this long, so a scan falls back per symbol at once instead of waiting out the calendar's own
# retries (~105 s) again for every symbol. Same rule as fmp_live_earnings_cache.CALENDAR_RETRY_SECONDS.
_CALENDAR_RETRY_SECONDS = 600
# One analysis reads the calendar, the concurrent ones wait for its result (its own retries fit in the wait).
_CALENDAR_FLIGHT = threading.Lock()
_CALENDAR_WAIT_SECONDS = 180


class _CalendarKnownDead(FMPError):
    """The calendar failed for ANOTHER analysis moments ago (already logged at WARNING by that one)."""


def earning_calendar_identity(args):
    """What makes a bulk earnings-calendar response what it is: its date range.

    Named (not an inline lambda) so the offline replay tape can build the SAME
    identity to look the recorded calendar up by it. The api key is deliberately
    absent -- it is not part of what makes the response what it is.
    """
    return {"from": args["from_date"], "to": args["to_date"]}


@observe_provider("fmp", "earning_calendar", identity=earning_calendar_identity)
def _fetch_earnings_calendar_by_symbol(api_key: str, from_date: str, to_date: str) -> Dict[str, dict]:
    """Market-wide earnings calendar for [from_date, to_date], deduped to the LATEST row per
    symbol, keyed upper-case. ONE API call regardless of universe size — no symbol list, so
    no chunking is needed (unlike e.g. a batch quote/profile endpoint)."""
    def _do_fetch() -> Dict[str, dict]:
        # Routed through fmp_list_call (retry + normalize) rather than called directly: a
        # rate-limited/quota-exhausted response from this endpoint comes back as a raw string,
        # not the {"Error Message": ...} dict shape other FMP endpoints use, and iterating that
        # string as rows previously surfaced as a misleading "'str' object has no attribute
        # 'get'" -- masking the real cause (FMP quota) behind an unrelated-looking bug. This
        # still falls through to the per-symbol path below via _gather's except (best-effort),
        # it just fails with an honest, retried FMPError instead of a confusing one.
        rows = fmp_list_call(
            lambda: fmpsdk.earning_calendar(apikey=api_key, from_date=from_date, to_date=to_date),
            endpoint="earning_calendar",
        )
        by_symbol: Dict[str, dict] = {}
        for row in rows:
            sym = (row.get("symbol") or "").upper()
            if not sym:
                continue
            prior = by_symbol.get(sym)
            if prior is None or (row.get("date") or "") > (prior.get("date") or ""):
                by_symbol[sym] = row
        return by_symbol
    failed_key = ("failed", from_date, to_date)

    def _known():
        """The cached calendar, ``None`` when it must be read; raises while it is known to be dead."""
        cached = _CALENDAR_CACHE.peek((from_date, to_date))
        if cached is not _MISSING:
            return cached
        failed = _CALENDAR_CACHE.peek(failed_key)
        if failed is not _MISSING and time.monotonic() - failed[0] < _CALENDAR_RETRY_SECONDS:
            raise _CalendarKnownDead(f"the earnings calendar {from_date}..{to_date} failed moments ago "
                                     f"({failed[1]}); asked again within {_CALENDAR_RETRY_SECONDS // 60} min")
        return None

    known = _known()
    if known is not None:
        return known
    if not _CALENDAR_FLIGHT.acquire(timeout=_CALENDAR_WAIT_SECONDS):
        raise _CalendarKnownDead(f"the earnings calendar {from_date}..{to_date} is still being read by another "
                                 f"analysis after {_CALENDAR_WAIT_SECONDS}s")
    try:
        known = _known()                                    # answered while we waited
        if known is not None:
            return known
        _CALENDAR_CACHE.invalidate(failed_key)
        try:
            return _CALENDAR_CACHE.get_or_call((from_date, to_date), _do_fetch)
        except FMPError as e:
            failure = (time.monotonic(), str(e))
            _CALENDAR_CACHE.get_or_call(failed_key, lambda: failure)
            raise
    finally:
        _CALENDAR_FLIGHT.release()


def _calendar_row_to_latest_earnings(row: dict) -> Optional[Dict[str, Any]]:
    """Map a bulk-calendar row to the ``get_past_earnings()`` 'latest_earnings' row shape —
    ONLY when both actual and estimated EPS are present (about ~30% of calendar rows in
    practice; the rest need the per-symbol detail fetch since the bulk calendar doesn't
    always carry the analyst estimate). Returns None when the estimate is missing."""
    if row.get("eps") is None or row.get("epsEstimated") is None:
        return None
    return {
        "report_date": row.get("date"),
        "reported_eps": row.get("eps"),
        "estimated_eps": row.get("epsEstimated"),
    }


def evaluate_earnings_drift(latest_earnings: Optional[Dict[str, Any]],
                            now: datetime,
                            surprise_min_pct: float,
                            max_days_since_report: int) -> Dict[str, Any]:
    """Pure PEAD evaluation of the latest quarterly earnings row.

    Args:
        latest_earnings: one row from get_past_earnings(...)["earnings"]
            (keys: report_date, reported_eps, estimated_eps, surprise_percent)
            or None when no earnings data exists.
        now: evaluation timestamp (tz-aware).
        surprise_min_pct: minimum EPS beat (%) to trigger.
        max_days_since_report: how fresh the report must be (calendar days).

    Returns dict: is_signal, surprise_pct, days_since_report, report_date,
    reported_eps, estimated_eps, confidence, reason.
    """
    out = {
        "is_signal": False, "surprise_pct": None, "days_since_report": None,
        "report_date": None, "reported_eps": None, "estimated_eps": None,
        "confidence": 0.0, "reason": "",
    }
    if not latest_earnings:
        out["reason"] = "no earnings data"
        return out

    report_date_str = latest_earnings.get("report_date") or latest_earnings.get("fiscal_date_ending")
    if not report_date_str:
        out["reason"] = "no report date"
        return out
    try:
        report_date = datetime.fromisoformat(str(report_date_str).split("T")[0]).replace(tzinfo=timezone.utc)
    except ValueError:
        out["reason"] = f"unparseable report date {report_date_str!r}"
        return out

    surprise_pct = latest_earnings.get("surprise_percent")
    reported = latest_earnings.get("reported_eps")
    estimated = latest_earnings.get("estimated_eps")
    if surprise_pct is None:
        # Shared with DeterministicScorer's PEAD section -- one formula, one
        # place. (Same value as the old inline expression, including the |est|
        # denominator that keeps the sign right on a negative consensus.)
        surprise_pct = _surprise_percent(reported, estimated)
    if surprise_pct is None:
        out["reason"] = "no surprise data"
        return out

    days_since = (now - report_date).days
    out.update({
        "surprise_pct": round(float(surprise_pct), 2),
        "days_since_report": days_since,
        "report_date": report_date.date().isoformat(),
        "reported_eps": reported,
        "estimated_eps": estimated,
    })

    if days_since < 0 or days_since > max_days_since_report:
        out["reason"] = f"report not fresh ({days_since}d > {max_days_since_report}d window)"
        return out
    if float(surprise_pct) < surprise_min_pct:
        out["reason"] = f"surprise {surprise_pct:.1f}% below {surprise_min_pct:.1f}% threshold"
        return out

    # Confidence: base 55, + up to +25 for surprise size (2 pts per surprise %),
    # + up to +10 freshness bonus (full within 3 days of the report).
    confidence = 55.0
    confidence += min(25.0, float(surprise_pct) * 2.0)
    confidence += max(0.0, 10.0 - max(0, days_since - 3) * 2.5)
    out["is_signal"] = True
    out["confidence"] = max(0.0, min(100.0, confidence))
    out["reason"] = "fresh positive earnings surprise"
    return out


class FMPEarningsDrift(ExpertDataExportInterface, AnalysisStatusRenderMixin, MarketExpertInterface):
    """Post-earnings-drift expert: BUY fresh EPS beats, time-boxed hold."""

    RENDER_PENDING_MESSAGE = 'Earnings-drift analysis for {symbol} is queued'
    RENDER_RUNNING_MESSAGE = 'Checking latest earnings surprise for {symbol}...'

    # surprise_min_pct/max_days_since_report directly gate the verdict and the
    # EPS-surprise/days-since/within-window rows a SYMBOL360 card displays.
    # expected_profit_percent/_mode/dynamic_scale only shape a Recommendation
    # field (expected_profit_percent) this expert's export card never renders
    # -- pure position-sizing, not research/explanation.
    EXPORT_RELEVANT_SETTINGS = ("surprise_min_pct", "max_days_since_report")

    @classmethod
    def description(cls) -> str:
        return "BUY fresh positive earnings surprises (post-earnings-announcement drift)"

    def __init__(self, id: int):
        super().__init__(id)
        self._load_expert_instance(id)
        self.logger = get_expert_logger("FMPEarningsDrift", id)

    @classmethod
    def get_settings_definitions(cls) -> Dict[str, Any]:
        return {
            "surprise_min_pct": {
                "type": "float", "required": True, "default": 5.0,
                "description": "Minimum EPS surprise (%) vs estimate to trigger a BUY",
            },
            "max_days_since_report": {
                "type": "int", "required": True, "default": 10,
                "description": "Maximum age (days) of the earnings report to still enter",
            },
            "expected_profit_percent": {
                "type": "float", "required": True, "default": 8.0,
                "description": "Base expected profit %% attached to BUY recommendations. In "
                               "'dynamic' mode this is the floor (surprise at the trigger "
                               "threshold); in 'static' mode it's the flat value for every signal.",
            },
            "expected_profit_mode": {
                "type": "str", "required": False, "default": "static",
                "choices": ["static", "dynamic", "model"],
                "description": "'static': every BUY gets the flat expected_profit_percent. "
                               "'dynamic': expected_profit_percent scales up with how far the "
                               "EPS surprise exceeds surprise_min_pct (see dynamic_scale). "
                               "dynamic_scale=0 makes 'dynamic' numerically identical to 'static'. "
                               "'model': expected_profit_percent comes from "
                               "ba2_experts.analyst_target_model's fundamentals-only price-target "
                               "estimator (P/E x forward EPS) instead of the surprise heuristic -- "
                               "falls back to the flat expected_profit_percent whenever the model "
                               "can't compute one (insufficient estimate coverage, or the implied "
                               "P/E is too extreme to be a real valuation). See "
                               "model_target_method. Default off (static).",
            },
            "model_target_method": {
                "type": "str", "required": False, "default": "forward",
                "choices": ["forward", "trailing", "reported", "reported_2y", "consensus"],
                "description": "Only used when expected_profit_mode='model'. 'forward' anchors "
                               "the P/E multiple on the nearest-FY consensus EPS estimate "
                               "(unbiased on average, validated in "
                               "test_files/probe_analyst_price_target_model.py); 'trailing' "
                               "anchors on trailing TTM reported EPS (lower worst-case, "
                               "persistent low bias). Both read FMP estimates, which are one "
                               "snapshot of today's revisions, so a backtest refuses them. "
                               "'reported' / 'reported_2y' use only reported quarterly EPS "
                               "(TTM grown by its 1-year / annualised 2-year growth) and are "
                               "the methods the GA searches. See ba2_experts."
                               "analyst_target_model's module docstring.",
            },
            "dynamic_scale": {
                "type": "float", "required": False, "default": 0.0,
                "description": "Only used when expected_profit_mode='dynamic'. Added profit %% "
                               "per 1 point the EPS surprise exceeds surprise_min_pct: "
                               "expected_profit = expected_profit_percent + dynamic_scale * "
                               "max(0, surprise_pct - surprise_min_pct). Ignored in 'static' mode.",
            },
            "max_expected_profit_percent": {
                "type": "float", "required": False, "default": 100.0,
                "description": "Hard ceiling on expected_profit_percent, applied after "
                               "static/dynamic/model computation, all three modes. Exists because "
                               "surprise_pct's denominator is the CONSENSUS ESTIMATE, and a "
                               "real earnings beat against a near-zero (or negative) estimate "
                               "produces a mathematically-correct but meaningless surprise -- "
                               "e.g. reported 0.76 vs estimated -0.04 is a genuine beat, but "
                               "'2000% surprise' is not a number 'dynamic' mode should be free "
                               "to scale a price target from. Without this cap that 2026-08-26 "
                               "case reached a 3977% expected_profit_percent live (instance 6, "
                               "SA) -- expected_profit_percent feeds both the expert's own "
                               "target price (TradeActions/TradeConditions) and order-priority "
                               "scoring (TradeRiskManagement.compute_order_priority_score), so "
                               "an uncapped blowup distorts capital allocation across every "
                               "other candidate too, not just this symbol's unreachable TP.",
            },
        }

    # ------------------------------------------------------------------
    # Backtest contract (Phase 1): _gather (provider I/O) + _process (pure).
    # The SAME pair runs live (run_analysis, as_of=None) and in backtest
    # (analyze_as_of, as_of=<date>). _gather threads as_of into the provider so
    # the point-in-time (no-lookahead) fetch and the live latest fetch share one
    # code path; with as_of=None the fetch is byte-identical to the live path.
    # ------------------------------------------------------------------
    _SETTING_KEYS = ("surprise_min_pct", "max_days_since_report", "expected_profit_percent",
                      "expected_profit_mode", "dynamic_scale", "max_expected_profit_percent",
                      "model_target_method")

    def _gather(self, providers: ProviderBundle, as_of: Optional[datetime]) -> Dict[str, Any]:
        symbol = self._gather_symbol
        details_provider = providers.fundamentals_details()
        latest = None
        skip_detail_fetch = False
        # LIVE-ONLY calendar shortcut (see module docstring). Backtest (as_of set) never enters
        # this branch, so grid/backtest results are byte-identical to before this change.
        calendar_branch = as_of is None and isinstance(getattr(details_provider, "base_provider", details_provider),
                                                      FMPCompanyDetailsProvider)
        # Which branch ran is a RECORDED FACT, not something a replay may infer
        # from which observations happen to be on the tape: inferring it would let
        # a missing calendar response silently reroute the replay down the
        # per-symbol branch and call the resulting bundle a match.
        record_branch_flag("earnings_calendar_branch", calendar_branch)
        if calendar_branch:
            try:
                api_key = details_provider.api_key
                max_days = int(self._gather_max_days_since_report)
                # replay_now(as_of): the wall clock live (this branch is live-only,
                # as_of is None), the recorded read when replaying (spec s4).
                now = replay_now(as_of)
                from_date = (now - timedelta(days=max_days)).date().isoformat()
                to_date = now.date().isoformat()
                calendar = _fetch_earnings_calendar_by_symbol(api_key, from_date, to_date)
                row = calendar.get(symbol.upper())
                # The chosen row is what this symbol's decision actually consumed --
                # recorded in its own right (None included: "this symbol did not
                # report in the window" is a fact, not a missing value). It is read
                # out of the already-fetched calendar, so no request is made for it.
                record_observation(
                    provider="fmp", method="earnings_calendar_row",
                    identity={"symbol": symbol.upper(), "from": from_date, "to": to_date},
                    payload=row,
                    # Read out of the in-memory calendar this analysis just
                    # received -- not a fetch of its own.
                    provenance=ReplayStatus.PROVENANCE_MEMO_CACHE)
                if row is None:
                    # No report in the lookback window at all -> definitively no signal;
                    # evaluate_earnings_drift(None, ...) -> "no earnings data" -> HOLD.
                    skip_detail_fetch = True
                else:
                    mapped = _calendar_row_to_latest_earnings(row)
                    if mapped is not None:
                        latest = mapped
                        skip_detail_fetch = True
                    # else: report exists but the calendar is missing the analyst estimate ->
                    # fall through to the per-symbol detail fetch below.
            except ReplayMiss:
                # A replay that cannot serve this branch must STOP, not fall back:
                # falling back would run the other branch and report its bundle as
                # if the calendar branch had produced it.
                raise
            except _CalendarKnownDead as e:
                self.logger.debug(f"Earnings calendar shortcut not used for {symbol}: {e}")
            except Exception as e:  # noqa: BLE001 -- best-effort optimization; never break the run
                self.logger.warning(
                    f"Earnings calendar shortcut failed for {symbol}, falling back to "
                    f"per-symbol fetch: {e}")

        record_branch_flag("earnings_detail_fetch", not skip_detail_fetch)
        if not skip_detail_fetch:
            data = past_earnings_get(
                details_provider, symbol, as_of=as_of,
                frequency="quarterly", lookback_periods=1, format_type="dict")
            if isinstance(data, dict):
                earnings = data.get("earnings") or []
                latest = earnings[0] if earnings else None
        # Live (as_of=None) reads the account/broker quote (the original live
        # source); backtest (as_of set) reads the OHLCV close-at-as_of.
        current_price = self._decision_price(providers, symbol, as_of)
        bundle = {"latest_earnings": latest, "current_price": current_price, "symbol": symbol}
        # Only fetch the model's inputs when expected_profit_mode='model' -- avoids the extra
        # I/O (and disk-cache pressure) on every other run, matching the opt-in/default-off
        # contract. Resolved before _gather by run_analysis/analyze_as_of, mirroring
        # _gather_max_days_since_report.
        if getattr(self, "_gather_expected_profit_mode", "static") == "model":
            bundle["estimator_inputs"] = fetch_estimator_inputs(providers, symbol, as_of,
                                                         method=getattr(self, "_gather_model_target_method", "forward"))
        return bundle

    def _process(self, data_bundle: Dict[str, Any], settings: Dict[str, Any],
                 as_of: Optional[datetime] = None) -> Recommendation:
        now = replay_now(as_of)
        surprise_min = float(settings["surprise_min_pct"])
        max_days = int(settings["max_days_since_report"])
        expected_profit_base = float(settings["expected_profit_percent"])
        # Both declared optional (required=False) with defaults in get_settings_definitions --
        # .get() here mirrors that contract for callers (tests, older configs) that don't pass
        # them, unlike the required settings above which fail loud on a missing key.
        expected_profit_mode = str(settings.get("expected_profit_mode", "static"))
        dynamic_scale = float(settings.get("dynamic_scale", 0.0))
        max_expected_profit = float(settings.get("max_expected_profit_percent", 100.0))
        model_target_method = str(settings.get("model_target_method", "forward"))
        result = evaluate_earnings_drift(data_bundle["latest_earnings"], now, surprise_min, max_days)

        if result["is_signal"]:
            if expected_profit_mode == "model":
                # ba2_experts.analyst_target_model: fundamentals-only P/E x forward-EPS estimate,
                # reusing the SAME max_expected_profit_percent cap as static/dynamic below (one
                # setting, all three modes) rather than a second duplicate cap setting. Falls
                # back to the flat expected_profit_base whenever the model can't compute one
                # (thin estimate coverage, or an anchor P/E too extreme to be a real valuation)
                # -- a BUY must still carry a usable profit number.
                model_out = estimate_price_target(
                    data_bundle.get("estimator_inputs") or {}, current_price=data_bundle["current_price"],
                    method=model_target_method, max_expected_profit_percent=max_expected_profit)
                expected_profit = (model_out["expected_profit_percent"] if model_out is not None
                                   else expected_profit_base)
            elif expected_profit_mode == "dynamic" and result["surprise_pct"] is not None:
                # dynamic_scale=0 is numerically identical to 'static' -- the excess-surprise
                # bonus vanishes and expected_profit collapses to expected_profit_base.
                excess_surprise = max(0.0, float(result["surprise_pct"]) - surprise_min)
                expected_profit = expected_profit_base + dynamic_scale * excess_surprise
            else:
                expected_profit = expected_profit_base
            # HARD CEILING, all three modes ('model' already applied it above, but a plain min()
            # is idempotent so this stays the single source of truth for static/dynamic).
            # surprise_pct's denominator is the analyst estimate, and a genuine beat against a
            # near-zero/negative estimate produces a mathematically-correct but meaningless
            # surprise (see max_expected_profit_percent's own docstring for the live incident
            # this guards against) -- 'dynamic' must not be free to scale a price target off that
            # number, and a misconfigured flat 'static' value is capped too.
            expected_profit = min(expected_profit, max_expected_profit)
            signal, confidence, expected = OrderRecommendation.BUY, result["confidence"], expected_profit
        else:
            signal, confidence, expected = OrderRecommendation.HOLD, 10.0, 0.0

        current_price = data_bundle["current_price"]
        symbol = data_bundle["symbol"]
        # Byte-identical to the pre-refactor live `details` block (golden parity).
        details = f"""Post-Earnings-Drift Analysis for {symbol}

Latest report: {result['report_date'] or 'N/A'} ({result['days_since_report']} days ago)
Reported EPS: {result['reported_eps']}  vs estimate {result['estimated_eps']}
EPS surprise: {result['surprise_pct']}% (threshold {surprise_min}%, freshness window {max_days}d)
Verdict: {result['reason']}

Recommendation: {signal.value}
Confidence: {confidence:.1f}%
"""
        return Recommendation(
            signal=signal, confidence=round(confidence, 1), current_price=current_price,
            details=details, expected_profit_percent=expected,
            raw_outputs={
                "name": "Earnings Drift Analysis", "type": "earnings_drift_analysis",
                "text": details,
                "evaluation": {k: result[k] for k in (
                    "is_signal", "surprise_pct", "days_since_report", "report_date",
                    "reported_eps", "estimated_eps", "reason")},
            })

    def analyze_as_of(self, as_of: Optional[datetime], context: BacktestContext) -> Recommendation:
        """BacktestInterface entry: runs the SAME _gather+_process as the live path.

        _gather reads self._gather_symbol and (on its live calendar-shortcut
        branch) self._gather_max_days_since_report -- both otherwise only ever
        set by run_analysis's live orchestrator. export_symbol_data (SYMBOL360)
        drives this class through analyze_as_of instead of run_analysis, so
        those two attributes must be sourced from the context here too (same
        pattern as FMPRating/FMPInsiderClusterBuy/DeterministicScorer)."""
        self._gather_symbol = context.extra.get("symbol", getattr(self, "_gather_symbol", None))
        self._gather_max_days_since_report = int(context.settings["max_days_since_report"])
        self._gather_expected_profit_mode = context.settings.get("expected_profit_mode", "static")
        self._gather_model_target_method = context.settings.get("model_target_method", "forward")
        bundle = self._gather(context.providers, as_of)
        return self._process(bundle, context.settings, as_of)

    # ------------------------------------------------------- data export
    @staticmethod
    def _fmt_pct(v: Optional[float]) -> str:
        """surprise_pct is None ONLY when evaluate_earnings_drift never reached a
        parseable report date + a computable surprise (no earnings data, no
        report date, an unparseable date, or a surprise_percent() that itself
        returned None) -- a genuine 'nothing to show', not a computed 0.0 (an
        in-line report is a real, meaningful 0.0% surprise)."""
        return f"{v:+.1f}%" if v is not None else "n/a"

    @staticmethod
    def _surprise_signal(v: Optional[float]) -> Optional[str]:
        """Beat/miss on the surprise number itself, independent of
        surprise_min_pct -- the base 'Recommendation' row already carries the
        threshold-gated BUY/HOLD verdict; this is "did they beat or miss at
        all", which is useful context even on a HOLD (e.g. a small beat, or a
        big-but-stale beat -- see the 'Within drift window' row for that
        second gate)."""
        if v is None:
            return None
        return "buy" if v > 0 else ("sell" if v < 0 else "neutral")

    def _build_export_metrics(self, rec: Recommendation,
                              settings: Dict[str, Any]) -> List[ExpertMetric]:
        """SYMBOL360 rows for the Recent Earnings / PEAD card: keep the base
        signal/confidence/details row (the BUY/HOLD verdict itself) and append
        the three inputs that verdict is actually built from -- the EPS
        surprise %, how long ago the report was, and whether it still sits
        inside the freshness window -- so a reader can see WHY the expert did
        or didn't fire without parsing `details`.

        FMPEarningsDrift has exactly ONE Recommendation(...) construction site
        (verified by reading _process in full): the fresh-beat BUY branch and
        the "everything else" HOLD branch both fall through to the same
        `return Recommendation(...)`, and skip is never set on it. rec.skip is
        therefore always False here, so the base row is always the plain
        'Recommendation' summary, never the base class's 'Skipped' fallback --
        unlike FMPRating/FMPInsiderClusterBuy, this expert needs no skip
        branch of its own.

        surprise_pct/days_since_report/report_date/reported_eps/estimated_eps
        all come from evaluate_earnings_drift's `out` dict, which is populated
        BEFORE the freshness/threshold gates run (see FMPEarningsDrift.py) --
        so a stale-but-real beat still reports a real surprise number here,
        only 'Within drift window' flips to No. They are None ONLY on the
        genuine no-data paths (no earnings row at all, no report date, an
        unparseable date, or no computable surprise), never as a stand-in for
        a real 0.0/0d reading.
        """
        base = super()._build_export_metrics(rec, settings)
        ev = (rec.raw_outputs or {}).get("evaluation") or {}
        surprise_pct = ev.get("surprise_pct")
        days_since = ev.get("days_since_report")
        report_date = ev.get("report_date")
        reported_eps = ev.get("reported_eps")
        estimated_eps = ev.get("estimated_eps")
        surprise_min = float(settings["surprise_min_pct"])
        max_days = int(settings["max_days_since_report"])

        surprise_detail = (
            f"Reported {reported_eps} vs estimate {estimated_eps} (threshold {surprise_min:.1f}%)"
            if reported_eps is not None and estimated_eps is not None
            else f"Threshold {surprise_min:.1f}%")
        base.append(ExpertMetric(
            "EPS surprise", surprise_pct, self._fmt_pct(surprise_pct),
            self._surprise_signal(surprise_pct), surprise_detail))

        base.append(ExpertMetric(
            "Days since report", days_since,
            f"{days_since}d ago" if days_since is not None else "n/a",
            None, f"Reported {report_date}" if report_date else None))

        # Recomputed independently of evaluate_earnings_drift's combined
        # is_signal (which also folds in the surprise threshold): this row is
        # ONLY the freshness gate, so a fresh-but-below-threshold beat reads
        # Yes here (and HOLD on the base row), while a stale-but-large beat
        # reads No here (and HOLD on the base row) for the opposite reason.
        within_window = None if days_since is None else (0 <= days_since <= max_days)
        base.append(ExpertMetric(
            "Within drift window", within_window,
            "n/a" if within_window is None else ("Yes" if within_window else "No"),
            None, f"{max_days}-day freshness window"))
        return base

    # ------------------------------------------------------------------
    @staticmethod
    def _require_current_price(bundle: Dict[str, Any]) -> None:
        """The live price guard, run between _gather and _process (unchanged)."""
        if not bundle.get("current_price"):
            raise ValueError(f"Unable to get current price for {bundle['symbol']}")

    def run_analysis(self, symbol: str, market_analysis: MarketAnalysis) -> None:
        """Thin live orchestrator: resolve settings -> _gather(as_of=None) ->
        _process -> persist ExpertRecommendation + AnalysisOutput + state. Runs the
        EXACT same _gather/_process the backtest engine drives via analyze_as_of."""
        self.logger.info(f"Starting earnings-drift analysis for {symbol} (Analysis ID: {market_analysis.id})")
        try:
            market_analysis.status = MarketAnalysisStatus.RUNNING
            update_instance(market_analysis)

            settings = self._resolve_settings(self._SETTING_KEYS)
            self._gather_symbol = symbol
            self._gather_max_days_since_report = settings["max_days_since_report"]
            self._gather_expected_profit_mode = settings.get("expected_profit_mode", "static")
            self._gather_model_target_method = settings.get("model_target_method", "forward")
            providers = self._live_providers()
            # Recorded live analysis (spec step 2): a no-op when capture is off,
            # in which case this is exactly the gather/guard/process sequence it
            # replaces. This body has no early return -- every path either reaches
            # a recommendation or raises, and both are recorded.
            use_case = self._use_case_of(market_analysis)
            with self._analysis_capture(market_analysis, settings, use_case):
                bundle, rec = self._gather_and_process(
                    providers, settings,
                    market_analysis=market_analysis,
                    use_case=use_case,
                    validate=self._require_current_price,
                )

            recommendation_id = add_instance(ExpertRecommendation(
                instance_id=self.id,
                symbol=symbol,
                recommended_action=rec.signal,
                expected_profit_percent=rec.expected_profit_percent,
                price_at_date=rec.current_price,
                details=rec.details,
                confidence=round(rec.confidence, 1),
                risk_level=RiskLevel.MEDIUM,
                time_horizon=TimeHorizon.SHORT_TERM,
                market_analysis_id=market_analysis.id,
                created_at=datetime.now(timezone.utc),
            ))

            session = get_db()
            try:
                session.add(AnalysisOutput(
                    market_analysis_id=market_analysis.id,
                    name=rec.raw_outputs["name"],
                    type=rec.raw_outputs["type"],
                    text=rec.raw_outputs["text"],
                ))
                session.commit()
            finally:
                session.close()

            market_analysis.state = {
                "earnings_drift": {
                    "recommendation": {
                        "signal": rec.signal.value,
                        "confidence": rec.confidence,
                        "expected_profit_percent": rec.expected_profit_percent,
                    },
                    "evaluation": rec.raw_outputs["evaluation"],
                    "settings": {
                        "surprise_min_pct": settings["surprise_min_pct"],
                        "max_days_since_report": settings["max_days_since_report"],
                    },
                    "expert_recommendation_id": recommendation_id,
                    "current_price": rec.current_price,
                    "analysis_timestamp": datetime.now(timezone.utc).isoformat(),
                }
            }
            market_analysis.status = MarketAnalysisStatus.COMPLETED
            update_instance(market_analysis)
            self.logger.info(
                f"Completed earnings-drift analysis for {symbol}: {rec.signal.value} "
                f"({rec.raw_outputs['evaluation']['reason']})")

        except Exception as e:
            self.logger.error(f"Earnings-drift analysis failed for {symbol}: {e}", exc_info=True)
            market_analysis.state = {
                "error": str(e),
                "error_timestamp": datetime.now(timezone.utc).isoformat(),
                "analysis_failed": True,
            }
            market_analysis.status = MarketAnalysisStatus.FAILED
            update_instance(market_analysis)
            raise

    # ------------------------------------------------------------------
    def _render_completed(self, market_analysis: MarketAnalysis) -> None:
        from nicegui import ui
        state = (market_analysis.state or {}).get("earnings_drift")
        if not state:
            with ui.card().classes('w-full p-4'):
                ui.label('No analysis data available').classes('text-grey-7')
            return
        rec = state.get("recommendation", {})
        ev = state.get("evaluation", {})
        with ui.card().classes('w-full p-4'):
            ui.label(f"Post-Earnings-Drift Analysis - {market_analysis.symbol}").classes('text-h6')
            with ui.row().classes('gap-8 mt-2'):
                ui.label(f"Signal: {rec.get('signal', 'N/A')}").classes('text-h6')
                ui.label(f"Confidence: {rec.get('confidence', 0):.1f}%")
                ui.label(f"Surprise: {ev.get('surprise_pct')}%")
                ui.label(f"Reported: {ev.get('report_date')} ({ev.get('days_since_report')}d ago)")
            ui.label(f"Verdict: {ev.get('reason', '')}").classes('text-grey-8 mt-2')
