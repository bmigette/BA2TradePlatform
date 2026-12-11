"""Multi-expert member resolver, stored backtest row (plan Task 7; design docs/plans/2026-12-10-multi-expert-backtest-design.md).

Most tests monkeypatch ``multi_expert.rebuild_config_for_backtest`` to a canned config so they pin only the
resolver's own rules. One test runs the REAL rebuild on a standalone row in the conftest's throwaway DB."""
from datetime import datetime

import pytest

from tests.backtest.test_multi_expert_spec import RUN, _spec


def _cfg(**over):
    cfg = {"experts": [{"class": "FMPRating", "settings": {"x": 1}}], "enabled_instruments": ["AAPL", "MSFT"],
           "execution_interval": "5min", "ohlcv_history_source": "alpaca", "estimates_source": "fmp",
           "account_settings": {**RUN["account_settings"], "starting_cash": 50000.0, "equity_cap": 40000.0},
           "seed": 42, "warmup_days": 90, "start_date": "2025-01-02", "end_date": "2025-06-30"}
    cfg.update(over)
    return cfg


class _Row:
    def __init__(self, **kw):
        self.__dict__.update(dict(id=11, optimization_id=7, engine_type="daily_expert",
                                  start_date="2025-01-02", end_date="2025-06-30"), **kw)


def _resolve(monkeypatch, cfg, row=None, spec_over=None):
    from app.services.backtest import multi_expert as M
    calls = {}

    def fake_rebuild(bt, db, window=None):
        calls["window"] = window
        if isinstance(cfg, Exception):
            raise cfg
        return cfg
    monkeypatch.setattr(M, "rebuild_config_for_backtest", fake_rebuild)
    spec = M.parse_spec(_spec(**(spec_over or {})))
    member = M.resolve_backtest_member(spec, spec.members[0], row or _Row(), db=None)
    return member, calls


def test_an_optimization_row_is_rebuilt_on_the_spec_window_with_its_cap_dropped(monkeypatch):
    member, calls = _resolve(monkeypatch, _cfg())
    assert calls["window"] == ("2025-01-02", "2025-06-30")
    assert member.class_name == "FMPRating" and member.symbols == ("AAPL", "MSFT")
    assert "equity_cap" not in member.config["account_settings"]
    assert any("equity_cap" in n for n in member.notes)
    assert member.uses_options is False and member.live is None


def test_an_uncapped_row_carries_no_cap_note(monkeypatch):
    cfg = _cfg()
    cfg["account_settings"]["equity_cap"] = None
    member, _ = _resolve(monkeypatch, cfg)
    assert "equity_cap" not in member.config["account_settings"]
    assert not any("equity_cap" in n for n in member.notes)


def test_an_optimization_rows_ga_trial_flag_is_accepted(monkeypatch):
    # VERIFIED deviation from the plan: _build_daily_trial_config stamps ``_ga_trial: True`` on EVERY optimizer
    # config, the stored-row re-run included, so it cannot mark "not a replayable row" there (Task 9 drops it).
    member, _ = _resolve(monkeypatch, _cfg(_ga_trial=True))
    assert member.class_name == "FMPRating"


def test_a_standalone_row_on_its_own_window_is_rebuilt_without_a_window(monkeypatch):
    member, calls = _resolve(monkeypatch, _cfg(),
                             _Row(optimization_id=None, start_date=datetime(2025, 1, 2), end_date=datetime(2025, 6, 30)))
    assert calls["window"] is None
    assert member.symbols == ("AAPL", "MSFT")


def test_a_standalone_row_on_another_window_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="window"):
        _resolve(monkeypatch, _cfg(), _Row(optimization_id=None, start_date="2024-01-02"))


def test_a_multi_expert_row_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="one expert"):
        _resolve(monkeypatch, _cfg(experts=[{"class": "FMPRating"}, {"class": "FactorRanker"}]))


def test_an_unknown_class_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="NoSuchExpert"):
        _resolve(monkeypatch, _cfg(experts=[{"class": "NoSuchExpert"}]))


def test_a_standalone_ga_trial_config_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="_ga_trial"):
        _resolve(monkeypatch, _cfg(_ga_trial=True), _Row(optimization_id=None))


@pytest.mark.parametrize("err", [ValueError("its optimization #7 or its saved optimization_config is missing"),
                                 KeyError("account_settings")])
def test_a_row_that_cannot_be_rebuilt_refuses_naming_the_member(monkeypatch, err):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match=r"member-1 \(backtest 11\).*cannot be rebuilt"):
        _resolve(monkeypatch, err)


def test_a_row_with_an_empty_universe_refuses(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    with pytest.raises(MultiExpertRefused, match="member-1.*universe"):
        _resolve(monkeypatch, _cfg(enabled_instruments=[]))


def test_an_option_row_needs_the_run_blocks_option_data(monkeypatch):
    from app.services.backtest.multi_expert import MultiExpertRefused
    opt_cfg = _cfg(exit_rules=[{"actions": [{"action_type": "sell_covered_call"}]}], options_cache_db="C:/o.sqlite")
    with pytest.raises(MultiExpertRefused, match="member-1.*options_cache_db"):
        _resolve(monkeypatch, opt_cfg)
    run = {**RUN, "options_cache_db": "C:/o.sqlite"}
    member, _ = _resolve(monkeypatch, opt_cfg, spec_over={"run": run})
    assert member.uses_options is True


def test_the_resolver_never_mutates_the_rebuilt_account_settings(monkeypatch):
    cfg = _cfg()
    shared = cfg["account_settings"]          # the optimizer config hands its stored block's dict through
    _resolve(monkeypatch, cfg)
    assert shared["equity_cap"] == 40000.0


def test_a_real_standalone_row_resolves_through_the_real_rebuild(db):
    """The REAL rerun reconstruction (no monkeypatch) on a standalone row in the conftest's throwaway DB."""
    from app.models.backtest import Backtest
    from app.services.backtest.multi_expert import parse_spec, resolve_backtest_member
    bt = Backtest(name="multi-expert-resolver", model_id=None, engine_type="daily_expert",
                  expert_name="FMPRating", start_date=datetime(2025, 1, 2), end_date=datetime(2025, 6, 30),
                  initial_capital=50_000.0, commission=0.0, slippage=0.0, status="completed",
                  strategy_params={"universe": {"mode": "static", "symbols": ["MSFT", "AAPL"]},
                                   "executionInterval": "5min", "seed": 42, "estimates_source": "fmp"})
    db.add(bt)
    db.flush()
    spec = parse_spec(_spec())
    member = resolve_backtest_member(spec, spec.members[0], bt, db=db)
    assert member.class_name == "FMPRating"
    assert member.symbols == ("MSFT", "AAPL")
    assert "equity_cap" not in member.config["account_settings"]
    assert member.config["account_settings"]["starting_cash"] == 50_000.0
    assert member.notes == [] and member.uses_options is False
