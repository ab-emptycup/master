"""Tests for TaskSupervisor."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.entities import Task
from master.core.enums import TaskKind, TaskStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.tasks.supervisor import TaskSupervisor


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    db_path = tmp_path / "test.db"
    s = Store(db_path)
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


def _insert_task(store: Store, task_id: str, project: str = "proj") -> str:
    """Return an awaitable INSERT for a queued task."""
    return store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) "
        "VALUES (?, ?, 'queued', 'feature', ?)",
        (task_id, project, f"summary for {task_id}"),
    )


@pytest.mark.asyncio
async def test_submit_claims_and_runs(store: Store, bus: EventBus) -> None:
    """submit_task claims a queued task and starts a planner."""
    await _insert_task(store, "t1")

    ran = asyncio.Event()

    async def fake_run(task: Task):
        ran.set()

    mock_planner = MagicMock()
    mock_planner.run = fake_run
    factory = MagicMock(return_value=mock_planner)

    sv = TaskSupervisor(store, bus, factory)
    sv._accepting = True
    await sv.submit_task("t1")

    await asyncio.wait_for(ran.wait(), timeout=2.0)
    await asyncio.sleep(0.05)

    row = await store.fetch_one("SELECT status, planner_claim_id FROM tasks WHERE id = 't1'")
    assert row["status"] == "planning"
    assert row["planner_claim_id"] is not None
    factory.assert_called_once_with("proj")

    await sv.stop()


@pytest.mark.asyncio
async def test_concurrent_claims_only_one_wins(store: Store, bus: EventBus) -> None:
    """Two concurrent submit_task calls for the same task — only one wins."""
    await _insert_task(store, "t2")

    run_count = 0

    async def fake_run(task: Task):
        nonlocal run_count
        run_count += 1

    mock_planner = MagicMock()
    mock_planner.run = fake_run
    factory = MagicMock(return_value=mock_planner)

    sv = TaskSupervisor(store, bus, factory)
    sv._accepting = True

    await sv.submit_task("t2")
    await sv.submit_task("t2")
    await asyncio.sleep(0.1)

    assert run_count == 1
    await sv.stop()


@pytest.mark.asyncio
async def test_start_scans_queued_tasks(store: Store, bus: EventBus) -> None:
    """start() picks up all queued tasks."""
    await _insert_task(store, "t3")
    await _insert_task(store, "t4")

    ran_ids: list[str] = []

    async def fake_run(task: Task):
        ran_ids.append(task.id)

    mock_planner = MagicMock()
    mock_planner.run = fake_run
    factory = MagicMock(return_value=mock_planner)

    sv = TaskSupervisor(store, bus, factory)
    await sv.start()
    await asyncio.sleep(0.1)

    assert set(ran_ids) == {"t3", "t4"}
    await sv.stop()


@pytest.mark.asyncio
async def test_event_driven_wakeup(store: Store, bus: EventBus) -> None:
    """TASK_QUEUED event triggers submit_task for the new task."""
    ran_ids: list[str] = []

    async def fake_run(task: Task):
        ran_ids.append(task.id)

    mock_planner = MagicMock()
    mock_planner.run = fake_run
    factory = MagicMock(return_value=mock_planner)

    sv = TaskSupervisor(store, bus, factory)
    await sv.start()

    await _insert_task(store, "t5")
    await bus.emit(EventType.TASK_QUEUED, task_id="t5")
    await asyncio.sleep(0.1)

    assert "t5" in ran_ids
    await sv.stop()


@pytest.mark.asyncio
async def test_planner_failure_marks_task_failed(store: Store, bus: EventBus) -> None:
    """When a planner crashes, the task is marked FAILED."""
    await _insert_task(store, "t6")

    async def crashing_run(task: Task):
        raise RuntimeError("boom")

    mock_planner = MagicMock()
    mock_planner.run = crashing_run
    factory = MagicMock(return_value=mock_planner)

    sv = TaskSupervisor(store, bus, factory)
    sv._accepting = True
    await sv.submit_task("t6")
    await asyncio.sleep(0.3)

    row = await store.fetch_one("SELECT status FROM tasks WHERE id = 't6'")
    assert row["status"] == "failed"

    events = await store.fetch_all(
        "SELECT * FROM events WHERE type = ? AND task_id = 't6'",
        (EventType.TASK_FAILED.value,),
    )
    assert len(events) > 0

    assert sv.active_count == 0
    await sv.stop()


@pytest.mark.asyncio
async def test_stop_cancels_active_planners(store: Store, bus: EventBus) -> None:
    """stop() cancels in-progress planners."""
    await _insert_task(store, "t7")

    started = asyncio.Event()

    async def hanging_run(task: Task):
        started.set()
        await asyncio.sleep(9999)

    mock_planner = MagicMock()
    mock_planner.run = hanging_run
    factory = MagicMock(return_value=mock_planner)

    sv = TaskSupervisor(store, bus, factory)
    sv._accepting = True
    await sv.submit_task("t7")
    await asyncio.wait_for(started.wait(), timeout=2.0)

    assert sv.active_count == 1
    await sv.stop()
    assert sv.active_count == 0


@pytest.mark.asyncio
async def test_cancel_all_clears_active(store: Store, bus: EventBus) -> None:
    """cancel_all() cancels planners without stopping the supervisor."""
    await _insert_task(store, "t8")

    started = asyncio.Event()

    async def hanging_run(task: Task):
        started.set()
        await asyncio.sleep(9999)

    mock_planner = MagicMock()
    mock_planner.run = hanging_run
    factory = MagicMock(return_value=mock_planner)

    sv = TaskSupervisor(store, bus, factory)
    sv._accepting = True
    await sv.submit_task("t8")
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await sv.cancel_all()
    assert sv.active_count == 0
    assert sv._accepting is True

    await sv.stop()


@pytest.mark.asyncio
async def test_skip_non_queued_task(store: Store, bus: EventBus) -> None:
    """submit_task for a non-queued task is a no-op."""
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) "
        "VALUES ('t9', 'proj', 'running', 'feature', 'already running')",
    )

    factory = MagicMock()
    sv = TaskSupervisor(store, bus, factory)
    sv._accepting = True
    await sv.submit_task("t9")
    await asyncio.sleep(0.05)

    factory.assert_not_called()
    assert sv.active_count == 0
    await sv.stop()


@pytest.mark.asyncio
async def test_not_accepting_skips(store: Store, bus: EventBus) -> None:
    """submit_task is a no-op when supervisor is not accepting."""
    await _insert_task(store, "t10")

    factory = MagicMock()
    sv = TaskSupervisor(store, bus, factory)

    await sv.submit_task("t10")
    factory.assert_not_called()
    assert sv.active_count == 0
