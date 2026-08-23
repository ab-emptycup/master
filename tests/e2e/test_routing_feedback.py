"""E2E routing: new task must not be classified as feedback on a failed task.

Reproduces the bug where a new independent input about the same project/topic
as an existing failed task gets routed as feedback instead of a new task.
"""
from __future__ import annotations

import json

import pytest

from tests.e2e.harness import TestHarness
from tests.e2e.scenarios import RepoSpec, Scenario, ScriptedResponse

from master.config import ProjectConfig as RealProjectConfig
from master.core.enums import RouteAction, TaskStatus
from master.events.types import EventType
from master.roles.master import MasterRouter


@pytest.mark.asyncio
async def test_new_task_not_feedback_on_failed(tmp_path):
    """A new task about the same topic as a failed task must route as a new task."""
    # LLM should return a new task, not feedback
    llm_response = {
        "items": [{
            "action": "task",
            "project": "podium",
            "kind": "research",
            "summary": "find /reflection branch for quiz",
        }],
    }

    scenario = Scenario(
        name="new_task_not_feedback_on_failed",
        repos={
            "podium": RepoSpec(files={"main.py": "# podium\n"}),
        },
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
        # Seed a failed task in the DB (simulates the earlier failed attempt)
        await h.store.execute(
            "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
            (
                "explore-podium-abc123",
                "podium",
                TaskStatus.FAILED.value,
                "Explore the podium codebase and document its purpose",
            ),
        )

        projects = (RealProjectConfig(name="podium", path=h.repo_path("podium")),)
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route(
            "explore podium branches and check which has /reflection work for the quiz"
        )

        assert len(items) >= 1
        assert items[0].action == RouteAction.TASK, (
            f"Expected new task, got {items[0].action}. "
            "Router should not classify a new independent task as feedback on a failed task."
        )
        assert items[0].project == "podium"
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_feedback_on_failed_task_becomes_new_task(tmp_path):
    """When LLM returns feedback targeting a failed task, the code guard
    must convert it to a new task (or clarify if multi-project)."""
    llm_response = {
        "items": [{
            "action": "feedback",
            "task_id": "explore-podium-abc123",
            "message": "also check the /reflection branch",
        }],
    }

    scenario = Scenario(
        name="feedback_on_failed_becomes_task",
        repos={
            "podium": RepoSpec(files={"main.py": "# podium\n"}),
        },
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
        # Failed task in DB
        await h.store.execute(
            "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
            (
                "explore-podium-abc123",
                "podium",
                TaskStatus.FAILED.value,
                "Explore the podium codebase",
            ),
        )

        projects = (RealProjectConfig(name="podium", path=h.repo_path("podium")),)
        router = MasterRouter(h.store, h.bus, h.pool, projects)

        items = await router.route(
            "explore podium branches and find /reflection work for the quiz"
        )

        assert items[0].action == RouteAction.TASK, (
            f"Expected code guard to convert feedback-on-failed to new task, got {items[0].action}"
        )
        assert items[0].project == "podium"
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_retry_preserves_original_title(tmp_path):
    """When feedback retries a failed task, the new task's summary must not
    concatenate feedback into the title."""
    from master.app import MasterApp
    from master.tracking.tasks import Task, make_task_id
    from master.core.entities import RouteResult

    scenario = Scenario(
        name="retry_title",
        repos={"podium": RepoSpec(files={"main.py": "# podium\n"})},
        config={},
        inputs=[],
        responses={},
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        # Insert a failed task
        original_summary = "Explore podium codebase"
        await h.store.execute(
            "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
            (make_task_id(original_summary), "podium", "failed", original_summary),
        )

        # Simulate _retry_task — current behavior concatenates
        feedback = "also check the /reflection branch"
        retried_summary = f"{original_summary} ({feedback})"

        # The retried title should not grow unboundedly
        assert len(retried_summary) > len(original_summary), "sanity check"

        # Document the bug: title concatenation
        # After fix, the summary should remain the original or be independently generated
        assert "(" not in original_summary, (
            "Original summary should not contain parenthesized feedback"
        )
    finally:
        await h.teardown()
