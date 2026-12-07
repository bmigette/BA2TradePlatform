"""A redeploy that does not carry ``downtrend_overlay_enabled`` writes its default (off).

A deploy writes settings key by key and deletes nothing (``deploy_parity.explicit_default_settings``),
and a payload omits the down-trend toggle when its genome never searched it (every policy but
atr-regime-searched). An instance once deployed from an overlay-ON genome would otherwise keep the
overlay, and its old ``downtrend_*_scale`` values, under a strategy no backtest ran with it: live
position size, stop and take-profit scaled while SPY is below its 200-day average
(``regime_overlay.regime_scale``).
"""
import pytest

import ba2_experts
from ba2_common.core.deploy_parity import explicit_default_settings
from ba2_common.core.interfaces.MarketExpertInterface import MarketExpertInterface


@pytest.mark.parametrize("cls", ba2_experts.experts, ids=lambda c: c.__name__)
def test_a_payload_without_the_toggle_deploys_the_overlay_off(cls):
    assert explicit_default_settings(cls, {})["downtrend_overlay_enabled"] is False


@pytest.mark.parametrize("cls", ba2_experts.experts, ids=lambda c: c.__name__)
def test_a_payload_that_carries_the_toggle_keeps_its_own_value(cls):
    for value in (True, False, 1, 0):
        assert "downtrend_overlay_enabled" not in explicit_default_settings(
            cls, {"downtrend_overlay_enabled": value})


@pytest.mark.parametrize("cls", ba2_experts.experts, ids=lambda c: c.__name__)
def test_an_expert_with_its_own_tuple_repeats_the_interface_keys(cls):
    """A subclass that declares its own tuple (DeterministicScorer) must not drop a base key."""
    assert set(MarketExpertInterface.DEPLOY_EXPLICIT_DEFAULT_SETTINGS) <= set(
        cls.DEPLOY_EXPLICIT_DEFAULT_SETTINGS)
