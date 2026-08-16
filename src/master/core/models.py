from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4

RUNTIME_STATE_VERSION = 8
NOTIFICATION_SCHEMA_VERSION = 2
JOURNAL_RETENTION = 1000


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _optional_string(value: object) -> str | None:
    return str(value) if value is not None else None


def _string_dict(value: object) -> dict[str, Any]:
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {}


def _task_refs(value: object) -> tuple[TaskRef, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(TaskRef.from_dict(item) for item in value if isinstance(item, dict))


class NotificationLevel(StrEnum):
    INFO = "info"
    ACTIVE = "active"
    PENDING = "pending"
    SUCCESS = "success"
    DECISION = "decision"
    WARNING = "warning"
    INPUT = "input"
    ERROR = "error"


class NotificationCategory(StrEnum):
    USER_INPUT = "user_input"
    MASTER_ANSWER = "master_answer"
    REQUIRED_INPUT = "required_input"
    DECISION = "decision"
    TASK_LIFECYCLE = "task_lifecycle"
    COMPLETION = "completion"
    FAILURE = "failure"
    WORKER_PROGRESS = "worker_progress"
    REPOSITORY_STATE = "repository_state"
    RECOVERY = "recovery"
    SYSTEM_LIFECYCLE = "system_lifecycle"
    INTERNAL_DIAGNOSTIC = "internal_diagnostic"


class SessionRole(StrEnum):
    MASTER = "master"
    MANAGER = "manager"
    PLANNER = "planner"
    WORKER = "worker"
    REVIEWER = "reviewer"
    INTEGRATOR = "integrator"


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


class InputStatus(StrEnum):
    RECEIVED = "received"
    ROUTING = "routing"
    REPAIRING = "repairing"
    WAITING_RETRY = "waiting_retry"
    ROUTED = "routed"
    FAILED = "failed"


class PlanningStatus(StrEnum):
    PENDING = "pending"
    PLANNING = "planning"
    READY = "ready"
    FAILED = "failed"


class VoiceDraftStatus(StrEnum):
    LISTENING = "listening"
    PAUSED = "paused"


class RepositoryGateStatus(StrEnum):
    AWAITING_DECISION = "awaiting_decision"
    HELD = "held"
    ACTION_RUNNING = "action_running"
    BLOCKED = "blocked"
    RELEASED = "released"


class PendingInputKind(StrEnum):
    TASK_QUESTION = "task_question"
    ROUTE_CLARIFICATION = "route_clarification"
    REPOSITORY_GATE = "repository_gate"
    STASH_RESTORE = "stash_restore"
    RESTART = "restart"
    CONTROL_CONFIRMATION = "control_confirmation"


class PendingInputStatus(StrEnum):
    OPEN = "open"
    RESOLVING = "resolving"
    RESOLVED = "resolved"


class RepositoryActionKind(StrEnum):
    COMMIT_DIRTY = "commit_dirty"
    STASH = "stash"
    RESTORE_STASH = "restore_stash"
    REBASE = "rebase"
    INTEGRATE = "integrate"
    CLEANUP = "cleanup"


class RepositoryActionStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_MANAGER = "waiting_manager"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"


class StashSetStatus(StrEnum):
    STASHING = "stashing"
    STASHED = "stashed"
    PARTIAL = "partial"
    AWAITING_RESTORE = "awaiting_restore"
    RESTORING = "restoring"
    RESTORED = "restored"
    KEPT = "kept"
    CONFLICTED = "conflicted"


class WorkerArtifactStatus(StrEnum):
    ACTIVE = "active"
    AWAITING_REVIEW = "awaiting_review"
    REBASING = "rebasing"
    CONFLICTED = "conflicted"
    INTEGRATED = "integrated"
    RETAINED = "retained"
    CLEANING = "cleaning"
    CLEANED = "cleaned"
    LOST = "lost"


class ManagerPhase(StrEnum):
    IDLE = "idle"
    PROCESSING_INPUT = "processing_input"
    PLANNING = "planning"
    WORKING = "working"
    REVIEWING = "reviewing"
    INTEGRATING = "integrating"
    WAITING_INPUT = "waiting_input"
    CLEANING = "cleaning"
    BLOCKED = "blocked"


class RestartStatus(StrEnum):
    AWAITING_DECISION = "awaiting_decision"
    WAITING_FOR_IDLE = "waiting_for_idle"
    RESTARTING = "restarting"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class TaskRef:
    project: str
    task_id: str

    def to_dict(self) -> dict[str, str]:
        return {"project": self.project, "task_id": self.task_id}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskRef:
        return cls(project=str(data["project"]), task_id=str(data["task_id"]))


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
    base_ref: str | None = None
    base_sha: str | None = None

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
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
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
            error=_optional_string(data.get("error")),
            attempts=max(0, int(data.get("attempts", 0))),
            retry_at=_optional_string(data.get("retry_at")),
            updated_at=str(data.get("updated_at", now_iso())),
            base_ref=_optional_string(data.get("base_ref")),
            base_sha=_optional_string(data.get("base_sha")),
        )


