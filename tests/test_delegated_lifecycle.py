from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from master.config import ProjectConfig
from master.core.models import RuntimeState, SessionRecord, SessionRole, SessionStatus
from master.core.queue import NotificationBus
from master.harness.acp import OpenCodeClient
from master.harness.manager import ProjectManager
from master.harness.session import SessionHandle
from master.harness.worktree import WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import Backlog
from master.tracking.tasks import Task, TaskState


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    return repo


class DelegatedLifecycleRegistry:
    def __init__(self, review_outcomes: list[str]) -> None:
        self.state = RuntimeState()
        self.handles: dict[str, SessionHandle] = {}
        self.review_outcomes = review_outcomes
        self.roles: list[SessionRole] = []
        self.prompts: list[tuple[SessionRole, str]] = []
        self.merge_commands: list[tuple[str, ...]] = []
        self.worker_turns = 0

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
        **_kwargs: object,
    ) -> SessionHandle:
        identifier = f"{role.value}-{len(self.roles)}"
        self.roles.append(role)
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
        role = handle.record.role
        self.prompts.append((role, text))
        if role is SessionRole.PLANNER:
            payload = '{"tasks":[{"title":"change","brief":"make the change"}]}'
        elif role is SessionRole.WORKER:
            self.worker_turns += 1
            assert handle.record.cwd is not None
            path = Path(handle.record.cwd) / f"worker-{self.worker_turns}.txt"
            path.write_text(f"turn {self.worker_turns}\n", encoding="utf-8")
            git(path.parent, "add", path.name)
            git(path.parent, "commit", "-m", f"worker turn {self.worker_turns}")
            payload = "implemented and committed"
        elif role is SessionRole.REVIEWER:
            payload = self.review_outcomes.pop(0)
        elif role is SessionRole.INTEGRATOR:
            payload = '{"completed":true,"notification":"integrated"}'
        else:
            raise AssertionError("managers must not review or merge worker work")
        return {"parts": [{"type": "text", "text": payload}]}

    async def stop(self, record_id: str) -> None:
        self.handles.pop(record_id, None)
        if record_id in self.state.sessions:
            self.state.sessions[record_id].status = SessionStatus.STOPPED


