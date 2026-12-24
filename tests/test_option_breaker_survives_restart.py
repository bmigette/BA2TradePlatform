"""The option circuit breaker (latch + peak) outlives the process, LIVE only.

A restart used to forget both: a tripped sleeve re-opened, and its peak restarted at the reduced equity so
the same drawdown could never trip again. ``rm.reset_breaker_states()`` is the restart: the process map goes,
the database stays.
"""
import json
from types import SimpleNamespace

import pytest
from sqlmodel import select

from ba2_common.core import OptionRiskManagement as rm
from ba2_common.core.db import get_db
from ba2_common.core.models import AppSetting
from ba2_common.core.option_book import BreakerState
from ba2_trade_platform.core import option_breaker_store as store_module

pytestmark = pytest.mark.usefixtures("reset_test_db")
EXPERT_ID = 7


class _Expert:
    def get_setting_with_interface_default(self, name, log_warning=True):
        return 20.0


class _Account:
    def __init__(self, equity):
        self.equity = equity

    def true_equity(self):
        return self.equity


def _pass(equity):
    return rm.update_sleeve_breaker(expert=_Expert(), account=_Account(equity), expert_instance_id=EXPERT_ID)


def _rows():
    with get_db() as session:
        return list(session.exec(select(AppSetting).where(AppSetting.key == store_module.state_key(EXPERT_ID))))


def restart():
    rm.reset_breaker_states()


@pytest.fixture(autouse=True)
def _store():
    previous = rm.set_breaker_store(store_module.DbBreakerStore())
    rm.reset_breaker_states()
    yield
    rm.set_breaker_store(previous)
    rm.reset_breaker_states()


@pytest.fixture
def errors(monkeypatch):
    seen = []
    monkeypatch.setattr(rm.logger, "error", lambda msg, *a, **k: seen.append(str(msg)))
    return seen


def test_a_trip_survives_a_restart_with_its_peak():
    _pass(100_000.0)
    assert _pass(79_000.0).tripped
    restart()
    state = rm.get_breaker_state(EXPERT_ID)
    assert (state.halted, state.peak_equity, state.tripped) == (True, 100_000.0, False)
    # still standing down on the next pass, against the ORIGINAL peak; the flatten edge is not signalled again
    again = _pass(80_000.0)
    assert (again.halted, again.peak_equity, again.tripped) == (True, 100_000.0, False)


def test_the_peak_of_an_untripped_sleeve_survives_too():
    _pass(100_000.0)
    restart()
    assert _pass(79_000.0).tripped, "measured from the peak before the restart, not from 79,000"


def test_a_recovery_clears_the_stand_down_and_the_clearing_survives():
    _pass(100_000.0), _pass(79_000.0)
    assert not _pass(95_000.0).halted
    restart()
    assert rm.get_breaker_state(EXPERT_ID).halted is False


def test_the_operator_rearm_survives():
    _pass(100_000.0), _pass(79_000.0)
    rm.rearm_breaker(EXPERT_ID)
    restart()
    state = rm.get_breaker_state(EXPERT_ID)
    assert (state.halted, state.peak_equity) == (False, 100_000.0)


def test_written_only_when_the_peak_or_the_latch_changes(monkeypatch):
    saves = []
    real = store_module.DbBreakerStore.save
    monkeypatch.setattr(store_module.DbBreakerStore, "save",
                        lambda self, eid, state: (saves.append((state.peak_equity, state.halted)),
                                                  real(self, eid, state))[1])
    for equity in (100_000.0, 99_000.0, 98_000.0, 101_000.0, 101_000.0, 70_000.0, 71_000.0, None):
        _pass(equity)
    assert saves == [(100_000.0, False), (101_000.0, False), (101_000.0, True)]
    assert len(_rows()) == 1


@pytest.mark.parametrize("bad", [{}, {"halted": "yes", "peak_equity": 1.0}, {"halted": False, "peak_equity": "x"},
                                 {"halted": False}, {"halted": False, "peak_equity": True}])
