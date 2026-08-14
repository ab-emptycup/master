from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from master.config import ProjectConfig
from master.core.models import (
    NotificationLevel,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
)
from master.core.queue import NotificationBus
from master.harness.acp import OpenCodeClient
from master.harness.manager import ProjectManager, ScheduleAction, WorkerBrief
from master.harness.session import SessionHandle
from master.harness.worktree import PartialStashError, Worktree, WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import Backlog
from master.tracking.tasks import FeedbackStatus, Task, TaskSource, TaskState


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.mark.asyncio
async def test_worktree_manager_creates_isolated_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    manager = WorktreeManager(tmp_path / "worktrees")

    worktree = await manager.create("alpha", repo, "task-1", 1)

    assert worktree.path.is_dir()
    assert worktree.branch.startswith("master/task-1/1-")
    await manager.remove(repo, worktree)
    assert not worktree.path.exists()
    branches = subprocess.run(
        ["git", "branch", "--list", worktree.branch],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    assert not branches.stdout.strip()


@pytest.mark.asyncio
async def test_worktree_manager_cleans_branch_without_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    git(repo, "branch", "retained")

    await WorktreeManager(tmp_path / "worktrees").remove(repo, Worktree(repo, "retained"))

    branches = subprocess.run(
        ["git", "branch", "--list", "retained"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    assert not branches.stdout.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_goals", [False, True])
async def test_worktree_manager_stashes_dirty_base(tmp_path: Path, ignore_goals: bool) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    goal = repo / ".opencode" / "goals" / "active.json"
    goal.parent.mkdir(parents=True)
    goal.write_text("{}\n", encoding="utf-8")
    if ignore_goals:
        (repo / ".gitignore").write_text(".opencode/goals/\n", encoding="utf-8")
    manager = WorktreeManager(tmp_path / "worktrees")

    stashes = await manager.stash_dirty(repo, "task-1")

    assert stashes.keys() == {repo}
    assert (repo / "README.md").read_text(encoding="utf-8") == "base\n"
    assert not (repo / "untracked.txt").exists()
    assert goal.exists()
    assert await manager.can_isolate(repo)
    stash_list = subprocess.run(
        ["git", "stash", "list"], cwd=repo, check=True, capture_output=True, text=True
    )
    assert "master auto-stash before task-1" in stash_list.stdout


@pytest.mark.asyncio
async def test_worktree_manager_stashes_dirty_submodule(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init")
    git(source, "config", "user.email", "test@example.com")
    git(source, "config", "user.name", "Test")
    (source / "module.txt").write_text("base\n", encoding="utf-8")
    git(source, "add", "module.txt")
    git(source, "commit", "-m", "base")

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "vendor/sub")
    git(repo, "commit", "-am", "add submodule")
    module = repo / "vendor" / "sub"
    (module / "module.txt").write_text("dirty\n", encoding="utf-8")
    manager = WorktreeManager(tmp_path / "worktrees")

    stashes = await manager.stash_dirty(repo, "task-1")

    assert stashes.keys() == {module}
    assert (module / "module.txt").read_text(encoding="utf-8") == "base\n"
    assert await manager.can_isolate(repo)


def test_manager_parses_structured_plan_and_outcome() -> None:
    task = Task.create("Feature", "Details")
    plan = ProjectManager._parse_plan(
        '```json\n{"tasks":['
        '{"title":"A","brief":"Do A"},{"title":"B","brief":"Do B"},'
        '{"title":"C","brief":"Do C"},{"title":"D","brief":"Do D"},'
        '{"title":"E","brief":"Do E"}]}\n```',
        task,
    )

    assert [item.title for item in plan] == ["A", "B", "C", "D"]
    assert ProjectManager._parse_outcome('{"completed":true,"notification":"done"}')["completed"]


def test_manager_validates_scheduling_decisions() -> None:
    parallel = ProjectManager._parse_schedule(
        '{"action":"parallel","target_task_ids":[],"reason":"independent"}',
        {"active-1"},
    )
    interrupt = ProjectManager._parse_schedule(
        '{"action":"interrupt","target_task_ids":["active-1","unknown"]}',
        {"active-1"},
    )
    invalid = ProjectManager._parse_schedule(
        '{"action":"interrupt","target_task_ids":["unknown"]}', {"active-1"}
    )

    assert parallel.action is ScheduleAction.PARALLEL
    assert parallel.target_task_ids == ()
    assert interrupt.action is ScheduleAction.INTERRUPT
    assert interrupt.target_task_ids == ("active-1",)
    assert invalid.action is ScheduleAction.QUEUE


def test_manager_falls_back_to_single_worker_for_invalid_plan() -> None:
    task = Task.create("Feature", "Details")

    plan = ProjectManager._parse_plan("not json", task)

    assert len(plan) == 1
    assert plan[0].brief == "Details"


class FakeRegistry:
    def __init__(self) -> None:
        self.state = RuntimeState()
        self.handles: dict[str, SessionHandle] = {}
        self.manager_calls = 0
        self.start_calls = 0
        self.stopped: list[str] = []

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
        allow_tools: bool = True,
    ) -> SessionHandle:
        self.start_calls += 1
        identifier = f"{role.value}-{self.start_calls - 1}"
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

    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        if handle.record.role is SessionRole.WORKER:
            payload = "implemented and tested"
        elif handle.record.role is SessionRole.PLANNER:
            payload = '{"tasks":[{"title":"implementation","brief":"implement it"}]}'
        else:
            payload = (
                '{"completed":true,"needs_input":false,"notification":"integrated and verified"}'
            )
        return {"parts": [{"type": "text", "text": payload}]}

    async def stop(self, record_id: str) -> None:
        self.stopped.append(record_id)
        self.handles.pop(record_id, None)


class ConcurrentRegistry(FakeRegistry):
    def __init__(self) -> None:
        super().__init__()
        self.worker_calls = 0
        self.workers_running = asyncio.Event()

    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        if handle.record.role is SessionRole.WORKER:
            self.worker_calls += 1
            if self.worker_calls == 2:
                self.workers_running.set()
            await self.workers_running.wait()
            payload = "implemented and tested"
        elif handle.record.role is SessionRole.PLANNER:
            payload = '{"tasks":[{"title":"implementation","brief":"implement it"}]}'
        else:
            payload = '{"completed":true,"needs_input":false,"notification":"integrated"}'
        return {"parts": [{"type": "text", "text": payload}]}


class SerialRegistry(FakeRegistry):
    def __init__(self) -> None:
        super().__init__()
        self.active_workers = 0
        self.max_active_workers = 0

    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        if handle.record.role is SessionRole.WORKER:
            self.active_workers += 1
            self.max_active_workers = max(self.max_active_workers, self.active_workers)
            await asyncio.sleep(0.02)
            self.active_workers -= 1
            payload = "implemented and tested"
        elif handle.record.role is SessionRole.PLANNER:
            payload = '{"tasks":[{"title":"implementation","brief":"implement it"}]}'
        else:
            payload = '{"completed":true,"needs_input":false,"notification":"integrated"}'
        return {"parts": [{"type": "text", "text": payload}]}


class BoundedWorkerRegistry(FakeRegistry):
    def __init__(self) -> None:
        super().__init__()
        self.active_workers = 0
        self.max_active_workers = 0
        self.four_workers = asyncio.Event()
        self.release = asyncio.Event()

    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        self.active_workers += 1
        self.max_active_workers = max(self.max_active_workers, self.active_workers)
        handle.record.status = SessionStatus.BUSY
        if self.active_workers == 4:
            self.four_workers.set()
        try:
            await self.release.wait()
            if handle.record.id == "worker-1":
                raise RuntimeError("worker failed")
            handle.record.status = SessionStatus.IDLE
            return {"parts": [{"type": "text", "text": "implemented and tested"}]}
        finally:
            self.active_workers -= 1

    async def stop(self, record_id: str) -> None:
        await super().stop(record_id)
        self.state.sessions[record_id].status = SessionStatus.STOPPED


class FakeIsolatedWorktrees:
    enabled = True

    def __init__(self, root: Path) -> None:
        self.root = root

    async def stash_dirty(self, _: Path, __: str) -> dict[Path, str]:
        return {}

    async def can_isolate(self, _: Path) -> bool:
        return True

    async def create(self, _: str, __: Path, task_id: str, index: int) -> Worktree:
        return Worktree(self.root / task_id / str(index), f"task/{task_id}/{index}")

    async def remove(self, _: Path, __: Worktree) -> None:
        pass


class EscalatingRegistry(FakeRegistry):
    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        if handle.record.role is SessionRole.WORKER:
            payload = (
                "implemented and tested"
                if "User answer" in text
                else '{"status":"needs_manager","question":"Which database?"}'
            )
        elif handle.record.role is SessionRole.PLANNER:
            payload = '{"tasks":[{"title":"implementation","brief":"implement it"}]}'
        elif "needs guidance" in text:
            payload = (
                '{"needs_input":true,"guidance":"",'
                '"notification":"Which database should the worker use?"}'
            )
        else:
            payload = (
                '{"completed":true,"needs_input":false,"notification":"integrated and verified"}'
            )
        return {"parts": [{"type": "text", "text": payload}]}


class MultiEscalatingRegistry(FakeRegistry):
    def __init__(self) -> None:
        super().__init__()
        self.review_request = ""

    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        if handle.record.role is SessionRole.WORKER:
            if "User answer" in text or handle.record.id == "worker-1":
                payload = "implemented and tested"
            else:
                payload = '{"status":"needs_manager","question":"Which database?"}'
        elif handle.record.role is SessionRole.PLANNER:
            payload = (
                '{"tasks":[{"title":"first","brief":"first change"},'
                '{"title":"second","brief":"second change"}]}'
            )
        elif "needs guidance" in text:
            payload = '{"needs_input":true,"notification":"Which database?"}'
        else:
            self.review_request = text
            payload = '{"completed":true,"needs_input":false,"notification":"integrated"}'
        return {"parts": [{"type": "text", "text": payload}]}


class DiscoveredTaskRegistry(FakeRegistry):
    def __init__(self, payload: str) -> None:
        super().__init__()
        self.payload = payload

    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        return {"parts": [{"type": "text", "text": self.payload}]}


class PlanningFailureRegistry(FakeRegistry):
    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        if handle.record.role is SessionRole.PLANNER:
            raise RuntimeError("planning failed")
        return await super().send(handle, text)


class ExecutionFailureRegistry(FakeRegistry):
    async def send(self, handle: SessionHandle, text: str) -> dict[str, Any]:
        if handle.record.role is SessionRole.MANAGER and "Review the workers" in text:
            payload = '{"completed":false,"notification":"verification failed"}'
            return {"parts": [{"type": "text", "text": payload}]}
        return await super().send(handle, text)


@pytest.mark.asyncio
async def test_project_manager_executes_task_end_to_end(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature")
    backlog.add(task)
    registry = FakeRegistry()
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    await manager.execute(task, backlog)

    assert backlog.get(task.id).state is TaskState.DONE
    assert registry.state.active_tasks == {}
    assert any(item.message == "integrated and verified" for item in notifications.history)
    assert any(record_id.startswith("worker") for record_id in registry.stopped)


@pytest.mark.asyncio
async def test_project_manager_runs_independent_tasks_concurrently(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    first = Task.create("Implement first feature")
    second = Task.create("Implement second feature")
    backlog.add(first)
    backlog.add(second)
    registry = ConcurrentRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path, max_workers=2),
        registry,  # type: ignore[arg-type]
        FakeIsolatedWorktrees(tmp_path / "worktrees"),  # type: ignore[arg-type]
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )

    await asyncio.wait_for(
        asyncio.gather(manager.execute(first, backlog), manager.execute(second, backlog)), 2
    )

    assert registry.worker_calls == 2
    assert backlog.get(first.id).state is TaskState.DONE
    assert backlog.get(second.id).state is TaskState.DONE
    assert registry.state.active_tasks == {}


@pytest.mark.asyncio
async def test_project_worker_pool_allows_four_and_queues_fifth(tmp_path: Path) -> None:
    registry = BoundedWorkerRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path, max_workers=4),
        registry,  # type: ignore[arg-type]
        FakeIsolatedWorktrees(tmp_path / "worktrees"),  # type: ignore[arg-type]
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(10),
    )
    task = Task.create("Implement independent changes")
    executions = [
        asyncio.create_task(manager._run_worker(task, WorkerBrief(str(index), "work"), index))
        for index in range(1, 6)
    ]

    await asyncio.wait_for(registry.four_workers.wait(), 1)
    await asyncio.sleep(0)

    assert registry.max_active_workers == 4
    assert registry.start_calls == 4
    assert len(registry.handles) == 4
    assert all(record.status is SessionStatus.BUSY for record in registry.state.sessions.values())

    registry.release.set()
    results = await asyncio.wait_for(asyncio.gather(*executions), 1)

    assert registry.start_calls == 5
    assert registry.max_active_workers == 4
    assert sum(result.error is not None for result in results) == 1
    assert len(registry.stopped) == 5
    assert all(
        record.status is SessionStatus.STOPPED for record in registry.state.sessions.values()
    )


