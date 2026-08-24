"""E2E: explore input → research kind → explore scope → brief in panel, not done.

Verifies that 'explore X' input:
1. Routes as kind=research with scope=('explore',)
2. Runs the explore phase (not plan/implement)
3. Produces a brief that goes to the inbox panel (not the stream)
4. Task stays in WAITING state until user responds to the brief
"""
from __future__ import annotations

import asyncio
import json

import pytest

from tests.e2e.harness import TestHarness
from tests.e2e.scenarios import RepoSpec, Scenario, ScriptedResponse

from master.config import ProjectConfig as RealProjectConfig
from master.core.enums import RouteAction
from master.events.types import EventType
from master.roles.master import MasterRouter


@pytest.mark.asyncio
async def test_explore_routes_as_research(tmp_path):
    """'explore X' must route as kind=research, not feature."""
    llm_response = {
        "items": [{
            "action": "task",
            "project": "podium",
            "kind": "research",
            "summary": "Explore /reflection page",
        }],
    }

    scenario = Scenario(
        name="explore_routes_research",
        repos={"podium": RepoSpec(files={"main.py": "# podium\n"})},
        config={},
        inputs=[],
        responses={
            "master": [
                ScriptedResponse(
                    pattern=None,
                    response={"parts": [{"type": "text", "text": json.dumps(llm_response)}]},
                ),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        projects = (RealProjectConfig(name="podium", path=h.repo_path("podium")),)
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route("explore /reflection page on podium")

        assert items[0].action == RouteAction.TASK
        assert items[0].project == "podium"
        assert items[0].scope == ("explore",), (
            f"Expected explore scope for research kind, got {items[0].scope}"
        )
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_explore_feature_kind_gets_default_scope(tmp_path):
    """If LLM returns kind=feature, scope defaults to plan/implement/review."""
    llm_response = {
        "items": [{
            "action": "task",
            "project": "podium",
            "kind": "feature",
            "summary": "Add login page",
        }],
    }

    scenario = Scenario(
        name="feature_default_scope",
        repos={"podium": RepoSpec(files={"main.py": "# podium\n"})},
        config={},
        inputs=[],
        responses={
            "master": [
                ScriptedResponse(
                    pattern=None,
                    response={"parts": [{"type": "text", "text": json.dumps(llm_response)}]},
                ),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        projects = (RealProjectConfig(name="podium", path=h.repo_path("podium")),)
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route("add a login page to podium")

        assert items[0].scope == ("plan", "implement", "review"), (
            f"Feature kind should get default scope, got {items[0].scope}"
        )
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_explore_task_waits_for_brief_review(tmp_path):
    """Explore task must create a brief inbox card and wait, not auto-complete."""
    from unittest.mock import AsyncMock, patch, MagicMock
    from master.adapters.base import ExploreResult
    from master.core.entities import Task
    from master.core.enums import TaskStatus
    from master.db.schema import initialize
    from master.db.store import Store
    from master.events.bus import EventBus
    from master.inbox.manager import InboxManager
    from master.roles.agent import Agent

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        inbox = InboxManager(store, bus)

        # Mock adapter returns an explore result
        adapter = AsyncMock()
        adapter.explore = AsyncMock(return_value=ExploreResult(
            summary="## Findings\n- found item A\n- found item B\n\n## Open questions\n- is X needed?",
            raw="raw",
        ))
        adapter.shutdown = AsyncMock()

        task = Task(
            id="explore-test",
            project="podium",
            status=TaskStatus.QUEUED,
            summary="Explore /reflection page",
            scope=("explore",),
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, summary, scope) "
            "VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, task.status.value, task.summary,
             ",".join(task.scope)),
        )

        mock_worktrees = AsyncMock()
        mock_worktrees.ensure.return_value = tmp_path
        mock_worktrees.cleanup = AsyncMock()

        project = MagicMock()
        project.name = "podium"
        project.path = tmp_path

        agent = Agent(
            store, bus,
            worktrees=mock_worktrees,
            inbox=inbox,
            project=project,
            backend="claude",
            model="claude-sonnet-5",
        )

        # Run agent in background, don't answer — task should stay waiting
        with patch("master.roles.agent.create_adapter", return_value=adapter):
            agent_task = asyncio.create_task(agent.run(task))

            # Wait for the brief card to appear
            for _ in range(40):
                await asyncio.sleep(0.05)
                cards = await inbox.pending()
                if cards:
                    break

            cards = await inbox.pending()
            assert len(cards) >= 1, "Explore should create a brief inbox card"

            # Task should be in WAITING, not DONE
            row = await store.fetch_one(
                "SELECT status FROM tasks WHERE id = ?", (task.id,),
            )
            assert row["status"] == "waiting", (
                f"Task should be waiting for brief review, got {row['status']}"
            )

            # Brief card should have section questions (no options = display-only)
            brief_card = cards[0]
            section_questions = [q for q in brief_card.questions if not q.options]
            assert len(section_questions) >= 1, (
                "Brief card should have display-only section tabs"
            )

            # Cancel the agent since we're not answering
            agent_task.cancel()
            try:
                await agent_task
            except (asyncio.CancelledError, Exception):
                pass
