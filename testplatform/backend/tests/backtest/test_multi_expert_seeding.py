"""Multi-expert backtest (design 2026-12-10), Task 5: a seeded backtest expert row carries its priority and share."""


def test_seed_expert_instance_stores_priority_and_share():
    from app.services.backtest.backtest_db import backtest_trading_db, seed_account_definition, seed_expert_instance
    from app.services.backtest.default_rulesets import seed_enter_long_ruleset
    from ba2_common.core.db import get_instance
    from ba2_common.core.models import ExpertInstance
    with backtest_trading_db("seed-priority"):
        seed_account_definition(7, {})
        rid = seed_enter_long_ruleset(name="seed-priority")
        iid = seed_expert_instance(account_id=7, expert_class_name="X", enter_market_ruleset_id=rid,
                                   virtual_equity_pct=35.0, instance_id=4, priority=3)
        row = get_instance(ExpertInstance, iid)
        assert (row.priority, row.virtual_equity_pct, row.enabled) == (3, 35.0, True)
