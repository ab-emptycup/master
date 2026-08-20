"""E2E core flow scenarios 1-5.

Tests exercise the real architecture with fake OpenCode server:
real SQLite, real events, real git, scripted LLM responses.
"""
from __future__ import annotations

import json

import pytest

from tests.e2e.builders import (
    commit_file,
    plan_self_execute,
    plan_with,
    plan_with_questions,
    review_approve,
)
from tests.e2e.harness import TestHarness
from tests.e2e.scenarios import RepoSpec, Scenario, ScriptedResponse

from master.core.entities import Answer, Question, Task, make_task_id
from master.core.enums import Role, TaskKind, TaskStatus
from master.events.types import EventType
from master.roles.planner import Planner, ProjectConfig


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
    from master.roles.worker import WorkerPool
    from master.worktree.manager import WorktreeManager
    workers = WorkerPool(h.store, h.bus, h.pool)
    worktrees = WorktreeManager(h.store, h.bus)
    config = ProjectConfig(name="myapp", path=project_path, max_workers=4)
    return Planner(h.store, h.bus, worktrees=worktrees, inbox=h.inbox, project=config, pool=h.pool, workers=workers)


# --- Scenario 1: Single worker task ---

@pytest.mark.asyncio
async def test_single_worker_task(tmp_path):
    """Full happy path: route→plan→1 worker→review→merge→done."""
    plan_resp = {
        "self_execute": False,
        "briefs": [{"summary": "add greeting function", "files": ["main.py"]}],
        "questions": [],
        "choices": ["add greet() to main.py"],
    }
    worker_resp = {
        "status": "done",
        "summary": "added greet function",
        "files": ["main.py"],
        "deviations": [],
    }
    review_resp = {"approved": True, "issues": []}

    scenario = Scenario(
        name="single_worker_task",
        repos={"myapp": RepoSpec(files={"main.py": "# app\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(review_resp)}]}),
            ],
            "worker": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "add greeting")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        assert result.success
        await h.assert_event(EventType.PLAN_CREATED)
        await h.assert_event(EventType.WORKER_STARTED)
        await h.assert_event(EventType.WORKER_COMPLETE)
        await h.assert_event(EventType.REVIEW_PASSED)
        await h.assert_event(EventType.TASK_COMPLETED)

        row = await h.store.fetch_one("SELECT status FROM tasks WHERE id = ?", (task.id,))
        assert row["status"] == "done"
    finally:
        await h.teardown()


# --- Scenario 2: Multi-worker parallel ---

@pytest.mark.asyncio
async def test_multi_worker_parallel(tmp_path):
    """3 workers on non-conflicting files, concurrent in shared worktree."""
    plan_resp = {
        "self_execute": False,
        "briefs": [
            {"summary": "create api module", "files": ["api.py"]},
            {"summary": "create models module", "files": ["models.py"]},
            {"summary": "create utils module", "files": ["utils.py"]},
        ],
        "questions": [],
        "choices": ["split into 3 modules"],
    }
    worker_resp = {
        "status": "done", "summary": "done",
        "files": ["created.py"], "deviations": [],
    }
    review_resp = {"approved": True, "issues": []}

    scenario = Scenario(
        name="multi_worker_parallel",
        repos={"myapp": RepoSpec(files={"main.py": "# app\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(review_resp)}]}),
            ],
            "worker": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "split modules")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        assert result.success
        # 3 workers should have started
        events = await h.bus.query(types=[EventType.WORKER_STARTED])
        assert len(events) == 3

        row = await h.store.fetch_one("SELECT status FROM tasks WHERE id = ?", (task.id,))
        assert row["status"] == "done"
    finally:
        await h.teardown()


# --- Scenario 3: Multi-worker serialized ---

@pytest.mark.asyncio
async def test_multi_worker_serialized(tmp_path):
    """2 workers touching the same file — planner serializes them."""
    plan_resp = {
        "self_execute": False,
        "briefs": [
            {"summary": "add function A to shared.py", "files": ["shared.py"]},
            {"summary": "add function B to shared.py", "files": ["shared.py"]},
        ],
        "questions": [],
    }
    worker_resp = {
        "status": "done", "summary": "done",
        "files": ["shared.py"], "deviations": [],
    }
    review_resp = {"approved": True, "issues": []}

    scenario = Scenario(
        name="multi_worker_serialized",
        repos={"myapp": RepoSpec(files={"shared.py": "# shared\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(review_resp)}]}),
            ],
            "worker": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(worker_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "add shared funcs")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        assert result.success
        # Both workers started (one parallel slot, one serial)
        events = await h.bus.query(types=[EventType.WORKER_STARTED])
        assert len(events) == 2
    finally:
        await h.teardown()


# --- Scenario 4: Planner self-executes ---

@pytest.mark.asyncio
async def test_planner_self_executes(tmp_path):
    """Trivial change — planner edits directly, no workers spawned."""
    plan_resp = {
        "self_execute": True,
        "briefs": [],
        "questions": [],
        "file": "main.py",
        "content": "print('hello')\n",
    }
    self_exec_resp = {"summary": "added print", "files": ["main.py"]}

    scenario = Scenario(
        name="planner_self_executes",
        repos={"myapp": RepoSpec(files={"main.py": "# empty\n"})},
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(self_exec_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task = await _insert_task(h, "myapp", "trivial fix")
        planner = _make_planner(h, h.repo_path("myapp"))
        result = await planner.run(task)

        assert result.success
        await h.assert_event(EventType.PLANNER_SELF_EXECUTED)

        # No workers should have been spawned
        worker_events = await h.bus.query(types=[EventType.WORKER_STARTED])
        assert len(worker_events) == 0

        row = await h.store.fetch_one("SELECT status FROM tasks WHERE id = ?", (task.id,))
        assert row["status"] == "done"
    finally:
        await h.teardown()
