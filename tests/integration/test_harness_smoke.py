"""Smoke test — verify the harness itself works."""
from __future__ import annotations
import pytest
from tests.integration.harness import IntegrationHarness


@pytest.mark.asyncio
async def test_harness_setup_creates_repo(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        assert h.project_path.exists()
        assert (h.project_path / "calc.py").exists()
        assert (h.project_path / "test_calc.py").exists()
        log = h.git_log()
        assert "init" in log[0]


@pytest.mark.asyncio
async def test_harness_creates_task(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        status = await h.task_status(task.id)
        assert status == "queued"


@pytest.mark.asyncio
async def test_harness_makes_agent(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        agent = h.make_agent()
        assert agent is not None
