"""
Documentation and tooltips for rules system (Event Triggers and Actions).

This module provides comprehensive documentation for:
- ExpertEventType: Conditions/triggers that can be checked
- ExpertActionType: Actions that can be taken when conditions are met
"""

from ba2_common.core.types import ExpertEventType, ExpertActionType


def get_event_type_documentation() -> dict:
    """
    Get comprehensive documentation for all ExpertEventType values.
    
    Returns:
        Dictionary mapping event type values to their documentation.
    """
    return {
        # Boolean/Flag Events (F_ prefix)
        ExpertEventType.F_BEARISH.value: {
            "name": "Bearish Market Sentiment",
            "description": "Triggers when the expert's analysis indicates bearish (negative/downward) market sentiment for the symbol.",
            "type": "boolean",
            "example": "Use with SELL or CLOSE actions when market turns bearish"
        },
        ExpertEventType.F_BULLISH.value: {
            "name": "Bullish Market Sentiment",
            "description": "Triggers when the expert's analysis indicates bullish (positive/upward) market sentiment for the symbol.",
            "type": "boolean",
            "example": "Use with BUY actions when market turns bullish"
        },
        ExpertEventType.F_HAS_NO_POSITION.value: {
            "name": "No Expert Position Exists",
            "description": "Triggers when this expert has NO open position for this symbol (based on transactions).",
            "type": "boolean",
            "example": "Useful for enter_market rules to prevent duplicate expert entries"
        },
        ExpertEventType.F_HAS_POSITION.value: {
            "name": "Expert Position Exists",
            "description": "Triggers when this expert HAS an open position for this symbol (based on transactions).",
            "type": "boolean",
            "example": "Useful for open_positions rules to manage this expert's existing holdings"
        },
        ExpertEventType.F_HAS_BUY_POSITION.value: {
            "name": "Expert Has a Long Position",
            "description": ("Triggers when this expert has an open BUY (long) position for this "
                            "symbol. Narrower than has_position, which fires on an open position "
                            "in either direction: use this when the rule only makes sense on the "
                            "long side. It does NOT distinguish stock the expert bought from "
                            "stock that was PUT to it by an assignment -- has_assigned_shares is "
                            "the trigger that can tell those apart."),
            "type": "boolean",
            "example": "Only write a covered call against stock we are actually long: has_buy_position"
        },
        ExpertEventType.F_HAS_SELL_POSITION.value: {
            "name": "Expert Has a Short Position",
            "description": ("Triggers when this expert has an open SELL (short) position for this "
                            "symbol. The mirror of has_buy_position, and narrower than "
                            "has_position: use it when the action only makes sense against a "
                            "short."),
            "type": "boolean",
            "example": "Cover the short when the expert turns bullish: has_sell_position AND bullish"
        },
        ExpertEventType.F_HAS_NO_POSITION_ACCOUNT.value: {
            "name": "No Account Position Exists",
            "description": "Triggers when the account has NO open position for this symbol (any expert).",
            "type": "boolean",
            "example": "Useful to prevent any new position when account already holds the symbol"
        },
        ExpertEventType.F_HAS_POSITION_ACCOUNT.value: {
            "name": "Account Position Exists",
            "description": "Triggers when the account HAS an open position for this symbol (any expert).",
            "type": "boolean",
            "example": "Useful for account-level position management across all experts"
        },
        
        # Rating Change Events
        ExpertEventType.F_RATING_NEGATIVE_TO_NEUTRAL.value: {
            "name": "Rating: Negative → Neutral",
            "description": "Triggers when the expert's rating changes from negative (SELL) to neutral (HOLD).",
            "type": "boolean",
            "example": "May indicate a selling opportunity is weakening"
        },
        ExpertEventType.F_RATING_NEGATIVE_TO_POSITIVE.value: {
            "name": "Rating: Negative → Positive",
            "description": "Triggers when the expert's rating changes from negative (SELL) to positive (BUY).",
            "type": "boolean",
            "example": "Strong reversal signal - consider closing shorts or entering long"
        },
        ExpertEventType.F_RATING_NEUTRAL_TO_NEGATIVE.value: {
            "name": "Rating: Neutral → Negative",
            "description": "Triggers when the expert's rating changes from neutral (HOLD) to negative (SELL).",
            "type": "boolean",
            "example": "Weakening signal - consider defensive actions"
        },
        ExpertEventType.F_RATING_NEUTRAL_TO_POSITIVE.value: {
            "name": "Rating: Neutral → Positive",
            "description": "Triggers when the expert's rating changes from neutral (HOLD) to positive (BUY).",
            "type": "boolean",
            "example": "Strengthening signal - consider entering position"
        },
        ExpertEventType.F_RATING_POSITIVE_TO_NEGATIVE.value: {
            "name": "Rating: Positive → Negative",
            "description": "Triggers when the expert's rating changes from positive (BUY) to negative (SELL).",
            "type": "boolean",
            "example": "Major reversal - consider closing longs immediately"
        },
        ExpertEventType.F_RATING_POSITIVE_TO_NEUTRAL.value: {
            "name": "Rating: Positive → Neutral",
            "description": "Triggers when the expert's rating changes from positive (BUY) to neutral (HOLD).",
            "type": "boolean",
            "example": "Buy signal weakening - consider taking profits"
        },
        ExpertEventType.F_RATING_UPGRADED.value: {
            "name": "Rating: Upgraded",
            "description": "Triggers when the expert's grade moved UP the 5-grade scale (SELL < UNDERWEIGHT < HOLD < OVERWEIGHT < BUY) vs the previous recommendation - e.g. HOLD→OVERWEIGHT or OVERWEIGHT→BUY. Covers OVERWEIGHT/UNDERWEIGHT moves the 3-bucket events cannot express.",
            "type": "boolean",
            "example": "Analysts turning more bullish - consider entering or adding"
        },
        ExpertEventType.F_RATING_DOWNGRADED.value: {
            "name": "Rating: Downgraded",
            "description": "Triggers when the expert's grade moved DOWN the 5-grade scale vs the previous recommendation - e.g. BUY→OVERWEIGHT or HOLD→SELL.",
            "type": "boolean",
            "example": "Analysts turning less bullish - consider trimming or exiting"
        },

        # Current Rating States
        ExpertEventType.F_CURRENT_RATING_POSITIVE.value: {
            "name": "Current Rating is Positive",
            "description": "Triggers when the expert's current rating is BUY (positive).",
            "type": "boolean",
            "example": "Filter to only act when expert maintains bullish view"
        },
        ExpertEventType.F_CURRENT_RATING_OVERWEIGHT.value: {
            "name": "Current Rating is Overweight",
            "description": ("Triggers when the expert's current rating is OVERWEIGHT -- one grade "
                            "above HOLD on the 5-grade scale (SELL < UNDERWEIGHT < HOLD < "
                            "OVERWEIGHT < BUY). Distinct from current_rating_positive, which fires "
                            "only on a full BUY: an expert that publishes the middle grades will "
                            "otherwise look neutral to a rule that knows only the three buckets."),
            "type": "boolean",
            "example": "Take a half-size entry on the weaker bullish grade: current_rating_overweight"
        },
        ExpertEventType.F_CURRENT_RATING_NEUTRAL.value: {
            "name": "Current Rating is Neutral",
            "description": "Triggers when the expert's current rating is HOLD (neutral).",
            "type": "boolean",
            "example": "Filter to only act during neutral market conditions"
        },
        ExpertEventType.F_CURRENT_RATING_UNDERWEIGHT.value: {
            "name": "Current Rating is Underweight",
            "description": ("Triggers when the expert's current rating is UNDERWEIGHT -- one grade "
                            "below HOLD on the 5-grade scale (SELL < UNDERWEIGHT < HOLD < "
                            "OVERWEIGHT < BUY). Distinct from current_rating_negative, which fires "
                            "only on a full SELL."),
            "type": "boolean",
            "example": "Trim rather than exit on the weaker bearish grade: current_rating_underweight"
        },
        ExpertEventType.F_CURRENT_RATING_NEGATIVE.value: {
            "name": "Current Rating is Negative",
            "description": "Triggers when the expert's current rating is SELL (negative).",
            "type": "boolean",
            "example": "Filter to only act when expert maintains bearish view"
        },
        
        # Time Horizon Flags
        ExpertEventType.F_SHORT_TERM.value: {
            "name": "Short-Term Investment Horizon",
            "description": "Triggers when the expert recommendation has a SHORT_TERM time horizon (days to weeks).",
            "type": "boolean",
            "example": "Filter for quick trades vs. long-term holds"
        },
        ExpertEventType.F_MEDIUM_TERM.value: {
            "name": "Medium-Term Investment Horizon",
            "description": "Triggers when the expert recommendation has a MEDIUM_TERM time horizon (weeks to months).",
            "type": "boolean",
            "example": "Filter for swing trading opportunities"
        },
        ExpertEventType.F_LONG_TERM.value: {
            "name": "Long-Term Investment Horizon",
            "description": "Triggers when the expert recommendation has a LONG_TERM time horizon (months to years).",
            "type": "boolean",
            "example": "Filter for position/buy-and-hold investments"
        },
        
        # Risk Level Flags
        ExpertEventType.F_HIGHRISK.value: {
            "name": "High Risk Level",
            "description": "Triggers when the expert rates the recommendation as HIGH risk.",
            "type": "boolean",
            "example": "Filter to avoid high-risk opportunities or allocate smaller positions"
        },
        ExpertEventType.F_MEDIUMRISK.value: {
            "name": "Medium Risk Level",
            "description": "Triggers when the expert rates the recommendation as MEDIUM risk.",
            "type": "boolean",
            "example": "Balanced risk/reward opportunities"
        },
        ExpertEventType.F_LOWRISK.value: {
            "name": "Low Risk Level",
            "description": "Triggers when the expert rates the recommendation as LOW risk.",
            "type": "boolean",
            "example": "Conservative, safer investment opportunities"
        },
        
        # Target Comparison Flags
        ExpertEventType.F_NEW_TARGET_HIGHER.value: {
            "name": "New Target Higher Than Current TP",
            "description": "Triggers when the expert's new recommended target price is higher than the current take profit price (with 2% tolerance). Indicates expert is more bullish.",
            "type": "boolean",
            "example": "Increase TP when new_target_higher to capture more upside"
        },
        ExpertEventType.F_NEW_TARGET_LOWER.value: {
            "name": "New Target Lower Than Current TP",
            "description": "Triggers when the expert's new recommended target price is lower than the current take profit price (with 2% tolerance). Indicates expert is less optimistic.",
            "type": "boolean",
            "example": "Close position early when new_target_lower (reduced expectations)"
        },

        # Option Position Flags
        ExpertEventType.F_HAS_OPTION_POSITION.value: {
            "name": "Has Option Position",
            "description": "Triggers when this expert already holds an open option position on the underlying symbol.",
            "type": "boolean",
            "example": "Guard to avoid stacking option entries (require NOT has_option_position before buy_call)"
        },
        ExpertEventType.F_HAS_COVERED_CALL.value: {
            "name": "Has Covered Call",
            "description": "Triggers when a short call (covered call) is currently open on the underlying symbol for this expert.",
            "type": "boolean",
            "example": "Avoid writing a second covered call (require NOT has_covered_call before sell_covered_call)"
        },
        ExpertEventType.F_HAS_PROTECTIVE_PUT.value: {
            "name": "Has Protective Put",
            "description": "Triggers when a long put (protective put) is currently open on the underlying symbol for this expert.",
            "type": "boolean",
            "example": "Avoid stacking a second hedge (require NOT has_protective_put before buy_protective_put)"
        },
        ExpertEventType.F_HAS_ASSIGNED_SHARES.value: {
            "name": "Has Assigned Shares",
            "description": ("Triggers when this expert holds shares of the symbol that came from an "
                            "option assignment (a short put that was exercised against us) rather "
                            "than from a stock purchase. Unlike has_buy_position, it does not fire "
                            "on ordinary long equity the same expert bought outright."),
            "type": "boolean",
            "example": "The wheel's second leg: when has_assigned_shares, sell_covered_call (so the overlay only covers stock that was put to us)"
        },

        # Numeric Events (N_ prefix)
        ExpertEventType.N_EXPECTED_PROFIT_TARGET_PERCENT.value: {
            "name": "Expected Profit Target %",
            "description": "The expert's expected profit percentage for this recommendation. Used with numeric comparisons (>, <, >=, <=, ==).",
            "type": "numeric",
            "example": "Trigger when expected profit >= 10% for high-conviction trades"
        },
        ExpertEventType.N_PERCENT_TO_CURRENT_TARGET.value: {
            "name": "Percent to Current Take Profit Target",
            "description": "For open positions: percentage distance from current price to the current take profit price. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Close position when percent_to_current_target <= 5% (near current TP)"
        },
        ExpertEventType.N_PERCENT_TO_NEW_TARGET.value: {
            "name": "Percent to New Expert Target",
            "description": "Percentage distance from current price to the expert's recommended target price. Works for both enter_market and open_positions rules. Positive = target above current (BUY upside), negative = target below current. Use >= 2 to require at least 2% upside before entering.",
            "type": "numeric",
            "example": "Only enter when percent_to_new_target >= 2% (target at least 2% above current price)"
        },
        ExpertEventType.N_NEW_TARGET_PERCENT.value: {
            "name": "New Target vs Current TP %",
            "description": ("For open positions: the percent change from the position's CURRENT "
                            "take profit price to the expert's NEW target -- positive when the new "
                            "target is higher, negative when it is lower. The numeric twin of the "
                            "new_target_higher / new_target_lower flags, which answer the same "
                            "question with a fixed 2% tolerance baked in: use this one when the "
                            "size of the move should decide, so a 0.5% drift does not trigger a TP "
                            "rewrite while a 15% upgrade does."),
            "type": "numeric",
            "example": "Only move the TP on a meaningful upgrade: new_target_percent >= 5"
        },
        ExpertEventType.N_PROFIT_LOSS_AMOUNT.value: {
            "name": "Profit/Loss Amount",
            "description": "For open positions: absolute dollar profit or loss. Positive values = profit, negative = loss. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Take profits when profit_loss_amount >= $1000"
        },
        ExpertEventType.N_PROFIT_LOSS_PERCENT.value: {
            "name": "Profit/Loss Percentage",
            "description": "For open positions: percentage profit or loss relative to entry price. Positive values = profit, negative = loss. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Stop loss when profit_loss_percent <= -10%"
        },

        # Price vs. the analyst price-target range (FMPRating)
        ExpertEventType.N_PRICE_VS_TARGET_LOW_PERCENT.value: {
            "name": "Price vs Analyst Low Target %",
            "description": (
                "Where the current price sits relative to the analyst LOW (most conservative) "
                "price target, as a percent: (price - target_low) / target_low * 100. POSITIVE "
                "means price is ABOVE the low target. Read off the price-target lines FMPRating "
                "persists on every recommendation, and deliberately decoupled from the expert's "
                "BUY/SELL/HOLD rating, so an entry can gate on WHERE price sits in the analyst "
                "range independently of the directional signal. With no FMPRating price targets "
                "on the recommendation the condition is unevaluable and does NOT fire in either "
                "direction."
            ),
            "type": "numeric",
            "example": "Buy only near the floor of the analyst range: price_vs_target_low_percent <= 5"
        },
        ExpertEventType.N_PRICE_VS_TARGET_HIGH_PERCENT.value: {
            "name": "Price vs Analyst High Target %",
            "description": (
                "Where the current price sits relative to the analyst HIGH (most bullish) price "
                "target, as a percent: (price - target_high) / target_high * 100. POSITIVE means "
                "price is above even the most optimistic analyst's number -- overextended by the "
                "whole range. This is the reading that lets an entry fire a bearish structure on "
                "price POSITIONING alone, whatever the expert's own rating still says. "
                "Unevaluable -- and so never firing, in either direction -- when the "
                "recommendation carries no FMPRating price targets."
            ),
            "type": "numeric",
            "example": "Fade an overextended name: price_vs_target_high_percent > 0"
        },
        ExpertEventType.N_PRICE_VS_TARGET_CONSENSUS_PERCENT.value: {
            "name": "Price vs Analyst Consensus Target %",
            "description": (
                "Where the current price sits relative to the analyst CONSENSUS price target, as "
                "a percent: (price - target_consensus) / target_consensus * 100. POSITIVE means "
                "price is above consensus (little implied upside left), negative means it is "
                "below (upside to the consensus number). The middle of the same range the low and "
                "high readings bracket. Unevaluable -- and so never firing, in either direction "
                "-- when the recommendation carries no FMPRating price targets."
            ),
            "type": "numeric",
            "example": "Require real upside to consensus: price_vs_target_consensus_percent <= -10"
        },
        ExpertEventType.N_DAYS_OPENED.value: {
            "name": "Days Position Open",
            "description": "For open positions: number of calendar days since the position was opened. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Review positions when days_opened >= 90 for rebalancing"
        },

        # Cooldown Gates (days since this expert last CLOSED the symbol)
        ExpertEventType.N_DAYS_SINCE_LAST_CLOSE.value: {
            "name": "Days Since Last Close (cooldown)",
            "description": (
                "Calendar days since THIS expert last closed a transaction on this symbol, in "
                "either direction and at any outcome. A cooldown gate: pair it with '>' on an "
                "entry rule so the same name cannot be re-bought the moment it is exited, which "
                "is how a strategy churns one symbol instead of trading a universe. The reference "
                "'now' is the recommendation's own timestamp -- the simulated as-of bar in a "
                "backtest -- so the number means the same thing in both runtimes. WHEN THIS "
                "EXPERT HAS NEVER CLOSED THE SYMBOL the value is a large sentinel, so a '>' "
                "cooldown gate PASSES: no prior trade means no cooldown to serve. A close that "
                "exists but cannot be aged or classified is a different case -- unevaluable, "
                "firing in neither direction, never the sentinel."
            ),
            "type": "numeric",
            "example": "Wait a week before re-entering the same name: days_since_last_close > 7"
        },
        ExpertEventType.N_DAYS_SINCE_LAST_PROFITABLE_CLOSE.value: {
            "name": "Days Since Last Profitable Close (cooldown)",
            "description": (
                "The same cooldown as days_since_last_close, counting only closes this expert "
                "took at a PROFIT. Use it to space out re-entries into a name that has already "
                "paid, while leaving an entry after a loss ungated. Never having closed the "
                "symbol profitably yields the large sentinel, so a '>' cooldown gate PASSES -- no "
                "prior winner means no cooldown to serve. A close whose P&L cannot be read is "
                "unevaluable instead and fires in neither direction."
            ),
            "type": "numeric",
            "example": "Do not immediately re-buy a name we just took profit on: days_since_last_profitable_close > 14"
        },
        ExpertEventType.N_DAYS_SINCE_LAST_LOSING_CLOSE.value: {
            "name": "Days Since Last Losing Close (cooldown)",
            "description": (
                "The same cooldown as days_since_last_close, counting only closes this expert "
                "took at a LOSS. The one most worth gating on: it stops the strategy walking "
                "straight back into the trade that just stopped it out. Never having closed the "
                "symbol at a loss yields the large sentinel, so a '>' cooldown gate PASSES -- no "
                "prior loss means no cooldown to serve, and a name that has only ever won is not "
                "held back. A close whose P&L cannot be read is unevaluable instead and fires in "
                "neither direction."
            ),
            "type": "numeric",
            "example": "Stand down after a stop-out: days_since_last_losing_close > 30"
        },
        ExpertEventType.N_CONFIDENCE.value: {
            "name": "Confidence Score",
            "description": "The expert's confidence level in this recommendation, typically 0.0-1.0 (0-100%). Higher = more confident. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Only enter trades when confidence >= 0.75 (75%)"
        },
        ExpertEventType.N_INSTRUMENT_ACCOUNT_SHARE.value: {
            "name": "Instrument Account Share",
            "description": "Current market value of the instrument position as a percentage of the expert's virtual equity (available balance). Useful for portfolio rebalancing and position sizing.",
            "type": "numeric",
            "example": "Rebalance when instrument_account_share > 15% (position too large) or < 5% (position too small)"
        },
        ExpertEventType.N_PERCENT_OPEN_TO_NEW_TARGET.value: {
            "name": "Percent Open Price to New Expert Target",
            "description": "For open positions: percentage from the position's open (entry) price to the expert's new target price. Positive = target above entry (profit potential for longs). Use to gate TP adjustments: only adjust if the expert target represents enough profit from your entry.",
            "type": "numeric",
            "example": "Only adjust TP when percent_open_to_new_target >= 2% (expert target at least 2% above entry)"
        },

        # Option / Price-Extreme Numeric Events
        ExpertEventType.N_PERCENT_BELOW_RECENT_HIGH.value: {
            "name": "Percent Below Recent High",
            "description": "Drawdown percentage of the current price below the ~20-day high (i.e. how deep the dip is). Higher values = deeper dip. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Buy the dip when percent_below_recent_high >= 15 (price 15%+ below its recent high)"
        },
        ExpertEventType.N_PERCENT_ABOVE_RECENT_LOW.value: {
            "name": "Percent Above Recent Low",
            "description": "Percentage the current price has rebounded above the ~20-day low. Higher values = stronger bounce off the lows. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Confirm a rebound when percent_above_recent_low >= 15 (price 15%+ above its recent low)"
        },
        ExpertEventType.N_PULLBACK_RSI_2.value: {
            "name": "Pullback RSI(2)",
            "description": "Wilder RSI with period 2 of the finished daily closes (0-100). Low values mean an oversold pullback. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Buy the dip when pullback_rsi_2 <= 25"
        },
        ExpertEventType.N_PULLBACK_RSI_3.value: {
            "name": "Pullback RSI(3)",
            "description": "Wilder RSI with period 3 of the finished daily closes (0-100). Low values mean an oversold pullback. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Buy the dip when pullback_rsi_3 <= 25"
        },
        ExpertEventType.N_PULLBACK_RSI_4.value: {
            "name": "Pullback RSI(4)",
            "description": "Wilder RSI with period 4 of the finished daily closes (0-100). Low values mean an oversold pullback. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Buy the dip when pullback_rsi_4 <= 25"
        },
        ExpertEventType.N_PULLBACK_RSI_5.value: {
            "name": "Pullback RSI(5)",
            "description": "Wilder RSI with period 5 of the finished daily closes (0-100). Low values mean an oversold pullback. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Buy the dip when pullback_rsi_5 <= 25"
        },
        ExpertEventType.N_PRICE_VS_SMA200_PERCENT.value: {
            "name": "Price vs SMA200",
            "description": "Percentage distance of the current price from the 200-day simple average of finished daily closes: (price - SMA200) / SMA200 * 100. Positive = above the long-term trend.",
            "type": "numeric",
            "example": "Only buy pullbacks in an uptrend: price_vs_sma200_percent >= 0"
        },
        ExpertEventType.N_IV_RANK.value: {
            "name": "IV Rank",
            "description": "Implied-volatility percentile (0-100) over the stored trailing ATM-IV window. Low IV rank favors buying premium (long calls/spreads); high IV rank favors selling premium (covered calls). Used with numeric comparisons.",
            "type": "numeric",
            "example": "Buy calls only in cheap volatility: iv_rank <= 30"
        },
        ExpertEventType.N_RELATIVE_VOLUME.value: {
            "name": "Relative Volume",
            "description": (
                "The UNDERLYING's volume on the current bar as a multiple of its own trailing "
                "20-bar average, with the current bar EXCLUDED from that average (1.0 = normal, "
                "2.0 = twice the recent pace). Use it to require real participation behind an "
                "entry, or to catch unusual activity. The underlying's volume, not a contract's: "
                "most individual option contracts print zero on most days, so a contract-level "
                "ratio is undefined far more often than it is informative. With too little "
                "history, or a zero-volume average, the value is UNKNOWN and the condition does "
                "not fire -- it never defaults to 1.0."
            ),
            "type": "numeric",
            "example": "Require participation behind the entry: relative_volume > 1.5"
        },
        ExpertEventType.N_IV_TO_REALIZED_VOL.value: {
            "name": "IV / Realised Volatility",
            "description": (
                "Current ATM implied volatility divided by the underlying's realised volatility "
                "(annualised stdev of the last 20 daily log returns). This is the variance risk "
                "premium: above 1.0 options are priced richer than the stock has actually been "
                "moving, which is the premium SELLER's edge; below 1.0 they are cheap relative "
                "to the realised move, which is the BUYER's. Different from iv_rank, which "
                "compares a symbol's IV only to its own history and says nothing about whether "
                "the stock is earning that IV. Missing IV, too little price history, or a flat "
                "tape leaves it UNKNOWN and the condition does not fire."
            ),
            "type": "numeric",
            "example": "Sell premium only when it is genuinely rich: iv_to_realized_vol > 1.2"
        },
        ExpertEventType.N_DAYS_TO_EARNINGS.value: {
            "name": "Days to Earnings",
            "description": "Calendar days until the underlying's next earnings announcement (best-effort, FMP-backed). Lower values mean earnings are imminent. Use it to TIME long-volatility entries just before earnings (straddle/strangle) or to AVOID opening positions that would straddle the event. If no upcoming earnings date is available the condition does not fire. Used with numeric comparisons.",
            "type": "numeric",
            "example": "Enter a straddle into earnings: days_to_earnings <= 5"
        },
        ExpertEventType.N_REC_DAYS_TO_EARNINGS.value: {
            "name": "Days to Earnings (expert-stamped)",
            "description": (
                "The same quantity as days_to_earnings, but READ BACK off the recommendation "
                "the ranking expert produced instead of fetched again. Use this when the "
                "strategy runs behind an earnings-event expert: that expert already resolved "
                "the event date to score the symbol, so gating on its number keeps the entry "
                "timing point-in-time consistent with the rank (one timing knob, not two that "
                "can disagree). A recommendation carrying no earnings stamp -- i.e. every "
                "recommendation from every other expert -- leaves this UNEVALUABLE and it does "
                "NOT fire in either direction; it is never read as 0 days away."
            ),
            "type": "numeric",
            "example": "Enter the straddle 1-5 days before the print: rec_days_to_earnings <= 3"
        },
        ExpertEventType.N_REC_DIRECTION.value: {
            "name": "Recommendation Direction (signed)",
            "description": (
                "The expert's direction call as a signed number on the 5-grade scale, centred "
                "on HOLD: SELL -2, UNDERWEIGHT -1, HOLD 0, OVERWEIGHT +1, BUY +2. The numeric "
                "twin of the bullish / bearish / current_rating_neutral flags: 'rec_direction "
                "> 0' is bullish (BUY or OVERWEIGHT), '< 0' is bearish (SELL or UNDERWEIGHT). "
                "Use it when the direction itself should be a searchable choice -- one "
                "threshold comparison covers both directions, where the flags fix the "
                "direction at authoring time. A recommendation whose action is ERROR (or any "
                "grade outside the five) is UNEVALUABLE and does NOT fire in either "
                "direction; it is never read as 0 (which would mean HOLD)."
            ),
            "type": "numeric",
            "example": "Enter only on a bearish call: rec_direction < 0"
        },
        ExpertEventType.N_DAYS_AFTER_EVENT.value: {
            "name": "Days after the Event",
            "description": (
                "For an open position opened off an earnings-event recommendation: calendar "
                "days since that event. 0 on the event day itself, 1 the next calendar day, "
                "and negative while the event is still ahead (the entry is taken days BEFORE "
                "the print). The reference is the event date the ENTRY order carried forward, "
                "not whatever recommendation is in hand now. Use it to take the post-print "
                "move and volatility crush a fixed number of days after the announcement. A "
                "position whose entry order carries no event date is UNEVALUABLE and does NOT "
                "fire in either direction."
            ),
            "type": "numeric",
            "example": "Close the straddle the day after the print: days_after_event >= 1"
        },
        ExpertEventType.N_ENTRY_TAG.value: {
            "name": "Entry Tag (style-group member)",
            "description": (
                "For an open position: which MEMBER of a composed (style-group) option expert "
                "opened it -- the integer tag the member's entry action stamped on its entry "
                "order. Style experts AND it into every member exit (entry_tag == <member "
                "tag>) so one open-positions ruleset carries each member's own exits. It is a "
                "LABEL: only == and != compare it, and the value must be a positive integer. "
                "A position whose entry order carries no tag is UNEVALUABLE and does NOT fire "
                "for either operator. Written by the style builder, not meant to be typed by "
                "hand: a wrong tag routes a position to another member's exits."
            ),
            "type": "numeric",
            "example": "Scope the long-call member's take-profit to its own positions: entry_tag == 1"
        },
        ExpertEventType.N_STRUCTURE_SHARE.value: {
            "name": "Structure Share (style member's share of the sleeve)",
            "description": (
                "For an option ENTRY rule of a style expert: the committed capital of the "
                "member this rule opens (open structures, assigned-stock cost basis and "
                "entries submitted this cycle) as a percent of the sleeve's equity. The rule "
                "passes while the share is below the threshold, so a member that already "
                "holds its share steps aside and the next member's rule is tried. Written "
                "by the style builder (style field structure_share), not meant to be typed "
                "by hand. FALSE, with an error logged, when the share cannot be measured."
            ),
            "type": "numeric",
            "example": "Cap the call-backspread member at 40% of the sleeve: structure_share < 40"
        },
        ExpertEventType.N_DAYS_TO_EXPIRY.value: {
            "name": "Days to Expiry (remaining option life)",
            "description": (
                "For open OPTION positions: calendar days of life REMAINING on the structure "
                "(expiry minus today). This is the complement of days_opened, which counts days "
                "ELAPSED — with a tuned entry DTE window the two are different quantities. Use it "
                "to express roll-at-DTE ('close/roll once only 21 days remain', the conventional "
                "point for 30-45 DTE structures) or a 0DTE exit ('close on the expiry day', "
                "days_to_expiry <= 0). The value is 0 on the expiry date itself and NEGATIVE for a "
                "structure still open past expiry. If the expiry cannot be determined — no expiry "
                "recorded anywhere, or the legs disagree — the condition is unevaluable and does "
                "NOT fire in either direction (it is never treated as 0 days left). WHICH LEG IT "
                "READS: for a strategy declared multi-expiry (pmcc), where the legs legitimately "
                "sit on two dates, this condition reads the LONG leg — it is the structure-exit / "
                "roll-floor question, 'is there still life to roll into?', so a PMCC is not closed "
                "just because its short overlay is expiring on schedule. Single-expiry structures "
                "are unaffected (one date is the answer, no leg rule applies), and legs that "
                "disagree on an UNDECLARED strategy remain unevaluable."
            ),
            "type": "numeric",
            "example": "Roll/close the structure when days_to_expiry <= 21"
        },
        ExpertEventType.N_SHORT_LEG_DAYS_TO_EXPIRY.value: {
            "name": "Short Leg Days to Expiry (the roll window)",
            "description": (
                "Calendar days of life remaining on the structure's SHORT leg. The sibling of "
                "days_to_expiry, and it asks the OTHER question: days_to_expiry reads the LONG "
                "leg ('is there still life to roll into?', the roll FLOOR), while this reads the "
                "SHORT leg ('is the overlay due to be rolled?', the roll WINDOW). On a "
                "single-expiry structure both read the same date and this is simply days to "
                "expiry; on a two-expiry structure such as a poor man's covered call they "
                "deliberately differ. Use it to drive a roll_pmcc_short action a few days before "
                "the overlay expires. Unevaluable — and so never firing, in either direction — "
                "when the structure has no held short leg or its legs cannot be read."
            ),
            "type": "numeric",
            "example": "Roll the overlay when short_leg_days_to_expiry <= 3"
        },
        ExpertEventType.N_COVERED_CALL_DAYS_TO_EXPIRY.value: {
            "name": "Covered Call Days to Expiry (the written call's own clock)",
            "description": (
                "Calendar days of life remaining on the covered CALL this expert wrote on the "
                "underlying. Use it on a strategy whose ENTRY is the stock and whose call is an "
                "overlay (a covered-call or wheel strategy): pair it with a close_option action "
                "targeting the covered call to buy the call back before it expires, leaving the "
                "shares held so the next one can be written. It is NOT interchangeable with "
                "days_to_expiry: that one measures the option on the position being evaluated, "
                "which on a stock-entry strategy is the stock, so it can never see the written "
                "call. This condition looks the call up by expert and underlying instead, the "
                "same way has_covered_call does. Unevaluable - and so never firing, in either "
                "direction - when no covered call is held (none written yet, or already bought "
                "back), when the held call has no recorded expiry, or when two calls with "
                "different expiries are held at once."
            ),
            "type": "numeric",
            "example": "Buy the written call back when covered_call_days_to_expiry <= 7"
        },
        ExpertEventType.N_SPY_TREND_REGIME.value: {
            "name": "SPY Trend Regime (market gate)",
            "description": (
                "The MARKET's trend, not the instrument's: SPY's last finished daily close against "
                "its 200-day average, and whether its 50-day average is rising (now vs 10 sessions "
                "ago). Compare with '==' against a mode: up (1: above and rising), pullback (2: "
                "above and falling), bear_rally (3: below and rising), down (4: below and falling), "
                "above_200 (5: up or pullback), below_200 (6: bear_rally or down). The same rule "
                "runs in the backtest and live. UNKNOWN NEVER PASSES: with fewer than 210 SPY "
                "closes, no SPY data or nothing published yet the gate is false and says why in the "
                "activity log (no_regime / insufficient_history); a backtest logs the first date a "
                "regime exists, so a window that starts earlier trades fewer days. Live reads SPY "
                "daily closes from FMP like the stock prices; a backtest on another history source "
                "can classify a few days differently, and a live account whose data feed is not FMP "
                "only logs a daily warning (it is not refused)."
            ),
            "type": "numeric",
            "example": "Enter only when spy_trend_regime == 5 (SPY above its 200-day average)"
        },
        ExpertEventType.N_SPY_VOL_REGIME.value: {
            "name": "SPY Volatility Regime (market gate)",
            "description": (
                "The MARKET's volatility regime: SPY's 20-day realised volatility ranked over the "
                "last 504 sessions (calm below the 30th percentile, stressed above the 70th). "
                "Compare with '==' against a mode: calm (1), normal (2), stressed (3), "
                "not_stressed (4: calm or normal), not_calm (5: normal or stressed). UNKNOWN NEVER "
                "PASSES: with fewer than 524 SPY closes, no SPY data or nothing published yet the "
                "gate is false and says why (no_regime / insufficient_history). Same source rule as "
                "spy_trend_regime: live reads FMP daily closes; the vol percentile is the axis most "
                "sensitive to a different history source."
            ),
            "type": "numeric",
            "example": "Sell premium only when spy_vol_regime == 4 (SPY not stressed)"
        },
        ExpertEventType.N_CREDIT_DECAYED_PCT.value: {
            "name": "Credit Decayed % (the buyback trigger)",
            "description": (
                "How much of the SHORT overlay's own collected credit has decayed away, as a "
                "percentage: 0 the day it was sold, 100 when it can be bought back for nothing, "
                "and NEGATIVE when it has moved against the position and now costs more than it "
                "brought in. The second roll trigger beside the expiry window — buy the overlay "
                "back early once most of its premium is gone, rather than holding it for the "
                "last few cents. The basis is that leg's OWN entry premium, not the structure's "
                "net, so it measures the overlay in front of you rather than drifting with the "
                "position's history. Unevaluable when the overlay cannot be priced or was sold "
                "for nothing (an undefined percentage, never 100%)."
            ),
            "type": "numeric",
            "example": "Roll the overlay early when credit_decayed_pct >= 70"
        },
        ExpertEventType.N_LONG_LEG_DELTA.value: {
            "name": "Long Leg Delta (the structure's cover)",
            "description": (
                "The ABSOLUTE delta of the structure's LONG leg — for a poor man's covered call, "
                "the LEAPS. A stock replacement is one because its delta is near 1; once the "
                "underlying has fallen far enough that the long tracks it at half a share, the "
                "position that is open is no longer the position that was opened. Use it as a "
                "structure exit ('close both legs when long_leg_delta < 0.50'). Unevaluable — "
                "and so never firing — when no quote for that contract carries a delta, which "
                "is the case for any data source that publishes no greeks."
            ),
            "type": "numeric",
            "example": "Close the structure when long_leg_delta < 0.50"
        },
        ExpertEventType.N_SHORT_LEG_DELTA.value: {
            "name": "Short Leg Delta (is the short tested?)",
            "description": (
                "The ABSOLUTE delta of the position's held SHORT leg - for a cash-secured put, the "
                "put itself. It grows as the stock falls toward and through the strike, so it reads "
                "how 'tested' the short is. Use it to roll a short put out before it is assigned "
                "('roll_short_put_out when short_leg_delta >= 0.50'). Unevaluable - and so never "
                "firing - when no quote carries a delta, or when the reported delta is outside "
                "[-1, 1] (bad data); a threshold above 1 therefore never fires."
            ),
            "type": "numeric",
            "example": "Roll the put out when short_leg_delta >= 0.50"
        },
        ExpertEventType.N_OPTION_ROLL_COUNT.value: {
            "name": "Option Roll Count",
            "description": (
                "How many roll orders (roll_short_put_out, roll_short_put_up, roll_pmcc_short) have "
                "FILLED on the position being evaluated, read from its order history: 0 for a "
                "position never rolled. An order that never filled counts nothing. Use it to cap "
                "how many times one position may be rolled."
            ),
            "type": "numeric",
            "example": "Roll only while option_roll_count < 2"
        },
        ExpertEventType.N_LOSS_PCT_OF_MAX_LOSS.value: {
            "name": "Loss as % of Max Loss (defined-risk stop)",
            "description": (
                "For open OPTION structures whose maximum loss was MEASURED at entry: the "
                "current unrealized loss as a percentage of that defined max loss. Positive "
                "while losing, +100 when the entire defined risk is gone, negative while "
                "profitable. Scale-free: 50% always means half the defined risk, for any "
                "contract count -- unlike a %-of-credit stop, which drifts with however much "
                "credit was collected. The denominator is the max_loss_per_contract persisted "
                "on the entry order at submit; structures with no measured max loss (e.g. a "
                "short call) never persist one, so for them the condition is unevaluable and "
                "does NOT fire in either direction -- absence is never read as a number."
            ),
            "type": "numeric",
            "example": "Stop out once half the defined risk is gone: loss_pct_of_max_loss > 50"
        },
        ExpertEventType.N_PROFIT_MULTIPLE_OF_PREMIUM.value: {
            "name": "Profit Multiple of Premium (take-profit)",
            "description": (
                "For an open LONG (debit) option position or spread: the current structure "
                "value as a multiple of the entry premium PAID -- current_value / "
                "entry_premium. A value of 3.0 means the position is now worth 3x what it "
                "cost. Scale-free: 1 contract and 5 contracts read the identical multiple, "
                "for any contract count. Meaningless for a CREDIT (SELL) entry -- there is "
                "no multiple of a premium that was never paid -- so on a credit structure, "
                "an order with no resolvable transaction, or a P&L that cannot be priced "
                "(missing quote/multiplier) the condition is unevaluable and does NOT fire "
                "in either direction. A profit-side (take-profit) gate, not a stop."
            ),
            "type": "numeric",
            "example": "Take profit at 3x the entry premium: profit_multiple_of_premium >= 3.0"
        }
    }


