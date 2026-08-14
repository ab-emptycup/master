from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from master.config import ProjectConfig
from master.core.models import (
    Notification,
    NotificationLevel,
    PlanningRecord,
    PlanningStatus,
    SessionRole,
    now_iso,
)
from master.core.queue import NotificationBus
from master.harness.acp import response_text
from master.harness.session import SessionHandle, SessionRegistry
from master.harness.worktree import PartialStashError, Worktree, WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import Backlog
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
a concise result with checks and blockers. Do not ask the end user directly. If you need manager
guidance, respond with JSON: {{"status":"needs_manager","question":"specific question"}}. Otherwise
finish autonomously.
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
    ) -> None:
        self.project = project
        self.registry = registry
        self.worktrees = worktrees
        self.preferences = preferences
        self.notifications = notifications
        self.global_workers = global_workers
        self.local_workers = asyncio.Semaphore(project.max_workers)
        self.local_planners = asyncio.Semaphore(project.max_workers)
        self.repository_lock = repository_lock or asyncio.Lock()
        self.manager: SessionHandle | None = None
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._manager_start_lock = asyncio.Lock()
        self._manager_lock = asyncio.Lock()
        self._planning_tasks: dict[str, asyncio.Task[None]] = {}
        self._task_activity: dict[str, TaskActivity] = {}
        self._processing_input = False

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

    def _set_activity(self, task_id: str, phase: str, planned_workers: int | None = None) -> None:
        activity = self._task_activity.setdefault(task_id, TaskActivity())
        activity.phase = phase
        if planned_workers is not None:
            activity.planned_workers = planned_workers

    def _task_lock(self, task_id: str) -> asyncio.Lock:
        return self._task_locks.setdefault(task_id, asyncio.Lock())

    def system_prompt(self, role: SessionRole) -> str:
        if role is SessionRole.MANAGER:
            base = MANAGER_BASE_PROMPT.format(project=self.project.name, path=self.project.path)
        elif role is SessionRole.PLANNER:
            base = PLANNER_BASE_PROMPT.format(project=self.project.name, path=self.project.path)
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
                await self.notifications.publish(Notification(self.project.name, "manager started"))
        return self.manager

    def plan_ready(self, task: Task) -> bool:
        record = self.registry.state.planning_record(self.project.name, task.id)
        return bool(
            record is not None
            and record.revision == self._plan_revision(task)
            and record.status is PlanningStatus.READY
            and record.briefs
        )

    async def start_planning(self, task: Task, backlog: Backlog) -> None:
        revision = self._plan_revision(task)
        record = self.registry.state.planning_record(self.project.name, task.id)
        running = self._planning_tasks.get(task.id)
        if record is not None and record.revision == revision:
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
            )
        )
        self.registry.persist()
        self._set_activity(task.id, "planning", 0)
        await self.notifications.publish(
            Notification(
                self.project.name,
                f"planning {task.id}: {task.title}",
                NotificationLevel.ACTIVE,
            )
        )
        planning = asyncio.create_task(self._run_planner(task, backlog, revision))
        self._planning_tasks[task.id] = planning

        def finished(done: asyncio.Task[None], task_id: str = task.id) -> None:
            if self._planning_tasks.get(task_id) is done:
                self._planning_tasks.pop(task_id, None)

        planning.add_done_callback(finished)

    async def ensure_plan(self, task: Task, backlog: Backlog) -> list[WorkerBrief]:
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

    async def clear_planning(self) -> None:
        tasks = list(self._planning_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._planning_tasks.clear()
        self._task_activity.clear()
        self.registry.state.planning.pop(self.project.name, None)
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
                    allow_tools=False,
                )
                response = await self.registry.send(
                    planner,
                    await self._planning_request(task, backlog),
                )
                briefs = self._parse_plan(response_text(response), task, self.project.max_workers)
            current = self.registry.state.planning_record(self.project.name, task.id)
            if current is None or current.revision != revision:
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
                self._task_activity.pop(task.id, None)
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"planned {len(briefs)} worker task{'s' if len(briefs) != 1 else ''} "
                    f"for {task.id}",
                    NotificationLevel.SUCCESS,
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
                self._task_activity.pop(task.id, None)
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"planning attempt {current.attempts} failed for {task.id}; "
                        f"retrying: {exc}",
                        NotificationLevel.WARNING,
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
                        )
                    )
                    results = await asyncio.gather(
                        *(
                            self._resume_worker(task, worker, index)
                            for index, worker in enumerate(restored, 1)
                        )
                    )
                    results.extend(
                        self._retained_results(task, {worker.record.id for worker in restored})
                    )
                else:
                    retained = self._retained_results(task)
                    if retained:
                        task = await self._forward_feedback_to_workers(task, backlog)
                        results = retained
                        await self.notifications.publish(
                            Notification(
                                self.project.name,
                                f"recovered {len(retained)} retained worker branch"
                                f"{'es' if len(retained) != 1 else ''}",
                                NotificationLevel.DECISION,
                            )
                        )
                    else:
                        briefs = await self.ensure_plan(task, backlog)
                        async with self.repository_lock:
                            await self._stash_base(task)
                            isolated = await self.worktrees.can_isolate(self.project.path)
                        if self.worktrees.enabled and not isolated:
                            raise RuntimeError(
                                "worktree isolation is enabled but the project base could not be "
                                "cleaned or has no commit"
                            )
                        if len(briefs) > 1 and not isolated:
                            briefs = briefs[:1]
                            await self.notifications.publish(
                                Notification(
                                    self.project.name,
                                    "worktree isolation unavailable; using one worker",
                                    NotificationLevel.DECISION,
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
                elif results and all(result.error for result in results):
                    outcome = {
                        "completed": False,
                        "needs_input": False,
                        "notification": f"all workers failed for {task.id}",
                    }
                else:
                    self._set_activity(task.id, "reviewing")
                    async with self.repository_lock:
                        final_response = await self._send_manager(
                            self._review_request(task, results)
                        )
                        outcome = self._parse_outcome(response_text(final_response))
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
                    )
                )
                self._task_activity.pop(task.id, None)
                raise
            except Exception as exc:
                self._remove_failed_task(task.id, backlog)
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"task {task.id} failed: {exc}",
                        NotificationLevel.ERROR,
                    )
                )
                self._task_activity.pop(task.id, None)

    async def forward(
        self,
        text: str,
        backlog: Backlog | None = None,
        candidates: list[Task] | None = None,
    ) -> dict[str, Any]:
        await self.ensure_manager()
        task_context = [
            {"id": task.id, "title": task.title, "state": task.state.value}
            for task in (candidates or [])
        ]
        processing_input = not self._task_activity
        if processing_input:
            self._processing_input = True
        try:
            response = await self._send_manager(
                "User input routed to this project. Act autonomously. Respond with only JSON using "
                '{"notification":"1-2 sentences","needs_input":false,"target_task_id":null,'
                '"discovered_tasks":[]}. Set target_task_id when this input is feedback for one of '
                "the candidate tasks. Ask a concise question only when the target is genuinely "
                "ambiguous. Put every actionable implementation request in discovered_tasks, "
                "including one synthesized from the recent conversation. Never claim a task was "
                "persisted, queued, submitted, or created; the orchestrator reports persistence. "
                "Task kind must be one of feature, bug, investigation, or chore. Each discovered "
                "task may have title, description, kind, and priority. Input:\n"
                f"{text}\nCandidate tasks: {json.dumps(task_context)}",
            )
        finally:
            if processing_input:
                self._processing_input = False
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
                )
            )
        return outcome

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
                    self._retained_results(task, {worker.record.id for worker in workers})
                )
                escalations = [result.needs_input for result in results if result.needs_input]
                if escalations:
                    outcome = {
                        "completed": False,
                        "needs_input": True,
                        "notification": escalations[0],
                    }
                else:
                    self._set_activity(task.id, "reviewing")
                    async with self.repository_lock:
                        response = await self._send_manager(self._review_request(task, results))
                        outcome = self._parse_outcome(response_text(response))
                await self._apply_outcome(task, backlog, outcome, results)
                return
            branches = [
                {"branch": record.branch, "worktree": record.cwd}
                for record in self.registry.state.sessions.values()
                if record.project == self.project.name
                and record.task_id == task.id
                and record.branch not in {None, "current"}
            ]
            self._set_activity(task.id, "reviewing")
            async with self.repository_lock:
                response = await self._send_manager(
                    f"""The user answered the pending decision for task {task.id}: {task.title}.
Answer: {text}
Retained worker branches: {json.dumps(branches)}
Continue from the existing session context. Inspect retained worktrees, integrate and verify the
result. Respond using the same completion JSON schema as before."""
                )
            outcome = self._parse_outcome(response_text(response))
            results = [
                WorkerResult(
                    WorkerBrief("retained work", "resume after user input"),
                    Worktree(Path(str(row["worktree"])), str(row["branch"])),
                    "resumed after user decision",
                )
                for row in branches
                if row["worktree"] and row["branch"]
            ]
            await self._apply_outcome(task, backlog, outcome, results)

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
            self._task_activity.pop(task.id, None)
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    f"preempted {task.id}; returned to queue",
                    NotificationLevel.PENDING,
                )
            )

    def _retained_results(self, task: Task, exclude: set[str] | None = None) -> list[WorkerResult]:
        exclude = exclude or set()
        results: list[WorkerResult] = []
        seen: set[tuple[str, str]] = set()
        for record in self.registry.state.sessions.values():
            if (
                record.id in exclude
                or record.role is not SessionRole.WORKER
                or record.project != self.project.name
                or record.task_id != task.id
                or not record.cwd
            ):
                continue
            worktree = Worktree(Path(record.cwd), record.branch or "current")
            key = (str(worktree.path), worktree.branch)
            if key in seen:
                continue
            seen.add(key)
            output = "retained work requires manager inspection"
            if not worktree.path.exists() and worktree.branch != "current":
                worktree = Worktree(self.project.path, worktree.branch)
                output = "worktree was removed; inspect and integrate the retained Git branch"
            results.append(
                WorkerResult(
                    WorkerBrief("retained worker branch", f"Recover task {task.id}"),
                    worktree,
                    output,
                )
            )
        return results

    async def _send_manager(self, text: str) -> dict[str, object]:
        manager = await self.ensure_manager()
        async with self._manager_lock:
            return await self.registry.send(manager, text)

    async def _run_worker(self, task: Task, brief: WorkerBrief, index: int) -> WorkerResult:
        async with self.global_workers, self.local_workers:
            worktree: Worktree | None = None
            worker: SessionHandle | None = None
            retain_worker = False
            repository_held = False
            try:
                if not self.worktrees.enabled:
                    await self.repository_lock.acquire()
                    repository_held = True
                    worktree = await self.worktrees.create(
                        self.project.name, self.project.path, task.id, index
                    )
                else:
                    async with self.repository_lock:
                        worktree = await self.worktrees.create(
                            self.project.name, self.project.path, task.id, index
                        )
                worker = await self.registry.start(
                    SessionRole.WORKER,
                    self.project.name,
                    worktree.path,
                    self.system_prompt(SessionRole.WORKER),
                    task.id,
                    worktree.branch,
                )
                worker.record.assignment = f"worker:{index} → {brief.title}"
                self.registry.persist()
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"worker:{index} started → {brief.title}",
                        NotificationLevel.ACTIVE,
                    )
                )
                response = await self.registry.send(
                    worker,
                    f"Parent task: {task.title}\n\nWorker brief: {brief.brief}\n\n"
                    f"User feedback: {self._feedback_prompt(task)}\n\n"
                    f"Branch: {worktree.branch}\nWorktree: {worktree.path}",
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
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"worker:{index} completed → {brief.title}",
                        NotificationLevel.SUCCESS,
                    )
                )
                return WorkerResult(brief, worktree, output, worker_id=worker.record.id)
            except asyncio.CancelledError:
                if worktree is not None:
                    removed = False
                    try:
                        await self.worktrees.remove(self.project.path, worktree)
                        removed = True
                    except RuntimeError:
                        pass
                    if removed and worker is not None:
                        worker.record.cwd = None
                        worker.record.branch = None
                        self.registry.persist()
                raise
            except Exception as exc:
                if worker is None and worktree is not None:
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
        worktree = Worktree(
            Path(worker.record.cwd or self.project.path),
            worker.record.branch or "current",
        )
        retain_worker = False
        try:
            response = await self.registry.send(
                worker,
                f"User answer to the pending decision: {text}\n"
                "Continue the existing brief, verify it, commit the branch, and return the result.",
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
        worktree = Worktree(
            Path(worker.record.cwd or self.project.path),
            worker.record.branch or "current",
        )
        try:
            response = await self.registry.send(
                worker,
                "Master restarted and reconnected. Finish the existing brief, verify the work, "
                "commit the current branch, and return the concise worker result now.",
            )
            return WorkerResult(brief, worktree, response_text(response))
        except Exception as exc:
            return WorkerResult(brief, worktree, "", str(exc))
        finally:
            await self.registry.stop(worker.record.id)

    async def _clean_worktrees(self, results: list[WorkerResult]) -> None:
        for result in results:
            try:
                await self.worktrees.remove(self.project.path, result.worktree)
            except RuntimeError as exc:
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"worktree retained: {exc}",
                        NotificationLevel.ERROR,
                    )
                )

    async def _stash_base(self, task: Task) -> None:
        operation = asyncio.create_task(self.worktrees.stash_dirty(self.project.path, task.id))
        try:
            stashes = await asyncio.shield(operation)
        except asyncio.CancelledError as cancelled:
            try:
                stashes = await operation
            except PartialStashError as exc:
                await self._publish_stash_warning(task, exc.stashes)
            except RuntimeError:
                pass
            else:
                await self._publish_stash_warning(task, stashes)
            raise cancelled
        except PartialStashError as exc:
            await self._publish_stash_warning(task, exc.stashes)
            raise
        await self._publish_stash_warning(task, stashes)

    async def _publish_stash_warning(self, task: Task, stashes: dict[Path, str]) -> None:
        if not stashes:
            return
        references = ", ".join(
            f"{path.relative_to(self.project.path) or '.'}@{reference}"
            for path, reference in stashes.items()
        )
        await self.notifications.publish(
            Notification(
                self.project.name,
                f"stashed dirty base changes before {task.id}: {references}; "
                "restore each with git stash apply <hash> in its listed path",
                NotificationLevel.WARNING,
            )
        )

    async def _record_discovered(self, outcome: dict[str, Any], backlog: Backlog) -> list[Task]:
        rows = outcome.get("discovered_tasks", [])
        if not isinstance(rows, list):
            await self.notifications.publish(
                Notification(
                    self.project.name,
                    "manager task discovery was rejected: discovered_tasks must be a list",
                    NotificationLevel.ERROR,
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
            await self._clean_worktrees(results)
            self._task_activity.pop(task.id, None)
            self.registry.state.remove_planning_record(self.project.name, task.id)
        elif needs_input:
            self.registry.state.add_waiting_task(self.project.name, task.id)
            self._set_activity(task.id, "waiting")
        else:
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
            )
        )
        if needs_input:
            self.registry.persist()
        await self._record_discovered(outcome, backlog)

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
        self._task_activity.pop(task_id, None)

    async def _planning_request(self, task: Task, backlog: Backlog) -> str:
        snapshot = {
            "project": self.project.name,
            "path": str(self.project.path),
            "base_commit": await self._base_commit(),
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

    async def _base_commit(self) -> str | None:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "rev-parse",
            "HEAD",
            cwd=self.project.path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        return stdout.decode().strip() if proc.returncode == 0 else None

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
                )
            )
        return backlog.get(task.id)

    @staticmethod
    def _feedback_prompt(task: Task) -> str:
        if not task.feedback:
            return "none"
        return " | ".join(item.text for item in task.feedback)

    @staticmethod
    def _review_request(task: Task, results: list[WorkerResult]) -> str:
        result_data = [
            {
                "title": result.brief.title,
                "branch": result.worktree.branch,
                "worktree": str(result.worktree.path),
                "output": result.output,
                "error": result.error,
            }
            for result in results
        ]
        return f"""Review the workers for task {task.id}: {task.title}.
User feedback: {ProjectManager._feedback_prompt(task)}
Inspect their worktrees and git diffs. Integrate correct changes into the project branch, resolve
overlap, and run the relevant final checks. If safe, make the integration autonomously.

Worker results:
{json.dumps(result_data, indent=2)}

Respond with only JSON:
{{"completed":true,"needs_input":false,"notification":"1-2 sentence compressed outcome",
"discovered_tasks":[{{"title":"follow-up","description":"why","kind":"investigation",
"priority":50}}]}}
Set completed=false when changes are not integrated and verified. Ask for input only for a real user
decision.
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
    ) -> None:
        self.registry = registry
        global_workers = asyncio.Semaphore(max_total_workers)
        repository_locks: dict[Path, asyncio.Lock] = {}

        def repository_root(path: Path) -> Path:
            result = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=path,
                capture_output=True,
                text=True,
                check=False,
            )
            return (
                Path(result.stdout.strip()).resolve() if result.returncode == 0 else path.resolve()
            )

        self.managers = {
            project.name: ProjectManager(
                project,
                registry,
                worktrees,
                preferences,
                notifications,
                global_workers,
                repository_locks.setdefault(repository_root(project.path), asyncio.Lock()),
            )
            for project in projects
        }

    def get(self, project: str) -> ProjectManager:
        return self.managers[project]

    def system_prompts(self) -> dict[tuple[str, SessionRole], str]:
        return {
            (name, role): manager.system_prompt(role)
            for name, manager in self.managers.items()
            for role in (SessionRole.MANAGER, SessionRole.PLANNER, SessionRole.WORKER)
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

    async def clear_planning(self) -> None:
        await asyncio.gather(*(manager.clear_planning() for manager in self.managers.values()))
