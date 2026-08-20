"""Tests for SessionAdapter — ACP multi-worker flow behind ModelAdapter."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.adapters.base import (
    ExecutionResult,
    ExploreResult,
    ModelAdapter,
    PlanResult,
    ReviewResult,
)


@pytest.fixture
def mock_pool():
    pool = AsyncMock()
    pool.acquire = AsyncMock(return_value=MagicMock(id="sess-1"))
    pool.send = AsyncMock(return_value="{}")
    pool.release = AsyncMock()
    return pool


@pytest.fixture
def mock_workers():
    return AsyncMock()


def test_session_adapter_is_model_adapter(mock_pool, mock_workers):
    from master.adapters.session import SessionAdapter

    adapter = SessionAdapter(
        pool=mock_pool, workers=mock_workers, inbox=None, task_id="t1",
    )
    assert isinstance(adapter, ModelAdapter)


@pytest.mark.asyncio
async def test_explore_sends_prompt_and_returns_result(mock_pool, mock_workers):
    from master.adapters.session import SessionAdapter

    mock_pool.send = AsyncMock(return_value="found auth module at src/auth.py")
    adapter = SessionAdapter(
        pool=mock_pool, workers=mock_workers, inbox=None, task_id="t1",
    )
    result = await adapter.explore("fix auth bug", "bug", cwd=Path("/tmp"))

    assert isinstance(result, ExploreResult)
    assert "auth" in result.summary
    mock_pool.send.assert_awaited()


@pytest.mark.asyncio
async def test_plan_parses_json_response(mock_pool, mock_workers):
    from master.adapters.session import SessionAdapter

    plan_json = json.dumps({
        "already_done": False,
        "briefs": [{"summary": "fix auth", "files": ["auth.py"]}],
    })
    mock_pool.send = AsyncMock(return_value=plan_json)
    adapter = SessionAdapter(
        pool=mock_pool, workers=mock_workers, inbox=None, task_id="t1",
    )
    result = await adapter.plan("fix auth", "bug", cwd=Path("/tmp"))

    assert isinstance(result, PlanResult)
    assert not result.already_done
    assert len(result.briefs) == 1


@pytest.mark.asyncio
async def test_plan_detects_already_done(mock_pool, mock_workers):
    from master.adapters.session import SessionAdapter

    plan_json = json.dumps({"already_done": True, "reason": "already fixed"})
    mock_pool.send = AsyncMock(return_value=plan_json)
    adapter = SessionAdapter(
        pool=mock_pool, workers=mock_workers, inbox=None, task_id="t1",
    )
    result = await adapter.plan("fix auth", "bug", cwd=Path("/tmp"))

    assert result.already_done
    assert "already fixed" in result.reason


@pytest.mark.asyncio
async def test_review_parses_approved(mock_pool, mock_workers):
    from master.adapters.session import SessionAdapter

    mock_pool.send = AsyncMock(return_value=json.dumps({"approved": True, "issues": []}))
    adapter = SessionAdapter(
        pool=mock_pool, workers=mock_workers, inbox=None, task_id="t1",
    )
    result = await adapter.review(
        ExecutionResult(success=True, summary="done", files_changed=["a.py"]),
        cwd=Path("/tmp"),
    )

    assert isinstance(result, ReviewResult)
    assert result.approved


@pytest.mark.asyncio
async def test_review_parses_issues(mock_pool, mock_workers):
    from master.adapters.session import SessionAdapter

    review_json = json.dumps({"approved": False, "issues": ["missing tests"]})
    mock_pool.send = AsyncMock(return_value=review_json)
    adapter = SessionAdapter(
        pool=mock_pool, workers=mock_workers, inbox=None, task_id="t1",
    )
    result = await adapter.review(
        ExecutionResult(success=True, summary="done", files_changed=["a.py"]),
        cwd=Path("/tmp"),
    )

    assert not result.approved
    assert "missing tests" in result.issues


@pytest.mark.asyncio
async def test_shutdown_releases_session(mock_pool, mock_workers):
    from master.adapters.session import SessionAdapter

    adapter = SessionAdapter(
        pool=mock_pool, workers=mock_workers, inbox=None, task_id="t1",
    )
    # Simulate acquiring a session
    await adapter.explore("test", "bug", cwd=Path("/tmp"))
    await adapter.shutdown()

    mock_pool.release.assert_awaited()
