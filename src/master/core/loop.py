from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from master.config import MasterConfig
from master.core.models import Notification, NotificationLevel, SessionRole, SessionStatus
from master.core.queue import NotificationBus
from master.core.restart import SourceWatcher
from master.core.router import InputRouter, RouteKind
from master.core.state import StateStore
from master.harness.manager import ManagerPool
from master.harness.session import SessionRegistry
from master.harness.worktree import WorktreeManager
from master.learning.meta import MetaLearner
from master.learning.preferences import PreferenceStore
from master.learning.project import ProjectLearner
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import FeedbackStatus, Task, TaskKind, TaskSource, TaskState
from master.ui.stream import StreamRenderer
from master.ui.tui import ManagerQueueView, MasterTUI, TaskQueueView
from master.voice.capture import VoiceCapture
from master.voice.queue import InputQueue


class MasterApplication:
    def __init__(self, config: MasterConfig) -> None:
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
        self._voice_task: asyncio.Task[None] | None = None
        self._voice_lock = asyncio.Lock()
        self._running_tasks: set[str] = set()
        self._execution_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_feedback: dict[str, tuple[str, tuple[str, ...]]] = {}
        self._recover_tasks = set(self.state.active_tasks.values()) - set(
            self.state.waiting_tasks.values()
        )

    def save_state(self) -> None:
        self.state.pending_inputs = list(self.notifications.pending)
        self.store.save(self.state)

    async def run(self, interactive: bool = True) -> None:
        errors = self.config.validate_runtime()
        if errors:
            raise RuntimeError("; ".join(errors))
        self._initialize_data()
        self._reconcile_task_state()
        await self.registry.restore(self.managers.system_prompts())
        self.managers.bind_restored()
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
        if self.config.voice.enabled:
            await self.set_voice_enabled(True)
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
            await self.set_voice_enabled(False, notify=False)
            await self.registry.stop_all()
            self.save_state()

    async def handle_input(self, text: str, input_id: str | None = None) -> None:
        text = text.strip()
        if not text:
            return
        if text in {"/quit", ":quit", "quit"}:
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

        route = self.router.route(text, self.state.last_project)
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
            await self._preempt_project(route.project)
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
                Notification(route.project, f"queued {task.id}: {task.title}")
            )
            self.save_state()
            return
        waiting_id = self.state.waiting_tasks.get(route.project)
        if waiting_id is not None:
            backlog = self.backlogs.for_project(route.project)
            try:
                waiting = backlog.get(waiting_id)
            except KeyError:
                self.state.waiting_tasks.pop(route.project, None)
                self.state.active_tasks.pop(route.project, None)
                self.save_state()
            else:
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
            or route.project in self.state.active_tasks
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
            if self.state.active_tasks.get(route.project) == target.id:
                await self._preempt_project(route.project)
        outcome = await self.managers.get(route.project).forward(
            manager_text, project_backlog, candidates
        )
        if target is None:
            returned_id = str(outcome.get("target_task_id") or "")
            target = next((task for task in candidates if task.id == returned_id), None)
            if target is not None:
                if self.state.active_tasks.get(route.project) == target.id:
                    await self._preempt_project(route.project)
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

    async def _input_loop(self) -> None:
        while True:
            await self.handle_input(await self.inputs.get())

    async def clear_manager_tasks(self) -> None:
        removed = 0
        for project in self.config.projects:
            await self._preempt_project(project.name)
            backlog = self.backlogs.for_project(project.name)
            removed += len(backlog.load())
            backlog.save([])
            self.state.active_tasks.pop(project.name, None)
            self.state.waiting_tasks.pop(project.name, None)
            self._pending_feedback.pop(project.name, None)
            for notification in tuple(self.notifications.pending):
                if notification.project == project.name:
                    self.notifications.resolve(notification.id)
        self._running_tasks.clear()
        self._recover_tasks.clear()
        self.save_state()
        await self.notifications.publish(
            Notification(
                "master",
                f"cleared {removed} task{'s' if removed != 1 else ''} from manager queues",
                NotificationLevel.DECISION,
            )
        )

    @property
    def voice_enabled(self) -> bool:
        return self._voice_enabled

    async def set_voice_enabled(self, enabled: bool, notify: bool = True) -> None:
        async with self._voice_lock:
            if enabled == self._voice_enabled:
                return
            if enabled:
                executable = self.config.voice.command[0]
                if shutil.which(executable) is None:
                    raise RuntimeError(f"voice executable not found: {executable}")
                capture = VoiceCapture(self.config.voice.command)
                self.voice = capture
                self._voice_enabled = True
                self._voice_task = asyncio.create_task(self._voice_loop(capture))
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
            if notify:
                state = "on" if enabled else "off"
                await self.notifications.publish(
                    Notification("master", f"voice recording {state}", NotificationLevel.DECISION)
                )

    async def _voice_loop(self, capture: VoiceCapture) -> None:
        try:
            async for line in capture.lines():
                await self.inputs.put(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.voice is capture:
                self.voice = None
                self._voice_task = None
                self._voice_enabled = False
            await self.notifications.publish(
                Notification("master", f"voice input stopped: {exc}", NotificationLevel.ERROR)
            )

    async def _tui_loop(self) -> None:
        tui = MasterTUI(
            self.notifications,
            self.inputs.put,
            self.set_voice_enabled,
            lambda: self.voice_enabled,
            self.stop_event.set,
            self.manager_queue_snapshot,
        )
        await tui.run_async()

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
            status = manager.phase if manager.phase != "idle" else (
                "idle" if manager_sessions else "sleeping"
            )
            tasks = self.backlogs.for_project(project.name).load()
            active = [
                task for task in tasks if task.state in {TaskState.QUEUED, TaskState.STARTED}
            ]
            recent = sorted(
                (task for task in tasks if task.state in {TaskState.DONE, TaskState.FAILED}),
                key=lambda task: task.updated_at,
                reverse=True,
            )[:3]
            views = tuple(
                self._task_queue_view(project.name, task, manager.phase, manager.planned_workers)
                for task in (*active, *recent)
            )
            snapshots.append(ManagerQueueView(project.name, status, views))
        return tuple(snapshots)

    def _task_queue_view(
        self,
        project: str,
        task: Task,
        manager_phase: str,
        planned_workers: int,
    ) -> TaskQueueView:
        if task.state is TaskState.STARTED:
            if self.state.waiting_tasks.get(project) == task.id:
                activity = "waiting"
            else:
                workers = sum(
                    1
                    for record in self.state.sessions.values()
                    if record.project == project
                    and record.role is SessionRole.WORKER
                    and record.task_id == task.id
                    and record.status
                    not in {SessionStatus.STOPPED, SessionStatus.FAILED}
                )
                activity = (
                    f"workers {workers}/{planned_workers or workers}"
                    if workers
                    else (manager_phase if manager_phase != "idle" else "manager working")
                )
        else:
            activity = task.state.value
        feedback = tuple((item.status.value, item.text) for item in task.feedback[-3:])
        return TaskQueueView(task.id, task.title, task.state.value, activity, feedback)

    async def _render_loop(self) -> None:
        renderer = StreamRenderer(sys.stdout)
        while True:
            renderer.render(await self.notifications.next_batch(self.config.batch_window))

    async def _backlog_loop(self) -> None:
        while True:
            for project in self.config.projects:
                if project.name in self.state.waiting_tasks:
                    continue
                execution = self._execution_tasks.get(project.name)
                if execution is not None and not execution.done():
                    continue
                backlog = self.backlogs.for_project(project.name)
                candidates = backlog.eligible()
                for task in backlog.load():
                    if task.state is TaskState.STARTED and task.id in self._recover_tasks:
                        candidates.insert(0, task)
                task = next(
                    (
                        candidate
                        for candidate in candidates
                        if candidate.id not in self._running_tasks
                    ),
                    None,
                )
                if task is None:
                    continue
                self._recover_tasks.discard(task.id)
                self._running_tasks.add(task.id)
                execution = asyncio.create_task(
                    self.managers.get(project.name).execute(task, backlog)
                )
                self._execution_tasks[project.name] = execution
                execution.add_done_callback(
                    lambda done, project_name=project.name, task_id=task.id: (
                        self._execution_finished(done, project_name, task_id)
                    )
                )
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
                        await self.handle_input(str(data["text"]), identifier)
                        self.state.processed_inputs.append(identifier)
                        self.state.processed_inputs = self.state.processed_inputs[-1000:]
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
            active_tasks = set(self.state.active_tasks.values())
            preserve = {
                record.id
                for record in self.state.sessions.values()
                if record.project in self.state.active_tasks or record.task_id in active_tasks
            }
            await self.registry.reap_idle(self.config.idle_timeout, preserve)

    async def _before_restart(self) -> None:
        await self.notifications.publish(
            Notification("master", "source changed; saving state and restarting")
        )
        self.save_state()

    def _execution_finished(self, task: asyncio.Task[None], project: str, task_id: str) -> None:
        self._running_tasks.discard(task_id)
        if self._execution_tasks.get(project) is task:
            self._execution_tasks.pop(project, None)

    async def _preempt_project(self, project: str) -> None:
        execution = self._execution_tasks.get(project)
        if execution is None or execution.done():
            return
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)

    @staticmethod
    async def _cancel_tasks(tasks: list[asyncio.Task[object]]) -> None:
        for task in tasks:
            task.cancel()
        done, _ = await asyncio.wait(tasks, timeout=1)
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
        self.save_state()

    def _reconcile_task_state(self) -> None:
        for project in self.config.projects:
            backlog = self.backlogs.for_project(project.name)
            tasks = {task.id: task for task in backlog.load()}
            active_id = self.state.active_tasks.get(project.name)
            if active_id is not None:
                active = tasks.get(active_id)
                if active is None or active.state not in {TaskState.QUEUED, TaskState.STARTED}:
                    self.state.active_tasks.pop(project.name, None)
                    self.state.waiting_tasks.pop(project.name, None)
                    active_id = None
            if active_id is None:
                started = [task for task in tasks.values() if task.state is TaskState.STARTED]
                if started:
                    active_id = started[0].id
                    self.state.active_tasks[project.name] = active_id
            waiting_id = self.state.waiting_tasks.get(project.name)
            if waiting_id != active_id or (
                waiting_id is not None and tasks[waiting_id].state is not TaskState.STARTED
            ):
                self.state.waiting_tasks.pop(project.name, None)
            if active_id is not None and project.name not in self.state.waiting_tasks:
                self._recover_tasks.add(active_id)
            for task in tasks.values():
                if task.state is TaskState.STARTED and task.id != active_id:
                    backlog.transition(task.id, TaskState.QUEUED)
        self.save_state()

    def _latest_pending_id(self, project: str, include_master: bool = False) -> str | None:
        for notification in reversed(self.notifications.pending):
            if notification.project == project:
                return notification.id
        if include_master:
            for notification in reversed(self.notifications.pending):
                if notification.project == "master":
                    return notification.id
        return None

    def _infer_feedback_task(
        self, text: str, project: str, candidates: list[Task]
    ) -> Task | None:
        active_id = self.state.active_tasks.get(project)
        if active_id is not None:
            active = next((task for task in candidates if task.id == active_id), None)
            if active is not None:
                return active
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
        if scored and scored[0][0] > 0 and (
            len(scored) == 1 or scored[0][0] > scored[1][0]
        ):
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
