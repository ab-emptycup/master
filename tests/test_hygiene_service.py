from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.hygiene.policy import HygieneConfig, PolicyConfig
from master.hygiene.service import HygieneService


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "hygiene.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def config() -> HygieneConfig:
    return HygieneConfig(
        session_idle_timeout=1,
        task_stuck_timeout=1,
        worker_stuck_timeout=1,
        inbox_expiry=1,
        event_retention=1,
        completed_retention=1,
    )


@pytest.fixture
def service(store: Store, bus: EventBus, config: HygieneConfig) -> HygieneService:
    return HygieneService(
        store=store,
        bus=bus,
        pool=MagicMock(),
        worktrees=MagicMock(),
        inbox=MagicMock(),
        config=config,
    )


@pytest.mark.asyncio
async def test_reap_sessions_removes_dead_pids(service: HygieneService, store: Store) -> None:
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", 99999, 8080, "idle"),
    )
    with patch("master.hygiene.service._pid_alive", return_value=False):
        count = await service.reap_sessions()
    assert count == 1
    row = await store.fetch_one("SELECT * FROM sessions WHERE id = 's1'")
    assert row is None


@pytest.mark.asyncio
async def test_reap_sessions_keeps_alive_pids(service: HygieneService, store: Store) -> None:
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", os.getpid(), 8080, "active"),
    )
    with patch("master.hygiene.service._pid_alive", return_value=True):
        count = await service.reap_sessions()
    assert count == 0
    row = await store.fetch_one("SELECT * FROM sessions WHERE id = 's1'")
    assert row is not None


@pytest.mark.asyncio
async def test_reap_sessions_kills_idle_past_timeout(
    service: HygieneService, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status, updated_at) "
        "VALUES (?, ?, ?, ?, ?, datetime('now', '-1 hour'))",
        ("s1", "worker", 99999, 8080, "idle"),
    )
    with patch("master.hygiene.service._pid_alive", return_value=True), \
         patch("os.kill") as mock_kill:
        count = await service.reap_sessions()
    assert count == 1
    mock_kill.assert_called_once_with(99999, 15)
    row = await store.fetch_one("SELECT * FROM sessions WHERE id = 's1'")
    assert row is None


@pytest.mark.asyncio
async def test_reap_sessions_emits_event(
    service: HygieneService, store: Store, bus: EventBus,
) -> None:
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", 99999, 8080, "idle"),
    )
    with patch("master.hygiene.service._pid_alive", return_value=False):
        await service.reap_sessions()
    events = await bus.query(types=[EventType.HYGIENE_SESSION_REAPED])
    assert len(events) >= 1
    assert events[0].data["session_id"] == "s1"