def get_action_type_documentation() -> dict:
    """
    Get comprehensive documentation for all ExpertActionType values.
    
    Returns:
        Dictionary mapping action type values to their documentation.
    """
    return {
        ExpertActionType.SELL.value: {
            "name": "Bearish (Sell)",
            "description": ("A SELL, as at the broker. While this expert is long it closes or "
                            "reduces the long (capped at the shares held, so it never flips to "
                            "short). From flat it opens a short, sized and protected like a buy "
                            "entry (stop above the price, take-profit below), which needs a "
                            "SELL/UNDERWEIGHT recommendation. Netting rule: an order opposite to "
                            "an open position only reduces or closes it; a new position in the "
                            "other direction opens only from flat. Refused while this expert is "
                            "already short (it would add to the short), while it holds both a "
                            "long and a short (a legacy hedge), or when the broker is long the "
                            "symbol for another expert."),
            "use_cases": [
                "Enter a short position from flat when bearish signals are detected (needs enable_sell)",
                "Close or trim an existing long position to take profits or cut losses (needs enable_buy)",
                "Exit the market on negative sentiment change"
            ],
            "parameters": ("Optional Close % (1-100, empty = 100): when the sell closes this "
                           "expert's long, only that percent of it is sold (fractional shares are "
                           "preserved; a partly filled lot is refused when it cannot be resized). A "
                           "percent rule RE-TRIMS EVERY TIME IT MATCHES (100 -> 50 -> 25 ...), so "
                           "gate it with conditions that stop it matching again. Closing a long "
                           "needs enable_buy; opening a short from flat needs enable_sell."),
            "example": "When rating changes to NEGATIVE and confidence > 70%, action: SELL"
        },
        ExpertActionType.BUY.value: {
            "name": "Bullish (Buy)",
            "description": ("A BUY, as at the broker. While this expert is short it covers or "
                            "reduces the short (capped at the shares held, so it never flips to "
                            "long). From flat or long it is a long entry, sized by the risk "
                            "manager and gated on enable_buy, as before. Refused while this "
                            "expert holds both a long and a short (a legacy hedge)."),
            "use_cases": [
                "Enter a long position when bullish signals detected",
                "Cover or trim an existing short position to take profits or cut losses (needs enable_sell)",
                "Enter the market on positive sentiment change"
            ],
            "parameters": ("Optional Close % (1-100, empty = 100): when the buy covers this "
                           "expert's short, only that percent of it is bought back (fractional "
                           "shares are preserved; a partly filled lot is refused when it cannot "
                           "be resized). A percent rule RE-TRIMS EVERY TIME IT MATCHES (100 -> 50 -> "
                           "25 ...), so gate it with conditions that stop it matching again. "
                           "Covering a short needs enable_sell; an entry ignores the percent."),
            "example": "When rating is POSITIVE and confidence > 75% and no_position, action: BUY"
        },
        ExpertActionType.CLOSE.value: {
            "name": "CLOSE",
            "description": "Close the existing open position for this symbol, regardless of whether it's long or short. This is a convenience action that automatically determines the correct side.",
            "use_cases": [
                "Exit position when target price reached",
                "Close position when rating changes to NEUTRAL",
                "Close position after holding for maximum time period",
                "Emergency exit on major rating reversals"
            ],
            "parameters": "No additional parameters needed - automatically closes the position",
            "example": "When percent_to_target <= 2% or days_opened >= 180, action: CLOSE"
        },
        ExpertActionType.ADJUST_TAKE_PROFIT.value: {
            "name": "Adjust Take Profit",
            "description": "Modify the take-profit price for an existing open position. Used to lock in gains or adjust profit targets based on changing market conditions. Long vs short comes from the POSITION's side (the recommendation is used only when there is no position), so a bearish bar on a held long still sets a long-side target. Skipped on a transaction the same pass closed or reduced, on an option transaction, and on the whole symbol for the pass when a close on it raised or has an uncertain outcome.",
            "use_cases": [
                "Raise take-profit target when price moves favorably (trailing profit)",
                "Lower take-profit target when volatility increases",
                "Set take-profit based on updated expert price targets"
            ],
            "parameters": "Requires reference value (order_open_price, current_price, expert_target_price) and percentage/amount adjustment",
            "example": "When profit_loss_percent >= 15%, adjust_take_profit to current_price + 5%"
        },
        ExpertActionType.ADJUST_STOP_LOSS.value: {
            "name": "Adjust Stop Loss",
            "description": "Modify the stop-loss price for an existing open position. Used to protect profits or limit losses based on price movement and market conditions. A rule only TIGHTENS an existing stop; a looser request keeps the current stop, unless the expert setting allow_ruleset_sl_loosen is on, which lets it loosen down to (up to, for shorts) the trade's max-loss stop (the stop it was sized on) and no further; trades with no recorded max-loss stop are never loosened. The SL minimum-distance floor never turns a tightening rule into a loosen. Long vs short comes from the POSITION's side (the recommendation is used only when there is no position), so a bearish bar on a held long still sets a stop below the price. Skipped on a transaction the same pass closed or reduced, on an option transaction, and on the whole symbol for the pass when a close on it raised or has an uncertain outcome.",
            "use_cases": [
                "Raise stop-loss as price moves up (trailing stop)",
                "Tighten stop-loss when approaching target",
                "Loosen stop-loss if conviction increases (requires allow_ruleset_sl_loosen; never past the max-loss stop; trades with no recorded max-loss stop are never loosened)",
                "Move stop-loss to breakeven after certain profit threshold"
            ],
            "parameters": "Requires reference value (order_open_price, current_price, expert_target_price) and percentage/amount adjustment",
            "example": "When profit_loss_percent >= 10%, adjust_stop_loss to entry price (breakeven)"
        },
        ExpertActionType.INCREASE_INSTRUMENT_SHARE.value: {
            "name": "Increase Instrument Share",
            "description": "Increase position size to reach a target percentage of virtual equity. Respects max_virtual_equity_per_instrument_percent setting and available balance constraints.",
            "use_cases": [
                "Scale into high-conviction positions",
                "Rebalance portfolio when instrument share is too low",
                "Increase allocation when confidence improves",
                "Build position gradually over time"
            ],
            "parameters": "Requires the target percent of virtual equity (e.g., 15.0 for 15%), saved as target_percent by the rule editor or value in exported rules; either key works, and both set but different is refused. Automatically calculates required quantity.",
            "example": "When confidence >= 85% and instrument_account_share < 10%, increase_instrument_share to 12%"
        },
        ExpertActionType.DECREASE_INSTRUMENT_SHARE.value: {
            "name": "Decrease Instrument Share",
            "description": "Decrease position size to reach a target percentage of virtual equity. Maintains minimum of 1 share unless fully closing (target 0%). Used for risk management and rebalancing.",
            "use_cases": [
                "Reduce overweight positions for diversification",
                "Take partial profits while maintaining position",
                "Rebalance when instrument share exceeds target",
                "Reduce exposure when confidence decreases"
            ],
            "parameters": "Requires the target percent of virtual equity (e.g., 5.0 for 5%), saved as target_percent by the rule editor or value in exported rules; either key works, and both set but different is refused. Keeps minimum 1 share if target > 0%. Automatically calculates quantity to sell.",
            "example": "When instrument_account_share > 15%, decrease_instrument_share to 10% (rebalance)"
        },
        ExpertActionType.STOP_PROCESSING.value: {
            "name": "Stop Processing",
            "description": "A guard rule: when its conditions match, evaluation of the REST of the ruleset halts immediately (no later rule in the list is evaluated this cycle). Used to short-circuit a ruleset rather than to place or modify an order.",
            "use_cases": [
                "Freeze all further rule evaluation while a data-quality condition holds (e.g. a stale quote)",
                "Enforce a one-shot precedence: once an earlier rule's guard fires, later rules must not also fire this cycle",
                "Emergency circuit-breaker gated on an account- or market-level condition"
            ],
            "parameters": "No additional parameters - the action itself carries no order fields. Only its rule's own conditions matter.",
            "example": "When account_drawdown_percent >= 20%, stop_processing (halts the rest of this ruleset for the cycle)"
        },

        # Option Actions
        ExpertActionType.BUY_CALL.value: {
            "name": "Buy Call",
            "description": "Open a long call option on the underlying - a directional, leveraged bullish play where the maximum loss is the premium paid (premium-at-risk).",
            "use_cases": [
                "Take leveraged bullish exposure with capped downside (premium only)",
                "Buy the dip in cheap volatility (low iv_rank) for upside convexity",
                "Express a high-conviction bullish thesis without tying up full share notional"
            ],
            "parameters": "strike_method (delta | percent_otm | consensus_target), strike_param, dte_min, dte_max, sizing (pct_equity), min_open_interest, max_spread_pct",
            "example": "When bullish and iv_rank <= 30 and not has_option_position, buy_call (delta ~0.40, 30-60 DTE, 2% equity)"
        },
        ExpertActionType.OPEN_BULL_CALL_SPREAD.value: {
            "name": "Open Bull Call Spread",
            "description": "Open a debit call spread (buy a lower-strike call, sell a higher-strike call). Defined-risk bullish structure where maximum loss equals the net debit paid and upside is capped at the short strike.",
            "use_cases": [
                "Bullish exposure with strictly defined, smaller cost than an outright call",
                "Reduce premium outlay by selling upside when targeting a specific price level",
                "Trade a moderate up-move while capping risk to the net debit"
            ],
            "parameters": "long/short strike params (e.g. long delta or percent_otm, short strike width), dte_min, dte_max, max_risk sizing (pct_equity / net debit), min_open_interest, max_spread_pct",
            "example": "When bullish and percent_to_new_target >= 5%, open_bull_call_spread (long ~0.40 delta / short +5% OTM, 30-60 DTE)"
        },
        ExpertActionType.SELL_COVERED_CALL.value: {
            "name": "Sell Covered Call",
            "description": "Write (sell) a call against a held equity long as an income overlay. Used in open_positions rules; collects premium while capping upside at the short strike on the covered shares.",
            "use_cases": [
                "Generate income on a long equity position during sideways/neutral conditions",
                "Sell premium when iv_rank is high (expensive volatility)",
                "Set a soft exit target by writing calls at a strike you'd be happy to sell at"
            ],
            "parameters": "strike_method/param (OTM, e.g. percent_otm or delta), dte_min, dte_max, min_open_interest, max_spread_pct",
            "example": "When has_position and iv_rank >= 60 and not has_covered_call, sell_covered_call (5% OTM, 30-45 DTE)"
        },
        ExpertActionType.BUY_PUT.value: {
            "name": "Buy Put",
            "description": "Open a long put option on the underlying - a directional, leveraged bearish play where the maximum loss is the premium paid (premium-at-risk).",
            "use_cases": [
                "Take leveraged bearish exposure with capped downside (premium only)",
                "Hedge or speculate on a decline when iv_rank is low (cheap volatility)",
                "Express a high-conviction bearish thesis without shorting shares"
            ],
            "parameters": "strike_method (delta | percent_otm | consensus_target), strike_param, dte_min, dte_max, sizing (pct_equity), min_open_interest, max_spread_pct",
            "example": "When bearish and iv_rank <= 30 and not has_option_position, buy_put (delta ~0.40, 30-60 DTE, 2% equity)"
        },
        ExpertActionType.OPEN_BEAR_PUT_SPREAD.value: {
            "name": "Open Bear Put Spread",
            "description": "Open a debit put spread (buy a higher-strike put, sell a lower-strike put). Defined-risk bearish structure where maximum loss equals the net debit paid and profit is capped at the short strike.",
            "use_cases": [
                "Bearish exposure with strictly defined, smaller cost than an outright put",
                "Reduce premium outlay by selling downside when targeting a specific price level",
                "Trade a moderate down-move while capping risk to the net debit"
            ],
            "parameters": "long/short strike params (e.g. long delta or percent_otm, short strike width), dte_min, dte_max, max_risk sizing (pct_equity / net debit), min_open_interest, max_spread_pct",
            "example": "When bearish and percent_to_new_target >= 5%, open_bear_put_spread (long ~0.40 delta / short -5% OTM, 30-60 DTE)"
        },
        ExpertActionType.BUY_PROTECTIVE_PUT.value: {
            "name": "Buy Protective Put",
            "description": "Buy a put against a held equity long as a downside hedge (one contract per 100 shares). Used in open_positions rules; caps losses below the put strike while keeping full upside, at the cost of the premium paid.",
            "use_cases": [
                "Hedge a long equity position against a drawdown while keeping upside",
                "Insure gains ahead of an uncertain catalyst (e.g. earnings) without selling shares",
                "Set a defined floor on a position you want to hold through volatility"
            ],
            "parameters": "strike_method/param (OTM, e.g. percent_otm or delta), dte_min, dte_max, min_open_interest, max_spread_pct",
            "example": "When has_position and percent_below_recent_high >= 5% and not has_protective_put, buy_protective_put (5% OTM, 30-45 DTE)"
        },
        ExpertActionType.SELL_CASH_SECURED_PUT.value: {
            "name": "Sell Cash-Secured Put",
            "description": "Write (sell) a put while reserving cash equal to the assignment cost (strike * 100 per contract). Short-premium income/entry strategy: collect the put premium now; if the underlying closes below the strike at expiry the shares are assigned (put to you) at the strike. The reserved cash is held against available buying power until the position is closed/expires.",
            "use_cases": [
                "Generate income from premium while willing to own the underlying at the strike",
                "Enter a long-equity position at a discount (effective cost = strike - premium) if assigned",
                "Sell premium when iv_rank is high (expensive volatility) on a name you'd buy"
            ],
            "parameters": "strike_method (delta | percent_otm | consensus_target), strike_param, dte_min, dte_max, sizing (pct_equity sized against the strike*100 cash reserve), min_open_interest, max_spread_pct",
            "example": "When neutral-to-bullish and iv_rank >= 60, sell_cash_secured_put (delta ~0.30, 30-45 DTE). Reserves strike*100 cash; assignment risk if it goes ITM."
        },
        ExpertActionType.OPEN_BEAR_CALL_SPREAD.value: {
            "name": "Open Bear Call Spread",
            "description": "Open a credit call spread (sell a lower-strike call, buy a higher-strike call). Short-premium, defined-risk bearish/neutral structure: you collect a net credit (short.bid - long.ask) up front and the maximum loss equals (spread width - net credit), which is reserved against buying power. The short leg carries assignment risk if it finishes in the money.",
            "use_cases": [
                "Bearish/neutral exposure with strictly defined risk and an up-front credit",
                "Sell premium above resistance when iv_rank is high (expensive volatility)",
                "Profit from time decay while the underlying stays below the short strike"
            ],
            "parameters": "long/short strike params (short = closer/lower-strike sold leg, long = further-OTM/higher-strike bought leg), dte_min, dte_max, max-loss sizing (pct_equity / (width - net credit)), min_open_interest, max_spread_pct",
            "example": "When bearish and iv_rank >= 60, open_bear_call_spread (short ~0.30 delta / long +5 strikes, 30-45 DTE). Net credit limit is negative; max-loss (width - credit) is reserved."
        },
        ExpertActionType.OPEN_BULL_PUT_SPREAD.value: {
            "name": "Open Bull Put Spread",
            "description": "Open a credit put spread (sell a higher-strike put, buy a lower-strike put, same expiry). Short-premium, defined-risk bullish/neutral structure - the put mirror of the bear call spread and the canonical defined-risk income trade: you collect a net credit (short.bid - long.ask) up front and the maximum loss equals (spread width - net credit), which is reserved against buying power. It pays as long as the underlying stays ABOVE the short strike. The short leg carries ASSIGNMENT risk if it finishes in the money, and the long wing does NOT reduce that: the short put can be assigned tonight while exercising your own lower-strike put is a choice made later, so the account is charged the FULL short strike of delivery capacity.",
            "use_cases": [
                "Bullish/neutral exposure with strictly defined risk and an up-front credit",
                "Sell premium below support when iv_rank is high (expensive volatility)",
                "Collect income on a name you are constructive on without reserving the full cash a cash-secured put demands"
            ],
            "parameters": "long/short strike params (short = closer/higher-strike sold leg, long = further-OTM/lower-strike bought leg), dte_min, dte_max, max-loss sizing (pct_equity / (width - net credit)), min_open_interest, max_spread_pct",
            "example": "When bullish and iv_rank >= 60, open_bull_put_spread (short ~0.30 delta / long -5 strikes, 30-45 DTE). Net credit limit is negative; max-loss (width - credit) is reserved and the full short strike is charged against assignment capacity."
        },
        ExpertActionType.OPEN_STRADDLE.value: {
            "name": "Open Long Straddle",
            "description": "Buy an at-the-money call AND an at-the-money put at the SAME strike (the strike nearest spot) and SAME expiry. Long-volatility debit structure that profits from a large move in EITHER direction. Net debit = call.ask + put.ask is paid up front; the position loses if the underlying stays near the strike. Commonly used to play an expected volatility expansion (e.g. ahead of earnings).",
            "use_cases": [
                "Play an expected big move ahead of a catalyst (earnings, FDA, ruling) when direction is unknown",
                "Buy volatility when iv_rank is low (cheap) and days_to_earnings is small",
                "Express a market-neutral, long-gamma view"
            ],
            "parameters": "dte_min, dte_max, net-debit sizing (pct_equity / (call.ask + put.ask)), min_open_interest, max_spread_pct. The strike is chosen ATM automatically (same strike for both legs).",
            "example": "When iv_rank <= 30 and days_to_earnings <= 5, open_straddle (ATM call + put, 20-45 DTE, 10% equity by net debit)."
        },
        ExpertActionType.OPEN_STRANGLE.value: {
            "name": "Open Long Strangle",
            "description": "Buy an out-of-the-money call (above spot) AND an out-of-the-money put (below spot) at DIFFERENT strikes, both OTM by a configurable percent (default 5%). Cheaper long-volatility variant of the straddle: lower net debit but it needs a larger move to pay off. Net debit = call.ask + put.ask is paid up front.",
            "use_cases": [
                "Cheaper long-volatility play when you expect an outsized move",
                "Buy volatility when iv_rank is low (cheap) into a catalyst",
                "Express a market-neutral, long-gamma view with a wider break-even than a straddle"
            ],
            "parameters": "strike_param = OTM distance percent for BOTH legs (default 5%), dte_min, dte_max, net-debit sizing (pct_equity / (call.ask + put.ask)), min_open_interest, max_spread_pct.",
            "example": "When iv_rank <= 30 and days_to_earnings <= 5, open_strangle (5% OTM call + put, 20-45 DTE, 10% equity by net debit)."
        },
        ExpertActionType.OPEN_SHORT_STRADDLE.value: {
            "name": "Open Short Straddle",
            "description": "Sell an at-the-money call AND an at-the-money put at the SAME strike (nearest spot) and SAME expiry. Short-volatility credit structure that profits when the underlying stays near the strike; the net credit (call.bid + put.bid) is the maximum gain and both legs are UNCOVERED (a naked short call has unbounded upside risk, a naked short put's downside is bounded only by the strike going to zero). Reg-T margin is reserved against BOTH legs. Excluded from the options grid-2 search (2026-08-31, unbounded-risk decision) but the builder, reserve math, and settlement remain fully supported for direct/manual use.",
            "use_cases": [
                "Sell rich, symmetric premium when iv_rank is very high and a large move either way is not expected",
                "Income strategy on a range-bound name with no directional view",
                "Manual/expert-directed use only -- not part of the searched grid space"
            ],
            "parameters": "dte_min, dte_max, net-credit sizing against Reg-T margin, min_open_interest, max_spread_pct. The strike is chosen ATM automatically (same strike for both legs).",
            "example": "When iv_rank >= 80 and range_bound, open_short_straddle (ATM call + put, 25-45 DTE). UNBOUNDED risk on the call leg -- size and margin accordingly."
        },
        ExpertActionType.OPEN_SHORT_STRANGLE.value: {
            "name": "Open Short Strangle",
            "description": "Sell an out-of-the-money call (above spot) AND an out-of-the-money put (below spot) at DIFFERENT strikes, both OTM by a configurable percent or delta. Short-volatility credit structure, the strangle mirror of the short straddle: lower credit than an ATM straddle but a wider profitable range. Both legs are UNCOVERED (the same unbounded-upside call risk as the short straddle). Reg-T margin is reserved against BOTH legs. Excluded from the options grid-2 search (2026-08-31, unbounded-risk decision) but the builder, reserve math, and settlement remain fully supported for direct/manual use.",
            "use_cases": [
                "Sell premium with a wider break-even than a short straddle when iv_rank is high",
                "Income strategy on a range-bound name with a defined OTM buffer on both sides",
                "Manual/expert-directed use only -- not part of the searched grid space"
            ],
            "parameters": "strike_method/strike_param (or delta target) for each leg's OTM distance, dte_min, dte_max, net-credit sizing against Reg-T margin, min_open_interest, max_spread_pct.",
            "example": "When iv_rank >= 80 and range_bound, open_short_strangle (~0.20 delta call + put, 25-45 DTE). UNBOUNDED risk on the call leg -- size and margin accordingly."
        },
        ExpertActionType.OPEN_IRON_CONDOR.value: {
            "name": "Open Iron Condor",
            "description": "Open a defined-risk, four-leg credit structure: sell an OTM put spread AND sell an OTM call spread (same expiry), i.e. a bear call spread stacked with a bull put spread. Profits when the underlying stays between the two short strikes at expiry. Net credit = (call spread credit) + (put spread credit); maximum loss is the WIDER of the two wing widths minus the total credit, reserved against buying power. Every leg is covered by construction (defined risk on both sides).",
            "use_cases": [
                "Collect premium on a range-bound name with strictly defined risk on both the upside and downside",
                "Sell rich premium (high iv_rank) without the unbounded risk of a short strangle",
                "Widen or narrow the profitable range independently of the wing width (defined-risk) gene"
            ],
            "parameters": "strike_param (OTM distance for the short strikes on both sides), wing_width_pct (distance to the long/protective strikes), dte_min, dte_max, max-loss sizing (pct_equity / (wing width - total credit)), min_open_interest, max_spread_pct.",
            "example": "When iv_rank >= 60 and range_bound, open_iron_condor (shorts ~12% OTM, 5% wings, 25-45 DTE). Max loss (wing width - credit) is reserved; every leg is defined-risk."
        },
        ExpertActionType.OPEN_JADE_LIZARD.value: {
            "name": "Open Jade Lizard",
            "description": "Open a three-leg credit structure: a short put (cash-secured, full-notional reserve) plus a call credit spread (short call + long call wing). Constructed so the total credit collected exceeds the call spread's width -- the structure then has NO UPSIDE RISK at all (a rally past the short call is a wash or a small gain, never a loss from that side), leaving downside risk on the naked short put alone, exactly like a cash-secured put. Full-notional (strike*100) reserve applies because of the uncovered put leg.",
            "use_cases": [
                "Collect richer premium than a bare cash-secured put by adding a (risk-free on that side) call spread on top",
                "Neutral-to-bullish income when iv_rank is high and a big rally is not the concern",
                "Express the same downside thesis as a cash-secured put with extra yield from the call side"
            ],
            "parameters": "strike_param (short strike distances for both the put and the call spread), wing_width_pct (call spread width), dte_min, dte_max, sizing against the strike*100 cash reserve, min_open_interest, max_spread_pct.",
            "example": "When neutral-to-bullish and iv_rank >= 60, open_jade_lizard (short put ~10% OTM, short call ~10% OTM + 5% wing, 25-45 DTE). Full-notional reserve on the put leg; no upside risk if sized so total credit > call-spread width."
        },
        ExpertActionType.OPEN_CALL_BUTTERFLY.value: {
            "name": "Open Call Butterfly",
            "description": "Open a defined-risk, three-strike debit structure: buy 1 lower-strike call, sell 2 middle-strike calls (the body), buy 1 higher-strike call, all same expiry, equal wing widths. Profits most if the underlying pins exactly at the body strike at expiry; maximum loss is the net debit paid, maximum gain is (wing width - net debit). The 2x short body is COVERED by the two long wings (never charged naked).",
            "use_cases": [
                "Bet on the underlying pinning near a specific level (e.g. a round number, a prior high) by expiry",
                "Cheap, defined-risk way to express a narrow-range thesis for a small debit",
                "Profit from time decay concentrated around the body strike when direction is a tight-range call"
            ],
            "parameters": "strike_param (the body strike's OTM distance from spot; 0.0 = ATM body), wing_width_pct (distance from the body to each wing), dte_min, dte_max, net-debit sizing, min_open_interest, max_spread_pct.",
            "example": "When pinning_thesis and iv_rank <= 40, open_call_butterfly (ATM body, 10% wings, 30-45 DTE). Max loss = net debit; max gain = wing width - debit."
        },
        ExpertActionType.OPEN_PUT_RATIO_SPREAD.value: {
            "name": "Open Put Ratio Spread",
            "description": "Open a 1x2 put FRONTSPREAD (the mirror of the call/put backspreads below): BUY 1 higher-strike put, SELL 2 lower-strike puts, same expiry -- net SHORT options, typically entered for a net credit or small debit. Profits most if the underlying settles near the short strikes; below the short strikes the extra uncovered short put makes the structure's downside effectively UNBOUNDED (until the underlying hits zero). Full-notional reserve applies because of the extra uncovered short leg.",
            "use_cases": [
                "Collect a credit on a mildly bearish-to-neutral thesis while accepting tail risk far below the short strikes",
                "Cheapen a bearish put purchase by selling an extra put further out to finance it",
                "Manual/expert-directed use where the far-downside tail is explicitly accepted and sized for"
            ],
            "parameters": "strike_param (long/short strike distances, decoded as the [long, short] pair), wing_width_pct, dte_min, dte_max, sizing against the full-notional reserve, min_open_interest, max_spread_pct.",
            "example": "When mildly bearish and iv_rank >= 50, open_put_ratio_spread (long ~5% OTM / short ~10% OTM, 25-45 DTE). Full-notional reserve on the extra short put; downside below the short strikes is effectively unbounded."
        },
        ExpertActionType.OPEN_CALL_BACKSPREAD.value: {
            "name": "Open Call Backspread",
            "description": "Open a 1x2 call ratio BACKSPREAD (the mirror of the put ratio FRONTspread above, and net LONG rather than net short): SELL 1 nearer-strike call, BUY 2 further-OTM calls of the same expiry. Convexity financed by the short leg -- the short call is COVERED by the two long calls by construction (never charged naked, unlike the put ratio spread above), so the structure's maximum loss is BOUNDED and the worst case pins at the LONG strike (the two longs' payoff exactly offsets the short there; above the break-even past that pin the two longs outrun the one short and profit is unbounded). Net credit-or-debit both admissible depending on the delta spread priced. Sized off MEASURED max loss at that pin (not premium collected) -- the known premium-vs-max-loss sizing gap other credit-adjacent structures have is closed for this builder.",
            "use_cases": [
                "Express a bullish, convexity-seeking thesis financed partly or fully by the short leg (cheaper than an outright 2x long-call position)",
                "Position for a large upside move while bounding the worst case at the long strike",
                "The bullish half of the convex-harvest grid's O_CBS key (design 2026-08-31)"
            ],
            "parameters": "strike_method/strike_param as a [long, short] delta pair (short leg nearer the money, e.g. 0.35-0.50 delta; long legs further OTM, e.g. 0.15-0.30 delta), dte_min, dte_max, max-loss sizing (pct_equity / measured worst-case-at-the-long-strike), min_open_interest, max_spread_pct. ARC-FLOOR EXEMPT: the min-annualized-return-on-collateral gate other credit structures consult does not apply here (near-zero-or-debit net by design; a floor would delete the structure).",
            "example": "When bullish and convexity-seeking, open_call_backspread (short ~0.40 delta, 2x long ~0.20 delta, 60-180 DTE). Max loss (bounded, at the LONG strike) is reserved and measured directly, not approximated from premium."
        },
        ExpertActionType.OPEN_PUT_BACKSPREAD.value: {
            "name": "Open Put Backspread",
            "description": "Open a 1x2 put ratio BACKSPREAD, the bearish/crash-hedge twin of the call backspread above: SELL 1 nearer-strike put, BUY 2 further-OTM (lower-strike) puts of the same expiry. No call leg at all, so the payoff is flat above the short strike. Convexity financed by the short leg -- the short put is COVERED by the two long puts by construction (never charged naked), so maximum loss is BOUNDED and the worst case pins at the LONG strike; below it the two longs outrun the one short all the way to an underlying of zero (a crash pays convexly). Net credit-or-debit both admissible. Sized off MEASURED max loss at that pin (not premium collected), same discipline as the call backspread.",
            "use_cases": [
                "Express a bearish, convexity-seeking thesis financed partly or fully by the short leg",
                "Crash hedge: a position that pays convexly on a large downside move while bounding the cost at the long strike",
                "The bearish/crash-hedge half of the convex-harvest grid's O_PBS key (design 2026-08-31)"
            ],
            "parameters": "strike_method/strike_param as a [long, short] delta pair (short leg nearer the money; long legs further OTM/lower strike), dte_min, dte_max, max-loss sizing (pct_equity / measured worst-case-at-the-long-strike), min_open_interest, max_spread_pct. ARC-FLOOR EXEMPT: the min-annualized-return-on-collateral gate other credit structures consult does not apply here (near-zero-or-debit net by design; a floor would delete the structure).",
            "example": "When bearish and hedging tail risk, open_put_backspread (short ~0.40 delta, 2x long ~0.20 delta, 60-180 DTE). Max loss (bounded, at the LONG strike) is reserved and measured directly; a crash below it pays convexly."
        },
        ExpertActionType.OPEN_PMCC.value: {
            "name": "Open Poor Man's Covered Call",
            "description": "Buy a deep-ITM LEAPS call (365+ DTE, ~0.80 delta) and sell a nearer-dated call above its strike against it. A stock replacement that collects premium: the LEAPS stands in for 100 shares at a fraction of the cost, and the short overlay is rolled at each expiry. THE ONLY structure whose legs sit on two different expiries. Admission requires the short strike ABOVE the long strike and the short expiry BEFORE the long's; max loss is the net debit paid, less every credit collected as the overlay is rolled.",
            "use_cases": [
                "Own a long-dated bullish position for a fraction of the share cost",
                "Finance a LEAPS call's time decay with a rolling short-call overlay",
                "Run a covered-call income strategy without the capital to hold 100 shares"
            ],
            "parameters": "strike_method/strike_param (a [long, short] delta pair: the LEAPS target and the overlay target), dte_min/dte_max (the LEAPS expiry window, 365+), short_dte_min/short_dte_max (the overlay's own window, typically 30-45), sizing (% of equity per structure). The overlay is re-selected from the SAME box at each roll - the spec is recorded on the entry order.",
            "example": "When bullish and flat, open_pmcc (LEAPS ~0.80 delta at 380-470 DTE, overlay ~0.20 delta at 30-45 DTE). Roll the overlay with roll_pmcc_short as it nears expiry; close BOTH legs when the LEAPS reaches its own DTE floor."
        },
        ExpertActionType.ROLL_PMCC_SHORT.value: {
            "name": "Roll PMCC Short Overlay",
            "description": "Buy back the poor man's covered call's expiring short call and sell the next one, as ONE order on the same position - the long LEAPS is never touched. The new overlay is selected from the SAME box the entry used (its delta target and DTE window are recorded on the entry order), so the position keeps one thesis for its whole life. The structure's max loss is restamped as each roll's credit comes in. Refuses rather than guessing on anything it cannot read: a position that was not opened as a PMCC, a roll already in flight, or a new overlay that would not sit above the LEAPS strike.",
            "use_cases": [
                "Roll the overlay a few days before it expires (short_leg_days_to_expiry <= N)",
                "Roll early once most of the credit has decayed (credit_decayed_pct >= N)",
                "Keep a rolling covered-call income stream running against a LEAPS"
            ],
            "parameters": "None. Everything the roll needs - the overlay's strike method, delta target, DTE window and liquidity gates - is read back off the entry order, so the rolled overlay always matches the one the entry chose.",
            "example": "When short_leg_days_to_expiry <= 3, roll_pmcc_short (continue processing, so the structure's own exit rules still run on the same bar)"
        },
        ExpertActionType.ROLL_SHORT_PUT_OUT.value: {
            "name": "Roll Short Put OUT (defensive)",
            "description": "Buy back the held cash-secured put and sell one at a LATER expiry, as ONE multi-leg order on the same position. The new strike is re-selected by the entry's own selection box (strike method, strike parameter, DTE window and liquidity gates are recorded on the entry order) against today's price, so it is the same or a lower strike when the stock fell. Sent ONLY for a strict net credit: buy back at the ask, sell at the bid, and the credit must be at least roll_min_credit_pct % of the position's original credit - a debit or even-money roll is always refused. If the new strike is higher, the extra cash it secures must fit the account's buying power (and the option risk manager's rails). On any refusal the position simply keeps its other exits (DTE close, stops, assignment). Positions opened before rolls existed carry no selection box and are not rolled.",
            "use_cases": [
                "Roll a losing or near-expiry short put out in time instead of closing it (days_to_expiry <= N)",
                "Roll a tested put before assignment (short_leg_delta >= 0.5)",
                "Cap how often one position is rolled (option_roll_count < N)"
            ],
            "parameters": "roll_min_credit_pct (required, > 0): the minimum net credit as a percentage of the position's original entry credit, checked on the limit actually sent (rounded to the cent toward less credit; at least one cent of credit is always required). roll_max_count (required, whole number >= 1): the hard cap on rolls per position. Everything else - which contract - comes from the entry order's recorded selection box. A position is rolled at most once per day, never while an earlier roll ticket is still working, and never when it holds more than one put (a partly filled roll: close it instead).",
            "example": "Before the DTE close rule: when days_to_expiry <= 21 and option_roll_count < 2, roll_short_put_out (roll_min_credit_pct 10, roll_max_count 3, continue processing so the close still runs if the roll is refused)"
        },
        ExpertActionType.ROLL_SHORT_PUT_UP.value: {
            "name": "Roll Short Put UP (offensive)",
            "description": "When the trade is going well, buy back the now-cheap cash-secured put and sell a STRICTLY HIGHER strike in the SAME expiry, as ONE multi-leg order on the same position, to collect more premium. The new strike is re-selected by the entry's own selection box against today's (higher) price. Sent ONLY for a strict net credit of at least roll_min_credit_pct % of the original credit. A higher strike secures more cash, so the increment ((new strike - the strike already reserved) x multiplier x contracts, less the credit) must fit the account's buying power and, under the option risk manager, its rails; the whole position is never re-admitted. On any refusal the position keeps its other exits.",
            "use_cases": [
                "Collect more premium once most of the put's credit is captured (credit_decayed_pct >= 50)",
                "Only with enough time left for the new premium to decay (days_to_expiry >= 14)",
                "Cap how often one position is rolled (option_roll_count < N)"
            ],
            "parameters": "roll_min_credit_pct (required, > 0): the minimum net credit as a percentage of the position's original entry credit, checked on the limit actually sent (rounded to the cent toward less credit). roll_max_count (required, whole number >= 1): the hard cap on rolls per position. The contract comes from the entry order's recorded selection box. Refused on the expiry day (at least 1 day to expiry), at most once per day per position.",
            "example": "Before the take-profit rule: when credit_decayed_pct >= 50 and days_to_expiry >= 14 and option_roll_count < 2, roll_short_put_up (roll_min_credit_pct 10, roll_max_count 3, continue processing)"
        },
        ExpertActionType.CLOSE_OPTION.value: {
            "name": "Close Option",
            "description": "Close a held option position (long call, spread, or short covered call). Used for take-profit, stop-loss, time-stop, or thesis-flip exits.",
            "use_cases": [
                "Take profit when the option's gain reaches a target",
                "Stop loss when the option's loss exceeds a threshold",
                "Time-stop to avoid theta decay / assignment risk as expiration nears",
                "Exit on a thesis flip (e.g. rating downgraded or turns bearish)"
            ],
            "parameters": "No additional parameters needed - closes the held option position. Typically gated by profit/loss or days/DTE conditions.",
            "example": "When profit_loss_percent >= 50% or days_opened >= 21, close_option"
        }
    }


