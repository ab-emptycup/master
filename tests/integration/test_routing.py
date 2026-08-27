"""Integration tests for routing — all routing goes through LLM."""
from __future__ import annotations

import pytest

from master.events.types import EventType
from master.roles.master import MasterRouter
from master.config import ProjectConfig as RealProjectConfig
from tests.integration.harness import IntegrationHarness
from unittest.mock import AsyncMock, MagicMock


@pytest.mark.asyncio
async def test_route_emits_input_received(tmp_path):
    """Any input emits INPUT_RECEIVED before routing."""
    async with IntegrationHarness(tmp_path) as h:
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        pool = MagicMock()
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"project": "calculator", "kind": "feature", "summary": "something"}')
        pool.release = AsyncMock()
        router = MasterRouter(h.store, h.bus, pool=pool, projects=projects)
        await router.route("calculator: something")

        events = await h.events(types=[EventType.INPUT_RECEIVED])
        assert len(events) == 1
        assert events[0].data["text"] == "calculator: something"


@pytest.mark.asyncio
async def test_project_prefix_routes_through_llm(tmp_path):
    """'calculator: add divide' goes through LLM, prefix is a hint."""
    async with IntegrationHarness(tmp_path) as h:
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        pool = MagicMock()
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"project": "calculator", "kind": "feature", "summary": "add divide function"}')
        pool.release = AsyncMock()
        router = MasterRouter(h.store, h.bus, pool=pool, projects=projects)

        items = await router.route("calculator: add divide function")

        assert len(items) == 1
        assert items[0].project == "calculator"
        pool.send.assert_awaited_once()

        events = await h.events(types=[EventType.INPUT_ROUTED])
        assert len(events) == 1
        assert events[0].data["method"] == "llm"


# --- LLM-dependent routing stubs (need recorded responses) ---

@pytest.mark.skip(reason="needs recorded LLM response")
@pytest.mark.asyncio
async def test_route_question_returns_answer(tmp_path):
    """User asks a question -> router classifies as answer."""


@pytest.mark.skip(reason="needs recorded LLM response")
@pytest.mark.asyncio
async def test_route_ambiguous_uses_llm(tmp_path):
    """Ambiguous input -> LLM classification with method=llm."""


@pytest.mark.skip(reason="needs recorded LLM response")
@pytest.mark.asyncio
async def test_route_clarification(tmp_path):
    """Unclear project -> router asks for clarification."""
