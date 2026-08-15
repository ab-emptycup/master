from __future__ import annotations

import asyncio
import hashlib
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from master.config import MasterConfig, ProjectConfig
from master.core.loop import MasterApplication
from master.core.models import (
    InputSource,
    NotificationCategory,
    PendingInputStatus,
    PlanningRecord,
    PlanningStatus,
    RepositoryAction,
    RepositoryActionKind,
    RepositoryActionStatus,
    RepositoryGateStatus,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
    StashEntry,
    StashSet,
    StashSetStatus,
    TaskRef,
    WorkerArtifact,
    WorkerArtifactStatus,
    now_iso,
)
from master.core.queue import NotificationBus
from master.harness.acp import OpenCodeClient
from master.harness.manager import ProjectManager, WorkerBrief, WorkerResult
from master.harness.router import MasterDecision, MasterIntent, MasterRoute
from master.harness.session import SessionHandle
from master.harness.worktree import Worktree, WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import Task, TaskState


def git(repo: Path, *arguments: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    return repo


class SimulatedRepositoryCrash(BaseException):
    pass


class ArtifactRegistry:
    def __init__(self, expected_base: str | None = None) -> None:
        self.state = RuntimeState()
        self.handles: dict[str, SessionHandle] = {}
        self.expected_base = expected_base
        self.saw_persisted_artifact = False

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
        artifact_id: str | None = None,
        base_ref: str | None = None,
        base_sha: str | None = None,
    ) -> SessionHandle:
        if role is SessionRole.WORKER:
            artifact = self.state.worker_artifacts.get(artifact_id or "")
            assert artifact is not None
            assert artifact.session_record_id is None
            assert artifact.status is WorkerArtifactStatus.ACTIVE
            assert artifact.original_base_sha == self.expected_base == base_sha
            self.saw_persisted_artifact = True
        identifier = f"{role.value}-{len(self.state.sessions)}"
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
            artifact_id=artifact_id,
            base_ref=base_ref,
            base_sha=base_sha,
        )
        handle = SessionHandle(record, OpenCodeClient(record.url), system_prompt)
        self.state.sessions[identifier] = record
        self.handles[identifier] = handle
        return handle

    async def send(self, _: SessionHandle, __: str, **_kwargs: object) -> dict[str, Any]:
        return {"parts": [{"type": "text", "text": "implemented and committed"}]}

    async def stop(self, record_id: str) -> None:
        self.handles.pop(record_id, None)
        if record_id in self.state.sessions:
            self.state.sessions[record_id].status = SessionStatus.STOPPED


def make_manager(
    tmp_path: Path, repo: Path, registry: ArtifactRegistry | None = None
) -> tuple[ProjectManager, ArtifactRegistry]:
    current_registry = registry or ArtifactRegistry()
    manager = ProjectManager(
        ProjectConfig("alpha", repo),
        current_registry,  # type: ignore[arg-type]
        WorktreeManager(tmp_path / "worktrees"),
        PreferenceStore(tmp_path / "preferences"),
        NotificationBus(tmp_path / "notifications.jsonl"),
        asyncio.Semaphore(2),
    )
    return manager, current_registry


@pytest.mark.asyncio
async def test_worker_artifact_is_persisted_before_launch_from_exact_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = make_repo(tmp_path)
    base_sha = git(repo, "rev-parse", "HEAD")
    registry = ArtifactRegistry(base_sha)
    manager, _ = make_manager(tmp_path, repo, registry)
    task = Task.create("Implement durable worker artifacts")
    create = manager.worktrees.create

    async def create_after_artifact(*args: Any, **kwargs: Any) -> Worktree:
        planned = kwargs["planned"]
        artifact = next(iter(registry.state.worker_artifacts.values()))
        assert artifact.worktree_path == str(planned.path)
        assert artifact.branch == planned.branch
        return await create(*args, **kwargs)

    monkeypatch.setattr(manager.worktrees, "create", create_after_artifact)

    result = await manager._run_worker(task, WorkerBrief("worker", "implement"), 1)

    artifact = next(iter(registry.state.worker_artifacts.values()))
    assert result.error is None
    assert registry.saw_persisted_artifact
    assert artifact.original_base_sha == artifact.current_base_sha == base_sha
    assert git(Path(artifact.worktree_path), "rev-parse", "HEAD") == base_sha
    assert registry.state.sessions[artifact.session_record_id or ""].artifact_id == artifact.id