@pytest.mark.asyncio
async def test_project_manager_serializes_tasks_without_worktrees(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    first = Task.create("Implement first feature")
    second = Task.create("Implement second feature")
    backlog.add(first)
    backlog.add(second)
    registry = SerialRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path, max_workers=2),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )

    await asyncio.gather(manager.execute(first, backlog), manager.execute(second, backlog))

    assert registry.max_active_workers == 1


@pytest.mark.asyncio
async def test_project_manager_forwards_persisted_feedback_to_worker(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature").add_feedback(
        "Keep the status compact", FeedbackStatus.MANAGER
    )
    backlog.add(task)
    registry = FakeRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )

    await manager.execute(task, backlog)

    restored = backlog.get(task.id)
    assert restored.feedback[0].status is FeedbackStatus.WORKER


@pytest.mark.asyncio
async def test_dirty_base_is_stashed_before_isolated_worker(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature")
    backlog.add(task)
    registry = FakeRegistry()
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    manager = ProjectManager(
        ProjectConfig("alpha", repo),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees"),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    await manager.execute(task, backlog)

    assert backlog.get(task.id).state is TaskState.DONE
    assert any(record.role is SessionRole.WORKER for record in registry.state.sessions.values())
    warning = next(item for item in notifications.history if "stashed dirty base" in item.message)
    assert warning.level is NotificationLevel.WARNING
    assert "git stash apply" in warning.message
    assert (repo / "README.md").read_text(encoding="utf-8") == "base\n"


@pytest.mark.asyncio
async def test_partial_stash_is_reported_before_task_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature")
    backlog.add(task)
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    worktrees = WorktreeManager(tmp_path / "worktrees")

    async def fail_after_stash(_: Path, __: str) -> dict[Path, str]:
        raise PartialStashError("second repository failed", {repo: "abc1234"})

    monkeypatch.setattr(worktrees, "stash_dirty", fail_after_stash)
    manager = ProjectManager(
        ProjectConfig("alpha", repo),
        FakeRegistry(),  # type: ignore[arg-type]
        worktrees,
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    await manager.execute(task, backlog)

    with pytest.raises(KeyError):
        backlog.get(task.id)
    warning = next(item for item in notifications.history if "stashed dirty base" in item.message)
    assert warning.level is NotificationLevel.WARNING
    assert ".@abc1234" in warning.message
    assert notifications.history[-1].level is NotificationLevel.ERROR


@pytest.mark.asyncio
async def test_cancelled_stash_is_reported_before_task_returns_to_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature")
    backlog.add(task)
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    worktrees = WorktreeManager(tmp_path / "worktrees")
    stashing = asyncio.Event()
    finish_stash = asyncio.Event()

    async def delayed_stash(_: Path, __: str) -> dict[Path, str]:
        stashing.set()
        await finish_stash.wait()
        return {repo: "abc1234"}

    monkeypatch.setattr(worktrees, "stash_dirty", delayed_stash)
    manager = ProjectManager(
        ProjectConfig("alpha", repo),
        FakeRegistry(),  # type: ignore[arg-type]
        worktrees,
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )
    execution = asyncio.create_task(manager.execute(task, backlog))
    await stashing.wait()

    execution.cancel()
    finish_stash.set()
    with pytest.raises(asyncio.CancelledError):
        await execution

    assert backlog.get(task.id).state is TaskState.QUEUED
    warning = next(item for item in notifications.history if "stashed dirty base" in item.message)
    assert warning.level is NotificationLevel.WARNING
    assert ".@abc1234" in warning.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("registry_type", "failure_message"),
    [
        (PlanningFailureRegistry, "planning failed"),
        (ExecutionFailureRegistry, "verification failed"),
    ],
)
async def test_project_manager_removes_failed_tasks(
    tmp_path: Path,
    registry_type: type[FakeRegistry],
    failure_message: str,
) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature", source=TaskSource.MANAGER)
    backlog.add(task)
    registry = registry_type()
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    await manager.execute(task, backlog)

    assert backlog.load() == []
    assert registry.state.active_tasks == {}
    assert registry.state.waiting_tasks == {}
    assert any(failure_message in item.message for item in notifications.history)


def test_worker_prompt_formats_json_schema(tmp_path: Path) -> None:
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        FakeRegistry(),  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )

    prompt = manager.system_prompt(SessionRole.WORKER)

    assert '{"status":"needs_manager"' in prompt


@pytest.mark.asyncio
async def test_manager_start_is_serialized(tmp_path: Path) -> None:
    registry = FakeRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )

    first, second = await asyncio.gather(manager.ensure_manager(), manager.ensure_manager())

    assert first is second
    assert registry.start_calls == 1


