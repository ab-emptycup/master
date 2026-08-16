from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from master.config import MasterConfig, ProjectConfig
from master.core.models import (
    Notification,
    NotificationCategory,
    PendingInputStatus,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
    WorkerArtifact,
    WorkerArtifactStatus,
)
from master.harness.repository import RepositoryInspector
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import Task, TaskState

STATUS_SCHEMA_VERSION = 1
WORKER_STALE_SECONDS = 30.0
NONTERMINAL_TASK_LIMIT = 20
TERMINAL_TASK_LIMIT = 10
WORKER_LIMIT = 20
PENDING_LIMIT = 20
EVENT_LIMIT = 30
EVENT_MESSAGE_LIMIT = 500
TAIL_LINE_LIMIT = 6
TAIL_CHARACTER_LIMIT = 1000


@lru_cache(maxsize=1)
def _code_revision() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=False, timeout=2,
            cwd=Path(__file__).resolve().parent.parent.parent.parent,
        )
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


class StatusError(ValueError):
    pass


class StatusService:
    def __init__(
        self,
        config: MasterConfig,
        state: RuntimeState,
        backlogs: BacklogStore,
        events: Iterable[Notification] | Callable[[], Iterable[Notification]] = (),
        *,
        clock: Callable[[], datetime] | None = None,
        repository_inspector: RepositoryInspector | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.backlogs = backlogs
        self._events = events
        self.clock = clock or (lambda: datetime.now(UTC))
        self.repository_inspector = repository_inspector or RepositoryInspector()

    def resolve_project(self, value: str) -> ProjectConfig:
        normalized = value.casefold()
        matches = [
            project
            for project in self.config.projects
            if normalized
            in {project.name.casefold(), *(alias.casefold() for alias in project.aliases)}
        ]
        if not matches:
            raise StatusError(f"unknown project: {value}")
        if len(matches) > 1:
            names = ", ".join(sorted(project.name for project in matches))
            raise StatusError(f"ambiguous project {value}: {names}")
        return matches[0]

    def snapshot(
        self,
        *,
        project: str | None = None,
        task_id: str | None = None,
        include_internal: bool = False,
        include_sensitive: bool = True,
    ) -> dict[str, Any]:
        selected = self.resolve_project(project).name if project else None
        truncation: dict[str, int] = {}
        project_rows = [
            self._project_row(item, task_id, include_sensitive, truncation)
            for item in self.config.projects
            if selected is None or item.name == selected
        ]
        pending = self._pending_rows(selected, task_id)
        pending = self._bounded(pending, PENDING_LIMIT, "pending_inputs", truncation)
        gates = self._gate_rows(selected, task_id)
        events = self._event_rows(selected, task_id, include_internal, truncation)
        return {
            "schema_version": STATUS_SCHEMA_VERSION,
            "generated_at": self._now().isoformat(),
            "code_revision": _code_revision(),
            "runtime_version": self.state.version,
            "last_project": self.state.last_project,
            "voice": {
                "enabled": (
                    self.state.voice_enabled
                    if self.state.voice_enabled is not None
                    else self.config.voice.enabled
                ),
                "draft_status": (
                    self.state.voice_draft.status.value if self.state.voice_draft else None
                ),
            },
            "projects": project_rows,
            "pending_inputs": pending,
            "repository_gates": gates,
            "recent_events": events,
            "truncation": dict(sorted(truncation.items())),
        }

    def select(self, kind: str = "all", target: str | None = None) -> dict[str, Any]:
        if kind == "all":
            return self.snapshot()
        if kind == "project":
            if not target:
                raise StatusError("project status requires a project")
            return self.snapshot(project=target)
        if kind == "task":
            if not target:
                raise StatusError("task status requires a task id")
            matches = self._task_matches(target)
            if not matches:
                raise StatusError(f"unknown task: {target}")
            if len(matches) > 1:
                projects = ", ".join(project.name for project, _ in matches)
                raise StatusError(f"ambiguous task {target}: {projects}")
            return self.snapshot(project=matches[0][0].name, task_id=target)
        if kind == "manager":
            if not target:
                raise StatusError("manager status requires a project")
            snapshot = self.snapshot(project=target)
            row = snapshot["projects"][0]
            return {
                "schema_version": STATUS_SCHEMA_VERSION,
                "generated_at": snapshot["generated_at"],
                "project": row["name"],
                "manager": row["manager"],
            }
        if kind == "worker":
            if not target:
                raise StatusError("worker status requires a worker id")
            matches: list[tuple[str, dict[str, Any]]] = []
            for artifact in self.state.worker_artifacts.values():
                if target in {artifact.id, artifact.session_record_id}:
                    matches.append((artifact.project, self._worker_row(artifact, True, {})))
            if not matches:
                session = self.state.sessions.get(target)
                if session is not None and session.role is SessionRole.WORKER:
                    matches.append(
                        (session.project, self._session_worker_row(session, True, {}))
                    )
            if not matches:
                raise StatusError(f"unknown worker: {target}")
            if len(matches) > 1:
                raise StatusError(f"ambiguous worker: {target}")
            project_name, worker = matches[0]
            return {
                "schema_version": STATUS_SCHEMA_VERSION,
                "generated_at": self._now().isoformat(),
                "project": project_name,
                "worker": worker,
            }
        raise StatusError(f"unknown status selector: {kind}")

    def _project_row(
        self,
        project: ProjectConfig,
        task_id: str | None,
        include_sensitive: bool,
        truncation: dict[str, int],
    ) -> dict[str, Any]:
        tasks = self.backlogs.for_project(project.name).load()
        if task_id:
            tasks = [task for task in tasks if task.id == task_id]
        held = {
            reference.task_id
            for gate in self.state.repository_gates.values()
            if gate.status.value != "released"
            for reference in gate.task_refs
            if reference.project == project.name
        }
        active_ids = set(self.state.active_tasks.get(project.name, ()))
        waiting_ids = set(self.state.waiting_tasks.get(project.name, ()))
        groups = {
            "queued": [
                task for task in tasks if task.state is TaskState.QUEUED and task.id not in held
            ],
            "held": [task for task in tasks if task.state is TaskState.QUEUED and task.id in held],
            "active": [
                task
                for task in tasks
                if task.state is TaskState.STARTED
                and task.id in active_ids
                and task.id not in waiting_ids
            ],
            "waiting": [
                task
                for task in tasks
                if task.state is TaskState.STARTED and task.id in waiting_ids
            ],
            "completed": [task for task in tasks if task.state is TaskState.DONE],
            "failed_cancelled": [
                task
                for task in tasks
                if task.state in {TaskState.FAILED, TaskState.CANCELLED}
            ],
        }
        task_rows: dict[str, list[dict[str, Any]]] = {}
        for group, values in groups.items():
            terminal = group in {"completed", "failed_cancelled"}
            ordered = sorted(
                values,
                key=(
                    (lambda item: (item.updated_at, item.id))
                    if terminal
                    else (lambda item: (-item.priority, item.created_at, item.id))
                ),
                reverse=terminal,
            )
            limit = TERMINAL_TASK_LIMIT if terminal else NONTERMINAL_TASK_LIMIT
            task_rows[group] = self._bounded(
                [self._task_row(project.name, task, held) for task in ordered],
                limit,
                f"projects.{project.name}.tasks.{group}",
                truncation,
            )
        manager_sessions = sorted(
            (
                session
                for session in self.state.sessions.values()
                if session.project == project.name and session.role is SessionRole.MANAGER
            ),
            key=lambda session: (session.started_at, session.id),
            reverse=True,
        )
        manager_session = manager_sessions[0] if manager_sessions else None
        activity = self.state.manager_activity.get(project.name)
        task_phases = activity.task_phases if activity else {}
        if task_id:
            task_phases = (
                {task_id: task_phases[task_id]} if task_id in task_phases else {}
            )
        manager = {
            "phase": activity.phase.value if activity else "idle",
            "current_task_id": (
                activity.current_task_id
                if activity and (task_id is None or activity.current_task_id == task_id)
                else None
            ),
            "planned_workers": activity.planned_workers if activity else 0,
            "task_phases": task_phases,
            "updated_at": activity.updated_at if activity else None,
            "session": self._session_row(manager_session, include_sensitive),
        }
        workers = self._worker_rows(project.name, task_id, include_sensitive, truncation)
        return {
            "name": project.name,
            "aliases": list(project.aliases),
            "path": str(project.path),
            "repository": self._repository_row(project.path),
            "manager": manager,
            "task_counts": {
                "queued": len(groups["queued"]),
                "held": len(groups["held"]),
                "active": len(groups["active"]),
                "waiting": len(groups["waiting"]),
                "completed": len(groups["completed"]),
                "failed": sum(task.state is TaskState.FAILED for task in tasks),
                "cancelled": sum(task.state is TaskState.CANCELLED for task in tasks),
                "total": len(tasks),
            },
            "tasks": task_rows,
            "workers": workers,
        }

    def _repository_row(self, path: Path) -> dict[str, Any]:
        try:
            inspection = self.repository_inspector.inspect_sync(path)
            head_reader = getattr(self.repository_inspector, "head", None)
            branch, head = head_reader(path) if head_reader is not None else (None, None)
            return {
                "branch": branch,
                "head": head,
                "dirty": inspection.dirty,
                "checkout_id": inspection.identity.checkout_id,
                "error": None,
            }
        except (OSError, RuntimeError, ValueError) as exc:
            return {
                "branch": None,
                "head": None,
                "dirty": None,
                "checkout_id": str(path.resolve()),
                "error": str(exc),
            }

    def _task_row(self, project: str, task: Task, held: set[str]) -> dict[str, Any]:
        activity = self.state.manager_activity.get(project)
        phase = activity.task_phases.get(task.id, {}).get("phase") if activity else None
        return {
            "id": task.id,
            "title": task.title,
            "state": task.state.value,
            "held": task.id in held,
            "activity": phase,
            "priority": task.priority,
            "blockers": list(task.blockers),
            "updated_at": task.updated_at,
        }

    def _worker_rows(
        self,
        project: str,
        task_id: str | None,
        include_sensitive: bool,
        truncation: dict[str, int],
    ) -> list[dict[str, Any]]:
        artifacts = [
            artifact
            for artifact in self.state.worker_artifacts.values()
            if artifact.project == project
            and (task_id is None or artifact.task_id == task_id)
            and artifact.status not in {WorkerArtifactStatus.CLEANED, WorkerArtifactStatus.LOST}
        ]
        rows = [self._worker_row(artifact, include_sensitive, truncation) for artifact in artifacts]
        artifact_sessions = {
            artifact.session_record_id for artifact in artifacts if artifact.session_record_id
        }
        rows.extend(
            self._session_worker_row(session, include_sensitive, truncation)
            for session in self.state.sessions.values()
            if session.project == project
            and session.role is SessionRole.WORKER
            and session.id not in artifact_sessions
            and (task_id is None or session.task_id == task_id)
            and session.status not in {SessionStatus.STOPPED, SessionStatus.FAILED}
        )
        rows.sort(key=lambda row: (str(row.get("updated_at") or ""), row["id"]), reverse=True)
        return self._bounded(rows, WORKER_LIMIT, f"projects.{project}.workers", truncation)

    def _worker_row(
        self,
        artifact: WorkerArtifact,
        include_sensitive: bool,
        truncation: dict[str, int],
    ) -> dict[str, Any]:
        session = self.state.sessions.get(artifact.session_record_id or "")
        row = self._worker_common(
            artifact.session_record_id or artifact.id,
            artifact.task_id,
            artifact.assignment,
            session,
            truncation,
        )
        row.update(
            {
                "artifact_id": artifact.id,
                "artifact_status": artifact.status.value,
                "branch": artifact.branch,
                "base_revision": artifact.current_base_sha,
                "worker_revision": artifact.head_sha,
                "stale_revision": bool(
                    artifact.head_sha and artifact.head_sha == artifact.current_base_sha
                ),
                "error": artifact.error,
                "updated_at": max(
                    artifact.updated_at,
                    session.last_activity_at if session else artifact.updated_at,
                ),
            }
        )
        if include_sensitive:
            row["worktree"] = artifact.worktree_path
        return row

    def _session_worker_row(
        self,
        session: SessionRecord,
        include_sensitive: bool,
        truncation: dict[str, int],
    ) -> dict[str, Any]:
        row = self._worker_common(
            session.id,
            session.task_id,
            session.assignment or "",
            session,
            truncation,
        )
        row.update(
            {
                "artifact_id": session.artifact_id,
                "artifact_status": None,
                "branch": session.branch,
                "base_revision": session.base_sha,
                "worker_revision": None,
                "stale_revision": None,
                "error": None,
                "updated_at": session.last_activity_at,
            }
        )
        if include_sensitive:
            row["worktree"] = session.cwd
        return row

    def _worker_common(
        self,
        worker_id: str,
        task_id: str | None,
        assignment: str,
        session: SessionRecord | None,
        truncation: dict[str, int],
    ) -> dict[str, Any]:
        tail = self._tail(session.session_tail if session else "", worker_id, truncation)
        row: dict[str, Any] = {
            "id": worker_id,
            "task_id": task_id,
            "assignment": assignment,
            "session_status": session.status.value if session else "unavailable",
            "latest_context_tokens": session.latest_context_tokens if session else 0,
            "last_activity_at": session.last_activity_at if session else None,
            "stale_activity": self._stale(session.last_activity_at) if session else None,
            "stale": self._stale(session.last_activity_at) if session else None,
            "session_tail": tail,
        }
        return row

    def _session_row(
        self, session: SessionRecord | None, include_sensitive: bool
    ) -> dict[str, Any] | None:
        if session is None:
            return None
        row: dict[str, Any] = {
            "id": session.id,
            "status": session.status.value,
            "last_activity_at": session.last_activity_at,
        }
        if include_sensitive:
            row.update({"url": session.url, "port": session.port, "session_id": session.session_id})
        return row

    def _pending_rows(self, project: str | None, task_id: str | None) -> list[dict[str, Any]]:
        rows = []
        for pending in self.state.pending_inputs.values():
            if pending.status not in {PendingInputStatus.OPEN, PendingInputStatus.RESOLVING}:
                continue
            refs = [reference.to_dict() for reference in pending.task_refs]
            if project and pending.project != project and not any(
                reference["project"] == project for reference in refs
            ):
                continue
            if task_id and not any(reference["task_id"] == task_id for reference in refs):
                continue
            rows.append(
                {
                    "id": pending.id,
                    "kind": pending.kind.value,
                    "status": pending.status.value,
                    "prompt": pending.prompt,
                    "options": list(pending.options),
                    "project": pending.project,
                    "task_refs": refs,
                    "revision": pending.revision,
                    "last_error": pending.last_error,
                    "updated_at": pending.updated_at,
                }
            )
        return sorted(rows, key=lambda row: (row["updated_at"], row["id"]), reverse=True)

    def _gate_rows(self, project: str | None, task_id: str | None) -> list[dict[str, Any]]:
        rows = []
        for gate in self.state.repository_gates.values():
            if gate.status.value == "released":
                continue
            refs = [reference.to_dict() for reference in gate.task_refs]
            if project and not any(reference["project"] == project for reference in refs):
                continue
            if task_id and not any(reference["task_id"] == task_id for reference in refs):
                continue
            rows.append(
                {
                    "id": gate.id,
                    "status": gate.status.value,
                    "root_path": gate.root_path,
                    "task_refs": refs,
                    "pending_input_id": gate.pending_input_id,
                    "action_id": gate.action_id,
                    "last_error": gate.last_error,
                    "updated_at": gate.updated_at,
                }
            )
        return sorted(rows, key=lambda row: (row["updated_at"], row["id"]), reverse=True)

    def _event_rows(
        self,
        project: str | None,
        task_id: str | None,
        include_internal: bool,
        truncation: dict[str, int],
    ) -> list[dict[str, Any]]:
        source = self._events() if callable(self._events) else self._events
        rows = []
        for event in source:
            if not include_internal and event.category is NotificationCategory.INTERNAL_DIAGNOSTIC:
                continue
            if project and event.project != project:
                continue
            if task_id and event.task_id != task_id:
                continue
            message = event.message
            if len(message) > EVENT_MESSAGE_LIMIT:
                truncation["recent_events.messages"] = (
                    truncation.get("recent_events.messages", 0) + len(message) - EVENT_MESSAGE_LIMIT
                )
                message = message[:EVENT_MESSAGE_LIMIT]
            rows.append(
                {
                    "id": event.id,
                    "project": event.project,
                    "category": event.category.value,
                    "level": event.level.value,
                    "task_id": event.task_id,
                    "worker_id": event.worker_id,
                    "message": message,
                    "created_at": event.created_at,
                }
            )
        rows.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
        return self._bounded(rows, EVENT_LIMIT, "recent_events", truncation)

    def _tail(self, value: str, worker_id: str, truncation: dict[str, int]) -> str:
        lines = [line for line in value.splitlines() if line.strip()]
        omitted = max(0, len(lines) - TAIL_LINE_LIMIT)
        if omitted:
            truncation[f"workers.{worker_id}.tail_lines"] = omitted
        tail = "\n".join(lines[-TAIL_LINE_LIMIT:])
        if len(tail) > TAIL_CHARACTER_LIMIT:
            truncation[f"workers.{worker_id}.tail_characters"] = len(tail) - TAIL_CHARACTER_LIMIT
            tail = tail[-TAIL_CHARACTER_LIMIT:]
        return tail

    def _stale(self, timestamp: str) -> bool:
        try:
            observed = datetime.fromisoformat(timestamp)
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=UTC)
            return (self._now() - observed).total_seconds() >= WORKER_STALE_SECONDS
        except ValueError:
            return False

    def _task_matches(self, task_id: str) -> list[tuple[ProjectConfig, Task]]:
        matches = []
        for project in self.config.projects:
            matches.extend(
                (project, task)
                for task in self.backlogs.for_project(project.name).load()
                if task.id == task_id
            )
        return matches

    def _now(self) -> datetime:
        value = self.clock()
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    @staticmethod
    def _bounded(
        rows: list[dict[str, Any]],
        limit: int,
        key: str,
        truncation: dict[str, int],
    ) -> list[dict[str, Any]]:
        if len(rows) > limit:
            truncation[key] = len(rows) - limit
        return rows[:limit]


