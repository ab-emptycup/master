"""Scope integration tests — expansion, API adapter failure."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.adapters.base import ExploreResult
from master.events.types import EventType

from tests.integration.harness import IntegrationHarness
from tests.integration.helpers import make_agent, mock_adapter


@pytest.mark.asyncio
async def test_scope_expansion_asks_user(tmp_path):
    """Explore-only scope → agent asks user what to do next."""
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("investigate divide", scope=("explore",))
        agent = make_agent(h)
        adapter = mock_adapter()
        adapter.explore = AsyncMock(return_value=ExploreResult(summary="found calc.py"))

        mock_expansion = AsyncMock(return_value="done")

        with (
            patch("master.roles.agent.create_adapter", return_value=adapter),
            patch.object(type(agent), "_ask_scope_expansion", mock_expansion),
        ):
            result = await agent.run(task)

        assert result.success
        mock_expansion.assert_awaited_once()
        adapter.implement.assert_not_awaited()

        status = await h.task_status(task.id)
        assert status == "done"


@pytest.mark.asyncio
async def test_api_adapter_fails_at_implement(tmp_path):
    """API adapter raises NotImplementedError at implement() → task fails."""
    async with IntegrationHarness(tmp_path, backend="anthropic-api") as h:
        task = await h.create_task("add divide function")
        agent = make_agent(h)
        adapter = mock_adapter()
        adapter.implement = AsyncMock(side_effect=NotImplementedError(
            "APIAdapter has no tools — cannot execute code changes",
        ))

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert not result.success

        status = await h.task_status(task.id)
        assert status == "failed"

        failed = await h.events(types=[EventType.TASK_FAILED])
        assert len(failed) >= 1
