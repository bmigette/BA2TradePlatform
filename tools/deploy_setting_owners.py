"""Who decides each expert setting: the STRATEGY (its backtest) or the OPERATOR.

``import_deploy_payload.py`` writes the settings a payload states and deletes none, so an instance that
already traded another strategy keeps every setting of it that the new payload does not state. The new
backtest ran with those settings on the class default, so each one is a silent difference (found
2026-12-22: the ATR stop on, sized with the previous strategy's ``atr_risk_budget_pct``). The tool lists
them and makes the operator choose. It must not touch what the operator set for reasons no backtest
knows; that list is here, with the reason of every entry.

Both groups are EXPLICIT, and ``tests/test_deploy_leftover_settings.py`` fails when an expert declares a
setting that is in neither (or in both, or when an entry names a setting nobody declares any more). Put
a new setting in the operator group only if a backtest cannot decide it; when in doubt it belongs to
the strategy, which is how the tool treats an unlisted one.

The key ``"*"`` holds the settings every expert shares (``MarketExpertInterface``).
"""
from __future__ import annotations

from typing import Dict, FrozenSet

_PERMISSION = ("what the operator lets this instance do with real money; an export states all four, a "
               "payload that does not is reported separately")
_SCHEDULE = "when it runs; written from the payload when it states a cadence, otherwise the operator's"
_SESSION = "the trading session of a live intraday expert; no backtest runs one"
_CASH = "how the account's cash is shared between experts; no backtest reads it"
_LLM = "model / LLM choice: cost and access, not a scored value"
_VENDOR = "where live data comes from; a backtest reads its own stores"
_LLM_EXPERT = "TradingAgents asks language models: no backtest runs it, so no payload can state it"
_PENNY = "PennyMomentumTrader trades intraday and live only: no backtest runs it, so no payload can state it"


def _each(reason: str, names: str) -> Dict[str, str]:
    return {name: reason for name in names.split()}


#: {expert class or "*": {setting: why it is the operator's}}. Never reset, never counted as a leftover.
OPERATOR_SETTINGS: Dict[str, Dict[str, str]] = {
    "*": {
        **_each(_PERMISSION, "enable_buy enable_sell allow_automated_trade_opening "
                             "allow_automated_trade_modification"),
        **_each(_SCHEDULE, "execution_schedule_enter_market execution_schedule_open_positions"),
        "enabled_instruments": "the instrument list (and per-symbol weights) of a static instance; the tool "
                               "never applies a backtest's symbols, so this is the operator's list",
        **_each(_CASH, "min_available_balance_pct overalloc_min_res_pct"),
        **_each(_LLM, "risk_manager_model dynamic_instrument_selection_model "
                      "smart_risk_manager_user_instructions smart_risk_manager_max_iterations "
                      "smart_risk_manager_analysis_window_hours smart_risk_manager_parallel_tool_calls "
                      "smart_risk_manager_model_kwargs"),
        **_each(_VENDOR, "screener_provider"),
        # LiveExpertInterface (PennyMomentumTrader) adds these to the settings table every expert class
        # shares, so once that class is loaded they count as declared by all of them.
        **_each(_SESSION, "start_time market_timezone trading_days monitoring_interval_seconds "
                          "market_open_time market_close_time premarket_minutes"),
    },
    "TradingAgents": {
        **_each(_LLM, "deep_think_llm quick_think_llm trade_recommendation_llm dataprovider_websearch_model "
                      "parallel_tool_calls enable_streaming debug_mode"),
        **_each(_VENDOR, "vendor_stock_data vendor_indicators vendor_risk_stats vendor_valuation "
                         "vendor_fundamentals vendor_fundamentals_details vendor_news vendor_global_news "
                         "vendor_insider vendor_social_media alpha_vantage_source"),
        **_each(_LLM_EXPERT, "debates_new_positions debates_existing_positions timeframe news_lookback_days "
                             "market_history_days economic_data_days social_sentiment_days "
                             "enable_market_analyst enable_social_analyst enable_news_analyst "
                             "enable_fundamentals_analyst enable_macro_analyst use_memory "
                             "memory_injection_scope memory_max_trades memory_lookback_days "
                             "analysis_strategy_notes max_instruments"),
    },
    "PennyMomentumTrader": {
        "stocktwits_oauth_token": "a credential",
        **_each(_LLM, "scanning_llm deep_analysis_llm websearch_llm entry_definition_llm exit_update_llm "
                      "discovery_llm"),
        **_each(_VENDOR, "vendor_news vendor_fundamentals vendor_insider vendor_social vendor_ohlcv "
                         "vendor_live_price"),
        **_each(_PENNY, "scan_price_min scan_price_max scan_volume_min scan_market_cap_min "
                        "scan_market_cap_max scan_float_max min_relative_volume include_gainers "
                        "scan_sector_exclude split_guard_enabled max_scan_candidates "
                        "max_quick_filter_candidates max_final_candidates deep_triage_workers "
                        "max_monitored_symbols max_discovery_candidates max_entry_age_days max_holding_days "
                        "trail_after_max_holding trailing_stop_pct min_confidence_threshold "
                        "exit_blind_max_ticks exit_update_interval_ticks use_stocktwits_discovery "
                        "stocktwits_discovery_price_max entry_rvol_decay_threshold "
                        "entry_limit_slippage_pct max_already_moved_pct filter_postmortem_enabled eod_flat"),
    },
}


