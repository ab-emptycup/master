from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.entities import Task
from master.core.enums import TaskStatus, WorkerStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.inbox.manager import InboxManager
from master.roles.planner import Planner, ProjectConfig
from master.roles.worker import WorkerPool
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo,
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def _make_git_repo(tmp_path: Path, name: str = "project") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


@pytest.fixture
async def store(db_path: Path) -> Store:
    s = Store(db_path)
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def mock_pool() -> AsyncMock:
    pool = AsyncMock(spec=SessionPool)
    pool.acquire = AsyncMock(return_value=MagicMock(id="sess-1"))
    pool.send = AsyncMock(return_value='{"approved": true}')
    pool.release = AsyncMock()
    return pool


@pytest.fixture
def mock_worktrees() -> AsyncMock:
    wt = AsyncMock(spec=WorktreeManager)
    wt.create = AsyncMock(return_value=Path("/tmp/wt/task1"))
    wt.rebase = AsyncMock(return_value=MagicMock(success=True, conflicts=[]))
    wt.fast_forward = AsyncMock(return_value=["file.py"])
    wt._detect_parent_branch = AsyncMock(return_value="main")
    wt.cleanup = AsyncMock()
    return wt


@pytest.fixture
def mock_worker_mgr(store: Store, bus: EventBus, mock_pool: AsyncMock) -> WorkerPool:
    return WorkerPool(store, bus, mock_pool)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir()
    return ProjectConfig(name="myapp", path=p)


async def _insert_task(store: Store, task: Task) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.summary),
    )


def _make_task(task_id: str = "t1", summary: str = "add greeting") -> Task:
    return Task(
        id=task_id, project="myapp",
        status=TaskStatus.QUEUED,
        summary=summary,
    )


# --- _set_status tests ---


@pytest.mark.asyncio
async def test_planner_rejects_invalid_state_transition(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """_set_status rejects invalid transitions like DONE -> RUNNING."""
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        pool=mock_pool, workers=mock_worker_mgr,
    )

    await store.execute(
        "UPDATE tasks SET status = ? WHERE id = ?",
        (TaskStatus.DONE.value, task.id),
    )

    with pytest.raises(ValueError, match="invalid transition"):
        await planner._set_status(task.id, TaskStatus.RUNNING)


@pytest.mark.asyncio
async def test_planner_allows_valid_state_transitions(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """_set_status allows valid transitions like QUEUED -> PLANNING."""
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        pool=mock_pool, workers=mock_worker_mgr,
    )

    await planner._set_status(task.id, TaskStatus.PLANNING)
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", (task.id,))
    assert row["status"] == TaskStatus.PLANNING.value


# --- Worker tests (WorkerPool, not Planner) ---


@pytest.mark.asyncio
async def test_worker_prompt_includes_commit_instruction() -> None:
    """Worker prompt must tell the session to commit changes."""
    s = MagicMock(spec=Store)
    s.execute = AsyncMock()
    s.fetch_one = AsyncMock(return_value=None)
    bus = AsyncMock(spec=EventBus)
    bus.emit = AsyncMock()

    pool = AsyncMock(spec=SessionPool)
    pool.acquire = AsyncMock(return_value=MagicMock(id="sess-w"))
    pool.send = AsyncMock(return_value=json.dumps({
        "status": "done", "summary": "ok", "files": []
    }))
    pool.release = AsyncMock()

    from master.core.entities import Worker
    from master.roles.worker import WorkerPool

    mgr = WorkerPool(s, bus, pool)
    worker = Worker(id="w1", task_id="t1", status=WorkerStatus.STARTING,
                    brief_summary="add tests")
    await mgr.run(worker)

    prompt = pool.send.call_args.args[1]
    assert "commit all changes with a clear commit message" in prompt.lower()


# --- _integrate tests ---


@pytest.mark.asyncio
async def test_integrate_auto_commits_dirty_worktree(tmp_path: Path) -> None:
    """Integration auto-commits uncommitted changes left by a worker."""
    repo = _make_git_repo(tmp_path)
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    bus = EventBus(s)

    wt_mgr = WorktreeManager(s, bus)
    wt_path = await wt_mgr.create(repo, "t-dirty")

    (wt_path / "dirty.py").write_text("# uncommitted work")

    await s.execute(
        "INSERT INTO tasks (id, project, status, summary, worktree_path) "
        "VALUES (?, ?, ?, ?, ?)",
        ("t-dirty", "myapp", "integrating", "dirty test", str(wt_path)),
    )

    mock_pool = AsyncMock(spec=SessionPool)
    mock_pool.release = AsyncMock()
    worker_mgr = WorkerPool(s, bus, mock_pool)
    inbox = InboxManager(s, bus)
    project = ProjectConfig(name="myapp", path=repo)

    planner = Planner(
        s, bus, worktrees=wt_mgr, inbox=inbox, project=project,
        pool=mock_pool, workers=worker_mgr,
    )
    await planner._integrate(Task(
        id="t-dirty", project="myapp", status=TaskStatus.INTEGRATING,
        summary="dirty test",
    ))

    assert (repo / "dirty.py").exists(), "dirty.py should be merged into project"
    status = _git(repo, "status", "--porcelain")
    assert status == "", f"uncommitted changes remain: {status}"
    await s.close()