def test_an_unreadable_stored_state_blocks_entries_loudly_and_is_not_overwritten(errors, bad):
    _pass(100_000.0), _pass(79_000.0)
    with get_db() as session:
        row = session.exec(select(AppSetting).where(AppSetting.key == store_module.state_key(EXPERT_ID))).one()
        row.value_json = bad
        session.add(row)
        session.commit()
    restart()
    state = rm.get_breaker_state(EXPERT_ID)
    assert state.halted and state.blind and "could not be read" in state.detail
    assert any("could not be read" in m for m in errors)
    # a pass at any equity neither clears nor replaces what is stored
    assert _pass(200_000.0).halted
    assert _rows()[0].value_json == bad
    # the operator override still works, and is stored
    assert rm.rearm_breaker(EXPERT_ID).halted is False
    restart()
    assert rm.get_breaker_state(EXPERT_ID).halted is False


def test_a_database_that_cannot_be_read_blocks_entries_until_it_can(monkeypatch, errors):
    _pass(100_000.0)
    restart()

    def boom(self, expert_id):
        raise RuntimeError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(store_module.DbBreakerStore, "load", boom)
        assert rm.get_breaker_state(EXPERT_ID).halted
    assert rm.get_breaker_state(EXPERT_ID) == BreakerState(peak_equity=100_000.0,
                                                           detail=rm.get_breaker_state(EXPERT_ID).detail)
    assert rm.get_breaker_state(EXPERT_ID).halted is False


def test_the_entry_gate_refuses_after_a_restart(monkeypatch):
    """Through ``admit_option_entry``'s own reader, not a hand-built state."""
    from ba2_common.core.option_book import RAIL_BREAKER_HALTED, BookTotals, check_rails
    _pass(100_000.0), _pass(79_000.0)
    restart()
    candidate = SimpleNamespace(strategy="long_call", underlying="AAPL")
    verdict = check_rails(candidate, None, 79_000.0, {}, rm.get_breaker_state(EXPERT_ID), 0.0)
    assert (verdict.allowed, verdict.reason) == (False, RAIL_BREAKER_HALTED)


def test_a_failed_save_is_loud_keeps_the_latch_and_is_retried(monkeypatch, errors):
    _pass(100_000.0)
    with monkeypatch.context() as m:
        m.setattr(store_module.DbBreakerStore, "save",
                  lambda self, eid, state: (_ for _ in ()).throw(RuntimeError("disk full")))
        assert _pass(79_000.0).halted
    assert any("could not be SAVED" in msg for msg in errors)
    assert rm.get_breaker_state(EXPERT_ID).halted
    _pass(79_000.0)                                   # nothing new to say, but the trip is still unsaved
    assert json.loads(json.dumps(_rows()[0].value_json))["halted"] is True


def test_a_backtest_never_touches_the_store(monkeypatch):
    from ba2_common.core import trade_store

    def boom(*a, **k):
        raise AssertionError("the backtest touched the breaker store")
    monkeypatch.setattr(trade_store, "inmem_trades_active", lambda: True)
    for name in ("load", "save", "delete"):
        monkeypatch.setattr(store_module.DbBreakerStore, name, boom)
    assert rm.get_breaker_state(EXPERT_ID) == BreakerState()
    _pass(100_000.0)
    assert _pass(79_000.0).tripped
    rm.rearm_breaker(EXPERT_ID)
    rm.reset_thread_state()


def test_no_store_is_the_default_of_the_package():
    """The test platform never wires one: a file-backed re-run must not write either."""
    rm.set_breaker_store(None)
    _pass(100_000.0), _pass(79_000.0)
    assert _rows() == []


def test_the_live_app_wires_the_store():
    import inspect
    from ba2_trade_platform.core import seam_wiring
    assert "set_breaker_store(DbBreakerStore())" in inspect.getsource(seam_wiring.wire_all_seams)


def test_the_operator_tool_shows_rearms_and_forgets(capsys):
    from tools.option_breaker import run
    _pass(100_000.0), _pass(79_000.0)
    assert run(EXPERT_ID, "show") == 0
    assert "STANDING DOWN" in capsys.readouterr().out
    run(EXPERT_ID, "rearm")
    restart()
    assert rm.get_breaker_state(EXPERT_ID) .halted is False
    assert rm.get_breaker_state(EXPERT_ID).peak_equity == 100_000.0
    run(EXPERT_ID, "forget")
    assert _rows() == []
