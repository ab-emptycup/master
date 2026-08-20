"""Tests for the AgentAdapter — Claude SDK with ClaudeSDKClient."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from master.adapters.base import (
    DesignResult,
    ImplementResult,
    ExploreResult,
    ModelAdapter,
    PlanResult,
    ReviewResult,
)


def test_agent_adapter_is_model_adapter():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    assert isinstance(adapter, ModelAdapter)


@pytest.mark.asyncio
async def test_explore_returns_explore_result():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="found relevant code"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.explore("fix bug", "bug", cwd=Path("/tmp"))

    assert isinstance(result, ExploreResult)
    assert "found relevant code" in result.summary


@pytest.mark.asyncio
async def test_design_returns_design_result():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="proposed approach"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.design("add auth", "feature", cwd=Path("/tmp"))

    assert isinstance(result, DesignResult)
    assert "proposed approach" in result.summary


@pytest.mark.asyncio
async def test_plan_returns_plan_result():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="step 1, step 2"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.plan("add feature", "feature", cwd=Path("/tmp"))

    assert isinstance(result, PlanResult)
    assert not result.already_done


@pytest.mark.asyncio
async def test_plan_detects_already_done():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with patch.object(
        adapter, "_query", new_callable=AsyncMock,
        return_value="This is already implemented in auth.py",
    ), patch.object(adapter, "_ensure_client", new_callable=AsyncMock):
        result = await adapter.plan("add auth", "feature", cwd=Path("/tmp"))

    assert result.already_done


@pytest.mark.asyncio
async def test_implement_uses_git_diff_for_files():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="edited files"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
        patch.object(
            adapter, "_git_diff_files",
            new_callable=AsyncMock, return_value=["src/auth.py", "tests/test_auth.py"],
        ),
    ):
        result = await adapter.implement(PlanResult(summary="add auth"), cwd=Path("/tmp"))

    assert isinstance(result, ImplementResult)
    assert result.success
    assert result.files_changed == ["src/auth.py", "tests/test_auth.py"]


@pytest.mark.asyncio
async def test_implement_fails_when_no_files_changed():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    with (
        patch.object(
            adapter, "_query", new_callable=AsyncMock,
            return_value="explored but didn't edit",
        ),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
        patch.object(adapter, "_git_diff_files", new_callable=AsyncMock, return_value=[]),
    ):
        result = await adapter.implement(PlanResult(summary="fix"), cwd=Path("/tmp"))

    assert not result.success
    assert "no files" in result.error


@pytest.mark.asyncio
async def test_review_detects_issues():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(
            adapter, "_query", new_callable=AsyncMock,
            return_value="Found 2 test failures in test_auth.py",
        ),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.review(
            ImplementResult(success=True, summary="done", files_changed=["auth.py"]),
            cwd=Path("/tmp"),
        )

    assert not result.approved


@pytest.mark.asyncio
async def test_review_approves_clean():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(
            adapter, "_query", new_callable=AsyncMock,
            return_value="All tests pass. Lint clean. Changes look good.",
        ),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.review(
            ImplementResult(success=True, summary="done", files_changed=["auth.py"]),
            cwd=Path("/tmp"),
        )

    assert result.approved


@pytest.mark.asyncio
async def test_run_full_scope():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    call_count = 0

    async def fake_query(prompt):
        nonlocal call_count
        call_count += 1
        if call_count <= 3:
            return f"phase {call_count} done"
        if call_count == 4:
            return "All tests pass. Clean."
        return "ok"

    with (
        patch.object(adapter, "_query", side_effect=fake_query),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
        patch.object(
            adapter, "_git_diff_files",
            new_callable=AsyncMock, return_value=["a.py"],
        ),
    ):
        result = await adapter.run(
            "fix bug", "bug",
            scope=("plan", "implement", "review"),
            cwd=Path("/tmp"),
        )

    assert isinstance(result, ReviewResult)
    assert result.approved


@pytest.mark.asyncio
async def test_run_brainstorm_scope():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    with (
        patch.object(
            adapter, "_query", new_callable=AsyncMock, return_value="design ideas",
        ),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.run(
            "think about auth", "brainstorm",
            scope=("explore", "design"),
            cwd=Path("/tmp"),
        )

    assert isinstance(result, DesignResult)


@pytest.mark.asyncio
async def test_shutdown():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    # No client created yet — shutdown should be safe
    await adapter.shutdown()
