"""FMPSenateTraderWeight's basket analysis takes 20-45 minutes. Its exits run at their scheduled minute.

Prod, 2026-12-21, expert 13, both passes due at 09:35 ET: the exits were parked behind the entry analysis, released
by the 15-minute safety timer (with a WARNING about a pass that was merely still running), and then waited again,
because the two passes shared one ExpertRun: the exit rules were evaluated at 10:19, AFTER the entries were ordered.

Every other expert keeps ENTRY BEFORE MANAGE (the backtest's order, owner decision goal2027 2.4):
tests/test_open_positions_waits_for_entry.py and tests/test_same_minute_pass_order_live.py.
"""
from datetime import datetime, timezone
from threading import Lock
from types import SimpleNamespace

import pytest
from apscheduler.triggers.cron import CronTrigger

import ba2_trade_platform.core.JobManager as module
from ba2_trade_platform.core import utils
from ba2_trade_platform.core.types import AnalysisUseCase, WorkerTaskStatus
from ba2_trade_platform.core.WorkerQueue import WorkerQueue

SLOT = datetime(2026, 12, 21, 14, 35, tzinfo=timezone.utc)
ENTER, OPEN = AnalysisUseCase.ENTER_MARKET, AnalysisUseCase.OPEN_POSITIONS


class _Scheduler:
    def __init__(self):
        self.timers = []

    def add_job(self, **kw):
        self.timers.append(kw["id"])


@pytest.fixture
def world(monkeypatch):
    """The real JobManager dispatch and the real WorkerQueue bookkeeping; no worker thread, order processing
    recorded instead of traded."""
    monkeypatch.setattr(WorkerQueue, "_persist_task", lambda *a, **k: True)
    monkeypatch.setattr(WorkerQueue, "_remove_persisted_task", lambda *a, **k: None)
    monkeypatch.setattr(WorkerQueue, "_update_persisted_task_status", lambda *a, **k: None, raising=False)
    queue = WorkerQueue()
    queue._running = True
    processed = []
    monkeypatch.setattr(queue, "_process_expert_recommendations",
                        lambda expert_id, use_case=ENTER, batch_id=None: processed.append((expert_id, use_case)))
    jm = module.JobManager.__new__(module.JobManager)
    jm._lock, jm._dispatch_lock, jm._dispatched_slots = Lock(), Lock(), set()
    jm._scheduler = _Scheduler()
    jm._scheduled_jobs = {}
    records = {}
    monkeypatch.setattr(module, "get_instance", lambda _model, i: records[i])
    monkeypatch.setattr(module, "get_worker_queue", lambda: queue)
    monkeypatch.setattr(jm, "_apply_session_guard", lambda due, when: due, raising=False)
    monkeypatch.setattr(utils, "get_expert_instance_from_id", lambda i: SimpleNamespace())
    monkeypatch.setattr(utils, "expert_uses_risk_manager", lambda cls: True)

    def schedule(expert_id, expert, *, priority=1, entry="EXPERT", passes=(ENTER, OPEN)):
        records[expert_id] = SimpleNamespace(id=expert_id, account_id=2, enabled=True, priority=priority, expert=expert)
        for use_case in passes:
            jm._scheduled_jobs[f"expert_{expert_id}_{use_case.value}"] = SimpleNamespace(
                trigger=CronTrigger(hour=14, minute=35, timezone=timezone.utc), next_run_time=SLOT,
                args=[expert_id, entry if use_case == ENTER else "OPEN_POSITIONS", use_case])
    return SimpleNamespace(jm=jm, queue=queue, processed=processed, schedule=schedule,
                           fire=lambda i: jm._execute_scheduled_group(i, "EXPERT", ENTER, scheduled_for=SLOT))


def queued(world, expert_id=13):
    return [t.subtype for t in world.queue._tasks.values()
            if t.expert_instance_id == expert_id and t.status == WorkerTaskStatus.PENDING]


def finish(world, use_case, expert_id=13):
    """The analyses of one pass end, as ``_execute_task`` reports it."""
    for t in [t for t in world.queue._tasks.values() if t.expert_instance_id == expert_id and t.subtype == use_case]:
        t.status = WorkerTaskStatus.COMPLETED
        world.queue._check_and_process_expert_recommendations(expert_id, use_case, t.batch_id)
        world.queue._expert_priority.finished(t.batch_id, t.id)


def test_the_exits_start_at_their_minute_and_are_decided_while_the_entry_analysis_runs(world):
    world.schedule(13, "FMPSenateTraderWeight")
    world.fire(13)
    assert sorted(queued(world), key=str) == [ENTER, OPEN], "the exit pass is queued now, not parked"
    assert world.jm._scheduler.timers == [], "no safety timer, so no misleading warning"
    finish(world, OPEN)
    assert world.processed == [(13, OPEN)], "exits are decided while the entry analysis is still running"
    finish(world, ENTER)
    assert world.processed == [(13, OPEN), (13, ENTER)]
    assert world.queue._expert_priority._runs == {}


def test_entries_wait_for_the_exits_even_when_the_entry_analysis_ends_first(world):
    world.schedule(13, "FMPSenateTraderWeight")
    world.fire(13)
    finish(world, ENTER)
    assert world.processed == [], "no entry is ordered before the exits were decided"
    finish(world, OPEN)
    assert world.processed == [(13, OPEN), (13, ENTER)]


def test_an_entry_only_day_and_an_exit_only_day_are_unchanged(world):
    world.schedule(13, "FMPSenateTraderWeight", passes=(ENTER,))
    world.schedule(25, "FMPSenateTraderWeight", passes=(OPEN,))
    world.fire(13)
    finish(world, OPEN, 25)
    finish(world, ENTER, 13)
    assert world.processed == [(25, OPEN), (13, ENTER)]
    assert world.queue._expert_priority._runs == {}


def test_every_other_expert_keeps_entry_before_manage(world):
    world.schedule(7, "DeterministicScorer", entry="SCREENER")
    world.fire(7)
    assert queued(world, 7) == [ENTER] and 7 in world.queue._deferred_open_positions
    assert len(world.jm._scheduler.timers) == 1
    finish(world, ENTER, 7)
    assert world.processed == [(7, ENTER)]


def test_a_lower_priority_expert_still_waits_for_both_passes(world):
    world.schedule(13, "FMPSenateTraderWeight", priority=5)
    world.schedule(7, "DeterministicScorer", entry="SCREENER", passes=(ENTER,))
    world.fire(13)
    finish(world, ENTER, 7)
    finish(world, OPEN)
    assert world.processed == [(13, OPEN)]
    finish(world, ENTER)
    assert world.processed == [(13, OPEN), (13, ENTER), (7, ENTER)]


def test_an_exit_pass_at_its_own_time_is_not_parked_behind_a_running_entry_analysis(world):
    world.schedule(13, "FMPSenateTraderWeight", passes=(ENTER,))
    world.fire(13)
    later = datetime(2026, 12, 21, 14, 45, tzinfo=timezone.utc)
    world.jm._execute_scheduled_analysis(13, "OPEN_POSITIONS", OPEN, scheduled_for=later)
    assert sorted(queued(world), key=str) == [ENTER, OPEN]
