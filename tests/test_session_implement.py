"""Tests for SessionAdapter.implement() — real WorkerPool delegation."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.adapters.base import PlanResult
from master.adapters.session import SessionAdapter
from master.core.entities import Worker
from master.core.enums import WorkerStatus
from master.roles.worker import WorkerResult


def _make_adapter(worker_results: list[WorkerResult]) -> SessionAdapter:
    pool = MagicMock()
    pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
    pool.send = AsyncMock(return_value='{"summary": "done"}')
    pool.release = AsyncMock()

    workers = MagicMock()
    call_count = 0

    async def spawn_side_effect(brief, cwd):
        return Worker(
            id=brief.worker_id, task_id=brief.task_id,
            status=WorkerStatus.STARTING, brief_summary=brief.summary,
        )
    workers.spawn = AsyncMock(side_effect=spawn_side_effect)

    async def run_side_effect(worker, worktree_path=None):
        nonlocal call_count
        result = worker_results[call_count] if call_count < len(worker_results) else WorkerResult(
            worker_id=worker.id, success=True, summary="done",
        )
        call_count += 1
        return result
    workers.run = AsyncMock(side_effect=run_side_effect)

    return SessionAdapter(pool=pool, workers=workers, inbox=None, task_id="t1", model=None)


@pytest.mark.asyncio
async def test_implement_spawns_workers():
    results = [
        WorkerResult(
            worker_id="w0", success=True, summary="added divide",
            files_changed=["calc.py"],
        ),
        WorkerResult(
            worker_id="w1", success=True, summary="added tests",
            files_changed=["test_calc.py"],
        ),
    ]
    adapter = _make_adapter(results)
    plan = PlanResult(summary="add divide", briefs=[
        {"summary": "implement divide", "files": ["calc.py"]},
        {"summary": "add tests", "files": ["test_calc.py"]},
    ])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert result.success
    assert "calc.py" in result.files_changed
    assert "test_calc.py" in result.files_changed
    assert adapter._workers.spawn.call_count == 2


@pytest.mark.asyncio
async def test_implement_reports_failure():
    results = [
        WorkerResult(worker_id="w0", success=False, summary="failed", error="tests broke"),
    ]
    adapter = _make_adapter(results)
    plan = PlanResult(summary="fix bug", briefs=[{"summary": "fix it", "files": []}])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert not result.success
    assert result.error is not None


@pytest.mark.asyncio
async def test_implement_no_briefs():
    adapter = _make_adapter([])
    plan = PlanResult(summary="nothing", briefs=[])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert result.success
    assert result.files_changed == []


@pytest.mark.asyncio
async def test_implement_conflicting_files_run_serial():
    results = [
        WorkerResult(worker_id="w0", success=True, summary="a", files_changed=["shared.py"]),
        WorkerResult(worker_id="w1", success=True, summary="b", files_changed=["shared.py"]),
    ]
    adapter = _make_adapter(results)
    plan = PlanResult(summary="both touch shared", briefs=[
        {"summary": "part 1", "files": ["shared.py"]},
        {"summary": "part 2", "files": ["shared.py"]},
    ])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert result.success
    # Both workers should have been spawned (one parallel, one serial)
    assert adapter._workers.spawn.call_count == 2