@pytest.mark.asyncio
async def test_worker_escalation_waits_and_resumes_same_session(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature")
    backlog.add(task)
    registry = EscalatingRegistry()
    waiting_snapshots: list[dict[str, list[str]]] = []

    def capture(notification: object) -> None:
        if getattr(notification, "needs_input", False):
            waiting_snapshots.append(dict(registry.state.waiting_tasks))

    notifications = NotificationBus(tmp_path / "notifications.jsonl", on_change=capture)
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    await manager.execute(task, backlog)

    worker_id = next(key for key in registry.handles if key.startswith("worker"))
    assert backlog.get(task.id).state is TaskState.STARTED
    assert registry.state.waiting_tasks == {"alpha": [task.id]}
    assert notifications.pending[0].message == "Which database should the worker use?"
    assert waiting_snapshots == [{"alpha": [task.id]}]
    assert worker_id not in registry.stopped

    await manager.resume_waiting("Use SQLite", backlog.get(task.id), backlog)

    assert backlog.get(task.id).state is TaskState.DONE
    assert registry.state.waiting_tasks == {}
    assert worker_id in registry.stopped


@pytest.mark.asyncio
async def test_multi_worker_resume_includes_completed_sibling_branch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Implement feature")
    backlog.add(task)
    registry = MultiEscalatingRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", repo),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees"),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )

    await manager.execute(task, backlog)
    branches = {
        record.branch
        for record in registry.state.sessions.values()
        if record.role is SessionRole.WORKER
    }
    await manager.resume_waiting("Use SQLite", backlog.get(task.id), backlog)

    assert backlog.get(task.id).state is TaskState.DONE
    assert len(branches) == 2
    assert all(branch in registry.review_request for branch in branches if branch)


