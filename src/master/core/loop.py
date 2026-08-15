from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from master.config import MasterConfig
from master.core.models import (
    JOURNAL_RETENTION,
    InputRecord,
    InputSource,
    InputStatus,
    ManagerPhase,
    Notification,
    NotificationCategory,
    NotificationLevel,
    PendingInput,
    PendingInputKind,
    PendingInputStatus,
    PendingRoute,
    ReplyReference,
    RepositoryAction,
    RepositoryActionKind,
    RepositoryActionStatus,
    RepositoryGate,
    RepositoryGateStatus,
    RestartRequest,
    RestartStatus,
    SessionRole,
    SessionStatus,
    StashEntry,
    StashSet,
    StashSetStatus,
    TaskRef,
    VoiceDraft,
    VoiceDraftStatus,
    WorkerArtifactStatus,
    now_iso,
)
from master.core.queue import NotificationBus
from master.core.restart import SourceWatcher
from master.core.state import StateStore
from master.core.status import StatusError, StatusService, format_status
from master.harness.acp import (
    OpenCodeCapabilityError,
    OpenCodeError,
    OpenCodeStructuredOutputError,
)
from master.harness.manager import ManagerPool, ScheduleAction
from master.harness.repository import RepositoryCoordinator, RepositoryInspection
from master.harness.router import (
    MasterDecision,
    MasterIntent,
    MasterLLMRouter,
    MasterRoute,
    RoutingError,
    RoutingErrorKind,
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
INPUT_ROUTING_MAX_ATTEMPTS = 3
INPUT_RETRY_MAX_SECONDS = 30


def _safe_age(now: datetime, iso_string: str) -> float:
    try:
        return (now - datetime.fromisoformat(iso_string)).total_seconds()
    except ValueError:
        return 0.0


class MasterApplication:
    def __init__(
        self,
        config: MasterConfig,
        voice_override: bool | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self._clock = clock or (lambda: datetime.now(UTC))
        self.store = StateStore(config.data_dir / "state")
        self.state = self.store.load()
        self.notifications = NotificationBus(
            config.data_dir / "state" / "notifications.jsonl",
            config.notification_history,
            lambda _: self.save_state(),
            hidden_before=self.state.stream_hidden_before,
        )
        self.notifications.restore_pending(
            [
                item.to_notification()
                for item in self.state.pending_inputs.values()
                if item.status in {PendingInputStatus.OPEN, PendingInputStatus.RESOLVING}
            ]
        )
        self.inputs = InputQueue()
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
            config.data_dir,
            model=config.models.router,
            recent_stream=self._recent_stream_lines,
        )
        self._master_context_hooks: list[Callable[[], dict[str, object]]] = []
        self.worktrees = WorktreeManager(
            config.root / "projects", config.use_worktrees
        )
        self.repositories = RepositoryCoordinator()
        self.status = StatusService(
            config,
            self.state,
            self.backlogs,
            lambda: self.notifications.event_history,
            repository_inspector=self.repositories.inspector,
        )
        self.managers = ManagerPool(
            config.projects,
            self.registry,
            self.worktrees,
            self.preferences,
            self.notifications,
            config.max_total_workers,
            self.repositories,
            manager_model=config.models.manager,
            planner_model=config.models.planner,
            worker_model=config.models.worker,
            reviewer_model=config.models.reviewer,
            integrator_model=config.models.integrator,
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
        self._voice_reply_reference: ReplyReference | None = None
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
        self._replacement_nonce: str | None = None

    def save_state(self) -> None:
        pending_inputs = dict(self.state.pending_inputs)
        current_ids: set[str] = set()
        for notification in self.notifications.pending:
            pending_id = notification.pending_id or notification.id
            current_ids.add(pending_id)
            pending_inputs[pending_id] = PendingInput.from_notification(
                notification, pending_inputs.get(pending_id)
            )
            if notification.context_id == "master-route" and self.state.pending_route is not None:
                pending_inputs[pending_id].original_request = self.state.pending_route.request
                pending_inputs[pending_id].input_source = self.state.pending_route.source.value
                pending_inputs[pending_id].expires_at = self.state.pending_route.expires_at
        timestamp = now_iso()
        for pending_id, pending in pending_inputs.items():
            if pending_id not in current_ids and pending.status in {
                PendingInputStatus.OPEN,
                PendingInputStatus.RESOLVING,
            }:
                pending.status = PendingInputStatus.RESOLVED
                pending.updated_at = timestamp
        self.state.pending_inputs = pending_inputs
        self.state.pending_feedback = {
            project: {"text": text, "candidate_ids": list(candidate_ids)}
            for project, (text, candidate_ids) in self._pending_feedback.items()
        }
        pending_voice_feedback: dict[str, dict[str, list[str]]] = {}
        for (project, task_id), fragments in self._voice_feedback_buffers.items():
            pending_voice_feedback.setdefault(project, {})[task_id] = list(fragments)
        self.state.pending_voice_feedback = pending_voice_feedback
        self.store.save(self.state)

    async def run(self, interactive: bool = True) -> str | None:
        errors = self.config.validate_runtime()
        if errors:
            raise RuntimeError("; ".join(errors))
        self._initialize_data()
        self._reconcile_task_state()
        await self._reconcile_restart_startup()
        await self.managers.initialize_repositories()
        system_prompts = self.managers.system_prompts() | self.master_router.system_prompts()
        await self.registry.restore(system_prompts)
        await self.managers.bind_restored()
        await self.master_router.bind_restored()
        await self._discover_legacy_stashes()
        await self._reconcile_route_effects()
        await self._fence_repository_action_sessions()
        await self._reconcile_stash_sets()
        await self.managers.reconcile_worker_artifacts()
        await self._reconcile_repository_actions()
        await self.managers.reconcile_repository_actions()
        await self.managers.review_terminal_retained_artifacts(self.backlogs)
        await self._reset_interrupted_pending_inputs()
        await self.managers.recover_planners()
        await self._refresh_stash_restorations()
        self._restore_voice_feedback_tasks()
        self._clear_noise_pending_route()
        self._schedule_pending_route_expiry()
        await self.notifications.publish(
            Notification(
                "master",
                "orchestrator started",
                category=NotificationCategory.SYSTEM_LIFECYCLE,
            )
        )

        coroutines = [
            self._input_loop(),
            self._input_retry_loop(),
            self._backlog_loop(),
            self._inbox_loop(),
            self._reaper_loop(),
            self._restart_loop(),
        ]
        if interactive:
            coroutines.append(self._tui_loop())
        else:
            coroutines.append(self._render_loop())
        if self._voice_preference:
            await self.set_voice_enabled(True, notify=False)
        if self.config.auto_restart:
            watcher = SourceWatcher(self.config.root / "src" / "master")
            coroutines.append(watcher.watch(self._source_changed))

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
            cancellation_timeout = None if self._replacement_nonce is not None else 1.0
            if self._execution_tasks:
                await self._cancel_tasks(
                    list(self._execution_tasks.values()), timeout=cancellation_timeout
                )
            if self._background_tasks:
                await self._cancel_tasks(
                    list(self._background_tasks.values()), timeout=cancellation_timeout
                )
            if self._voice_feedback_tasks:
                await self._cancel_tasks(list(self._voice_feedback_tasks.values()))
            if self._voice_draft_task is not None:
                await self._cancel_tasks([self._voice_draft_task])
            if self._pending_route_task is not None:
                await self._cancel_tasks([self._pending_route_task])
            await self.set_voice_enabled(False, notify=False, persist=False)
            if self._replacement_nonce is None:
                await self.registry.stop_all()
            else:
                await self.repositories.wait_for_checkpoint()
            self.save_state()
        return self._replacement_nonce

    async def handle_input(
        self,
        text: str,
        input_id: str | None = None,
        source: InputSource = InputSource.TYPED,
        reply_reference: dict[str, object] | None = None,
    ) -> None:
        text = text.strip()
        if not text:
            return
        if input_id is None:
            input_id = f"interactive-{source.value}-{uuid4().hex}"
        existing = self.state.input_records.get(input_id)
        if reply_reference is None and existing is not None:
            reply_reference = existing.reply_reference
        if existing is not None:
            if existing.status in {InputStatus.ROUTED, InputStatus.FAILED}:
                return
            if (
                existing.decision_receipt is None
                and existing.attempts >= INPUT_ROUTING_MAX_ATTEMPTS
            ):
                existing.status = InputStatus.FAILED
                existing.error_kind = (
                    existing.error_kind or RoutingErrorKind.ROUTER_UNAVAILABLE.value
                )
                existing.error = existing.error or "Master routing retry limit reached"
                existing.retry_at = None
                existing.updated_at = self._clock().isoformat()
                self._prune_terminal_input_records()
                self.save_state()
                return
            if existing.status is InputStatus.WAITING_RETRY and not self._input_retry_due(
                existing
            ):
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
        if text in {"/clear-tasks", ":clear-tasks", "/clearq", ":clearq"}:
            await self.clear_manager_tasks()
            return
        if text in {"/clear-stream", ":clear-stream"}:
            self.state.stream_hidden_before = now_iso()
            self.notifications.clear_history(self.state.stream_hidden_before)
            self.save_state()
            return
        if text in {"/clear", ":clear"}:
            await self.master_router.clear()
            self.state.stream_hidden_before = now_iso()
            self.notifications.clear_history(self.state.stream_hidden_before)
            self.notifications.clear_pending()
            self.state.pending_inputs.clear()
            self.save_state()
            return
        stream_tasks = re.fullmatch(r"[/:]stream\s+tasks\s+(on|off)", text, re.IGNORECASE)
        if stream_tasks is not None:
            enabled = stream_tasks.group(1).casefold() == "on"
            self.state.stream_show_task_updates = enabled
            self.save_state()
            await self.notifications.publish(
                Notification(
                    "master",
                    f"task updates are {'on' if enabled else 'off'}",
                    NotificationLevel.DECISION,
                    category=NotificationCategory.DECISION,
                )
            )
            return
        if text.casefold().startswith(("/status", ":status")):
            await self._handle_status_command(text)
            return

        answer = re.fullmatch(r"/answer\s+(\S+)\s+(.+)", text, re.IGNORECASE | re.DOTALL)
        if answer is not None:
            await self._dispatch_direct_pending_answer(
                input_id, source, text, answer.group(1), answer.group(2)
            )
            return
        direct_pending = self._direct_choice_pending(text)
        if direct_pending is not None:
            await self._dispatch_direct_pending_answer(
                input_id, source, text, direct_pending.id, text
            )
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
        if reply_reference is not None:
            snapshot["reply_reference"] = reply_reference
        routing_text = (
            f"Pending request: {pending_route.request}\n"
            f"Pending question: {pending_route.question}\nUser reply: {text}"
            if pending_route is not None
            else text
        )
        try:
            record = self.state.input_records.get(input_id or "")
            receipt = record.decision_receipt if record is not None else None
            if receipt is None and input_id is not None:
                receipt = self.state.routing_receipts.get(input_id)
            if receipt is not None:
                decision = self.master_router.from_dict(
                    receipt,
                    snapshot,
                    validate_live_targets=False,
                )
            else:
                if input_id is not None:
                    record = record or InputRecord(
                        input_id,
                        source.value,
                        text,
                        InputStatus.ROUTING,
                        reply_reference=reply_reference,
                    )
                    record.status = InputStatus.ROUTING
                    record.attempts += 1
                    record.retry_at = None
                    record.updated_at = now_iso()
                    self.state.input_records[input_id] = record
                    self.save_state()

                def refresh_snapshot() -> dict[str, object]:
                    current = self._routing_snapshot()
                    current["input_source"] = source.value
                    if reply_reference is not None:
                        current["reply_reference"] = reply_reference
                    return current

                decision = await self.master_router.route(
                    routing_text,
                    snapshot,
                    input_id=input_id,
                    input_source=source.value,
                    refresh_snapshot=refresh_snapshot,
                )
                if input_id is not None:
                    receipt = decision.to_dict()
                    self.state.routing_receipts[input_id] = receipt
                    assert record is not None
                    record.decision_receipt = receipt
                    if decision.answer and record.answer_notification_id is None:
                        record.answer_notification_id = uuid4().hex
                    record.route_effects = tuple(
                        {
                            "id": f"{input_id}:route:{index}",
                            "route_index": index,
                            "kind": route.kind.value,
                            "status": "pending",
                            "result_reference": None,
                        }
                        for index, route in enumerate(decision.routes)
                    )
                    self.save_state()
        except RoutingError as exc:
            if record is not None:
                self._record_routing_failure(
                    record,
                    exc,
                    transient=exc.kind is RoutingErrorKind.ROUTER_UNAVAILABLE,
                )
            self.save_state()
            if source is InputSource.VOICE and exc.confidence is not None and exc.confidence < 0.2:
                return
            await self.notifications.publish(
                Notification(
                    "master",
                    exc.user_message
                    or (
                        "Master could not produce a valid decision after retrying. "
                        "No action was taken."
                    ),
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            await self._publish_routing_diagnostic(input_id, exc)
            return
        except (TimeoutError, OpenCodeError, RuntimeError) as exc:
            permanent_contract_error = isinstance(
                exc, (OpenCodeCapabilityError, OpenCodeStructuredOutputError)
            )
            kind = (
                RoutingErrorKind.INVALID_OUTPUT
                if permanent_contract_error
                else RoutingErrorKind.ROUTER_UNAVAILABLE
            )
            diagnostic = (
                str(exc)
                if permanent_contract_error
                else f"{type(exc).__name__}: {exc}"
            )
            routing_error = RoutingError(
                diagnostic,
                kind=kind,
                repairable=False,
            )
            if record is not None:
                self._record_routing_failure(
                    record, routing_error, transient=not permanent_contract_error
                )
            self.save_state()
            retrying = record is not None and record.status is InputStatus.WAITING_RETRY
            await self.notifications.publish(
                Notification(
                    "master",
                    (
                        "Master routing contract is unavailable. No action was taken."
                        if permanent_contract_error
                        else "Master routing is temporarily unavailable; retrying."
                        if retrying
                        else "Master routing failed. No action was taken."
                    ),
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            await self._publish_routing_diagnostic(input_id, routing_error)
            return
        dispatch_text = routing_text if pending_route is not None else text
        await self._dispatch_master_decision(dispatch_text, decision, input_id, source)

    def _recent_stream_lines(self) -> list[str]:
        lines = []
        for notification in self.notifications.history[-20:]:
            if notification.category in {
                NotificationCategory.INTERNAL_DIAGNOSTIC,
                NotificationCategory.FAILURE,
            }:
                continue
            lines.append(f"[{notification.project}] {notification.message}")
        return lines

    def register_master_context(self, provider: Callable[[], dict[str, object]]) -> None:
        self._master_context_hooks.append(provider)

    def _routing_snapshot(self) -> dict[str, object]:
        extensions: dict[str, object] = {}
        for provider in self._master_context_hooks:
            extensions.update(provider())
        snapshot = self.status.snapshot(include_sensitive=True)
        snapshot["voice"]["enabled"] = self.voice_enabled
        snapshot["extensions"] = extensions
        return snapshot

    async def _handle_status_command(self, text: str) -> None:
        parts = text.split()
        try:
            if len(parts) == 1:
                result = self.status.select()
            elif len(parts) == 2:
                result = self.status.select("project", parts[1])
            elif len(parts) == 3 and parts[1].casefold() in {"task", "manager", "worker"}:
                result = self.status.select(parts[1].casefold(), parts[2])
            else:
                raise StatusError(
                    "usage: /status [project|task <id>|manager <project>|worker <id>]"
                )
            message = format_status(result)
            level = NotificationLevel.INFO
        except StatusError as exc:
            message = str(exc)
            level = NotificationLevel.WARNING
        await self.notifications.publish(
            Notification(
                "master",
                message,
                level,
                category=NotificationCategory.MASTER_ANSWER,
                use_theme_foreground=True,
            )
        )

    async def _publish_routing_diagnostic(
        self, input_id: str | None, error: RoutingError
    ) -> None:
        await self.notifications.publish(
            Notification(
                "master",
                error.diagnostic,
                NotificationLevel.ERROR,
                category=NotificationCategory.INTERNAL_DIAGNOSTIC,
                data={
                    "input_id": input_id or "interactive",
                    "error_kind": error.kind.value,
                    "repair_attempt": str(error.repair_attempt),
                },
            )
        )

    def _input_retry_due(self, record: InputRecord) -> bool:
        if record.retry_at is None:
            return True
        try:
            retry_at = datetime.fromisoformat(record.retry_at)
        except ValueError:
            return True
        return self._clock() >= retry_at

    def _record_routing_failure(
        self, record: InputRecord, error: RoutingError, *, transient: bool
    ) -> None:
        now = self._clock()
        record.error_kind = error.kind.value
        record.error = error.diagnostic
        if transient and record.attempts < INPUT_ROUTING_MAX_ATTEMPTS:
            delay = min(INPUT_RETRY_MAX_SECONDS, 2 ** max(0, record.attempts - 1))
            record.status = InputStatus.WAITING_RETRY
            record.retry_at = (now + timedelta(seconds=delay)).isoformat()
        else:
            record.status = InputStatus.FAILED
            record.retry_at = None
        record.updated_at = now.isoformat()
        if record.status is InputStatus.FAILED:
            self._prune_terminal_input_records()

    def _prune_terminal_input_records(self) -> None:
        terminal = sorted(
            (
                record
                for record in self.state.input_records.values()
                if record.status in {InputStatus.ROUTED, InputStatus.FAILED}
            ),
            key=lambda record: (record.updated_at, record.id),
            reverse=True,
        )
        retained_terminal = {record.id for record in terminal[:JOURNAL_RETENTION]}
        retained = {
            record.id
            for record in self.state.input_records.values()
            if record.status not in {InputStatus.ROUTED, InputStatus.FAILED}
            or record.id in retained_terminal
        }
        self.state.input_records = {
            key: record for key, record in self.state.input_records.items() if key in retained
        }
        self.state.processed_inputs = [
            key
            for key in self.state.processed_inputs
            if key in retained and self.state.input_records[key].status is InputStatus.ROUTED
        ][-JOURNAL_RETENTION:]
        self.state.routing_receipts = {
            key: value for key, value in self.state.routing_receipts.items() if key in retained
        }
        self.state.completed_route_actions = {
            key: value
            for key, value in self.state.completed_route_actions.items()
            if key in retained
        }

    async def _dispatch_master_decision(
        self,
        text: str,
        decision: MasterDecision,
        input_id: str | None,
        source: InputSource,
    ) -> None:
        if decision.clarification:
            question = decision.clarification.question
            self._set_pending_route(text, question, source)
            notification = Notification(
                "master",
                question,
                NotificationLevel.INPUT,
                needs_input=True,
                context_id="master-route",
                category=NotificationCategory.REQUIRED_INPUT,
            )
            await self.notifications.publish_or_replace_pending(notification)
            record = self.state.input_records.get(input_id or "")
            if record is not None:
                record.pending_input_id = notification.pending_id
                record.status = InputStatus.ROUTED
                record.retry_at = None
                record.updated_at = now_iso()
                self._prune_terminal_input_records()
            self.save_state()
            return

        record = self.state.input_records.get(input_id or "")
        if record is not None:
            await self._reconcile_record_effects(record, decision)
        completed = {
            int(effect["route_index"])
            for effect in (record.route_effects if record is not None else ())
            if effect.get("status") in {"applied", "uncertain"}
        }
        completed.update(self.state.completed_route_actions.get(input_id or "", []))
        try:
            for index, route in enumerate(decision.routes):
                if index not in completed:
                    self._validate_master_route_live(route)
        except (KeyError, RuntimeError) as exc:
            error = RoutingError(
                str(exc),
                kind=RoutingErrorKind.STALE_TARGET,
                user_message="Master state changed before dispatch. No action was taken.",
                repairable=False,
            )
            await self.notifications.publish(
                Notification(
                    "master",
                    error.user_message,
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            await self._publish_routing_diagnostic(input_id, error)
            if record is not None:
                record.status = InputStatus.FAILED
                record.error_kind = error.kind.value
                record.error = error.diagnostic
                record.retry_at = None
                record.updated_at = now_iso()
                self._prune_terminal_input_records()
                self.save_state()
            return

        self._clear_pending_route()
        if decision.answer:
            if record is not None and record.answer_notification_id is None:
                record.answer_notification_id = uuid4().hex
                record.updated_at = now_iso()
                self.save_state()
            notification = Notification(
                "master",
                decision.answer,
                NotificationLevel.INFO,
                category=NotificationCategory.MASTER_ANSWER,
                id=(record.answer_notification_id if record is not None else uuid4().hex),
            )
            await self.notifications.publish(notification)
        failures: list[str] = []
        for index, route in enumerate(decision.routes):
            if index in completed:
                continue
            try:
                self._validate_master_route_live(route)
                effect_id = f"{input_id}:route:{index}"
                if record is not None:
                    effect = self._route_effect(record, index)
                    effect_id = str(effect["id"])
                    self._update_route_effect(record, index, status="applying")
                    self.save_state()
                result = await self._dispatch_master_route(
                    text, route, input_id, index, source, effect_id
                )
            except Exception as exc:
                failures.append(f"route {index + 1}: {exc}")
                await self.notifications.publish(
                    Notification(
                        route.project or "master",
                        f"Master route {index + 1} failed: {exc}",
                        NotificationLevel.ERROR,
                        category=NotificationCategory.FAILURE,
                    )
                )
                continue
            if input_id is not None:
                completed.add(index)
                self.state.completed_route_actions[input_id] = sorted(completed)
                if record is not None:
                    self._update_route_effect(
                        record,
                        index,
                        status="applied",
                        result_reference=result,
                    )
                self.save_state()
        self.save_state()
        if failures:
            if record is not None:
                record.status = InputStatus.FAILED
                record.error_kind = "route_effect_failed"
                record.error = "; ".join(failures)
                record.retry_at = None
                record.updated_at = now_iso()
                self._prune_terminal_input_records()
                self.save_state()
            return
        uncertain = [
            effect
            for effect in (record.route_effects if record is not None else ())
            if effect.get("status") == "uncertain"
        ]
        if record is not None and uncertain:
            record.status = InputStatus.FAILED
            record.error_kind = "uncertain_route_effect"
            record.error = "delivery could not be proven for: " + ", ".join(
                str(effect.get("id", "unknown")) for effect in uncertain
            )
            record.retry_at = None
            record.updated_at = now_iso()
            self._prune_terminal_input_records()
            self.save_state()
            return
        if record is not None:
            record.status = InputStatus.ROUTED
            record.error_kind = None
            record.error = None
            record.retry_at = None
            record.updated_at = now_iso()
            self._prune_terminal_input_records()
            self.save_state()

    @staticmethod
    def _route_effect(record: InputRecord, route_index: int) -> dict[str, object]:
        return next(
            effect
            for effect in record.route_effects
            if int(effect.get("route_index", -1)) == route_index
        )

    def _update_route_effect(
        self,
        record: InputRecord,
        route_index: int,
        *,
        status: str,
        result_reference: object | None = None,
    ) -> None:
        effects = [dict(effect) for effect in record.route_effects]
        effect = next(
            item for item in effects if int(item.get("route_index", -1)) == route_index
        )
        effect["status"] = status
        if result_reference is not None:
            effect["result_reference"] = result_reference
        record.route_effects = tuple(effects)
        record.updated_at = now_iso()

    async def _reconcile_route_effects(self) -> None:
        for record in self.state.input_records.values():
            if not any(effect.get("status") == "applying" for effect in record.route_effects):
                continue
            if record.decision_receipt is None:
                for effect in record.route_effects:
                    if effect.get("status") == "applying":
                        self._update_route_effect(
                            record,
                            int(effect.get("route_index", -1)),
                            status="uncertain",
                        )
                continue
            try:
                decision = self.master_router.from_dict(
                    record.decision_receipt,
                    self._routing_snapshot(),
                    validate_live_targets=False,
                )
            except (KeyError, TypeError, ValueError, RoutingError):
                for effect in record.route_effects:
                    if effect.get("status") == "applying":
                        self._update_route_effect(
                            record,
                            int(effect.get("route_index", -1)),
                            status="uncertain",
                        )
                continue
            await self._reconcile_record_effects(record, decision)
        self.save_state()

    async def _reconcile_record_effects(
        self, record: InputRecord, decision: MasterDecision
    ) -> None:
        changed = False
        for effect in record.route_effects:
            if effect.get("status") != "applying":
                continue
            index = int(effect.get("route_index", -1))
            if index < 0 or index >= len(decision.routes):
                self._update_route_effect(record, index, status="uncertain")
                changed = True
                continue
            route = decision.routes[index]
            effect_id = str(effect.get("id", f"{record.id}:route:{index}"))
            status, result = await self._route_effect_evidence(
                record, route, index, effect_id
            )
            self._update_route_effect(
                record,
                index,
                status=status,
                result_reference=result,
            )
            if status == "applied":
                completed = set(self.state.completed_route_actions.get(record.id, []))
                completed.add(index)
                self.state.completed_route_actions[record.id] = sorted(completed)
            changed = True
        if changed:
            self.save_state()

    async def _route_effect_evidence(
        self,
        record: InputRecord,
        route: MasterRoute,
        index: int,
        effect_id: str,
    ) -> tuple[str, object | None]:
        if route.kind is MasterIntent.PROJECT_MESSAGE:
            if route.project is None:
                return "uncertain", None
            evidence = await self.managers.get(route.project).route_effect_evidence(effect_id)
            return ("applied", evidence) if evidence is not None else ("uncertain", None)

        if route.kind is MasterIntent.TASK:
            if route.project is None:
                return "uncertain", None
            task_id = self._route_task_id(record.id, index, effect_id)
            try:
                self.backlogs.for_project(route.project).get(task_id)
            except KeyError:
                return "pending", None
            return "applied", task_id

        if route.kind is MasterIntent.FEEDBACK:
            if route.project is None or route.task_id is None:
                return "uncertain", None
            feedback_id = f"route-{record.id}-{index}"
            try:
                task = self.backlogs.for_project(route.project).get(route.task_id)
            except KeyError:
                return "uncertain", None
            if any(item.id == feedback_id for item in task.feedback):
                return "applied", feedback_id
            return "pending", None

        if route.kind is MasterIntent.PENDING_INPUT_ANSWER:
            pending = self.state.pending_inputs.get(route.pending_id or "")
            if pending is None:
                return "uncertain", None
            if pending.resolution_effect_id != effect_id:
                return ("pending", None) if pending.status is PendingInputStatus.OPEN else (
                    "uncertain",
                    None,
                )
            action = self.state.repository_actions.get(effect_id)
            if action is not None and action.status in {
                RepositoryActionStatus.QUEUED,
                RepositoryActionStatus.RUNNING,
                RepositoryActionStatus.WAITING_MANAGER,
                RepositoryActionStatus.INTERRUPTED,
            }:
                if action.kind is RepositoryActionKind.RESTORE_STASH:
                    await self._reconcile_stash_sets()
                else:
                    await self._reconcile_repository_actions()
            if action is not None and action.status is RepositoryActionStatus.FAILED:
                return "uncertain", action.id
            if action is not None and action.status is RepositoryActionStatus.SUCCEEDED:
                if action.kind is RepositoryActionKind.RESTORE_STASH:
                    stash_set = self.state.stash_sets.get(
                        str(action.payload.get("stash_set_id", ""))
                    )
                    if stash_set is not None and stash_set.status is StashSetStatus.RESTORED:
                        pending.status = PendingInputStatus.RESOLVED
                        pending.updated_at = now_iso()
                        self.store.save(self.state)
                else:
                    gate = next(
                        (
                            item
                            for item in self.state.repository_gates.values()
                            if item.id == action.gate_id
                        ),
                        None,
                    )
                    if gate is not None:
                        await self._release_repository_gate(
                            gate, "interrupted action verified complete"
                        )
            if pending.status is PendingInputStatus.RESOLVED:
                return "applied", pending.id
            if pending.status is PendingInputStatus.OPEN and action is None:
                return "pending", None
            return "uncertain", None

        if route.kind is MasterIntent.META:
            if self.meta_learning.has_effect(effect_id):
                return "applied", effect_id
            return "pending", None

        if route.kind is MasterIntent.CONTROL:
            pending_id = f"control-{effect_id}"
            if pending_id in self.state.pending_inputs:
                return "applied", pending_id
            return "pending", None

        if route.kind is MasterIntent.NO_ACTION:
            return "applied", effect_id
        return "uncertain", None

    def _validate_master_route_live(self, route: MasterRoute) -> None:
        if route.project is not None:
            self.config.project(route.project)
        if route.kind is MasterIntent.FEEDBACK:
            assert route.project is not None and route.task_id is not None
            task = self.backlogs.for_project(route.project).get(route.task_id)
            if task.state not in {TaskState.QUEUED, TaskState.STARTED}:
                raise RuntimeError(f"task {route.task_id} is no longer active")
        if route.kind is MasterIntent.PENDING_INPUT_ANSWER:
            pending = self.state.pending_inputs.get(route.pending_id or "")
            if pending is None or pending.status is not PendingInputStatus.OPEN:
                raise RuntimeError(f"pending input {route.pending_id} is no longer open")

    async def _dispatch_master_route(
        self,
        text: str,
        route: MasterRoute,
        input_id: str | None,
        index: int,
        source: InputSource,
        effect_id: str,
    ) -> object:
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
            task = replace(task, id=self._route_task_id(input_id, index, effect_id))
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
                    category=NotificationCategory.TASK_LIFECYCLE,
                    task_id=task.id,
                    id=f"{effect_id}:queued",
                )
            )
            self.state.last_project = route.project
            self.save_state()
            if await self._admit_repository_task(route.project, task):
                self._start_background_schedule(route.project, task)
            return task.id

        if route.kind is MasterIntent.FEEDBACK:
            assert route.project is not None and route.task_id is not None
            feedback_text = route.message
            if source is InputSource.VOICE:
                await self._queue_voice_feedback(route.project, route.task_id, feedback_text)
                return effect_id
            backlog = self.backlogs.for_project(route.project)
            feedback_id = f"route-{input_id}-{index}" if input_id is not None else None
            feedback = backlog.add_feedback(
                route.task_id,
                feedback_text,
                FeedbackStatus.MANAGER,
                feedback_id,
            )
            if route.task_id in self.state.active_tasks.get(route.project, []):
                await self._preempt_task(route.project, route.task_id)
            task_title = backlog.get(route.task_id).title
            await self.notifications.publish(
                Notification(
                    route.project,
                    f"Feedback accepted: {task_title}",
                    NotificationLevel.DECISION,
                    category=NotificationCategory.DECISION,
                    task_id=route.task_id,
                    id=f"{effect_id}:feedback",
                )
            )
            return feedback.id

        if route.kind is MasterIntent.PENDING_INPUT_ANSWER:
            assert route.pending_id is not None
            await self._answer_pending_input(route.pending_id, route.message, effect_id)
            return route.pending_id

        if route.kind is MasterIntent.PROJECT_MESSAGE:
            assert route.project is not None
            backlog = self.backlogs.for_project(route.project)
            candidates = [
                task
                for task in backlog.load()
                if task.state in {TaskState.QUEUED, TaskState.STARTED}
            ]
            manager = self.managers.get(route.project)
            await manager.forward(route.message, backlog, candidates, effect_id=effect_id)
            session = manager.manager.record if manager.manager is not None else None
            return {
                "session_record_id": session.id if session is not None else "",
                "session_id": session.session_id if session is not None else "",
            }

        if route.kind is MasterIntent.META:
            self.meta_learning.record(route.message, "nudge", effect_id=effect_id)
            await self.notifications.publish(
                Notification("master", "updated meta preferences", NotificationLevel.DECISION)
            )
            return effect_id

        if route.kind is MasterIntent.CONTROL:
            commands = {
                "quit": "/quit",
                "clear_tasks": "/clear-tasks",
                "voice_on": "/voice on",
                "voice_off": "/voice off",
                "voice_toggle": "/voice toggle",
            }
            command = commands[route.control or ""]
            pending = PendingInput(
                id=f"control-{effect_id}",
                kind=PendingInputKind.CONTROL_CONFIRMATION,
                status=PendingInputStatus.OPEN,
                prompt=f"Confirm {command}? Confirm or cancel.",
                options=(
                    {"key": "confirm", "label": "Confirm"},
                    {"key": "cancel", "label": "Cancel"},
                ),
                allows_free_text=False,
                context_id=command,
            )
            self.state.pending_inputs[pending.id] = pending
            await self.notifications.publish(pending.to_notification())
            self.save_state()
            return pending.id
        if route.kind is MasterIntent.NO_ACTION:
            return effect_id
        raise RuntimeError(f"unsupported Master route: {route.kind}")

    def _direct_choice_pending(self, response: str) -> PendingInput | None:
        choices = [
            pending
            for pending in self.state.pending_inputs.values()
            if pending.status is PendingInputStatus.OPEN and pending.options
        ]
        if len(choices) != 1:
            return None
        normalized = " ".join(response.casefold().split())
        aliases = {
            alias.strip().casefold()
            for option in choices[0].options
            for alias in (option.get("key", ""), *option.get("aliases", "").split(","))
            if alias.strip()
        }
        return choices[0] if normalized in aliases else None

    async def _dispatch_direct_pending_answer(
        self,
        input_id: str,
        source: InputSource,
        text: str,
        pending_id: str,
        response: str,
    ) -> None:
        decision = MasterDecision(
            routes=(
                MasterRoute(
                    MasterIntent.PENDING_INPUT_ANSWER,
                    pending_id=pending_id,
                    message=response,
                ),
            )
        )
        record = self.state.input_records.get(input_id)
        if record is None:
            record = InputRecord(input_id, source.value, text, InputStatus.ROUTING, attempts=1)
            record.decision_receipt = decision.to_dict()
            record.route_effects = (
                {
                    "id": f"{input_id}:route:0",
                    "route_index": 0,
                    "kind": MasterIntent.PENDING_INPUT_ANSWER.value,
                    "status": "pending",
                    "result_reference": None,
                },
            )
            self.state.input_records[input_id] = record
            self.state.routing_receipts[input_id] = record.decision_receipt
            self.save_state()
        await self._dispatch_master_decision(text, decision, input_id, source)

    @staticmethod
    def _route_task_id(input_id: str | None, index: int, effect_id: str) -> str:
        if input_id is not None and not input_id.startswith("interactive-"):
            suffix = f"-{index}" if index else ""
            return f"inbox-{input_id}{suffix}"
        stable_effect = re.sub(r"[^a-zA-Z0-9_-]+", "-", effect_id).strip("-")
        return f"task-{stable_effect}"

    async def _answer_pending_input(
        self, pending_id: str, response: str, effect_id: str | None = None
    ) -> None:
        pending = self.state.pending_inputs.get(pending_id)
        if (
            pending is not None
            and effect_id is not None
            and pending.resolution_effect_id == effect_id
            and pending.status is PendingInputStatus.RESOLVED
        ):
            return
        if pending is None or pending.status is not PendingInputStatus.OPEN:
            await self.notifications.publish(
                Notification(
                    "master",
                    f"Pending input {pending_id} is not open.",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            return
        if pending.kind is PendingInputKind.RESTART:
            await self._answer_restart(pending, response, effect_id)
            return
        if pending.kind is PendingInputKind.STASH_RESTORE:
            await self._answer_stash_restore(pending, response, effect_id)
            return
        if pending.kind is PendingInputKind.CONTROL_CONFIRMATION:
            choice = " ".join(response.casefold().split())
            if choice not in {"confirm", "cancel"}:
                await self.notifications.publish(
                    Notification(
                        "master",
                        f"Choose confirm or cancel for {pending_id}.",
                        NotificationLevel.INPUT,
                        category=NotificationCategory.REQUIRED_INPUT,
                    )
                )
                return
            pending.status = PendingInputStatus.RESOLVED
            pending.claimed_response = choice
            pending.resolution_effect_id = effect_id
            pending.updated_at = now_iso()
            self.notifications.resolve(pending.id)
            self.save_state()
            if choice == "confirm" and pending.context_id:
                await self.handle_input(pending.context_id)
            return
        if pending.kind is PendingInputKind.TASK_QUESTION:
            task_ref = pending.current_task_ref or (
                pending.task_refs[0] if len(pending.task_refs) == 1 else None
            )
            if (
                task_ref is None
                or task_ref.task_id not in self.state.waiting_tasks.get(task_ref.project, [])
            ):
                await self.notifications.publish(
                    Notification(
                        pending.project or "master",
                        "That task is no longer waiting for an answer.",
                        NotificationLevel.ERROR,
                        category=NotificationCategory.FAILURE,
                    )
                )
                return
            backlog = self.backlogs.for_project(task_ref.project)
            pending.status = PendingInputStatus.RESOLVING
            pending.claimed_response = response
            pending.resolution_effect_id = effect_id
            pending.updated_at = now_iso()
            self.save_state()
            try:
                await self.managers.get(task_ref.project).resume_waiting(
                    response, backlog.get(task_ref.task_id), backlog
                )
            except Exception as exc:
                pending.status = PendingInputStatus.OPEN
                pending.claimed_response = None
                pending.last_error = str(exc)
                pending.updated_at = now_iso()
                self.save_state()
                raise
            pending.status = PendingInputStatus.RESOLVED
            pending.updated_at = now_iso()
            self.notifications.resolve(pending.id)
            self.save_state()
            return
        if pending.kind is not PendingInputKind.REPOSITORY_GATE:
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    f"Pending input {pending_id} does not accept a deterministic choice.",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            return
        normalized = " ".join(response.casefold().split())
        action, _, target = normalized.partition(" ")
        if action not in {"commit", "stash", "hold", "cancel"}:
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    f"Choose commit, stash, hold, or cancel for {pending_id}.",
                    NotificationLevel.INPUT,
                    category=NotificationCategory.REQUIRED_INPUT,
                )
            )
            return
        gate = self.state.repository_gates.get(pending.checkout_id or "")
        if (
            gate is None
            or gate.pending_input_id != pending.id
            or gate.status
            not in {RepositoryGateStatus.AWAITING_DECISION, RepositoryGateStatus.BLOCKED}
        ):
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    "The repository gate changed; no action was taken.",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            return
        if action == "cancel":
            await self._cancel_gated_task(gate, target or None, effect_id)
        elif action == "hold":
            await self._hold_repository_gate(gate, pending, effect_id)
        else:
            await self._run_repository_gate_action(gate, pending, action, effect_id)

    async def _admit_repository_task(self, project: str, task: Task) -> bool:
        try:
            current = self.backlogs.for_project(project).get(task.id)
        except KeyError:
            return False
        if current.state is not TaskState.QUEUED:
            return False
        inspection = await self.repositories.inspect(self.config.project(project).path)
        existing = self.state.repository_gates.get(inspection.identity.checkout_id)
        unresolved = existing is not None and existing.status is not RepositoryGateStatus.RELEASED
        if not inspection.dirty:
            return not unresolved or await self._release_repository_gate(
                existing, "repository is clean"
            )

        task_ref = TaskRef(project, task.id)
        timestamp = now_iso()
        changed = False
        if unresolved:
            gate = existing
            assert gate is not None
            if task_ref not in gate.task_refs:
                gate.task_refs = (*gate.task_refs, task_ref)
                changed = True
            gate.dirty_fingerprint = inspection.dirty_fingerprint
            gate.updated_at = timestamp
        else:
            pending_id = f"repository-{uuid4().hex}"
            gate = RepositoryGate(
                id=f"gate-{uuid4().hex}",
                checkout_id=inspection.identity.checkout_id,
                lock_id=inspection.identity.lock_id,
                root_path=str(inspection.identity.root_path),
                dirty_fingerprint=inspection.dirty_fingerprint,
                status=RepositoryGateStatus.AWAITING_DECISION,
                task_refs=(task_ref,),
                current_task_ref=task_ref,
                pending_input_id=pending_id,
                action_id=None,
                last_error=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            self.state.repository_gates[gate.checkout_id] = gate
            changed = True
        self.store.save(self.state)
        await self.managers.get(project).cancel_planning(task.id)
        promptable = gate.status in {
            RepositoryGateStatus.AWAITING_DECISION,
            RepositoryGateStatus.BLOCKED,
        }
        if promptable and (changed or gate.pending_input_id not in self.state.pending_inputs):
            await self._publish_repository_gate_prompt(gate)
        return False

    def _repository_gate_prompt(self, gate: RepositoryGate) -> str:
        task_names = []
        for ref in gate.task_refs:
            try:
                title = self.backlogs.for_project(ref.project).get(ref.task_id).title
            except (KeyError, ValueError):
                title = ref.task_id
            task_names.append(title)
        held = ", ".join(task_names) if task_names else "queued tasks"
        error = f" Last action failed: {gate.last_error}" if gate.last_error else ""
        return (
            f"Uncommitted changes in {gate.root_path}; holding: {held}. "
            "Commit, stash, hold, or cancel."
            f"{error}"
        )

    async def _publish_repository_gate_prompt(self, gate: RepositoryGate) -> None:
        if gate.pending_input_id is None:
            gate.pending_input_id = f"repository-{uuid4().hex}"
        pending = self.state.pending_inputs.get(gate.pending_input_id)
        timestamp = now_iso()
        previous_notification = pending.notification_id if pending else None
        revision = pending.revision + 1 if pending else 1
        notification_id = uuid4().hex
        project = gate.current_task_ref.project
        if pending is None:
            pending = PendingInput(
                id=gate.pending_input_id,
                kind=PendingInputKind.REPOSITORY_GATE,
                status=PendingInputStatus.OPEN,
                prompt=self._repository_gate_prompt(gate),
                options=(
                    {"key": "commit", "label": "Commit changes", "aliases": "commit"},
                    {"key": "stash", "label": "Stash changes", "aliases": "stash"},
                    {"key": "hold", "label": "Hold task", "aliases": "hold"},
                    {"key": "cancel", "label": "Cancel task", "aliases": "cancel"},
                ),
                allows_free_text=False,
                project=project,
                task_refs=gate.task_refs,
                checkout_id=gate.checkout_id,
                context_id=gate.id,
                current_task_ref=gate.current_task_ref,
                notification_id=notification_id,
                revision=revision,
                created_at=timestamp,
                updated_at=timestamp,
            )
            self.state.pending_inputs[pending.id] = pending
        else:
            pending.status = PendingInputStatus.OPEN
            pending.prompt = self._repository_gate_prompt(gate)
            pending.project = project
            pending.task_refs = gate.task_refs
            pending.current_task_ref = gate.current_task_ref
            pending.notification_id = notification_id
            pending.revision = revision
            pending.claimed_response = None
            pending.last_error = gate.last_error
            pending.updated_at = timestamp
        gate.updated_at = timestamp
        self.store.save(self.state)
        await self.notifications.publish(
            Notification(
                project,
                pending.prompt,
                NotificationLevel.INPUT,
                needs_input=True,
                context_id=gate.id,
                id=notification_id,
                category=NotificationCategory.REQUIRED_INPUT,
                task_id=gate.current_task_ref.task_id,
                pending_id=pending.id,
                pending_revision=revision,
                supersedes_notification_id=previous_notification,
                data={"checkout_id": gate.checkout_id, "gate_id": gate.id},
            )
        )

    async def _claim_pending(
        self, pending: PendingInput, response: str, effect_id: str | None = None
    ) -> None:
        pending.status = PendingInputStatus.RESOLVING
        pending.claimed_response = response
        pending.resolution_effect_id = effect_id
        pending.last_error = None
        pending.updated_at = now_iso()
        self.store.save(self.state)

    async def _hold_repository_gate(
        self,
        gate: RepositoryGate,
        pending: PendingInput,
        effect_id: str | None = None,
    ) -> None:
        await self._claim_pending(pending, "hold", effect_id)
        timestamp = now_iso()
        gate.status = RepositoryGateStatus.HELD
        gate.updated_at = timestamp
        pending.status = PendingInputStatus.RESOLVED
        pending.updated_at = timestamp
        self.store.save(self.state)
        self.notifications.resolve(pending.id)
        await self.notifications.publish(
            Notification(
                pending.project or "master",
                f"Holding {len(gate.task_refs)} task(s) until {gate.root_path} is clean.",
                NotificationLevel.DECISION,
                category=NotificationCategory.DECISION,
                pending_id=pending.id,
            )
        )

    async def _cancel_gated_task(
        self,
        gate: RepositoryGate,
        task_id: str | None,
        effect_id: str | None = None,
    ) -> None:
        pending = self.state.pending_inputs.get(gate.pending_input_id or "")
        if pending is None:
            return
        target = (
            next((ref for ref in gate.task_refs if ref.task_id == task_id), None)
            if task_id
            else gate.current_task_ref
        )
        if target is None:
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    f"Task {task_id} is not attached to this repository gate.",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            return
        await self._claim_pending(pending, f"cancel {target.task_id}", effect_id)
        backlog = self.backlogs.for_project(target.project)
        task = backlog.get(target.task_id)
        if task.state is not TaskState.QUEUED:
            pending.status = PendingInputStatus.OPEN
            pending.last_error = "task is no longer queued"
            pending.updated_at = now_iso()
            self.store.save(self.state)
            return
        await self.managers.get(target.project).cancel_planning(target.task_id)
        backlog.transition(target.task_id, TaskState.CANCELLED)
        await self._remove_cancelled_task_runtime(target)
        remaining = tuple(ref for ref in gate.task_refs if ref != target)
        gate.task_refs = remaining
        gate.updated_at = now_iso()
        if remaining:
            gate.current_task_ref = remaining[0]
            gate.status = RepositoryGateStatus.AWAITING_DECISION
            gate.last_error = None
            pending.status = PendingInputStatus.OPEN
            pending.claimed_response = None
            pending.updated_at = gate.updated_at
            self.store.save(self.state)
            await self._publish_repository_gate_prompt(gate)
        else:
            gate.status = RepositoryGateStatus.RELEASED
            pending.status = PendingInputStatus.RESOLVED
            pending.updated_at = gate.updated_at
            self.store.save(self.state)
            self.notifications.resolve(pending.id)
        await self.notifications.publish(
            Notification(
                target.project,
                f"Cancelled {target.task_id} before planning or dispatch.",
                NotificationLevel.DECISION,
                category=NotificationCategory.DECISION,
                task_id=target.task_id,
                pending_id=pending.id,
            )
        )

    async def _remove_cancelled_task_runtime(self, task_ref: TaskRef) -> None:
        project, task_id = task_ref.project, task_ref.task_id
        self.state.remove_planning_record(project, task_id)
        self.state.remove_pending_schedule(project, task_id)
        self.state.remove_parallel_task(project, task_id)
        self.state.remove_active_task(project, task_id)
        self.state.remove_waiting_task(project, task_id)
        self._recover_tasks.discard((project, task_id))
        self._voice_feedback_buffers.pop((project, task_id), None)
        feedback = self._pending_feedback.get(project)
        if feedback is not None and task_id in feedback[1]:
            remaining = tuple(candidate for candidate in feedback[1] if candidate != task_id)
            if remaining:
                self._pending_feedback[project] = (feedback[0], remaining)
            else:
                self._pending_feedback.pop(project, None)
        key = ("schedule", project, task_id)
        background = self._background_tasks.get(key)
        if background is not None and not background.done():
            background.cancel()
            await asyncio.gather(background, return_exceptions=True)
        self._schedule_attempts.pop(key, None)
        self._schedule_retry_at.pop(key, None)

    async def _run_repository_gate_action(
        self,
        gate: RepositoryGate,
        pending: PendingInput,
        choice: str,
        effect_id: str | None = None,
    ) -> None:
        kind = (
            RepositoryActionKind.COMMIT_DIRTY
            if choice == "commit"
            else RepositoryActionKind.STASH
        )
        action_id = effect_id or f"action-{uuid4().hex}"
        existing_action = self.state.repository_actions.get(action_id)
        if existing_action is not None:
            if existing_action.kind is not kind or existing_action.gate_id != gate.id:
                raise RuntimeError(f"repository action identity collision: {action_id}")
            if existing_action.status in {
                RepositoryActionStatus.QUEUED,
                RepositoryActionStatus.RUNNING,
                RepositoryActionStatus.WAITING_MANAGER,
                RepositoryActionStatus.INTERRUPTED,
            }:
                await self._reconcile_repository_actions()
            if existing_action.status is RepositoryActionStatus.SUCCEEDED:
                await self._release_repository_gate(gate, f"{choice} completed")
                return
            raise RuntimeError(
                f"repository action {action_id} was already recorded as "
                f"{existing_action.status.value}"
            )
        inspection = await self.repositories.inspect(Path(gate.root_path))
        if not inspection.dirty:
            await self._release_repository_gate(gate, "repository was cleaned externally")
            return
        if inspection.dirty_fingerprint != gate.dirty_fingerprint:
            gate.dirty_fingerprint = inspection.dirty_fingerprint
            gate.last_error = "repository changes changed after the prompt; review and answer again"
            gate.status = RepositoryGateStatus.BLOCKED
            await self._publish_repository_gate_prompt(gate)
            return
        if inspection.unregistered_nested:
            gate.last_error = "unregistered nested repositories: " + ", ".join(
                inspection.unregistered_nested
            )
            gate.status = RepositoryGateStatus.BLOCKED
            await self._publish_repository_gate_prompt(gate)
            return

        timestamp = now_iso()
        action = RepositoryAction(
            id=action_id,
            kind=kind,
            status=RepositoryActionStatus.QUEUED,
            checkout_id=gate.checkout_id,
            participant_lock_ids=inspection.participant_lock_ids,
            owner_session_record_id=None,
            gate_id=gate.id,
            task_refs=gate.task_refs,
            payload={
                "fingerprint": inspection.dirty_fingerprint,
                "inventory": inspection.inventory(),
            },
            result={},
            error=None,
            created_at=timestamp,
            updated_at=timestamp,
        )
        self.state.repository_actions[action.id] = action
        gate.status = RepositoryGateStatus.ACTION_RUNNING
        gate.action_id = action.id
        gate.updated_at = timestamp
        await self._claim_pending(pending, choice, effect_id)
        stash_set: StashSet | None = None
        if kind is RepositoryActionKind.STASH:
            stash_set = self._coalesce_stash_sets(gate.id, gate.checkout_id)
            if stash_set is None:
                stash_set = StashSet(
                    id=f"stash-{uuid4().hex}",
                    gate_id=gate.id,
                    checkout_id=gate.checkout_id,
                    task_refs=gate.task_refs,
                    status=StashSetStatus.STASHING,
                    entries=(),
                    pending_input_id=None,
                    created_at=timestamp,
                    updated_at=timestamp,
                )
                self.state.stash_sets[stash_set.id] = stash_set
            else:
                stash_set.task_refs = tuple(
                    dict.fromkeys((*stash_set.task_refs, *gate.task_refs))
                )
                stash_set.status = StashSetStatus.STASHING
                stash_set.updated_at = timestamp
            action.payload["stash_set_id"] = stash_set.id
        self.store.save(self.state)

        try:
            async with self.repositories.lease(action.participant_lock_ids):
                current = await self.repositories.inspect(Path(gate.root_path))
                if current.dirty_fingerprint != action.payload["fingerprint"]:
                    raise RuntimeError("repository changed before the approved action started")
                action.status = RepositoryActionStatus.RUNNING
                action.updated_at = now_iso()
                self.store.save(self.state)
                if kind is RepositoryActionKind.COMMIT_DIRTY:
                    before_head = (
                        await self.repositories.git(current.identity.root_path, "rev-parse", "HEAD")
                    ).decode().strip()
                    manager = self.managers.get(gate.current_task_ref.project)
                    handle = await manager.ensure_manager()
                    action.owner_session_record_id = handle.record.id
                    action.status = RepositoryActionStatus.WAITING_MANAGER
                    action.payload["before_head"] = before_head
                    action.updated_at = now_iso()
                    self.store.save(self.state)
                    action.result["manager_response"] = await manager.commit_repository_changes(
                        action.id, current.inventory()
                    )
                else:
                    assert stash_set is not None
                    await self._stash_repositories(current, stash_set)
                verified = await self.repositories.inspect(Path(gate.root_path))
                if verified.dirty:
                    dirty_paths = [
                        repository.relative_path
                        for repository in verified.repositories
                        if repository.dirty
                    ]
                    raise RuntimeError("repositories remain dirty: " + ", ".join(dirty_paths))
                if kind is RepositoryActionKind.COMMIT_DIRTY:
                    after_head = (
                        await self.repositories.git(
                            verified.identity.root_path, "rev-parse", "HEAD"
                        )
                    ).decode().strip()
                    if after_head == action.payload.get("before_head"):
                        raise RuntimeError("repository became clean without a new commit")
                    action.result["head"] = after_head
                elif stash_set is not None:
                    stash_set.status = StashSetStatus.STASHED
                    stash_set.updated_at = now_iso()
                action.status = RepositoryActionStatus.SUCCEEDED
                action.updated_at = now_iso()
                self.store.save(self.state)
            await self._release_repository_gate(gate, f"{choice} completed")
        except Exception as exc:
            action.status = RepositoryActionStatus.FAILED
            action.error = str(exc)
            action.updated_at = now_iso()
            if stash_set is not None:
                stash_set.status = StashSetStatus.PARTIAL
                stash_set.updated_at = action.updated_at
            gate.status = RepositoryGateStatus.BLOCKED
            gate.last_error = str(exc)
            gate.updated_at = action.updated_at
            pending.status = PendingInputStatus.OPEN
            pending.claimed_response = None
            pending.last_error = str(exc)
            pending.updated_at = action.updated_at
            self.store.save(self.state)
            await self._publish_repository_gate_prompt(gate)
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    f"Repository {choice} failed; tasks remain held: {exc}",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                    pending_id=pending.id,
                )
            )

    async def _stash_repositories(
        self, inspection: RepositoryInspection, stash_set: StashSet
    ) -> None:
        dirty = [repository for repository in inspection.repositories if repository.dirty]
        dirty.sort(key=lambda repository: len(repository.path.parts), reverse=True)
        if not stash_set.entries:
            stash_set.entries = tuple(
                StashEntry(
                    repository_path=str(repository.path),
                    relative_path=repository.relative_path,
                    stash_oid="",
                    durable_ref=f"refs/master/stashes/{stash_set.id}/{index}",
                    pre_stash_fingerprint=hashlib.sha256(repository.status).hexdigest(),
                    status="pending",
                )
                for index, repository in enumerate(dirty)
            )
            stash_set.updated_at = now_iso()
            self.store.save(self.state)
        for index, entry in enumerate(stash_set.entries):
            if entry.status == "covered":
                continue
            if not await self._recover_owned_stash_entry(stash_set, index, entry):
                entry.error = f"owned stash marker was not found for {entry.relative_path}"

        entries = list(stash_set.entries)
        for repository in dirty:
            matches = [
                (index, entry)
                for index, entry in enumerate(entries)
                if Path(entry.repository_path).resolve() == repository.path.resolve()
            ]
            pending = next(
                ((index, entry) for index, entry in matches if not entry.stash_oid), None
            )
            current = await self.repositories.inspect(repository.path)
            if not current.dirty:
                if pending is not None:
                    _, entry = pending
                    entry.status = "covered"
                    entry.error = None
                    stash_set.updated_at = now_iso()
                    self.store.save(self.state)
                continue
            if pending is None:
                if matches:
                    raise RuntimeError(
                        f"repository became dirty again after stashing: {repository.relative_path}"
                    )
                index = len(entries)
                entry = StashEntry(
                    repository_path=str(repository.path),
                    relative_path=repository.relative_path,
                    stash_oid="",
                    durable_ref=f"refs/master/stashes/{stash_set.id}/{index}",
                    pre_stash_fingerprint=hashlib.sha256(repository.status).hexdigest(),
                    status="pending",
                )
                entries.append(entry)
                stash_set.entries = tuple(entries)
                stash_set.updated_at = now_iso()
                self.store.save(self.state)
            else:
                index, entry = pending
            message = self._stash_entry_marker(stash_set, index, entry)
            try:
                before = (
                    await self.repositories.git(
                        repository.path, "rev-parse", "--verify", "refs/stash"
                    )
                    if await self._has_stash(repository.path)
                    else b""
                )
                command = ["stash", "push", "--include-untracked", "-m", message]
                command.extend(["--", ".", ":(exclude).opencode/goals/**"])
                await self.repositories.git(repository.path, *command)
                oid = (
                    await self.repositories.git(
                        repository.path, "rev-parse", "--verify", "refs/stash^{commit}"
                    )
                ).decode().strip()
                if not oid or oid == before.decode().strip():
                    raise RuntimeError(
                        f"stash was not created for {repository.relative_path}"
                    )
                await self.repositories.git(
                    repository.path, "update-ref", entry.durable_ref, oid
                )
            except Exception as exc:
                entry.error = str(exc)
                stash_set.updated_at = now_iso()
                self.store.save(self.state)
                raise
            entry.stash_oid = oid
            entry.status = "stashed"
            entry.error = None
            stash_set.updated_at = now_iso()
            self.store.save(self.state)

        await self._cover_clean_stash_entries(stash_set)
        incomplete = [
            entry.relative_path
            for entry in stash_set.entries
            if not entry.stash_oid and entry.status != "covered"
        ]
        if incomplete:
            raise RuntimeError("stash remains incomplete: " + ", ".join(incomplete))

    async def _cover_clean_stash_entries(self, stash_set: StashSet) -> None:
        changed = False
        for entry in stash_set.entries:
            if entry.stash_oid or entry.status == "covered":
                continue
            if entry.error != f"owned stash marker was not found for {entry.relative_path}":
                continue
            repository = Path(entry.repository_path).resolve()
            has_owned_descendant = any(
                candidate.stash_oid
                and Path(candidate.repository_path).resolve() != repository
                and Path(candidate.repository_path).resolve().is_relative_to(repository)
                for candidate in stash_set.entries
            )
            if not has_owned_descendant:
                continue
            current = await self.repositories.inspect(repository)
            if current.dirty:
                continue
            entry.status = "covered"
            entry.error = None
            changed = True
        if changed:
            stash_set.updated_at = now_iso()
            self.store.save(self.state)

    @staticmethod
    def _stash_entry_marker(
        stash_set: StashSet, index: int, entry: StashEntry
    ) -> str:
        prefix = "refs/master/stashes/"
        owned = entry.durable_ref.removeprefix(prefix)
        stash_id, separator, owned_index = owned.rpartition("/")
        if entry.durable_ref.startswith(prefix) and separator and owned_index.isdigit():
            return f"master:{stash_id}:{owned_index}"
        return f"master:{stash_set.id}:{index}"

    async def _recover_owned_stash_entry(
        self, stash_set: StashSet, index: int, entry: StashEntry
    ) -> bool:
        if entry.stash_oid:
            await self._verify_owned_stash_entry(entry)
            entry.status = "stashed"
            entry.error = None
            return True
        marker = self._stash_entry_marker(stash_set, index, entry)
        listing = (
            await self.repositories.git(
                Path(entry.repository_path), "stash", "list", "--format=%H%x00%gs"
            )
        ).decode(errors="replace")
        matches = [
            row.partition("\0")[0]
            for row in listing.splitlines()
            if row.partition("\0")[2].rpartition(": ")[2] == marker
        ]
        if len(matches) > 1:
            raise RuntimeError(f"owned stash marker is ambiguous for {entry.relative_path}")
        if not matches:
            return False
        oid = matches[0]
        await self.repositories.git(
            Path(entry.repository_path), "update-ref", entry.durable_ref, oid
        )
        entry.stash_oid = oid
        entry.status = "stashed"
        entry.error = None
        stash_set.updated_at = now_iso()
        self.store.save(self.state)
        return True

    async def _has_stash(self, repository: Path) -> bool:
        process = await asyncio.create_subprocess_exec(
            "git",
            "rev-parse",
            "--verify",
            "refs/stash",
            cwd=repository,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await process.communicate()
        return process.returncode == 0

    async def _answer_stash_restore(
        self,
        pending: PendingInput,
        response: str,
        effect_id: str | None = None,
    ) -> None:
        normalized = " ".join(response.casefold().split())
        aliases = {
            "restore": "restore",
            "restore now": "restore",
            "apply": "restore",
            "keep": "keep",
            "keep stashed": "keep",
        }
        choice = aliases.get(normalized)
        if choice is None:
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    f"Choose restore or keep for {pending.id}.",
                    NotificationLevel.INPUT,
                    category=NotificationCategory.REQUIRED_INPUT,
                    pending_id=pending.id,
                )
            )
            return
        stash_set = next(
            (
                item
                for item in self.state.stash_sets.values()
                if item.pending_input_id == pending.id
            ),
            None,
        )
        if stash_set is None or stash_set.status not in {
            StashSetStatus.AWAITING_RESTORE,
            StashSetStatus.CONFLICTED,
        }:
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    "The owned stash state changed; no action was taken.",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                    pending_id=pending.id,
                )
            )
            return
        await self._claim_pending(pending, choice, effect_id)
        if choice == "keep":
            timestamp = now_iso()
            stash_set.status = StashSetStatus.KEPT
            stash_set.updated_at = timestamp
            pending.status = PendingInputStatus.RESOLVED
            pending.updated_at = timestamp
            self.store.save(self.state)
            self.notifications.resolve(pending.id)
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    "Kept the owned changes stashed; they will not be prompted again.",
                    NotificationLevel.DECISION,
                    category=NotificationCategory.DECISION,
                    pending_id=pending.id,
                )
            )
            return
        await self._restore_stash_set(stash_set, pending, effect_id)

    async def _publish_stash_restore_prompt(self, stash_set: StashSet) -> None:
        if stash_set.pending_input_id is None:
            stash_set.pending_input_id = f"stash-restore-{uuid4().hex}"
        pending = self.state.pending_inputs.get(stash_set.pending_input_id)
        timestamp = now_iso()
        previous = pending.notification_id if pending else None
        revision = pending.revision + 1 if pending else 1
        notification_id = uuid4().hex
        project = stash_set.task_refs[0].project if stash_set.task_refs else "master"
        conflict = (
            " A previous restore conflicted; the owned stash objects are still preserved."
            if stash_set.status is StashSetStatus.CONFLICTED
            else ""
        )
        prompt = (
            f"Tasks using stash {stash_set.id} finished. Restore now or keep stashed?{conflict}"
        )
        if pending is None:
            pending = PendingInput(
                id=stash_set.pending_input_id,
                kind=PendingInputKind.STASH_RESTORE,
                status=PendingInputStatus.OPEN,
                prompt=prompt,
                options=(
                    {"key": "restore", "label": "Restore now", "aliases": "restore,apply"},
                    {"key": "keep", "label": "Keep stashed", "aliases": "keep,keep stashed"},
                ),
                allows_free_text=False,
                project=project,
                task_refs=stash_set.task_refs,
                checkout_id=stash_set.checkout_id,
                context_id=stash_set.id,
                notification_id=notification_id,
                revision=revision,
                created_at=timestamp,
                updated_at=timestamp,
            )
            self.state.pending_inputs[pending.id] = pending
        else:
            pending.status = PendingInputStatus.OPEN
            pending.prompt = prompt
            pending.notification_id = notification_id
            pending.revision = revision
            pending.claimed_response = None
            pending.updated_at = timestamp
        stash_set.pending_input_id = pending.id
        if stash_set.status is not StashSetStatus.CONFLICTED:
            stash_set.status = StashSetStatus.AWAITING_RESTORE
        stash_set.updated_at = timestamp
        self.store.save(self.state)
        await self.notifications.publish(
            Notification(
                project,
                prompt,
                NotificationLevel.INPUT,
                needs_input=True,
                id=notification_id,
                category=NotificationCategory.REQUIRED_INPUT,
                pending_id=pending.id,
                pending_revision=revision,
                supersedes_notification_id=previous,
                data={"stash_set_id": stash_set.id},
            )
        )

    async def _refresh_stash_restorations(self) -> None:
        for stash_set in self.state.stash_sets.values():
            if (
                stash_set.status is StashSetStatus.PARTIAL
                and not await self._reconcile_partial_stash_set(stash_set)
            ):
                continue
            if stash_set.status not in {
                StashSetStatus.STASHED,
                StashSetStatus.AWAITING_RESTORE,
            }:
                continue
            if not await self._stash_restore_ready(stash_set):
                continue
            pending = self.state.pending_inputs.get(stash_set.pending_input_id or "")
            if pending is None or pending.status is PendingInputStatus.RESOLVED:
                await self._publish_stash_restore_prompt(stash_set)

    async def _stash_restore_ready(self, stash_set: StashSet) -> bool:
        terminal = {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED}
        for task_ref in stash_set.task_refs:
            try:
                task = self.backlogs.for_project(task_ref.project).get(task_ref.task_id)
            except KeyError:
                continue
            if task.state not in terminal:
                return False
            if task_ref.task_id in self.state.active_tasks.get(task_ref.project, []):
                return False
            if task_ref.task_id in self.state.waiting_tasks.get(task_ref.project, []):
                return False
            if (task_ref.project, task_ref.task_id) in self._running_tasks:
                return False
        if any(
            artifact.checkout_id == stash_set.checkout_id
            and artifact.status
            not in {WorkerArtifactStatus.CLEANED, WorkerArtifactStatus.LOST}
            for artifact in self.state.worker_artifacts.values()
        ):
            return False
        if any(
            activity.phase
            in {
                ManagerPhase.REVIEWING,
                ManagerPhase.INTEGRATING,
                ManagerPhase.CLEANING,
                ManagerPhase.WORKING,
            }
            for activity in self.state.manager_activity.values()
        ):
            return False
        nonterminal = {
            RepositoryActionStatus.QUEUED,
            RepositoryActionStatus.RUNNING,
            RepositoryActionStatus.WAITING_MANAGER,
            RepositoryActionStatus.INTERRUPTED,
        }
        if any(
            action.checkout_id == stash_set.checkout_id and action.status in nonterminal
            for action in self.state.repository_actions.values()
        ):
            return False
        inspection = await self.repositories.inspect(Path(stash_set.checkout_id))
        return not inspection.dirty

    async def _restore_stash_set(
        self,
        stash_set: StashSet,
        pending: PendingInput,
        effect_id: str | None = None,
    ) -> None:
        action_id = effect_id or f"action-{uuid4().hex}"
        existing_action = self.state.repository_actions.get(action_id)
        if existing_action is not None:
            if (
                existing_action.kind is not RepositoryActionKind.RESTORE_STASH
                or existing_action.payload.get("stash_set_id") != stash_set.id
            ):
                raise RuntimeError(f"repository action identity collision: {action_id}")
            if existing_action.status in {
                RepositoryActionStatus.QUEUED,
                RepositoryActionStatus.RUNNING,
                RepositoryActionStatus.WAITING_MANAGER,
                RepositoryActionStatus.INTERRUPTED,
            }:
                await self._reconcile_stash_sets()
            if existing_action.status is RepositoryActionStatus.SUCCEEDED:
                pending.status = PendingInputStatus.RESOLVED
                pending.updated_at = now_iso()
                self.store.save(self.state)
                self.notifications.resolve(pending.id)
                return
            raise RuntimeError(
                f"repository action {action_id} was already recorded as "
                f"{existing_action.status.value}"
            )
        if not await self._stash_restore_ready(stash_set):
            pending.status = PendingInputStatus.OPEN
            pending.claimed_response = None
            pending.last_error = "repository is not idle and clean enough to restore"
            pending.updated_at = now_iso()
            self.store.save(self.state)
            await self._publish_stash_restore_prompt(stash_set)
            return
        lock_ids = tuple(
            sorted(
                {
                    self.repositories.identity(Path(entry.repository_path)).lock_id
                    for entry in stash_set.entries
                }
            )
        )
        timestamp = now_iso()
        action = RepositoryAction(
            id=action_id,
            kind=RepositoryActionKind.RESTORE_STASH,
            status=RepositoryActionStatus.QUEUED,
            checkout_id=stash_set.checkout_id,
            participant_lock_ids=lock_ids,
            owner_session_record_id=None,
            gate_id=stash_set.gate_id,
            task_refs=stash_set.task_refs,
            payload={"stash_set_id": stash_set.id},
            result={},
            error=None,
            created_at=timestamp,
            updated_at=timestamp,
        )
        self.state.repository_actions[action.id] = action
        stash_set.status = StashSetStatus.RESTORING
        stash_set.updated_at = timestamp
        self.store.save(self.state)
        try:
            async with self.repositories.lease(lock_ids):
                action.status = RepositoryActionStatus.RUNNING
                action.updated_at = now_iso()
                self.store.save(self.state)
                for entry in sorted(
                    stash_set.entries, key=lambda item: len(Path(item.repository_path).parts)
                ):
                    if entry.status == "covered":
                        continue
                    await self._verify_owned_stash_entry(entry)
                    await self.repositories.git(
                        Path(entry.repository_path),
                        "stash",
                        "apply",
                        "--index",
                        entry.stash_oid,
                    )
                    entry.status = "applied"
                    entry.error = None
                    stash_set.updated_at = now_iso()
                    self.store.save(self.state)
                for entry in stash_set.entries:
                    conflicts = await self.repositories.git(
                        Path(entry.repository_path),
                        "diff",
                        "--name-only",
                        "--diff-filter=U",
                    )
                    if conflicts.strip():
                        raise RuntimeError(
                            f"restore conflicts in {entry.relative_path}: "
                            f"{conflicts.decode(errors='replace').strip()}"
                        )
                    if entry.stash_oid:
                        await self._verify_owned_stash_entry(entry)
                restored = await self.repositories.inspect(Path(stash_set.checkout_id))
                restored_fingerprints = {
                    str(repository.path): hashlib.sha256(repository.status).hexdigest()
                    for repository in restored.repositories
                }
                for entry in stash_set.entries:
                    if restored_fingerprints.get(entry.repository_path) != (
                        entry.pre_stash_fingerprint
                    ):
                        raise RuntimeError(
                            f"restored state did not verify for {entry.relative_path}"
                        )
                for entry in stash_set.entries:
                    if entry.stash_oid:
                        await self._drop_owned_stash_entry(entry)
                    entry.status = "restored"
                    self.store.save(self.state)
                stash_set.status = StashSetStatus.RESTORED
                stash_set.updated_at = now_iso()
                action.status = RepositoryActionStatus.SUCCEEDED
                action.result = {"stash_set_id": stash_set.id}
                action.updated_at = stash_set.updated_at
                pending.status = PendingInputStatus.RESOLVED
                pending.updated_at = stash_set.updated_at
                self.store.save(self.state)
            self.notifications.resolve(pending.id)
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    "Restored the owned stashed changes and released their durable refs.",
                    NotificationLevel.DECISION,
                    category=NotificationCategory.DECISION,
                    pending_id=pending.id,
                )
            )
        except Exception as exc:
            timestamp = now_iso()
            stash_set.status = StashSetStatus.CONFLICTED
            stash_set.updated_at = timestamp
            action.status = RepositoryActionStatus.FAILED
            action.error = str(exc)
            action.updated_at = timestamp
            pending.status = PendingInputStatus.OPEN
            pending.claimed_response = None
            pending.last_error = str(exc)
            pending.updated_at = timestamp
            for entry in stash_set.entries:
                if entry.status == "applied":
                    entry.status = "conflicted"
                    entry.error = str(exc)
            self.store.save(self.state)
            await self._publish_stash_restore_prompt(stash_set)
            await self.notifications.publish(
                Notification(
                    pending.project or "master",
                    f"Stash restore conflicted; owned objects were preserved: {exc}",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                    pending_id=pending.id,
                )
            )

    async def _verify_owned_stash_entry(self, entry: StashEntry) -> None:
        if not entry.stash_oid:
            raise RuntimeError(f"owned stash OID is missing for {entry.relative_path}")
        actual = (
            await self.repositories.git(
                Path(entry.repository_path), "rev-parse", "--verify", entry.durable_ref
            )
        ).decode().strip()
        if actual != entry.stash_oid:
            raise RuntimeError(f"owned stash ref changed for {entry.relative_path}")

    async def _drop_owned_stash_entry(self, entry: StashEntry) -> None:
        repository = Path(entry.repository_path)
        listing = (
            await self.repositories.git(
                repository, "stash", "list", "--format=%H%x00%gd"
            )
        ).decode(errors="replace")
        selector = next(
            (
                row.partition("\0")[2]
                for row in listing.splitlines()
                if row.partition("\0")[0] == entry.stash_oid
            ),
            None,
        )
        if selector:
            await self.repositories.git(repository, "stash", "drop", selector)
        await self.repositories.git(repository, "update-ref", "-d", entry.durable_ref)

    async def _reconcile_partial_stash_set(self, stash_set: StashSet) -> bool:
        errors: list[str] = []
        lock_ids = tuple(
            sorted(
                {
                    self.repositories.identity(Path(entry.repository_path)).lock_id
                    for entry in stash_set.entries
                }
                or {self.repositories.identity(Path(stash_set.checkout_id)).lock_id}
            )
        )
        async with self.repositories.lease(lock_ids):
            for index, entry in enumerate(stash_set.entries):
                if entry.status != "covered":
                    try:
                        if not await self._recover_owned_stash_entry(stash_set, index, entry):
                            entry.error = (
                                f"owned stash marker was not found for {entry.relative_path}"
                            )
                    except RuntimeError as exc:
                        entry.error = str(exc)
            await self._cover_clean_stash_entries(stash_set)
            for entry in stash_set.entries:
                if entry.status != "covered" and (
                    not entry.stash_oid or entry.status != "stashed"
                ):
                    errors.append(
                        entry.error
                        or f"stash ownership is incomplete for {entry.relative_path}"
                    )

            inspection = await self.repositories.inspect(Path(stash_set.checkout_id))
        complete = bool(stash_set.entries) and not errors and not inspection.dirty
        stash_set.status = (
            StashSetStatus.AWAITING_RESTORE
            if complete and stash_set.pending_input_id is not None
            else StashSetStatus.STASHED
            if complete
            else StashSetStatus.PARTIAL
        )
        stash_set.updated_at = now_iso()
        self.store.save(self.state)
        return complete

    async def _reconcile_gate_stash_ownership(self, gate: RepositoryGate) -> bool:
        stash_sets = [
            stash_set
            for stash_set in self.state.stash_sets.values()
            if stash_set.gate_id == gate.id
            and stash_set.checkout_id == gate.checkout_id
            and stash_set.status in {StashSetStatus.STASHING, StashSetStatus.PARTIAL}
        ]
        for stash_set in stash_sets:
            if await self._reconcile_partial_stash_set(stash_set):
                continue
            errors = [entry.error for entry in stash_set.entries if entry.error]
            gate.status = RepositoryGateStatus.BLOCKED
            gate.last_error = (
                errors[0] if errors else "stash ownership reconciliation is incomplete"
            )
            gate.updated_at = now_iso()
            pending = self.state.pending_inputs.get(gate.pending_input_id or "")
            if pending is not None:
                pending.status = PendingInputStatus.OPEN
                pending.claimed_response = None
                pending.last_error = gate.last_error
                pending.updated_at = gate.updated_at
            self.store.save(self.state)
            return False
        return True

    async def _release_repository_gate(self, gate: RepositoryGate, reason: str) -> bool:
        if gate.status is RepositoryGateStatus.RELEASED:
            return True
        if not await self._reconcile_gate_stash_ownership(gate):
            return False
        pending = self.state.pending_inputs.get(gate.pending_input_id or "")
        timestamp = now_iso()
        gate.status = RepositoryGateStatus.RELEASED
        gate.last_error = None
        gate.updated_at = timestamp
        if pending is not None:
            pending.status = PendingInputStatus.RESOLVED
            pending.updated_at = timestamp
        self.store.save(self.state)
        if pending is not None:
            self.notifications.resolve(pending.id)
        await self.notifications.publish(
            Notification(
                gate.current_task_ref.project,
                f"Released repository gate for {gate.root_path}: {reason}.",
                NotificationLevel.INFO,
                category=NotificationCategory.REPOSITORY_STATE,
                pending_id=pending.id if pending else None,
            )
        )
        return True

    async def _refresh_repository_gates(self) -> None:
        for gate in tuple(self.state.repository_gates.values()):
            if gate.status is RepositoryGateStatus.RELEASED:
                continue
            inspection = await self.repositories.inspect(Path(gate.root_path))
            if not inspection.dirty:
                await self._release_repository_gate(gate, "repository was cleaned externally")
            elif gate.status in {
                RepositoryGateStatus.AWAITING_DECISION,
                RepositoryGateStatus.BLOCKED,
            }:
                gate.dirty_fingerprint = inspection.dirty_fingerprint

    async def _reconcile_repository_actions(self) -> None:
        nonterminal = {
            RepositoryActionStatus.QUEUED,
            RepositoryActionStatus.RUNNING,
            RepositoryActionStatus.WAITING_MANAGER,
            RepositoryActionStatus.INTERRUPTED,
        }
        for action in self.state.repository_actions.values():
            if action.status not in nonterminal:
                continue
            if action.kind in {
                RepositoryActionKind.RESTORE_STASH,
                RepositoryActionKind.REBASE,
                RepositoryActionKind.INTEGRATE,
                RepositoryActionKind.CLEANUP,
            }:
                continue
            gate = next(
                (
                    item
                    for item in self.state.repository_gates.values()
                    if item.id == action.gate_id
                ),
                None,
            )
            if gate is None:
                action.status = RepositoryActionStatus.FAILED
                action.error = "repository gate no longer exists"
                action.updated_at = now_iso()
                continue
            inspection = await self.repositories.inspect(Path(gate.root_path))
            if not inspection.dirty:
                if await self._release_repository_gate(
                    gate, "interrupted action verified complete"
                ):
                    action.status = RepositoryActionStatus.SUCCEEDED
                    action.result["reconciled"] = True
                    action.updated_at = now_iso()
                else:
                    action.status = RepositoryActionStatus.FAILED
                    action.error = gate.last_error or "stash ownership reconciliation failed"
                    action.updated_at = now_iso()
                continue
            action.status = RepositoryActionStatus.FAILED
            action.error = "interrupted repository action requires a new explicit decision"
            action.updated_at = now_iso()
            gate.status = RepositoryGateStatus.BLOCKED
            gate.last_error = action.error
            gate.updated_at = action.updated_at
            pending = self.state.pending_inputs.get(gate.pending_input_id or "")
            if pending is not None:
                pending.status = PendingInputStatus.OPEN
                pending.last_error = action.error
                pending.updated_at = action.updated_at
        self.store.save(self.state)

    async def _fence_repository_action_sessions(self) -> None:
        nonterminal = {
            RepositoryActionStatus.QUEUED,
            RepositoryActionStatus.RUNNING,
            RepositoryActionStatus.WAITING_MANAGER,
            RepositoryActionStatus.INTERRUPTED,
        }
        for action in self.state.repository_actions.values():
            if action.status not in nonterminal or not action.owner_session_record_id:
                continue
            handle = self.registry.handles.get(action.owner_session_record_id)
            if handle is not None and handle.record.status is SessionStatus.BUSY:
                await self.registry.wait_until_idle(handle)

    def _coalesce_stash_sets(
        self, gate_id: str | None = None, checkout_id: str | None = None
    ) -> StashSet | None:
        resumable = {
            StashSetStatus.STASHING,
            StashSetStatus.PARTIAL,
            StashSetStatus.STASHED,
            StashSetStatus.AWAITING_RESTORE,
        }
        groups: dict[tuple[str, str], list[StashSet]] = {}
        for stash_set in self.state.stash_sets.values():
            if stash_set.status not in resumable:
                continue
            if gate_id is not None and stash_set.gate_id != gate_id:
                continue
            if checkout_id is not None and stash_set.checkout_id != checkout_id:
                continue
            groups.setdefault((stash_set.gate_id, stash_set.checkout_id), []).append(stash_set)

        selected: StashSet | None = None
        for group in groups.values():
            group.sort(key=lambda item: (item.created_at, item.id))
            canonical = group[0]
            selected = canonical
            if len(group) == 1:
                continue
            entries = list(canonical.entries)
            durable_refs = {entry.durable_ref for entry in entries}
            task_refs = list(canonical.task_refs)
            had_partial = canonical.status in {
                StashSetStatus.STASHING,
                StashSetStatus.PARTIAL,
            }
            for duplicate in group[1:]:
                had_partial = had_partial or duplicate.status in {
                    StashSetStatus.STASHING,
                    StashSetStatus.PARTIAL,
                }
                for entry in duplicate.entries:
                    if entry.durable_ref not in durable_refs:
                        entries.append(entry)
                        durable_refs.add(entry.durable_ref)
                for task_ref in duplicate.task_refs:
                    if task_ref not in task_refs:
                        task_refs.append(task_ref)
                if canonical.pending_input_id is None and duplicate.pending_input_id is not None:
                    canonical.pending_input_id = duplicate.pending_input_id
                for action in self.state.repository_actions.values():
                    if action.payload.get("stash_set_id") == duplicate.id:
                        action.payload["stash_set_id"] = canonical.id
                self.state.stash_sets.pop(duplicate.id, None)
            canonical.entries = tuple(entries)
            canonical.task_refs = tuple(task_refs)
            if canonical.pending_input_id is not None:
                pending = self.state.pending_inputs.get(canonical.pending_input_id)
                if pending is not None:
                    pending.context_id = canonical.id
                    pending.task_refs = canonical.task_refs
            canonical.status = (
                StashSetStatus.STASHING
                if had_partial
                else StashSetStatus.AWAITING_RESTORE
                if canonical.pending_input_id is not None
                else StashSetStatus.STASHED
            )
            canonical.updated_at = now_iso()
        return selected

    async def _discover_legacy_stashes(self) -> None:
        reportable: dict[str, tuple[str, StashSet]] = {}
        state_changed = False
        inspected_checkouts: set[str] = set()
        for project in self.config.projects:
            inspection = await self.repositories.inspect(project.path)
            if inspection.identity.checkout_id in inspected_checkouts:
                continue
            inspected_checkouts.add(inspection.identity.checkout_id)
            for stash_set in self.state.stash_sets.values():
                if (
                    stash_set.gate_id == "legacy-unowned"
                    and stash_set.checkout_id == inspection.identity.checkout_id
                ):
                    reportable.setdefault(stash_set.id, (project.name, stash_set))
            for repository in inspection.repositories:
                rows = (
                    await self.repositories.git(
                        repository.path, "stash", "list", "--format=%H%x00%gs"
                    )
                ).decode(errors="replace")
                for row in rows.splitlines():
                    oid, separator, subject = row.partition("\0")
                    if not separator or "master auto-stash before" not in subject:
                        continue
                    stash_id = f"legacy-stash-{oid[:16]}"
                    if stash_id in self.state.stash_sets:
                        continue
                    timestamp = now_iso()
                    stash_set = StashSet(
                        id=stash_id,
                        gate_id="legacy-unowned",
                        checkout_id=inspection.identity.checkout_id,
                        task_refs=(),
                        status=StashSetStatus.KEPT,
                        entries=(
                            StashEntry(
                                repository_path=str(repository.path),
                                relative_path=repository.relative_path,
                                stash_oid=oid,
                                durable_ref="",
                                pre_stash_fingerprint="",
                                status="orphaned_unowned",
                                error="ownership cannot be proven; inspect and restore manually",
                            ),
                        ),
                        pending_input_id=None,
                        created_at=timestamp,
                        updated_at=timestamp,
                    )
                    self.state.stash_sets[stash_id] = stash_set
                    reportable[stash_id] = (project.name, stash_set)
                    state_changed = True
        if not reportable:
            return
        if state_changed:
            self.save_state()
        for project, stash_set in reportable.values():
            entry = stash_set.entries[0]
            await self.notifications.publish(
                Notification(
                    project,
                    f"discovered unowned historical Master stash {entry.stash_oid}; "
                    "manual review is required",
                    NotificationLevel.WARNING,
                    id=f"legacy-recovery-{stash_set.id}",
                    category=NotificationCategory.RECOVERY,
                    data={
                        "stash_set_id": stash_set.id,
                        "repository_path": entry.repository_path,
                        "stash_oid": entry.stash_oid,
                    },
                )
            )

    async def _reconcile_stash_sets(self) -> None:
        self._coalesce_stash_sets()
        for stash_set in self.state.stash_sets.values():
            if stash_set.status in {StashSetStatus.STASHING, StashSetStatus.PARTIAL}:
                await self._reconcile_partial_stash_set(stash_set)
            elif stash_set.status is StashSetStatus.RESTORING:
                stash_set.status = StashSetStatus.CONFLICTED
                stash_set.updated_at = now_iso()
                pending = self.state.pending_inputs.get(stash_set.pending_input_id or "")
                if pending is not None:
                    pending.status = PendingInputStatus.OPEN
                    pending.claimed_response = None
                    pending.last_error = (
                        "restore was interrupted; inspect the worktree before retrying"
                    )
                    pending.updated_at = stash_set.updated_at
        restore_actions = {
            str(action.payload.get("stash_set_id")): action
            for action in self.state.repository_actions.values()
            if action.kind is RepositoryActionKind.RESTORE_STASH
            and action.status
            in {
                RepositoryActionStatus.QUEUED,
                RepositoryActionStatus.RUNNING,
                RepositoryActionStatus.WAITING_MANAGER,
                RepositoryActionStatus.INTERRUPTED,
            }
        }
        for stash_id, action in restore_actions.items():
            stash_set = self.state.stash_sets.get(stash_id)
            if stash_set is not None and stash_set.status is StashSetStatus.RESTORED:
                action.status = RepositoryActionStatus.SUCCEEDED
                action.error = None
            else:
                action.status = RepositoryActionStatus.FAILED
                action.error = "interrupted stash restore requires an explicit retry"
            action.updated_at = now_iso()
        self.store.save(self.state)

    async def _reset_interrupted_pending_inputs(self) -> None:
        successful_action_ids = {
            action.id
            for action in self.state.repository_actions.values()
            if action.status is RepositoryActionStatus.SUCCEEDED
        }
        timestamp = now_iso()
        changed = False
        for pending in self.state.pending_inputs.values():
            if pending.status is not PendingInputStatus.RESOLVING:
                continue
            related_action = (
                self.state.repository_actions.get(pending.resolution_effect_id or "")
                or next(
                    (
                        action
                        for action in self.state.repository_actions.values()
                        if action.gate_id == pending.context_id
                        or action.payload.get("stash_set_id") == pending.context_id
                    ),
                    None,
                )
            )
            if related_action is not None and related_action.id in successful_action_ids:
                pending.status = PendingInputStatus.RESOLVED
            else:
                pending.status = PendingInputStatus.OPEN
                pending.claimed_response = None
            pending.updated_at = timestamp
            changed = True
        if changed:
            self.store.save(self.state)

    async def _input_loop(self) -> None:
        while True:
            envelope = await self.inputs.get_envelope()
            await self.handle_input(
                envelope.text, envelope.id, envelope.source, envelope.reply_reference
            )

    async def _input_retry_loop(self) -> None:
        while True:
            for record in list(self.state.input_records.values()):
                if (
                    record.source == InputSource.INBOX.value
                    or record.status is not InputStatus.WAITING_RETRY
                    or not self._input_retry_due(record)
                ):
                    continue
                try:
                    source = InputSource(record.source)
                except ValueError:
                    source = InputSource.TYPED
                await self.handle_input(record.text, record.id, source, record.reply_reference)
            await asyncio.sleep(0.25)

    async def _schedule_new_task(self, project: str, task: Task) -> bool:
        if not await self._admit_repository_task(project, task):
            return True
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
                    category=NotificationCategory.FAILURE,
                    task_id=task.id,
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
                    category=NotificationCategory.TASK_LIFECYCLE,
                    task_id=task.id,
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
                        category=NotificationCategory.TASK_LIFECYCLE,
                        task_id=task.id,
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
                category=NotificationCategory.TASK_LIFECYCLE,
                task_id=task.id,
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
                f"Feedback accepted: {task.title}",
                NotificationLevel.DECISION,
                category=NotificationCategory.DECISION,
                task_id=task_id,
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
            if self.config.voice.explicit_send:
                return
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

    async def submit_voice_draft(
        self, text: str | None = None, reply_reference: ReplyReference | None = None
    ) -> None:
        draft = self.state.voice_draft
        submitted = (text if text is not None else (draft.text if draft else "")).strip()
        current = asyncio.current_task()
        if self._voice_draft_task is not None and self._voice_draft_task is not current:
            self._voice_draft_task.cancel()
        self._voice_draft_task = None
        self.state.voice_draft = None
        self.save_state()
        if submitted:
            reference = reply_reference or self._voice_reply_reference
            await self.notifications.publish(
                Notification("master", submitted, input_source=InputSource.VOICE)
            )
            await self.inputs.put(
                submitted,
                InputSource.VOICE,
                reply_reference=reference.to_dict() if reference else None,
            )
            self._voice_reply_reference = None

    async def submit_referenced_input(self, text: str, reference: ReplyReference) -> bool:
        await self.inputs.put(text, InputSource.TYPED, reply_reference=reference.to_dict())
        return True

    def set_reply_reference(self, reference: ReplyReference | None) -> None:
        self._voice_reply_reference = reference

    @property
    def reply_reference(self) -> ReplyReference | None:
        return self._voice_reply_reference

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
            self.show_task_updates,
            self.submit_referenced_input,
            self.set_reply_reference,
            lambda: self.reply_reference,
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
                    manager.review_worker_ids(task.id),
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
        reviewing_worker_ids: tuple[str, ...] = (),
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
                "reviewing" if record.id in reviewing_worker_ids else record.status.value,
                record.token_count,
                record.id not in reviewing_worker_ids
                and _safe_age(now, record.last_activity_at) >= WORKER_STALE_SECONDS,
            )
            for record in ordered_workers
        )
        task_tokens = sum(
            record.token_count
            for record in self.state.sessions.values()
            if record.task_id == task.id
        )
        return TaskQueueView(
            task.id, task.title, task.state.value, activity, feedback, worker_views, task_tokens
        )

    async def _render_loop(self) -> None:
        renderer = StreamRenderer(
            sys.stdout, self._stream_task_title, self.show_task_updates
        )
        rendered_ids = {notification.id for notification in self.notifications.history}
        renderer.render(self.notifications.history)
        while True:
            batch = await self.notifications.next_batch(self.config.batch_window)
            renderer.render(item for item in batch if item.id not in rendered_ids)
            rendered_ids.update(item.id for item in batch)

    def show_task_updates(self) -> bool:
        override = self.state.stream_show_task_updates
        return self.config.show_task_updates if override is None else override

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
            await self._refresh_repository_gates()
            await self._refresh_stash_restorations()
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
                        if not await self._admit_repository_task(project.name, queued):
                            continue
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
                candidates: list[Task] = []
                for item in backlog.eligible(self._gated_task_ids(project.name)):
                    if self._has_pending_voice_feedback(project.name, item.id):
                        continue
                    if await manager.refresh_plan_base(item):
                        await manager.start_planning(item, backlog)
                        continue
                    if manager.plan_ready(item):
                        candidates.append(item)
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
                    if task is None:
                        task = next(
                            (item for item in candidates if item.id not in running_ids), None
                        )
                    if task is None:
                        break
                    if task.state is TaskState.QUEUED and not await self._admit_repository_task(
                        project.name, task
                    ):
                        candidates = [item for item in candidates if item.id != task.id]
                        continue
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

    def _gated_task_ids(self, project: str) -> set[str]:
        return {
            ref.task_id
            for gate in self.state.repository_gates.values()
            if gate.status is not RepositoryGateStatus.RELEASED
            for ref in gate.task_refs
            if ref.project == project
        }

    async def _inbox_loop(self) -> None:
        inbox = self.config.data_dir / "state" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        while True:
            for path in sorted(inbox.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    identifier = path.stem
                    record = self.state.input_records.get(identifier)
                    if (
                        record is not None
                        and record.status is InputStatus.WAITING_RETRY
                        and not self._input_retry_due(record)
                    ):
                        continue
                    if record is None or record.status not in {
                        InputStatus.ROUTED,
                        InputStatus.FAILED,
                    }:
                        await self.handle_input(
                            str(data["text"]), identifier, InputSource.INBOX
                        )
                        record = self.state.input_records.get(identifier)
                    if record is None or record.status is InputStatus.ROUTED:
                        self.state.processed_inputs.append(identifier)
                        self.state.processed_inputs = list(
                            dict.fromkeys(self.state.processed_inputs)
                        )[-JOURNAL_RETENTION:]
                    if record is None or record.status in {
                        InputStatus.ROUTED,
                        InputStatus.FAILED,
                    }:
                        self._prune_terminal_input_records()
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

    async def _reconcile_restart_startup(self) -> None:
        request = self.state.restart_request
        environment_nonce = os.environ.pop("MASTER_RESTART_NONCE", None)
        if request is None:
            return
        if request.status is RestartStatus.CANCELLED:
            self.state.restart_request = None
            self.store.save(self.state)
            return
        if request.status is RestartStatus.RESTARTING:
            if environment_nonce and environment_nonce == request.generation_nonce:
                if request.pending_input_id:
                    pending = self.state.pending_inputs.get(request.pending_input_id)
                    if pending is not None:
                        pending.status = PendingInputStatus.RESOLVED
                        pending.updated_at = now_iso()
                    self.notifications.resolve(request.pending_input_id)
                self.state.restart_request = None
                self.store.save(self.state)
                await self.notifications.publish(
                    Notification(
                        "master",
                        "replacement process started; reconnecting retained sessions",
                        category=NotificationCategory.SYSTEM_LIFECYCLE,
                    )
                )
                return
            request.status = RestartStatus.FAILED
            request.generation_nonce = None
            request.error = "the previous process replacement did not complete"
            request.updated_at = now_iso()
            self.store.save(self.state)
        if request.status in {RestartStatus.AWAITING_DECISION, RestartStatus.FAILED}:
            await self._publish_restart_prompt(request)

    async def _source_changed(self, changed_paths: tuple[str, ...]) -> None:
        if not changed_paths:
            return
        await self.notifications.publish(
            Notification(
                "master",
                "source changed: " + ", ".join(changed_paths),
                category=NotificationCategory.SYSTEM_LIFECYCLE,
                data={"changed_paths": list(changed_paths)},
            )
        )
        request = self.state.restart_request
        timestamp = now_iso()
        created = request is None or request.status is RestartStatus.CANCELLED
        if created:
            request = RestartRequest(
                id=f"restart-{uuid4().hex}",
                status=RestartStatus.AWAITING_DECISION,
                changed_paths=changed_paths,
                pending_input_id=None,
                generation_nonce=None,
                requested_at=timestamp,
                updated_at=timestamp,
                error=None,
            )
            self.state.restart_request = request
        else:
            request.changed_paths = tuple(sorted(set(request.changed_paths) | set(changed_paths)))
            request.updated_at = timestamp
        self.store.save(self.state)

        if request.status is RestartStatus.WAITING_FOR_IDLE:
            if not self._restart_has_active_work():
                await self.repositories.wait_for_checkpoint()
                await self._begin_restart(request)
            return
        if created and not self._restart_has_active_work():
            await self.repositories.wait_for_checkpoint()
            await self._begin_restart(request)
            return
        pending = self.state.pending_inputs.get(request.pending_input_id or "")
        if pending is None or pending.status is PendingInputStatus.OPEN:
            await self._publish_restart_prompt(request)

    def _restart_has_active_work(self) -> bool:
        if self.repositories.has_active_leases or self._running_tasks:
            return True
        if any(not task.done() for task in self._execution_tasks.values()):
            return True
        if any(not task.done() for task in self._background_tasks.values()):
            return True
        if any(
            record.status is SessionStatus.BUSY
            for record in self.state.sessions.values()
            if record.status not in {SessionStatus.STOPPED, SessionStatus.FAILED}
        ):
            return True
        if any(
            activity.phase is not ManagerPhase.IDLE
            for activity in self.state.manager_activity.values()
        ):
            return True
        if any(
            record.status.value == "planning"
            for records in self.state.planning.values()
            for record in records.values()
        ):
            return True
        if any(
            action.status
            in {
                RepositoryActionStatus.QUEUED,
                RepositoryActionStatus.RUNNING,
                RepositoryActionStatus.WAITING_MANAGER,
                RepositoryActionStatus.INTERRUPTED,
            }
            for action in self.state.repository_actions.values()
        ):
            return True
        terminal = {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED}
        for record in self.state.sessions.values():
            if (
                record.role is not SessionRole.WORKER
                or record.status in {SessionStatus.STOPPED, SessionStatus.FAILED}
                or not record.task_id
            ):
                continue
            try:
                task = self.backlogs.for_project(record.project).get(record.task_id)
            except KeyError:
                continue
            if task.state not in terminal:
                return True
        return False

    async def _restart_loop(self) -> None:
        while True:
            request = self.state.restart_request
            if (
                request is not None
                and request.status is RestartStatus.WAITING_FOR_IDLE
                and not self._restart_has_active_work()
            ):
                await self.repositories.wait_for_checkpoint()
                await self._begin_restart(request)
            await asyncio.sleep(0.1)

    def _restart_prompt(self, request: RestartRequest) -> str:
        error = f" (previous attempt failed: {request.error})" if request.error else ""
        return f"Source changed: Restart / Wait / Cancel?{error}"

    async def _publish_restart_prompt(self, request: RestartRequest) -> None:
        if request.pending_input_id is None:
            request.pending_input_id = f"restart-input-{uuid4().hex}"
        pending = self.state.pending_inputs.get(request.pending_input_id)
        timestamp = now_iso()
        previous = pending.notification_id if pending else None
        revision = pending.revision + 1 if pending else 1
        notification_id = uuid4().hex
        prompt = self._restart_prompt(request)
        if pending is None:
            pending = PendingInput(
                id=request.pending_input_id,
                kind=PendingInputKind.RESTART,
                status=PendingInputStatus.OPEN,
                prompt=prompt,
                options=(
                    {
                        "key": "restart now",
                        "label": "Restart",
                        "aliases": "now,restart,rr",
                    },
                    {
                        "key": "restart when idle",
                        "label": "Wait",
                        "aliases": "when idle,idle,wait",
                    },
                    {
                        "key": "cancel",
                        "label": "Cancel",
                        "aliases": "cancel restart",
                    },
                ),
                allows_free_text=False,
                context_id=request.id,
                notification_id=notification_id,
                revision=revision,
                created_at=timestamp,
                updated_at=timestamp,
            )
            self.state.pending_inputs[pending.id] = pending
        else:
            pending.status = PendingInputStatus.OPEN
            pending.prompt = prompt
            pending.notification_id = notification_id
            pending.revision = revision
            pending.claimed_response = None
            pending.last_error = request.error
            pending.updated_at = timestamp
        if request.status is not RestartStatus.FAILED:
            request.status = RestartStatus.AWAITING_DECISION
        request.updated_at = timestamp
        self.store.save(self.state)
        await self.notifications.publish(
            Notification(
                "master",
                prompt,
                NotificationLevel.INPUT,
                needs_input=True,
                id=notification_id,
                category=NotificationCategory.REQUIRED_INPUT,
                pending_id=pending.id,
                pending_revision=revision,
                supersedes_notification_id=previous,
                data={"restart_id": request.id, "changed_paths": list(request.changed_paths)},
            )
        )

    async def _answer_restart(
        self,
        pending: PendingInput,
        response: str,
        effect_id: str | None = None,
    ) -> None:
        request = self.state.restart_request
        if request is None or request.pending_input_id != pending.id:
            await self.notifications.publish(
                Notification(
                    "master",
                    "The pending restart changed; no action was taken.",
                    NotificationLevel.ERROR,
                    category=NotificationCategory.FAILURE,
                )
            )
            return
        normalized = " ".join(response.casefold().split())
        choices = {
            "restart now": "now",
            "now": "now",
            "restart": "now",
            "rr": "now",
            "restart when idle": "idle",
            "when idle": "idle",
            "idle": "idle",
            "cancel": "cancel",
            "cancel restart": "cancel",
        }
        choice = choices.get(normalized)
        if choice is None:
            await self.notifications.publish(
                Notification(
                    "master",
                    f"Choose restart now, restart when idle, or cancel for {pending.id}.",
                    NotificationLevel.INPUT,
                    category=NotificationCategory.REQUIRED_INPUT,
                    pending_id=pending.id,
                )
            )
            return
        await self._claim_pending(pending, choice, effect_id)
        if choice == "cancel":
            pending.status = PendingInputStatus.RESOLVED
            pending.updated_at = now_iso()
            self.state.restart_request = None
            self.store.save(self.state)
            self.notifications.resolve(pending.id)
            await self.notifications.publish(
                Notification(
                    "master",
                    "Cancelled the pending source restart.",
                    NotificationLevel.DECISION,
                    category=NotificationCategory.DECISION,
                    pending_id=pending.id,
                )
            )
            return
        if choice == "idle":
            request.status = RestartStatus.WAITING_FOR_IDLE
            request.updated_at = now_iso()
            pending.status = PendingInputStatus.RESOLVED
            pending.updated_at = request.updated_at
            self.store.save(self.state)
            self.notifications.resolve(pending.id)
            if not self._restart_has_active_work():
                await self.repositories.wait_for_checkpoint()
                await self._begin_restart(request)
            return
        await self.repositories.wait_for_checkpoint()
        await self._begin_restart(request)

    async def _begin_restart(self, request: RestartRequest) -> None:
        if self.state.restart_request is not request or self._replacement_nonce is not None:
            return
        await self.repositories.freeze_at_checkpoint()
        if self.state.restart_request is not request or self._replacement_nonce is not None:
            return
        nonce = uuid4().hex
        request.status = RestartStatus.RESTARTING
        request.generation_nonce = nonce
        request.error = None
        request.updated_at = now_iso()
        pending = self.state.pending_inputs.get(request.pending_input_id or "")
        if pending is not None:
            pending.status = PendingInputStatus.RESOLVED
            pending.updated_at = request.updated_at
            self.notifications.resolve(pending.id)
        self._replacement_nonce = nonce
        self.registry.preserve_sessions = True
        self.store.save(self.state)
        self.stop_event.set()
        await self.notifications.publish(
            Notification(
                "master",
                "source restart accepted; replacing after cleanup",
                category=NotificationCategory.SYSTEM_LIFECYCLE,
                data={"restart_id": request.id, "changed_paths": list(request.changed_paths)},
            )
        )

    async def replacement_failed(self, error: OSError) -> None:
        request = self.state.restart_request
        if request is None:
            return
        self._replacement_nonce = None
        request.status = RestartStatus.FAILED
        request.generation_nonce = None
        request.error = str(error)
        request.updated_at = now_iso()
        self.store.save(self.state)
        await self._publish_restart_prompt(request)
        await self.notifications.publish(
            Notification(
                "master",
                f"Process replacement failed; the restart remains recoverable: {error}",
                NotificationLevel.ERROR,
                category=NotificationCategory.FAILURE,
                pending_id=request.pending_input_id,
            )
        )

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
