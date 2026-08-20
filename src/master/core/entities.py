from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from master.core.enums import (
    BrainstormStatus,
    InboxStatus,
    Role,
    RouteAction,
    SessionStatus,
    TaskKind,
    TaskStatus,
    WorkerStatus,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def make_task_id(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:32] or "task"
    return f"{slug}-{uuid4().hex[:6]}"


def make_worker_id(task_id: str, index: int) -> str:
    short = task_id.split("-")[-1] if "-" in task_id else task_id[:6]
    return f"{short}-w{index}"


DEFAULT_SCOPE: dict[str, tuple[str, ...]] = {
    "feature": ("plan", "execute", "review"),
    "bug": ("plan", "execute", "review"),
    "chore": ("plan", "execute", "review"),
    "research": ("explore",),
    "brainstorm": ("explore", "design"),
}


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    project: str
    status: TaskStatus
    kind: TaskKind
    summary: str
    scope: tuple[str, ...] = ()
    planner_session: str | None = None
    worktree_path: str | None = None
    target_ref: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", self.summary.strip())
        if not self.scope:
            default = DEFAULT_SCOPE.get(self.kind.value, ("plan", "execute", "review"))
            object.__setattr__(self, "scope", default)


@dataclass(frozen=True, slots=True)
class Worker:
    id: str
    task_id: str
    status: WorkerStatus = WorkerStatus.STARTING
    brief_summary: str = ""
    session_id: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Session:
    id: str
    role: Role
    pid: int | None = None
    port: int | None = None
    status: SessionStatus = SessionStatus.WARMING
    task_id: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Question:
    text: str
    options: tuple[str, ...]
    descriptions: tuple[str, ...] = ()
    recommended: int = -1
    multi_select: bool = False
    followups: dict[int, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Answer:
    question_index: int
    selected_option: int | None = None
    selected_options: tuple[int, ...] = ()
    clarification: str = ""


@dataclass(frozen=True, slots=True)
class CompoundCard:
    id: str
    task_id: str
    questions: tuple[Question, ...]
    answers: tuple[Answer, ...] = ()
    status: InboxStatus = InboxStatus.PENDING
    context: str = ""
    source_type: str = "task"
    session_id: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Experience:
    id: str
    project: str
    role: str
    category: str
    content: str
    source_task_id: str | None = None
    created_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Learning:
    id: str
    project: str | None
    role: str | None
    content: str
    confirmed: bool = False
    source_experience_ids: tuple[str, ...] = ()
    created_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class WorkerBrief:
    worker_id: str
    task_id: str
    summary: str
    files: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BrainstormSession:
    session_id: str
    project: str
    topic: str
    status: BrainstormStatus
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class BrainstormRound:
    round_id: str
    session_id: str
    round_number: int
    context: str
    questions: tuple[Question, ...] = ()
    answers: tuple[Answer, ...] = ()
    created_at: str = field(default_factory=_now)
    answered_at: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewCard:
    id: str
    session_id: str
    section_title: str
    content: str
    feedback: str = ""
    status: InboxStatus = InboxStatus.PENDING
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class RouteResult:
    project: str
    action: RouteAction = RouteAction.TASK
    task_id: str | None = None
    kind: TaskKind = TaskKind.FEATURE
    target_ref: str | None = None
    summary: str = ""
    answer: str = ""
    question: str = ""
    feedback_message: str = ""
    topic: str = ""
