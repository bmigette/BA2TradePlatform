"""
FMPInsiderClusterBuy Expert

Signal: an insider *cluster buy* — several distinct insiders purchasing the
company's stock on the open market within a short window. A lone purchase can
be noise; multiple officers/directors independently committing capital in the
same period is one of the better-documented bullish signals.

Data: FMPInsiderProvider (Form-4 insider transactions). Only open-market
purchases (``P-Purchase``) count toward the cluster; awards/grants and option
exercises are ignored, and concurrent open-market selling reduces confidence.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ba2_common.core.interfaces import (
    ExpertDataExportInterface, ExpertMetric, MarketExpertInterface,
)
from ba2_common.core.models import AnalysisOutput, ExpertRecommendation, MarketAnalysis
from ba2_common.core.db import add_instance, get_db, update_instance
from ba2_common.core.types import (
    MarketAnalysisStatus, OrderRecommendation, Recommendation, RiskLevel, TimeHorizon,
)
from ba2_common.core.backtest_context import BacktestContext, ProviderBundle
from ba2_common.logger import get_expert_logger
from ba2_experts.expert_mixins import AnalysisStatusRenderMixin
from ba2_experts.analyst_target_model import estimate_price_target, fetch_estimator_inputs
from ba2_providers.cache.cached_get import insider_get
from ba2_providers.fmp_common import _is_hermetic_fmp_history


def detect_insider_cluster(transactions: List[Dict[str, Any]],
                           min_insiders: int,
                           min_total_value: float) -> Dict[str, Any]:
    """Pure cluster-detection over dict-format insider transactions.

    Args:
        transactions: rows from FMPInsiderProvider.get_insider_transactions
            (dict format): each has insider_name, transaction_type, value.
        min_insiders: distinct buyers required for a cluster.
        min_total_value: combined open-market purchase value ($) required.

    Returns dict with: is_cluster, buyer_count, buy_value, sell_value,
    buyers (name -> value), confidence (0-100).
    """
    buyers: Dict[str, float] = {}
    buy_value = 0.0
    sell_value = 0.0
    for t in transactions:
        ttype = (t.get("transaction_type") or "").upper()
        value = abs(float(t.get("value") or 0.0))
        name = (t.get("insider_name") or "").strip()
        if ttype.startswith("P-"):          # open-market purchase
            if value > 0 and name:
                buyers[name] = buyers.get(name, 0.0) + value
                buy_value += value
        elif ttype.startswith("S-"):        # open-market sale
            sell_value += value

    buyer_count = len(buyers)
    is_cluster = buyer_count >= min_insiders and buy_value >= min_total_value

    confidence = 0.0
    if is_cluster:
        # Base 55; +8 per buyer beyond the minimum (cap +24); + up to +15 for
        # purchase size ($1M buys = +5); selling against the cluster subtracts
        # proportionally (full offset when sells match buys).
        confidence = 55.0
        confidence += min(24.0, (buyer_count - min_insiders) * 8.0)
        confidence += min(15.0, (buy_value / 1_000_000.0) * 5.0)
        if buy_value > 0 and sell_value > 0:
            confidence -= min(30.0, (sell_value / buy_value) * 30.0)
        confidence = max(0.0, min(100.0, confidence))

    return {
        "is_cluster": is_cluster,
        "buyer_count": buyer_count,
        "buy_value": buy_value,
        "sell_value": sell_value,
        "buyers": buyers,
        "confidence": confidence,
    }


class FMPInsiderClusterBuy(ExpertDataExportInterface, AnalysisStatusRenderMixin, MarketExpertInterface):
    """Insider cluster-buy expert: BUY when several insiders bought recently."""

    RENDER_PENDING_MESSAGE = 'Insider cluster analysis for {symbol} is queued'
    RENDER_RUNNING_MESSAGE = 'Scanning insider transactions for {symbol}...'

    # lookback_days/min_insiders/min_total_value directly gate cluster
    # detection and shape the buyer-count/buy-value rows a SYMBOL360 card
    # displays. expected_profit_percent only shapes a Recommendation field
    # this expert's export card never renders -- pure position-sizing.
    EXPORT_RELEVANT_SETTINGS = ("lookback_days", "min_insiders", "min_total_value")

    @classmethod
    def description(cls) -> str:
        return "BUY when multiple insiders purchased on the open market within a short window"

    def __init__(self, id: int):
        super().__init__(id)
        self._load_expert_instance(id)
        self.logger = get_expert_logger("FMPInsiderClusterBuy", id)

    @classmethod
    def get_settings_definitions(cls) -> Dict[str, Any]:
        return {
            "lookback_days": {
                "type": "int", "required": True, "default": 30,
                "description": "Window (days) in which the insider purchases must cluster",
            },
            "min_insiders": {
                "type": "int", "required": True, "default": 3,
                "description": "Distinct insiders that must have bought within the window",
            },
            "min_total_value": {
                "type": "float", "required": True, "default": 200000.0,
                "description": "Minimum combined open-market purchase value ($)",
            },
            "expected_profit_percent": {
                "type": "float", "required": True, "default": 10.0,
                "description": "Expected profit %% attached to BUY recommendations. In 'model' "
                               "mode this is only the FALLBACK value used when the model can't "
                               "compute one.",
            },
            "expected_profit_mode": {
                "type": "str", "required": False, "default": "static",
                "choices": ["static", "model"],
                "description": "'static': every cluster BUY gets the flat expected_profit_percent "
                               "(this expert's original, purely-heuristic behaviour -- it has no "
                               "market-data-derived way to size a profit target on its own). "
                               "'model': expected_profit_percent comes from "
                               "ba2_experts.analyst_target_model's fundamentals-only price-target "
                               "estimator (P/E x forward EPS) instead -- falls back to the flat "
                               "expected_profit_percent whenever the model can't compute one "
                               "(insufficient estimate coverage, or the implied P/E is too "
                               "extreme to be a real valuation). Default off (static).",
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
            "max_expected_profit_percent": {
                "type": "float", "required": False, "default": 100.0,
                "description": "Hard ceiling on expected_profit_percent (both modes). In 'model' "
                               "mode a sane anchor P/E can still compound with a large "
                               "following-period EPS growth estimate into an unrealistic "
                               "multi-bagger target; in 'static' mode this simply caps a "
                               "misconfigured flat value. Mirrors FMPEarningsDrift's "
                               "max_expected_profit_percent (added after a live 3977% blowup).",
            },
        }

    # ------------------------------------------------------------------
    # Backtest contract (Phase 1): _gather (provider I/O) + _process (pure).
    # The SAME pair runs live (run_analysis, as_of=None) and in backtest
    # (analyze_as_of, as_of=<date>). _gather threads as_of into the insider
    # provider so the point-in-time (no-lookahead filingDate anchor) fetch and the
    # live latest fetch share one code path; with as_of=None the fetch is
    # byte-identical to the live transactionDate-range behaviour.
    #
    # lookback_days is a SETTING needed at gather time (it bounds the fetch
    # window), so it must be resolved BEFORE _gather and stashed on
    # self._gather_lookback_days: live run_analysis sets it from resolved
    # settings; analyze_as_of sets it from context.settings["lookback_days"].
    # ------------------------------------------------------------------
    _SETTING_KEYS = ("lookback_days", "min_insiders", "min_total_value", "expected_profit_percent",
                      "expected_profit_mode", "model_target_method", "max_expected_profit_percent")

    def _gather(self, providers: ProviderBundle, as_of: Optional[datetime]) -> Dict[str, Any]:
        symbol = self._gather_symbol
        lookback_days = int(self._gather_lookback_days)   # resolved by caller from settings
        insider_provider = providers.insider()
        insider_data = insider_get(
            insider_provider, symbol, as_of=as_of,
            lookback=lookback_days, format_type="dict")
        if not isinstance(insider_data, dict):
            # The provider answers an error as TEXT. Read as "no transactions" it stored a COMPLETED
            # HOLD (UGI, 2026-12-01): fail the analysis instead. A hermetic backtest keeps its
            # behaviour (it cannot fetch, so no vendor failure reaches it).
            if not _is_hermetic_fmp_history():
                raise ValueError(f"Insider transactions of {symbol} are unavailable: {insider_data}")
            insider_data = {"transactions": [], "start_date": "", "end_date": ""}
        # Live (as_of=None) reads the account/broker quote (the original live
        # source); backtest (as_of set) reads the OHLCV close-at-as_of.
        current_price = self._decision_price(providers, symbol, as_of)
        bundle = {"insider_data": insider_data, "current_price": current_price, "symbol": symbol}
        # Only fetch the model's inputs when expected_profit_mode='model' -- opt-in I/O,
        # matching the default-off contract. Resolved before _gather by run_analysis/
        # analyze_as_of, mirroring _gather_lookback_days.
        if getattr(self, "_gather_expected_profit_mode", "static") == "model":
            bundle["estimator_inputs"] = fetch_estimator_inputs(providers, symbol, as_of,
                                                         method=getattr(self, "_gather_model_target_method", "forward"))
        return bundle

    def _process(self, data_bundle: Dict[str, Any], settings: Dict[str, Any],
                 as_of: Optional[datetime] = None) -> Recommendation:
        rec = self._calculate_recommendation(
            data_bundle["insider_data"], int(settings["min_insiders"]),
            float(settings["min_total_value"]), float(settings["expected_profit_percent"]),
            expected_profit_mode=str(settings.get("expected_profit_mode", "static")),
            model_target_method=str(settings.get("model_target_method", "forward")),
            max_expected_profit_percent=float(settings.get("max_expected_profit_percent", 100.0)),
            estimator_inputs=data_bundle.get("estimator_inputs"),
            current_price=data_bundle["current_price"])
        return Recommendation(
            signal=rec["signal"], confidence=round(rec["confidence"], 1),
            current_price=data_bundle["current_price"], details=rec["details"],
            expected_profit_percent=rec["expected_profit_percent"],
            raw_outputs={"name": "Insider Cluster Analysis", "type": "insider_cluster_analysis",
                         "text": rec["details"], "cluster": rec["cluster"]})

    def analyze_as_of(self, as_of: datetime, context: BacktestContext) -> Recommendation:
        """BacktestInterface entry: resolve the gather-time lookback (needed BEFORE
        _gather to bound the fetch window) then run the SAME _gather+_process as live."""
        self._gather_symbol = context.extra.get("symbol", getattr(self, "_gather_symbol", None))
        self._gather_lookback_days = int(context.settings["lookback_days"])
        self._gather_expected_profit_mode = context.settings.get("expected_profit_mode", "static")
        self._gather_model_target_method = context.settings.get("model_target_method", "forward")
        bundle = self._gather(context.providers, as_of)
        return self._process(bundle, context.settings, as_of)

    def _calculate_recommendation(self, insider_data: Dict[str, Any],
                                  min_insiders: int, min_total_value: float,
                                  expected_profit: float, *,
                                  expected_profit_mode: str = "static",
                                  model_target_method: str = "forward",
                                  max_expected_profit_percent: float = 100.0,
                                  estimator_inputs: Optional[Dict[str, Any]] = None,
                                  current_price: Optional[float] = None) -> Dict[str, Any]:
        cluster = detect_insider_cluster(
            insider_data.get("transactions", []), min_insiders, min_total_value)

        if cluster["is_cluster"]:
            signal = OrderRecommendation.BUY
            confidence = cluster["confidence"]
            if expected_profit_mode == "model":
                # ba2_experts.analyst_target_model: fundamentals-only P/E x forward-EPS estimate,
                # replacing this expert's original flat constant with an actual market-data-
                # derived figure. Falls back to the flat expected_profit whenever the model
                # can't compute one (insufficient estimate coverage, or an anchor P/E too
                # extreme to be a real valuation) -- a cluster BUY must still carry a usable
                # profit number, exactly as it always has.
                model_out = estimate_price_target(
                    estimator_inputs or {}, current_price=current_price,
                    method=model_target_method,
                    max_expected_profit_percent=max_expected_profit_percent)
                expected = model_out["expected_profit_percent"] if model_out is not None \
                    else expected_profit
            else:
                expected = expected_profit
        else:
            signal = OrderRecommendation.HOLD
            confidence = 10.0
            expected = 0.0

        buyer_lines = "\n".join(
            f"- {name}: ${value:,.0f}" for name, value in
            sorted(cluster["buyers"].items(), key=lambda kv: -kv[1])
        ) or "- none"

        details = f"""Insider Cluster-Buy Analysis ({insider_data.get('start_date', '')[:10]} to {insider_data.get('end_date', '')[:10]})

