"""E2E multi-task scenarios 12-14.

Tests exercise concurrent tasks, worker pool contention, and input batching.
"""
from __future__ import annotations

import asyncio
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


def _make_planner(h: TestHarness, project_path, name="myapp") -> Planner:
    workers = WorkerPool(h.store, h.bus, h.pool)
    worktrees = WorktreeManager(h.store, h.bus)
    config = ProjectConfig(name=name, path=project_path, max_workers=4)
    return Planner(h.store, h.bus, worktrees=worktrees, inbox=h.inbox, project=config, pool=h.pool, workers=workers)


# --- Scenario 12: Concurrent tasks ---

@pytest.mark.asyncio
async def test_concurrent_tasks(tmp_path):
    """Two tasks on independent projects, both complete."""
    plan_resp = {
        "self_execute": True, "briefs": [],
        "questions": [], "file": "main.py", "content": "done",
    }
    self_exec_resp = {"summary": "done", "files": ["main.py"]}

    scenario = Scenario(
        name="concurrent_tasks",
        repos={
            "alpha": RepoSpec(files={"main.py": "# alpha\n"}),
            "beta": RepoSpec(files={"main.py": "# beta\n"}),
        },
        config={},
        inputs=[],
        responses={
            "planner": [
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(self_exec_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(plan_resp)}]}),
                ScriptedResponse(pattern=None, response={"parts": [{"type": "text", "text": json.dumps(self_exec_resp)}]}),
            ],
        },
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        task_a = await _insert_task(h, "alpha", "alpha task")
        task_b = await _insert_task(h, "beta", "beta task")

        planner_a = _make_planner(h, h.repo_path("alpha"), "alpha")
        planner_b = _make_planner(h, h.repo_path("beta"), "beta")

        result_a, result_b = await asyncio.gather(
            planner_a.run(task_a),
            planner_b.run(task_b),
        )

        assert result_a.success
        assert result_b.success

        # Both tasks should be done
        for task in [task_a, task_b]:
            row = await h.store.fetch_one("SELECT status FROM tasks WHERE id = ?", (task.id,))
            assert row["status"] == "done"
    finally:
        await h.teardown()


# --- Scenario 14: Input batching ---

@pytest.mark.asyncio
async def test_input_batching(tmp_path):
    """Rapid inputs within batch window are batched together."""
    from master.config import ProjectConfig as RealProjectConfig
    from master.roles.master import MasterRouter

    scenario = Scenario(
        name="input_batching",
        repos={"myapp": RepoSpec(files={"main.py": "# app\n"})},
        config={},
        inputs=[],
        responses={},
        assertions=[],
    )

    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        projects = (RealProjectConfig(
            name="myapp", path=h.repo_path("myapp"), aliases=("app",),
        ),)
        router = MasterRouter(h.store, h.bus, h.pool, projects, batch_window=0.1)

        # Submit 3 rapid inputs
        await router.submit("first input")
        await router.submit("second input")
        await router.submit("third input")

        await router.start_batching()
        # Wait for batch to process
        await asyncio.sleep(0.5)
        await router.stop_batching()

        # Should have emitted INPUT_BATCHED event
        events = await h.bus.query(types=[EventType.INPUT_BATCHED])
        assert len(events) >= 1
        # Batch should contain multiple inputs
        batch_event = events[0]
        assert batch_event.data["count"] >= 2
    finally:
        await h.teardown()
