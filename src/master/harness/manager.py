from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from master.config import ProjectConfig
from master.core.models import (
    ManagerActivity,
    ManagerPhase,
    Notification,
    NotificationCategory,
    NotificationLevel,
    PlanningRecord,
    PlanningStatus,
    RepositoryAction,
    RepositoryActionKind,
    RepositoryActionStatus,
    SessionRole,
    SessionStatus,
    TaskRef,
    WorkerArtifact,
    WorkerArtifactStatus,
    now_iso,
)
from master.core.queue import NotificationBus
from master.harness.acp import OpenCodeError, response_text
from master.harness.repository import RepositoryCoordinator
from master.harness.session import PermissionPolicy, SessionHandle, SessionRegistry
from master.harness.worktree import Worktree, WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import Backlog, BacklogStore
from master.tracking.tasks import FeedbackStatus, Task, TaskKind, TaskSource, TaskState

MANAGER_BASE_PROMPT = """You are the persistent manager for project {project} at {path}.
You own project-level decisions, supervise workers, inspect their branches and output, and compress
outcomes for the user. Work autonomously unless a decision cannot safely be inferred.
Never send walls of text to the user. Follow every response schema exactly when one is requested.
"""

PLANNER_BASE_PROMPT = """You are a task-scoped planning agent for project {project} at {path}.
Use only the structured project snapshot in the request. Decompose one task into independent worker
briefs without modifying files, running commands, or making project-level scheduling decisions.
Return only the requested JSON schema.
"""

WORKER_BASE_PROMPT = """You are a task-scoped implementation worker for project {project}.
Execute only the supplied brief in the current worktree. Inspect existing code first, make the
smallest correct change, run relevant checks, and commit your changes to the current branch. Return
a concise result with checks and blockers. Before reporting completion or requesting review, fetch
and rebase onto the configured base ref supplied with the brief. If fetching or rebasing fails or
conflicts, leave the branch and worktree intact, do not report completion or request review, and
respond with JSON: {{"status":"needs_manager","question":"specific question"}}. Do not ask the end
user directly. Otherwise finish autonomously.
"""

REVIEWER_BASE_PROMPT = """You are an independent code reviewer for project {project}.
Inspect only the supplied worker branches and worktrees. Do not modify any files, branches, or the
base checkout. Report concrete findings; approve only work that is ready to integrate.
"""

INTEGRATOR_BASE_PROMPT = """You are an independent integration agent for project {project}.
Inspect only approved worker branches and verify their reported checks without modifying files or
branches. The orchestrator performs the fast-forward after your approval. Never bypass review.
"""

PRIORITY_LABELS = {
    "critical": 99,
    "urgent": 90,
    "high": 75,
    "medium": 50,
    "normal": 50,
    "low": 25,
}
TASK_KIND_ALIASES = {
    "enhancement": TaskKind.FEATURE,
    "implementation": TaskKind.FEATURE,
    "defect": TaskKind.BUG,
    "research": TaskKind.INVESTIGATION,
    "maintenance": TaskKind.CHORE,
    "refactor": TaskKind.CHORE,
    "documentation": TaskKind.CHORE,
    "docs": TaskKind.CHORE,
    "test": TaskKind.CHORE,
}
PERSISTENCE_CLAIM = re.compile(
    r"\b(?:captured as|persisted|queued|submitted|submitting|added to (?:the )?(?:task )?queue|"
    r"created (?:a )?task)\b",
    re.IGNORECASE,
)
ROUTE_EFFECT_TAG = "master-route-effect"


def review_tool_policy(roots: tuple[Path, ...]) -> PermissionPolicy:
    paths: dict[str, str] = {"*": "deny"}
    external: dict[str, str] = {"*": "deny"}
    for root in dict.fromkeys(path.resolve() for path in roots):
        paths[str(root)] = "allow"
        paths[f"{root}/**"] = "allow"
        external[str(root)] = "allow"
        external[f"{root}/**"] = "allow"
    return {
        "*": "deny",
        "read": paths,
        "glob": paths,
        "grep": paths,
        "bash": paths,
        "edit": "deny",
        "write": "deny",
        "external_directory": external,
    }


@dataclass(frozen=True, slots=True)
class WorkerBrief:
    title: str
    brief: str


@dataclass(frozen=True, slots=True)
class WorkerResult:
    brief: WorkerBrief
    worktree: Worktree
    output: str
    error: str | None = None
    worker_id: str | None = None
    needs_input: str | None = None


class ScheduleAction(StrEnum):
    QUEUE = "queue"
    PARALLEL = "parallel"
    INTERRUPT = "interrupt"


@dataclass(frozen=True, slots=True)
class ScheduleDecision:
    action: ScheduleAction
    target_task_ids: tuple[str, ...] = ()
    reason: str = ""


@dataclass(slots=True)
class TaskActivity:
    phase: str = "planning"
    planned_workers: int = 0
    reviewing_worker_ids: tuple[str, ...] = ()