def make_manager(
    tmp_path: Path, repo: Path, registry: DelegatedLifecycleRegistry
) -> ProjectManager:
    return ProjectManager(
        ProjectConfig("alpha", repo),
        registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees"),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )


@pytest.mark.asyncio
async def test_approved_review_dispatches_fast_forward_integration(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Delegated integration")
    backlog.add(task)
    registry = DelegatedLifecycleRegistry(['{"approved":true,"notification":"approved"}'])
    manager = make_manager(tmp_path, repo, registry)

    await manager.execute(task, backlog)
    await manager.await_reviews()

    assert backlog.get(task.id).state is TaskState.DONE
    assert SessionRole.REVIEWER in registry.roles
    assert SessionRole.INTEGRATOR in registry.roles
    assert SessionRole.MANAGER not in registry.roles
    reviewer_prompt = next(prompt for role, prompt in registry.prompts if role is SessionRole.REVIEWER)
    assert "worker-1.txt" in reviewer_prompt
    assert (repo / "worker-1.txt").read_text(encoding="utf-8") == "turn 1\n"


@pytest.mark.asyncio
async def test_requested_revisions_return_work_to_worker_without_integration(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Revise delegated work")
    backlog.add(task)
    registry = DelegatedLifecycleRegistry(
        [
            '{"approved":false,"findings":"add the missing test"}',
            '{"approved":true,"notification":"approved after revision"}',
        ]
    )
    manager = make_manager(tmp_path, repo, registry)

    await manager.execute(task, backlog)
    await manager.await_reviews()

    assert registry.worker_turns >= 2
    assert backlog.get(task.id).state is TaskState.DONE
    assert registry.roles.count(SessionRole.REVIEWER) == 2
    assert registry.roles.count(SessionRole.INTEGRATOR) == 1
    assert any(
        "add the missing test" in prompt
        for role, prompt in registry.prompts
        if role is SessionRole.WORKER
    )
    assert SessionRole.MANAGER not in registry.roles


@pytest.mark.asyncio
async def test_rebase_failure_blocks_review_and_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Rebase conflict")
    backlog.add(task)
    registry = DelegatedLifecycleRegistry(['{"approved":true}'])
    manager = make_manager(tmp_path, repo, registry)

    async def fail_rebase(*_args: object) -> None:
        raise RuntimeError("rebase conflict")

    monkeypatch.setattr(manager.worktrees, "rebase", fail_rebase)
    original_prepare = manager._prepare_worker_artifacts

    async def advance_base_then_prepare(*args: object) -> None:
        (repo / "base.txt").write_text("advance\n", encoding="utf-8")
        git(repo, "add", "base.txt")
        git(repo, "commit", "-m", "advance base")
        await original_prepare(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(manager, "_prepare_worker_artifacts", advance_base_then_prepare)

    await manager.execute(task, backlog)
    await manager.await_reviews()

    assert SessionRole.REVIEWER not in registry.roles
    assert SessionRole.INTEGRATOR not in registry.roles
    assert SessionRole.MANAGER not in registry.roles


@pytest.mark.asyncio
async def test_base_advance_after_approval_requires_rebase_and_renewed_review(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Renew review after base advance")
    backlog.add(task)
    registry = DelegatedLifecycleRegistry(
        [
            '{"approved":true,"notification":"first approval"}',
            '{"approved":true,"notification":"renewed approval"}',
        ]
    )
    manager = make_manager(tmp_path, repo, registry)

    original_send = registry.send

    async def advance_after_approval(
        handle: SessionHandle, text: str, **kwargs: object
    ) -> dict[str, Any]:
        response = await original_send(handle, text, **kwargs)
        if (
            handle.record.role is SessionRole.REVIEWER
            and len([role for role, _ in registry.prompts if role is SessionRole.REVIEWER]) == 1
        ):
            (repo / "base.txt").write_text("advance\n", encoding="utf-8")
            git(repo, "add", "base.txt")
            git(repo, "commit", "-m", "advance after approval")
        return response

    registry.send = advance_after_approval  # type: ignore[method-assign]

    await manager.execute(task, backlog)
    await manager.await_reviews()

    reviewer_prompts = [prompt for role, prompt in registry.prompts if role is SessionRole.REVIEWER]
    assert len(reviewer_prompts) == 2
    assert backlog.get(task.id).state is TaskState.DONE
    assert SessionRole.MANAGER not in registry.roles


@pytest.mark.asyncio
async def test_failed_review_revision_retains_artifacts(tmp_path: Path) -> None:
    """When revision fails, artifacts must transition to retained so they can be recovered."""
    repo = make_repo(tmp_path)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Revision will fail")
    backlog.add(task)
    registry = DelegatedLifecycleRegistry(
        ['{"approved":false,"findings":"needs work"}']
    )
    manager = make_manager(tmp_path, repo, registry)

    original_send = registry.send

    async def stop_worker_before_revision(
        handle: SessionHandle, text: str, **kwargs: object
    ) -> dict[str, Any]:
        response = await original_send(handle, text, **kwargs)
        if handle.record.role is SessionRole.REVIEWER:
            for rid, h in list(registry.handles.items()):
                if h.record.role is SessionRole.WORKER:
                    await registry.stop(rid)
        return response

    registry.send = stop_worker_before_revision  # type: ignore[method-assign]

    await manager.execute(task, backlog)
    await manager.await_reviews()

    artifacts = [
        a
        for a in registry.state.worker_artifacts.values()
        if a.task_id == task.id
    ]
    assert len(artifacts) == 1
    assert artifacts[0].status.value == "retained"
    assert artifacts[0].error == "task failed before integration"


@pytest.mark.asyncio
async def test_execute_returns_before_review_completes(tmp_path: Path) -> None:
    """execute() must not block on the reviewer — it fires review in background."""
    repo = make_repo(tmp_path)
    backlog = Backlog(tmp_path / "backlog.md", "alpha")
    task = Task.create("Non-blocking review")
    backlog.add(task)
    registry = DelegatedLifecycleRegistry(['{"approved":true}'])
    manager = make_manager(tmp_path, repo, registry)

    await manager.execute(task, backlog)

    assert backlog.get(task.id).state is TaskState.STARTED
    assert SessionRole.REVIEWER not in registry.roles
    assert manager._review_tasks

    await manager.await_reviews()

    assert backlog.get(task.id).state is TaskState.DONE
    assert SessionRole.REVIEWER in registry.roles
