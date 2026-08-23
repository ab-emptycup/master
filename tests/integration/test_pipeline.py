"""Pipeline integration tests — full scope walk with mock adapter."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from master.adapters.base import ImplementResult, PlanResult, ReviewResult
from master.core.enums import TaskStatus
from master.events.types import EventType

from tests.integration.harness import IntegrationHarness
from tests.integration.helpers import make_agent, mock_adapter, mock_worktrees


@pytest.mark.asyncio
async def test_full_pipeline_happy_path(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert result.success
        assert "calc.py" in result.files_changed

        status = await h.task_status(task.id)
        assert status == "done"

        types = [e.type for e in await h.events()]
        assert EventType.RESEARCH_STARTED in types
        assert EventType.RESEARCH_COMPLETE in types
        assert EventType.PLAN_CREATED in types
        assert EventType.REVIEW_STARTED in types
        assert EventType.REVIEW_PASSED in types
        assert EventType.TASK_COMPLETED in types

        adapter.explore.assert_awaited_once()
        adapter.plan.assert_awaited_once()
        adapter.implement.assert_awaited_once()
        adapter.review.assert_awaited_once()


@pytest.mark.asyncio
async def test_already_done_skips_execution(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()
        adapter.plan = AsyncMock(return_value=PlanResult(
            summary="already done", already_done=True, reason="divide exists",
        ))

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert result.success
        assert result.summary == "divide exists"

        adapter.implement.assert_not_awaited()
        adapter.review.assert_not_awaited()

        status = await h.task_status(task.id)
        assert status == "done"

        completed = await h.events(types=[EventType.TASK_COMPLETED])
        assert len(completed) >= 1
        assert completed[0].data.get("already_done") is True


@pytest.mark.asyncio
async def test_plan_created_event_has_briefs_count(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            await agent.run(task)

        plan_events = await h.events(types=[EventType.PLAN_CREATED])
        assert len(plan_events) == 1
        assert plan_events[0].data["briefs"] == 1