@pytest.mark.asyncio
async def test_diagnose_tasks_finds_stuck(service: HygieneService, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("t1", "myapp", "running", "stuck task"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        results = await service.diagnose_tasks()
    assert len(results) >= 1
    assert results[0].task_id == "t1"


@pytest.mark.asyncio
async def test_diagnose_tasks_skips_recent(service: HygieneService, store: Store, bus: EventBus) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("t1", "myapp", "running", "active task"),
    )
    # Insert a recent event so diagnosis returns still_working
    await bus.emit(EventType.WORKER_PROGRESS, task_id="t1", data={"msg": "working"})
    results = await service.diagnose_tasks()
    assert len(results) == 0


@pytest.mark.asyncio
async def test_diagnose_tasks_emits_event(
    service: HygieneService, store: Store, bus: EventBus,
) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("t1", "myapp", "running", "stuck"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        await service.diagnose_tasks()
    events = await bus.query(types=[EventType.HYGIENE_TASK_DIAGNOSED])
    assert len(events) >= 1
    assert events[0].data["root_cause"] in ("planner_crashed", "deadlock", "awaiting_user")


@pytest.mark.asyncio
async def test_diagnose_workers_finds_stuck(service: HygieneService, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t1", "myapp", "running", "parent task"),
    )
    await store.execute(
        "INSERT INTO workers (id, task_id, status, updated_at) "
        "VALUES (?, ?, ?, datetime('now', '-2 hours'))",
        ("w1", "t1", "running"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        results = await service.diagnose_workers()
    assert len(results) >= 1


@pytest.mark.asyncio
async def test_expire_inbox(service: HygieneService, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t1", "myapp", "running", "task"),
    )
    await store.execute(
        "INSERT INTO inbox (id, task_id, questions, status, created_at) "
        "VALUES (?, ?, ?, ?, datetime('now', '-2 days'))",
        ("c1", "t1", "[]", "pending"),
    )
    count = await service.expire_inbox()
    assert count == 1
    row = await store.fetch_one("SELECT status FROM inbox WHERE id = 'c1'")
    assert row["status"] == "expired"


@pytest.mark.asyncio
async def test_prune_events(service: HygieneService, store: Store) -> None:
    await store.execute(
        "INSERT INTO events (type, timestamp) VALUES (?, datetime('now', '-30 days'))",
        ("input_received",),
    )
    count = await service.prune_events()
    assert count >= 1


@pytest.mark.asyncio
async def test_prune_completed(service: HygieneService, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now', '-30 days'))",
        ("t1", "myapp", "done", "old task"),
    )
    await store.execute(
        "INSERT INTO workers (id, task_id, status) VALUES (?, ?, ?)",
        ("w1", "t1", "done"),
    )
    count = await service.prune_completed()
    assert count == 1
    t = await store.fetch_one("SELECT * FROM tasks WHERE id = 't1'")
    assert t is None
    w = await store.fetch_one("SELECT * FROM workers WHERE id = 'w1'")
    assert w is None


@pytest.mark.asyncio
async def test_run_scan_returns_summary(service: HygieneService) -> None:
    summary = await service.run_scan()
    assert "sessions_reaped" in summary
    assert "tasks_diagnosed" in summary
    assert "workers_diagnosed" in summary
    assert "inbox_expired" in summary
    assert "events_pruned" in summary
    assert "completed_pruned" in summary


@pytest.mark.asyncio
async def test_start_stop_loop(service: HygieneService) -> None:
    await service.start()
    assert service._running is True
    assert service._task is not None
    await service.stop()
    assert service._running is False
    assert service._task is None


@pytest.mark.asyncio
async def test_diagnose_tasks_skips_terminal(service: HygieneService, store: Store) -> None:
    for status in ("done", "failed", "cancelled"):
        await store.execute(
            "INSERT INTO tasks (id, project, status, summary, updated_at) "
            "VALUES (?, ?, ?, ?, datetime('now', '-2 hours'))",
            (f"t_{status}", "myapp", status, f"{status} task"),
        )
    results = await service.diagnose_tasks()
    assert len(results) == 0


@pytest.mark.asyncio
async def test_reap_sessions_fails_orphaned_workers(service, store):
    """When a dead session is reaped, workers using it should be marked failed."""
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", 99999, 8080, "active"),
    )
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t1", "myapp", "running", "test task"),
    )
    await store.execute(
        "INSERT INTO workers (id, task_id, status, session_id) VALUES (?, ?, ?, ?)",
        ("w1", "t1", "running", "s1"),
    )
    with patch("master.hygiene.service._pid_alive", return_value=False):
        await service.reap_sessions()
    row = await store.fetch_one("SELECT status FROM workers WHERE id = 'w1'")
    assert row["status"] == "failed"


@pytest.mark.asyncio
async def test_diagnose_tasks_auto_fails_deadlocked(service, store):
    """Hygiene should auto-fail tasks diagnosed as deadlocked."""
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("t1", "myapp", "running", "deadlocked task"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        await service.diagnose_tasks()
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = 't1'")
    assert row["status"] == "failed"


@pytest.mark.asyncio
async def test_diagnose_tasks_auto_retries_crashed_planner(service, store):
    """Hygiene should re-queue tasks whose planner crashed."""
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "planner", 99999, 8080, "active"),
    )
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, planner_session, updated_at) "
        "VALUES (?, ?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("t1", "myapp", "planning", "crashed task", "s1"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        await service.diagnose_tasks()
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = 't1'")
    assert row["status"] == "queued"
