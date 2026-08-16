from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.core.enums import TaskStatus
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.recovery.startup import StartupRecovery, RecoveryAction
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.shutdown = AsyncMock()
    return pool


@pytest.fixture
def mock_worktrees() -> WorktreeManager:
    wt = MagicMock(spec=WorktreeManager)
    wt.exists = AsyncMock(return_value=True)
    wt.cleanup = AsyncMock()
    return wt


@pytest.fixture
def recovery(store, bus, mock_pool, mock_worktrees) -> StartupRecovery:
    return StartupRecovery(store, bus, mock_pool, mock_worktrees)


async def _insert_task(store, task_id, status, worktree_path=None):
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) VALUES (?, ?, ?, ?, ?, ?)",
        (task_id, "myapp", status, "feature", f"task {task_id}", worktree_path),
    )


@pytest.mark.asyncio
async def test_scan_clean_startup(recovery: StartupRecovery) -> None:
    actions = await recovery.scan()
    assert actions == []


@pytest.mark.asyncio
async def test_scan_finds_incomplete_tasks(recovery: StartupRecovery, store: Store) -> None:
    await _insert_task(store, "t1", "running", "/tmp/wt")
    actions = await recovery.scan()
    assert len(actions) == 1
    assert actions[0].task_id == "t1"


@pytest.mark.asyncio
async def test_scan_ignores_terminal_tasks(recovery: StartupRecovery, store: Store) -> None:
    await _insert_task(store, "t1", "done")
    await _insert_task(store, "t2", "cancelled")
    await _insert_task(store, "t3", "failed")
    actions = await recovery.scan()
    assert len(actions) == 0


@pytest.mark.asyncio
async def test_scan_resume_when_worktree_exists(
    recovery: StartupRecovery, store: Store, mock_worktrees: WorktreeManager,
) -> None:
    await _insert_task(store, "t1", "running", "/tmp/wt")
    mock_worktrees.exists = AsyncMock(return_value=True)
    actions = await recovery.scan()
    assert actions[0].action == "resume"
    assert actions[0].task_id == "t1"


@pytest.mark.asyncio
async def test_scan_discard_when_no_worktree(
    recovery: StartupRecovery, store: Store, mock_worktrees: WorktreeManager,
) -> None:
    await _insert_task(store, "t1", "running", "/tmp/wt")
    mock_worktrees.exists = AsyncMock(return_value=False)
    actions = await recovery.scan()
    assert actions[0].action == "discard"


@pytest.mark.asyncio
async def test_scan_resume_early_planning_no_worktree_path(
    recovery: StartupRecovery, store: Store,
) -> None:
    await _insert_task(store, "t1", "planning")
    actions = await recovery.scan()
    assert actions[0].action == "resume"
    assert "planning" in actions[0].reason


@pytest.mark.asyncio
async def test_scan_multiple_tasks(
    recovery: StartupRecovery, store: Store, mock_worktrees: WorktreeManager,
) -> None:
    await _insert_task(store, "t1", "running", "/tmp/wt1")
    await _insert_task(store, "t2", "planning")
    await _insert_task(store, "t3", "done")
    mock_worktrees.exists = AsyncMock(return_value=True)
    actions = await recovery.scan()
    assert len(actions) == 2
    task_ids = {a.task_id for a in actions}
    assert task_ids == {"t1", "t2"}


@pytest.mark.asyncio
async def test_apply_discard_sets_failed(recovery: StartupRecovery, store: Store) -> None:
    await _insert_task(store, "t1", "running")
    await recovery.apply([RecoveryAction(task_id="t1", action="discard", reason="no worktree")])
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.FAILED.value


@pytest.mark.asyncio
async def test_apply_resume_requeues(recovery: StartupRecovery, store: Store) -> None:
    await _insert_task(store, "t1", "running")
    await recovery.apply([RecoveryAction(task_id="t1", action="resume", reason="has worktree")])
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.QUEUED.value


@pytest.mark.asyncio
async def test_apply_discard_cleans_worktree(
    recovery: StartupRecovery, store: Store, mock_worktrees: WorktreeManager,
) -> None:
    await _insert_task(store, "t1", "running")
    await recovery.apply([RecoveryAction(task_id="t1", action="discard", reason="lost")])
    mock_worktrees.cleanup.assert_called_once_with("t1")


# --- Task 10: Startup Recovery Additions ---


@pytest.mark.asyncio
async def test_recovery_cleans_stale_sessions(store: Store, bus: EventBus, mock_pool, mock_worktrees) -> None:
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", 99999, 8080, "active"),
    )
    recovery = StartupRecovery(store, bus, mock_pool, mock_worktrees)
    with patch("master.recovery.startup._pid_alive", return_value=False):
        cleaned = await recovery.clean_stale_sessions()
    assert cleaned == 1
    row = await store.fetch_one("SELECT * FROM sessions WHERE id = 's1'")
    assert row is None


@pytest.mark.asyncio
async def test_recovery_keeps_alive_sessions(store: Store, bus: EventBus, mock_pool, mock_worktrees) -> None:
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", 99999, 8080, "active"),
    )
    recovery = StartupRecovery(store, bus, mock_pool, mock_worktrees)
    with patch("master.recovery.startup._pid_alive", return_value=True):
        cleaned = await recovery.clean_stale_sessions()
    assert cleaned == 0
    row = await store.fetch_one("SELECT * FROM sessions WHERE id = 's1'")
    assert row is not None


@pytest.mark.asyncio
async def test_recovery_detects_dirty_worktree(store: Store, bus: EventBus, mock_pool, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"],
        capture_output=True, check=True,
    )

    wm = WorktreeManager(store, bus)
    wt_path = await wm.create(repo, "dirty1")
    (wt_path / "uncommitted.txt").write_text("work in progress")

    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) VALUES (?, ?, ?, ?, ?, ?)",
        ("dirty1", "myapp", "running", "feature", "test", str(wt_path)),
    )

    recovery = StartupRecovery(store, bus, mock_pool, wm)
    actions = await recovery.scan()
    rescue_actions = [a for a in actions if a.action == "rescue"]
    assert len(rescue_actions) == 1
    assert "uncommitted" in rescue_actions[0].reason


@pytest.mark.asyncio
async def test_recovery_apply_rescue_creates_branch(store: Store, bus: EventBus, mock_pool, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"],
        capture_output=True, check=True,
    )

    wm = WorktreeManager(store, bus)
    wt_path = await wm.create(repo, "rescue1")
    (wt_path / "important.txt").write_text("must not be lost")

    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) VALUES (?, ?, ?, ?, ?, ?)",
        ("rescue1", "myapp", "running", "feature", "test", str(wt_path)),
    )

    recovery = StartupRecovery(store, bus, mock_pool, wm)
    await recovery.apply([RecoveryAction(
        task_id="rescue1", action="rescue",
        reason="worktree has uncommitted changes",
    )])

    # Task should be requeued
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("rescue1",))
    assert row["status"] == TaskStatus.QUEUED.value

    # Rescue branch should exist
    result = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "hygiene/rescued/rescue1"],
        capture_output=True, text=True,
    )
    assert "hygiene/rescued/rescue1" in result.stdout
