from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from master.config import ProjectConfig
from master.core.models import (
    PlanningRecord,
    PlanningStatus,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
)
from master.core.queue import NotificationBus
from master.harness.acp import OpenCodeClient
from master.harness.manager import ManagerPool, ProjectManager, ScheduleAction
from master.harness.session import SessionHandle, SessionRegistry
from master.harness.worktree import WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import Backlog
from master.tracking.tasks import Task


class PlannerRegistry:
    def __init__(self) -> None:
        self.state = RuntimeState()
        self.handles: dict[str, SessionHandle] = {}
        self.active_planners = 0
        self.max_active_planners = 0
        self.two_planners = asyncio.Event()
        self.release = asyncio.Event()
        self.manager_responded = asyncio.Event()
        self.planner_policies: list[object] = []
        self.planner_prompts: list[str] = []
        self.planner_failures = 0
        self._count = 0

    def persist(self) -> None:
        pass

    async def start(
        self,
        role: SessionRole,
        project: str,
        cwd: Path,
        system_prompt: str,
        task_id: str | None = None,
        branch: str | None = None,
        *,
        permission_policy: object = "allow",
    ) -> SessionHandle:
        self._count += 1
        if role is SessionRole.PLANNER:
            self.planner_policies.append(permission_policy)
        identifier = f"{role.value}-{self._count}"
        record = SessionRecord(
            identifier,
            role,
            project,
            "http://example.test",
            1234,
            SessionStatus.IDLE,
            session_id=identifier,
            task_id=task_id,
            cwd=str(cwd),
            branch=branch,
        )
        handle = SessionHandle(record, OpenCodeClient(record.url), system_prompt)
        self.handles[identifier] = handle
        self.state.sessions[identifier] = record
        return handle

    async def send(self, handle: SessionHandle, text: str, **_kwargs: object) -> dict[str, Any]:
        if handle.record.role is SessionRole.PLANNER:
            self.planner_prompts.append(text)
            self.active_planners += 1
            self.max_active_planners = max(self.max_active_planners, self.active_planners)
            if self.active_planners == 2:
                self.two_planners.set()
            await self.release.wait()
            self.active_planners -= 1
            if self.planner_failures:
                self.planner_failures -= 1
                raise RuntimeError("temporary planner outage")
            payload = '{"tasks":[{"title":"implementation","brief":"implement it"}]}'
        else:
            self.manager_responded.set()
            payload = '{"action":"queue","target_task_ids":[],"reason":"safe"}'
        return {"parts": [{"type": "text", "text": payload}]}

    async def stop(self, record_id: str) -> None:
        self.handles.pop(record_id, None)


def make_manager(tmp_path: Path, registry: PlannerRegistry, max_workers: int = 2) -> ProjectManager:
    return ProjectManager(
        ProjectConfig("alpha", tmp_path, max_workers=max_workers),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=True),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(4),
    )


@pytest.mark.asyncio
async def test_task_planners_overlap_without_blocking_project_manager(tmp_path: Path) -> None:
    registry = PlannerRegistry()
    manager = make_manager(tmp_path, registry)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    first = Task.create("First task")
    second = Task.create("Second task")
    backlog.add(first)
    backlog.add(second)

    await asyncio.gather(
        manager.start_planning(first, backlog),
        manager.start_planning(second, backlog),
    )
    await asyncio.wait_for(registry.two_planners.wait(), 1)

    decision = await asyncio.wait_for(manager.schedule(second, [first]), 1)

    assert decision.action is ScheduleAction.QUEUE
    assert registry.manager_responded.is_set()
    assert registry.max_active_planners == 2
    assert registry.planner_policies == ["deny", "deny"]
    prompts = "\n".join(registry.planner_prompts)
    assert "First task" in prompts
    assert "Second task" in prompts

    registry.release.set()
    await asyncio.gather(*list(manager._planning_tasks.values()))
    assert manager.plan_ready(first)
    assert manager.plan_ready(second)


@pytest.mark.asyncio
async def test_new_feedback_invalidates_a_ready_plan(tmp_path: Path) -> None:
    registry = PlannerRegistry()
    registry.release.set()
    manager = make_manager(tmp_path, registry)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Initial task")
    backlog.add(task)

    await manager.start_planning(task, backlog)
    await asyncio.gather(*list(manager._planning_tasks.values()))
    first_record = registry.state.planning_record("alpha", task.id)
    assert first_record is not None
    first_revision = first_record.revision

    backlog.add_feedback(task.id, "Include the migration path")
    revised = backlog.get(task.id)
    await manager.start_planning(revised, backlog)
    await asyncio.gather(*list(manager._planning_tasks.values()))

    second_record = registry.state.planning_record("alpha", task.id)
    assert second_record is not None
    assert second_record.status is PlanningStatus.READY
    assert second_record.revision != first_revision
    assert len(registry.planner_prompts) == 2
    assert "Include the migration path" in registry.planner_prompts[-1]


