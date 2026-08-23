"""Integration tests for routing — rule-based classification."""
from __future__ import annotations

import pytest

from master.config import ProjectConfig as RealProjectConfig
from master.events.types import EventType
from master.roles.master import MasterRouter
from tests.integration.harness import IntegrationHarness


@pytest.mark.asyncio
async def test_route_task_by_rule(tmp_path):
    """'calculator: add divide' routes by rule match on project name."""
    async with IntegrationHarness(tmp_path) as h:
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        router = MasterRouter(h.store, h.bus, pool=None, projects=projects)
        items = await router.route("calculator: add divide function")

        assert len(items) == 1
        assert items[0].project == "calculator"
        assert items[0].summary == "add divide function"

        events = await h.events(types=[EventType.INPUT_ROUTED])
        assert len(events) == 1
        assert events[0].data["method"] == "rule"


@pytest.mark.asyncio
async def test_route_task_by_alias(tmp_path):
    """'calc: add divide' routes via alias match."""
    async with IntegrationHarness(tmp_path) as h:
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        router = MasterRouter(h.store, h.bus, pool=None, projects=projects)
        items = await router.route("calc: add divide")

        assert len(items) == 1
        assert items[0].project == "calculator"
        assert items[0].summary == "add divide"


@pytest.mark.asyncio
async def test_route_emits_input_received(tmp_path):
    """Any routed input emits INPUT_RECEIVED."""
    async with IntegrationHarness(tmp_path) as h:
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        router = MasterRouter(h.store, h.bus, pool=None, projects=projects)
        await router.route("calculator: something")

        events = await h.events(types=[EventType.INPUT_RECEIVED])
        assert len(events) == 1
        assert events[0].data["text"] == "calculator: something"


@pytest.mark.asyncio
async def test_route_emits_input_routed(tmp_path):
    """Rule match emits INPUT_ROUTED with method=rule."""
    async with IntegrationHarness(tmp_path) as h:
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        router = MasterRouter(h.store, h.bus, pool=None, projects=projects)
        await router.route("calculator: fix bug")

        events = await h.events(types=[EventType.INPUT_ROUTED])
        assert len(events) == 1
        assert events[0].data["method"] == "rule"
        assert events[0].data["summary"] == "fix bug"
        assert events[0].project == "calculator"


# --- LLM-dependent routing stubs ---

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
