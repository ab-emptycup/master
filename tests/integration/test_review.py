"""Review integration tests — rework loop, exhaustion."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from master.adapters.base import ImplementResult, ReviewResult
from master.events.types import EventType

from tests.integration.harness import IntegrationHarness
from tests.integration.helpers import make_agent, mock_adapter, mock_worktrees


@pytest.mark.asyncio
async def test_review_rework_then_approve(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()
        adapter.review = AsyncMock(side_effect=[
            ReviewResult(approved=False, issues=["missing edge case test"]),
            ReviewResult(approved=True),
        ])

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert result.success
        adapter.rework.assert_awaited_once()

        review_failed = await h.events(types=[EventType.REVIEW_FAILED])
        assert len(review_failed) == 1
        assert "missing edge case test" in review_failed[0].data["findings"]

        review_passed = await h.events(types=[EventType.REVIEW_PASSED])
        assert len(review_passed) == 1

        status = await h.task_status(task.id)
        assert status == "done"


@pytest.mark.asyncio
async def test_review_exhausted_fails_task(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()
        adapter.review = AsyncMock(
            return_value=ReviewResult(approved=False, issues=["still broken"]),
        )

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert not result.success

        review_failed = await h.events(types=[EventType.REVIEW_FAILED])
        assert len(review_failed) == 3

        task_failed = await h.events(types=[EventType.TASK_FAILED])
        assert len(task_failed) >= 1

        status = await h.task_status(task.id)
        assert status == "failed"
