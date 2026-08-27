"""E2E routing scenarios 15-17.

Tests exercise rule-based routing, LLM fallback, and routing to inbox.
"""
from __future__ import annotations

import json

import pytest

from tests.e2e.harness import TestHarness
from tests.e2e.scenarios import RepoSpec, Scenario, ScriptedResponse

from master.config import ProjectConfig as RealProjectConfig
from master.events.types import EventType
from master.roles.master import MasterRouter


# --- Scenario 15: Rule-based routing ---

@pytest.mark.asyncio
async def test_project_prefix_routes_through_llm(tmp_path):
    """Project prefix is a hint to the LLM, not a rule bypass."""
    scenario = Scenario(
        name="prefix_routes_through_llm",
        repos={
            "myapp": RepoSpec(files={"main.py": "# app\n"}),
            "other": RepoSpec(files={"main.py": "# other\n"}),
        },
        config={},
        inputs=[],
        responses={
            "master": [
                ScriptedResponse(
                    pattern=None,
                    response={"parts": [{"type": "text", "text": json.dumps(
                        {"project": "myapp", "kind": "feature", "summary": "add a login page"},
                    )}]},
                ),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        projects = (
            RealProjectConfig(name="myapp", path=h.repo_path("myapp"), aliases=("app",)),
            RealProjectConfig(name="other", path=h.repo_path("other")),
        )
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route("app: add a login page")

        assert items[0].project == "myapp"

        events = await h.bus.query(types=[EventType.INPUT_ROUTED])
        assert len(events) == 1
        assert events[0].data["method"] == "llm"
    finally:
        await h.teardown()


# --- Scenario 15b: Single project routes through LLM ---

@pytest.mark.asyncio
async def test_single_project_routes_through_llm(tmp_path):
    """With only one project, input still goes through LLM for intent classification."""
    scenario = Scenario(
        name="single_project_llm",
        repos={"solo": RepoSpec(files={"main.py": "# solo\n"})},
        config={},
        inputs=[],
        responses={},
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        projects = (RealProjectConfig(name="solo", path=h.repo_path("solo")),)
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route("do something")

        assert items[0].project == "solo"
        events = await h.bus.query(types=[EventType.INPUT_ROUTED])
        assert len(events) == 1
        assert events[0].data["method"] == "llm"
    finally:
        await h.teardown()


# --- Scenario 16: LLM fallback routing ---

@pytest.mark.asyncio
async def test_llm_fallback_routing(tmp_path):
    """Ambiguous input falls through to LLM session."""
    llm_route = {"project": "backend", "kind": "feature", "summary": "add caching layer"}

    scenario = Scenario(
        name="llm_fallback_routing",
        repos={
            "frontend": RepoSpec(files={"index.html": "<h1>hi</h1>"}),
            "backend": RepoSpec(files={"app.py": "# api"}),
        },
        config={},
        inputs=[],
        responses={
            "master": [
                ScriptedResponse(
                    pattern=None,
                    response={"parts": [{"type": "text", "text": json.dumps(llm_route)}]},
                ),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        projects = (
            RealProjectConfig(name="frontend", path=h.repo_path("frontend")),
            RealProjectConfig(name="backend", path=h.repo_path("backend")),
        )
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route("add caching layer to the api")

        assert items[0].project == "backend"
        assert items[0].summary == "add caching layer"

        events = await h.bus.query(types=[EventType.INPUT_ROUTED])
        assert len(events) == 1
        assert events[0].data["method"] == "llm"
    finally:
        await h.teardown()


# --- Scenario 17: Case-insensitive alias matching ---

@pytest.mark.asyncio
async def test_prefix_hint_routes_through_llm(tmp_path):
    """Project prefix is a hint to the LLM, not a rule bypass."""
    llm_route = {"project": "myapp", "kind": "bug", "summary": "fix the bug"}

    scenario = Scenario(
        name="prefix_hint_llm",
        repos={
            "myapp": RepoSpec(files={"main.py": "# app\n"}),
            "other": RepoSpec(files={"main.py": "# other\n"}),
        },
        config={},
        inputs=[],
        responses={
            "master": [
                ScriptedResponse(
                    pattern=None,
                    response={"parts": [{"type": "text", "text": json.dumps(llm_route)}]},
                ),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        projects = (
            RealProjectConfig(name="myapp", path=h.repo_path("myapp"), aliases=("APP",)),
            RealProjectConfig(name="other", path=h.repo_path("other")),
        )
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route("App: fix the bug")

        assert items[0].project == "myapp"
    finally:
        await h.teardown()