Open-market buyers: {cluster['buyer_count']} (minimum {min_insiders})
Combined purchase value: ${cluster['buy_value']:,.0f} (minimum ${min_total_value:,.0f})
Open-market sales in window: ${cluster['sell_value']:,.0f}

Buyers:
{buyer_lines}

Cluster detected: {cluster['is_cluster']}
Recommendation: {signal.value}
Confidence: {confidence:.1f}%
"""
        return {
            "signal": signal,
            "confidence": confidence,
            "expected_profit_percent": expected,
            "details": details,
            "cluster": cluster,
        }

    # ------------------------------------------------------- data export
    def _build_export_metrics(self, rec: Recommendation,
                              settings: Dict[str, Any]) -> List[ExpertMetric]:
        """SYMBOL360 per-symbol breakdown: cluster verdict, aggregate
        buy/sell value, and one row per individual open-market buyer.

        No skip guard needed here: unlike DeterministicScorer (which SKIPs on
        thin OHLCV history), _process/_calculate_recommendation above never
        sets skip=True -- a failed insider read raises in _gather, and an answer
        without transactions is an empty list, which
        detect_insider_cluster resolves to a real (not skipped) HOLD with
        buyer_count=0. rec.skip is therefore always False for this expert;
        the base class's skip branch would be dead code here.

        None-safety note (calibration check against the plan sketch):
        detect_insider_cluster (this module, above) is a pure deterministic
        aggregation -- buyer_count/buy_value/sell_value/buyers/is_cluster are
        ALWAYS computed as real values (0/0.0/{}/False when there's no
        matching data), never left as None/absent keys. So `.get(key, 0)`
        below is a genuine "0 was computed" default, not a None-coerced-to-0
        bug -- there is nothing to distinguish "absent" from "zero" for these
        fields. The `or {}` on `cluster` itself is purely defensive (raw_outputs
        is always populated by _process in practice)."""
        raw = rec.raw_outputs or {}
        cluster = raw.get("cluster") or {}

        is_cluster = cluster.get("is_cluster", False)
        buyer_count = cluster.get("buyer_count", 0)
        buy_value = cluster.get("buy_value", 0.0)
        sell_value = cluster.get("sell_value", 0.0)

        out = [
            ExpertMetric("Cluster detected", is_cluster,
                        "Yes" if is_cluster else "No",
                        "buy" if is_cluster else "neutral"),
            ExpertMetric("Open-market buyers", buyer_count, str(buyer_count)),
            ExpertMetric("Buy value", buy_value, f"${buy_value:,.0f}"),
            # No signal tag here (was "sell" when sell_value > buy_value): this
            # expert's Recommendation.signal is structurally ONLY ever BUY (a
            # cluster was detected) or HOLD (see the class docstring above --
            # rec.skip is always False and there is no SELL branch anywhere in
            # _calculate_recommendation). Tagging this row "sell" implied a
            # directional signal the expert can't actually produce, reading as
            # contradictory next to an overall HOLD badge. Heavy insider
            # selling is shown as context (compensation/diversification sales
            # are routine and not inherently bearish), not as a signal.
            ExpertMetric("Sell value", sell_value, f"${sell_value:,.0f}", None,
                        "Informational only -- this expert signals BUY (cluster "
                        "detected) or HOLD, never SELL." if sell_value > 0 else None),
        ]
        for name, value in sorted((cluster.get("buyers") or {}).items(),
                                  key=lambda kv: -kv[1]):
            out.append(ExpertMetric(f"Buyer: {name}", value, f"${value:,.0f}", "buy"))
        return out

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
        self.logger.info(f"Starting insider-cluster analysis for {symbol} (Analysis ID: {market_analysis.id})")
        try:
            market_analysis.status = MarketAnalysisStatus.RUNNING
            update_instance(market_analysis)

            settings = self._resolve_settings(self._SETTING_KEYS)
            lookback_days = int(settings["lookback_days"])
            min_insiders = int(settings["min_insiders"])
            min_total_value = float(settings["min_total_value"])

            self._gather_symbol = symbol
            self._gather_lookback_days = lookback_days   # gather-time fetch window
            self._gather_expected_profit_mode = settings.get("expected_profit_mode", "static")
            self._gather_model_target_method = settings.get("model_target_method", "forward")
            providers = self._live_providers()
            # Recorded live analysis (spec step 2): a no-op when capture is off,
            # in which case this is exactly the gather/guard/process sequence it
            # replaces. This body has no early return -- _process never sets
            # skip=True for this expert (see _build_export_metrics), so every path
            # either reaches a recommendation or raises, and both are recorded.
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
                time_horizon=TimeHorizon.MEDIUM_TERM,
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

            cluster = rec.raw_outputs["cluster"]
            market_analysis.state = {
                "insider_cluster": {
                    "recommendation": {
                        "signal": rec.signal.value,
                        "confidence": rec.confidence,
                        "expected_profit_percent": rec.expected_profit_percent,
                    },
                    "cluster": {
                        "is_cluster": cluster["is_cluster"],
                        "buyer_count": cluster["buyer_count"],
                        "buy_value": cluster["buy_value"],
                        "sell_value": cluster["sell_value"],
                        "buyers": cluster["buyers"],
                    },
                    "settings": {
                        "lookback_days": lookback_days,
                        "min_insiders": min_insiders,
                        "min_total_value": min_total_value,
                    },
                    "expert_recommendation_id": recommendation_id,
                    "current_price": rec.current_price,
                    "analysis_timestamp": datetime.now(timezone.utc).isoformat(),
                }
            }
            market_analysis.status = MarketAnalysisStatus.COMPLETED
            update_instance(market_analysis)
            self.logger.info(
                f"Completed insider-cluster analysis for {symbol}: {rec.signal.value} "
                f"({cluster['buyer_count']} buyers, ${cluster['buy_value']:,.0f})")

        except Exception as e:
            self.logger.error(f"Insider-cluster analysis failed for {symbol}: {e}", exc_info=True)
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
        state = (market_analysis.state or {}).get("insider_cluster")
        if not state:
            with ui.card().classes('w-full p-4'):
                ui.label('No analysis data available').classes('text-grey-7')
            return
        rec = state.get("recommendation", {})
        cluster = state.get("cluster", {})
        with ui.card().classes('w-full p-4'):
            ui.label(f"Insider Cluster Analysis - {market_analysis.symbol}").classes('text-h6')
            with ui.row().classes('gap-8 mt-2'):
                ui.label(f"Signal: {rec.get('signal', 'N/A')}").classes('text-h6')
                ui.label(f"Confidence: {rec.get('confidence', 0):.1f}%")
                ui.label(f"Buyers: {cluster.get('buyer_count', 0)}")
                ui.label(f"Bought: ${cluster.get('buy_value', 0):,.0f}")
                ui.label(f"Sold: ${cluster.get('sell_value', 0):,.0f}")
            buyers = cluster.get("buyers", {})
            if buyers:
                with ui.column().classes('mt-2'):
                    ui.label('Open-market buyers:').classes('text-bold')
                    for name, value in sorted(buyers.items(), key=lambda kv: -kv[1]):
                        ui.label(f"  {name}: ${value:,.0f}").classes('text-grey-8')