class ProjectManager:
    def __init__(
        self,
        project: ProjectConfig,
        registry: SessionRegistry,
        worktrees: WorktreeManager,
        preferences: PreferenceStore,
        notifications: NotificationBus,
        global_workers: asyncio.Semaphore,
        repository_lock: asyncio.Lock | None = None,
        repositories: RepositoryCoordinator | None = None,
        manager_model: str | None = None,
        planner_model: str | None = None,
        worker_model: str | None = None,
        reviewer_model: str | None = None,
        integrator_model: str | None = None,
    ) -> None:
        self.project = project
        self.registry = registry
        self.manager_model = manager_model
        self.planner_model = planner_model
        self.worker_model = worker_model
        self.reviewer_model = reviewer_model
        self.integrator_model = integrator_model
        self.worktrees = worktrees
        self.preferences = preferences
        self.notifications = notifications
        self.global_workers = global_workers
        self.local_workers = asyncio.Semaphore(project.max_workers)
        self.local_planners = asyncio.Semaphore(project.max_workers)
        self.repositories = repositories or RepositoryCoordinator()
        self.repository_identity = self.repositories.identity(project.path)
        self.repository_lock = repository_lock or self.repositories.local_lock(
            self.repository_identity.lock_id
        )
        self._base_ref: str | None = None
        self.manager: SessionHandle | None = None
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._manager_start_lock = asyncio.Lock()
        self._manager_lock = asyncio.Lock()
        self._planning_tasks: dict[str, asyncio.Task[None]] = {}
        self._review_tasks: dict[str, asyncio.Task[None]] = {}
        self._task_activity: dict[str, TaskActivity] = {}
        self._processing_input = False
        persisted = self.registry.state.manager_activity.get(self.project.name)
        if persisted is not None:
            self._task_activity = {
                task_id: TaskActivity(
                    phase=str(row.get("phase", "planning")),
                    planned_workers=max(0, int(row.get("planned_workers", 0))),
                    reviewing_worker_ids=tuple(
                        str(worker_id) for worker_id in row.get("reviewing_worker_ids", [])
                    ),
                )
                for task_id, row in persisted.task_phases.items()
            }

    @property
    def current_task_id(self) -> str | None:
        return next(iter(self._task_activity)) if len(self._task_activity) == 1 else None

    @property
    def phase(self) -> str:
        if self._processing_input:
            return "processing input"
        if not self._task_activity:
            return "idle"
        if len(self._task_activity) == 1:
            return next(iter(self._task_activity.values())).phase
        if any(activity.phase == "reviewing" for activity in self._task_activity.values()):
            return "reviewing"
        return f"{len(self._task_activity)} active"

    @property
    def planned_workers(self) -> int:
        return sum(activity.planned_workers for activity in self._task_activity.values())

    def task_phase(self, task_id: str) -> str:
        activity = self._task_activity.get(task_id)
        if activity is not None:
            return activity.phase
        record = self.registry.state.planning_record(self.project.name, task_id)
        if record is not None and record.status in {
            PlanningStatus.PENDING,
            PlanningStatus.PLANNING,
        }:
            return "planning"
        return "idle"

    def task_planned_workers(self, task_id: str) -> int:
        activity = self._task_activity.get(task_id)
        if activity is not None:
            return activity.planned_workers
        record = self.registry.state.planning_record(self.project.name, task_id)
        return len(record.briefs) if record is not None else 0

    def review_worker_ids(self, task_id: str) -> tuple[str, ...]:
        activity = self._task_activity.get(task_id)
        if activity is None or activity.phase != "reviewing":
            return ()
        return activity.reviewing_worker_ids

    def _set_activity(
        self,
        task_id: str,
        phase: str,
        planned_workers: int | None = None,
        reviewing_worker_ids: tuple[str, ...] = (),
    ) -> None:
        activity = self._task_activity.setdefault(task_id, TaskActivity())
        activity.phase = phase
        if planned_workers is not None:
            activity.planned_workers = planned_workers
        activity.reviewing_worker_ids = reviewing_worker_ids if phase == "reviewing" else ()
        self._persist_activity()

    def _remove_activity(self, task_id: str) -> None:
        self._task_activity.pop(task_id, None)
        self._persist_activity()

    def _start_background_review(
        self,
        task: Task,
        backlog: Backlog,
        results: list[WorkerResult],
        review_context: str | None = None,
    ) -> None:
        existing = self._review_tasks.get(task.id)
        if existing is not None and not existing.done():
            return
        background = asyncio.create_task(
            self._run_background_review(task, backlog, results, review_context)
        )
        self._review_tasks[task.id] = background

        def finished(done: asyncio.Task[None]) -> None:
            if self._review_tasks.get(task.id) is done:
                self._review_tasks.pop(task.id, None)
            if not done.cancelled():
                done.exception()

        background.add_done_callback(finished)

    async def _run_background_review(
        self,
        task: Task,
        backlog: Backlog,
        results: list[WorkerResult],
        review_context: str | None = None,
    ) -> None:
        try:
            outcome = await self._review_and_integrate(task, results, review_context)
            await self._apply_outcome(task, backlog, outcome, results)
        except asyncio.CancelledError:
            self._retain_task_artifacts(task.id)
            self._remove_activity(task.id)
            raise
        except Exception as exc:
            self._retain_task_artifacts(task.id)
            self._remove_failed_task(task.id, backlog)
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"review failed for {task.id}: {exc}",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                    task_id=task.id,
                )
            )
            self._remove_activity(task.id)

    def _persist_activity(self) -> None:
        phase = ManagerPhase.IDLE
        if self._processing_input:
            phase = ManagerPhase.PROCESSING_INPUT
        elif self._task_activity:
            current_phases = {activity.phase for activity in self._task_activity.values()}
            if "waiting" in current_phases:
                phase = ManagerPhase.WAITING_INPUT
            elif "reviewing" in current_phases:
                phase = ManagerPhase.REVIEWING
            elif "integrating" in current_phases:
                phase = ManagerPhase.INTEGRATING
            elif "cleaning" in current_phases:
                phase = ManagerPhase.CLEANING
            elif current_phases <= {"planning"}:
                phase = ManagerPhase.PLANNING
            else:
                phase = ManagerPhase.WORKING
        self.registry.state.manager_activity[self.project.name] = ManagerActivity(
            phase=phase,
            current_task_id=self.current_task_id,
            planned_workers=self.planned_workers,
            task_phases={
                task_id: {
                    "phase": activity.phase,
                    "planned_workers": activity.planned_workers,
                    "reviewing_worker_ids": list(activity.reviewing_worker_ids),
                }
                for task_id, activity in self._task_activity.items()
            },
            active_session_record_id=self.manager.record.id if self.manager is not None else None,
        )
        self.registry.persist()

    def _task_lock(self, task_id: str) -> asyncio.Lock:
        return self._task_locks.setdefault(task_id, asyncio.Lock())

    def system_prompt(self, role: SessionRole) -> str:
        if role is SessionRole.MANAGER:
            base = MANAGER_BASE_PROMPT.format(project=self.project.name, path=self.project.path)
        elif role is SessionRole.PLANNER:
            base = PLANNER_BASE_PROMPT.format(project=self.project.name, path=self.project.path)
        elif role is SessionRole.REVIEWER:
            base = REVIEWER_BASE_PROMPT.format(project=self.project.name)
        elif role is SessionRole.INTEGRATOR:
            base = INTEGRATOR_BASE_PROMPT.format(project=self.project.name)
        else:
            base = WORKER_BASE_PROMPT.format(project=self.project.name)
        return base + self.preferences.prompt(self.project.name, role)

    async def ensure_manager(self) -> SessionHandle:
        async with self._manager_start_lock:
            if self.manager is None or self.manager.record.id not in self.registry.handles:
                self.manager = await self.registry.start(
                    SessionRole.MANAGER,
                    self.project.name,
                    self.project.path,
                    self.system_prompt(SessionRole.MANAGER),
                )
                self._persist_activity()
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        "manager started",
                        category=NotificationCategory.SYSTEM_LIFECYCLE,
                    )
                )
        return self.manager

    def plan_ready(self, task: Task) -> bool:
        record = self.registry.state.planning_record(self.project.name, task.id)
        return bool(
            record is not None
            and record.revision == self._plan_revision(task)
            and record.status is PlanningStatus.READY
            and record.briefs
            and record.base_ref
            and record.base_sha
        )

    async def initialize_repository(self) -> None:
        await self._resolve_base()

    async def refresh_plan_base(self, task: Task) -> bool:
        record = self.registry.state.planning_record(self.project.name, task.id)
        if record is None:
            return False
        base_ref, base_sha = await self._resolve_base()
        if record.base_ref == base_ref and record.base_sha == base_sha:
            return False
        running = self._planning_tasks.pop(task.id, None)
        if running is not None and not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        record.status = PlanningStatus.PENDING
        record.briefs = ()
        record.error = "base branch advanced; plan requires refresh"
        record.base_ref = base_ref
        record.base_sha = base_sha
        record.updated_at = now_iso()
        self.registry.persist()
        return True

    async def start_planning(self, task: Task, backlog: Backlog) -> None:
        revision = self._plan_revision(task)
        base_ref, base_sha = await self._resolve_base()
        record = self.registry.state.planning_record(self.project.name, task.id)
        running = self._planning_tasks.get(task.id)
        if (
            record is not None
            and record.revision == revision
            and record.base_ref == base_ref
            and record.base_sha == base_sha
        ):
            if record.status is PlanningStatus.READY:
                return
            if running is not None and not running.done():
                return
            if record.status is PlanningStatus.FAILED:
                retry_at = (
                    datetime.fromisoformat(record.retry_at)
                    if record.retry_at is not None
                    else datetime.min.replace(tzinfo=UTC)
                )
                if datetime.now(UTC) < retry_at:
                    return
        elif running is not None and not running.done():
            running.cancel()

        attempts = record.attempts + 1 if record is not None and record.revision == revision else 1
        self.registry.state.set_planning_record(
            PlanningRecord(
                project=self.project.name,
                task_id=task.id,
                revision=revision,
                status=PlanningStatus.PLANNING,
                attempts=attempts,
                base_ref=base_ref,
                base_sha=base_sha,
            )
        )
        self.registry.persist()
        self._set_activity(task.id, "planning", 0)
        await self.notifications.publish(
            Notification(
                self.project.name,
                f"planning {task.id}: {task.title}",
                NotificationLevel.ACTIVE,
                category=NotificationCategory.TASK_LIFECYCLE,
                task_id=task.id,
            )
        )
        planning = asyncio.create_task(self._run_planner(task, backlog, revision))
        self._planning_tasks[task.id] = planning

        def finished(done: asyncio.Task[None], task_id: str = task.id) -> None:
            if self._planning_tasks.get(task_id) is done:
                self._planning_tasks.pop(task_id, None)

        planning.add_done_callback(finished)

    async def ensure_plan(self, task: Task, backlog: Backlog) -> list[WorkerBrief]:
        await self.refresh_plan_base(task)
        await self.start_planning(task, backlog)
        planning = self._planning_tasks.get(task.id)
        if planning is not None:
            await asyncio.shield(planning)
        current = backlog.get(task.id)
        record = self.registry.state.planning_record(self.project.name, task.id)
        if (
            record is None
            or record.revision != self._plan_revision(current)
            or record.status is not PlanningStatus.READY
            or not record.briefs
        ):
            detail = record.error if record is not None else "planning result is unavailable"
            raise RuntimeError(detail or "planning failed")
        return [WorkerBrief(row["title"], row["brief"]) for row in record.briefs]

    async def recover_planners(self) -> None:
        restored = [
            handle
            for handle in self.registry.handles.values()
            if handle.record.role is SessionRole.PLANNER
            and handle.record.project == self.project.name
        ]
        changed = bool(restored)
        if restored:
            await asyncio.gather(
                *(self.registry.stop(handle.record.id) for handle in restored),
                return_exceptions=True,
            )
            for handle in restored:
                self.registry.state.sessions.pop(handle.record.id, None)
        for record in self.registry.state.planning.get(self.project.name, {}).values():
            if record.status is PlanningStatus.PLANNING:
                record.status = PlanningStatus.PENDING
                record.updated_at = now_iso()
                changed = True
        if changed:
            self.registry.persist()

    async def reconcile_worker_artifacts(self) -> None:
        base_ref, base_sha = await self._resolve_base()
        await self._import_legacy_worker_records(base_ref, base_sha)
        artifacts = [
            artifact
            for artifact in self.registry.state.worker_artifacts.values()
            if artifact.project == self.project.name
            and artifact.status not in {WorkerArtifactStatus.CLEANED, WorkerArtifactStatus.LOST}
        ]
        for artifact in artifacts:
            branch_exists = await self.worktrees.branch_exists(
                self.project.path, artifact.branch
            )
            if not branch_exists:
                worktree = Worktree(Path(artifact.worktree_path), artifact.branch)
                ownership = await self.worktrees.validate(
                    self.project.path, worktree, artifact.lock_id
                )
                if ownership.valid:
                    head_sha = artifact.head_sha
                    with suppress(RuntimeError):
                        head_sha = await self.worktrees.head(worktree.path)
                    if head_sha:
                        async with self.repositories.lease((artifact.lock_id,)):
                            await self.repositories.git(
                                self.project.path,
                                "rev-parse",
                                "--verify",
                                f"{head_sha}^{{commit}}",
                            )
                            await self.repositories.git(
                                self.project.path,
                                "update-ref",
                                f"refs/heads/{artifact.branch}",
                                head_sha,
                            )
                        artifact.head_sha = head_sha
                        branch_exists = True
                    artifact.status = WorkerArtifactStatus.RETAINED
                    artifact.error = (
                        "worker branch reference recovered from owned worktree"
                        if branch_exists
                        else "owned worktree retained but its branch head could not be resolved"
                    )
                    artifact.updated_at = now_iso()
                    if not branch_exists:
                        artifact.session_record_id = None
                        continue
            if not branch_exists:
                if artifact.head_sha and await self.worktrees.is_ancestor(
                    self.project.path, artifact.head_sha, base_sha
                ):
                    artifact.status = WorkerArtifactStatus.CLEANED
                    artifact.error = None
                else:
                    artifact.status = WorkerArtifactStatus.LOST
                    artifact.error = "worker branch and owned worktree are missing"
                await self._remove_terminal_worker_record(artifact)
                artifact.updated_at = now_iso()
                continue

            artifact.head_sha = await self.worktrees.resolve_ref(
                self.project.path, f"refs/heads/{artifact.branch}"
            )
            worktree = Worktree(Path(artifact.worktree_path), artifact.branch)
            ownership = await self.worktrees.validate(
                self.project.path, worktree, artifact.lock_id
            )
            handle = (
                self.registry.handles.get(artifact.session_record_id)
                if artifact.session_record_id
                else None
            )
            if ownership.valid:
                if handle is not None and artifact.status is WorkerArtifactStatus.ACTIVE:
                    artifact.error = None
                    artifact.updated_at = now_iso()
                    continue
                if await self.worktrees.status(worktree.path):
                    artifact.status = WorkerArtifactStatus.RETAINED
                    artifact.error = "retained worker worktree has uncommitted changes"
                    artifact.updated_at = now_iso()
                    continue
                if await self.worktrees.is_ancestor(
                    self.project.path, artifact.head_sha, base_sha
                ):
                    artifact.status = WorkerArtifactStatus.INTEGRATED
                    artifact.current_base_sha = base_sha
                    artifact.updated_at = now_iso()
                    await self._cleanup_artifact(artifact)
                    continue
                artifact.status = WorkerArtifactStatus.RETAINED
                artifact.error = None
                artifact.updated_at = now_iso()
                continue

            if handle is not None:
                await self.registry.stop(handle.record.id)
            if await self.worktrees.is_ancestor(
                self.project.path, artifact.head_sha, base_sha
            ):
                artifact.status = WorkerArtifactStatus.INTEGRATED
                artifact.current_base_sha = base_sha
                artifact.error = ownership.reason
                artifact.updated_at = now_iso()
                await self._cleanup_artifact(artifact)
                continue
            try:
                async with self.repositories.lease((artifact.lock_id,)):
                    recovered = await self.worktrees.managed_for_branch(
                        self.project.path, artifact.branch, artifact.lock_id
                    )
                    if recovered is None:
                        recovered = await self.worktrees.create_recovery(
                            self.project.path, artifact.id, artifact.branch
                        )
            except RuntimeError as exc:
                artifact.status = WorkerArtifactStatus.RETAINED
                artifact.error = f"owned recovery worktree could not be created: {exc}"
            else:
                artifact.worktree_path = str(recovered.path)
                artifact.status = WorkerArtifactStatus.RETAINED
                artifact.error = None
            artifact.session_record_id = None
            artifact.updated_at = now_iso()
        self.registry.persist()
        await self._prune_unrecoverable_worker_records()

    async def review_terminal_retained_artifacts(self, backlog: Backlog) -> None:
        normalized = 0
        for artifact in self.registry.state.worker_artifacts.values():
            if (
                artifact.project == self.project.name
                and artifact.status is WorkerArtifactStatus.AWAITING_REVIEW
            ):
                try:
                    task = backlog.get(artifact.task_id)
                except KeyError:
                    task = None
                if task is None or task.state not in {TaskState.QUEUED, TaskState.STARTED}:
                    artifact.status = WorkerArtifactStatus.RETAINED
                    artifact.error = "task ended before review"
                    artifact.updated_at = now_iso()
                    normalized += 1
        self.registry.persist()
        if normalized:
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"normalized {normalized} orphaned awaiting-review artifact"
                    f"{'s' if normalized != 1 else ''}",
                    NotificationLevel.DECISION,
                    category=NotificationCategory.RECOVERY,
                )
            )
        task_ids = {
            artifact.task_id
            for artifact in self.registry.state.worker_artifacts.values()
            if artifact.project == self.project.name
            and artifact.status is WorkerArtifactStatus.RETAINED
        }
        if task_ids:
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"reviewing {len(task_ids)} retained worker branch"
                    f"{'es' if len(task_ids) != 1 else ''}",
                    NotificationLevel.ACTIVE,
                    category=NotificationCategory.RECOVERY,
                )
            )
        for task_id in sorted(task_ids):
            try:
                task = backlog.get(task_id)
            except KeyError:
                task = Task(
                    id=task_id,
                    title=f"Recover retained worker work ({task_id})",
                    description="Historical retained branch with no surviving backlog task.",
                    kind=TaskKind.INVESTIGATION,
                    state=TaskState.FAILED,
                    source=TaskSource.MANAGER,
                )
            if task.state in {TaskState.QUEUED, TaskState.STARTED}:
                continue
            async with self._task_lock(task.id):
                results = await self._retained_results(task)
                if not results:
                    continue
                self._set_activity(
                    task.id,
                    "reviewing",
                    reviewing_worker_ids=tuple(
                        result.worker_id for result in results if result.worker_id is not None
                    ),
                )
                try:
                    await self._prepare_worker_artifacts(task, results)
                    outcome = await self._review_and_integrate(
                        task,
                        results,
                        "Startup recovery: review and integrate this genuine retained branch "
                        "independently of the terminal historical task state.",
                    )
                    if bool(outcome.get("completed", False)):
                        self._set_activity(task.id, "cleaning")
                        await self._clean_worktrees(results)
                        await self.notifications.publish(
                            Notification(
                                self.project.name,
                                f"integrated retained work for {task.id}",
                                NotificationLevel.SUCCESS,
                                category=NotificationCategory.COMPLETION,
                                task_id=task.id,
                            )
                        )
                    else:
                        await self.notifications.publish(
                            Notification(
                                self.project.name,
                                str(
                                    outcome.get("notification")
                                    or f"retained work for {task.id} still requires review"
                                ),
                                NotificationLevel.ERROR,
                                category=NotificationCategory.FAILURE,
                                task_id=task.id,
                            )
                        )
                except Exception as exc:
                    await self.notifications.publish(
                        Notification(
                            self.project.name,
                            f"retained work review failed for {task.id}: {exc}",
                            NotificationLevel.ERROR,
                            category=NotificationCategory.FAILURE,
                            task_id=task.id,
                        )
                    )
                finally:
                    self._remove_activity(task.id)

    async def _import_legacy_worker_records(self, base_ref: str, base_sha: str) -> None:
        for record in list(self.registry.state.sessions.values()):
            if (
                record.role is not SessionRole.WORKER
                or record.project != self.project.name
                or record.artifact_id
            ):
                continue
            if not record.branch or record.branch == "current":
                if record.id in self.registry.handles:
                    await self.registry.stop(record.id)
                self.registry.state.sessions.pop(record.id, None)
                continue
            if not await self.worktrees.branch_exists(self.project.path, record.branch):
                if record.id in self.registry.handles:
                    await self.registry.stop(record.id)
                self.registry.state.sessions.pop(record.id, None)
                continue
            branch_ref = f"refs/heads/{record.branch}"
            head = await self.worktrees.resolve_ref(self.project.path, branch_ref)
            try:
                original_base = await self.worktrees.merge_base(
                    self.project.path, head, base_sha
                )
            except RuntimeError:
                original_base = base_sha
            timestamp = now_iso()
            artifact = WorkerArtifact(
                id=f"artifact-{uuid4().hex}",
                project=self.project.name,
                task_id=record.task_id or "unknown",
                session_record_id=record.id,
                checkout_id=self.repository_identity.checkout_id,
                lock_id=self.repository_identity.lock_id,
                worktree_path=record.cwd or "",
                branch=record.branch,
                base_ref=record.base_ref or base_ref,
                original_base_sha=record.base_sha or original_base,
                current_base_sha=record.base_sha or original_base,
                head_sha=head,
                status=WorkerArtifactStatus.ACTIVE
                if record.id in self.registry.handles
                else WorkerArtifactStatus.RETAINED,
                assignment=record.assignment or "recovered legacy worker",
                error=None,
                created_at=record.started_at,
                updated_at=timestamp,
            )
            record.artifact_id = artifact.id
            record.base_ref = artifact.base_ref
            record.base_sha = artifact.original_base_sha
            self.registry.state.worker_artifacts[artifact.id] = artifact
        self.registry.persist()

    async def _remove_terminal_worker_record(self, artifact: WorkerArtifact) -> None:
        if not artifact.session_record_id:
            return
        if artifact.session_record_id in self.registry.handles:
            await self.registry.stop(artifact.session_record_id)
        self.registry.state.sessions.pop(artifact.session_record_id, None)
        artifact.session_record_id = None

    async def _prune_unrecoverable_worker_records(self) -> None:
        for artifact in self.registry.state.worker_artifacts.values():
            if not artifact.session_record_id:
                continue
            record = self.registry.state.sessions.get(artifact.session_record_id)
            if record is None:
                artifact.session_record_id = None
            elif (
                artifact.session_record_id not in self.registry.handles
                and record.status in {SessionStatus.STOPPED, SessionStatus.FAILED}
            ):
                self.registry.state.sessions.pop(record.id, None)
                artifact.session_record_id = None
        artifact_sessions = {
            artifact.session_record_id
            for artifact in self.registry.state.worker_artifacts.values()
            if artifact.session_record_id
            and artifact.status not in {WorkerArtifactStatus.CLEANED, WorkerArtifactStatus.LOST}
        }
        for record in list(self.registry.state.sessions.values()):
            if (
                record.role is SessionRole.WORKER
                and record.project == self.project.name
                and record.id not in artifact_sessions
                and record.status in {SessionStatus.STOPPED, SessionStatus.FAILED}
            ):
                self.registry.state.sessions.pop(record.id, None)
        self.registry.persist()

    async def reconcile_repository_actions(self) -> None:
        nonterminal = {
            RepositoryActionStatus.QUEUED,
            RepositoryActionStatus.RUNNING,
            RepositoryActionStatus.WAITING_MANAGER,
            RepositoryActionStatus.INTERRUPTED,
        }
        for action in self.registry.state.repository_actions.values():
            if (
                action.status not in nonterminal
                or action.checkout_id != self.repository_identity.checkout_id
            ):
                continue
            if action.kind not in {
                RepositoryActionKind.REBASE,
                RepositoryActionKind.INTEGRATE,
                RepositoryActionKind.CLEANUP,
            }:
                continue
            artifacts = [
                self.registry.state.worker_artifacts[artifact_id]
                for artifact_id in action.payload.get("artifact_ids", [])
                if isinstance(artifact_id, str)
                and artifact_id in self.registry.state.worker_artifacts
            ]
            succeeded = (
                action.kind is RepositoryActionKind.CLEANUP
                and all(
                    artifact.status is WorkerArtifactStatus.CLEANED
                    for artifact in artifacts
                )
            ) or (
                action.kind is RepositoryActionKind.INTEGRATE
                and all(
                    artifact.status
                    in {WorkerArtifactStatus.INTEGRATED, WorkerArtifactStatus.CLEANED}
                    for artifact in artifacts
                )
            ) or (
                action.kind is RepositoryActionKind.REBASE
                and all(
                    artifact.status
                    in {
                        WorkerArtifactStatus.AWAITING_REVIEW,
                        WorkerArtifactStatus.INTEGRATED,
                        WorkerArtifactStatus.CLEANED,
                    }
                    for artifact in artifacts
                )
            )
            if not artifacts:
                action.status = RepositoryActionStatus.FAILED
                action.error = "worker artifacts no longer exist"
            elif succeeded:
                action.status = RepositoryActionStatus.SUCCEEDED
                action.error = None
            else:
                action.status = RepositoryActionStatus.FAILED
                action.error = "interrupted worker action requires manager review"
            action.updated_at = now_iso()
        self.registry.persist()

    async def await_reviews(self) -> None:
        while self._review_tasks:
            tasks = list(self._review_tasks.values())
            await asyncio.gather(*tasks, return_exceptions=True)

    async def clear_planning(self) -> None:
        tasks = list(self._planning_tasks.values()) + list(self._review_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._planning_tasks.clear()
        self._review_tasks.clear()
        self._task_activity.clear()
        self.registry.state.planning.pop(self.project.name, None)
        self._persist_activity()

    async def cancel_planning(self, task_id: str) -> None:
        planning = self._planning_tasks.pop(task_id, None)
        if planning is not None and not planning.done():
            planning.cancel()
            await asyncio.gather(planning, return_exceptions=True)
        self.registry.state.remove_planning_record(self.project.name, task_id)
        self._remove_activity(task_id)
        self.registry.persist()

    async def _run_planner(self, task: Task, backlog: Backlog, revision: str) -> None:
        planner: SessionHandle | None = None
        try:
            async with self.local_planners:
                planner = await self.registry.start(
                    SessionRole.PLANNER,
                    self.project.name,
                    self.project.path,
                    self.system_prompt(SessionRole.PLANNER),
                    task.id,
                    permission_policy="deny",
                )
                response = await self.registry.send(
                    planner,
                    await self._planning_request(task, backlog),
                    model=self.planner_model,
                )
                briefs = self._parse_plan(response_text(response), task, self.project.max_workers)
            current = self.registry.state.planning_record(self.project.name, task.id)
            if current is None or current.revision != revision:
                return
            base_ref, base_sha = await self._resolve_base()
            if current.base_ref != base_ref or current.base_sha != base_sha:
                current.status = PlanningStatus.PENDING
                current.briefs = ()
                current.error = "base branch advanced while planning"
                current.base_ref = base_ref
                current.base_sha = base_sha
                current.updated_at = now_iso()
                self.registry.persist()
                self._remove_activity(task.id)
                return
            current.status = PlanningStatus.READY
            current.briefs = tuple({"title": brief.title, "brief": brief.brief} for brief in briefs)
            current.error = None
            current.retry_at = None
            current.updated_at = now_iso()
            self.registry.persist()
            if task.id in self.registry.state.active_tasks.get(self.project.name, []):
                self._set_activity(task.id, "preparing", len(briefs))
            else:
                self._remove_activity(task.id)
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"planned {len(briefs)} worker task{'s' if len(briefs) != 1 else ''} "
                    f"for {task.id}",
                    NotificationLevel.SUCCESS,
                    category=NotificationCategory.TASK_LIFECYCLE,
                    task_id=task.id,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            current = self.registry.state.planning_record(self.project.name, task.id)
            if current is not None and current.revision == revision:
                current.status = PlanningStatus.FAILED
                current.error = str(exc)
                delay = min(60, 2 ** min(current.attempts, 6))
                current.retry_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                current.updated_at = now_iso()
                self.registry.persist()
                self._remove_activity(task.id)
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"planning attempt {current.attempts} failed for {task.id}; "
                        f"retrying: {exc}",
                        NotificationLevel.WARNING,
                        category=NotificationCategory.TASK_LIFECYCLE,
                        task_id=task.id,
                    )
                )
        finally:
            if planner is not None:
                await self.registry.stop(planner.record.id)
                self.registry.state.sessions.pop(planner.record.id, None)
                self.registry.persist()

    async def execute(self, task: Task, backlog: Backlog) -> None:
        async with self._task_lock(task.id):
            task = backlog.get(task.id)
            self.registry.state.add_active_task(self.project.name, task.id)
            self.registry.persist()
            if task.state is TaskState.QUEUED:
                task = backlog.transition(task.id, TaskState.STARTED)
            try:
                restored = [
                    handle
                    for handle in self.registry.handles.values()
                    if handle.record.role is SessionRole.WORKER
                    and handle.record.project == self.project.name
                    and handle.record.task_id == task.id
                ]
                if restored:
                    self._set_activity(task.id, "workers", len(restored))
                    task = await self._forward_feedback_to_workers(task, backlog)
                    worker_word = "worker session" if len(restored) == 1 else "worker sessions"
                    await self.notifications.publish(
                        Notification(
                            self.project.name,
                            f"reconnected {len(restored)} {worker_word}",
                            NotificationLevel.DECISION,
                            category=NotificationCategory.RECOVERY,
                            task_id=task.id,
                        )
                    )
                    results = await asyncio.gather(
                        *(
                            self._resume_worker(task, worker, index)
                            for index, worker in enumerate(restored, 1)
                        )
                    )
                    results.extend(
                        await self._retained_results(
                            task, {worker.record.id for worker in restored}
                        )
                    )
                else:
                    retained = await self._retained_results(task)
                    if retained:
                        task = await self._forward_feedback_to_workers(task, backlog)
                        results = retained
                        await self.notifications.publish(
                            Notification(
                                self.project.name,
                                f"recovered {len(retained)} retained worker branch"
                                f"{'es' if len(retained) != 1 else ''}",
                                NotificationLevel.DECISION,
                                category=NotificationCategory.RECOVERY,
                                task_id=task.id,
                            )
                        )
                    elif self._task_artifacts(task):
                        raise RuntimeError(
                            "retained worker artifacts exist but no owned worktree is recoverable"
                        )
                    else:
                        briefs = await self.ensure_plan(task, backlog)
                        if await self.refresh_plan_base(task):
                            briefs = await self.ensure_plan(task, backlog)
                        async with self.repository_lock:
                            isolated = await self.worktrees.can_isolate(self.project.path)
                        if self.worktrees.enabled and not isolated:
                            raise RuntimeError(
                                "worktree isolation is enabled but the project base is dirty or "
                                "has no commit"
                            )
                        if len(briefs) > 1 and not isolated:
                            briefs = briefs[:1]
                            await self.notifications.publish(
                                Notification(
                                    self.project.name,
                                    "worktree isolation unavailable; using one worker",
                                    NotificationLevel.DECISION,
                                    category=NotificationCategory.REPOSITORY_STATE,
                                    task_id=task.id,
                                )
                            )
                        task = await self._forward_feedback_to_workers(task, backlog)
                        self._set_activity(task.id, "workers", len(briefs))
                        results = await asyncio.gather(
                            *(
                                self._run_worker(task, brief, index)
                                for index, brief in enumerate(briefs, 1)
                            )
                        )
                escalations = [result.needs_input for result in results if result.needs_input]
                if escalations:
                    outcome = {
                        "completed": False,
                        "needs_input": True,
                        "notification": escalations[0],
                    }
                elif failures := [result.error for result in results if result.error]:
                    outcome = {
                        "completed": False,
                        "needs_input": False,
                        "notification": (
                            f"worker work requires resolution for {task.id}: {failures[0]}"
                        ),
                    }
                else:
                    await self._prepare_worker_artifacts(task, results)
                    self._set_activity(
                        task.id,
                        "reviewing",
                        reviewing_worker_ids=tuple(
                            result.worker_id for result in results if result.worker_id is not None
                        ),
                    )
                    self._start_background_review(task, backlog, results)
                    return
                await self._apply_outcome(task, backlog, outcome, results)
            except asyncio.CancelledError:
                current = backlog.get(task.id)
                if current.state is TaskState.STARTED:
                    backlog.transition(task.id, TaskState.QUEUED)
                self.registry.state.remove_active_task(self.project.name, task.id)
                self.registry.state.remove_waiting_task(self.project.name, task.id)
                self.registry.persist()
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"preempted {task.id}; returned to queue",
                        NotificationLevel.PENDING,
                        category=NotificationCategory.TASK_LIFECYCLE,
                        task_id=task.id,
                    )
                )
                self._remove_activity(task.id)
                raise
            except Exception as exc:
                self._retain_task_artifacts(task.id)
                self._remove_failed_task(task.id, backlog)
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"task {task.id} failed: {exc}",
                        NotificationLevel.ERROR,
                        category=NotificationCategory.FAILURE,
                        task_id=task.id,
                    )
                )
                self._remove_activity(task.id)

    async def forward(
        self,
        text: str,
        backlog: Backlog | None = None,
        candidates: list[Task] | None = None,
        effect_id: str | None = None,
    ) -> dict[str, Any]:
        await self.ensure_manager()
        task_context = [
            {"id": task.id, "title": task.title, "state": task.state.value}
            for task in (candidates or [])
        ]
        processing_input = not self._task_activity
        if processing_input:
            self._processing_input = True
            self._persist_activity()
        try:
            effect_marker = (
                f'<{ROUTE_EFFECT_TAG} id={json.dumps(effect_id)} />\n' if effect_id else ""
            )
            response = await self._send_manager(
                "User input routed to this project. Act autonomously. Respond with only JSON using "
                '{"notification":"1-2 sentences","needs_input":false,"target_task_id":null,'
                '"discovered_tasks":[]}. Set target_task_id when this input is feedback for one of '
                "the candidate tasks. Ask a concise question only when the target is genuinely "
                "ambiguous. Put every actionable implementation request in discovered_tasks, "
                "including one synthesized from the recent conversation. Never claim a task was "
                "persisted, queued, submitted, or created; the orchestrator reports persistence. "
                "Task kind must be one of feature, bug, investigation, or chore. Each discovered "
                "task may have title, description, kind, and priority. The route-effect marker is "
                "delivery metadata; do not repeat it in your response.\n"
                f"{effect_marker}Input:\n"
                f"{text}\nCandidate tasks: {json.dumps(task_context)}",
            )
        finally:
            if processing_input:
                self._processing_input = False
                self._persist_activity()
        outcome = self._parse_outcome(response_text(response))
        needs_input = bool(outcome.get("needs_input", False))
        message = str(outcome.get("notification") or "").strip()
        created = await self._record_discovered(outcome, backlog) if backlog is not None else []
        if not created and message and PERSISTENCE_CLAIM.search(message):
            message = "No task was persisted; the task queue is unchanged."
        if (message and not created) or needs_input:
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    message or "Manager needs input but did not provide a question.",
                    NotificationLevel.INPUT if needs_input else NotificationLevel.INFO,
                    needs_input=needs_input,
                    use_theme_foreground=not needs_input,
                    category=(
                        NotificationCategory.REQUIRED_INPUT
                        if needs_input
                        else NotificationCategory.MASTER_ANSWER
                    ),
                )
            )
        return outcome

    async def route_effect_evidence(self, effect_id: str) -> dict[str, str] | None:
        manager = self.manager
        if manager is None or manager.record.session_id is None:
            return None
        marker = f'<{ROUTE_EFFECT_TAG} id={json.dumps(effect_id)} />'

        async def inspect() -> tuple[dict[str, str] | None, bool]:
            messages = await manager.client.messages(manager.record.session_id)
            delivered = False
            for message in messages:
                info = message.get("info", message)
                role = info.get("role") if isinstance(info, dict) else None
                parts = message.get("parts", [])
                text = "\n".join(
                    str(part.get("text", ""))
                    for part in parts
                    if isinstance(part, dict) and part.get("type") == "text"
                )
                if role == "user" and marker in text:
                    delivered = True
                    continue
                if delivered and role == "assistant":
                    result = {
                        "session_record_id": manager.record.id,
                        "session_id": manager.record.session_id or "",
                    }
                    if isinstance(info, dict) and info.get("id") is not None:
                        result["message_id"] = str(info["id"])
                    return result, True
            return None, delivered

        try:
            evidence, delivered = await inspect()
            if evidence is not None:
                return evidence
            if delivered and manager.record.status is SessionStatus.BUSY:
                await self.registry.wait_until_idle(manager)
                evidence, _ = await inspect()
                return evidence
        except (TimeoutError, OpenCodeError):
            return None
        return None

    async def schedule(self, task: Task, active: list[Task]) -> ScheduleDecision:
        new_task = {"id": task.id, "title": task.title, "description": task.description}
        active_rows = [
            {
                "id": item.id,
                "title": item.title,
                "phase": self.task_phase(item.id),
                "planned_workers": self.task_planned_workers(item.id),
                "waiting_for_input": item.id
                in self.registry.state.waiting_tasks.get(self.project.name, []),
            }
            for item in active
        ]
        response = await self._send_manager(
            "A new user task arrived while this project has active work. Decide scheduling only; "
            "do not implement or re-plan either task. Respond with only JSON using "
            '{"action":"queue|parallel|interrupt","target_task_ids":[],"reason":"short"}. '
            "Use queue when active work should continue before this task. Use parallel only when "
            "the tasks are independent and separate workers can safely proceed. Use interrupt only "
            "when the new task is urgent or invalidates/conflicts with specific active tasks, and "
            "list those task IDs.\n"
            f"New task: {json.dumps(new_task)}\n"
            f"Active tasks: {json.dumps(active_rows)}\n"
            f"Project worker limit: {self.project.max_workers}"
        )
        return self._parse_schedule(response_text(response), {item.id for item in active})

    async def resume_waiting(self, text: str, task: Task, backlog: Backlog) -> None:
        async with self._task_lock(task.id):
            await self.ensure_manager()
            workers = [
                handle
                for handle in self.registry.handles.values()
                if handle.record.role is SessionRole.WORKER
                and handle.record.project == self.project.name
                and handle.record.task_id == task.id
            ]
            if workers:
                results = await asyncio.gather(
                    *(
                        self._continue_worker(task, worker, text, index)
                        for index, worker in enumerate(workers, 1)
                    )
                )
                results.extend(
                    await self._retained_results(task, {worker.record.id for worker in workers})
                )
                escalations = [result.needs_input for result in results if result.needs_input]
                if escalations:
                    outcome = {
                        "completed": False,
                        "needs_input": True,
                        "notification": escalations[0],
                    }
                elif failures := [result.error for result in results if result.error]:
                    outcome = {
                        "completed": False,
                        "needs_input": False,
                        "notification": (
                            f"worker work requires resolution for {task.id}: {failures[0]}"
                        ),
                    }
                else:
                    await self._prepare_worker_artifacts(task, results)
                    self._set_activity(
                        task.id,
                        "reviewing",
                        reviewing_worker_ids=tuple(
                            result.worker_id for result in results if result.worker_id is not None
                        ),
                    )
                    self._start_background_review(task, backlog, results)
                    return
                await self._apply_outcome(task, backlog, outcome, results)
                return
            results = await self._retained_results(task)
            if not results:
                raise RuntimeError("no owned retained worker worktree is available")
            branches = [
                {"branch": result.worktree.branch, "worktree": str(result.worktree.path)}
                for result in results
            ]
            await self._prepare_worker_artifacts(task, results)
            self._set_activity(
                task.id,
                "reviewing",
                reviewing_worker_ids=tuple(
                    result.worker_id for result in results if result.worker_id is not None
                ),
            )
            self._start_background_review(
                task,
                backlog,
                results,
                f"User answer: {text}\nRetained worker branches: {json.dumps(branches)}",
            )

    async def preempt_waiting(self, task: Task, backlog: Backlog) -> None:
        async with self._task_lock(task.id):
            for handle in tuple(self.registry.handles.values()):
                if (
                    handle.record.role is SessionRole.WORKER
                    and handle.record.project == self.project.name
                    and handle.record.task_id == task.id
                ):
                    await self.registry.stop(handle.record.id)
            current = backlog.get(task.id)
            if current.state is TaskState.STARTED:
                backlog.transition(task.id, TaskState.QUEUED)
            self.registry.state.remove_active_task(self.project.name, task.id)
            self.registry.state.remove_waiting_task(self.project.name, task.id)
            self.registry.persist()
            self._remove_activity(task.id)
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"preempted {task.id}; returned to queue",
                    NotificationLevel.PENDING,
                    category=NotificationCategory.TASK_LIFECYCLE,
                    task_id=task.id,
                )
            )

    def _task_artifacts(self, task: Task) -> list[WorkerArtifact]:
        return [
            artifact
            for artifact in self.registry.state.worker_artifacts.values()
            if artifact.project == self.project.name
            and artifact.task_id == task.id
            and artifact.status
            not in {WorkerArtifactStatus.CLEANED, WorkerArtifactStatus.LOST}
        ]

    async def _retained_results(
        self, task: Task, exclude: set[str] | None = None
    ) -> list[WorkerResult]:
        exclude = exclude or set()
        results: list[WorkerResult] = []
        for artifact in self._task_artifacts(task):
            if (
                artifact.session_record_id in exclude
                or artifact.status is WorkerArtifactStatus.ACTIVE
            ):
                continue
            worktree = Worktree(Path(artifact.worktree_path), artifact.branch)
            ownership = await self.worktrees.validate(
                self.project.path, worktree, artifact.lock_id
            )
            if not ownership.valid:
                artifact.error = ownership.reason
                artifact.updated_at = now_iso()
                self.registry.persist()
                continue
            results.append(
                WorkerResult(
                    WorkerBrief("retained worker branch", f"Recover task {task.id}"),
                    worktree,
                    "retained work requires manager inspection",
                    worker_id=artifact.session_record_id,
                )
            )
        return results

    async def _send_manager(self, text: str) -> dict[str, object]:
        manager = await self.ensure_manager()
        async with self._manager_lock:
            return await self.registry.send(manager, text, model=self.manager_model)

    async def _run_worker(self, task: Task, brief: WorkerBrief, index: int) -> WorkerResult:
        async with self.global_workers, self.local_workers:
            worktree: Worktree | None = None
            worker: SessionHandle | None = None
            artifact: WorkerArtifact | None = None
            retain_worker = False
            repository_held = False
            try:
                plan = self.registry.state.planning_record(self.project.name, task.id)
                base_ref, base_sha = await self._resolve_base()
                if plan is not None and (
                    plan.base_ref != base_ref or plan.base_sha != base_sha
                ):
                    raise RuntimeError(
                        "base branch advanced after planning; dispatch was cancelled"
                    )
                if not self.worktrees.enabled:
                    await self.repository_lock.acquire()
                    repository_held = True
                    worktree = await self.worktrees.create(
                        self.project.name, self.project.path, task.id, index, base_sha
                    )
                else:
                    worktree = self.worktrees.reserve(self.project.name, task.id, index)
                    timestamp = now_iso()
                    artifact = WorkerArtifact(
                        id=f"artifact-{uuid4().hex}",
                        project=self.project.name,
                        task_id=task.id,
                        session_record_id=None,
                        checkout_id=self.repository_identity.checkout_id,
                        lock_id=self.repository_identity.lock_id,
                        worktree_path=str(worktree.path),
                        branch=worktree.branch,
                        base_ref=base_ref,
                        original_base_sha=base_sha,
                        current_base_sha=base_sha,
                        head_sha=base_sha,
                        status=WorkerArtifactStatus.ACTIVE,
                        assignment=brief.title,
                        error=None,
                        created_at=timestamp,
                        updated_at=timestamp,
                    )
                    self.registry.state.worker_artifacts[artifact.id] = artifact
                    self.registry.persist()
                    async with self.repositories.lease((self.repository_identity.lock_id,)):
                        worktree = await self.worktrees.create(
                            self.project.name,
                            self.project.path,
                            task.id,
                            index,
                            base_sha,
                            planned=worktree,
                        )
                worker = await self.registry.start(
                    SessionRole.WORKER,
                    self.project.name,
                    worktree.path,
                    self.system_prompt(SessionRole.WORKER),
                    task.id,
                    worktree.branch,
                    artifact_id=artifact.id if artifact else None,
                    base_ref=base_ref,
                    base_sha=base_sha,
                )
                if artifact is not None:
                    artifact.session_record_id = worker.record.id
                    artifact.updated_at = now_iso()
                worker.record.assignment = f"worker:{index} → {brief.title}"
                self.registry.persist()
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"worker:{index} started → {brief.title}",
                        NotificationLevel.ACTIVE,
                        category=NotificationCategory.WORKER_PROGRESS,
                        task_id=task.id,
                        worker_id=worker.record.id,
                    )
                )
                response = await self.registry.send(
                    worker,
                    f"Parent task: {task.title}\n\nWorker brief: {brief.brief}\n\n"
                    f"User feedback: {self._feedback_prompt(task)}\n\n"
                    f"Branch: {worktree.branch}\nWorktree: {worktree.path}\n"
                    f"Configured base ref: {base_ref}\n\n"
                    "Completion gate: after committing and before reporting completion, run "
                    "`git fetch --all --prune` and `git rebase "
                    f"{base_ref}`. Resolve the rebase before returning. If either command fails "
                    "or conflicts, preserve the branch for resolution and return only the "
                    "needs_manager JSON; do not request review or report completion.",
                    model=self.worker_model,
                )
                output = response_text(response)
                for _ in range(3):
                    question = self._worker_question(output)
                    if question is None:
                        break
                    guidance_response = await self._send_manager(
                        f"Worker {index} on task {task.id} needs guidance: {question}\n"
                        "Respond with only JSON: "
                        '{"needs_input":false,"guidance":"direct concise answer",'
                        '"notification":"user-facing question when needed"}. '
                        "Set needs_input=true only when the decision truly requires the user."
                    )
                    guidance_outcome = self._parse_outcome(response_text(guidance_response))
                    if bool(guidance_outcome.get("needs_input", False)):
                        retain_worker = True
                        message = str(
                            guidance_outcome.get("notification")
                            or guidance_outcome.get("guidance")
                            or question
                        )
                        return WorkerResult(
                            brief,
                            worktree,
                            output,
                            worker_id=worker.record.id,
                            needs_input=message,
                        )
                    guidance = str(guidance_outcome.get("guidance") or "").strip()
                    if not guidance:
                        guidance = response_text(guidance_response)
                    response = await self.registry.send(
                        worker,
                        f"Manager guidance: {guidance}\nContinue the brief and finish if possible.",
                        model=self.worker_model,
                    )
                    output = response_text(response)
                if self._worker_question(output) is not None:
                    return WorkerResult(
                        brief,
                        worktree,
                        output,
                        "worker still needs manager guidance after three attempts",
                        worker.record.id,
                    )
                result = WorkerResult(brief, worktree, output, worker_id=worker.record.id)
                if artifact is not None:
                    await self._prepare_worker_artifacts(task, [result])
                    retain_worker = True
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"worker:{index} completed → {brief.title}",
                        NotificationLevel.SUCCESS,
                        category=NotificationCategory.WORKER_PROGRESS,
                        task_id=task.id,
                        worker_id=worker.record.id,
                    )
                )
                if artifact is not None:
                    artifact.head_sha = await self.worktrees.head(worktree.path)
                    artifact.status = WorkerArtifactStatus.AWAITING_REVIEW
                    artifact.updated_at = now_iso()
                    self.registry.persist()
                # Keep the worker available until the independent review gate closes.
                retain_worker = True
                return result
            except asyncio.CancelledError:
                if artifact is not None:
                    artifact.status = WorkerArtifactStatus.RETAINED
                    artifact.error = "worker was cancelled before review"
                    artifact.updated_at = now_iso()
                    self.registry.persist()
                raise
            except Exception as exc:
                if artifact is not None:
                    if artifact.status is not WorkerArtifactStatus.CONFLICTED:
                        artifact.status = WorkerArtifactStatus.RETAINED
                    artifact.error = str(exc)
                    artifact.updated_at = now_iso()
                    self.registry.persist()
                elif worker is None and worktree is not None:
                    with suppress(RuntimeError):
                        await self.worktrees.remove(self.project.path, worktree)
                return WorkerResult(
                    brief,
                    worktree or Worktree(self.project.path, "current"),
                    "",
                    str(exc),
                )
            finally:
                try:
                    if worker is not None and not retain_worker:
                        await self.registry.stop(worker.record.id)
                finally:
                    if repository_held:
                        self.repository_lock.release()

    async def _continue_worker(
        self,
        task: Task,
        worker: SessionHandle,
        text: str,
        index: int,
    ) -> WorkerResult:
        brief = WorkerBrief(f"continued worker {index}", f"Continue task {task.id}")
        if not worker.record.cwd or not worker.record.branch:
            raise RuntimeError("worker session has no owned branch/worktree")
        worktree = Worktree(
            Path(worker.record.cwd),
            worker.record.branch,
        )
        retain_worker = False
        try:
            response = await self.registry.send(
                worker,
                f"User answer to the pending decision: {text}\n"
                "Continue the existing brief, verify it, commit the branch, then fetch and "
                "rebase onto "
                f"{worker.record.base_ref or 'the configured base ref'} before returning. "
                "Return the result only then. "
                "If that fails or conflicts, preserve the branch and return needs_manager JSON.",
                model=self.worker_model,
            )
            output = response_text(response)
            question = self._worker_question(output)
            if question is not None:
                retain_worker = True
                return WorkerResult(
                    brief,
                    worktree,
                    output,
                    worker_id=worker.record.id,
                    needs_input=question,
                )
            return WorkerResult(brief, worktree, output, worker_id=worker.record.id)
        except Exception as exc:
            return WorkerResult(brief, worktree, "", str(exc), worker.record.id)
        finally:
            if not retain_worker:
                await self.registry.stop(worker.record.id)

    async def _resume_worker(self, task: Task, worker: SessionHandle, index: int) -> WorkerResult:
        brief = WorkerBrief(f"recovered worker {index}", f"Resume task {task.id}")
        if not worker.record.cwd or not worker.record.branch:
            raise RuntimeError("worker session has no owned branch/worktree")
        worktree = Worktree(
            Path(worker.record.cwd),
            worker.record.branch,
        )
        retain_worker = False
        try:
            response = await self.registry.send(
                worker,
                "Master restarted and reconnected. Finish the existing brief, verify the work, "
                "commit "
                "the current branch, then fetch and rebase onto "
                f"{worker.record.base_ref or 'the configured base ref'} before returning. "
                "If that fails "
                "or conflicts, preserve the branch and return needs_manager JSON.",
                model=self.worker_model,
            )
            output = response_text(response)
            question = self._worker_question(output)
            if question is not None:
                retain_worker = True
                return WorkerResult(
                    brief,
                    worktree,
                    output,
                    worker_id=worker.record.id,
                    needs_input=question,
                )
            return WorkerResult(brief, worktree, output, worker_id=worker.record.id)
        except Exception as exc:
            return WorkerResult(brief, worktree, "", str(exc), worker.record.id)
        finally:
            if not retain_worker:
                await self.registry.stop(worker.record.id)

    async def _clean_worktrees(self, results: list[WorkerResult]) -> None:
        for result in results:
            artifact = self._artifact_for_result(result)
            if artifact is not None:
                await self._cleanup_artifact(artifact)
                continue
            try:
                await self.worktrees.remove(self.project.path, result.worktree)
                if result.worker_id:
                    await self.registry.stop(result.worker_id)
            except RuntimeError as exc:
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"worktree retained: {exc}",
                        NotificationLevel.ERROR,
                        category=NotificationCategory.FAILURE,
                    )
                )

    def _artifact_for_result(self, result: WorkerResult) -> WorkerArtifact | None:
        if result.worker_id:
            record = self.registry.state.sessions.get(result.worker_id)
            if record is not None and record.artifact_id:
                artifact = self.registry.state.worker_artifacts.get(record.artifact_id)
                if artifact is not None:
                    return artifact
        return next(
            (
                artifact
                for artifact in self.registry.state.worker_artifacts.values()
                if artifact.project == self.project.name
                and artifact.branch == result.worktree.branch
            ),
            None,
        )

    def _repository_action(
        self,
        kind: RepositoryActionKind,
        artifacts: list[WorkerArtifact],
        payload: dict[str, object] | None = None,
    ) -> RepositoryAction:
        timestamp = now_iso()
        task_refs = tuple(
            dict.fromkeys(
                (artifact.project, artifact.task_id) for artifact in artifacts
            )
        )
        action = RepositoryAction(
            id=f"action-{uuid4().hex}",
            kind=kind,
            status=RepositoryActionStatus.QUEUED,
            checkout_id=self.repository_identity.checkout_id,
            participant_lock_ids=(self.repository_identity.lock_id,),
            owner_session_record_id=None,
            gate_id=None,
            task_refs=tuple(TaskRef(project, task_id) for project, task_id in task_refs),
            payload={"artifact_ids": [artifact.id for artifact in artifacts], **(payload or {})},
            result={},
            error=None,
            created_at=timestamp,
            updated_at=timestamp,
        )
        self.registry.state.repository_actions[action.id] = action
        self.registry.persist()
        return action

    async def _prepare_worker_artifacts(
        self, task: Task, results: list[WorkerResult]
    ) -> None:
        artifacts = [
            artifact
            for result in results
            for artifact in [self._artifact_for_result(result)]
            if artifact is not None
        ]
        for artifact in {artifact.id: artifact for artifact in artifacts}.values():
            worktree = Worktree(Path(artifact.worktree_path), artifact.branch)
            ownership = await self.worktrees.validate(
                self.project.path, worktree, artifact.lock_id
            )
            if not ownership.valid:
                artifact.status = WorkerArtifactStatus.RETAINED
                artifact.error = ownership.reason
                artifact.updated_at = now_iso()
                self.registry.persist()
                raise RuntimeError(
                    f"worker artifact {artifact.id} is not owned: {ownership.reason}"
                )

            async with self.repositories.lease((artifact.lock_id,)):
                dirty = await self.worktrees.status(worktree.path)
                if dirty:
                    handle = await self._artifact_worker(artifact)
                    await self.registry.send(
                        handle,
                        "Commit all completed work on the current worker branch now. "
                        "Do not modify the base checkout.",
                        model=self.worker_model,
                    )
                    dirty = await self.worktrees.status(worktree.path)
                if dirty:
                    artifact.status = WorkerArtifactStatus.RETAINED
                    artifact.error = "worker worktree remains uncommitted"
                    artifact.updated_at = now_iso()
                    self.registry.persist()
                    raise RuntimeError(artifact.error)

                latest_base = await self.worktrees.resolve_ref(
                    self.project.path, artifact.base_ref
                )
                artifact.head_sha = await self.worktrees.head(worktree.path)
                if artifact.current_base_sha != latest_base:
                    await self._rebase_artifact(artifact, worktree, latest_base)
                artifact.head_sha = await self.worktrees.head(worktree.path)
                artifact.current_base_sha = latest_base
                artifact.status = WorkerArtifactStatus.AWAITING_REVIEW
                artifact.error = None
                artifact.updated_at = now_iso()
                self.registry.persist()

    async def _artifact_worker(self, artifact: WorkerArtifact) -> SessionHandle:
        if artifact.session_record_id:
            handle = self.registry.handles.get(artifact.session_record_id)
            if handle is not None:
                return handle
            stale = self.registry.state.sessions.get(artifact.session_record_id)
            if stale is not None:
                stale.artifact_id = None
        handle = await self.registry.start(
            SessionRole.WORKER,
            self.project.name,
            Path(artifact.worktree_path),
            self.system_prompt(SessionRole.WORKER),
            artifact.task_id,
            artifact.branch,
            artifact_id=artifact.id,
            base_ref=artifact.base_ref,
            base_sha=artifact.current_base_sha,
        )
        artifact.session_record_id = handle.record.id
        artifact.updated_at = now_iso()
        self.registry.persist()
        return handle

    async def _rebase_artifact(
        self, artifact: WorkerArtifact, worktree: Worktree, latest_base: str
    ) -> None:
        action = self._repository_action(
            RepositoryActionKind.REBASE,
            [artifact],
            {"from": artifact.current_base_sha, "to": latest_base},
        )
        artifact.status = WorkerArtifactStatus.REBASING
        artifact.updated_at = now_iso()
        action.status = RepositoryActionStatus.RUNNING
        action.updated_at = artifact.updated_at
        self.registry.persist()
        try:
            await self.worktrees.rebase(worktree.path, latest_base)
        except RuntimeError as exc:
            artifact.status = WorkerArtifactStatus.CONFLICTED
            artifact.error = str(exc)
            action.status = RepositoryActionStatus.WAITING_MANAGER
            action.error = str(exc)
            action.updated_at = artifact.updated_at = now_iso()
            self.registry.persist()
            raise RuntimeError(
                f"rebase unresolved in worker worktree {worktree.path}; "
                "branch retained for resolution"
            ) from exc
        if await self.worktrees.rebase_in_progress(worktree.path):
            action.status = RepositoryActionStatus.FAILED
            action.error = "rebase remains in progress after manager recovery"
            artifact.status = WorkerArtifactStatus.CONFLICTED
            artifact.error = action.error
            action.updated_at = artifact.updated_at = now_iso()
            self.registry.persist()
            raise RuntimeError(action.error)
        if await self.worktrees.status(worktree.path):
            action.status = RepositoryActionStatus.FAILED
            action.error = "worker worktree is dirty after rebase"
            artifact.status = WorkerArtifactStatus.RETAINED
            artifact.error = action.error
            action.updated_at = artifact.updated_at = now_iso()
            self.registry.persist()
            raise RuntimeError(action.error)
        artifact.current_base_sha = latest_base
        artifact.head_sha = await self.worktrees.head(worktree.path)
        artifact.status = WorkerArtifactStatus.AWAITING_REVIEW
        artifact.error = None
        artifact.updated_at = now_iso()
        action.status = RepositoryActionStatus.SUCCEEDED
        action.result = {"base_sha": latest_base, "head_sha": artifact.head_sha}
        action.error = None
        action.updated_at = artifact.updated_at
        self.registry.persist()

    async def _review_and_integrate(
        self,
        task: Task,
        results: list[WorkerResult],
        review_context: str | None = None,
    ) -> dict[str, Any]:
        artifacts = [
            artifact
            for result in results
            for artifact in [self._artifact_for_result(result)]
            if artifact is not None
        ]
        self._set_activity(
            task.id,
            "reviewing",
            reviewing_worker_ids=tuple(
                result.worker_id for result in results if result.worker_id is not None
            ),
        )
        review = await self._run_reviewer(task, results, review_context)
        if review.get("review_failure"):
            return {
                "completed": False,
                "needs_input": False,
                "notification": str(review["notification"]),
            }
        if not bool(review.get("approved", review.get("completed", False))):
            findings = str(
                review.get("findings") or review.get("notification") or "review rejected"
            )
            try:
                revised = await self._revise_workers(task, results, findings)
                await self._prepare_worker_artifacts(task, revised)
            except Exception as exc:
                return {
                    "completed": False,
                    "needs_input": False,
                    "notification": f"review revision failed: {exc}",
                }
            return await self._review_and_integrate(task, revised, review_context)

        action = self._repository_action(RepositoryActionKind.INTEGRATE, artifacts)
        refresh_required = False
        async with self.repositories.lease((self.repository_identity.lock_id,)):
            latest = (
                await self.worktrees.resolve_ref(self.project.path, artifacts[0].base_ref)
                if artifacts
                else (await self._resolve_base())[1]
            )
            stale = [artifact for artifact in artifacts if artifact.current_base_sha != latest]
            if stale:
                action.status = RepositoryActionStatus.CANCELLED
                action.error = "base advanced before integration; returning to rebase and review"
                action.updated_at = now_iso()
                self.registry.persist()
                refresh_required = True
            else:
                self._set_activity(task.id, "integrating")
                action.status = RepositoryActionStatus.RUNNING
                action.updated_at = now_iso()
                self.registry.persist()
                try:
                    outcome = await self._run_integrator(task, results)
                    if outcome.get("completed"):
                        action.status = RepositoryActionStatus.RUNNING
                        action.updated_at = now_iso()
                        self.registry.persist()
                        await self._fast_forward_artifacts(artifacts)
                        await self._verify_integrated_artifacts(results)
                        action.status = RepositoryActionStatus.SUCCEEDED
                        action.result = {"base_sha": (await self._resolve_base())[1]}
                        action.error = None
                    else:
                        action.status = RepositoryActionStatus.FAILED
                        action.error = str(
                            outcome.get("notification") or "integration was not completed"
                        )
                    action.updated_at = now_iso()
                    self.registry.persist()
                    return outcome
                except Exception as exc:
                    if str(exc) == "base advanced; rebase and review are required":
                        action.status = RepositoryActionStatus.CANCELLED
                        action.error = str(exc)
                        action.updated_at = now_iso()
                        self.registry.persist()
                        refresh_required = True
                    else:
                        action.status = RepositoryActionStatus.FAILED
                        action.error = str(exc)
                        action.updated_at = now_iso()
                        self.registry.persist()
                        return {
                            "completed": False,
                            "needs_input": False,
                            "notification": f"integration failed: {exc}",
                        }
                action.updated_at = now_iso()
                self.registry.persist()
                if not refresh_required:
                    return outcome
        if refresh_required:
            await self._prepare_worker_artifacts(task, results)
            return await self._review_and_integrate(task, results, review_context)
        raise RuntimeError("integration preparation failed")

    async def _run_reviewer(
        self, task: Task, results: list[WorkerResult], review_context: str | None
    ) -> dict[str, Any]:
        reviewer: SessionHandle | None = None
        try:
            reviewer = await self.registry.start(
                SessionRole.REVIEWER,
                self.project.name,
                self.project.path,
                self.system_prompt(SessionRole.REVIEWER),
                task.id,
                permission_policy=review_tool_policy(
                    (self.project.path, *(result.worktree.path for result in results))
                ),
            )
            request = await self._review_request(task, results)
            if review_context:
                request = f"{review_context}\n\n{request}"
            response = await self.registry.send(reviewer, request, model=self.reviewer_model)
            return self._parse_outcome(response_text(response))
        except Exception as exc:
            return {
                "approved": False,
                "review_failure": True,
                "notification": f"reviewer failed: {exc}",
            }
        finally:
            if reviewer is not None:
                await self.registry.stop(reviewer.record.id)

    async def _run_integrator(self, task: Task, results: list[WorkerResult]) -> dict[str, Any]:
        integrator: SessionHandle | None = None
        try:
            integrator = await self.registry.start(
                SessionRole.INTEGRATOR,
                self.project.name,
                self.project.path,
                self.system_prompt(SessionRole.INTEGRATOR),
                task.id,
                permission_policy=review_tool_policy(
                    (self.project.path, *(result.worktree.path for result in results))
                ),
            )
            response = await self.registry.send(
                integrator, self._integration_request(task, results), model=self.integrator_model
            )
            return self._parse_outcome(response_text(response))
        finally:
            if integrator is not None:
                await self.registry.stop(integrator.record.id)

    async def _run_rebase_recovery(self, request: str) -> None:
        integrator: SessionHandle | None = None
        try:
            integrator = await self.registry.start(
                SessionRole.INTEGRATOR,
                self.project.name,
                self.project.path,
                self.system_prompt(SessionRole.INTEGRATOR),
            )
            await self.registry.send(integrator, request, model=self.integrator_model)
        finally:
            if integrator is not None:
                await self.registry.stop(integrator.record.id)

    async def _revise_workers(
        self, task: Task, results: list[WorkerResult], findings: str
    ) -> list[WorkerResult]:
        revised: list[WorkerResult] = []
        for index, result in enumerate(results, 1):
            artifact = self._artifact_for_result(result)
            worker_id = artifact.session_record_id if artifact is not None else result.worker_id
            if not worker_id:
                raise RuntimeError(
                    f"no worker session is available to revise {result.worktree.branch}"
                )
            worker = self.registry.handles.get(worker_id)
            if worker is None and artifact is not None:
                worker = await self._artifact_worker(artifact)
            if worker is None:
                raise RuntimeError(f"worker session is unavailable for {result.worktree.branch}")
            response = await self.registry.send(
                worker,
                f"Independent reviewer findings:\n{findings}\n\nRevise the current branch, run "
                "relevant checks, commit the fix, and return the concise result.",
                model=self.worker_model,
            )
            output = response_text(response)
            if self._worker_question(output) is not None:
                raise RuntimeError(
                    f"worker {index} requested manager guidance during review revision"
                )
            if artifact is not None:
                artifact.head_sha = await self.worktrees.head(result.worktree.path)
                artifact.status = WorkerArtifactStatus.AWAITING_REVIEW
                artifact.error = None
                artifact.updated_at = now_iso()
            revised.append(
                WorkerResult(result.brief, result.worktree, output, worker_id=worker.record.id)
            )
        self.registry.persist()
        return revised

    async def _fast_forward_artifacts(self, artifacts: list[WorkerArtifact]) -> None:
        for artifact in {artifact.id: artifact for artifact in artifacts}.values():
            branch_head = await self.worktrees.resolve_ref(
                self.project.path, f"refs/heads/{artifact.branch}"
            )
            if artifact.head_sha and branch_head != artifact.head_sha:
                raise RuntimeError("worker branch changed after review")
            head = artifact.head_sha or branch_head
            await self.worktrees.fast_forward(
                self.project.path,
                artifact.base_ref,
                artifact.current_base_sha,
                head,
            )

    async def _verify_integrated_artifacts(self, results: list[WorkerResult]) -> None:
        artifacts = [
            artifact
            for result in results
            for artifact in [self._artifact_for_result(result)]
            if artifact is not None
        ]
        for artifact in {artifact.id: artifact for artifact in artifacts}.values():
            latest = await self.worktrees.resolve_ref(self.project.path, artifact.base_ref)
            head = artifact.head_sha or await self.worktrees.resolve_ref(
                self.project.path, f"refs/heads/{artifact.branch}"
            )
            if not await self.worktrees.is_ancestor(self.project.path, head, latest):
                artifact.status = WorkerArtifactStatus.RETAINED
                artifact.error = "worker head is not represented in base history"
                artifact.updated_at = now_iso()
                self.registry.persist()
                raise RuntimeError(
                    f"integration verification failed for worker branch {artifact.branch}"
                )
            artifact.head_sha = head
            artifact.current_base_sha = latest
            artifact.status = WorkerArtifactStatus.INTEGRATED
            artifact.error = None
            artifact.updated_at = now_iso()
        self.registry.persist()

    async def _cleanup_artifact(self, artifact: WorkerArtifact) -> None:
        action = self._repository_action(RepositoryActionKind.CLEANUP, [artifact])
        try:
            if artifact.session_record_id:
                await self.registry.stop(artifact.session_record_id)
            async with self.repositories.lease((artifact.lock_id,)):
                latest = await self.worktrees.resolve_ref(self.project.path, artifact.base_ref)
                artifact.status = WorkerArtifactStatus.CLEANING
                artifact.updated_at = action.updated_at = now_iso()
                action.status = RepositoryActionStatus.RUNNING
                self.registry.persist()
                if not artifact.head_sha or not await self.worktrees.is_ancestor(
                    self.project.path, artifact.head_sha, latest
                ):
                    raise RuntimeError(
                        f"refusing cleanup before integration is verified for {artifact.branch}"
                    )
                await self.worktrees.safe_remove(
                    self.project.path,
                    Worktree(Path(artifact.worktree_path), artifact.branch),
                    latest,
                    artifact.lock_id,
                )
                record = (
                    self.registry.state.sessions.get(artifact.session_record_id)
                    if artifact.session_record_id
                    else None
                )
                if record is not None:
                    record.cwd = None
                    record.branch = None
                    record.artifact_id = None
                    self.registry.state.sessions.pop(record.id, None)
                artifact.session_record_id = None
                artifact.status = WorkerArtifactStatus.CLEANED
                artifact.error = None
                artifact.updated_at = action.updated_at = now_iso()
                action.status = RepositoryActionStatus.SUCCEEDED
                action.result = {"base_sha": latest}
                self.registry.persist()
        except Exception as exc:
            artifact.status = WorkerArtifactStatus.RETAINED
            artifact.error = str(exc)
            artifact.updated_at = action.updated_at = now_iso()
            action.status = RepositoryActionStatus.FAILED
            action.error = str(exc)
            self.registry.persist()
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"worktree retained: {exc}",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                    task_id=artifact.task_id,
                )
            )

    async def commit_repository_changes(
        self, action_id: str, inventory: list[dict[str, object]]
    ) -> str:
        response = await self._send_manager(
            "Repository maintenance action "
            f"{action_id}: commit the currently pending user changes. Review the complete status "
            "and diffs with tools, group related changes into coherent new commits with "
            "descriptive "
            "messages, commit initialized submodules deepest-first, then commit parent gitlinks. "
            "Do not amend or rewrite existing history. Verify every listed repository is clean.\n"
            f"Inventory: {json.dumps(inventory, sort_keys=True)}"
        )
        return response_text(response)

    async def _record_discovered(self, outcome: dict[str, Any], backlog: Backlog) -> list[Task]:
        rows = outcome.get("discovered_tasks", [])
        if not isinstance(rows, list):
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    "manager task discovery was rejected: discovered_tasks must be a list",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            return []
        created: list[Task] = []
        for index, row in enumerate(rows, 1):
            if not isinstance(row, dict) or not row.get("title"):
                await self._task_rejected(index, "missing title")
                continue
            try:
                kind = self._task_kind(row.get("kind", TaskKind.INVESTIGATION.value))
                priority = self._task_priority(row.get("priority", 50))
                discovered = Task.create(
                    str(row["title"]),
                    str(row.get("description", "")),
                    kind,
                    TaskSource.MANAGER,
                    priority,
                )
                backlog.add(discovered)
                created.append(discovered)
            except (KeyError, TypeError, ValueError) as exc:
                await self._task_rejected(index, str(exc), str(row.get("title", "")))
                continue
        for task in created:
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"queued {task.id}: {task.title}",
                    NotificationLevel.PENDING,
                    category=NotificationCategory.TASK_LIFECYCLE,
                    task_id=task.id,
                )
            )
        return created

    async def _task_rejected(self, index: int, reason: str, title: str = "") -> None:
        label = f" {title!r}" if title else f" #{index}"
        await self.notifications.publish(
            Notification(
                self.project.name,
                f"manager task{label} was not persisted: {reason}",
                NotificationLevel.ERROR,
                category=NotificationCategory.FAILURE,
            )
        )

    @staticmethod
    def _task_priority(value: object) -> int:
        if isinstance(value, str):
            normalized = value.strip().casefold()
            if normalized in PRIORITY_LABELS:
                return PRIORITY_LABELS[normalized]
            value = normalized
        return min(99, max(0, int(value)))

    @staticmethod
    def _task_kind(value: object) -> TaskKind:
        normalized = str(value).strip().casefold()
        if normalized in TASK_KIND_ALIASES:
            return TASK_KIND_ALIASES[normalized]
        return TaskKind(normalized)

    async def _apply_outcome(
        self,
        task: Task,
        backlog: Backlog,
        outcome: dict[str, Any],
        results: list[WorkerResult],
    ) -> None:
        completed = bool(outcome.get("completed", False))
        needs_input = bool(outcome.get("needs_input", False)) and not completed
        message = str(outcome.get("notification") or f"reviewed {task.id}")
        if completed:
            backlog.transition(task.id, TaskState.DONE)
            self.registry.state.remove_active_task(self.project.name, task.id)
            self.registry.state.remove_waiting_task(self.project.name, task.id)
            self.registry.persist()
            self._set_activity(task.id, "cleaning")
            await self._clean_worktrees(results)
            self._remove_activity(task.id)
            self.registry.state.remove_planning_record(self.project.name, task.id)
        elif needs_input:
            self.registry.state.add_waiting_task(self.project.name, task.id)
            self._set_activity(task.id, "waiting")
        else:
            self._retain_task_artifacts(task.id)
            self._remove_failed_task(task.id, backlog)
        self.registry.persist()
        level = (
            NotificationLevel.SUCCESS
            if completed
            else NotificationLevel.INPUT
            if needs_input
            else NotificationLevel.ERROR
        )
        await self.notifications.publish(
            Notification(
                self.project.name,
                message,
                level,
                needs_input=needs_input,
                context_id=task.id,
                category=(
                    NotificationCategory.COMPLETION
                    if completed
                    else NotificationCategory.REQUIRED_INPUT
                    if needs_input
                    else NotificationCategory.FAILURE
                ),
                task_id=task.id,
            )
        )
        if needs_input:
            self.registry.persist()
        await self._record_discovered(outcome, backlog)

    def _retain_task_artifacts(self, task_id: str) -> None:
        for artifact in self.registry.state.worker_artifacts.values():
            if (
                artifact.project == self.project.name
                and artifact.task_id == task_id
                and artifact.status
                in {WorkerArtifactStatus.AWAITING_REVIEW, WorkerArtifactStatus.ACTIVE}
            ):
                artifact.status = WorkerArtifactStatus.RETAINED
                artifact.error = "task failed before integration"
                artifact.updated_at = now_iso()

    def _remove_failed_task(self, task_id: str, backlog: Backlog) -> None:
        try:
            current = backlog.get(task_id)
        except KeyError:
            pass
        else:
            if current.state is TaskState.QUEUED:
                current = backlog.transition(task_id, TaskState.STARTED)
            if current.state is TaskState.STARTED:
                backlog.transition(task_id, TaskState.FAILED)
        backlog.remove_failed()
        self.registry.state.remove_active_task(self.project.name, task_id)
        self.registry.state.remove_waiting_task(self.project.name, task_id)
        self.registry.state.remove_planning_record(self.project.name, task_id)
        self.registry.persist()
        self._remove_activity(task_id)

    async def _planning_request(self, task: Task, backlog: Backlog) -> str:
        _, base_sha = await self._resolve_base()
        snapshot = {
            "project": self.project.name,
            "path": str(self.project.path),
            "base_commit": base_sha,
            "task": {
                "id": task.id,
                "title": task.title,
                "description": task.description,
                "kind": task.kind.value,
                "priority": task.priority,
                "feedback": [item.text for item in task.feedback],
            },
            "backlog": [
                {"id": item.id, "title": item.title, "state": item.state.value}
                for item in backlog.load()
                if item.id != task.id
            ][:20],
            "worker_limit": self.project.max_workers,
        }
        return f"""Plan this task for at most {self.project.max_workers} parallel workers from
this immutable snapshot:
{json.dumps(snapshot, sort_keys=True)}

Respond with only JSON:
{{"tasks":[{{"title":"short name","brief":"complete self-contained implementation brief"}}]}}
Use one worker when parallel branches would overlap or the task is small.
"""

    async def _resolve_base(self) -> tuple[str, str]:
        if not self.repository_identity.is_git:
            return "HEAD", "0" * 40
        configured = self.project.base_branch or self._base_ref
        base_ref, base_sha = await self.worktrees.resolve_base(self.project.path, configured)
        self._base_ref = base_ref
        return base_ref, base_sha

    @staticmethod
    def _plan_revision(task: Task) -> str:
        payload = {
            "title": task.title,
            "description": task.description,
            "kind": task.kind.value,
            "feedback": [{"id": item.id, "text": item.text} for item in task.feedback],
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    async def _forward_feedback_to_workers(self, task: Task, backlog: Backlog) -> Task:
        forwarded = 0
        for feedback in task.feedback:
            if feedback.status is FeedbackStatus.WORKER:
                continue
            backlog.update_feedback(task.id, feedback.id, FeedbackStatus.WORKER)
            forwarded += 1
        if forwarded:
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"forwarded {forwarded} feedback item{'s' if forwarded != 1 else ''} "
                    f"to workers for {task.id}",
                    NotificationLevel.DECISION,
                    category=NotificationCategory.WORKER_PROGRESS,
                    task_id=task.id,
                )
            )
        return backlog.get(task.id)

    @staticmethod
    def _feedback_prompt(task: Task) -> str:
        if not task.feedback:
            return "none"
        return " | ".join(item.text for item in task.feedback)

    async def _review_request(self, task: Task, results: list[WorkerResult]) -> str:
        result_data: list[dict[str, object]] = []
        for result in results:
            artifact = self._artifact_for_result(result)
            result_data.append(
                {
                    "title": result.brief.title,
                    "branch": result.worktree.branch,
                    "worktree": str(result.worktree.path),
                    "output": result.output,
                    "error": result.error,
                    "diff": (
                        await self.worktrees.diff(result.worktree.path, artifact.current_base_sha)
                        if artifact is not None
                        else "unavailable for non-isolated worker"
                    ),
                }
            )
        return f"""Review the workers for task {task.id}: {task.title}.
User feedback: {ProjectManager._feedback_prompt(task)}
Inspect their worktrees and git diffs without modifying them or the base checkout.

Worker results:
{json.dumps(result_data, indent=2)}

Respond with only JSON:
{{"approved":true,"findings":"","notification":"1-2 sentence compressed outcome"}}
Set approved=false and include actionable findings when revision is required.
"""

    @staticmethod
    def _integration_request(task: Task, results: list[WorkerResult]) -> str:
        branches = [
            {
                "branch": result.worktree.branch,
                "worktree": str(result.worktree.path),
                "worker_output": result.output,
            }
            for result in results
        ]
        return f"""Integrate approved worker branches for task {task.id}: {task.title}.
Inspect the approved worktrees and verify the workers' reported checks. Do not modify files,
worktrees, or branches. The orchestrator will fast-forward the reviewed commits after approval.

Approved branches:
{json.dumps(branches, indent=2)}

Respond with only JSON:
{{"completed":true,"needs_input":false,"notification":"1-2 sentence compressed outcome"}}
Set completed=false when integration or verification fails.
"""

    @classmethod
    def _parse_schedule(cls, text: str, active_ids: set[str]) -> ScheduleDecision:
        try:
            data = cls._json(text)
            action = ScheduleAction(str(data.get("action", "queue")).strip().casefold())
            raw_targets = data.get("target_task_ids", [])
            if not isinstance(raw_targets, list):
                raise TypeError("target_task_ids must be a list")
            targets = tuple(
                dict.fromkeys(str(task_id) for task_id in raw_targets if str(task_id) in active_ids)
            )
            if action is ScheduleAction.INTERRUPT and not targets:
                raise ValueError("interrupt requires an active target")
            if action is not ScheduleAction.INTERRUPT:
                targets = ()
            return ScheduleDecision(action, targets, str(data.get("reason", "")).strip())
        except (ValueError, TypeError, KeyError):
            return ScheduleDecision(ScheduleAction.QUEUE, reason="invalid manager decision")

    @classmethod
    def _parse_plan(cls, text: str, task: Task, worker_limit: int = 4) -> list[WorkerBrief]:
        try:
            data = cls._json(text)
            rows = data.get("tasks", [])
            briefs = [
                WorkerBrief(str(row["title"]), str(row["brief"]))
                for row in rows[:worker_limit]
                if isinstance(row, dict) and row.get("title") and row.get("brief")
            ]
            if briefs:
                return briefs
        except (ValueError, TypeError, KeyError):
            pass
        return [WorkerBrief(task.title, task.description or task.title)]

    @classmethod
    def _parse_outcome(cls, text: str) -> dict[str, Any]:
        try:
            return cls._json(text)
        except (ValueError, TypeError):
            return {
                "completed": False,
                "needs_input": False,
                "notification": text[:500] or "manager returned no completion outcome",
            }

    @classmethod
    def _worker_question(cls, text: str) -> str | None:
        try:
            data = cls._json(text)
        except (ValueError, TypeError):
            return None
        if data.get("status") != "needs_manager":
            return None
        question = str(data.get("question", "")).strip()
        return question or "Worker requested guidance without a question."

    @staticmethod
    def _json(text: str) -> dict[str, Any]:
        fenced = re.search(r"```(?:json)?\s*(\{.*?})\s*```", text, re.DOTALL)
        candidate = fenced.group(1) if fenced else text.strip()
        if not candidate.startswith("{"):
            start, end = candidate.find("{"), candidate.rfind("}")
            if start < 0 or end <= start:
                raise ValueError("response does not contain JSON")
            candidate = candidate[start : end + 1]
        data = json.loads(candidate)
        if not isinstance(data, dict):
            raise TypeError("response JSON is not an object")
        return data