_TASK_EVENT = re.compile(
    r"^(?:queued|planning|planned|planning attempt|preempted|task |all workers failed|"
    r"feedback received)\b"
)


def classify_legacy_notification(
    *,
    project: str,
    message: str,
    level: NotificationLevel,
    needs_input: bool,
    input_source: InputSource | None,
    use_theme_foreground: bool,
) -> NotificationCategory:
    lowered = message.casefold()
    if input_source is not None:
        return NotificationCategory.USER_INPUT
    if needs_input or level is NotificationLevel.INPUT:
        return NotificationCategory.REQUIRED_INPUT
    if use_theme_foreground:
        return NotificationCategory.MASTER_ANSWER
    if level is NotificationLevel.DECISION:
        return NotificationCategory.DECISION
    if lowered.startswith("worker:") or " feedback items to workers " in lowered:
        return NotificationCategory.WORKER_PROGRESS
    if lowered.startswith(("recovered ", "reconnected ")):
        return NotificationCategory.RECOVERY
    if lowered.startswith(("worktree ", "stashed ")):
        return NotificationCategory.REPOSITORY_STATE
    if lowered.startswith(("orchestrator ", "source changed", "manager started")):
        return NotificationCategory.SYSTEM_LIFECYCLE
    if _TASK_EVENT.match(message):
        if lowered.startswith(("task ", "all workers failed")):
            return NotificationCategory.FAILURE
        return NotificationCategory.TASK_LIFECYCLE
    if level is NotificationLevel.ERROR:
        return NotificationCategory.FAILURE
    if level is NotificationLevel.SUCCESS:
        return NotificationCategory.COMPLETION
    if project == "master":
        return NotificationCategory.MASTER_ANSWER
    return NotificationCategory.INTERNAL_DIAGNOSTIC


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
    category: NotificationCategory | None = None
    task_id: str | None = None
    worker_id: str | None = None
    pending_id: str | None = None
    pending_revision: int | None = None
    supersedes_notification_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    schema_version: int = NOTIFICATION_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.level, NotificationLevel):
            self.level = NotificationLevel(self.level)
        if self.input_source is not None and not isinstance(self.input_source, InputSource):
            self.input_source = InputSource(self.input_source)
        if not isinstance(self.category, NotificationCategory):
            try:
                self.category = NotificationCategory(self.category) if self.category else None
            except ValueError:
                self.category = NotificationCategory.INTERNAL_DIAGNOSTIC
        if self.category is None:
            self.category = classify_legacy_notification(
                project=self.project,
                message=self.message,
                level=self.level,
                needs_input=self.needs_input,
                input_source=self.input_source,
                use_theme_foreground=self.use_theme_foreground,
            )
        if self.task_id is None and self.context_id and self.context_id != "master-route":
            self.task_id = self.context_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": NOTIFICATION_SCHEMA_VERSION,
            "id": self.id,
            "project": self.project,
            "message": self.message,
            "level": self.level.value,
            "needs_input": self.needs_input,
            "context_id": self.context_id,
            "created_at": self.created_at,
            "use_theme_foreground": self.use_theme_foreground,
            "input_source": self.input_source.value if self.input_source is not None else None,
            "category": self.category.value,
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "pending_id": self.pending_id,
            "pending_revision": self.pending_revision,
            "supersedes_notification_id": self.supersedes_notification_id,
            "data": self.data,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Notification:
        return cls(
            id=str(data["id"]),
            project=str(data["project"]),
            message=str(data["message"]),
            level=NotificationLevel(data.get("level", "info")),
            needs_input=bool(data.get("needs_input", False)),
            context_id=_optional_string(data.get("context_id")),
            created_at=str(data["created_at"]),
            use_theme_foreground=bool(data.get("use_theme_foreground", False)),
            input_source=InputSource(data["input_source"]) if data.get("input_source") else None,
            category=data.get("category"),
            task_id=_optional_string(data.get("task_id")),
            worker_id=_optional_string(data.get("worker_id")),
            pending_id=_optional_string(data.get("pending_id")),
            pending_revision=(
                max(1, int(data["pending_revision"]))
                if data.get("pending_revision") is not None
                else None
            ),
            supersedes_notification_id=_optional_string(data.get("supersedes_notification_id")),
            data=_string_dict(data.get("data")),
            schema_version=NOTIFICATION_SCHEMA_VERSION,
        )


