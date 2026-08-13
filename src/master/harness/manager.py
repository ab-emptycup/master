from __future__ import annotations

import asyncio
import json
import re
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from master.config import ProjectConfig
from master.core.models import Notification, NotificationLevel, SessionRole
from master.core.queue import NotificationBus
from master.harness.acp import response_text
from master.harness.session import SessionHandle, SessionRegistry
from master.harness.worktree import PartialStashError, Worktree, WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import Backlog
from master.tracking.tasks import FeedbackStatus, Task, TaskKind, TaskSource, TaskState

MANAGER_BASE_PROMPT = """You are the persistent manager and planner for project {project} at {path}.
You own project-level decisions, decompose tasks, supervise workers, inspect their branches and
output, and compress outcomes for the user. Work autonomously unless a decision cannot safely be
inferred.
Never send walls of text to the user. Follow every response schema exactly when one is requested.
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
        self.repository_lock = repository_lock or asyncio.Lock()
        self.manager: SessionHandle | None = None
        self._task_lock = asyncio.Lock()
        self._manager_start_lock = asyncio.Lock()
        self._manager_lock = asyncio.Lock()
        self.current_task_id: str | None = None
        self.phase = "idle"
        self.planned_workers = 0

    def system_prompt(self, role: SessionRole) -> str:
        if role is SessionRole.MANAGER:
            base = MANAGER_BASE_PROMPT.format(project=self.project.name, path=self.project.path)
            return (
                base
                + self.preferences.prompt(self.project.name, role)
                + self.preferences.prompt(self.project.name, "planner")
            )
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

    async def execute(self, task: Task, backlog: Backlog) -> None:
        async with self._task_lock, self.repository_lock:
            await self.ensure_manager()
            task = backlog.get(task.id)
            self.current_task_id = task.id
            self.phase = "planning"
            self.planned_workers = 0
            self.registry.state.active_tasks[self.project.name] = task.id
            self.registry.persist()
            if task.state is TaskState.QUEUED:
                task = backlog.transition(task.id, TaskState.STARTED)
            await self.notifications.publish(
                Notification(self.project.name, f"planning {task.id}: {task.title}")
            )
            try:
                restored = [
                    handle
                    for handle in self.registry.handles.values()
                    if handle.record.role is SessionRole.WORKER
                    and handle.record.project == self.project.name
                    and handle.record.task_id == task.id
                ]
                if restored:
                    self.phase = "workers"
                    self.planned_workers = len(restored)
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
                        plan_response = await self._send_manager(self._planning_request(task))
                        briefs = self._parse_plan(response_text(plan_response), task)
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
                        await self.notifications.publish(
                            Notification(
                                self.project.name,
                                f"planned {len(briefs)} worker "
                                f"task{'s' if len(briefs) != 1 else ''}",
                                NotificationLevel.DECISION,
                            )
                        )
                        task = await self._forward_feedback_to_workers(task, backlog)
                        self.phase = "workers"
                        self.planned_workers = len(briefs)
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
                    self.phase = "reviewing"
                    final_response = await self._send_manager(self._review_request(task, results))
                    outcome = self._parse_outcome(response_text(final_response))
                await self._apply_outcome(task, backlog, outcome, results)
            except asyncio.CancelledError:
                current = backlog.get(task.id)
                if current.state is TaskState.STARTED:
                    backlog.transition(task.id, TaskState.QUEUED)
                self.registry.state.active_tasks.pop(self.project.name, None)
                self.registry.state.waiting_tasks.pop(self.project.name, None)
                self.registry.persist()
                await self.notifications.publish(
                    Notification(self.project.name, f"preempted {task.id}; returned to queue")
                )
                self.current_task_id = None
                self.phase = "idle"
                self.planned_workers = 0
                raise
            except Exception as exc:
                current = backlog.get(task.id)
                if current.state is TaskState.STARTED:
                    backlog.transition(task.id, TaskState.FAILED)
                self.registry.state.active_tasks.pop(self.project.name, None)
                self.registry.state.waiting_tasks.pop(self.project.name, None)
                self.registry.persist()
                await self.notifications.publish(
                    Notification(
                        self.project.name,
                        f"task {task.id} failed: {exc}",
                        NotificationLevel.ERROR,
                    )
                )
                self.current_task_id = None
                self.phase = "idle"
                self.planned_workers = 0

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
        processing_input = self.current_task_id is None
        if processing_input:
            self.phase = "processing input"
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
                self.phase = "idle"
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
                )
            )
        return outcome

    async def resume_waiting(self, text: str, task: Task, backlog: Backlog) -> None:
        async with self._task_lock, self.repository_lock:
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
            try:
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
                await self.notifications.publish(
                    Notification(self.project.name, f"worker:{index} started → {brief.title}")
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
                    Notification(self.project.name, f"worker:{index} completed → {brief.title}")
                )
                return WorkerResult(brief, worktree, output, worker_id=worker.record.id)
            except asyncio.CancelledError:
                if worktree is not None:
                    with suppress(RuntimeError):
                        await self.worktrees.remove(self.project.path, worktree)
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
                if worker is not None and not retain_worker:
                    await self.registry.stop(worker.record.id)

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

    async def _record_discovered(
        self, outcome: dict[str, Any], backlog: Backlog
    ) -> list[Task]:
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
            self.registry.state.active_tasks.pop(self.project.name, None)
            self.registry.state.waiting_tasks.pop(self.project.name, None)
            self.registry.persist()
            await self._clean_worktrees(results)
            self.current_task_id = None
            self.phase = "idle"
            self.planned_workers = 0
        elif needs_input:
            self.registry.state.waiting_tasks[self.project.name] = task.id
            self.phase = "waiting"
        else:
            backlog.transition(task.id, TaskState.FAILED)
            self.registry.state.active_tasks.pop(self.project.name, None)
            self.registry.state.waiting_tasks.pop(self.project.name, None)
            self.registry.persist()
            self.current_task_id = None
            self.phase = "idle"
            self.planned_workers = 0
        await self.notifications.publish(
            Notification(
                self.project.name,
                message,
                NotificationLevel.INPUT if needs_input else NotificationLevel.DECISION,
                needs_input=needs_input,
            )
        )
        if needs_input:
            self.registry.persist()
        await self._record_discovered(outcome, backlog)

    @staticmethod
    def _planning_request(task: Task) -> str:
        return f"""Plan this backlog task for at most two parallel workers.