def get_rules_overview_html() -> str:
    """
    Generate comprehensive HTML documentation for the rules system.
    
    Returns:
        HTML string with formatted documentation.
    """
    event_docs = get_event_type_documentation()
    action_docs = get_action_type_documentation()
    
    html = """
    <div class="rules-documentation" style="max-height: 600px; overflow-y: auto; padding: 16px;">
        <h3>📋 Rules System Documentation</h3>
        <p>Rules allow you to automate trading decisions based on expert recommendations and position status.</p>
        
        <h4>🎯 Event Triggers (Conditions)</h4>
        <p>These are the conditions that can trigger actions:</p>
        
        <h5>Boolean Events (True/False)</h5>
        <ul>
    """
    
    # Add boolean events
    for event_value, doc in event_docs.items():
        if doc["type"] == "boolean":
            html += f"""
            <li>
                <strong>{doc['name']}</strong>: {doc['description']}
                <br/><em style="color: gray; font-size: 0.9em;">Example: {doc['example']}</em>
            </li>
            """
    
    html += """
        </ul>
        
        <h5>Numeric Events (Comparisons)</h5>
        <p>These events use numeric comparisons (>, <, >=, <=, ==) with a threshold value:</p>
        <ul>
    """
    
    # Add numeric events
    for event_value, doc in event_docs.items():
        if doc["type"] == "numeric":
            html += f"""
            <li>
                <strong>{doc['name']}</strong>: {doc['description']}
                <br/><em style="color: gray; font-size: 0.9em;">Example: {doc['example']}</em>
            </li>
            """
    
    html += """
        </ul>
        
        <h4>⚡ Actions</h4>
        <p>These are the actions that can be taken when triggers are met:</p>
        <ul>
    """
    
    # Add actions
    for action_value, doc in action_docs.items():
        html += f"""
        <li>
            <strong>{doc['name']}</strong>: {doc['description']}
            <ul style="font-size: 0.9em; color: gray;">
        """
        for use_case in doc["use_cases"]:
            html += f"<li>{use_case}</li>"
        html += f"""
            </ul>
            <em style="color: gray; font-size: 0.9em;">Example: {doc['example']}</em>
        </li>
        """
    
    html += """
        </ul>
        
        <h4>💡 How to Use Rules</h4>
        <ol>
            <li><strong>Create a Ruleset</strong>: Group related rules together (e.g., "Conservative Entry Rules", "Profit Protection Rules")</li>
            <li><strong>Add Event-Action Pairs</strong>: Each rule consists of one or more event conditions and a resulting action</li>
            <li><strong>Assign to Experts</strong>: Link rulesets to expert instances for:
                <ul>
                    <li><strong>Enter Market</strong>: Rules for entering new positions</li>
                    <li><strong>Open Positions</strong>: Rules for managing existing positions</li>
                </ul>
            </li>
            <li><strong>Test and Refine</strong>: Monitor rule performance and adjust conditions as needed</li>
        </ol>
        
        <h4>📌 Best Practices</h4>
        <ul>
            <li>Combine multiple conditions for more precise triggers (e.g., confidence > 75% AND no_position AND bullish)</li>
            <li>Use numeric thresholds appropriate for your risk tolerance</li>
            <li>Always include stop-loss protection in open_positions rulesets</li>
            <li>Test new rules with small positions before scaling up</li>
            <li>Review and update rules regularly based on market conditions</li>
        </ul>
    </div>
    """
    
    return html