def _names(names: str) -> FrozenSet[str]:
    return frozenset(names.split())


#: {expert class or "*": the settings a backtest runs with, searched or on their default}.
STRATEGY_SETTINGS: Dict[str, FrozenSet[str]] = {
    "*": _names("""
        evaluate_entry_rules_on_hold hold_assigned_stock hold_assigned_stock_tags market_condition_profile
        instrument_selection_method max_virtual_equity_per_instrument_percent allow_fractional_shares
        diversification_factor sizing_mode risk_per_trade_pct atr_risk_budget_pct atr_multiplier atr_period
        min_stop_loss_pct use_atr_stop min_take_profit_pct regime_overlay_enabled regime_risk_scale
        regime_stop_scale regime_tp_scale downtrend_overlay_enabled downtrend_risk_scale downtrend_stop_scale
        downtrend_tp_scale allow_ruleset_sl_loosen risk_manager_mode max_deployment_pct
        undefined_risk_max_pct max_notional_leverage max_concurrent_structures circuit_breaker_pct
        profit_capture_pct roll_dte tested_delta_enabled dr_stop_enabled ur_stop_enabled
        strangle_capture_pct tested_delta dr_stop_credit_mult ur_stop_credit_mult
        screener_market_cap_min screener_market_cap_max screener_volume_min screener_volume_max
        screener_dollar_volume_min screener_float_min screener_float_max screener_price_min
        screener_price_max screener_relative_volume_min screener_price_drop_pct screener_price_drop_days
        screener_max_stocks screener_sort_metric screener_avg_volume_min screener_avg_volume_days
        screener_trend_filter screener_quality_filter screener_weinstein_stage2_only
        screener_symbol_universe"""),
    "FinnHubRating": _names("buy_threshold overweight_threshold hold_threshold underweight_threshold"),
    "FMPRating": _names("""
        profit_ratio min_analysts target_price_type price_target_window_days min_price_targets_per_quarter
        max_analyst_age_months"""),
    "FMPSenateTraderWeight": _names("""
        max_disclose_date_days max_trade_exec_days require_still_held min_still_holders
        max_trade_price_delta_pct growth_confidence_multiplier confidence_to_profit_factor
        expected_profit_mode model_target_method max_expected_profit_percent min_traders min_trades
        min_trade_amount sell_signal_weight symbol_focus_cap_pct size_boost_max size_boost_full_amount
        consensus_bonus_per_trader consensus_bonus_max skill_horizon_days skill_min_past_trades
        skill_max_past_trades skill_lookback_months skill_signal_weight skill_confidence_weight
        min_trader_avg_hold_days min_trader_hold_roundtrips"""),
    "FMPSenateTraderCopy": _names(
        "copy_trade_names max_disclose_date_days max_trade_exec_days close_only_for_same_trader"),
    "FMPInsiderClusterBuy": _names("""
        lookback_days min_insiders min_total_value expected_profit_percent expected_profit_mode
        model_target_method max_expected_profit_percent"""),
    "FMPEarningsDrift": _names("""
        surprise_min_pct max_days_since_report expected_profit_percent expected_profit_mode
        model_target_method dynamic_scale max_expected_profit_percent"""),
    "FMPEarningsEvent": _names("""
        earnings_days_look min_hist_events min_analysts allow_unconfirmed_dates w_hist_move w_surprise_vol
        w_vol_cheapness"""),
    "FactorRanker": _names("""
        universe_source factor_weight_momentum factor_weight_value factor_weight_quality factor_weight_pead
        top_n weighting gross_exposure winsorize_pct pead_drift_window_days min_price min_dollar_volume
        screener_store"""),
    "DeterministicScorer": _names("""
        w_technical w_fundamental w_analyst macro_mode m_floor hard_riskoff macro_short_side macro_gate_min
        w_macro k_compress theta_buy theta_sell veto_cap skip_on_missing_section w_earnings
        earnings_drift_window_days earnings_halflife_days earnings_scale_pct earnings_use_sue
        mom_lookback_days mom_skip_days vol_window sma_trend_period rsi_period donchian_period adx_period
        adx_gate adx_rsi_boost tw_mom tw_d200 tw_rsi tw_don scale_momvol scale_d200 scale_rsi fw_piotroski
        fw_quality fw_value fw_growth z_veto z_veto_adjusted altman_variant fscore_disqualify scale_accel
        fundamentals_max_age_days analyst_window_days analyst_recency_halflife_days aw_grades aw_targets
        analyst_target_window_days analyst_target_scale analyst_min_targets mw_trend_index mw_vix mw_credit
        mw_yield_curve mw_sahm vix_calm vix_stress yc_scale index_symbol k_stop k_target target_from_score
        use_model_target model_target_method max_expected_profit_percent min_history_days"""),
}


