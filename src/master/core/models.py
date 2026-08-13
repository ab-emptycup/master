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
    MASTER = "master"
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
    context_id: str | None = None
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
            context_id=data.get("context_id"),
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
    active_tasks: dict[str, list[str]] = field(default_factory=dict)
    waiting_tasks: dict[str, list[str]] = field(default_factory=dict)
    parallel_tasks: dict[str, list[str]] = field(default_factory=dict)
    ambiguous_inputs: list[str] = field(default_factory=list)
    processed_inputs: list[str] = field(default_factory=list)
    pending_route: str | None = None
    routing_receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    completed_route_actions: dict[str, list[int]] = field(default_factory=dict)
    version: int = 3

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "sessions": {key: value.to_dict() for key, value in self.sessions.items()},
            "pending_inputs": [item.to_dict() for item in self.pending_inputs],
            "last_project": self.last_project,
            "active_tasks": self.active_tasks,
            "waiting_tasks": self.waiting_tasks,
            "parallel_tasks": self.parallel_tasks,
            "ambiguous_inputs": self.ambiguous_inputs,
            "processed_inputs": self.processed_inputs[-1000:],
            "pending_route": self.pending_route,
            "routing_receipts": self.routing_receipts,
            "completed_route_actions": self.completed_route_actions,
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

        return cls(
            version=3,
            sessions={
                key: SessionRecord.from_dict(value)
                for key, value in data.get("sessions", {}).items()
            },
            pending_inputs=[
                Notification.from_dict(item) for item in data.get("pending_inputs", [])
            ],
            last_project=data.get("last_project"),
            active_tasks=task_lists("active_tasks"),
            waiting_tasks=task_lists("waiting_tasks"),
            parallel_tasks=task_lists("parallel_tasks"),
            ambiguous_inputs=[str(text) for text in data.get("ambiguous_inputs", [])],
            processed_inputs=[str(item) for item in data.get("processed_inputs", [])],
            pending_route=data.get("pending_route"),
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
        )