@pytest.mark.asyncio
async def test_project_manager_records_discovered_work(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    registry = FakeRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )
    outcome = {
        "discovered_tasks": [
            {
                "title": "Investigate flaky test",
                "description": "Observed during verification",
                "kind": "investigation",
                "priority": 500,
            }
        ]
    }

    await manager._record_discovered(outcome, backlog)

    discovered = backlog.load()[0]
    assert discovered.source is TaskSource.MANAGER
    assert discovered.priority == 99


@pytest.mark.asyncio
async def test_project_manager_normalizes_discovered_task_labels(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        FakeRegistry(),  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )
    outcome = {
        "discovered_tasks": [
            {
                "title": "Submit voice segment as one message",
                "description": "Submit after five seconds of silence",
                "kind": "enhancement",
                "priority": "medium",
            }
        ]
    }

    created = await manager._record_discovered(outcome, backlog)

    assert len(created) == 1
    assert created[0].kind.value == "feature"
    assert created[0].priority == 50
    assert notifications.history[-1].message == (
        f"queued {created[0].id}: Submit voice segment as one message"
    )


@pytest.mark.asyncio
async def test_project_manager_accepts_implementation_task_kind(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        FakeRegistry(),  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )

    created = await manager._record_discovered(
        {"discovered_tasks": [{"title": "Change logs", "kind": "implementation"}]},
        backlog,
    )

    assert created[0].kind.value == "feature"