@pytest.mark.asyncio
async def test_failed_planning_is_retried_and_can_recover(tmp_path: Path) -> None:
    registry = PlannerRegistry()
    registry.release.set()
    registry.planner_failures = 1
    manager = make_manager(tmp_path, registry)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Retry planning")
    backlog.add(task)

    await manager.start_planning(task, backlog)
    await asyncio.gather(*list(manager._planning_tasks.values()))
    failed = registry.state.planning_record("alpha", task.id)
    assert failed is not None
    assert failed.status is PlanningStatus.FAILED
    assert failed.retry_at is not None

    failed.retry_at = "2000-01-01T00:00:00+00:00"
    await manager.start_planning(task, backlog)
    await asyncio.gather(*list(manager._planning_tasks.values()))

    assert manager.plan_ready(task)
    recovered = registry.state.planning_record("alpha", task.id)
    assert recovered is not None
    assert recovered.attempts == 2


@pytest.mark.asyncio
async def test_planner_pool_is_bounded_independently_from_worker_pool(tmp_path: Path) -> None:
    registry = PlannerRegistry()
    manager = make_manager(tmp_path, registry, max_workers=1)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    first = Task.create("First task")
    second = Task.create("Second task")
    backlog.add(first)
    backlog.add(second)

    await manager.start_planning(first, backlog)
    await manager.start_planning(second, backlog)
    await asyncio.sleep(0.05)

    assert registry.active_planners == 1
    assert registry.max_active_planners == 1

    registry.release.set()
    await asyncio.gather(*list(manager._planning_tasks.values()))
    assert manager.plan_ready(first)
    assert manager.plan_ready(second)


def test_planning_records_round_trip_through_runtime_state(tmp_path: Path) -> None:
    registry = PlannerRegistry()
    manager = make_manager(tmp_path, registry)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Persist plan")
    backlog.add(task)
    revision = manager._plan_revision(task)
    record = registry.state.planning.setdefault("alpha", {})
    record[task.id] = PlanningRecord(
        "alpha",
        task.id,
        revision,
        PlanningStatus.READY,
        ({"title": "work", "brief": "do work"},),
    )

    restored = RuntimeState.from_dict(registry.state.to_dict())

    restored_record = restored.planning_record("alpha", task.id)
    assert restored_record is not None
    assert restored_record.status is PlanningStatus.READY
    assert restored_record.briefs == ({"title": "work", "brief": "do work"},)


class PromptClient:
    def __init__(self) -> None:
        self.active = 0
        self.maximum = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def prompt(self, *_: object, **__: object) -> dict[str, object]:
        self.active += 1
        self.maximum = max(self.maximum, self.active)
        self.entered.set()
        await self.release.wait()
        self.active -= 1
        return {"parts": []}

    async def messages(self, *_: object, **__: object) -> list[dict[str, object]]:
        return []


@pytest.mark.asyncio
async def test_session_registry_keeps_each_session_single_flight() -> None:
    state = RuntimeState()
    registry = SessionRegistry("opencode", state, lambda: None)
    record = SessionRecord(
        "manager-1",
        SessionRole.MANAGER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        session_id="session-1",
    )
    client = PromptClient()
    handle = SessionHandle(record, client, "system")  # type: ignore[arg-type]

    first = asyncio.create_task(registry.send(handle, "one"))
    await client.entered.wait()
    second = asyncio.create_task(registry.send(handle, "two"))
    await asyncio.sleep(0.05)

    assert client.active == 1
    assert client.maximum == 1

    client.release.set()
    await asyncio.gather(first, second)
    assert client.maximum == 1


@pytest.mark.asyncio
async def test_restored_project_keeps_only_one_live_manager(tmp_path: Path) -> None:
    registry = PlannerRegistry()
    project = ProjectConfig("alpha", tmp_path)
    first = await registry.start(SessionRole.MANAGER, "alpha", tmp_path, "manager")
    second = await registry.start(SessionRole.MANAGER, "alpha", tmp_path, "manager")
    pool = ManagerPool(
        (project,),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=True),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        2,
    )

    await pool.bind_restored()

    live = [
        handle for handle in registry.handles.values() if handle.record.role is SessionRole.MANAGER
    ]
    assert live == [first]
    assert pool.get("alpha").manager is first
    assert second.record.id not in registry.state.sessions
