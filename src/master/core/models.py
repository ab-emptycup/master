from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class NotificationLevel(StrEnum):
    INFO = "info"
    ACTIVE = "active"
    PENDING = "pending"
    SUCCESS = "success"
    DECISION = "decision"
    WARNING = "warning"
    INPUT = "input"
    ERROR = "error"


class SessionRole(StrEnum):
    MASTER = "master"
    MANAGER = "manager"
    PLANNER = "planner"
    WORKER = "worker"


class SessionStatus(StrEnum):
    STARTING = "starting"
    IDLE = "idle"
    BUSY = "busy"
    STOPPED = "stopped"
    FAILED = "failed"


class InputSource(StrEnum):
    TYPED = "typed"
    VOICE = "voice"
    INBOX = "inbox"


class PlanningStatus(StrEnum):
    PENDING = "pending"
    PLANNING = "planning"
    READY = "ready"
    FAILED = "failed"


class VoiceDraftStatus(StrEnum):
    LISTENING = "listening"
    PAUSED = "paused"


@dataclass(slots=True)
class VoiceDraft:
    text: str = ""
    status: VoiceDraftStatus = VoiceDraftStatus.LISTENING
    started_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, str]:
        return {
            "text": self.text,
            "status": self.status.value,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VoiceDraft:
        return cls(
            text=str(data.get("text", "")),
            status=VoiceDraftStatus(data.get("status", VoiceDraftStatus.PAUSED.value)),
            started_at=str(data.get("started_at", now_iso())),
            updated_at=str(data.get("updated_at", now_iso())),
        )


@dataclass(slots=True)
class PendingRoute:
    request: str
    question: str
    source: InputSource
    expires_at: str
    created_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, str]:
        return {
            "request": self.request,
            "question": self.question,
            "source": self.source.value,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingRoute:
        return cls(
            request=str(data.get("request", "")),
            question=str(data.get("question", "")),
            source=InputSource(data.get("source", InputSource.TYPED.value)),
            expires_at=str(data.get("expires_at", data.get("created_at", now_iso()))),
            created_at=str(data.get("created_at", now_iso())),
        )


@dataclass(slots=True)
class PlanningRecord:
    project: str
    task_id: str
    revision: str
    status: PlanningStatus = PlanningStatus.PENDING
    briefs: tuple[dict[str, str], ...] = ()
    error: str | None = None
    attempts: int = 0
    retry_at: str | None = None
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "task_id": self.task_id,
            "revision": self.revision,
            "status": self.status.value,
            "briefs": list(self.briefs),
            "error": self.error,
            "attempts": self.attempts,
            "retry_at": self.retry_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlanningRecord:
        return cls(
            project=str(data["project"]),
            task_id=str(data["task_id"]),
            revision=str(data.get("revision", "")),
            status=PlanningStatus(data.get("status", PlanningStatus.PENDING.value)),
            briefs=tuple(
                {"title": str(row["title"]), "brief": str(row["brief"])}
                for row in data.get("briefs", [])
                if isinstance(row, dict) and row.get("title") and row.get("brief")
            ),
            error=str(data["error"]) if data.get("error") else None,
            attempts=max(0, int(data.get("attempts", 0))),
            retry_at=str(data["retry_at"]) if data.get("retry_at") else None,
            updated_at=str(data.get("updated_at", now_iso())),
        )


@dataclass(slots=True)
class Notification:
    project: str
    message: str
    level: NotificationLevel = NotificationLevel.INFO
    needs_input: bool = False
    context_id: str | None = None
    id: str = field(default_factory=lambda: uuid4().hex)
    created_at: str = field(default_factory=now_iso)
    use_theme_foreground: bool = False
    input_source: InputSource | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["level"] = self.level.value
        data["input_source"] = self.input_source.value if self.input_source is not None else None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Notification:
        return cls(
            id=str(data["id"]),
            project=str(data["project"]),
            message=str(data["message"]),
            level=NotificationLevel(data.get("level", "info")),
            needs_input=bool(data.get("needs_input", False)),
            context_id=data.get("context_id"),
            created_at=str(data["created_at"]),
            use_theme_foreground=bool(data.get("use_theme_foreground", False)),
            input_source=(
                InputSource(data["input_source"]) if data.get("input_source") else None
            ),
        )


@dataclass(slots=True)
class SessionRecord:
    id: str
    role: SessionRole
    project: str
    url: str
    port: int
    status: SessionStatus
    session_id: str | None = None
    task_id: str | None = None
    cwd: str | None = None
    branch: str | None = None
    pid: int | None = None
    process_identity: str | None = None
    assignment: str | None = None
    token_count: int = 0
    last_activity_at: str = field(default_factory=now_iso)
    started_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["role"] = self.role.value
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionRecord:
        return cls(
            id=str(data["id"]),
            role=SessionRole(data["role"]),
            project=str(data["project"]),
            url=str(data["url"]),
            port=int(data["port"]),
            status=SessionStatus(data["status"]),
            session_id=data.get("session_id"),
            task_id=data.get("task_id"),
            cwd=data.get("cwd"),
            branch=data.get("branch"),
            pid=data.get("pid"),
            process_identity=data.get("process_identity"),
            assignment=data.get("assignment"),
            token_count=max(0, int(data.get("token_count", 0))),
            last_activity_at=str(data.get("last_activity_at", data.get("started_at", now_iso()))),
            started_at=str(data.get("started_at", now_iso())),
        )


@dataclass(slots=True)
class RuntimeState:
    sessions: dict[str, SessionRecord] = field(default_factory=dict)
    pending_inputs: list[Notification] = field(default_factory=list)
    last_project: str | None = None
    active_tasks: dict[str, list[str]] = field(default_factory=dict)
    waiting_tasks: dict[str, list[str]] = field(default_factory=dict)
    parallel_tasks: dict[str, list[str]] = field(default_factory=dict)
    pending_schedules: dict[str, list[str]] = field(default_factory=dict)
    ambiguous_inputs: list[str] = field(default_factory=list)
    processed_inputs: list[str] = field(default_factory=list)
    pending_route: PendingRoute | None = None
    routing_receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    completed_route_actions: dict[str, list[int]] = field(default_factory=dict)
    planning: dict[str, dict[str, PlanningRecord]] = field(default_factory=dict)
    pending_feedback: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_voice_feedback: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    voice_enabled: bool | None = None
    voice_draft: VoiceDraft | None = None
    stream_position: float | None = None
    stream_at_end: bool = True
    version: int = 7

    @staticmethod
    def _add_task(mapping: dict[str, list[str]], project: str, task_id: str) -> None:
        tasks = mapping.setdefault(project, [])
        if task_id not in tasks:
            tasks.append(task_id)

    @staticmethod
    def _remove_task(mapping: dict[str, list[str]], project: str, task_id: str) -> None:
        tasks = mapping.get(project)
        if tasks is None:
            return
        mapping[project] = [item for item in tasks if item != task_id]
        if not mapping[project]:
            mapping.pop(project, None)

    def add_active_task(self, project: str, task_id: str) -> None:
        self._add_task(self.active_tasks, project, task_id)

    def remove_active_task(self, project: str, task_id: str) -> None:
        self._remove_task(self.active_tasks, project, task_id)

    def add_waiting_task(self, project: str, task_id: str) -> None:
        self._add_task(self.waiting_tasks, project, task_id)

    def remove_waiting_task(self, project: str, task_id: str) -> None:
        self._remove_task(self.waiting_tasks, project, task_id)

    def allow_parallel_task(self, project: str, task_id: str) -> None:
        self._add_task(self.parallel_tasks, project, task_id)

    def remove_parallel_task(self, project: str, task_id: str) -> None:
        self._remove_task(self.parallel_tasks, project, task_id)

    def add_pending_schedule(self, project: str, task_id: str) -> None:
        self._add_task(self.pending_schedules, project, task_id)

    def remove_pending_schedule(self, project: str, task_id: str) -> None:
        self._remove_task(self.pending_schedules, project, task_id)

    def planning_record(self, project: str, task_id: str) -> PlanningRecord | None:
        return self.planning.get(project, {}).get(task_id)

    def set_planning_record(self, record: PlanningRecord) -> None:
        self.planning.setdefault(record.project, {})[record.task_id] = record

    def remove_planning_record(self, project: str, task_id: str) -> None:
        records = self.planning.get(project)
        if records is None:
            return
        records.pop(task_id, None)
        if not records:
            self.planning.pop(project, None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "sessions": {key: value.to_dict() for key, value in self.sessions.items()},
            "pending_inputs": [item.to_dict() for item in self.pending_inputs],
            "last_project": self.last_project,
            "active_tasks": self.active_tasks,
            "waiting_tasks": self.waiting_tasks,
            "parallel_tasks": self.parallel_tasks,
            "pending_schedules": self.pending_schedules,
            "ambiguous_inputs": self.ambiguous_inputs,
            "processed_inputs": self.processed_inputs[-1000:],
            "pending_route": self.pending_route.to_dict() if self.pending_route else None,
            "routing_receipts": self.routing_receipts,
            "completed_route_actions": self.completed_route_actions,
            "planning": {
                project: {task_id: record.to_dict() for task_id, record in records.items()}
                for project, records in self.planning.items()
            },
            "pending_feedback": self.pending_feedback,
            "pending_voice_feedback": self.pending_voice_feedback,
            "voice_enabled": self.voice_enabled,
            "voice_draft": self.voice_draft.to_dict() if self.voice_draft else None,
            "stream_position": self.stream_position,
            "stream_at_end": self.stream_at_end,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuntimeState:
        def task_lists(name: str) -> dict[str, list[str]]:
            result: dict[str, list[str]] = {}
            for project, value in data.get(name, {}).items():
                values = value if isinstance(value, list) else [value]
                tasks = [str(task_id) for task_id in values if str(task_id)]
                if tasks:
                    result[str(project)] = list(dict.fromkeys(tasks))
            return result

        pending_inputs = [
            Notification.from_dict(item) for item in data.get("pending_inputs", [])
        ]
        pending_route: PendingRoute | None = None
        raw_pending_route = data.get("pending_route")
        if isinstance(raw_pending_route, dict):
            pending_route = PendingRoute.from_dict(raw_pending_route)
        elif isinstance(raw_pending_route, str) and raw_pending_route.strip():
            question = next(
                (
                    item.message
                    for item in reversed(pending_inputs)
                    if item.project == "master" and item.context_id == "master-route"
                ),
                "Please clarify the pending request.",
            )
            pending_route = PendingRoute(
                request=raw_pending_route,
                question=question,
                source=InputSource.TYPED,
                expires_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
            )

        return cls(
            version=7,
            sessions={
                key: SessionRecord.from_dict(value)
                for key, value in data.get("sessions", {}).items()
            },
            pending_inputs=pending_inputs,
            last_project=data.get("last_project"),
            active_tasks=task_lists("active_tasks"),
            waiting_tasks=task_lists("waiting_tasks"),
            parallel_tasks=task_lists("parallel_tasks"),
            pending_schedules=task_lists("pending_schedules"),
            ambiguous_inputs=[str(text) for text in data.get("ambiguous_inputs", [])],
            processed_inputs=[str(item) for item in data.get("processed_inputs", [])],
            pending_route=pending_route,
            routing_receipts={
                str(input_id): receipt
                for input_id, receipt in data.get("routing_receipts", {}).items()
                if isinstance(receipt, dict)
            },
            completed_route_actions={
                str(input_id): [int(index) for index in indexes]
                for input_id, indexes in data.get("completed_route_actions", {}).items()
                if isinstance(indexes, list)
            },
            planning={
                str(project): {
                    str(task_id): PlanningRecord.from_dict(record)
                    for task_id, record in records.items()
                    if isinstance(record, dict)
                }
                for project, records in data.get("planning", {}).items()
                if isinstance(records, dict)
            },
            pending_feedback={
                str(project): {
                    "text": str(row.get("text", "")),
                    "candidate_ids": [
                        str(task_id) for task_id in row.get("candidate_ids", [])
                    ],
                }
                for project, row in data.get("pending_feedback", {}).items()
                if isinstance(row, dict) and row.get("text")
            },
            pending_voice_feedback={
                str(project): {
                    str(task_id): [str(fragment) for fragment in fragments if str(fragment)]
                    for task_id, fragments in tasks.items()
                    if isinstance(fragments, list)
                }
                for project, tasks in data.get("pending_voice_feedback", {}).items()
                if isinstance(tasks, dict)
            },
            voice_enabled=(
                bool(data["voice_enabled"]) if data.get("voice_enabled") is not None else None
            ),
            voice_draft=(
                VoiceDraft.from_dict(data["voice_draft"])
                if isinstance(data.get("voice_draft"), dict)
                else None
            ),
            stream_position=(
                max(0.0, float(data["stream_position"]))
                if data.get("stream_position") is not None
                else None
            ),
            stream_at_end=bool(data.get("stream_at_end", True)),
        )