#: WHO MANAGES A HELD OPTION POSITION. A deploy that changes one of these while the instance holds an
#: option is refused (``import_deploy_payload.py``): the position was opened under the old answer.
OPTION_MANAGEMENT_SETTINGS: Dict[str, str] = {
    "risk_manager_mode": "'classic_options' puts the live option pass (breaker, premium exits, rolls, "
                         "covered-call cover check) on every held option; 'classic' leaves it to the exit "
                         "rules alone, 'smart' to a language model",
    "allow_automated_trade_modification": "off, no exit rule reaches the broker and the operator closes by "
                                          "hand; on, the rules do",
    # Not compared as values: the tool asks the live decision (assignment_hold.decide_live_assigned_stock)
    # what it does with each held position, before and after.
    "hold_assigned_stock": "whether the stock a held short option delivers at assignment is kept or sold; "
                           "neither key stored = kept, with an error at every assignment",
    "hold_assigned_stock_tags": "the same decision per style member; an empty list is not \"no list\": live "
                                "refuses it as malformed and keeps the stock",
}
#: The thresholds by which the live option pass closes or rolls a held structure. They count only when
#: the pass runs (``risk_manager_mode='classic_options'`` before or after); without one of the required
#: ones it manages NOTHING. The sleeve's other limits (deployment, notional, undefined risk, number of
#: structures) are read at ENTRY only, so they are not here.
OPTION_PASS_THRESHOLDS: Dict[str, str] = {
    "circuit_breaker_pct": "the drawdown at which every structure is flattened",
    "profit_capture_pct": "the premium gain at which a structure is closed",
    "strangle_capture_pct": "the same for a short strangle",
    "roll_dte": "when the short leg of a two-expiry structure is rolled",
    "tested_delta_enabled": "whether a tested short leg is closed",
    "tested_delta": "the delta at which it counts as tested",
    "dr_stop_enabled": "whether a defined-risk structure has a premium stop",
    "dr_stop_credit_mult": "where that stop is",
    "ur_stop_enabled": "whether an undefined-risk structure has a premium stop",
    "ur_stop_credit_mult": "where that stop is",
}


def is_operator_setting(expert_name: str, key: str) -> bool:
    """True when no backtest decides ``key`` for this expert: never reset, never counted."""
    return any(key in OPERATOR_SETTINGS.get(scope, {}) for scope in (expert_name, "*"))
