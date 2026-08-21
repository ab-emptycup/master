"""Tests for the new Agent scope walk (Task 4)."""
from __future__ import annotations

import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.adapters.base import (
    DesignResult,
    ExploreResult,
    ImplementResult,
    PlanResult,
    ReviewResult,
)
from master.core.entities import Task
from master.core.enums import TaskStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.planner import Planner, ProjectConfig


@pytest.fixture
async def store(tmp_path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store):
    return EventBus(store)


def _make_repo(tmp_path, name="calc"):
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@t"],
        cwd=repo, capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "T"],
        cwd=repo, capture_output=True, check=True,
    )
    (repo / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo, capture_output=True, check=True,
    )
    return repo


def _mock_adapter():
    adapter = MagicMock()
    adapter.explore = AsyncMock(return_value=ExploreResult(summary="explored"))
    adapter.design = AsyncMock(return_value=DesignResult(summary="designed"))
    adapter.plan = AsyncMock(
        return_value=PlanResult(
            summary="plan",
            briefs=[{"summary": "do it", "files": ["calc.py"]}],
        ),
    )
    adapter.implement = AsyncMock(
        return_value=ImplementResult(
            success=True, summary="done", files_changed=["calc.py"],
        ),
    )
    adapter.review = AsyncMock(return_value=ReviewResult(approved=True))
    adapter.rework = AsyncMock(
        return_value=ImplementResult(
            success=True, summary="fixed", files_changed=["calc.py"],
        ),
    )
    adapter.shutdown = AsyncMock()
    return adapter


def _make_worktrees(tmp_path):
    wt = MagicMock()
    wt_path = tmp_path / "wt"
    wt_path.mkdir(exist_ok=True)
    subprocess.run(["git", "init"], cwd=wt_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@t"],
        cwd=wt_path, capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "T"],
        cwd=wt_path, capture_output=True, check=True,
    )
    (wt_path / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=wt_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=wt_path, capture_output=True, check=True,
    )
    wt.create = AsyncMock(return_value=wt_path)
    wt.rebase = AsyncMock(return_value=MagicMock(success=True))
    wt.fast_forward = AsyncMock(return_value=["calc.py"])
    wt.resolve_worktree = AsyncMock(return_value=None)
    wt._detect_parent_branch = AsyncMock(return_value="main")
    wt.cleanup = AsyncMock()
    return wt


async def _insert_task(
    store,
    task_id="t1",
    project="calc",
    scope="explore,plan,implement,review",
):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, scope) "
        "VALUES (?, ?, ?, ?, ?)",
        (task_id, project, "queued", "add divide", scope),
    )


@pytest.mark.asyncio
async def test_happy_path_emits_events(store, bus, tmp_path):
    repo = _make_repo(tmp_path)
    await _insert_task(store)
    adapter = _mock_adapter()
    wt = _make_worktrees(tmp_path)

    planner = Planner(
        store, bus, wt, MagicMock(), ProjectConfig(name="calc", path=repo),
        backend="claude",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=adapter),
        patch.object(planner, "_integrate", new_callable=AsyncMock),
    ):
        result = await planner.run(
            Task(
                id="t1", project="calc", status=TaskStatus.QUEUED,
                summary="add divide",
                scope=("explore", "plan", "implement", "review"),
            ),
        )

    assert result.success
    adapter.explore.assert_awaited_once()
    adapter.plan.assert_awaited_once()
    adapter.implement.assert_awaited_once()
    adapter.review.assert_awaited_once()

    research_events = await bus.query(types=[EventType.RESEARCH_STARTED])
    assert len(research_events) >= 1
    complete_events = await bus.query(types=[EventType.TASK_COMPLETED])
    assert len(complete_events) >= 1


@pytest.mark.asyncio
async def test_review_failure_triggers_rework(store, bus, tmp_path):
    repo = _make_repo(tmp_path)
    await _insert_task(store)
    adapter = _mock_adapter()
    adapter.review = AsyncMock(
        side_effect=[
            ReviewResult(approved=False, issues=["no tests"]),
            ReviewResult(approved=True),
        ],
    )
    wt = _make_worktrees(tmp_path)

    planner = Planner(
        store, bus, wt, MagicMock(), ProjectConfig(name="calc", path=repo),
        backend="claude",
    )
    with (
        patch("master.roles.planner.create_adapter", return_value=adapter),
        patch.object(planner, "_integrate", new_callable=AsyncMock),
    ):
        result = await planner.run(
            Task(
                id="t1", project="calc", status=TaskStatus.QUEUED,
                summary="add divide",
                scope=("explore", "plan", "implement", "review"),
            ),
        )

    assert result.success
    adapter.rework.assert_awaited_once()
    review_failed = await bus.query(types=[EventType.REVIEW_FAILED])
    assert len(review_failed) >= 1


@pytest.mark.asyncio
async def test_already_done_skips_execution(store, bus, tmp_path):
    repo = _make_repo(tmp_path)
    await _insert_task(store)
    adapter = _mock_adapter()
    adapter.plan = AsyncMock(
        return_value=PlanResult(
            summary="already done", already_done=True,
            reason="already implemented",
        ),
    )
    wt = _make_worktrees(tmp_path)

    planner = Planner(
        store, bus, wt, MagicMock(), ProjectConfig(name="calc", path=repo),
        backend="claude",
    )
    with patch("master.roles.planner.create_adapter", return_value=adapter):
        result = await planner.run(
            Task(
                id="t1", project="calc", status=TaskStatus.QUEUED,
                summary="add divide",
                scope=("explore", "plan", "implement", "review"),
            ),
        )

    assert result.success
    adapter.implement.assert_not_awaited()
    adapter.review.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_exhausted_fails_task(store, bus, tmp_path):
    """If review rejects all 3 attempts, task should fail."""
    repo = _make_repo(tmp_path)
    await _insert_task(store)
    adapter = _mock_adapter()
    adapter.review = AsyncMock(
        return_value=ReviewResult(approved=False, issues=["still broken"]),
    )
    adapter.rework = AsyncMock(
        return_value=ImplementResult(
            success=True, summary="tried", files_changed=["calc.py"],
        ),
    )
    wt = _make_worktrees(tmp_path)

    planner = Planner(
        store, bus, wt, MagicMock(), ProjectConfig(name="calc", path=repo),
        backend="claude",
    )
    with patch("master.roles.planner.create_adapter", return_value=adapter):
        result = await planner.run(
            Task(
                id="t1", project="calc", status=TaskStatus.QUEUED,
                summary="add divide",
                scope=("explore", "plan", "implement", "review"),
            ),
        )

    assert not result.success
    # attempts 0 and 1 trigger rework, attempt 2 is last review
    assert adapter.rework.await_count == 2
    failed_events = await bus.query(types=[EventType.TASK_FAILED])
    assert len(failed_events) >= 1