Task id: {task.id}
Title: {task.title}
Description: {task.description}
User feedback: {ProjectManager._feedback_prompt(task)}

Respond with only JSON:
{{"tasks":[{{"title":"short name","brief":"complete self-contained implementation brief"}}]}}
Use one worker when parallel branches would overlap or the task is small.
"""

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
    def _parse_plan(cls, text: str, task: Task) -> list[WorkerBrief]:
        try:
            data = cls._json(text)
            rows = data.get("tasks", [])
            briefs = [
                WorkerBrief(str(row["title"]), str(row["brief"]))
                for row in rows[:2]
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
        self.managers = {
            project.name: ProjectManager(
                project,
                registry,
                worktrees,
                preferences,
                notifications,
                global_workers,
                repository_locks.setdefault(project.path.resolve(), asyncio.Lock()),
            )
            for project in projects
        }

    def get(self, project: str) -> ProjectManager:
        return self.managers[project]

    def system_prompts(self) -> dict[tuple[str, SessionRole], str]:
        return {
            (name, role): manager.system_prompt(role)
            for name, manager in self.managers.items()
            for role in SessionRole
        }

    def bind_restored(self) -> None:
        for handle in self.registry.handles.values():
            if handle.record.role is SessionRole.MANAGER and handle.record.project in self.managers:
                self.managers[handle.record.project].manager = handle
