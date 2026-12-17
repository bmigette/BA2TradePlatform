"""DeterministicScorer — LLM-free multi-section scoring expert.

Reproduces a TradingAgents-style verdict (BUY/SELL/HOLD + profit target) with
pure local math, zero LLM calls. Sections:

  TECHNICAL   (momentum 12-1 vol-adjusted, SMA200 trend, RSI14 mean-reversion,
               Donchian breakout; ADX routes trend vs mean-reversion emphasis)
  FUNDAMENTAL (Piotroski F-Score, quality, value, growth acceleration;
               Altman Z distress = hard veto)
  ANALYST     (dated FMP/FinnHub rating revisions, recency-decayed; OPTIONAL,
               weight defaults to 0 — ratings lag price and double-count momentum)
  MACRO       (deterministic regime composite used as an exposure multiplier)

final = tanh(Σ wᵢ·sectionᵢ / k_compress) → vetoes → × regime exposure
BUY if final > +θ_buy, SELL if final < −θ_sell (Schmitt trigger, hysteresis).
Target = price ± k_target·ATR14. Every weight/period/threshold is an
ExpertSetting (hand-tunable in the UI, GA-optimizable by the testplatform).

Design doc: docs/plans/2026-08-07-deterministic-scorer-expert.md
Research:   workspace/ba2/research-deterministic-scoring.md
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ba2_common.core.interfaces import (
    ExpertDataExportInterface, ExpertMetric, MarketExpertInterface,
)
from ba2_common.core.models import MarketAnalysis, AnalysisOutput, ExpertRecommendation
from ba2_common.core.db import get_db, update_instance, add_instance
from ba2_common.core.types import (
    MarketAnalysisStatus, OrderRecommendation, Recommendation, RiskLevel, TimeHorizon,
)
from ba2_common.core.backtest_context import BacktestContext, ProviderBundle
from ba2_common.core.replay import record_branch_flag, replay_now
from ba2_common.logger import get_expert_logger
from ba2_experts.expert_mixins import AnalysisStatusRenderMixin, FMPApiKeyMixin
from ba2_experts.analyst_target_model import estimate_price_target, fetch_estimator_inputs

from . import data
from . import explain
from .technical import technical_score
from .fundamental import (fundamental_score, piotroski_f_score,
                          piotroski_f_score_detail, altman_z_and_variant,
                          altman_z_detail, growth_acceleration,
                          growth_acceleration_detail,
                          DEF_QUALITY_K, DEF_QUALITY_NEUTRAL_ROE,
                          DEF_VALUE_K, DEF_VALUE_NEUTRAL_YIELD)
from .analyst import (analyst_section_score, DEF_AW_GRADES, DEF_AW_TARGETS,
                      DEF_TARGET_WINDOW_DAYS, DEF_TARGET_SCALE, DEF_MIN_TARGETS)
from ba2_experts.earnings_surprise import pead_score
from .macro import (trend_score, vix_score, sahm_score, credit_score,
                    yield_curve_score, regime_composite, DEF_MW, DEF_YC_SCALE,
                    DEF_M_FLOOR, DEF_HARD_RISKOFF)
from ba2_common.core.knowability import require_decision_price
from .combine import (final_score, schmitt_trigger, atr_target_price,
                      atr_stop_price, resolve_target_price, confidence_from_score,
                      DEF_W_TECHNICAL, DEF_W_FUNDAMENTAL, DEF_W_ANALYST,
                      DEF_K_COMPRESS, DEF_THETA_BUY, DEF_THETA_SELL,
                      DEF_K_STOP, DEF_K_TARGET, DEF_VETO_CAP, DEF_W_EARNINGS,
                      DEF_MACRO_SHORT_SIDE, MACRO_SHORT_SIDE_VALUES)


class DeterministicScorer(ExpertDataExportInterface, AnalysisStatusRenderMixin,
                          FMPApiKeyMixin, MarketExpertInterface):
    """Deterministic multi-section scoring expert (no LLM)."""

    RENDER_PENDING = "Deterministic scoring queued…"
    RENDER_RUNNING = "Computing technical/fundamental/macro scores…"

    # SYMBOL360's export card only shows the Technical/Fundamental/Macro
    # section scores + the fundamental snapshot rows (F-Score, Altman Z,
    # quality/value/growth) -- see _build_export_metrics below. Excludes
    # every SUB-detail knob that only feeds a section this card never
    # renders a breakdown row for: analyst_*/aw_* and earnings_*/PEAD-window
    # sub-settings have no corresponding metric row, and atr_period/k_stop/
    # k_target/target_from_score only shape the ATR target/stop levels,
    # which this research card doesn't display either.
    #
    # w_analyst/w_earnings themselves are KEPT despite that, unlike their
    # sub-settings: final_score() (combine.py) combines technical/
    # fundamental/analyst/earnings/macro via ONE weighted average into
    # rec.signal/rec.confidence, and _render_export_card renders THOSE two
    # fields (the header badge + confidence label) for every card
    # regardless of what _build_export_metrics returns -- so w_analyst/
    # w_earnings change the displayed header exactly like w_technical/
    # w_fundamental/w_macro do (all five are the same kind of top-level
    # weight in the same formula), even though this card shows no separate
    # Analyst/Earnings section for their own sub-detail knobs to tune.
    EXPORT_RELEVANT_SETTINGS = (
        "w_technical", "w_fundamental", "w_analyst", "w_earnings",
        "macro_mode", "m_floor", "hard_riskoff", "macro_short_side", "macro_gate_min", "w_macro",
        "k_compress", "theta_buy", "theta_sell", "veto_cap", "skip_on_missing_section",
        "mom_lookback_days", "mom_skip_days", "vol_window", "sma_trend_period",
        "rsi_period", "donchian_period", "adx_period", "adx_gate", "adx_rsi_boost",
        "tw_mom", "tw_d200", "tw_rsi", "tw_don",
        "scale_momvol", "scale_d200", "scale_rsi",
        "fw_piotroski", "fw_quality", "fw_value", "fw_growth",
        "z_veto", "z_veto_adjusted", "altman_variant",
        "fscore_disqualify", "scale_accel", "fundamentals_max_age_days",
        "mw_trend_index", "mw_vix", "mw_credit", "mw_yield_curve", "mw_sahm",
        "vix_calm", "vix_stress", "yc_scale", "index_symbol",
        "min_history_days",
    )

    # TRADE-FREQUENCY OBJECTIVE for this expert only (2026-08-09). The platform default is a 12/yr
    # hard floor with full credit at 30/yr, which suits a high-turnover screener expert. This one
    # gates entries on AGREEMENT across five sections (analyst / earnings / fundamental / macro /
    # technical), so its natural cadence is much slower; judged on the default objective a perfectly
    # good monthly config is disqualified outright rather than ranked below a busier one.
    #
    # Declared per-expert rather than changed globally on purpose: these two thresholds re-scale the
    # fitness of EVERY config between the floor and the ramp, so moving them for everyone would make
    # this grid incomparable with the jobs already completed on the default objective.
    # Read by strategy_fitness._consistent_annual_return via the results dict, which
    # daily_backtest_handler stamps from these attributes.
    car_hard_min_trades_per_year: float = 8.0
    car_min_trades_per_year: float = 20.0

    # Written with the class default by a deploy whose payload omits them (see
    # ba2_common.core.deploy_parity.explicit_default_settings): an equity payload leaves
    # macro_short_side out, and a "mirror" left by an earlier option deploy must not survive.
    # The interface's keys follow (it requires a subclass tuple to repeat them).
    DEPLOY_EXPLICIT_DEFAULT_SETTINGS = ("macro_short_side",) + MarketExpertInterface.DEPLOY_EXPLICIT_DEFAULT_SETTINGS

    def __init__(self, id: int):
        super().__init__(id)
        self.logger = get_expert_logger(self.__class__.__name__, id)

    # ------------------------------------------------------------------ meta
    @classmethod
    def description(cls) -> str:
        return ("Deterministic multi-section scorer (no LLM): technical momentum/trend, "
                "fundamental quality/value/F-Score, optional analyst revisions, macro "
                "regime exposure — weighted into a BUY/SELL/HOLD verdict with an "
                "ATR-based profit target. All weights tunable.")

    @classmethod
    def get_expert_properties(cls) -> Dict[str, Any]:
        return {"can_recommend_instruments": False}

    @classmethod
    def get_settings_definitions(cls) -> Dict[str, Any]:
        return {
            # ---- section weights (normalized internally) ----
            "w_technical": {"type": "float", "required": False, "default": DEF_W_TECHNICAL,
                            "description": "Weight of the TECHNICAL section"},
            "w_fundamental": {"type": "float", "required": False, "default": DEF_W_FUNDAMENTAL,
                              "description": "Weight of the FUNDAMENTAL section"},
            "w_analyst": {"type": "float", "required": False, "default": DEF_W_ANALYST,
                          "description": "Weight of the ANALYST section (0 = disabled; ratings lag price)"},
            "macro_mode": {"type": "str", "required": False, "default": "multiply",
                           "valid_values": ["multiply", "gate", "input", "off"],
                           "description": "How the macro regime acts: multiply=exposure scaler, gate=block in bad regime, input=4th weighted section, off"},
            "m_floor": {"type": "float", "required": False, "default": 0.25,
                        "description": "Minimum exposure multiplier in multiply mode"},
            "hard_riskoff": {"type": "float", "required": False, "default": -0.75,
                             "description": "Regime below this forces exposure to 0"},
            "macro_short_side": {"type": "str", "required": False, "default": DEF_MACRO_SHORT_SIDE,
                                 "valid_values": list(MACRO_SHORT_SIDE_VALUES),
                                 "description": "Multiply mode, SELL side: same=scale negative scores by the "
                                                "same regime multiplier as longs (a bearish regime mutes "
                                                "SELLs); mirror=scale them by the multiplier of the "
                                                "opposite regime (a bearish regime amplifies SELLs, a "
                                                "bullish one damps them; hard risk-off no longer zeroes "
                                                "shorts, a hard risk-on above -hard_riskoff does)"},
            "macro_gate_min": {"type": "float", "required": False, "default": -0.5,
                               "description": "Gate mode: regime below this flattens bullish signals"},
            "w_macro": {"type": "float", "required": False, "default": 0.2,
                        "description": "Macro weight (input mode only)"},
            # ---- decision ----
            "k_compress": {"type": "float", "required": False, "default": DEF_K_COMPRESS,
                           "description": "tanh compression scale on the weighted raw score"},
            "theta_buy": {"type": "float", "required": False, "default": DEF_THETA_BUY,
                          "description": "BUY threshold on the final score"},
            "theta_sell": {"type": "float", "required": False, "default": DEF_THETA_SELL,
                           "description": "SELL threshold (negative side) on the final score"},
            "veto_cap": {"type": "float", "required": False, "default": DEF_VETO_CAP,
                         "description": "Max score allowed when a hard veto (Altman distress) fires. "
                                        "0 blocks the entry; go negative only if you want vetoed names shortable"},
            "skip_on_missing_section": {"type": "str", "required": False, "default": "skip",
                                        "valid_values": ["skip", "neutral"],
                                        "description": "Missing section: skip=renormalize over the available ones, "
                                                       "neutral=keep its weight at score 0 (drags toward flat)"},
            "w_earnings": {"type": "float", "required": False, "default": DEF_W_EARNINGS,
                           "description": "Weight of the EARNINGS/PEAD section (0 = disabled). "
                                          "Shares its maths with FMPEarningsDrift, which trades the "
                                          "same signal standalone — let the grid say whether it also "
                                          "adds value inside the composite"},
            "earnings_drift_window_days": {"type": "int", "required": False, "default": 75,
                                           "description": "Days after the report beyond which the drift is treated as spent"},
            "earnings_halflife_days": {"type": "int", "required": False, "default": 25,
                                       "description": "Half-life of the post-announcement decay"},
            "earnings_scale_pct": {"type": "float", "required": False, "default": 5.0,
                                   "description": "Surprise %% saturating the tanh (fallback when SUE has no history)"},
            "earnings_use_sue": {"type": "bool", "required": False, "default": True,
                                 "description": "Standardize the surprise by the name's OWN past dispersion (SUE) "
                                                "so a 3%% beat means the same for a utility and a biotech"},
            # ---- technical sub-settings ----
            "mom_lookback_days": {"type": "int", "required": False, "default": 252,
                                  "description": "Momentum lookback (trading days)"},
            "mom_skip_days": {"type": "int", "required": False, "default": 21,
                              "description": "Skip the most recent N days of momentum (short-term reversal)"},
            "vol_window": {"type": "int", "required": False, "default": 63,
                           "description": "Realized-vol window for vol-adjusted momentum"},
            "sma_trend_period": {"type": "int", "required": False, "default": 200,
                                 "description": "Trend SMA period"},
            "rsi_period": {"type": "int", "required": False, "default": 14,
                           "description": "RSI period"},
            "donchian_period": {"type": "int", "required": False, "default": 20,
                                "description": "Donchian channel period"},
            "adx_period": {"type": "int", "required": False, "default": 14,
                           "description": "ADX period"},
            "adx_gate": {"type": "float", "required": False, "default": 25.0,
                         "description": "ADX >= gate means trending (shifts weight to trend signals)"},
            "adx_rsi_boost": {"type": "float", "required": False, "default": 2.0,
                              "description": "RSI weight multiplier when NOT trending"},
            "tw_mom": {"type": "float", "required": False, "default": 0.45,
                       "description": "Technical sub-weight: vol-adjusted momentum"},
            "tw_d200": {"type": "float", "required": False, "default": 0.25,
                        "description": "Technical sub-weight: distance to trend SMA"},
            "tw_rsi": {"type": "float", "required": False, "default": 0.15,
                       "description": "Technical sub-weight: RSI mean-reversion"},
            "tw_don": {"type": "float", "required": False, "default": 0.15,
                       "description": "Technical sub-weight: Donchian breakout"},
            "scale_momvol": {"type": "float", "required": False, "default": 1.5,
                             "description": "tanh scale for vol-adjusted momentum"},
            "scale_d200": {"type": "float", "required": False, "default": 0.15,
                           "description": "tanh scale for distance-to-SMA"},
            "scale_rsi": {"type": "float", "required": False, "default": 15.0,
                          "description": "tanh scale for RSI deviation from 50"},
            # ---- fundamental sub-settings ----
            "fw_piotroski": {"type": "float", "required": False, "default": 0.25,
                             "description": "Fundamental sub-weight: Piotroski F-Score"},
            "fw_quality": {"type": "float", "required": False, "default": 0.30,
                           "description": "Fundamental sub-weight: quality (ROE/GP/A)"},
            "fw_value": {"type": "float", "required": False, "default": 0.25,
                         "description": "Fundamental sub-weight: value (EV/EBIT, FCF yield)"},
            "fw_growth": {"type": "float", "required": False, "default": 0.20,
                          "description": "Fundamental sub-weight: growth acceleration"},
            "z_veto": {"type": "float", "required": False, "default": 1.8,
                       "description": "Original Altman Z below this = hard distress veto"},
            "z_veto_adjusted": {"type": "float", "required": False, "default": 1.1,
                                "description": "Z'' (adjusted, non-manufacturers) distress cutoff — a DIFFERENT "
                                               "scale from the original Z, hence its own threshold"},
            "altman_variant": {"type": "str", "required": False, "default": "auto",
                               "valid_values": ["auto", "original", "adjusted"],
                               "description": "Altman variant: auto picks original when a market cap is available"},
            "fscore_disqualify": {"type": "int", "required": False, "default": 0,
                                  "description": "F-Score <= this = disqualify (0 = off)"},
            "scale_accel": {"type": "float", "required": False, "default": 0.05,
                            "description": "tanh scale for growth acceleration"},
            "fundamentals_max_age_days": {"type": "int", "required": False, "default": 450,
                                          "description": "Ignore fundamentals whose FILING is older than this "
                                                         "(0 = off). Statements are fetched ANNUALLY, so a full "
                                                         "cycle plus filing lag is ~400d: the plan's 180d would "
                                                         "blank the section for 8 months out of every 12"},
            # ---- analyst sub-settings ----
            "analyst_window_days": {"type": "int", "required": False, "default": 90,
                                    "description": "Trailing window for rating revisions"},
            "analyst_recency_halflife_days": {"type": "int", "required": False, "default": 30,
                                              "description": "Exponential recency-decay halflife"},
            "aw_grades": {"type": "float", "required": False, "default": DEF_AW_GRADES,
                          "description": "ANALYST sub-weight: rating-revision momentum"},
            "aw_targets": {"type": "float", "required": False, "default": DEF_AW_TARGETS,
                           "description": "ANALYST sub-weight: price-target upside + revision drift"},
            "analyst_target_window_days": {"type": "int", "required": False, "default": DEF_TARGET_WINDOW_DAYS,
                                           "description": "Trailing window of dated analyst price targets"},
            "analyst_target_scale": {"type": "float", "required": False, "default": DEF_TARGET_SCALE,
                                     "description": "Implied upside saturating the tanh (0.20 = 20%%)"},
            "analyst_min_targets": {"type": "int", "required": False, "default": DEF_MIN_TARGETS,
                                    "description": "Minimum targets in the window; below this the leg is dropped "
                                                   "(a 1-2 analyst consensus is noise dressed as agreement)"},
            # ---- macro sub-weights ----
            "mw_trend_index": {"type": "float", "required": False, "default": DEF_MW["trend_index"],
                               "description": "Macro weight: index trend vs SMA200"},
            "mw_vix": {"type": "float", "required": False, "default": DEF_MW["vix"],
                       "description": "Macro weight: VIX level"},
            "mw_credit": {"type": "float", "required": False, "default": DEF_MW["credit"],
                          "description": "Macro weight: HY credit OAS"},
            "mw_yield_curve": {"type": "float", "required": False, "default": DEF_MW["yield_curve"],
                               "description": "Macro weight: 10y-3m yield curve"},
            "mw_sahm": {"type": "float", "required": False, "default": DEF_MW["sahm"],
                        "description": "Macro weight: Sahm rule unemployment"},
            "vix_calm": {"type": "float", "required": False, "default": 15.0,
                         "description": "VIX at/below this = calm (+1)"},
            "vix_stress": {"type": "float", "required": False, "default": 30.0,
                           "description": "VIX at/above this = stressed (-1)"},
            # 0.5 since 2026-11-09 (it said 0.005 before, which saturated the tanh on ~96% of
            # days). Every instance and stored backtest from before keeps 0.005: the alembic
            # migration c4e7a9d2f1b8 pins the live instances, and
            # ba2_common.core.legacy_setting_defaults pins stored backtest configs.
            "yc_scale": {"type": "float", "required": False, "default": DEF_YC_SCALE,
                         "description": "10y-3m spread in PERCENT at which the yield-curve "
                                        "tanh reaches 0.76 (0.5 = 50bp)"},
            "index_symbol": {"type": "str", "required": False, "default": "SPY",
                             "description": "Index symbol for the macro trend input"},
            # ---- targets / exits ----
            "atr_period": {"type": "int", "required": False, "default": 14,
                           "description": "ATR period"},
            "k_stop": {"type": "float", "required": False, "default": DEF_K_STOP,
                       "description": "Stop distance in ATR multiples (hint for the risk manager)"},
            "k_target": {"type": "float", "required": False, "default": DEF_K_TARGET,
                         "description": "Profit target in ATR multiples"},
            "target_from_score": {"type": "bool", "required": False, "default": False,
                                  "description": "Stretch the target multiple up to +30% with |final score|"},
            "use_model_target": {
                "type": "bool", "required": False, "default": False,
                "description": "BUY only: replace the ATR target price with "
                               "ba2_experts.analyst_target_model's fundamentals-only "
                               "price-target estimate (P/E x forward EPS) whenever it can "
                               "compute one -- atr_target_price is pure price-volatility, "
                               "unrelated to fundamental valuation. Falls back to the ATR "
                               "target when the model can't compute one (insufficient "
                               "estimate coverage, or an anchor P/E too extreme to be a real "
                               "valuation). SELL/short target and the stop price are always "
                               "ATR-based regardless of this setting -- the estimator is an "
                               "intrinsically bullish valuation, there is no equivalent "
                               "downside-target concept here. Default off.",
            },
            "model_target_method": {
                "type": "str", "required": False, "default": "forward",
                "choices": ["forward", "trailing", "reported", "reported_2y", "consensus"],
                "description": "Only used when use_model_target=true. 'forward' anchors the "
                               "P/E multiple on the nearest-FY consensus EPS estimate "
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
                "description": "Only used when use_model_target=true. Hard ceiling on the "
                               "model's implied profit % (target capped at 2x price by "
                               "default) -- a sane anchor P/E can still compound with a large "
                               "following-period EPS growth estimate into an unrealistic "
                               "multi-bagger target. Mirrors FMPEarningsDrift's "
                               "max_expected_profit_percent (added after a live 3977% blowup).",
            },
            # ---- data policy ----
            "min_history_days": {"type": "int", "required": False, "default": 260,
                                 "description": "Min OHLCV bars required (else SKIP)"},
        }

    _SETTING_KEYS = (
        "w_technical", "w_fundamental", "w_analyst", "macro_mode", "m_floor",
        "hard_riskoff", "macro_short_side", "macro_gate_min", "w_macro",
        "k_compress", "theta_buy", "theta_sell", "veto_cap", "skip_on_missing_section",
        "w_earnings", "earnings_drift_window_days", "earnings_halflife_days",
        "earnings_scale_pct", "earnings_use_sue",
        "mom_lookback_days", "mom_skip_days", "vol_window", "sma_trend_period",
        "rsi_period", "donchian_period", "adx_period", "adx_gate", "adx_rsi_boost",
        "tw_mom", "tw_d200", "tw_rsi", "tw_don",
        "scale_momvol", "scale_d200", "scale_rsi",
        "fw_piotroski", "fw_quality", "fw_value", "fw_growth",
        "z_veto", "z_veto_adjusted", "altman_variant",
        "fscore_disqualify", "scale_accel", "fundamentals_max_age_days",
        "analyst_window_days", "analyst_recency_halflife_days",
        "aw_grades", "aw_targets", "analyst_target_window_days",
        "analyst_target_scale", "analyst_min_targets",
        "mw_trend_index", "mw_vix", "mw_credit",
        "mw_yield_curve", "mw_sahm",
        "vix_calm", "vix_stress", "yc_scale", "index_symbol",
        "atr_period", "k_stop", "k_target", "target_from_score",
        "min_history_days",
        "use_model_target", "model_target_method", "max_expected_profit_percent",
    )

    # ------------------------------------------------------- backtest entry
    def analyze_as_of(self, as_of: datetime, context: "BacktestContext") -> Recommendation:
        """Pin the _gather inputs from the CONTEXT before delegating.

        _gather reads w_analyst / index_symbol off self, and only live
        run_analysis used to set them -- so in backtest they fell back to the
        getattr defaults, grades were never fetched, and the analyst section
        could never fire. w_analyst is a GA gene whose whole purpose is to
        measure whether ratings add value: it was silently pinned to 0.
        """
        settings = context.settings or {}
        extra = getattr(context, "extra", None) or {}
        self._gather_symbol = extra.get("symbol", getattr(self, "_gather_symbol", None))
        self._gather_w_analyst = float(settings.get("w_analyst", DEF_W_ANALYST) or 0.0)
        self._gather_w_earnings = float(settings.get("w_earnings", DEF_W_EARNINGS) or 0.0)
        self._gather_index_symbol = str(settings.get("index_symbol", data.INDEX_SYMBOL))
        self._gather_use_model_target = bool(settings.get("use_model_target", False))
        self._gather_model_target_method = str(settings.get("model_target_method", "forward"))
        bundle = self._gather(context.providers, as_of)
        return self._process(bundle, settings, as_of)

    # ---------------------------------------------------------------- gather
    def _gather(self, providers: "ProviderBundle", as_of: Optional[datetime]) -> Dict[str, Any]:
        """Fetch everything the sections need via providers (never raw HTTP).

        as_of=None => latest (live). Point-in-time is enforced by the provider
        interfaces (as_of_date/end_date semantics) and by slicing OHLCV to
        <= as_of. The bundle carries current_price: the DECISION price via ``_decision_price``
        (live quote / backtest decision price), never the daily frame's last close.
        """
        symbol = self._gather_symbol
        df = data.fetch_ohlcv(providers, symbol, as_of)
        statements = data.fetch_statements(providers, symbol, as_of)

        grades_rows: list = []
        target_rows: list = []
        if float(getattr(self, "_gather_w_analyst", 0.0) or 0.0) > 0:
            api_key = self._get_fmp_api_key()
            # The record says which branch ran. Without this flag a replay would have
            # to infer "was there a key?" from whether the tape happens to hold an
            # analyst response -- and an absent response would then quietly reroute it
            # down the no-coverage branch, whose empty bundle compares as a plausible
            # DIFFERENCE instead of the missing capture it is.
            record_branch_flag("ds_analyst_key_present", bool(api_key))
            if api_key:
                grades_rows = data.fetch_grades_history(api_key, symbol)
                target_rows = data.fetch_price_targets(api_key, symbol)

        earnings_rows = (data.fetch_past_earnings(providers, symbol, as_of)
                         if float(getattr(self, "_gather_w_earnings", 0.0) or 0.0) > 0 else [])
        macro_inputs = data.fetch_macro_series(providers, as_of)
        index_closes = data.fetch_index_closes(
            providers, as_of, str(getattr(self, "_gather_index_symbol", data.INDEX_SYMBOL)))

        # The price the decision is made at: ONE seam shared with every other expert
        # (``_decision_price``): live -> the account quote, backtest -> the host's decision price
        # (the close of the latest ENDED intraday bar on an intraday clock, the as_of close on a
        # daily one). The last row of ``df`` is a FINISHED daily bar -- HISTORY for the indicators,
        # never the price: in a backtest it is the prior session's close, live a cached bar that
        # may be today's partial one. No fallback to it: a missing price refuses the decision
        # (_process).
        # CAPTURE FORMAT MARKER: a recording made after this change holds a broker-quote observation for
        # the decision price (the account read below, INSIDE the captured gather). The marker tells the
        # replay layer to demand that observation (a missing one is a tape miss) instead of applying the
        # LEGACY rule to a recording that predates it (price = the recorded frame's last close).
        record_branch_flag("ds_decision_price_source", "account_quote")
        px = self._decision_price(providers, symbol, as_of)
        current_price = px   # not float(): a DecisionPrice keeps its bar stamp for the guard

        bundle = {
            "symbol": symbol,
            "ohlcv": df,
            "statements": statements,
            "grades_rows": grades_rows,
            "target_rows": target_rows,
            "earnings_rows": earnings_rows,
            "macro_inputs": macro_inputs,
            "index_closes": index_closes,
            "current_price": current_price,
        }
        # Only fetch the model's inputs when use_model_target=true -- opt-in I/O, matching the
        # default-off contract every other gate in this method already follows.
        if bool(getattr(self, "_gather_use_model_target", False) or False):
            bundle["estimator_inputs"] = fetch_estimator_inputs(providers, symbol, as_of,
                                                         method=getattr(self, "_gather_model_target_method", "forward"))
        return bundle

    # --------------------------------------------------------------- process
    def _process(self, data_bundle: Dict[str, Any], settings: Dict[str, Any],
                 as_of: Optional[datetime] = None) -> Recommendation:
        """PURE decision logic. settings is a fully-resolved dict; never reads
        self for config."""
        symbol = data_bundle["symbol"]
        df = data_bundle.get("ohlcv")
        current_price = data_bundle.get("current_price")
        min_hist = int(settings.get("min_history_days", 260))

        if current_price is None:
            # No decision price (live: the account returned no quote; backtest: no bar has ended).
            # NOT a history problem and never a number to invent: refuse, say why, carry no price.
            # Nothing downstream reads ``current_price`` of a skipped recommendation (the live
            # run_analysis and the engine both return on ``skip`` before using it).
            account_id = getattr(getattr(self, "instance", None), "account_id", None)
            # WARNING per symbol; the PASS-level ERROR (one line for a broker outage) is
            # ``pass_price_health.summarise_pass``, called when the batch ends.
            from ba2_common.core import pass_price_health
            pass_price_health.record_no_price(getattr(self, "id", None), symbol)
            from ba2_common.logger import logger as _module_logger
            (getattr(self, "logger", None) or _module_logger).warning(
                f"DeterministicScorer {symbol}: no current price from the decision-price seam "
                f"(expert instance {getattr(self, 'id', None)}, account {account_id}, "
                f"as_of={as_of}); skipping the analysis")
            return Recommendation(
                signal=OrderRecommendation.HOLD, confidence=0.0, current_price=None,
                details=f"No current price available for {symbol} (account quote / decision price "
                        f"missing); not analysed",
                expected_profit_percent=0.0, skip=True, skip_reason="no_price")
        if df is None or len(df) < min_hist:
            n = 0 if df is None else len(df)
            return Recommendation(
                signal=OrderRecommendation.HOLD, confidence=0.0,
                current_price=current_price,
                details=f"Insufficient OHLCV history ({n} < {min_hist})",
                expected_profit_percent=0.0, skip=True,
                skip_reason="insufficient_history")

        # ---- TECHNICAL ----
        # The view is the SAME cached frame `df` was sliced out of, handed over
        # so the indicators can be read off memoised full-frame series instead
        # of being rebuilt from the slice on every bar. It is a lookup, never a
        # fetch, and it changes no input: when it is absent or does not match
        # (a synthetic frame in a test, a replayed bundle), technical_score
        # falls back to the per-slice arithmetic and returns the same floats.
        # Both callers -- analyze_as_of and the live _gather_and_process -- come
        # through here; there is no backtest/live branch.
        tech = technical_score(df, settings, view=data.frame_view(symbol))

        # ---- FUNDAMENTAL ----
        fund = self._build_fundamental(data_bundle, settings, as_of)

        # ---- ANALYST (optional) ----
        analyst_score: Optional[float] = None
        analyst_info: Dict[str, Any] = {}
        if float(settings.get("w_analyst", 0.0) or 0.0) > 0:
            # replay_now(as_of): as_of when historical, the wall clock live, the
            # recorded read when replaying -- the branch selector is untouched.
            ref = replay_now(as_of)
            # Two dated legs: rating revisions + price-target drift. EPS-estimate
            # revisions would be the stronger signal but FMP exposes no dated
            # estimate history (only a snapshot keyed by future fiscal period),
            # so they are not backtestable and deliberately absent.
            sec = analyst_section_score(
                data_bundle.get("grades_rows"), data_bundle.get("target_rows"),
                ref, current_price, settings)
            if sec is not None:
                analyst_score = sec["score"]
                analyst_info = sec

        # ---- EARNINGS / PEAD (optional) ----
        # Shares its maths with FMPEarningsDrift via ba2_experts.earnings_surprise:
        # that expert thresholds the surprise into a boolean entry signal, this
        # section keeps it continuous so the weighting has something to weigh.
        earnings_score: Optional[float] = None
        earnings_info: Dict[str, Any] = {}
        if float(settings.get("w_earnings", 0.0) or 0.0) > 0 and data_bundle.get("earnings_rows"):
            ref = replay_now(as_of)
            pead = pead_score(data_bundle["earnings_rows"], ref, settings)
            if pead is not None:
                earnings_score = pead["score"]
                earnings_info = pead

        # ---- MACRO regime ----
        regime = self._build_regime(data_bundle, settings)

        veto = bool(fund.get("veto"))
        result = final_score(
            technical=tech.get("score"),
            fundamental=fund.get("score"),
            analyst=analyst_score,
            earnings=earnings_score,
            regime=regime.get("score") if regime else None,
            s=settings, veto=veto,
            # How many macro inputs actually backed the regime: without it a
            # lone binary index-trend reading can hit the hard risk-off cutoff
            # and flatten every position on a data-availability artefact.
            regime_n_inputs=regime.get("n_inputs") if regime else None)

        final = result["final"]
        # Stateless per-bar verdict: no prior position is threaded in, so the
        # hysteresis/reversal-margin arms of schmitt_trigger stay inactive here
        # (they are exercised by callers that DO carry prev_signal). Neither
        # exit_hysteresis nor min_score_delta is exposed as an ExpertSetting for
        # exactly that reason -- a GA gene that cannot move anything is worse
        # than a missing feature.
        prev_signal = None
        action = schmitt_trigger(final, settings, prev_signal)

        signal_map = {
            "BUY": OrderRecommendation.BUY,
            "SELL": OrderRecommendation.SELL,
            "HOLD": OrderRecommendation.HOLD,
        }
        signal = signal_map[action]

        atr = tech.get("atr")
        # ba2_experts.analyst_target_model (opt-in, default off): atr_target_price is pure
        # price-volatility (+/- k * ATR) -- unrelated to fundamental valuation,
        # DeterministicScorer's own "less accurate way of calculating... target price".
        # resolve_target_price enforces BUY-only for the model leg; stop price is ALWAYS
        # ATR-based regardless of this setting (risk management, not valuation).
        if action in ("BUY", "SELL"):
            require_decision_price(current_price, what="DeterministicScorer target/stop", symbol=symbol)
        model_target_price = None
        if action == "BUY" and bool(settings.get("use_model_target", False)):
            model_out = estimate_price_target(
                data_bundle.get("estimator_inputs") or {}, current_price=current_price,
                method=str(settings.get("model_target_method", "forward")),
                max_expected_profit_percent=float(settings.get("max_expected_profit_percent", 100.0)))
            if model_out is not None:
                model_target_price = model_out["target_price"]
        target_price = resolve_target_price(
            current_price, atr, action, settings, final, model_target_price) \
            if action in ("BUY", "SELL") else None
        stop_price = atr_stop_price(current_price, atr, action, settings) \
            if action in ("BUY", "SELL") else None

        expected_profit_percent = None
        if target_price is not None and current_price:
            if action == "BUY":
                expected_profit_percent = (target_price / current_price - 1.0) * 100.0
            else:
                expected_profit_percent = (current_price / target_price - 1.0) * 100.0

        confidence = confidence_from_score(final) if action != "HOLD" else max(0.0, 100.0 * abs(final))

        calc = {
            "signal": signal,
            "confidence": confidence,
            "expected_profit_percent": expected_profit_percent or 0.0,
            "details": self._format_details(symbol, action, final, tech, fund,
                                            analyst_score, regime, result,
                                            current_price, target_price),
            "final_score": final,
            "technical": tech.get("score"),
            "fundamental": fund.get("score"),
            "analyst": analyst_score,
            "earnings": earnings_score,
            "regime": regime.get("score") if regime else None,
            "exposure_multiplier": result.get("exposure_multiplier"),
            "veto": veto,
            "target_price": target_price,
            "stop_price": stop_price,
            "atr": atr,
        }
        # Only a mirrored SELL bar carries it (see combine.final_score), so a "same" run's calc
        # dict -- persisted and replayed -- is unchanged.
        if "exposure_side" in result:
            calc["exposure_side"] = result["exposure_side"]

        details = calc["details"]
        return Recommendation(
            signal=signal,
            confidence=confidence,
            current_price=current_price,
            details=details,
            expected_profit_percent=expected_profit_percent,
            target_price=target_price,
            raw_outputs={"calc": calc, "technical": tech, "fundamental": fund,
                         "analyst": analyst_info, "earnings": earnings_info,
                         "regime": regime,
                         "combination": result})

    # ------------------------------------------------------- section builders
    @staticmethod
    def _statement_age_days(stmt: Dict[str, Any], as_of: Optional[datetime]) -> Optional[float]:
        """Age of a statement at as_of, measured from its FILING date."""
        ref = replay_now(as_of)
        raw = next((stmt.get(k) for k in
                    ("fillingDate", "filling_date", "filingDate", "acceptedDate",
                     "accepted_date", "date") if stmt.get(k)), None)
        if not raw:
            return None
        try:
            d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        d = d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d
        ref = ref.replace(tzinfo=timezone.utc) if ref.tzinfo is None else ref
        return (ref - d).total_seconds() / 86400.0

    def _build_fundamental(self, data_bundle: Dict[str, Any],
                           settings: Dict[str, Any],
                           as_of: Optional[datetime] = None) -> Dict[str, Any]:
        """Assemble the fundamental snapshot from point-in-time statements ONLY.

        The overview provider is a 'now' snapshot (documented lookahead
        limitation), so the backtest-safe path derives every input from the
        dated statements + the as_of price: market cap = price x weighted avg
        shares, ROE from income/balance, value from an EV-based earnings yield.
        """
        statements = data_bundle.get("statements") or {}
        income = statements.get("income") or []
        balance = statements.get("balance") or []
        cashflow = statements.get("cashflow") or []
        current_price = data_bundle.get("current_price")

        # fundamentals_max_age_days (0 = off): stale filings describe a company
        # that no longer exists. This setting was declared and GA-visible but
        # never read, so it tuned nothing.
        max_age = int(settings.get("fundamentals_max_age_days", 0) or 0)
        if max_age > 0 and income:
            age = self._statement_age_days(income[0], as_of)
            if age is not None and age > max_age:
                stale = fundamental_score({}, settings)
                stale["snapshot"] = {}
                stale["market_cap"] = None
                stale["stale_fundamentals_age_days"] = age
                return stale

        snapshot: Dict[str, Any] = {}
        # Raw inputs behind every normalized snapshot value. Without this the
        # only thing that survives to the UI is e.g. tanh((roe - 0.10)/0.10),
        # from which the ROE cannot be recovered honestly -- a renderer could
        # only back-solve a plausible number, i.e. invent one. See explain.py.
        evidence: Dict[str, Any] = {"quality": None, "value": None,
                                    "piotroski": None, "altman": None,
                                    "growth": {"revenue": None, "eps": None}}
        cur_inc = income[0] if income else {}
        prior_inc = income[1] if len(income) > 1 else {}
        cur_bal = balance[0] if balance else {}
        prior_bal = balance[1] if len(balance) > 1 else {}
        cur_cf = cashflow[0] if cashflow else {}

        # Market cap from the as_of price x latest weighted avg shares (keeps
        # the backtest free of the overview provider's 'now' snapshot).
        market_cap = None
        shares = cur_inc.get("weighted_average_shares_outstanding") \
            or cur_inc.get("weightedAverageShsOut")
        if shares and current_price:
            try:
                market_cap = float(shares) * float(current_price)
            except (TypeError, ValueError):
                market_cap = None

        if income and balance:
            cur = {**cur_bal, **cur_inc, **cur_cf}
            prior = {**prior_bal, **prior_inc}
            pio = piotroski_f_score_detail(cur, prior)
            snapshot["fscore"] = pio["score"]
            evidence["piotroski"] = pio
            # Keep the variant: the distress cutoff differs (1.81 vs 1.1), so a
            # bare number cannot be thresholded correctly downstream.
            alt = altman_z_detail(cur, market_cap,
                                  str(settings.get("altman_variant", "auto")))
            snapshot["z"], snapshot["z_variant"] = alt["z"], alt["variant"]
            evidence["altman"] = alt

        # Quality: ROE = net income / shareholder equity, tanh around a fixed
        # DEF_QUALITY_NEUTRAL_ROE with scale DEF_QUALITY_K.
        ni = cur_inc.get("net_income") or cur_inc.get("netIncome")
        eq = cur_bal.get("total_shareholder_equity") or cur_bal.get("totalStockholdersEquity")
        if ni is not None and eq:
            try:
                roe = float(ni) / float(eq)
                norm = max(-1.0, min(1.0, math.tanh(
                    (roe - DEF_QUALITY_NEUTRAL_ROE) / DEF_QUALITY_K)))
                snapshot["quality_norm"] = norm
                evidence["quality"] = {
                    "roe": roe, "net_income": float(ni), "equity": float(eq),
                    "neutral": DEF_QUALITY_NEUTRAL_ROE, "k": DEF_QUALITY_K,
                    "normalized": norm,
                }
            except (TypeError, ValueError, ZeroDivisionError):
                pass

        # Value: operating earnings yield on enterprise value, tanh around a
        # fixed DEF_VALUE_NEUTRAL_YIELD (cheap = high yield = positive).
        opinc = cur_inc.get("operating_income") or cur_inc.get("operatingIncome")
        cash = cur_bal.get("cash_and_cash_equivalents") or cur_bal.get("cashAndCashEquivalents") or 0.0
        tl = cur_bal.get("total_liabilities") or cur_bal.get("totalLiabilities") or 0.0
        if opinc is not None and market_cap:
            try:
                ev = market_cap + float(tl or 0.0) - float(cash or 0.0)
                if ev > 0:
                    ey = float(opinc) / ev
                    norm = max(-1.0, min(1.0, math.tanh(
                        (ey - DEF_VALUE_NEUTRAL_YIELD) / DEF_VALUE_K)))
                    snapshot["value_norm"] = norm
                    evidence["value"] = {
                        "earnings_yield": ey, "operating_income": float(opinc),
                        "enterprise_value": ev, "market_cap": market_cap,
                        "total_liabilities": float(tl or 0.0), "cash": float(cash or 0.0),
                        "neutral": DEF_VALUE_NEUTRAL_YIELD, "k": DEF_VALUE_K,
                        "normalized": norm,
                    }
            except (TypeError, ValueError):
                pass

        # Growth: revenue AND EPS acceleration across annual income statements
        # (provider returns latest-first, so reverse to ascending). Uses the
        # shared calculator -- the inline reimplementation that used to live here
        # diverged from the unit-tested one and mis-signed negative earnings.
        def _accel(*field_names) -> Dict[str, Any]:
            vals = []
            for stmt in reversed(income):
                raw = next((stmt.get(f) for f in field_names
                            if stmt.get(f) is not None), None)
                if raw is None:
                    continue
                try:
                    vals.append(float(raw))
                except (TypeError, ValueError):
                    continue
            return growth_acceleration_detail(vals, min_points=3)

        rev_detail = _accel("total_revenue", "revenue")
        evidence["growth"]["revenue"] = rev_detail
        if rev_detail["acceleration"] is not None:
            snapshot["rev_accel"] = rev_detail["acceleration"]
        eps_detail = _accel("eps_diluted", "epsdiluted", "eps")
        evidence["growth"]["eps"] = eps_detail
        if eps_detail["acceleration"] is not None:
            snapshot["eps_accel"] = eps_detail["acceleration"]

        result = fundamental_score(snapshot, settings)
        result["snapshot"] = snapshot
        result["evidence"] = evidence
        result["market_cap"] = market_cap
        return result

    def _build_regime(self, data_bundle: Dict[str, Any],
                      settings: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if str(settings.get("macro_mode", "multiply")).lower() == "off":
            return None
        mi = data_bundle.get("macro_inputs") or {}
        idx = data_bundle.get("index_closes")
        # NOTE: the previous guard here was `isinstance(x, object)`, which is
        # True for EVERY value including None, so the fallback branch was
        # unreachable and the input resolved to a key data.py never wrote.
        # Five inputs, all fed by the FRED disk cache since 2026-08-11. Before that
        # only trend_index resolved (no bundle defines macro(), so every FRED input was
        # None) and this composite silently reduced to "+1 if SPY > SMA200 else -1".
        #
        # breadth and pmi are ABSENT ON PURPOSE, not forgotten:
        #   breadth -- needs screener integration (still v2)
        #   pmi     -- ISM's NAPM no longer exists on FRED, and pmi_score is hard-wired
        #              to the 50 boundary, so any differently-scaled stand-in would pin
        #              the input at a constant.
        # Their mw_* genes are gone too; a weight on an input that never arrives is
        # search width spent on nothing.
        inputs = {
            "trend_index": trend_score(idx, int(settings.get("sma_trend_period", 200))),
            "vix": vix_score(mi.get("vix"), float(settings.get("vix_calm", 15.0)),
                             float(settings.get("vix_stress", 30.0))),
            "credit": credit_score(mi.get("oas_series")),
            "yield_curve": yield_curve_score(
                mi.get("spread_10y3m_series"),
                scale=float(settings["yc_scale"])),
            "sahm": sahm_score(mi.get("unrate_series")),
        }
        weights = {k: float(settings.get(f"mw_{k}", DEF_MW[k]))
                   for k in DEF_MW if k in inputs}
        return regime_composite(inputs, weights)

    # ---------------------------------------------------------------- details
    @staticmethod
    def _format_details(symbol: str, action: str, final: float, tech: Dict,
                        fund: Dict, analyst: Optional[float], regime: Optional[Dict],
                        result: Dict, price: float,
                        target_price: Optional[float]) -> str:
        def fmt(v):
            return f"{v:+.2f}" if v is not None else "n/a"
        parts = [f"{symbol}: {action} (final {final:+.3f})"]
        parts.append(f"T={fmt(tech.get('score'))} F={fmt(fund.get('score'))} "
                     f"A={fmt(analyst)} R={fmt(regime.get('score') if regime else None)}")
        if result.get("veto"):
            parts.append("VETO: fundamental distress cap applied")
        if regime is not None and result.get("exposure_multiplier") != 1.0:
            # On a mirrored SELL bar the multiplier is the short side's m(-regime); unlabelled
            # it reads as LONG exposure, the opposite of what it measures.
            side = " (short side)" if result.get("exposure_side") == "short" else ""
            parts.append(f"regime exposure{side} x{result['exposure_multiplier']:.2f}")
        if target_price is not None:
            parts.append(f"price {price:.2f} -> target {target_price:.2f}")
        return " | ".join(parts)

    # ------------------------------------------------------- data export
    @staticmethod
    def _score_signal(v: Optional[float], pos: float = 0.1, neg: float = -0.1) -> Optional[str]:
        if v is None:
            return None
        return "buy" if v > pos else ("sell" if v < neg else "neutral")

    @staticmethod
    def _fmt_score(v: Optional[float]) -> str:
        """None means 'no inputs were computable' (fundamental_score's documented
        contract) -- NOT a neutral 0.0 reading. Rendering it as '+0.00' would
        look like a real, deliberate score instead of 'no data'."""
        return f"{v:+.2f}" if v is not None else "n/a"

    def _build_export_metrics(self, rec: Recommendation, settings: Dict[str, Any]) -> List[ExpertMetric]:
        """SYMBOL360 per-section breakdown. A skip (thin OHLCV history) means
        the bundle was never processed -- defer to the base 'Skipped' row
        rather than building a technical/fundamental section out of nothing."""
        if rec.skip:
            return super()._build_export_metrics(rec, settings)

        raw = rec.raw_outputs or {}
        tech = raw.get("technical") or {}
        fund = raw.get("fundamental") or {}
        regime = raw.get("regime") or {}
        snap = fund.get("snapshot") or {}
        ev = fund.get("evidence") or {}
        tech_score = tech.get("score")
        fund_score = fund.get("score")
        regime_score = regime.get("score") if regime else None

        def _row(label, value, display, signal, explanation) -> ExpertMetric:
            text, table = explanation
            return ExpertMetric(label, value, display, signal, text, detail_table=table)

        out = [
            _row("Technical section", tech_score, self._fmt_score(tech_score),
                 self._score_signal(tech_score),
                 explain.explain_technical_section(tech, settings)),
            _row("Fundamental section", fund_score, self._fmt_score(fund_score),
                 self._score_signal(fund_score),
                 explain.explain_fundamental_section(fund)),
            _row("Macro regime", regime_score, self._fmt_score(regime_score),
                 self._score_signal(regime_score),
                 explain.explain_macro_section(regime)),
        ]
        # snap["fscore"]/snap["z"] are set (possibly to None -- too few periods
        # for Piotroski, or a missing market cap/balance field for Altman Z) by
        # _build_fundamental whenever statements were present at all, so
        # `"key" in snap` is not a value check: use `snap.get(key) is not None`.
        if snap.get("fscore") is not None:
            out.append(_row("Piotroski F-Score", snap["fscore"], f"{snap['fscore']} / 9",
                            "buy" if snap["fscore"] >= 7 else
                            ("sell" if snap["fscore"] <= 2 else "neutral"),
                            explain.explain_piotroski(ev.get("piotroski"))))
        if snap.get("z") is not None:
            out.append(_row("Altman Z", snap["z"], f"{snap['z']:.2f}",
                            "sell" if bool(fund.get("veto")) else "neutral",
                            explain.explain_altman(fund)))
        growth_ev = ev.get("growth") or {}
        for key, label, explanation in (
            ("quality_norm", "Quality (ROE)",
             lambda: explain.explain_quality(ev.get("quality"))),
            ("value_norm", "Value (earnings yield)",
             lambda: explain.explain_value(ev.get("value"))),
            ("rev_accel", "Revenue acceleration",
             lambda: explain.explain_growth("Revenue", growth_ev.get("revenue"))),
            ("eps_accel", "EPS acceleration",
             lambda: explain.explain_growth("EPS", growth_ev.get("eps"))),
        ):
            if snap.get(key) is not None:
                out.append(_row(label, snap[key], f"{snap[key]:+.2f}",
                                self._score_signal(snap[key], pos=0.05, neg=-0.05),
                                explanation()))
        return out

    # ------------------------------------------------------------- live entry
    def run_analysis(self, symbol: str, market_analysis: MarketAnalysis) -> None:
        """Live entry point: same _gather/_process the backtest drives."""
        self.logger.info(f"Starting DeterministicScorer analysis for {symbol} "
                         f"(Analysis ID: {market_analysis.id})")
        try:
            market_analysis.status = MarketAnalysisStatus.RUNNING
            update_instance(market_analysis)

            settings = self._resolve_settings(self._SETTING_KEYS)
            self._gather_symbol = symbol
            self._gather_w_analyst = float(settings.get("w_analyst", 0.0) or 0.0)
            self._gather_w_earnings = float(settings.get("w_earnings", 0.0) or 0.0)
            self._gather_index_symbol = str(settings.get("index_symbol", "SPY"))
            self._gather_use_model_target = bool(settings.get("use_model_target", False))
            self._gather_model_target_method = str(settings.get("model_target_method", "forward"))

            providers = self._live_providers()
            # Recorded live analysis (spec step 2): a no-op when capture is off,
            # in which case this is exactly the gather/process pair it replaces.
            # _gather_and_process links the outcome -- including the skip verdict
            # the early return below acts on.
            use_case = self._use_case_of(market_analysis)
            with self._analysis_capture(market_analysis, settings, use_case):
                bundle, rec = self._gather_and_process(
                    providers, settings,
                    market_analysis=market_analysis,
                    use_case=use_case,
                )

            if rec.skip:
                market_analysis.state = {
                    "skipped": True,
                    "skip_reason": rec.skip_reason,
                    "skip_message": rec.details,
                }
                market_analysis.status = MarketAnalysisStatus.SKIPPED
                update_instance(market_analysis)
                return

            calc = rec.raw_outputs["calc"]
            recommendation_id = self._create_expert_recommendation(
                calc, symbol, market_analysis.id, rec.current_price)
            self._store_analysis_outputs(market_analysis.id, symbol, rec)

            market_analysis.state = {
                "deterministic_scorer": {
                    "recommendation": {
                        "signal": calc["signal"].value,
                        "confidence": calc["confidence"],
                        "expected_profit_percent": calc["expected_profit_percent"],
                        "details": calc["details"],
                    },
                    "scores": {
                        "final": calc["final_score"],
                        "technical": calc["technical"],
                        "fundamental": calc["fundamental"],
                        "analyst": calc["analyst"],
                        "regime": calc["regime"],
                        "exposure_multiplier": calc["exposure_multiplier"],
                        "veto": calc["veto"],
                        # Present only on a mirrored SELL bar; the card labels the multiplier.
                        **({"exposure_side": calc["exposure_side"]}
                           if "exposure_side" in calc else {}),
                    },
                    "levels": {
                        "target_price": calc["target_price"],
                        "stop_price": calc["stop_price"],
                        "atr": calc["atr"],
                    },
                },
            }
            market_analysis.status = MarketAnalysisStatus.COMPLETED
            update_instance(market_analysis)
            self.logger.info(f"DeterministicScorer {symbol}: {calc['signal'].value} "
                             f"final={calc['final_score']:+.3f} conf={calc['confidence']:.1f}")
        except Exception as e:
            self.logger.error(f"DeterministicScorer analysis failed for {symbol}: {e}",
                              exc_info=True)
            market_analysis.status = MarketAnalysisStatus.FAILED
            market_analysis.state = {"error": str(e)}
            update_instance(market_analysis)

    # ------------------------------------------------------------ persistence
    def _create_expert_recommendation(self, calc: Dict[str, Any], symbol: str,
                                      market_analysis_id: int,
                                      current_price: Optional[float]) -> int:
        expert_recommendation = ExpertRecommendation(
            instance_id=self.id,
            symbol=symbol,
            recommended_action=calc["signal"],
            expected_profit_percent=calc["expected_profit_percent"],
            price_at_date=current_price,
            details=calc["details"][:100000] if calc["details"] else None,
            confidence=round(calc["confidence"], 1),
            risk_level=RiskLevel.MEDIUM,
            time_horizon=TimeHorizon.MEDIUM_TERM,
            market_analysis_id=market_analysis_id,
            data={
                "DeterministicScorer": {
                    "final_score": calc["final_score"],
                    "section_scores": {
                        "technical": calc["technical"],
                        "fundamental": calc["fundamental"],
                        "analyst": calc["analyst"],
                        "regime": calc["regime"],
                    },
                    "target_price": calc["target_price"],
                    "stop_price": calc["stop_price"],
                }
            },
            created_at=datetime.now(timezone.utc),
        )
        return add_instance(expert_recommendation)

    def _store_analysis_outputs(self, market_analysis_id: int, symbol: str,
                                rec: Recommendation) -> None:
        """Persist one AnalysisOutput per section for the UI audit trail.

        Field names must match the model exactly: SQLModel DROPS unknown kwargs
        silently, so writing to `output_type`/`content` did not raise -- it left
        the NOT NULL `name`/`type` empty and threw away the payload, failing only
        at COMMIT and marking every live analysis FAILED.
        """
        import json

        blocks = {
            "score_tree": rec.raw_outputs.get("combination"),
            "technical": rec.raw_outputs.get("technical"),
            "fundamental": rec.raw_outputs.get("fundamental"),
            "analyst": rec.raw_outputs.get("analyst"),
            "regime": rec.raw_outputs.get("regime"),
        }
        session = get_db()
        try:
            for name, payload in blocks.items():
                if payload is None:
                    continue
                session.add(AnalysisOutput(
                    market_analysis_id=market_analysis_id,
                    symbol=symbol,
                    name=f"{symbol}_{name}",
                    type=name,
                    text=json.dumps(payload, default=str),
                    provider_category="expert",
                    provider_name=self.__class__.__name__,
                    format_type="dict",
                    created_at=datetime.now(timezone.utc),
                ))
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ------------------------------------------------------------ live UI
    def render_market_analysis(self, market_analysis: MarketAnalysis) -> str:
        """Render the analysis detail UI (NiceGUI/Quasar) and return a markdown
        summary for the PDF export.

        Follows the FMPRating conventions: dark card (#1e2a3a), gradient header,
        caption labels in #a0aec0. Everything reads from ``market_analysis.state``
        (written by the live/backtest ``run_analysis``), never re-fetches data.
        """
        from nicegui import ui

        state = market_analysis.state or {}

        # ---- failed -------------------------------------------------------
        if state.get("error"):
            with ui.card().classes('w-full p-4').style('background-color: #1e2a3a'):
                ui.label('Analysis failed').classes('text-h6').style('color: #ff6b6b')
                ui.label(str(state["error"])).style('color: #a0aec0')
            return f"DeterministicScorer analysis failed: {state['error']}"

        # ---- skipped ------------------------------------------------------
        if state.get("skipped"):
            with ui.card().classes('w-full p-4').style('background-color: #1e2a3a'):
                ui.label('Analysis skipped').classes('text-h6').style('color: #f6b93b')
                ui.label(str(state.get("skip_reason") or "")).style('color: #a0aec0')
                if state.get("skip_message"):
                    ui.label(str(state["skip_message"])).style('color: #a0aec0')
            return f"DeterministicScorer skipped: {state.get('skip_reason')}"

        block = state.get("deterministic_scorer")
        if not block:
            with ui.card().classes('w-full p-4'):
                ui.label('No analysis data available').classes('text-grey-7')
            return ""

        rec = block.get("recommendation", {})
        scores = block.get("scores", {})
        levels = block.get("levels", {})
        signal = str(rec.get("signal", "HOLD")).upper()
        confidence = float(rec.get("confidence") or 0.0)
        final = float(scores.get("final") or 0.0)

        signal_meta = {
            "BUY": ("arrow_upward", "#00d4aa", "linear-gradient(135deg, #00d4aa 0%, #00b894 100%)"),
            "SELL": ("arrow_downward", "#ff6b6b", "linear-gradient(135deg, #ff6b6b 0%, #d63031 100%)"),
        }
        sig_icon, sig_color, header_bg = signal_meta.get(
            signal, ("remove", "#f6b93b", "linear-gradient(135deg, #f6b93b 0%, #e58e26 100%)"))

        def _bar(v):
            """Signed [-1, +1] score -> linear progress value/color."""
            v = max(-1.0, min(1.0, float(v or 0.0)))
            color = "#00d4aa" if v > 0.1 else ("#ff6b6b" if v < -0.1 else "#f6b93b")
            return (v + 1.0) / 2.0, color

        with ui.card().classes('w-full').style('background-color: #1e2a3a'):
            # ---- header ---------------------------------------------------
            with ui.card_section().style(f'background: {header_bg}'):
                ui.label('Deterministic Multi-Section Scorer').classes(
                    'text-h5 text-weight-bold').style('color: white')
                ui.label(f'{market_analysis.symbol} — technical · fundamental · analyst · macro').style(
                    'color: rgba(255,255,255,0.8)')

            # ---- signal row -------------------------------------------------
            with ui.card_section():
                with ui.row().classes('w-full items-center justify-between'):
                    with ui.column().classes('gap-0'):
                        ui.label('Recommendation').classes('text-caption').style('color: #a0aec0')
                        with ui.row().classes('items-center gap-2'):
                            ui.icon(sig_icon, color=sig_color, size='2rem')
                            ui.label(signal).classes('text-h5 text-weight-bold').style(f'color: {sig_color}')
                    with ui.column().classes('gap-0 items-end'):
                        ui.label('Final score').classes('text-caption').style('color: #a0aec0')
                        ui.label(f'{final:+.3f}').classes('text-h5 text-weight-bold').style(
                            f'color: {sig_color}')
                    with ui.column().classes('gap-0 items-end'):
                        ui.label('Confidence').classes('text-caption').style('color: #a0aec0')
                        ui.label(f'{confidence:.0f}%').classes('text-h5 text-weight-bold').style(
                            'color: #e2e8f0')

            # ---- section scores ---------------------------------------------
            with ui.card_section():
                ui.label('Section scores').classes('text-subtitle1 text-weight-bold').style(
                    'color: #e2e8f0')
                sections = [
                    ("Technical (momentum/trend/RSI/Donchian)", scores.get("technical")),
                    ("Fundamental (F-Score/Z/quality/value/growth)", scores.get("fundamental")),
                    ("Analyst (dated rating revisions)", scores.get("analyst")),
                    ("Macro regime composite", scores.get("regime")),
                ]
                for label, value in sections:
                    v = float(value or 0.0)
                    frac, color = _bar(v)
                    with ui.row().classes('w-full items-center gap-2').style('margin-top: 6px'):
                        ui.label(label).classes('text-caption').style(
                            'color: #a0aec0; width: 280px')
                        ui.linear_progress(value=frac, color=color, show_value=False).classes(
                            'flex-grow').style('height: 8px')
                        ui.label(f'{v:+.2f}').classes('text-caption text-weight-bold').style(
                            f'color: {color}; width: 46px; text-align: right')
                mult = scores.get("exposure_multiplier")
                if mult is not None:
                    side = " (short side)" if scores.get("exposure_side") == "short" else ""
                    ui.label(f'Macro exposure multiplier{side}: x{float(mult):.2f}').classes(
                        'text-caption').style('color: #a0aec0; margin-top: 8px')
                if scores.get("veto"):
                    with ui.row().classes('w-full items-center gap-2').style(
                            'margin-top: 8px; background-color: rgba(255,107,107,0.12);'
                            ' border-radius: 6px; padding: 6px 10px'):
                        ui.icon('warning', color='#ff6b6b')
                        ui.label('Fundamental distress veto applied (score capped)').style(
                            'color: #ff6b6b')

            # ---- levels -------------------------------------------------------
            with ui.card_section():
                ui.label('Levels (ATR-based)').classes('text-subtitle1 text-weight-bold').style(
                    'color: #e2e8f0')
                with ui.row().classes('w-full gap-6'):
                    for caption, key, fmt_color in (
                            ('Target', 'target_price', '#00d4aa'),
                            ('Stop', 'stop_price', '#ff6b6b'),
                            ('ATR(14)', 'atr', '#a0aec0')):
                        value = levels.get(key)
                        with ui.column().classes('gap-0'):
                            ui.label(caption).classes('text-caption').style('color: #a0aec0')
                            ui.label(f"{float(value):.2f}" if value else "—").classes(
                                'text-h6 text-weight-bold').style(f'color: {fmt_color}')
                if rec.get("expected_profit_percent"):
                    ui.label(f'Expected profit: {float(rec["expected_profit_percent"]):.1f}%').classes(
                        'text-caption').style('color: #a0aec0; margin-top: 6px')

            # ---- details -------------------------------------------------------
            if rec.get("details"):
                with ui.card_section():
                    ui.label('Details').classes('text-subtitle1 text-weight-bold').style(
                        'color: #e2e8f0')
                    ui.label(str(rec["details"])).style(
                        'color: #a0aec0; white-space: pre-wrap')

        # ---- markdown summary (PDF export / audit trail) -----------------------
        lines = [
            f"**DeterministicScorer** — {signal} (confidence {confidence:.0f}%)",
            f"final score {final:+.3f} = "
            f"T {float(scores.get('technical') or 0):+.2f} · "
            f"F {float(scores.get('fundamental') or 0):+.2f} · "
            f"A {float(scores.get('analyst') or 0):+.2f} · "
            f"regime {float(scores.get('regime') or 0):+.2f}",
        ]
        if scores.get("veto"):
            lines.append("Fundamental distress veto applied (score capped).")
        if levels.get("target_price"):
            lines.append(
                f"target {float(levels['target_price']):.2f} · "
                f"stop {float(levels.get('stop_price') or 0):.2f} · "
                f"ATR {float(levels.get('atr') or 0):.2f}")
        return "\n".join(lines)


def _scalar_series(value: float):
    """Wrap a scalar spread observation as a 1-element pandas Series for the
    regime calculators."""
    import pandas as pd
    return pd.Series([float(value)])