@dataclass(frozen=True, slots=True)
class ReplyReference:
    notification_id: str
    project: str
    message: str
    task_id: str | None
    worker_id: str | None
    author: str | None
    context_id: str | None
    category: str
    level: str
    created_at: str
    data: dict[str, Any]

    @classmethod
    def from_notification(cls, notification: Notification) -> ReplyReference:
        return cls(
            notification_id=notification.id,
            project=notification.project,
            message=notification.message,
            task_id=notification.task_id,
            worker_id=notification.worker_id,
            author=_optional_string(notification.data.get("author")),
            context_id=notification.context_id,
            category=notification.category.value,
            level=notification.level.value,
            created_at=notification.created_at,
            data={
                key: value for key, value in notification.data.items() if key != "reply_reference"
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class PendingInput:
    id: str
    kind: PendingInputKind
    status: PendingInputStatus
    prompt: str
    options: tuple[dict[str, str], ...] = ()
    allows_free_text: bool = True
    project: str | None = None
    task_refs: tuple[TaskRef, ...] = ()
    checkout_id: str | None = None
    context_id: str | None = None
    current_task_ref: TaskRef | None = None
    original_request: str | None = None
    input_source: str | None = None
    notification_id: str | None = None
    revision: int = 1
    claimed_response: str | None = None
    resolution_effect_id: str | None = None
    last_error: str | None = None
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    expires_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["kind"] = self.kind.value
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingInput:
        current = data.get("current_task_ref")
        return cls(
            id=str(data["id"]),
            kind=PendingInputKind(data["kind"]),
            status=PendingInputStatus(data.get("status", PendingInputStatus.OPEN.value)),
            prompt=str(data.get("prompt", "")),
            options=tuple(
                {str(key): str(value) for key, value in row.items()}
                for row in data.get("options", [])
                if isinstance(row, dict)
            ),
            allows_free_text=bool(data.get("allows_free_text", True)),
            project=_optional_string(data.get("project")),
            task_refs=_task_refs(data.get("task_refs")),
            checkout_id=_optional_string(data.get("checkout_id")),
            context_id=_optional_string(data.get("context_id")),
            current_task_ref=(TaskRef.from_dict(current) if isinstance(current, dict) else None),
            original_request=_optional_string(data.get("original_request")),
            input_source=_optional_string(data.get("input_source")),
            notification_id=_optional_string(data.get("notification_id")),
            revision=max(1, int(data.get("revision", 1))),
            claimed_response=_optional_string(data.get("claimed_response")),
            resolution_effect_id=_optional_string(data.get("resolution_effect_id")),
            last_error=_optional_string(data.get("last_error")),
            created_at=str(data.get("created_at", now_iso())),
            updated_at=str(data.get("updated_at", now_iso())),
            expires_at=_optional_string(data.get("expires_at")),
        )

    @classmethod
    def from_notification(
        cls, notification: Notification, existing: PendingInput | None = None
    ) -> PendingInput:
        pending_id = notification.pending_id or notification.id
        revision = notification.pending_revision or (existing.revision if existing else 1)
        task_ref = (
            TaskRef(notification.project, notification.task_id or notification.context_id)
            if notification.project != "master"
            and (notification.task_id or notification.context_id)
            else None
        )
        kind = (
            PendingInputKind.ROUTE_CLARIFICATION
            if notification.context_id == "master-route"
            else PendingInputKind.TASK_QUESTION
        )
        return cls(
            id=pending_id,
            kind=existing.kind if existing else kind,
            status=(
                existing.status
                if existing is not None and revision <= existing.revision
                else PendingInputStatus.OPEN
            ),
            prompt=notification.message,
            options=existing.options if existing else (),
            allows_free_text=existing.allows_free_text if existing else True,
            project=notification.project,
            task_refs=(task_ref,) if task_ref else (),
            checkout_id=existing.checkout_id if existing else None,
            context_id=notification.context_id,
            current_task_ref=existing.current_task_ref if existing else task_ref,
            original_request=existing.original_request if existing else None,
            input_source=existing.input_source if existing else None,
            notification_id=notification.id,
            revision=revision,
            claimed_response=existing.claimed_response if existing else None,
            resolution_effect_id=existing.resolution_effect_id if existing else None,
            last_error=existing.last_error if existing else None,
            created_at=existing.created_at if existing else notification.created_at,
            updated_at=notification.created_at,
            expires_at=existing.expires_at if existing else None,
        )

    def to_notification(self) -> Notification:
        task_id = self.current_task_ref.task_id if self.current_task_ref else None
        return Notification(
            project=self.project or "master",
            message=self.prompt,
            level=NotificationLevel.INPUT,
            needs_input=True,
            context_id=self.context_id,
            id=self.notification_id or uuid4().hex,
            created_at=self.updated_at,
            category=NotificationCategory.REQUIRED_INPUT,
            task_id=task_id,
            pending_id=self.id,
            pending_revision=self.revision,
        )


@dataclass(slots=True)
class InputRecord:
    id: str
    source: str
    text: str
    status: InputStatus
    attempts: int = 0
    decision_receipt: dict[str, Any] | None = None
    route_effects: tuple[dict[str, Any], ...] = ()
    answer_notification_id: str | None = None
    pending_input_id: str | None = None
    error_kind: str | None = None
    error: str | None = None
    retry_at: str | None = None
    reply_reference: dict[str, Any] | None = None
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InputRecord:
        receipt = data.get("decision_receipt")
        return cls(
            id=str(data["id"]),
            source=str(data.get("source", InputSource.INBOX.value)),
            text=str(data.get("text", "")),
            status=InputStatus(data.get("status", InputStatus.RECEIVED.value)),
            attempts=max(0, int(data.get("attempts", 0))),
            decision_receipt=_string_dict(receipt) if isinstance(receipt, dict) else None,
            route_effects=tuple(
                _string_dict(item)
                for item in data.get("route_effects", [])
                if isinstance(item, dict)
            ),
            answer_notification_id=_optional_string(data.get("answer_notification_id")),
            pending_input_id=_optional_string(data.get("pending_input_id")),
            error_kind=_optional_string(data.get("error_kind")),
            error=_optional_string(data.get("error")),
            retry_at=_optional_string(data.get("retry_at")),
            reply_reference=(
                _string_dict(data["reply_reference"])
                if isinstance(data.get("reply_reference"), dict)
                else None
            ),
            created_at=str(data.get("created_at", now_iso())),
            updated_at=str(data.get("updated_at", now_iso())),
        )


@dataclass(slots=True)
class RepositoryGate:
    id: str
    checkout_id: str
    lock_id: str
    root_path: str
    dirty_fingerprint: str
    status: RepositoryGateStatus
    task_refs: tuple[TaskRef, ...]
    current_task_ref: TaskRef
    pending_input_id: str | None
    action_id: str | None
    last_error: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RepositoryGate:
        return cls(
            id=str(data["id"]),
            checkout_id=str(data["checkout_id"]),
            lock_id=str(data["lock_id"]),
            root_path=str(data["root_path"]),
            dirty_fingerprint=str(data["dirty_fingerprint"]),
            status=RepositoryGateStatus(data["status"]),
            task_refs=_task_refs(data["task_refs"]),
            current_task_ref=TaskRef.from_dict(data["current_task_ref"]),
            pending_input_id=_optional_string(data.get("pending_input_id")),
            action_id=_optional_string(data.get("action_id")),
            last_error=_optional_string(data.get("last_error")),
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
        )


@dataclass(slots=True)
class RepositoryAction:
    id: str
    kind: RepositoryActionKind
    status: RepositoryActionStatus
    checkout_id: str
    participant_lock_ids: tuple[str, ...]
    owner_session_record_id: str | None
    gate_id: str | None
    task_refs: tuple[TaskRef, ...]
    payload: dict[str, Any]
    result: dict[str, Any]
    error: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["kind"] = self.kind.value
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RepositoryAction:
        return cls(
            id=str(data["id"]),
            kind=RepositoryActionKind(data["kind"]),
            status=RepositoryActionStatus(data["status"]),
            checkout_id=str(data["checkout_id"]),
            participant_lock_ids=tuple(str(item) for item in data.get("participant_lock_ids", [])),
            owner_session_record_id=_optional_string(data.get("owner_session_record_id")),
            gate_id=_optional_string(data.get("gate_id")),
            task_refs=_task_refs(data.get("task_refs")),
            payload=_string_dict(data.get("payload")),
            result=_string_dict(data.get("result")),
            error=_optional_string(data.get("error")),
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
        )


@dataclass(slots=True)
class StashEntry:
    repository_path: str
    relative_path: str
    stash_oid: str
    durable_ref: str
    pre_stash_fingerprint: str
    status: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StashEntry:
        return cls(
            repository_path=str(data["repository_path"]),
            relative_path=str(data["relative_path"]),
            stash_oid=str(data["stash_oid"]),
            durable_ref=str(data["durable_ref"]),
            pre_stash_fingerprint=str(data["pre_stash_fingerprint"]),
            status=str(data["status"]),
            error=_optional_string(data.get("error")),
        )


@dataclass(slots=True)
class StashSet:
    id: str
    gate_id: str
    checkout_id: str
    task_refs: tuple[TaskRef, ...]
    status: StashSetStatus
    entries: tuple[StashEntry, ...]
    pending_input_id: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StashSet:
        return cls(
            id=str(data["id"]),
            gate_id=str(data["gate_id"]),
            checkout_id=str(data["checkout_id"]),
            task_refs=_task_refs(data.get("task_refs")),
            status=StashSetStatus(data["status"]),
            entries=tuple(
                StashEntry.from_dict(item)
                for item in data.get("entries", [])
                if isinstance(item, dict)
            ),
            pending_input_id=_optional_string(data.get("pending_input_id")),
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
        )


@dataclass(slots=True)
class WorkerArtifact:
    id: str
    project: str
    task_id: str
    session_record_id: str | None
    checkout_id: str
    lock_id: str
    worktree_path: str
    branch: str
    base_ref: str
    original_base_sha: str
    current_base_sha: str
    head_sha: str | None
    status: WorkerArtifactStatus
    assignment: str
    error: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkerArtifact:
        return cls(
            id=str(data["id"]),
            project=str(data["project"]),
            task_id=str(data["task_id"]),
            session_record_id=_optional_string(data.get("session_record_id")),
            checkout_id=str(data["checkout_id"]),
            lock_id=str(data["lock_id"]),
            worktree_path=str(data["worktree_path"]),
            branch=str(data["branch"]),
            base_ref=str(data["base_ref"]),
            original_base_sha=str(data["original_base_sha"]),
            current_base_sha=str(data["current_base_sha"]),
            head_sha=_optional_string(data.get("head_sha")),
            status=WorkerArtifactStatus(data["status"]),
            assignment=str(data.get("assignment", "")),
            error=_optional_string(data.get("error")),
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
        )


@dataclass(slots=True)
class ManagerActivity:
    phase: ManagerPhase
    current_task_id: str | None = None
    planned_workers: int = 0
    task_phases: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_session_record_id: str | None = None
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["phase"] = self.phase.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ManagerActivity:
        return cls(
            phase=ManagerPhase(data.get("phase", ManagerPhase.IDLE.value)),
            current_task_id=_optional_string(data.get("current_task_id")),
            planned_workers=max(0, int(data.get("planned_workers", 0))),
            task_phases={
                str(key): _string_dict(value)
                for key, value in data.get("task_phases", {}).items()
                if isinstance(value, dict)
            },
            active_session_record_id=_optional_string(data.get("active_session_record_id")),
            updated_at=str(data.get("updated_at", now_iso())),
        )


@dataclass(slots=True)
class RestartRequest:
    id: str
    status: RestartStatus
    changed_paths: tuple[str, ...]
    pending_input_id: str | None
    generation_nonce: str | None
    requested_at: str
    updated_at: str
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RestartRequest:
        return cls(
            id=str(data["id"]),
            status=RestartStatus(data["status"]),
            changed_paths=tuple(str(item) for item in data.get("changed_paths", [])),
            pending_input_id=_optional_string(data.get("pending_input_id")),
            generation_nonce=_optional_string(data.get("generation_nonce")),
            requested_at=str(data["requested_at"]),
            updated_at=str(data["updated_at"]),
            error=_optional_string(data.get("error")),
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
    session_tail: str = ""
    last_activity_at: str = field(default_factory=now_iso)
    started_at: str = field(default_factory=now_iso)
    artifact_id: str | None = None
    base_ref: str | None = None
    base_sha: str | None = None
    system_prompt_version: int = 0
    tool_policy_version: int = 0
    latest_input_tokens: int = 0
    latest_output_tokens: int = 0
    latest_cache_read_tokens: int = 0
    cache_read_token_count: int = 0
    latest_cache_write_tokens: int = 0
    latest_context_tokens: int = 0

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
            session_id=_optional_string(data.get("session_id")),
            task_id=_optional_string(data.get("task_id")),
            cwd=_optional_string(data.get("cwd")),
            branch=_optional_string(data.get("branch")),
            pid=int(data["pid"]) if data.get("pid") is not None else None,
            process_identity=_optional_string(data.get("process_identity")),
            assignment=_optional_string(data.get("assignment")),
            token_count=max(0, int(data.get("token_count", 0))),
            session_tail=str(data.get("session_tail", "")),
            last_activity_at=str(data.get("last_activity_at", data.get("started_at", now_iso()))),
            started_at=str(data.get("started_at", now_iso())),
            artifact_id=_optional_string(data.get("artifact_id")),
            base_ref=_optional_string(data.get("base_ref")),
            base_sha=_optional_string(data.get("base_sha")),
            system_prompt_version=max(0, int(data.get("system_prompt_version", 0))),
            tool_policy_version=max(0, int(data.get("tool_policy_version", 0))),
            latest_input_tokens=max(0, int(data.get("latest_input_tokens", 0))),
            latest_output_tokens=max(0, int(data.get("latest_output_tokens", 0))),
            latest_cache_read_tokens=max(0, int(data.get("latest_cache_read_tokens", 0))),
            cache_read_token_count=max(
                0,
                int(data.get("cache_read_token_count", data.get("latest_cache_read_tokens", 0))),
            ),
            latest_cache_write_tokens=max(0, int(data.get("latest_cache_write_tokens", 0))),
            latest_context_tokens=max(0, int(data.get("latest_context_tokens", 0))),
        )


def _legacy_pending_inputs(
    data: dict[str, Any], route: PendingRoute | None
) -> dict[str, PendingInput]:
    result: dict[str, PendingInput] = {}
    raw = data.get("pending_inputs", {})
    if isinstance(raw, dict):
        return {
            str(key): PendingInput.from_dict(value)
            for key, value in raw.items()
            if isinstance(value, dict)
        }
    if not isinstance(raw, list):
        return result
    for item in raw:
        if not isinstance(item, dict):
            continue
        notification = Notification.from_dict(item)
        is_route = notification.context_id == "master-route" and route is not None
        is_task = notification.project != "master" and notification.context_id is not None
        if not (is_route or is_task):
            continue
        pending = PendingInput.from_notification(notification)
        if is_route and route is not None:
            pending.original_request = route.request
            pending.input_source = route.source.value
            pending.expires_at = route.expires_at
        result[pending.id] = pending
    return result


def _legacy_input_records(data: dict[str, Any]) -> dict[str, InputRecord]:
    records = {
        str(key): InputRecord.from_dict(value)
        for key, value in data.get("input_records", {}).items()
        if isinstance(value, dict)
    }
    receipts = data.get("routing_receipts", {})
    actions = data.get("completed_route_actions", {})
    processed = {str(item) for item in data.get("processed_inputs", [])}
    identifiers = processed | {str(key) for key in receipts} | {str(key) for key in actions}
    for input_id in sorted(identifiers):
        if input_id in records:
            continue
        receipt = receipts.get(input_id) if isinstance(receipts, dict) else None
        indexes = actions.get(input_id, []) if isinstance(actions, dict) else []
        route_count = len(receipt.get("routes", [])) if isinstance(receipt, dict) else 0
        all_indexes = sorted({int(index) for index in indexes} | set(range(route_count)))
        completed = {int(index) for index in indexes}
        effects = tuple(
            {
                "id": f"legacy:{input_id}:route:{index}",
                "route_index": index,
                "kind": "legacy_route",
                "status": "applied" if index in completed else "pending",
                "result_reference": None,
            }
            for index in all_indexes
        )
        records[input_id] = InputRecord(
            id=input_id,
            source=InputSource.INBOX.value,
            text="",
            status=InputStatus.ROUTED if input_id in processed else InputStatus.ROUTING,
            attempts=1 if receipt else 0,
            decision_receipt=_string_dict(receipt) if isinstance(receipt, dict) else None,
            route_effects=effects,
        )
    return records


@dataclass(slots=True)
class RuntimeState:
    sessions: dict[str, SessionRecord] = field(default_factory=dict)
    input_records: dict[str, InputRecord] = field(default_factory=dict)
    pending_inputs: dict[str, PendingInput] | list[Notification] = field(default_factory=dict)
    repository_gates: dict[str, RepositoryGate] = field(default_factory=dict)
    repository_actions: dict[str, RepositoryAction] = field(default_factory=dict)
    stash_sets: dict[str, StashSet] = field(default_factory=dict)
    worker_artifacts: dict[str, WorkerArtifact] = field(default_factory=dict)
    manager_activity: dict[str, ManagerActivity] = field(default_factory=dict)
    restart_request: RestartRequest | None = None
    stream_show_task_updates: bool | None = None
    stream_hidden_before: str | None = None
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
    version: int = RUNTIME_STATE_VERSION

    def __post_init__(self) -> None:
        if isinstance(self.pending_inputs, list):
            self.pending_inputs = {
                pending.id: pending
                for item in self.pending_inputs
                for pending in (PendingInput.from_notification(item),)
            }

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

    def sync_legacy_input_records(self) -> dict[str, InputRecord]:
        data = {
            "input_records": {key: value.to_dict() for key, value in self.input_records.items()},
            "routing_receipts": self.routing_receipts,
            "completed_route_actions": self.completed_route_actions,
            "processed_inputs": self.processed_inputs,
        }
        return _legacy_input_records(data)

    def prune_terminal_journals(self) -> None:
        pending_references = {
            reference
            for reference in (
                *(gate.pending_input_id for gate in self.repository_gates.values()),
                *(stash.pending_input_id for stash in self.stash_sets.values()),
                self.restart_request.pending_input_id if self.restart_request else None,
                *(record.pending_input_id for record in self.input_records.values()),
            )
            if reference is not None
        }
        action_references = {
            reference
            for reference in (
                *(gate.action_id for gate in self.repository_gates.values()),
                *(pending.resolution_effect_id for pending in self.pending_inputs.values()),
            )
            if reference is not None
        }

        def collect_references(value: object) -> None:
            if isinstance(value, str):
                if value in self.pending_inputs:
                    pending_references.add(value)
                if value in self.repository_actions:
                    action_references.add(value)
            elif isinstance(value, dict):
                for item in value.values():
                    collect_references(item)
            elif isinstance(value, (list, tuple, set)):
                for item in value:
                    collect_references(item)

        for record in self.input_records.values():
            collect_references(record.decision_receipt)
            for effect in record.route_effects:
                collect_references(effect.get("id"))
                collect_references(effect.get("result_reference"))

        resolved = sorted(
            (
                pending
                for pending in self.pending_inputs.values()
                if pending.status is PendingInputStatus.RESOLVED
                and pending.id not in pending_references
            ),
            key=lambda pending: (pending.updated_at, pending.id),
            reverse=True,
        )
        retained_pending = pending_references | {
            pending.id for pending in resolved[:JOURNAL_RETENTION]
        }
        self.pending_inputs = {
            key: pending
            for key, pending in self.pending_inputs.items()
            if pending.status is not PendingInputStatus.RESOLVED or key in retained_pending
        }

        terminal_actions = {
            RepositoryActionStatus.SUCCEEDED,
            RepositoryActionStatus.FAILED,
            RepositoryActionStatus.CANCELLED,
        }
        terminal = sorted(
            (
                action
                for action in self.repository_actions.values()
                if action.status in terminal_actions and action.id not in action_references
            ),
            key=lambda action: (action.updated_at, action.id),
            reverse=True,
        )
        retained_actions = action_references | {
            action.id for action in terminal[:JOURNAL_RETENTION]
        }
        self.repository_actions = {
            key: action
            for key, action in self.repository_actions.items()
            if action.status not in terminal_actions or key in retained_actions
        }

    def to_dict(self) -> dict[str, Any]:
        input_records = self.sync_legacy_input_records()
        pending_inputs = self.pending_inputs if isinstance(self.pending_inputs, dict) else {}
        return {
            "version": RUNTIME_STATE_VERSION,
            "sessions": {key: value.to_dict() for key, value in self.sessions.items()},
            "input_records": {key: value.to_dict() for key, value in input_records.items()},
            "pending_inputs": {key: value.to_dict() for key, value in pending_inputs.items()},
            "repository_gates": {
                key: value.to_dict() for key, value in self.repository_gates.items()
            },
            "repository_actions": {
                key: value.to_dict() for key, value in self.repository_actions.items()
            },
            "stash_sets": {key: value.to_dict() for key, value in self.stash_sets.items()},
            "worker_artifacts": {
                key: value.to_dict() for key, value in self.worker_artifacts.items()
            },
            "manager_activity": {
                key: value.to_dict() for key, value in self.manager_activity.items()
            },
            "restart_request": self.restart_request.to_dict() if self.restart_request else None,
            "stream_show_task_updates": self.stream_show_task_updates,
            "stream_hidden_before": self.stream_hidden_before,
            "last_project": self.last_project,
            "active_tasks": self.active_tasks,
            "waiting_tasks": self.waiting_tasks,
            "parallel_tasks": self.parallel_tasks,
            "pending_schedules": self.pending_schedules,
            "ambiguous_inputs": self.ambiguous_inputs,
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
            raw = data.get(name, {})
            if not isinstance(raw, dict):
                return result
            for project, value in raw.items():
                values = value if isinstance(value, list) else [value]
                tasks = [str(task_id) for task_id in values if str(task_id)]
                if tasks:
                    result[str(project)] = list(dict.fromkeys(tasks))
            return result

        raw_pending_route = data.get("pending_route")
        pending_route: PendingRoute | None = None
        if isinstance(raw_pending_route, dict):
            pending_route = PendingRoute.from_dict(raw_pending_route)
        elif isinstance(raw_pending_route, str) and raw_pending_route.strip():
            legacy_notifications = data.get("pending_inputs", [])
            question = "Please clarify the pending request."
            if isinstance(legacy_notifications, list):
                for item in reversed(legacy_notifications):
                    if not isinstance(item, dict):
                        continue
                    notification = Notification.from_dict(item)
                    if (
                        notification.project == "master"
                        and notification.context_id == "master-route"
                    ):
                        question = notification.message
                        break
            pending_route = PendingRoute(
                request=raw_pending_route,
                question=question,
                source=InputSource.TYPED,
                expires_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
            )

        pending_inputs = _legacy_pending_inputs(data, pending_route)
        if pending_route is None:
            route_input = next(
                (
                    item
                    for item in pending_inputs.values()
                    if item.kind is PendingInputKind.ROUTE_CLARIFICATION
                    and item.status is not PendingInputStatus.RESOLVED
                    and item.original_request
                ),
                None,
            )
            if route_input is not None:
                pending_route = PendingRoute(
                    request=route_input.original_request or "",
                    question=route_input.prompt,
                    source=InputSource(route_input.input_source or InputSource.TYPED.value),
                    expires_at=route_input.expires_at or route_input.updated_at,
                    created_at=route_input.created_at,
                )

        input_records = _legacy_input_records(data)
        processed = [
            record.id for record in input_records.values() if record.status is InputStatus.ROUTED
        ][-1000:]
        receipts = {
            record.id: record.decision_receipt
            for record in input_records.values()
            if record.decision_receipt is not None
        }
        completed = {
            record.id: sorted(
                int(effect["route_index"])
                for effect in record.route_effects
                if effect.get("status") == "applied" and "route_index" in effect
            )
            for record in input_records.values()
            if any(effect.get("status") == "applied" for effect in record.route_effects)
        }
        planning = {
            str(project): {
                str(task_id): PlanningRecord.from_dict(record)
                for task_id, record in records.items()
                if isinstance(record, dict)
            }
            for project, records in data.get("planning", {}).items()
            if isinstance(records, dict)
        }
        if int(data.get("version", 0)) < RUNTIME_STATE_VERSION:
            for records in planning.values():
                for record in records.values():
                    if record.status is PlanningStatus.READY and not record.base_sha:
                        record.status = PlanningStatus.PENDING
                        record.error = "plan requires refresh after runtime-v8 migration"

        restart = data.get("restart_request")
        return cls(
            version=RUNTIME_STATE_VERSION,
            sessions={
                str(key): SessionRecord.from_dict(value)
                for key, value in data.get("sessions", {}).items()
                if isinstance(value, dict)
            },
            input_records=input_records,
            pending_inputs=pending_inputs,
            repository_gates={
                str(key): RepositoryGate.from_dict(value)
                for key, value in data.get("repository_gates", {}).items()
                if isinstance(value, dict)
            },
            repository_actions={
                str(key): RepositoryAction.from_dict(value)
                for key, value in data.get("repository_actions", {}).items()
                if isinstance(value, dict)
            },
            stash_sets={
                str(key): StashSet.from_dict(value)
                for key, value in data.get("stash_sets", {}).items()
                if isinstance(value, dict)
            },
            worker_artifacts={
                str(key): WorkerArtifact.from_dict(value)
                for key, value in data.get("worker_artifacts", {}).items()
                if isinstance(value, dict)
            },
            manager_activity={
                str(key): ManagerActivity.from_dict(value)
                for key, value in data.get("manager_activity", {}).items()
                if isinstance(value, dict)
            },
            restart_request=RestartRequest.from_dict(restart)
            if isinstance(restart, dict)
            else None,
            stream_show_task_updates=(
                bool(data["stream_show_task_updates"])
                if data.get("stream_show_task_updates") is not None
                else None
            ),
            stream_hidden_before=_optional_string(data.get("stream_hidden_before")),
            last_project=_optional_string(data.get("last_project")),
            active_tasks=task_lists("active_tasks"),
            waiting_tasks=task_lists("waiting_tasks"),
            parallel_tasks=task_lists("parallel_tasks"),
            pending_schedules=task_lists("pending_schedules"),
            ambiguous_inputs=[str(text) for text in data.get("ambiguous_inputs", [])],
            processed_inputs=processed,
            pending_route=pending_route,
            routing_receipts=receipts,
            completed_route_actions=completed,
            planning=planning,
            pending_feedback={
                str(project): {
                    "text": str(row.get("text", "")),
                    "candidate_ids": [str(task_id) for task_id in row.get("candidate_ids", [])],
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
            voice_enabled=bool(data["voice_enabled"])
            if data.get("voice_enabled") is not None
            else None,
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
