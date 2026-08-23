"""Orchestration integration tests — cancellation, crash, orchestrator."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.core.enums import TaskStatus
from master.events.types import EventType
from master.tasks.orchestrator import Orchestrator

from tests.integration.harness import IntegrationHarness
from tests.integration.helpers import make_agent, mock_adapter, mock_worktrees


@pytest.mark.asyncio
async def test_cancellation_sets_cancelled(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        agent = make_agent(h)
        adapter = mock_adapter()

        async def _hang(*a, **kw):
            await asyncio.sleep(999)

        adapter.implement = AsyncMock(side_effect=_hang)

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            run_task = asyncio.create_task(agent.run(task))
            await asyncio.sleep(0.15)
            run_task.cancel()
            try:
                await run_task
            except asyncio.CancelledError:
                pass

        status = await h.task_status(task.id)
        assert status == "cancelled"

        cancelled = await h.events(types=[EventType.TASK_CANCELLED])
        assert len(cancelled) >= 1


@pytest.mark.asyncio
async def test_crash_marks_failed(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        agent = make_agent(h)
        adapter = mock_adapter()
        adapter.explore = AsyncMock(side_effect=RuntimeError("unexpected crash"))

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert not result.success
        assert "unexpected crash" in result.error

        status = await h.task_status(task.id)
        assert status == "failed"


@pytest.mark.asyncio
async def test_orchestrator_submits_and_completes(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        adapter = mock_adapter()

        def agent_factory(project_name):
            agent = make_agent(h)
            return agent

        orch = Orchestrator(h.store, h.bus, agent_factory)

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            await orch.start()
            for _ in range(50):
                await asyncio.sleep(0.1)
                if not orch.active_count:
                    break
            await orch.stop()

        status = await h.task_status(task.id)
        assert status == "done"
