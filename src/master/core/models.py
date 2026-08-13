from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class NotificationLevel(StrEnum):
    INFO = "info"
    DECISION = "decision"
    WARNING = "warning"
    INPUT = "input"
    ERROR = "error"


class SessionRole(StrEnum):
    MANAGER = "manager"
    WORKER = "worker"


class SessionStatus(StrEnum):
    STARTING = "starting"
    IDLE = "idle"
    BUSY = "busy"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(slots=True)
class Notification:
    project: str
    message: str
    level: NotificationLevel = NotificationLevel.INFO
    needs_input: bool = False
    id: str = field(default_factory=lambda: uuid4().hex)
    created_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["level"] = self.level.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Notification:
        return cls(
            id=str(data["id"]),
            project=str(data["project"]),
            message=str(data["message"]),
            level=NotificationLevel(data.get("level", "info")),
            needs_input=bool(data.get("needs_input", False)),
            created_at=str(data["created_at"]),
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
            started_at=str(data.get("started_at", now_iso())),
        )


@dataclass(slots=True)
class RuntimeState:
    sessions: dict[str, SessionRecord] = field(default_factory=dict)
    pending_inputs: list[Notification] = field(default_factory=list)
    last_project: str | None = None
    active_tasks: dict[str, str] = field(default_factory=dict)
    waiting_tasks: dict[str, str] = field(default_factory=dict)
    ambiguous_inputs: list[str] = field(default_factory=list)
    processed_inputs: list[str] = field(default_factory=list)
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "sessions": {key: value.to_dict() for key, value in self.sessions.items()},
            "pending_inputs": [item.to_dict() for item in self.pending_inputs],
            "last_project": self.last_project,
            "active_tasks": self.active_tasks,
            "waiting_tasks": self.waiting_tasks,
            "ambiguous_inputs": self.ambiguous_inputs,
            "processed_inputs": self.processed_inputs[-1000:],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuntimeState:
        return cls(
            version=int(data.get("version", 1)),
            sessions={
                key: SessionRecord.from_dict(value)
                for key, value in data.get("sessions", {}).items()
            },
            pending_inputs=[
                Notification.from_dict(item) for item in data.get("pending_inputs", [])
            ],
            last_project=data.get("last_project"),
            active_tasks={
                str(project): str(task_id)
                for project, task_id in data.get("active_tasks", {}).items()
            },
            waiting_tasks={
                str(project): str(task_id)
                for project, task_id in data.get("waiting_tasks", {}).items()
            },
            ambiguous_inputs=[str(text) for text in data.get("ambiguous_inputs", [])],
            processed_inputs=[str(item) for item in data.get("processed_inputs", [])],
        )