@pytest.mark.asyncio
async def test_base_advance_invalidates_ready_plan(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    task = Task.create("Plan against a stable base")
    base_ref, base_sha = await manager._resolve_base()
    registry.state.set_planning_record(
        PlanningRecord(
            "alpha",
            task.id,
            manager._plan_revision(task),
            PlanningStatus.READY,
            ({"title": "work", "brief": "do work"},),
            base_ref=base_ref,
            base_sha=base_sha,
        )
    )
    (repo / "base.txt").write_text("advance\n", encoding="utf-8")
    git(repo, "add", "base.txt")
    git(repo, "commit", "-m", "advance base")

    changed = await manager.refresh_plan_base(task)

    record = registry.state.planning_record("alpha", task.id)
    assert changed is True
    assert record is not None
    assert record.status is PlanningStatus.PENDING
    assert record.briefs == ()
    assert record.base_sha == git(repo, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_stale_worker_rebases_then_requires_ancestry_before_cleanup(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    base_ref, original_base = await manager._resolve_base()
    task = Task.create("Rebase worker")
    worktree = await manager.worktrees.create(
        "alpha", repo, task.id, 1, original_base
    )
    (worktree.path / "worker.txt").write_text("worker\n", encoding="utf-8")
    git(worktree.path, "add", "worker.txt")
    git(worktree.path, "commit", "-m", "worker change")
    worker_head = git(worktree.path, "rev-parse", "HEAD")
    (repo / "base.txt").write_text("new base\n", encoding="utf-8")
    git(repo, "add", "base.txt")
    git(repo, "commit", "-m", "advance base")
    latest_base = git(repo, "rev-parse", "HEAD")
    timestamp = now_iso()
    artifact = WorkerArtifact(
        "artifact-1",
        "alpha",
        task.id,
        None,
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(worktree.path),
        worktree.branch,
        base_ref,
        original_base,
        original_base,
        worker_head,
        WorkerArtifactStatus.AWAITING_REVIEW,
        "worker",
        None,
        timestamp,
        timestamp,
    )
    registry.state.worker_artifacts[artifact.id] = artifact
    result = WorkerResult(WorkerBrief("worker", "work"), worktree, "done")

    await manager._prepare_worker_artifacts(task, [result])

    assert artifact.current_base_sha == latest_base
    assert artifact.head_sha != worker_head
    assert git(repo, "merge-base", "--is-ancestor", latest_base, artifact.head_sha or "") == ""
    assert any(
        action.kind is RepositoryActionKind.REBASE
        and action.status is RepositoryActionStatus.SUCCEEDED
        for action in registry.state.repository_actions.values()
    )
    with pytest.raises(RuntimeError, match="integration verification failed"):
        await manager._verify_integrated_artifacts([result])

    git(repo, "merge", "--no-ff", "-m", "merge worker", worktree.branch)
    await manager._verify_integrated_artifacts([result])
    await manager._cleanup_artifact(artifact)

    assert artifact.status is WorkerArtifactStatus.CLEANED
    assert not worktree.path.exists()
    assert not git(repo, "branch", "--list", worktree.branch)


@pytest.mark.asyncio
async def test_fast_forward_rejects_worker_branch_changed_after_review(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    base_ref, base_sha = await manager._resolve_base()
    task = Task.create("Bind review to worker head")
    worktree = await manager.worktrees.create("alpha", repo, task.id, 1, base_sha)
    (worktree.path / "reviewed.txt").write_text("reviewed\n", encoding="utf-8")
    git(worktree.path, "add", "reviewed.txt")
    git(worktree.path, "commit", "-m", "reviewed change")
    reviewed_head = await manager.worktrees.head(worktree.path)
    timestamp = now_iso()
    artifact = WorkerArtifact(
        "artifact-reviewed",
        "alpha",
        task.id,
        None,
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(worktree.path),
        worktree.branch,
        base_ref,
        base_sha,
        base_sha,
        reviewed_head,
        WorkerArtifactStatus.AWAITING_REVIEW,
        "worker",
        None,
        timestamp,
        timestamp,
    )
    registry.state.worker_artifacts[artifact.id] = artifact
    (worktree.path / "unreviewed.txt").write_text("unreviewed\n", encoding="utf-8")
    git(worktree.path, "add", "unreviewed.txt")
    git(worktree.path, "commit", "-m", "unreviewed change")

    with pytest.raises(RuntimeError, match="worker branch changed after review"):
        await manager._fast_forward_artifacts([artifact])

    assert await manager.worktrees.resolve_ref(repo, base_ref) == base_sha


@pytest.mark.asyncio
async def test_failed_worker_rebase_is_retained_without_manager_review(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    base_ref, base_sha = await manager._resolve_base()
    worktree = await manager.worktrees.create("alpha", repo, "task-1", 1, base_sha)
    (worktree.path / "README.md").write_text("worker\n", encoding="utf-8")
    git(worktree.path, "add", "README.md")
    git(worktree.path, "commit", "-m", "worker change")
    (repo / "README.md").write_text("base advance\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base advance")
    latest_base = git(repo, "rev-parse", "HEAD")
    timestamp = now_iso()
    artifact = WorkerArtifact(
        "artifact-rebase-failure",
        "alpha",
        "task-1",
        None,
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(worktree.path),
        worktree.branch,
        base_ref,
        git(worktree.path, "rev-parse", "HEAD"),
        base_sha,
        base_sha,
        WorkerArtifactStatus.ACTIVE,
        "worker",
        None,
        timestamp,
        timestamp,
    )
    registry.state.worker_artifacts[artifact.id] = artifact
    with pytest.raises(RuntimeError, match="branch retained for resolution"):
        await manager._rebase_artifact(artifact, worktree, latest_base)

    assert artifact.status is WorkerArtifactStatus.CONFLICTED
    assert artifact.error
    assert worktree.path.is_dir()
    assert git(repo, "branch", "--list", worktree.branch)
    assert manager.manager is None
    action = next(iter(registry.state.repository_actions.values()))
    assert action.status is RepositoryActionStatus.WAITING_MANAGER


@pytest.mark.asyncio
async def test_recovery_creates_managed_worktree_without_using_base_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    base_ref, base_sha = await manager._resolve_base()
    worktree = await manager.worktrees.create("alpha", repo, "task-1", 1, base_sha)
    (worktree.path / "worker.txt").write_text("retained\n", encoding="utf-8")
    git(worktree.path, "add", "worker.txt")
    git(worktree.path, "commit", "-m", "retained worker")
    head = git(worktree.path, "rev-parse", "HEAD")
    git(repo, "worktree", "remove", str(worktree.path))
    timestamp = now_iso()
    artifact = WorkerArtifact(
        "artifact-recovery",
        "alpha",
        "task-1",
        "stopped-worker",
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(repo),
        worktree.branch,
        base_ref,
        base_sha,
        base_sha,
        head,
        WorkerArtifactStatus.RETAINED,
        "retained",
        None,
        timestamp,
        timestamp,
    )
    registry.state.worker_artifacts[artifact.id] = artifact
    registry.state.sessions["stopped-worker"] = SessionRecord(
        "stopped-worker",
        SessionRole.WORKER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.STOPPED,
        task_id=artifact.task_id,
        cwd=str(repo),
        branch=artifact.branch,
        artifact_id=artifact.id,
    )
    create_recovery = manager.worktrees.create_recovery

    async def create_recovery_under_lease(
        base_path: Path, artifact_id: str, branch: str
    ) -> Worktree:
        assert manager.repositories.local_lock(artifact.lock_id).locked()
        return await create_recovery(base_path, artifact_id, branch)

    monkeypatch.setattr(manager.worktrees, "create_recovery", create_recovery_under_lease)

    await manager.reconcile_worker_artifacts()

    recovered = Path(artifact.worktree_path)
    assert artifact.status is WorkerArtifactStatus.RETAINED
    assert recovered != repo
    assert recovered.is_relative_to(manager.worktrees.directory)
    assert (await manager.worktrees.validate(repo, Worktree(recovered, artifact.branch))).valid
    assert artifact.session_record_id is None
    assert "stopped-worker" not in registry.state.sessions

    await manager.reconcile_worker_artifacts()
    assert Path(artifact.worktree_path) == recovered


@pytest.mark.asyncio
async def test_recovery_recreates_missing_branch_from_owned_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    base_ref, base_sha = await manager._resolve_base()
    worktree = await manager.worktrees.create("alpha", repo, "task-1", 1, base_sha)
    (worktree.path / "worker.txt").write_text("retained\n", encoding="utf-8")
    git(worktree.path, "add", "worker.txt")
    git(worktree.path, "commit", "-m", "retained worker")
    head = git(worktree.path, "rev-parse", "HEAD")
    git(repo, "update-ref", "-d", f"refs/heads/{worktree.branch}")
    timestamp = now_iso()
    artifact = WorkerArtifact(
        "artifact-missing-branch",
        "alpha",
        "task-1",
        None,
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(worktree.path),
        worktree.branch,
        base_ref,
        base_sha,
        base_sha,
        head,
        WorkerArtifactStatus.RETAINED,
        "retained",
        None,
        timestamp,
        timestamp,
    )
    registry.state.worker_artifacts[artifact.id] = artifact

    await manager.reconcile_worker_artifacts()

    assert artifact.status is WorkerArtifactStatus.RETAINED
    assert Path(artifact.worktree_path) == worktree.path
    assert git(repo, "rev-parse", f"refs/heads/{worktree.branch}") == head


@pytest.mark.asyncio
async def test_terminal_task_retained_branch_is_reviewed_and_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    backlog = BacklogStore(tmp_path / "backlogs").for_project("alpha")
    task = Task.create("Recover terminal retained work")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    backlog.transition(task.id, TaskState.DONE)
    base_ref, base_sha = await manager._resolve_base()
    worktree = await manager.worktrees.create("alpha", repo, task.id, 1, base_sha)
    (worktree.path / "worker.txt").write_text("retained\n", encoding="utf-8")
    git(worktree.path, "add", "worker.txt")
    git(worktree.path, "commit", "-m", "retained worker")
    head = git(worktree.path, "rev-parse", "HEAD")
    timestamp = now_iso()
    artifact = WorkerArtifact(
        "artifact-terminal-review",
        "alpha",
        task.id,
        None,
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(worktree.path),
        worktree.branch,
        base_ref,
        base_sha,
        base_sha,
        head,
        WorkerArtifactStatus.RETAINED,
        "retained",
        None,
        timestamp,
        timestamp,
    )
    registry.state.worker_artifacts[artifact.id] = artifact

    async def integrate(
        _: Task, __: list[WorkerResult], review_context: str | None = None
    ) -> dict[str, object]:
        assert review_context and "Startup recovery" in review_context
        git(repo, "merge", "--no-ff", "-m", "integrate retained", worktree.branch)
        return {"completed": True, "notification": "integrated"}

    monkeypatch.setattr(manager, "_review_and_integrate", integrate)

    await manager.review_terminal_retained_artifacts(backlog)
    await manager.await_reviews()

    assert artifact.status is WorkerArtifactStatus.CLEANED
    assert not worktree.path.exists()
    assert not git(repo, "branch", "--list", worktree.branch)


@pytest.mark.asyncio
async def test_retained_branch_without_backlog_task_gets_synthetic_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    backlog = BacklogStore(tmp_path / "backlogs").for_project("alpha")
    base_ref, base_sha = await manager._resolve_base()
    worktree = await manager.worktrees.create("alpha", repo, "unknown", 1, base_sha)
    (worktree.path / "worker.txt").write_text("retained\n", encoding="utf-8")
    git(worktree.path, "add", "worker.txt")
    git(worktree.path, "commit", "-m", "retained worker")
    head = git(worktree.path, "rev-parse", "HEAD")
    timestamp = now_iso()
    registry.state.worker_artifacts["artifact-unknown"] = WorkerArtifact(
        "artifact-unknown",
        "alpha",
        "unknown",
        None,
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(worktree.path),
        worktree.branch,
        base_ref,
        base_sha,
        base_sha,
        head,
        WorkerArtifactStatus.RETAINED,
        "retained",
        None,
        timestamp,
        timestamp,
    )

    async def integrate(
        task: Task, _: list[WorkerResult], review_context: str | None = None
    ) -> dict[str, object]:
        assert task.id == "unknown"
        assert "Historical retained branch" in task.description
        git(repo, "merge", "--no-ff", "-m", "integrate retained", worktree.branch)
        return {"completed": True}

    monkeypatch.setattr(manager, "_review_and_integrate", integrate)

    await manager.review_terminal_retained_artifacts(backlog)
    await manager.await_reviews()

    artifact = registry.state.worker_artifacts["artifact-unknown"]
    assert artifact.status is WorkerArtifactStatus.CLEANED
    assert not worktree.path.exists()


@pytest.mark.asyncio
async def test_awaiting_review_artifact_recovered_on_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Orphaned awaiting_review artifacts are picked up by startup recovery."""
    repo = make_repo(tmp_path)
    manager, registry = make_manager(tmp_path, repo)
    backlog = BacklogStore(tmp_path / "backlogs").for_project("alpha")
    base_ref, base_sha = await manager._resolve_base()
    worktree = await manager.worktrees.create("alpha", repo, "orphaned", 1, base_sha)
    (worktree.path / "orphan.txt").write_text("orphaned\n", encoding="utf-8")
    git(worktree.path, "add", "orphan.txt")
    git(worktree.path, "commit", "-m", "orphaned worker")
    head = git(worktree.path, "rev-parse", "HEAD")
    timestamp = now_iso()
    registry.state.worker_artifacts["artifact-orphaned"] = WorkerArtifact(
        "artifact-orphaned",
        "alpha",
        "orphaned-task",
        None,
        manager.repository_identity.checkout_id,
        manager.repository_identity.lock_id,
        str(worktree.path),
        worktree.branch,
        base_ref,
        base_sha,
        base_sha,
        head,
        WorkerArtifactStatus.AWAITING_REVIEW,
        None,
        None,
        timestamp,
        timestamp,
    )

    async def integrate(
        task: Task, _: list[WorkerResult], review_context: str | None = None
    ) -> dict[str, object]:
        git(repo, "merge", "--no-ff", "-m", "integrate orphaned", worktree.branch)
        return {"completed": True}

    monkeypatch.setattr(manager, "_review_and_integrate", integrate)

    await manager.review_terminal_retained_artifacts(backlog)
    await manager.await_reviews()

    artifact = registry.state.worker_artifacts["artifact-orphaned"]
    assert artifact.status is WorkerArtifactStatus.CLEANED


def make_stashed_app(tmp_path: Path) -> tuple[MasterApplication, StashSet, Path]:
    repo = make_repo(tmp_path)
    task = Task.create("Use isolated changes")
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", repo),),
    )
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("alpha")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    backlog.transition(task.id, TaskState.DONE)
    (repo / "README.md").write_text("user changes\n", encoding="utf-8")
    pre_stash_status = subprocess.run(
        [
            "git",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout
    git(repo, "stash", "push", "--include-untracked", "-m", "master:test:0")
    oid = git(repo, "rev-parse", "refs/stash^{commit}")
    durable_ref = "refs/master/stashes/stash-test/0"
    git(repo, "update-ref", durable_ref, oid)
    timestamp = now_iso()
    stash_set = StashSet(
        "stash-test",
        "gate-test",
        str(repo.resolve()),
        (TaskRef("alpha", task.id),),
        StashSetStatus.STASHED,
        (
            StashEntry(
                str(repo),
                ".",
                oid,
                durable_ref,
                hashlib.sha256(pre_stash_status).hexdigest(),
                "stashed",
            ),
        ),
        None,
        timestamp,
        timestamp,
    )
    app.state.stash_sets[stash_set.id] = stash_set
    return app, stash_set, repo


@pytest.mark.asyncio
async def test_owned_stash_restore_and_keep_are_explicit_and_durable(tmp_path: Path) -> None:
    app, stash_set, repo = make_stashed_app(tmp_path)

    await app._refresh_stash_restorations()
    pending = app.state.pending_inputs[stash_set.pending_input_id or ""]
    await app._answer_pending_input(pending.id, "restore", "restore-effect")

    assert (repo / "README.md").read_text(encoding="utf-8") == "user changes\n"
    assert stash_set.status is StashSetStatus.RESTORED
    assert pending.status is PendingInputStatus.RESOLVED
    assert not git(repo, "show-ref", "--verify", stash_set.entries[0].durable_ref, check=False)
    assert any(
        action.id == "restore-effect"
        and action.kind is RepositoryActionKind.RESTORE_STASH
        and action.status is RepositoryActionStatus.SUCCEEDED
        for action in app.state.repository_actions.values()
    )

    kept_app, kept_set, kept_repo = make_stashed_app(tmp_path / "kept")
    await kept_app._refresh_stash_restorations()
    kept_pending = kept_app.state.pending_inputs[kept_set.pending_input_id or ""]
    await kept_app._answer_pending_input(kept_pending.id, "keep")

    assert kept_set.status is StashSetStatus.KEPT
    assert git(kept_repo, "show-ref", "--verify", kept_set.entries[0].durable_ref)
    await kept_app._refresh_stash_restorations()
    assert kept_pending.status is PendingInputStatus.RESOLVED


@pytest.mark.asyncio
async def test_stash_route_replay_reuses_repository_effect_action(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", repo),),
    )
    app = MasterApplication(config)
    task = Task.create("Run after owned changes are stashed")
    app.backlogs.for_project("alpha").add(task)
    (repo / "README.md").write_text("owned changes\n", encoding="utf-8")
    assert not await app._admit_repository_task("alpha", task)
    gate = app.state.repository_gates[str(repo.resolve())]
    pending = app.state.pending_inputs[gate.pending_input_id or ""]
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            routes=(
                MasterRoute(
                    MasterIntent.PENDING_INPUT_ANSWER,
                    pending_id=pending.id,
                    message="stash",
                ),
            )
        )
    )
    dispatch = app._dispatch_master_route

    async def crash_after_stash(*args: object, **kwargs: object) -> object:
        await dispatch(*args, **kwargs)  # type: ignore[arg-type]
        raise SimulatedRepositoryCrash

    app._dispatch_master_route = crash_after_stash  # type: ignore[method-assign]
    with pytest.raises(SimulatedRepositoryCrash):
        await app.handle_input("please preserve those changes", "stash-input", InputSource.TYPED)

    effect_id = "stash-input:route:0"
    persisted = app.store.load()
    assert set(persisted.repository_actions) == {effect_id}
    assert persisted.repository_actions[effect_id].status is RepositoryActionStatus.SUCCEEDED
    assert persisted.pending_inputs[pending.id].resolution_effect_id == effect_id
    assert persisted.input_records["stash-input"].route_effects[0]["status"] == "applying"

    restored = MasterApplication(config)
    await restored._reconcile_route_effects()
    restored_gate = restored.state.repository_gates[gate.checkout_id]
    restored_pending = restored.state.pending_inputs[pending.id]
    await restored._run_repository_gate_action(
        restored_gate, restored_pending, "stash", effect_id
    )

    assert set(restored.state.repository_actions) == {effect_id}
    assert restored.state.input_records["stash-input"].route_effects[0]["status"] == (
        "applied"
    )
    assert git(repo, "stash", "list").count("master:") == 1


@pytest.mark.asyncio
async def test_restore_conflict_preserves_owned_objects_and_reopens_prompt(
    tmp_path: Path,
) -> None:
    app, stash_set, repo = make_stashed_app(tmp_path)
    (repo / "README.md").write_text("new base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "conflicting base")

    await app._refresh_stash_restorations()
    pending = app.state.pending_inputs[stash_set.pending_input_id or ""]
    await app._answer_pending_input(pending.id, "restore")

    assert stash_set.status is StashSetStatus.CONFLICTED
    assert pending.status is PendingInputStatus.OPEN
    assert git(repo, "show-ref", "--verify", stash_set.entries[0].durable_ref)
    restore_action = next(
        action
        for action in app.state.repository_actions.values()
        if action.kind is RepositoryActionKind.RESTORE_STASH
    )
    assert restore_action.status is RepositoryActionStatus.FAILED


@pytest.mark.asyncio
async def test_startup_reconciliation_reopens_interrupted_restore(tmp_path: Path) -> None:
    app, stash_set, repo = make_stashed_app(tmp_path)
    await app._refresh_stash_restorations()
    pending = app.state.pending_inputs[stash_set.pending_input_id or ""]
    pending.status = PendingInputStatus.RESOLVING
    stash_set.status = StashSetStatus.RESTORING
    timestamp = now_iso()
    action = RepositoryAction(
        "restore-action",
        RepositoryActionKind.RESTORE_STASH,
        RepositoryActionStatus.RUNNING,
        stash_set.checkout_id,
        (app.repositories.identity(repo).lock_id,),
        None,
        stash_set.gate_id,
        stash_set.task_refs,
        {"stash_set_id": stash_set.id},
        {},
        None,
        timestamp,
        timestamp,
    )
    app.state.repository_actions[action.id] = action

    await app._reconcile_stash_sets()

    assert stash_set.status is StashSetStatus.CONFLICTED
    assert pending.status is PendingInputStatus.OPEN
    assert action.status is RepositoryActionStatus.FAILED
    assert git(repo, "show-ref", "--verify", stash_set.entries[0].durable_ref)


@pytest.mark.asyncio
async def test_partial_multi_repository_stash_retry_restores_original_set(
    tmp_path: Path,
) -> None:
    child_source = make_repo(tmp_path / "child-source")
    repo = make_repo(tmp_path / "parent")
    git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(child_source),
        "nested",
    )
    git(repo, "commit", "-am", "add nested repository")
    nested = repo / "nested"
    task = Task.create("Preserve changes across repositories")
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", repo),),
    )
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("alpha")
    backlog.add(task)
    (repo / "README.md").write_text("parent changes\n", encoding="utf-8")
    (nested / "README.md").write_text("nested changes\n", encoding="utf-8")

    assert not await app._admit_repository_task("alpha", task)
    gate = app.state.repository_gates[str(repo.resolve())]
    pending = app.state.pending_inputs[gate.pending_input_id or ""]
    original_git = app.repositories.git
    failed = False

    async def fail_parent_stash(repository: Path, *arguments: str) -> bytes:
        nonlocal failed
        if (
            not failed
            and repository.resolve() == repo.resolve()
            and arguments[:2] == ("stash", "push")
        ):
            failed = True
            raise RuntimeError("injected parent stash failure")
        return await original_git(repository, *arguments)

    app.repositories.git = fail_parent_stash  # type: ignore[method-assign]
    await app._run_repository_gate_action(gate, pending, "stash")

    stash_set = next(iter(app.state.stash_sets.values()))
    original_set_id = stash_set.id
    original_refs = {entry.relative_path: entry.durable_ref for entry in stash_set.entries}
    assert stash_set.status is StashSetStatus.PARTIAL
    assert gate.status is RepositoryGateStatus.BLOCKED
    assert backlog.get(task.id).state is TaskState.QUEUED
    assert git(nested, "status", "--porcelain") == ""
    assert git(repo, "status", "--porcelain")
    assert git(nested, "show-ref", "--verify", original_refs["nested"])
    assert not await app._admit_repository_task("alpha", task)

    app.repositories.git = original_git  # type: ignore[method-assign]
    pending = app.state.pending_inputs[gate.pending_input_id or ""]
    await app._run_repository_gate_action(gate, pending, "stash")

    assert set(app.state.stash_sets) == {original_set_id}
    assert stash_set.status is StashSetStatus.STASHED
    assert gate.status is RepositoryGateStatus.RELEASED
    assert git(repo, "status", "--porcelain") == ""
    assert {entry.relative_path for entry in stash_set.entries} == {".", "nested"}
    for entry in stash_set.entries:
        assert git(Path(entry.repository_path), "show-ref", "--verify", entry.durable_ref)

    backlog.transition(task.id, TaskState.STARTED)
    backlog.transition(task.id, TaskState.DONE)
    await app._refresh_stash_restorations()
    restore = app.state.pending_inputs[stash_set.pending_input_id or ""]
    await app._answer_pending_input(restore.id, "restore")

    assert (repo / "README.md").read_text(encoding="utf-8") == "parent changes\n"
    assert (nested / "README.md").read_text(encoding="utf-8") == "nested changes\n"
    assert stash_set.status is StashSetStatus.RESTORED
    for entry in stash_set.entries:
        assert not git(
            Path(entry.repository_path),
            "show-ref",
            "--verify",
            entry.durable_ref,
            check=False,
        )


@pytest.mark.asyncio
async def test_submodule_only_dirt_stashes_and_restores_with_parent_covered(
    tmp_path: Path,
) -> None:
    child_source = make_repo(tmp_path / "child-source")
    repo = make_repo(tmp_path / "parent")
    git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(child_source),
        "nested",
    )
    git(repo, "commit", "-am", "add nested repository")
    nested = repo / "nested"
    task = Task.create("Preserve submodule-only changes")
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", repo),),
    )
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("alpha")
    backlog.add(task)
    (nested / "README.md").write_text("nested changes\n", encoding="utf-8")

    assert not await app._admit_repository_task("alpha", task)
    gate = app.state.repository_gates[str(repo.resolve())]
    pending = app.state.pending_inputs[gate.pending_input_id or ""]
    await app._run_repository_gate_action(gate, pending, "stash")

    stash_set = next(iter(app.state.stash_sets.values()))
    assert stash_set.status is StashSetStatus.STASHED
    assert gate.status is RepositoryGateStatus.RELEASED
    assert git(repo, "status", "--porcelain") == ""
    assert len(stash_set.entries) == 2
    entries = {entry.relative_path: entry for entry in stash_set.entries}
    parent_entry = entries["."]
    nested_entry = entries["nested"]
    assert parent_entry.status == "covered"
    assert parent_entry.stash_oid == ""
    assert not git(repo, "show-ref", "--verify", parent_entry.durable_ref, check=False)
    assert nested_entry.status == "stashed"
    assert git(nested, "show-ref", "--verify", nested_entry.durable_ref)

    parent_entry.status = "pending"
    parent_entry.error = "owned stash marker was not found for ."
    stash_set.status = StashSetStatus.PARTIAL
    app.store.save(app.state)

    assert await app._reconcile_partial_stash_set(stash_set)
    assert stash_set.status is StashSetStatus.STASHED
    assert parent_entry.status == "covered"
    assert nested_entry.status == "stashed"
    assert git(nested, "rev-parse", nested_entry.durable_ref) == nested_entry.stash_oid

    backlog.transition(task.id, TaskState.STARTED)
    backlog.transition(task.id, TaskState.DONE)
    await app._refresh_stash_restorations()
    restore = app.state.pending_inputs[stash_set.pending_input_id or ""]
    await app._answer_pending_input(restore.id, "restore")

    assert stash_set.status is StashSetStatus.RESTORED
    assert (nested / "README.md").read_text(encoding="utf-8") == "nested changes\n"
    assert git(repo, "status", "--porcelain")
    assert parent_entry.status == "restored"
    assert nested_entry.status == "restored"
    assert not git(nested, "show-ref", "--verify", nested_entry.durable_ref, check=False)


@pytest.mark.asyncio
async def test_legacy_auto_stash_is_reported_but_never_applied(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "legacy.txt").write_text("legacy work\n", encoding="utf-8")
    git(repo, "stash", "push", "--include-untracked", "-m", "master auto-stash before old task")
    oid = git(repo, "rev-parse", "refs/stash^{commit}")
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", repo),),
    )
    app = MasterApplication(config)

    await app._discover_legacy_stashes()
    await app._discover_legacy_stashes()

    stash_set = app.state.stash_sets[f"legacy-stash-{oid[:16]}"]
    assert stash_set.status is StashSetStatus.KEPT
    assert stash_set.entries[0].status == "orphaned_unowned"
    assert not (repo / "legacy.txt").exists()
    assert git(repo, "rev-parse", "refs/stash^{commit}") == oid
    events = [
        item
        for item in app.notifications.history
        if item.category is NotificationCategory.RECOVERY
    ]
    assert len(events) == 1


@pytest.mark.asyncio
async def test_legacy_stash_report_recovers_after_state_publish_crash(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "legacy.txt").write_text("legacy work\n", encoding="utf-8")
    git(repo, "stash", "push", "--include-untracked", "-m", "master auto-stash before crash")
    oid = git(repo, "rev-parse", "refs/stash^{commit}")
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", repo),),
    )
    app = MasterApplication(config)

    def crash(_: object) -> None:
        raise RuntimeError("injected notification crash")

    app.notifications.on_change = crash
    with pytest.raises(RuntimeError, match="injected notification crash"):
        await app._discover_legacy_stashes()

    restored = MasterApplication(config)
    await restored._discover_legacy_stashes()

    stash_id = f"legacy-stash-{oid[:16]}"
    assert stash_id in restored.state.stash_sets
    assert [item.id for item in restored.notifications.history] == [
        f"legacy-recovery-{stash_id}"
    ]
    assert git(repo, "rev-parse", "refs/stash^{commit}") == oid


@pytest.mark.asyncio
async def test_clean_gate_reconciles_stash_after_update_ref_failure_without_restart(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    task = Task.create("Recover interrupted stash ownership")
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", repo),),
    )
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("alpha")
    backlog.add(task)
    (repo / "README.md").write_text("recover me\n", encoding="utf-8")

    assert not await app._admit_repository_task("alpha", task)
    gate = app.state.repository_gates[str(repo.resolve())]
    pending = app.state.pending_inputs[gate.pending_input_id or ""]
    original_git = app.repositories.git
    failures_remaining = 2

    async def fail_durable_ref(repository: Path, *arguments: str) -> bytes:
        nonlocal failures_remaining
        if failures_remaining and arguments[:1] == ("update-ref",):
            failures_remaining -= 1
            raise RuntimeError("injected durable ref failure")
        return await original_git(repository, *arguments)

    app.repositories.git = fail_durable_ref  # type: ignore[method-assign]
    await app._run_repository_gate_action(gate, pending, "stash")

    stash_set = next(iter(app.state.stash_sets.values()))
    entry = stash_set.entries[0]
    stash_oid = git(repo, "rev-parse", "refs/stash^{commit}")
    assert stash_set.status is StashSetStatus.PARTIAL
    assert entry.stash_oid == ""
    assert gate.status is RepositoryGateStatus.BLOCKED
    assert git(repo, "status", "--porcelain") == ""
    assert not git(repo, "show-ref", "--verify", entry.durable_ref, check=False)

    await app._refresh_repository_gates()

    assert stash_set.status is StashSetStatus.PARTIAL
    assert gate.status is RepositoryGateStatus.BLOCKED
    assert git(repo, "rev-parse", "refs/stash^{commit}") == stash_oid
    assert not git(repo, "show-ref", "--verify", entry.durable_ref, check=False)
    persisted_partial = app.store.load_read_only().stash_sets[stash_set.id].entries[0]
    assert persisted_partial.stash_oid == ""

    await app._refresh_repository_gates()

    assert gate.status is RepositoryGateStatus.RELEASED
    assert stash_set.status is StashSetStatus.STASHED
    assert entry.stash_oid == stash_oid
    assert git(repo, "rev-parse", entry.durable_ref) == stash_oid
    persisted_entry = app.store.load_read_only().stash_sets[stash_set.id].entries[0]
    assert persisted_entry.stash_oid == stash_oid
    assert persisted_entry.durable_ref == entry.durable_ref

    backlog.transition(task.id, TaskState.STARTED)
    backlog.transition(task.id, TaskState.DONE)
    await app._refresh_stash_restorations()
    restore = app.state.pending_inputs[stash_set.pending_input_id or ""]
    assert stash_set.status is StashSetStatus.AWAITING_RESTORE

    await app._answer_pending_input(restore.id, "restore")

    assert stash_set.status is StashSetStatus.RESTORED
    assert (repo / "README.md").read_text(encoding="utf-8") == "recover me\n"
    assert not git(repo, "show-ref", "--verify", entry.durable_ref, check=False)
