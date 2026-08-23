"""Execution integration tests — implement, commits, rebase, merge."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from master.adapters.base import ImplementResult
from master.events.types import EventType

from tests.integration.harness import IntegrationHarness
from tests.integration.helpers import make_agent, mock_adapter, mock_worktrees


@pytest.mark.asyncio
async def test_implement_failure_marks_task_failed(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter()
        adapter.implement = AsyncMock(return_value=ImplementResult(
            success=False, summary="", error="tests failed",
        ))

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert not result.success
        assert result.error == "tests failed"

        status = await h.task_status(task.id)
        assert status == "failed"

        failed = await h.events(types=[EventType.TASK_FAILED])
        assert len(failed) >= 1
        assert "tests failed" in failed[0].data.get("error", "")


@pytest.mark.asyncio
async def test_implement_result_has_files(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        wt = mock_worktrees(tmp_path)
        agent = make_agent(h, worktrees=wt)
        adapter = mock_adapter(files=("calc.py", "test_calc.py"))

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert result.success
        assert "calc.py" in result.files_changed
        assert "test_calc.py" in result.files_changed


@pytest.mark.asyncio
async def test_successful_review_triggers_integration(tmp_path):
    """After review passes with files, _integrate is called."""
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        agent = make_agent(h)
        adapter = mock_adapter(files=("calc.py",))

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert result.success
        agent._integrate.assert_awaited_once()

        status = await h.task_status(task.id)
        assert status == "done"
