"""E2E scenarios 20-22: Crash recovery."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import TaskStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.recovery.startup import StartupRecovery


@pytest.fixture
async def wired(tmp_path):
    store = Store(tmp_path / "test.db")
    await store.open()
    await initialize(store)
    bus = EventBus(store)
    yield store, bus, tmp_path
    await store.close()


def _mock_pool():
    pool = MagicMock()
    pool.acquire = AsyncMock()
    pool.release = AsyncMock()
    return pool


def _mock_worktrees(exists_result=False):
    wt = MagicMock()
    wt.exists = AsyncMock(return_value=exists_result)
    wt.cleanup = AsyncMock()
    return wt


@pytest.mark.asyncio
async def test_crash_during_planning(wired):
    """Scenario 20: task stuck in 'planning' status, no worktree → resume by re-queuing."""
    store, bus, tmp_path = wired

    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t1", "myapp", TaskStatus.PLANNING.value, "feature", "add auth"),
    )

    recovery = StartupRecovery(store, bus, _mock_pool(), _mock_worktrees(exists_result=False))
    actions = await recovery.scan()

    assert len(actions) == 1
    assert actions[0].task_id == "t1"
    assert actions[0].action == "resume"

    await recovery.apply(actions)
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.QUEUED.value


@pytest.mark.asyncio
async def test_crash_during_execution(wired):
    """Scenario 21: task stuck in 'running' with worktree → resume."""
    store, bus, tmp_path = wired

    wt_path = tmp_path / "myapp" / ".worktrees" / "t2"
    wt_path.mkdir(parents=True)

    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) VALUES (?, ?, ?, ?, ?, ?)",
        ("t2", "myapp", TaskStatus.RUNNING.value, "feature", "add api", str(wt_path)),
    )

    recovery = StartupRecovery(store, bus, _mock_pool(), _mock_worktrees(exists_result=True))
    actions = await recovery.scan()

    assert len(actions) == 1
    assert actions[0].task_id == "t2"
    assert actions[0].action == "resume"

    await recovery.apply(actions)
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t2",))
    assert row["status"] == TaskStatus.QUEUED.value


@pytest.mark.asyncio
async def test_uncommitted_worktree_discard(wired):
    """Scenario 22: task stuck, worktree missing → discard (mark failed)."""
    store, bus, tmp_path = wired

    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) VALUES (?, ?, ?, ?, ?, ?)",
        ("t3", "myapp", TaskStatus.RUNNING.value, "bug", "fix crash", "/nonexistent/path"),
    )

    recovery = StartupRecovery(store, bus, _mock_pool(), _mock_worktrees(exists_result=False))
    actions = await recovery.scan()

    assert len(actions) == 1
    assert actions[0].task_id == "t3"
    assert actions[0].action == "discard"

    await recovery.apply(actions)
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t3",))
    assert row["status"] == TaskStatus.FAILED.value


@pytest.mark.asyncio
async def test_clean_startup(wired):
    """No incomplete tasks → empty recovery list."""
    store, bus, tmp_path = wired

    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t4", "myapp", TaskStatus.DONE.value, "feature", "completed task"),
    )

    recovery = StartupRecovery(store, bus, _mock_pool(), _mock_worktrees())
    actions = await recovery.scan()
    assert len(actions) == 0


@pytest.mark.asyncio
async def test_multiple_incomplete_tasks(wired):
    """Multiple tasks in various non-terminal states."""
    store, bus, tmp_path = wired

    for status in [TaskStatus.PLANNING, TaskStatus.RUNNING, TaskStatus.REVIEWING]:
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            (f"t-{status.value}", "myapp", status.value, "feature", f"task {status.value}"),
        )

    recovery = StartupRecovery(store, bus, _mock_pool(), _mock_worktrees())
    actions = await recovery.scan()
    assert len(actions) == 3
