"""Interaction integration tests — user input, escalation, feedback."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.adapters.base import ExploreResult, PlanResult
from master.core.entities import Answer, Question
from master.events.types import EventType

from tests.integration.harness import IntegrationHarness
from tests.integration.helpers import make_agent, mock_adapter, mock_worktrees


@pytest.mark.asyncio
async def test_send_feedback_queues_message(tmp_path):
    """send_feedback populates _pending_feedback on the adapter."""
    async with IntegrationHarness(tmp_path) as h:
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()

        # Simulate adapter being set (normally happens in run())
        agent._adapter = adapter
        adapter._pending_feedback = []

        # The base class send_feedback appends
        from master.adapters.base import ModelAdapter
        ModelAdapter.send_feedback(adapter, "use Redis instead")
        assert len(adapter._pending_feedback) == 1
        assert "Redis" in adapter._pending_feedback[0]


@pytest.mark.asyncio
async def test_crash_during_planning_marks_failed(tmp_path):
    """If adapter.explore() raises, task is marked FAILED."""
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()
        adapter.explore = AsyncMock(side_effect=RuntimeError("connection lost"))

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert not result.success
        assert "connection lost" in result.error

        status = await h.task_status(task.id)
        assert status == "failed"

        failed = await h.events(types=[EventType.TASK_FAILED])
        assert len(failed) >= 1
