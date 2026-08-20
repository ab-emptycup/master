"""E2E escalation scenarios 6-11.

Tests exercise worker escalation, review rejection, and rework flows.
"""
from __future__ import annotations

import json

import pytest

from tests.e2e.harness import TestHarness
from tests.e2e.scenarios import RepoSpec, Scenario, ScriptedResponse

from master.core.entities import Task, make_task_id
from master.core.enums import TaskKind, TaskStatus
from master.events.types import EventType
from master.roles.planner import Planner, ProjectConfig
from master.roles.worker import WorkerPool
from master.worktree.manager import WorktreeManager


async def _insert_task(h: TestHarness, project: str, summary: str) -> Task:
    task_id = make_task_id(summary)
    task = Task(
        id=task_id, project=project,
        status=TaskStatus.QUEUED, kind=TaskKind.FEATURE,
        summary=summary,
    )
    await h.store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.kind.value, task.summary),
    )
    return task


def _make_planner(h: TestHarness, project_path) -> Planner:
    workers = WorkerPool(h.store, h.bus, h.pool)
    worktrees = WorktreeManager(h.store, h.bus)
    config = ProjectConfig(name="myapp", path=project_path, max_workers=4)
    return Planner(h.store, h.bus, worktrees=worktrees, inbox=h.inbox, project=config, pool=h.pool, workers=workers)


# --- Scenario 6: Worker needs clarification ---

@pytest.mark.asyncio
async def test_worker_needs_clarification(tmp_path):
    """Worker escalates with need_clarification, planner answers from context."""
    plan_resp = {
        "self_execute": False,
        "briefs": [{"summary": "implement feature", "files": ["feat.py"]}],
        "questions": [],
    }
    # Worker escalates
    escalation_resp = {
        "status": "escalation",
        "escalation_type": "need_clarification",
        "message": "which database to use?",
    }
    review_resp = {"approved": True, "issues": []}

    scenario = Scenario(
        name="worker_needs_clarification",
        repos={"myapp": RepoSpec(files={"main.py": "# app\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(review_resp)}]}),
            ],
            "worker": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(escalation_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "implement feature")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        # Worker escalated, so overall result reflects that
        await h.assert_event(EventType.WORKER_ESCALATION)
        await h.assert_event(EventType.WORKER_STARTED)
    finally:
        await h.teardown()


# --- Scenario 8: Worker tests failing ---

@pytest.mark.asyncio
async def test_worker_tests_failing(tmp_path):
    """Worker reports test failure, task reflects it."""
    plan_resp = {
        "self_execute": False,
        "briefs": [{"summary": "add broken feature", "files": ["feat.py"]}],
        "questions": [],
    }
    # Worker fails
    fail_resp = {
        "status": "done",
        "summary": "implemented but tests fail",
        "files": ["feat.py"],
        "deviations": ["test_feat.py fails with assertion error"],
    }
    # Review catches the failure
    review_resp = {"approved": False, "issues": ["tests are failing"]}
    # Rework worker also fails
    rework_resp = {
        "status": "done",
        "summary": "attempted fix",
        "files": ["feat.py"],
        "deviations": [],
    }
    # Second review passes
    review_pass = {"approved": True, "issues": []}

    scenario = Scenario(
        name="worker_tests_failing",
        repos={"myapp": RepoSpec(files={"main.py": "# app\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                # First review rejects
                ScriptedResponse(pattern="Review", response={"parts": [{"type": "text", "text": json.dumps(review_resp)}]}),
                # Second review passes
                ScriptedResponse(pattern="Review", response={"parts": [{"type": "text", "text": json.dumps(review_pass)}]}),
            ],
            "worker": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(fail_resp)}]}),
                # Rework worker
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(rework_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "broken feature")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        # Review failed then rework happened
        await h.assert_event(EventType.REVIEW_FAILED)
        await h.assert_event(EventType.REWORK_REQUESTED)
        # Eventually passed
        await h.assert_event(EventType.REVIEW_PASSED)
        assert result.success
    finally:
        await h.teardown()


# --- Scenario 10: Review rejects work ---

@pytest.mark.asyncio
async def test_review_rejects_work(tmp_path):
    """Reviewer finds issues, planner re-engages workers for fixes."""
    plan_resp = {
        "self_execute": False,
        "briefs": [{"summary": "implement login", "files": ["login.py"]}],
        "questions": [],
    }
    worker_resp = {
        "status": "done", "summary": "added login",
        "files": ["login.py"], "deviations": [],
    }
    review_reject = {"approved": False, "issues": ["missing input validation"]}
    rework_resp = {
        "status": "done", "summary": "added validation",
        "files": ["login.py"], "deviations": [],
    }
    review_approve = {"approved": True, "issues": []}

    scenario = Scenario(
        name="review_rejects_work",
        repos={"myapp": RepoSpec(files={"main.py": "# app\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern="Review", response={"parts": [{"type": "text", "text": json.dumps(review_reject)}]}),
                ScriptedResponse(pattern="Review", response={"parts": [{"type": "text", "text": json.dumps(review_approve)}]}),
            ],
            "worker": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(rework_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "login feature")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        assert result.success
        await h.assert_event(EventType.REVIEW_FAILED)
        await h.assert_event(EventType.REWORK_REQUESTED)
        await h.assert_event(EventType.REVIEW_PASSED)

        # Should have spawned 2 workers total (original + rework)
        worker_events = await h.bus.query(types=[EventType.WORKER_STARTED])
        assert len(worker_events) == 2
    finally:
        await h.teardown()


# --- Scenario 11: Review reveals gaps ---

@pytest.mark.asyncio
async def test_review_reveals_gaps(tmp_path):
    """Review finds missing work, planner spawns additional worker."""
    plan_resp = {
        "self_execute": False,
        "briefs": [{"summary": "add API endpoint", "files": ["api.py"]}],
        "questions": [],
    }
    worker_resp = {
        "status": "done", "summary": "added endpoint",
        "files": ["api.py"], "deviations": [],
    }
    review_gaps = {"approved": False, "issues": ["missing error handling", "no rate limiting"]}
    fix_resp = {
        "status": "done", "summary": "added error handling",
        "files": ["api.py"], "deviations": [],
    }
    fix_resp2 = {
        "status": "done", "summary": "added rate limiting",
        "files": ["api.py"], "deviations": [],
    }
    review_pass = {"approved": True, "issues": []}

    scenario = Scenario(
        name="review_reveals_gaps",
        repos={"myapp": RepoSpec(files={"main.py": "# app\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern="Review", response={"parts": [{"type": "text", "text": json.dumps(review_gaps)}]}),
                ScriptedResponse(pattern="Review", response={"parts": [{"type": "text", "text": json.dumps(review_pass)}]}),
            ],
            "worker": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(fix_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(fix_resp2)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "api endpoint")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        assert result.success
        # Original worker + 2 rework workers = 3
        worker_events = await h.bus.query(types=[EventType.WORKER_STARTED])
        assert len(worker_events) == 3
    finally:
        await h.teardown()
