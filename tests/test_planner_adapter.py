"""Tests for the planner using ModelAdapter instead of direct pool calls."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.adapters.base import (
    DesignResult,
    ImplementResult,
    ExploreResult,
    PlanResult,
    ReviewResult,
)
from master.core.enums import TaskStatus
from master.core.entities import Task
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.roles.planner import Planner, ProjectConfig, TaskResult
from master.worktree.manager import WorktreeManager


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def _make_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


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
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def mock_worktrees(tmp_path: Path) -> AsyncMock:
    wt = AsyncMock(spec=WorktreeManager)
    wt_path = tmp_path / "worktree"
    wt_path.mkdir()
    wt.create = AsyncMock(return_value=wt_path)
    wt.rebase = AsyncMock(return_value=MagicMock(success=True, conflicts=[]))
    wt.fast_forward = AsyncMock(return_value=["file.py"])
    wt._detect_parent_branch = AsyncMock(return_value="main")
    wt.cleanup = AsyncMock()
    return wt


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir()
    return ProjectConfig(name="myapp", path=p)


@pytest.fixture
def mock_adapter() -> AsyncMock:
    from master.adapters.base import ModelAdapter
    adapter = AsyncMock(spec=ModelAdapter)
    adapter.explore = AsyncMock(return_value=ExploreResult(summary="explored"))
    adapter.design = AsyncMock(return_value=DesignResult(summary="designed"))
    adapter.plan = AsyncMock(return_value=PlanResult(summary="planned"))
    adapter.implement = AsyncMock(return_value=ImplementResult(
        success=True, summary="done", files_changed=["a.py"],
    ))
    adapter.review = AsyncMock(return_value=ReviewResult(approved=True))
    adapter.shutdown = AsyncMock()
    return adapter


def _make_task(task_id="t1", summary="fix bug"):
    return Task(
        id=task_id, project="myapp",
        status=TaskStatus.QUEUED,
        summary=summary,
    )


async def _insert_task(store: Store, task: Task) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.summary),
    )


@pytest.mark.asyncio
async def test_planner_with_adapter_calls_run(
    store, bus, mock_adapter, mock_worktrees, inbox, project,
):
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=mock_adapter),
        patch.object(planner, "_integrate", new_callable=AsyncMock),
    ):
        result = await planner.run(task)

    assert result.success
    mock_adapter.plan.assert_awaited_once()
    mock_adapter.implement.assert_awaited_once()
    mock_adapter.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_planner_adapter_creates_worktree_first(
    store, bus, mock_adapter, mock_worktrees, inbox, project,
):
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=mock_adapter),
        patch.object(planner, "_integrate", new_callable=AsyncMock),
    ):
        await planner.run(task)

    mock_worktrees.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_planner_adapter_integrates_on_success(
    store, bus, mock_adapter, mock_worktrees, inbox, project,
):
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=mock_adapter),
        patch.object(planner, "_integrate", new_callable=AsyncMock),
    ):
        result = await planner.run(task)

    assert result.success
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.DONE.value


@pytest.mark.asyncio
async def test_planner_adapter_fails_on_execution_failure(
    store, bus, mock_worktrees, inbox, project,
):
    from master.adapters.base import ModelAdapter
    adapter = AsyncMock(spec=ModelAdapter)
    adapter.plan = AsyncMock(return_value=PlanResult(summary="planned"))
    adapter.implement = AsyncMock(return_value=ImplementResult(
        success=False, summary="", error="tests failed",
    ))
    adapter.shutdown = AsyncMock()

    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with patch("master.roles.planner.create_adapter", return_value=adapter):
        result = await planner.run(task)

    assert not result.success
    assert "tests failed" in result.error
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.FAILED.value


@pytest.mark.asyncio
async def test_planner_adapter_brainstorm_no_integrate(
    store, bus, mock_worktrees, inbox, project,
):
    from master.adapters.base import ModelAdapter
    adapter = AsyncMock(spec=ModelAdapter)
    adapter.explore = AsyncMock(return_value=ExploreResult(summary="explored"))
    adapter.design = AsyncMock(return_value=DesignResult(
        summary="design decisions made",
    ))
    adapter.shutdown = AsyncMock()

    task = Task(
        id="t1", project="myapp", status=TaskStatus.QUEUED,
        summary="think about auth", scope=("explore", "design"),
    )
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=adapter),
        patch.object(
            planner, "_ask_scope_expansion",
            new_callable=AsyncMock, return_value="done",
        ),
    ):
        result = await planner.run(task)

    assert result.success
    assert "design decisions" in result.summary


@pytest.mark.asyncio
async def test_planner_adapter_already_done(
    store, bus, mock_worktrees, inbox, project,
):
    from master.adapters.base import ModelAdapter
    adapter = AsyncMock(spec=ModelAdapter)
    adapter.plan = AsyncMock(return_value=PlanResult(
        summary="", already_done=True, reason="already fixed",
    ))
    adapter.shutdown = AsyncMock()

    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with patch("master.roles.planner.create_adapter", return_value=adapter):
        result = await planner.run(task)

    assert result.success
    assert "already fixed" in result.summary


@pytest.mark.asyncio
async def test_planner_adapter_passes_scope(
    store, bus, mock_adapter, mock_worktrees, inbox, project,
):
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=mock_adapter),
        patch.object(planner, "_integrate", new_callable=AsyncMock),
    ):
        await planner.run(task)

    # Default task scope is ("plan", "implement", "review") — verify those
    # phases (and only those) were walked directly.
    mock_adapter.plan.assert_awaited_once()
    mock_adapter.implement.assert_awaited_once()
    mock_adapter.review.assert_awaited_once()
    mock_adapter.explore.assert_not_awaited()
    mock_adapter.design.assert_not_awaited()


@pytest.mark.asyncio
async def test_planner_adapter_emits_events(
    store, bus, mock_adapter, mock_worktrees, inbox, project,
):
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=mock_adapter),
        patch.object(planner, "_integrate", new_callable=AsyncMock),
    ):
        await planner.run(task)

    events = await bus.query(task_id="t1")
    event_types = [e.type for e in events]
    assert EventType.TASK_COMPLETED in event_types


@pytest.mark.asyncio
async def test_old_pool_path_still_works(store, bus, mock_worktrees, inbox, project):
    """Legacy planner without adapter still works (backwards compatibility)."""
    from master.sessions.pool import SessionPool

    mock_pool = AsyncMock(spec=SessionPool)
    mock_pool.acquire = AsyncMock(return_value=MagicMock(id="sess-1"))
    mock_pool.send = AsyncMock(side_effect=[
        '{"self_execute": true, "briefs": []}',
        '{"summary": "done", "files": ["a.py"]}',
    ])
    mock_pool.release = AsyncMock()

    from master.roles.worker import WorkerPool
    mock_workers = AsyncMock(spec=WorkerPool)

    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, pool=mock_pool, worktrees=mock_worktrees,
        workers=mock_workers, inbox=inbox, project=project,
        model="claude-sonnet-5",
    )
    with patch.object(planner, "_integrate", new_callable=AsyncMock):
        result = await planner.run(task)

    assert result.success
