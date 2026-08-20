from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.types import EventType, EventRecord
from master.events import bus as bus_module
from master.events.bus import EventBus


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.mark.asyncio
async def test_emit_persists_event(bus: EventBus) -> None:
    record = await bus.emit(EventType.TASK_CREATED, task_id="t1", project="myapp",
                            data={"summary": "add login"})
    assert record.type == EventType.TASK_CREATED
    assert record.task_id == "t1"
    assert record.project == "myapp"
    assert record.data["summary"] == "add login"
    assert record.id > 0


@pytest.mark.asyncio
async def test_query_by_type(bus: EventBus) -> None:
    await bus.emit(EventType.TASK_CREATED, task_id="t1", project="myapp")
    await bus.emit(EventType.WORKER_STARTED, task_id="t1", worker_id="w1")
    results = await bus.query(types=[EventType.TASK_CREATED])
    assert len(results) == 1
    assert results[0].type == EventType.TASK_CREATED


@pytest.mark.asyncio
async def test_query_by_task_id(bus: EventBus) -> None:
    await bus.emit(EventType.TASK_CREATED, task_id="t1", project="myapp")
    await bus.emit(EventType.TASK_CREATED, task_id="t2", project="myapp")
    results = await bus.query(task_id="t1")
    assert len(results) == 1


@pytest.mark.asyncio
async def test_query_with_limit(bus: EventBus) -> None:
    for i in range(5):
        await bus.emit(EventType.WORKER_PROGRESS, task_id="t1", worker_id=f"w{i}")
    results = await bus.query(limit=3)
    assert len(results) == 3


@pytest.mark.asyncio
async def test_subscribe_receives_events(bus: EventBus) -> None:
    received: list[EventRecord] = []
    callback = AsyncMock(side_effect=lambda e: received.append(e))
    bus.subscribe(callback)
    await bus.emit(EventType.TASK_CREATED, task_id="t1")
    assert len(received) == 1
    assert received[0].type == EventType.TASK_CREATED


@pytest.mark.asyncio
async def test_unsubscribe_stops_events(bus: EventBus) -> None:
    received: list[EventRecord] = []
    callback = AsyncMock(side_effect=lambda e: received.append(e))
    unsub = bus.subscribe(callback)
    await bus.emit(EventType.TASK_CREATED, task_id="t1")
    unsub()
    await bus.emit(EventType.TASK_CREATED, task_id="t2")
    assert len(received) == 1


@pytest.mark.asyncio
async def test_event_type_enum_has_all_spec_types() -> None:
    expected = {
        "input_received", "input_batched", "input_routed",
        "master_answer", "master_clarify", "route_failed",
        "task_created", "task_queued", "task_started", "task_completed",
        "task_failed", "task_cancelled", "task_feedback",
        "research_started", "research_complete", "questions_queued",
        "questions_answered", "plan_created", "plan_revised",
        "worker_started", "worker_progress", "worker_escalation",
        "worker_complete", "worker_failed", "planner_self_executed",
        "review_started", "review_passed", "review_failed", "rework_requested",
        "rebase_started", "rebase_conflict", "rebase_resolved",
        "merge_complete", "cleanup_complete",
        "session_created", "session_released", "session_failed", "session_timeout",
        "session_reaped",
        "experience_recorded", "learning_extracted", "learning_confirmed",
        "learning_rejected",
        "hygiene_session_reaped", "hygiene_task_diagnosed",
        "hygiene_worker_diagnosed", "hygiene_inbox_expired",
        "hygiene_branch_cleaned", "hygiene_worktree_cleaned",
        "hygiene_events_pruned", "hygiene_completed_pruned",
        "hygiene_uncommitted_rescued", "hygiene_auto_action",
        "eagle_capture_accepted", "task_feedback_received", "task_feedback_applied",
    }
    actual = {e.value for e in EventType}
    assert actual == expected


@pytest.mark.asyncio
async def test_record_does_not_call_subscribers(bus: EventBus) -> None:
    callback = AsyncMock()
    bus.subscribe(callback)
    record = await bus.record(EventType.TASK_CREATED, task_id="t1")
    assert record.type == EventType.TASK_CREATED
    callback.assert_not_called()


@pytest.mark.asyncio
async def test_publish_calls_subscribers(bus: EventBus) -> None:
    callback = AsyncMock()
    bus.subscribe(callback)
    record = await bus.record(EventType.TASK_CREATED, task_id="t1")
    callback.assert_not_called()
    await bus.publish(record)
    callback.assert_awaited_once_with(record)


@pytest.mark.asyncio
async def test_emit_calls_subscribers(bus: EventBus) -> None:
    callback = AsyncMock()
    bus.subscribe(callback)
    record = await bus.emit(EventType.TASK_CREATED, task_id="t1")
    callback.assert_awaited_once_with(record)


@pytest.mark.asyncio
async def test_subscriber_timeout_does_not_block(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bus_module, "_SUBSCRIBER_TIMEOUT", 0.05)
    fast_called = AsyncMock()

    async def slow(_record: EventRecord) -> None:
        await asyncio.sleep(1.0)

    bus.subscribe(slow)
    bus.subscribe(fast_called)

    record = await bus.record(EventType.TASK_CREATED, task_id="t1")
    await asyncio.wait_for(bus.publish(record), timeout=1.0)
    fast_called.assert_awaited_once_with(record)


@pytest.mark.asyncio
async def test_subscriber_failure_does_not_block_others(bus: EventBus) -> None:
    async def failing(_record: EventRecord) -> None:
        raise ValueError("boom")

    ok_callback = AsyncMock()
    bus.subscribe(failing)
    bus.subscribe(ok_callback)

    record = await bus.emit(EventType.TASK_CREATED, task_id="t1")
    ok_callback.assert_awaited_once_with(record)


@pytest.mark.asyncio
async def test_record_enriches_task_title(bus: EventBus, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t1", "myapp", "queued", "feature", "add login"),
    )
    record = await bus.record(EventType.WORKER_STARTED, task_id="t1")
    assert record.data["task_title"] == "add login"