@pytest.mark.asyncio
async def test_project_manager_reports_rejected_discovered_task(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        FakeRegistry(),  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    created = await manager._record_discovered(
        {"discovered_tasks": [{"title": "Broken", "priority": "immediate"}]}, backlog
    )

    assert created == []
    assert backlog.load() == []
    assert notifications.history[-1].level.value == "error"
    assert "was not persisted" in notifications.history[-1].message


@pytest.mark.asyncio
async def test_forward_only_confirms_task_after_persistence(tmp_path: Path) -> None:
    payload = (
        '{"notification":"I am submitting it again.","needs_input":false,'
        '"target_task_id":null,"discovered_tasks":[{'
        '"title":"Submit voice segment as one message",'
        '"description":"Submit after five seconds of silence",'
        '"kind":"feature","priority":"medium"}]}'
    )
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        DiscoveredTaskRegistry(payload),  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    await manager.forward("did you succeed?", backlog)

    task = backlog.load()[0]
    assert notifications.history[-1].message == f"queued {task.id}: {task.title}"
    assert all("submitting" not in item.message for item in notifications.history)


@pytest.mark.asyncio
async def test_forward_corrects_false_persistence_claim(tmp_path: Path) -> None:
    payload = (
        '{"notification":"Yes, it was captured as a task.","needs_input":false,'
        '"target_task_id":null,"discovered_tasks":[]}'
    )
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    manager = ProjectManager(
        ProjectConfig("alpha", tmp_path),
        DiscoveredTaskRegistry(payload),  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees", enabled=False),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(2),
    )

    await manager.forward("was that captured?", backlog)

    assert backlog.load() == []
    assert notifications.history[-1].message == (
        "No task was persisted; the task queue is unchanged."
    )
    assert notifications.history[-1].use_theme_foreground is True