def format_status(data: dict[str, Any]) -> str:
    if "worker" in data:
        worker = data["worker"]
        return (
            f"worker {worker['id']} ({data['project']}): {worker['session_status']}; "
            f"task {worker.get('task_id') or '-'}; {worker.get('assignment') or 'no assignment'}"
        )
    if "manager" in data:
        manager = data["manager"]
        return (
            f"manager {data['project']}: {manager['phase']}; "
            f"task {manager.get('current_task_id') or '-'}; "
            f"workers {manager.get('planned_workers', 0)}"
        )
    lines = []
    for project in data.get("projects", []):
        counts = project["task_counts"]
        manager = project["manager"]
        lines.append(
            f"{project['name']}: manager {manager['phase']}; "
            f"queued {counts['queued']}, active {counts['active']}, "
            f"done {counts['completed']}, failed {counts['failed']}, held {counts['held']}; "
            f"workers {len(project['workers'])}"
        )
        for group in ("held", "active", "waiting", "queued", "failed_cancelled", "completed"):
            for task in project["tasks"][group]:
                detail = task.get("activity") or task["state"]
                lines.append(f"  {task['id']} [{detail}] {task['title']}")
    if data.get("pending_inputs"):
        lines.append(f"pending inputs: {len(data['pending_inputs'])}")
    if data.get("repository_gates"):
        lines.append(f"repository gates: {len(data['repository_gates'])}")
    return "\n".join(lines) or "no matching status"