class ManagerPool:
    def __init__(
        self,
        projects: tuple[ProjectConfig, ...],
        registry: SessionRegistry,
        worktrees: WorktreeManager,
        preferences: PreferenceStore,
        notifications: NotificationBus,
        max_total_workers: int,
        repositories: RepositoryCoordinator | None = None,
        manager_model: str | None = None,
        planner_model: str | None = None,
        worker_model: str | None = None,
        reviewer_model: str | None = None,
        integrator_model: str | None = None,
    ) -> None:
        self.registry = registry
        global_workers = asyncio.Semaphore(max_total_workers)
        coordinator = repositories or RepositoryCoordinator()

        self.managers = {
            project.name: ProjectManager(
                project,
                registry,
                worktrees,
                preferences,
                notifications,
                global_workers,
                repositories=coordinator,
                manager_model=manager_model,
                planner_model=planner_model,
                worker_model=worker_model,
                reviewer_model=reviewer_model,
                integrator_model=integrator_model,
            )
            for project in projects
        }

    def get(self, project: str) -> ProjectManager:
        return self.managers[project]

    def system_prompts(self) -> dict[tuple[str, SessionRole], str]:
        return {
            (name, role): manager.system_prompt(role)
            for name, manager in self.managers.items()
            for role in (
                SessionRole.MANAGER,
                SessionRole.PLANNER,
                SessionRole.WORKER,
                SessionRole.REVIEWER,
                SessionRole.INTEGRATOR,
            )
        }

    async def bind_restored(self) -> None:
        for project, manager in self.managers.items():
            handles = sorted(
                (
                    handle
                    for handle in self.registry.handles.values()
                    if handle.record.role is SessionRole.MANAGER
                    and handle.record.project == project
                ),
                key=lambda handle: (handle.record.started_at, handle.record.id),
            )
            if not handles:
                continue
            manager.manager = handles[0]
            duplicates = handles[1:]
            if duplicates:
                await asyncio.gather(
                    *(self.registry.stop(handle.record.id) for handle in duplicates),
                    return_exceptions=True,
                )
                for handle in duplicates:
                    self.registry.state.sessions.pop(handle.record.id, None)
                self.registry.persist()

    async def recover_planners(self) -> None:
        await asyncio.gather(*(manager.recover_planners() for manager in self.managers.values()))

    async def initialize_repositories(self) -> None:
        await asyncio.gather(
            *(manager.initialize_repository() for manager in self.managers.values())
        )

    async def reconcile_worker_artifacts(self) -> None:
        await asyncio.gather(
            *(manager.reconcile_worker_artifacts() for manager in self.managers.values())
        )

    async def review_terminal_retained_artifacts(self, backlogs: BacklogStore) -> None:
        await asyncio.gather(
            *(
                manager.review_terminal_retained_artifacts(backlogs.for_project(project))
                for project, manager in self.managers.items()
            )
        )

    async def reconcile_repository_actions(self) -> None:
        await asyncio.gather(
            *(manager.reconcile_repository_actions() for manager in self.managers.values())
        )

    async def clear_planning(self) -> None:
        await asyncio.gather(*(manager.clear_planning() for manager in self.managers.values()))
