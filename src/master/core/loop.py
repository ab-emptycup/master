from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from master.config import MasterConfig
from master.core.models import (
    InputSource,
    Notification,
    NotificationLevel,
    PendingRoute,
    SessionRole,
    SessionStatus,
    VoiceDraft,
    VoiceDraftStatus,
    now_iso,
)
from master.core.queue import NotificationBus
from master.core.restart import SourceWatcher
from master.core.router import InputRouter, RouteKind
from master.core.state import StateStore
from master.harness.acp import OpenCodeError
from master.harness.manager import ManagerPool, ScheduleAction
from master.harness.router import (
    MasterDecision,
    MasterIntent,
    MasterLLMRouter,
    MasterRoute,
    RoutingError,
)
from master.harness.session import SessionRegistry, session_tail_text
from master.harness.worktree import WorktreeManager
from master.learning.meta import MetaLearner
from master.learning.preferences import PreferenceStore
from master.learning.project import ProjectLearner
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import FeedbackStatus, Task, TaskKind, TaskSource, TaskState
from master.ui.stream import StreamRenderer
from master.ui.tui import (
    ManagerQueueView,
    MasterTUI,
    SessionTailView,
    TaskQueueView,
    WorkerQueueView,
)
from master.voice.capture import VoiceCapture, VoiceEvent, VoiceEventKind, normalize_transcript
from master.voice.queue import InputQueue
from master.voice.turns import (
    is_cancel_command,
    is_incomplete_utterance,
    merge_voice_draft,
    new_request_text,
)

VOICE_FEEDBACK_SETTLE_SECONDS = 5.0
WORKER_STALE_SECONDS = 30.0


def _safe_age(now: datetime, iso_string: str) -> float:
    try:
        return (now - datetime.fromisoformat(iso_string)).total_seconds()
    except ValueError:
        return 0.0


class MasterApplication:
    def __init__(self, config: MasterConfig, voice_override: bool | None = None) -> None:
        self.config = config
        self.store = StateStore(config.data_dir / "state")
        self.state = self.store.load()
        self.notifications = NotificationBus(
            config.data_dir / "state" / "notifications.jsonl",
            config.notification_history,
            lambda _: self.save_state(),
        )
        self.notifications.restore_pending(self.state.pending_inputs)
        self.inputs = InputQueue()
        self.router = InputRouter(config.projects)
        self.backlogs = BacklogStore(config.data_dir / "backlogs")
        self.preferences = PreferenceStore(config.data_dir / "preferences")
        self.project_learning = ProjectLearner(self.preferences)
        self.meta_learning = MetaLearner(config.data_dir / "meta")
        self.registry = SessionRegistry(config.opencode_command, self.state, self.save_state)
        self.master_router = MasterLLMRouter(
            config.root,
            config.projects,
            self.registry,
            config.routing_timeout,
            config.routing_confidence,
        )
        self.worktrees = WorktreeManager(
            config.data_dir / "state" / "worktrees", config.use_worktrees
        )
        self.managers = ManagerPool(
            config.projects,
            self.registry,
            self.worktrees,
            self.preferences,
            self.notifications,
            config.max_total_workers,
        )
        self.stop_event = asyncio.Event()
        self.voice: VoiceCapture | None = None
        self._voice_enabled = False
        self._voice_preference = (
            voice_override
            if voice_override is not None
            else (
                self.state.voice_enabled
                if self.state.voice_enabled is not None
                else self.config.voice.enabled
            )
        )
        self._voice_task: asyncio.Task[None] | None = None
        self._voice_draft_task: asyncio.Task[None] | None = None
        self._pending_route_task: asyncio.Task[None] | None = None
        self._voice_lock = asyncio.Lock()
        self._running_tasks: set[tuple[str, str]] = set()
        self._execution_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._background_tasks: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._schedule_attempts: dict[tuple[str, str, str], int] = {}
        self._schedule_retry_at: dict[tuple[str, str, str], float] = {}
        self._voice_feedback_buffers: dict[tuple[str, str], list[str]] = {
            (project, task_id): list(fragments)
            for project, tasks in self.state.pending_voice_feedback.items()
            for task_id, fragments in tasks.items()
            if fragments
        }
        self._voice_feedback_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._clearing_tasks = False
        self._pending_feedback: dict[str, tuple[str, tuple[str, ...]]] = {
            project: (
                str(row.get("text", "")),
                tuple(str(task_id) for task_id in row.get("candidate_ids", [])),
            )
            for project, row in self.state.pending_feedback.items()
            if row.get("text")
        }
        self._recover_tasks = {
            (project, task_id)
            for project, task_ids in self.state.active_tasks.items()
            for task_id in task_ids
            if task_id not in self.state.waiting_tasks.get(project, [])
        }

    def save_state(self) -> None:
        self.state.pending_inputs = list(self.notifications.pending)
        self.state.pending_feedback = {
            project: {"text": text, "candidate_ids": list(candidate_ids)}
            for project, (text, candidate_ids) in self._pending_feedback.items()
        }
        pending_voice_feedback: dict[str, dict[str, list[str]]] = {}
        for (project, task_id), fragments in self._voice_feedback_buffers.items():
            pending_voice_feedback.setdefault(project, {})[task_id] = list(fragments)
        self.state.pending_voice_feedback = pending_voice_feedback
        self.store.save(self.state)

    async def run(self, interactive: bool = True) -> None:
        errors = self.config.validate_runtime()
        if errors:
            raise RuntimeError("; ".join(errors))
        self._initialize_data()
        self._reconcile_task_state()
        system_prompts = self.managers.system_prompts() | self.master_router.system_prompts()
        await self.registry.restore(system_prompts)
        await self.managers.bind_restored()
        self.master_router.bind_restored()
        await self.managers.recover_planners()
        self._restore_voice_feedback_tasks()
        self._clear_noise_pending_route()
        self._schedule_pending_route_expiry()
        await self.notifications.publish(Notification("master", "orchestrator started"))

        coroutines = [
            self._input_loop(),
            self._backlog_loop(),
            self._inbox_loop(),
            self._reaper_loop(),
        ]
        if interactive:
            coroutines.append(self._tui_loop())
        else:
            coroutines.append(self._render_loop())
        if self._voice_preference:
            await self.set_voice_enabled(True, notify=False)
        if self.config.auto_restart:
            watcher = SourceWatcher(self.config.root / "src" / "master")
            coroutines.append(watcher.watch(self._before_restart))

        tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
        stop_waiter = asyncio.create_task(self.stop_event.wait())
        try:
            done, _ = await asyncio.wait([stop_waiter, *tasks], return_when=asyncio.FIRST_COMPLETED)
            if stop_waiter not in done:
                failed = next(iter(done))
                if failed.cancelled():
                    detail = "background loop was cancelled"
                else:
                    error = failed.exception()
                    detail = str(error) if error else "background loop exited unexpectedly"
                await self.notifications.publish(
                    Notification("master", detail, NotificationLevel.ERROR)
                )
                raise RuntimeError(detail)
        finally:
            await self._cancel_tasks([stop_waiter, *tasks])
            if self._execution_tasks:
                await self._cancel_tasks(list(self._execution_tasks.values()))
            if self._background_tasks:
                await self._cancel_tasks(list(self._background_tasks.values()))
            if self._voice_feedback_tasks:
                await self._cancel_tasks(list(self._voice_feedback_tasks.values()))
            if self._voice_draft_task is not None:
                await self._cancel_tasks([self._voice_draft_task])
            if self._pending_route_task is not None:
                await self._cancel_tasks([self._pending_route_task])
            await self.set_voice_enabled(False, notify=False, persist=False)
            await self.registry.stop_all()
            self.save_state()

    async def handle_input(
        self,
        text: str,
        input_id: str | None = None,
        source: InputSource = InputSource.TYPED,
    ) -> None:
        text = text.strip()
        if not text:
            return
        if text in {"/quit", ":quit"}:
            self.stop_event.set()
            return
        if text in {"/sessions", ":sessions"}:
            active = [
                record
                for record in self.state.sessions.values()
                if record.status not in {SessionStatus.STOPPED, SessionStatus.FAILED}
            ]
            summary = (
                ", ".join(
                    f"{item.role.value}:{item.project}@{item.port}({item.status.value})"
                    for item in active
                )
                or "no active sessions"
            )
            await self.notifications.publish(Notification("master", summary))
            return
        if text in {"/voice", ":voice"}:
            state = "on" if self.voice_enabled else "off"
            await self.notifications.publish(Notification("master", f"voice recording is {state}"))
            return
        if text in {"/voice on", ":voice on"}:
            await self.set_voice_enabled(True)
            return
        if text in {"/voice off", ":voice off"}:
            await self.set_voice_enabled(False)
            return
        if text in {"/voice toggle", ":voice toggle"}:
            await self.set_voice_enabled(not self.voice_enabled)
            return
        if text in {"/clear-tasks", ":clear-tasks"}:
            await self.clear_manager_tasks()
            return
        if text in {"/clear", ":clear"}:
            await self.master_router.clear()
            await self.notifications.publish(Notification("master", "master dream cleared"))
            return
        if text in {"/clear-stream", ":clear-stream"}:
            self.notifications.clear_history()
            return

        pending_route = self._active_pending_route()
        if source is InputSource.VOICE:
            replacement = new_request_text(text)
            if replacement is not None:
                self._clear_pending_route()
                if not replacement:
                    await self.notifications.publish(
                        Notification(
                            "master", "ready for a new request", NotificationLevel.DECISION
                        )
                    )
                    return
                text = replacement
                pending_route = None
            elif is_cancel_command(text) and pending_route is not None:
                self._clear_pending_route()
                await self.notifications.publish(
                    Notification("master", "cancelled pending question", NotificationLevel.DECISION)
                )
                return

        snapshot = self._routing_snapshot()
        snapshot["input_source"] = source.value
        routing_text = (
            f"Pending request: {pending_route.request}\n"
            f"Pending question: {pending_route.question}\nUser reply: {text}"
            if pending_route is not None
            else text
        )
        try:
            if input_id is not None and input_id in self.state.routing_receipts:
                decision = self.master_router.from_dict(
                    self.state.routing_receipts[input_id],
                    snapshot,
                    validate_live_targets=False,
                )
            else:
                decision = await self.master_router.route(routing_text, snapshot)
                if input_id is not None:
                    self.state.routing_receipts[input_id] = decision.to_dict()
                    self.save_state()
        except RoutingError as exc:
            if source is InputSource.VOICE and exc.confidence is not None and exc.confidence < 0.2:
                return
            question = "I couldn't confidently interpret that request. Please rephrase it."
            self._set_pending_route(text, question, source)
            await self.notifications.publish_or_replace_pending(
                Notification(
                    "master",
                    question,
                    NotificationLevel.INPUT,
                    needs_input=True,
                    context_id="master-route",
                )
            )
            self.save_state()
            return
        except (TimeoutError, RuntimeError) as exc:
            await self.notifications.publish(
                Notification(
                    "master",
                    f"Master routing unavailable; using safe fallback: {exc}",
                    NotificationLevel.WARNING,
                )
            )
        else:
            if source is InputSource.VOICE:
                actionable = any(
                    route.kind is not MasterIntent.NO_ACTION for route in decision.routes
                ) or bool(decision.clarification)
                if not actionable:
                    return
            dispatch_text = routing_text if pending_route is not None else text
            await self._dispatch_master_decision(dispatch_text, decision, input_id, source)
            return

        fallback_context = self.state.last_project if len(self.config.projects) == 1 else None
        route = self.router.route(text, fallback_context)
        if route.kind is RouteKind.AMBIGUOUS:
            self.state.ambiguous_inputs.append(text)
            await self.notifications.publish(
                Notification(
                    "master",
                    "Which project should receive this input?",
                    NotificationLevel.INPUT,
                    needs_input=True,
                )
            )
            self.save_state()
            return
        if route.kind is RouteKind.META:
            category = "correction" if route.is_correction else "nudge"
            self.meta_learning.record(text, category)
            await self.notifications.publish(
                Notification(
                    "master", f"updated meta preferences ({category})", NotificationLevel.DECISION
                )
            )
            return

        assert route.project is not None
        resolving_ambiguity = bool(self.state.ambiguous_inputs)
        if resolving_ambiguity:
            text = self.state.ambiguous_inputs.pop(0)
            route = self.router.route(text, route.project)
        self.state.last_project = route.project
        pending_id = self._latest_pending_id(route.project, resolving_ambiguity)
        if route.is_new_task and not route.is_correction:
            kind = self._task_kind(text)
            task = Task.create(text, kind=kind, source=TaskSource.USER)
            if input_id is not None:
                task = replace(task, id=f"inbox-{input_id}")
            backlog = self.backlogs.for_project(route.project)
            try:
                backlog.add(task)
            except ValueError as exc:
                if input_id is None or "duplicate task id" not in str(exc):
                    raise
                self.save_state()
                return
            await self.notifications.publish(
                Notification(
                    route.project,
                    f"queued {task.id}: {task.title}",
                    NotificationLevel.PENDING,
                )
            )
            self.save_state()
            self._start_background_schedule(route.project, task)
            return
        waiting_ids = self.state.waiting_tasks.get(route.project, [])
        if waiting_ids:
            backlog = self.backlogs.for_project(route.project)
            waiting_tasks = []
            for waiting_id in tuple(waiting_ids):
                try:
                    waiting_tasks.append(backlog.get(waiting_id))
                except KeyError:
                    self.state.remove_waiting_task(route.project, waiting_id)
                    self.state.remove_active_task(route.project, waiting_id)
            waiting = self._select_task(text, waiting_tasks)
            if waiting is None and len(waiting_tasks) > 1:
                await self.notifications.publish(
                    Notification(
                        route.project,
                        "Which waiting task should receive this answer? "
                        + ", ".join(task.id for task in waiting_tasks),
                        NotificationLevel.INPUT,
                        needs_input=True,
                    )
                )
                self.save_state()
                return
            if waiting is not None:
                await self.managers.get(route.project).resume_waiting(text, waiting, backlog)
                if pending_id is not None:
                    self.notifications.resolve(pending_id)
                self.save_state()
                return
        if route.is_correction:
            role = self.project_learning.record(route.project, text)
            role_name = role.value if isinstance(role, SessionRole) else role
            await self.notifications.publish(
                Notification(
                    route.project,
                    f"recorded correction for {role_name}",
                    NotificationLevel.DECISION,
                )
            )
        project_backlog = self.backlogs.for_project(route.project)
        candidates = [
            task
            for task in project_backlog.load()
            if task.state in {TaskState.QUEUED, TaskState.STARTED}
        ]
        pending_feedback = self._pending_feedback.get(route.project)
        feedback_text = pending_feedback[0] if pending_feedback else text
        manager_text = (
            f"Original feedback: {feedback_text}\nTask-selection answer: {text}"
            if pending_feedback
            else text
        )
        target_candidates = candidates
        if pending_feedback:
            candidate_ids = set(pending_feedback[1])
            target_candidates = [task for task in candidates if task.id in candidate_ids]
        should_infer = (
            route.is_correction
            or bool(self.state.active_tasks.get(route.project))
            or pending_feedback is not None
        )
        target = (
            self._infer_feedback_task(text, route.project, target_candidates)
            if should_infer
            else None
        )
        feedback_id: str | None = None
        if target is not None:
            feedback = project_backlog.add_feedback(target.id, feedback_text)
            feedback_id = feedback.id
            await self.notifications.publish(
                Notification(
                    route.project,
                    f"feedback received for {target.id}: {target.title}",
                    NotificationLevel.DECISION,
                )
            )
            if target.id in self.state.active_tasks.get(route.project, []):
                await self._preempt_task(route.project, target.id)
        outcome = await self.managers.get(route.project).forward(
            manager_text, project_backlog, candidates
        )
        if target is None:
            returned_id = str(outcome.get("target_task_id") or "")
            target = next((task for task in candidates if task.id == returned_id), None)
            if target is not None:
                if target.id in self.state.active_tasks.get(route.project, []):
                    await self._preempt_task(route.project, target.id)
                feedback = project_backlog.add_feedback(
                    target.id, feedback_text, FeedbackStatus.MANAGER
                )
                feedback_id = feedback.id
        elif feedback_id is not None:
            project_backlog.update_feedback(target.id, feedback_id, FeedbackStatus.MANAGER)
        if target is not None:
            self._pending_feedback.pop(route.project, None)
            await self.notifications.publish(
                Notification(
                    route.project,
                    f"manager acknowledged feedback for {target.id}",
                    NotificationLevel.DECISION,
                )
            )
        elif bool(outcome.get("needs_input", False)) and candidates:
            self._pending_feedback[route.project] = (
                feedback_text,
                tuple(task.id for task in candidates),
            )
        if pending_id is not None:
            self.notifications.resolve(pending_id)
        self.save_state()

    def _routing_snapshot(self) -> dict[str, object]:
        projects: list[dict[str, object]] = []
        for project in self.config.projects:
            tasks = self.backlogs.for_project(project.name).load()
            active_ids = set(self.state.active_tasks.get(project.name, []))
            waiting_ids = set(self.state.waiting_tasks.get(project.name, []))

            def rows(
                project_tasks: list[Task],
                states: set[TaskState],
                ids: set[str] | None = None,
            ) -> list[dict[str, str]]:
                return [
                    {"id": task.id, "title": task.title, "state": task.state.value}
                    for task in project_tasks
                    if task.state in states and (ids is None or task.id in ids)
                ][:20]

            manager = self.managers.get(project.name)
            projects.append(
                {
                    "name": project.name,
                    "aliases": list(project.aliases),
                    "manager_status": manager.phase,
                    "active": rows(tasks, {TaskState.STARTED}, active_ids - waiting_ids),
                    "waiting": rows(tasks, {TaskState.STARTED}, waiting_ids),
                    "queued": rows(tasks, {TaskState.QUEUED}),
                    "counts": {
                        "active": len(active_ids - waiting_ids),
                        "waiting": len(waiting_ids),
                        "queued": sum(task.state is TaskState.QUEUED for task in tasks),
                        "done": sum(task.state is TaskState.DONE for task in tasks),
                        "failed": sum(task.state is TaskState.FAILED for task in tasks),
                    },
                }
            )
        return {
            "projects": projects,
            "last_project": self.state.last_project,
            "pending_route": (
                self.state.pending_route.request if self._active_pending_route() else None
            ),
            "pending_questions": [
                {
                    "project": item.project,
                    "task_id": item.context_id,
                    "message": item.message,
                }
                for item in self.notifications.pending
            ],
            "voice_enabled": self.voice_enabled,
        }

    async def _dispatch_master_decision(
        self,
        text: str,
        decision: MasterDecision,
        input_id: str | None,
        source: InputSource,
    ) -> None:
        if decision.clarification:
            self._set_pending_route(text, decision.clarification, source)
            await self.notifications.publish_or_replace_pending(
                Notification(
                    "master",
                    decision.clarification,
                    NotificationLevel.INPUT,
                    needs_input=True,
                    context_id="master-route",
                )
            )
            self.save_state()
            return

        self._clear_pending_route()
        completed = set(self.state.completed_route_actions.get(input_id or "", []))
        failures: list[str] = []
        for index, route in enumerate(decision.routes):
            if index in completed:
                continue
            try:
                await self._dispatch_master_route(text, route, input_id, index, source)
            except Exception as exc:
                failures.append(f"route {index + 1}: {exc}")
                await self.notifications.publish(
                    Notification(
                        route.project or "master",
                        f"Master route {index + 1} failed: {exc}",
                        NotificationLevel.ERROR,
                    )
                )
                continue
            if input_id is not None:
                completed.add(index)
                self.state.completed_route_actions[input_id] = sorted(completed)
                self.save_state()
        self.save_state()
        if failures and input_id is not None:
            raise RuntimeError("; ".join(failures))

    async def _dispatch_master_route(
        self,
        text: str,
        route: MasterRoute,
        input_id: str | None,
        index: int,
        source: InputSource,
    ) -> None:
        if route.kind is MasterIntent.TASK:
            assert route.project is not None
            criteria = "\n".join(f"- {item}" for item in route.acceptance_criteria)
            sections = [route.description]
            if criteria:
                sections.append(f"Acceptance criteria:\n{criteria}")
            sections.append(f"Original request:\n{text}")
            task = Task.create(
                route.title,
                "\n\n".join(section for section in sections if section),
                self._task_kind(f"{route.title} {route.description}"),
                TaskSource.USER,
            )
            if input_id is not None:
                suffix = f"-{index}" if index else ""
                task = replace(task, id=f"inbox-{input_id}{suffix}")
            backlog = self.backlogs.for_project(route.project)
            try:
                backlog.add(task)
            except ValueError as exc:
                if "duplicate task id" not in str(exc):
                    raise
                task = backlog.get(task.id)
            await self.notifications.publish(
                Notification(
                    route.project,
                    f"queued {task.id}: {task.title}",
                    NotificationLevel.PENDING,
                )
            )
            self.state.last_project = route.project
            self.save_state()
            self._start_background_schedule(route.project, task)
            return

        if route.kind is MasterIntent.FEEDBACK:
            assert route.project is not None and route.task_id is not None
            if source is InputSource.VOICE:
                await self._queue_voice_feedback(route.project, route.task_id, text)
                return
            backlog = self.backlogs.for_project(route.project)
            feedback_id = f"route-{input_id}-{index}" if input_id is not None else None
            backlog.add_feedback(
                route.task_id,
                text,
                FeedbackStatus.MANAGER,
                feedback_id,
            )
            if route.task_id in self.state.active_tasks.get(route.project, []):
                await self._preempt_task(route.project, route.task_id)
            await self.notifications.publish(
                Notification(
                    route.project,
                    f"manager accepted feedback for {route.task_id}",
                    NotificationLevel.DECISION,
                )
            )
            return

        if route.kind is MasterIntent.ANSWER:
            assert route.project is not None and route.task_id is not None
            if route.task_id not in self.state.waiting_tasks.get(route.project, []):
                return
            backlog = self.backlogs.for_project(route.project)
            pending_id = self._latest_pending_id(route.project, context_id=route.task_id)
            await self.managers.get(route.project).resume_waiting(
                text, backlog.get(route.task_id), backlog
            )
            if pending_id is not None:
                self.notifications.resolve(pending_id)
            return

        if route.kind is MasterIntent.CONVERSATION:
            if route.project is None:
                assert route.response
                await self.notifications.publish(
                    Notification("master", route.response, NotificationLevel.INFO)
                )
                return
            assert route.project is not None
            backlog = self.backlogs.for_project(route.project)
            candidates = [
                task
                for task in backlog.load()
                if task.state in {TaskState.QUEUED, TaskState.STARTED}
            ]
            await self.managers.get(route.project).forward(text, backlog, candidates)
            return

        if route.kind is MasterIntent.META:
            self.meta_learning.record(text, "nudge")
            await self.notifications.publish(
                Notification("master", "updated meta preferences", NotificationLevel.DECISION)
            )
            return

        if route.kind is MasterIntent.STATUS:
            await self.notifications.publish(
                Notification("master", route.response, NotificationLevel.INFO)
            )
            return

        if route.kind is MasterIntent.CONTROL:
            commands = {
                "quit": "/quit",
                "clear_tasks": "/clear-tasks",
                "voice_on": "/voice on",
                "voice_off": "/voice off",
                "voice_toggle": "/voice toggle",
                "sessions": "/sessions",
            }
            command = commands[route.control or ""]
            await self.notifications.publish(
                Notification(
                    "master",
                    f"Use the explicit command {command} to perform that control action.",
                    NotificationLevel.INPUT,
                    needs_input=True,
                    context_id="master-control",
                )
            )
            return
        if route.kind is MasterIntent.NO_ACTION:
            return
        raise RuntimeError(f"unsupported Master route: {route.kind}")

    async def _input_loop(self) -> None:
        while True:
            envelope = await self.inputs.get_envelope()
            await self.handle_input(envelope.text, source=envelope.source)

    async def _schedule_new_task(self, project: str, task: Task) -> bool:
        backlog = self.backlogs.for_project(project)
        active_ids = set(self.state.active_tasks.get(project, []))
        active_ids.update(
            task_id for project_name, task_id in self._running_tasks if project_name == project
        )
        active: list[Task] = []
        for task_id in active_ids:
            if task_id == task.id:
                continue
            try:
                candidate = backlog.get(task_id)
            except KeyError:
                continue
            if candidate.state in {TaskState.QUEUED, TaskState.STARTED}:
                active.append(candidate)
        if not active:
            return True
        try:
            decision = await self.managers.get(project).schedule(task, active)
        except Exception as exc:
            await self.notifications.publish(
                Notification(
                    project,
                    f"manager scheduling failed for {task.id}; left queued: {exc}",
                    NotificationLevel.ERROR,
                )
            )
            return False

        reason = f": {decision.reason}" if decision.reason else ""
        if decision.action is ScheduleAction.QUEUE:
            await self.notifications.publish(
                Notification(
                    project,
                    f"manager queued {task.id} behind active work{reason}",
                    NotificationLevel.DECISION,
                )
            )
            return True

        project_config = self.config.project(project)
        if decision.action is ScheduleAction.PARALLEL:
            if not self.config.use_worktrees or len(active) >= project_config.max_workers:
                await self.notifications.publish(
                    Notification(
                        project,
                        f"manager requested parallel work for {task.id}, but capacity or "
                        "worktree isolation is unavailable; left queued",
                        NotificationLevel.WARNING,
                    )
                )
                return True
        else:
            for target_id in decision.target_task_ids:
                await self._preempt_task(project, target_id)

        self.state.allow_parallel_task(project, task.id)
        self.save_state()
        action = "parallelized" if decision.action is ScheduleAction.PARALLEL else "prioritized"
        await self.notifications.publish(
            Notification(
                project,
                f"manager {action} {task.id}{reason}",
                NotificationLevel.DECISION,
            )
        )
        return True

    def _start_background_schedule(self, project: str, task: Task) -> None:
        if self._clearing_tasks:
            return
        key = ("schedule", project, task.id)
        existing = self._background_tasks.get(key)
        retry_at = self._schedule_retry_at.get(key, 0.0)
        if (existing is not None and not existing.done()) or (
            asyncio.get_running_loop().time() < retry_at
        ):
            return
        self.state.add_pending_schedule(project, task.id)
        self.save_state()
        background = asyncio.create_task(self._run_background_schedule(project, task, key))
        self._background_tasks[key] = background

        def finished(done: asyncio.Task[None]) -> None:
            if self._background_tasks.get(key) is done:
                self._background_tasks.pop(key, None)
            if not done.cancelled():
                done.exception()

        background.add_done_callback(finished)

    async def _run_background_schedule(
        self, project: str, task: Task, key: tuple[str, str, str]
    ) -> None:
        completed = await self._schedule_new_task(project, task)
        if completed:
            self.state.remove_pending_schedule(project, task.id)
            self._schedule_attempts.pop(key, None)
            self._schedule_retry_at.pop(key, None)
            self.save_state()
        else:
            attempts = self._schedule_attempts.get(key, 0) + 1
            self._schedule_attempts[key] = attempts
            self._schedule_retry_at[key] = asyncio.get_running_loop().time() + min(30, 2**attempts)

    async def _queue_voice_feedback(self, project: str, task_id: str, text: str) -> None:
        key = (project, task_id)
        first_fragment = key not in self._voice_feedback_buffers
        self._voice_feedback_buffers.setdefault(key, []).append(text)
        if first_fragment and task_id in self.state.active_tasks.get(project, []):
            await self._preempt_task(project, task_id)
        existing = self._voice_feedback_tasks.get(key)
        if existing is not None and not existing.done():
            existing.cancel()
        self._schedule_voice_feedback_flush(project, task_id)
        self.save_state()

    def _schedule_voice_feedback_flush(self, project: str, task_id: str) -> None:
        key = (project, task_id)
        flush = asyncio.create_task(self._flush_voice_feedback(project, task_id))
        self._voice_feedback_tasks[key] = flush

        def finished(done: asyncio.Task[None]) -> None:
            if self._voice_feedback_tasks.get(key) is done:
                self._voice_feedback_tasks.pop(key, None)
            if not done.cancelled():
                done.exception()

        flush.add_done_callback(finished)

    def _restore_voice_feedback_tasks(self) -> None:
        for project, task_id in tuple(self._voice_feedback_buffers):
            existing = self._voice_feedback_tasks.get((project, task_id))
            if existing is None or existing.done():
                self._schedule_voice_feedback_flush(project, task_id)

    async def _flush_voice_feedback(self, project: str, task_id: str) -> None:
        await asyncio.sleep(VOICE_FEEDBACK_SETTLE_SECONDS)
        key = (project, task_id)
        fragments = list(self._voice_feedback_buffers.get(key, []))
        if not fragments:
            return
        backlog = self.backlogs.for_project(project)
        try:
            task = backlog.get(task_id)
        except KeyError:
            self._voice_feedback_buffers.pop(key, None)
            self.save_state()
            return
        if task.state not in {TaskState.QUEUED, TaskState.STARTED}:
            self._voice_feedback_buffers.pop(key, None)
            self.save_state()
            return
        text = " ".join(fragment.strip() for fragment in fragments if fragment.strip())
        if not text:
            self._voice_feedback_buffers.pop(key, None)
            self.save_state()
            return
        backlog.add_feedback(task_id, text, FeedbackStatus.MANAGER)
        self._voice_feedback_buffers.pop(key, None)
        if task_id in self.state.active_tasks.get(project, []):
            await self._preempt_task(project, task_id)
        await self.notifications.publish(
            Notification(
                project,
                f"manager accepted feedback for {task_id}",
                NotificationLevel.DECISION,
            )
        )
        self.save_state()

    def _has_pending_voice_feedback(self, project: str, task_id: str) -> bool:
        return (project, task_id) in self._voice_feedback_buffers

    async def clear_manager_tasks(self) -> None:
        self._clearing_tasks = True
        try:
            removed = 0
            background = list(self._background_tasks.values())
            await self._cancel_tasks(background, timeout=None)
            self._background_tasks.clear()
            voice_feedback = list(self._voice_feedback_tasks.values())
            await self._cancel_tasks(voice_feedback, timeout=None)
            self._voice_feedback_tasks.clear()
            self._voice_feedback_buffers.clear()
            self._schedule_attempts.clear()
            self._schedule_retry_at.clear()
            for project in self.config.projects:
                await self._cancel_project_tasks(project.name)
            await self.managers.clear_planning()
            for project in self.config.projects:
                backlog = self.backlogs.for_project(project.name)
                removed += len(backlog.load())
                backlog.save([])
                self.state.active_tasks.pop(project.name, None)
                self.state.waiting_tasks.pop(project.name, None)
                self.state.parallel_tasks.pop(project.name, None)
                self.state.pending_schedules.pop(project.name, None)
                self._pending_feedback.pop(project.name, None)
                for notification in tuple(self.notifications.pending):
                    if notification.project == project.name:
                        self.notifications.resolve(notification.id)
            self._running_tasks.clear()
            self._execution_tasks = {
                key: task for key, task in self._execution_tasks.items() if not task.done()
            }
            self._recover_tasks.clear()
            self.save_state()
            await self.notifications.publish(
                Notification(
                    "master",
                    f"cleared {removed} task{'s' if removed != 1 else ''} from manager queues",
                    NotificationLevel.DECISION,
                )
            )
        finally:
            self._clearing_tasks = False

    @property
    def voice_enabled(self) -> bool:
        return self._voice_enabled

    @property
    def voice_draft(self) -> VoiceDraft | None:
        return self.state.voice_draft

    async def set_voice_enabled(
        self, enabled: bool, notify: bool = True, persist: bool = True
    ) -> None:
        async with self._voice_lock:
            if enabled == self._voice_enabled:
                if persist and enabled != self._voice_preference:
                    self._voice_preference = enabled
                    self.state.voice_enabled = enabled
                    self.save_state()
                return
            if enabled:
                executable = self.config.voice.command[0]
                if shutil.which(executable) is None:
                    raise RuntimeError(f"voice executable not found: {executable}")
                capture = VoiceCapture(self._voice_command(), self.config.voice.silence_seconds)
                self.voice = capture
                self._voice_enabled = True
                self._voice_task = asyncio.create_task(self._voice_loop(capture))
                self._restore_voice_draft_timer()
            else:
                capture = self.voice
                task = self._voice_task
                self.voice = None
                self._voice_task = None
                self._voice_enabled = False
                if task is not None:
                    task.cancel()
                if capture is not None:
                    await capture.stop()
                if task is not None:
                    await asyncio.gather(task, return_exceptions=True)
                if self._voice_draft_task is not None:
                    self._voice_draft_task.cancel()
                    self._voice_draft_task = None
                if self.state.voice_draft is not None:
                    self.state.voice_draft.status = VoiceDraftStatus.PAUSED
                    self.state.voice_draft.updated_at = now_iso()
            if persist:
                self._voice_preference = enabled
                self.state.voice_enabled = enabled
                self.save_state()
            if notify:
                state = "on" if enabled else "off"
                await self.notifications.publish(
                    Notification("master", f"voice recording {state}", NotificationLevel.DECISION)
                )

    async def _voice_loop(self, capture: VoiceCapture) -> None:
        try:
            async for event in capture.events():
                await self._handle_voice_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.voice is capture:
                self.voice = None
                self._voice_task = None
                self._voice_enabled = False
                await capture.stop()
            await self.notifications.publish(
                Notification("master", f"voice input stopped: {exc}", NotificationLevel.ERROR)
            )

    def _voice_command(self) -> tuple[str, ...]:
        command = list(self.config.voice.command)
        executable = Path(command[0]).name
        if executable == "whisper-stream" and not any(
            part in {"-vth", "--vad-thold"} for part in command
        ):
            command.extend(("--vad-thold", str(self.config.voice.vad_threshold)))
        return tuple(command)

    async def _handle_voice_event(self, event: VoiceEvent) -> None:
        existing = self.state.voice_draft.text if self.state.voice_draft is not None else ""
        text = merge_voice_draft(existing, event.text)
        if is_cancel_command(event.text):
            if self._active_pending_route() is not None:
                if self._voice_draft_task is not None:
                    self._voice_draft_task.cancel()
                    self._voice_draft_task = None
                self.state.voice_draft = None
                self._clear_pending_route()
                await self.notifications.publish(
                    Notification("master", "cancelled pending question", NotificationLevel.DECISION)
                )
                return
            await self.cancel_voice_draft()
            return
        if self._voice_draft_task is not None:
            self._voice_draft_task.cancel()
            self._voice_draft_task = None
        status = (
            VoiceDraftStatus.PAUSED
            if event.kind is VoiceEventKind.PAUSE
            else VoiceDraftStatus.LISTENING
        )
        self._set_voice_draft(text, status)
        if event.kind is VoiceEventKind.COMMIT:
            await self.submit_voice_draft()
        elif event.kind is VoiceEventKind.PAUSE:
            if is_incomplete_utterance(text):
                delay = max(
                    0.01,
                    self.config.voice.incomplete_silence_seconds
                    - self.config.voice.silence_seconds,
                )
                self._voice_draft_task = asyncio.create_task(
                    self._submit_incomplete_voice_draft(delay)
                )
            else:
                await self.submit_voice_draft()

    async def _submit_incomplete_voice_draft(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await self.submit_voice_draft()
        except asyncio.CancelledError:
            raise
        finally:
            if self._voice_draft_task is asyncio.current_task():
                self._voice_draft_task = None

    def _restore_voice_draft_timer(self) -> None:
        draft = self.state.voice_draft
        if (
            draft is None
            or draft.status is not VoiceDraftStatus.PAUSED
            or not is_incomplete_utterance(draft.text)
        ):
            return
        extension = max(
            0.01,
            self.config.voice.incomplete_silence_seconds - self.config.voice.silence_seconds,
        )
        try:
            elapsed = max(
                0.0,
                (datetime.now(UTC) - datetime.fromisoformat(draft.updated_at)).total_seconds(),
            )
        except ValueError:
            elapsed = 0.0
        self._voice_draft_task = asyncio.create_task(
            self._submit_incomplete_voice_draft(max(0.01, extension - elapsed))
        )

    def _set_voice_draft(self, text: str, status: VoiceDraftStatus) -> None:
        if self.state.voice_draft is None:
            self.state.voice_draft = VoiceDraft(text=text, status=status)
        else:
            self.state.voice_draft.text = text
            self.state.voice_draft.status = status
            self.state.voice_draft.updated_at = now_iso()
        self.save_state()

    def update_voice_draft(self, text: str) -> None:
        if self.state.voice_draft is None:
            return
        self._set_voice_draft(text, self.state.voice_draft.status)

    async def submit_voice_draft(self, text: str | None = None) -> None:
        draft = self.state.voice_draft
        submitted = (text if text is not None else (draft.text if draft else "")).strip()
        current = asyncio.current_task()
        if self._voice_draft_task is not None and self._voice_draft_task is not current:
            self._voice_draft_task.cancel()
        self._voice_draft_task = None
        self.state.voice_draft = None
        self.save_state()
        if submitted:
            await self.notifications.publish(
                Notification("master", submitted, input_source=InputSource.VOICE)
            )
            await self.inputs.put(submitted, InputSource.VOICE)

    async def cancel_voice_draft(self) -> None:
        if self._voice_draft_task is not None:
            self._voice_draft_task.cancel()
            self._voice_draft_task = None
        had_draft = self.state.voice_draft is not None
        self.state.voice_draft = None
        self.save_state()
        if had_draft:
            await self.notifications.publish(
                Notification("master", "voice draft cancelled", NotificationLevel.DECISION)
            )

    async def _tui_loop(self) -> None:
        tui = MasterTUI(
            self.notifications,
            self.inputs.put,
            self.set_voice_enabled,
            lambda: self.voice_enabled,
            self.stop_event.set,
            self.manager_queue_snapshot,
            self.state.stream_position,
            self.state.stream_at_end,
            self._save_stream_position,
            lambda: self.voice_draft,
            self.update_voice_draft,
            self.submit_voice_draft,
            self.cancel_voice_draft,
            self.worker_session_tail,
        )
        await tui.run_async()

    def _save_stream_position(self, position: float, at_end: bool) -> None:
        self.state.stream_position = position
        self.state.stream_at_end = at_end
        self.save_state()

    def manager_queue_snapshot(self) -> tuple[ManagerQueueView, ...]:
        snapshots: list[ManagerQueueView] = []
        live_statuses = {SessionStatus.STARTING, SessionStatus.IDLE, SessionStatus.BUSY}
        for project in self.config.projects:
            manager = self.managers.get(project.name)
            manager_sessions = [
                record
                for record in self.state.sessions.values()
                if record.project == project.name
                and record.role is SessionRole.MANAGER
                and record.status in live_statuses
            ]
            status = (
                manager.phase
                if manager.phase != "idle"
                else ("idle" if manager_sessions else "sleeping")
            )
            tasks = self.backlogs.for_project(project.name).load()
            active = [task for task in tasks if task.state in {TaskState.QUEUED, TaskState.STARTED}]
            recent = sorted(
                (task for task in tasks if task.state is TaskState.DONE),
                key=lambda task: task.updated_at,
                reverse=True,
            )[:3]
            views = tuple(
                self._task_queue_view(
                    project.name,
                    task,
                    manager.task_phase(task.id),
                    manager.task_planned_workers(task.id),
                )
                for task in (*active, *recent)
            )
            snapshots.append(ManagerQueueView(project.name, status, views))
        return tuple(snapshots)

    async def worker_session_tail(self, worker_id: str) -> SessionTailView:
        record = self.state.sessions.get(worker_id)
        if record is None or record.role is not SessionRole.WORKER:
            return SessionTailView("unavailable")
        if record.status is SessionStatus.FAILED:
            return SessionTailView("failed", record.session_tail)
        if record.status is SessionStatus.STARTING:
            return SessionTailView("loading")
        handle = self.registry.handles.get(worker_id)
        text = record.session_tail
        if handle is not None and record.session_id is not None:
            try:
                messages = await handle.client.messages(
                    record.session_id, limit=20, request_timeout=2
                )
            except (TimeoutError, OpenCodeError):
                pass
            else:
                text = session_tail_text(messages)
                if text != record.session_tail:
                    record.session_tail = text
                    self.save_state()
        if not text and (handle is None or record.session_id is None):
            return SessionTailView("unavailable")
        task = (
            self.backlogs.for_project(record.project).get(record.task_id)
            if record.task_id is not None
            else None
        )
        if task and task.state is TaskState.FAILED:
            state = "failed"
        elif task and task.state is TaskState.DONE:
            state = "completed"
        else:
            state = record.status.value
        return SessionTailView(state if text else "empty", text)

    def _task_queue_view(
        self,
        project: str,
        task: Task,
        task_phase: str,
        planned_workers: int,
    ) -> TaskQueueView:
        worker_records = tuple(
            record
            for record in self.state.sessions.values()
            if record.project == project
            and record.role is SessionRole.WORKER
            and record.task_id == task.id
        )
        if task.state is TaskState.STARTED:
            if task.id in self.state.waiting_tasks.get(project, []):
                activity = "waiting"
            else:
                workers = sum(
                    record.status
                    in {SessionStatus.STARTING, SessionStatus.IDLE, SessionStatus.BUSY}
                    for record in worker_records
                )
                activity = (
                    f"workers {workers}/{planned_workers or workers}"
                    if workers
                    else (task_phase if task_phase != "idle" else "manager working")
                )
        elif task.state is TaskState.QUEUED and task_phase == "planning":
            activity = "planning"
        else:
            activity = task.state.value
        feedback = tuple((item.status.value, item.text) for item in task.feedback[-3:])
        now = datetime.now(UTC)
        live_statuses = {SessionStatus.STARTING, SessionStatus.IDLE, SessionStatus.BUSY}
        ordered_workers = sorted(
            worker_records,
            key=lambda record: (
                task.state in {TaskState.QUEUED, TaskState.STARTED}
                and record.status in live_statuses,
                record.started_at,
            ),
            reverse=True,
        )
        worker_views = tuple(
            WorkerQueueView(
                record.id,
                record.assignment or f"worker:{record.id[:6]} → task {task.id}",
                record.status.value,
                record.token_count,
                _safe_age(now, record.last_activity_at) >= WORKER_STALE_SECONDS,
            )
            for record in ordered_workers
        )
        return TaskQueueView(
            task.id, task.title, task.state.value, activity, feedback, worker_views
        )

    async def _render_loop(self) -> None:
        renderer = StreamRenderer(sys.stdout, self._stream_task_title)
        rendered_ids = {notification.id for notification in self.notifications.history}
        renderer.render(self.notifications.history)
        while True:
            batch = await self.notifications.next_batch(self.config.batch_window)
            renderer.render(item for item in batch if item.id not in rendered_ids)
            rendered_ids.update(item.id for item in batch)

    def _stream_task_title(self, project: str, task_id: str) -> str | None:
        try:
            backlog = self.backlogs.for_project(project)
            if task_id:
                return backlog.get(task_id).title
            terminal = [
                task for task in backlog.load() if task.state in {TaskState.DONE, TaskState.FAILED}
            ]
            return terminal[0].title if len(terminal) == 1 else None
        except (KeyError, ValueError):
            return None

    async def _backlog_loop(self) -> None:
        while True:
            if self._clearing_tasks:
                await asyncio.sleep(self.config.backlog_poll_interval)
                continue
            for project in self.config.projects:
                if self._clearing_tasks:
                    break
                backlog = self.backlogs.for_project(project.name)
                manager = self.managers.get(project.name)
                tasks = backlog.load()
                for queued in tasks:
                    if queued.state is TaskState.QUEUED and not self._has_pending_voice_feedback(
                        project.name, queued.id
                    ):
                        await manager.start_planning(queued, backlog)
                        if queued.id in self.state.pending_schedules.get(project.name, []):
                            self._start_background_schedule(project.name, queued)
                running_ids = {
                    task_id
                    for project_name, task_id in self._running_tasks
                    if project_name == project.name
                }
                waiting_ids = set(self.state.waiting_tasks.get(project.name, []))
                task_limit = project.max_workers if self.config.use_worktrees else 1
                capacity = task_limit - len(running_ids | waiting_ids)
                if capacity <= 0:
                    continue
                candidates = [
                    item
                    for item in backlog.eligible()
                    if manager.plan_ready(item)
                    and not self._has_pending_voice_feedback(project.name, item.id)
                ]
                recovering = [
                    task
                    for task in tasks
                    if task.state is TaskState.STARTED
                    and (project.name, task.id) in self._recover_tasks
                    and task.id not in waiting_ids
                    and not self._has_pending_voice_feedback(project.name, task.id)
                ]
                active_ids = set(self.state.active_tasks.get(project.name, [])) | running_ids
                parallel_ids = set(self.state.parallel_tasks.get(project.name, []))
                dispatched = False
                while capacity > 0:
                    task = next(
                        (
                            item
                            for item in candidates
                            if item.id in parallel_ids and item.id not in running_ids
                        ),
                        None,
                    )
                    if task is None:
                        task = next(
                            (item for item in recovering if item.id not in running_ids), None
                        )
                    if task is None and not active_ids:
                        task = next(
                            (item for item in candidates if item.id not in running_ids), None
                        )
                    if task is None:
                        break
                    key = (project.name, task.id)
                    self._recover_tasks.discard(key)
                    self.state.remove_parallel_task(project.name, task.id)
                    self._running_tasks.add(key)
                    running_ids.add(task.id)
                    active_ids.add(task.id)
                    capacity -= 1
                    dispatched = True
                    execution = asyncio.create_task(
                        self.managers.get(project.name).execute(task, backlog)
                    )
                    self._execution_tasks[key] = execution
                    execution.add_done_callback(
                        lambda done, execution_key=key: self._execution_finished(
                            done, execution_key
                        )
                    )
                if dispatched:
                    self.save_state()
            await asyncio.sleep(self.config.backlog_poll_interval)

    async def _inbox_loop(self) -> None:
        inbox = self.config.data_dir / "state" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        while True:
            for path in sorted(inbox.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    identifier = path.stem
                    if identifier not in self.state.processed_inputs:
                        await self.handle_input(str(data["text"]), identifier, InputSource.INBOX)
                        self.state.processed_inputs.append(identifier)
                        self.state.processed_inputs = self.state.processed_inputs[-1000:]
                        retained = set(self.state.processed_inputs)
                        self.state.routing_receipts = {
                            key: value
                            for key, value in self.state.routing_receipts.items()
                            if key in retained
                        }
                        self.state.completed_route_actions = {
                            key: value
                            for key, value in self.state.completed_route_actions.items()
                            if key in retained
                        }
                        self.save_state()
                    path.unlink()
                except (json.JSONDecodeError, KeyError, OSError) as exc:
                    failed = path.with_suffix(".failed")
                    with suppress(OSError):
                        path.replace(failed)
                    await self.notifications.publish(
                        Notification(
                            "master",
                            f"invalid inbox item {path.name}: {exc}",
                            NotificationLevel.ERROR,
                        )
                    )
                except Exception as exc:
                    await self.notifications.publish(
                        Notification(
                            "master",
                            f"inbox item {path.name} retained after processing error: {exc}",
                            NotificationLevel.ERROR,
                        )
                    )
            await asyncio.sleep(0.25)

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(min(30.0, self.config.idle_timeout))
            active_tasks = {
                task_id for task_ids in self.state.active_tasks.values() for task_id in task_ids
            }
            preserve = {
                record.id
                for record in self.state.sessions.values()
                if record.project in self.state.active_tasks or record.task_id in active_tasks
            }
            if self.master_router.handle is not None:
                preserve.add(self.master_router.handle.record.id)
            await self.registry.reap_idle(self.config.idle_timeout, preserve)

    async def _before_restart(self) -> None:
        await self.notifications.publish(
            Notification("master", "source changed; saving state and restarting")
        )
        self.save_state()

    def _execution_finished(self, task: asyncio.Task[None], key: tuple[str, str]) -> None:
        self._running_tasks.discard(key)
        if self._execution_tasks.get(key) is task:
            self._execution_tasks.pop(key, None)

    async def _preempt_task(self, project: str, task_id: str) -> None:
        execution = self._execution_tasks.get((project, task_id))
        if execution is not None and not execution.done():
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
            self._resolve_pending_context(project, task_id)
            return
        if task_id not in self.state.waiting_tasks.get(project, []):
            return
        backlog = self.backlogs.for_project(project)
        try:
            task = backlog.get(task_id)
        except KeyError:
            self.state.remove_active_task(project, task_id)
            self.state.remove_waiting_task(project, task_id)
            self.save_state()
            return
        await self.managers.get(project).preempt_waiting(task, backlog)
        self._resolve_pending_context(project, task_id)

    async def _cancel_project_tasks(self, project: str) -> None:
        executions = [
            execution
            for (project_name, _), execution in self._execution_tasks.items()
            if project_name == project and not execution.done()
        ]
        if executions:
            await self._cancel_tasks(executions, timeout=None)

    @staticmethod
    async def _cancel_tasks(tasks: list[asyncio.Task[object]], timeout: float | None = 1.0) -> None:
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        if timeout is None:
            await asyncio.gather(*tasks, return_exceptions=True)
            return
        done, _ = await asyncio.wait(tasks, timeout=timeout)
        for task in done:
            if not task.cancelled():
                task.exception()

    def _initialize_data(self) -> None:
        for directory in (
            self.config.data_dir / "backlogs",
            self.config.data_dir / "preferences",
            self.config.data_dir / "meta",
            self.config.data_dir / "state",
        ):
            directory.mkdir(parents=True, exist_ok=True)
        for project in self.config.projects:
            backlog = self.backlogs.for_project(project.name)
            if not backlog.path.exists():
                backlog.save([])
            else:
                backlog.remove_failed()
        self.save_state()

    def _reconcile_task_state(self) -> None:
        for project in self.config.projects:
            backlog = self.backlogs.for_project(project.name)
            tasks = {task.id: task for task in backlog.load()}
            active_ids = {
                task_id
                for task_id in self.state.active_tasks.get(project.name, [])
                if task_id in tasks and tasks[task_id].state is TaskState.STARTED
            }
            active_ids.update(task.id for task in tasks.values() if task.state is TaskState.STARTED)
            if active_ids:
                self.state.active_tasks[project.name] = sorted(active_ids)
            else:
                self.state.active_tasks.pop(project.name, None)

            waiting_ids = [
                task_id
                for task_id in self.state.waiting_tasks.get(project.name, [])
                if task_id in active_ids
            ]
            if waiting_ids:
                self.state.waiting_tasks[project.name] = waiting_ids
            else:
                self.state.waiting_tasks.pop(project.name, None)

            parallel_ids = [
                task_id
                for task_id in self.state.parallel_tasks.get(project.name, [])
                if task_id in tasks and tasks[task_id].state is TaskState.QUEUED
            ]
            if parallel_ids:
                self.state.parallel_tasks[project.name] = parallel_ids
            else:
                self.state.parallel_tasks.pop(project.name, None)

            pending_schedules = [
                task_id
                for task_id in self.state.pending_schedules.get(project.name, [])
                if task_id in tasks and tasks[task_id].state is TaskState.QUEUED
            ]
            if pending_schedules:
                self.state.pending_schedules[project.name] = pending_schedules
            else:
                self.state.pending_schedules.pop(project.name, None)

            valid_plan_ids = {
                task.id
                for task in tasks.values()
                if task.state in {TaskState.QUEUED, TaskState.STARTED}
            }
            for task_id in tuple(self.state.planning.get(project.name, {})):
                if task_id not in valid_plan_ids:
                    self.state.remove_planning_record(project.name, task_id)

            for task_id in active_ids - set(waiting_ids):
                self._recover_tasks.add((project.name, task_id))
        self.save_state()

    def _latest_pending_id(
        self,
        project: str,
        include_master: bool = False,
        context_id: str | None = None,
    ) -> str | None:
        for notification in reversed(self.notifications.pending):
            if notification.project == project and (
                context_id is None or notification.context_id == context_id
            ):
                return notification.id
        if include_master:
            for notification in reversed(self.notifications.pending):
                if notification.project == "master":
                    return notification.id
        return None

    def _active_pending_route(self) -> PendingRoute | None:
        pending = self.state.pending_route
        if pending is None:
            return None
        try:
            expired = datetime.fromisoformat(pending.expires_at) <= datetime.now(UTC)
        except ValueError:
            expired = True
        if expired:
            self._clear_pending_route()
            return None
        return pending

    def _clear_noise_pending_route(self) -> None:
        pending = self.state.pending_route
        if pending is not None and normalize_transcript(pending.request) is None:
            self._clear_pending_route()

    def _set_pending_route(self, request: str, question: str, source: InputSource) -> None:
        expires_at = datetime.now(UTC) + timedelta(seconds=self.config.voice.clarification_timeout)
        self.state.pending_route = PendingRoute(
            request=request,
            question=question,
            source=source,
            expires_at=expires_at.isoformat(),
        )
        self._schedule_pending_route_expiry()

    def _schedule_pending_route_expiry(self) -> None:
        if self._pending_route_task is not None:
            self._pending_route_task.cancel()
            self._pending_route_task = None
        pending = self.state.pending_route
        if pending is None:
            return
        try:
            delay = max(
                0.0,
                (datetime.fromisoformat(pending.expires_at) - datetime.now(UTC)).total_seconds(),
            )
            asyncio.get_running_loop()
        except (RuntimeError, ValueError):
            return
        self._pending_route_task = asyncio.create_task(
            self._expire_pending_route_after(pending.created_at, delay)
        )

    async def _expire_pending_route_after(self, created_at: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            pending = self.state.pending_route
            if pending is not None and pending.created_at == created_at:
                self._clear_pending_route()
        except asyncio.CancelledError:
            raise
        finally:
            if self._pending_route_task is asyncio.current_task():
                self._pending_route_task = None

    def _clear_pending_route(self) -> None:
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if self._pending_route_task is not None and self._pending_route_task is not current:
            self._pending_route_task.cancel()
        self._pending_route_task = None
        self.state.pending_route = None
        self._resolve_pending_context("master", "master-route")
        self.save_state()

    def _resolve_pending_context(self, project: str, context_id: str) -> None:
        for notification in tuple(self.notifications.pending):
            if notification.project == project and notification.context_id == context_id:
                self.notifications.resolve(notification.id)

    def _infer_feedback_task(self, text: str, project: str, candidates: list[Task]) -> Task | None:
        active_ids = set(self.state.active_tasks.get(project, []))
        active = [task for task in candidates if task.id in active_ids]
        selected = self._select_task(text, active)
        if selected is not None:
            return selected
        if len(candidates) == 1:
            return candidates[0]
        return self._select_task(text, candidates)

    @staticmethod
    def _select_task(text: str, candidates: list[Task]) -> Task | None:
        if len(candidates) == 1:
            return candidates[0]
        words = {word for word in re.findall(r"[a-z0-9]+", text.casefold()) if len(word) > 2}
        scored = [
            (
                len(
                    words
                    & {
                        word
                        for word in re.findall(r"[a-z0-9]+", task.title.casefold())
                        if len(word) > 2
                    }
                ),
                task,
            )
            for task in candidates
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            return scored[0][1]
        return None

    @staticmethod
    def _task_kind(text: str) -> TaskKind:
        lowered = text.casefold()
        if "fix" in lowered or "bug" in lowered:
            return TaskKind.BUG
        if "investigate" in lowered or "research" in lowered:
            return TaskKind.INVESTIGATION
        if "update" in lowered or "remove" in lowered:
            return TaskKind.CHORE
        return TaskKind.FEATURE


def enqueue_input(config: MasterConfig, text: str) -> Path:
    inbox = config.data_dir / "state" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    identifier = uuid4().hex
    temporary = inbox / f".{identifier}.tmp"
    destination = inbox / f"{identifier}.json"
    temporary.write_text(json.dumps({"text": text}) + "\n", encoding="utf-8")
    temporary.replace(destination)
    return destination
