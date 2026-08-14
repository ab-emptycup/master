from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from uuid import uuid4

from master.core.models import now_iso


class TaskState(StrEnum):
    QUEUED = "queued"
    STARTED = "started"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskKind(StrEnum):
    FEATURE = "feature"
    BUG = "bug"
    INVESTIGATION = "investigation"
    CHORE = "chore"


class TaskSource(StrEnum):
    USER = "user"
    MANAGER = "manager"
    MANUAL = "manual"


class FeedbackStatus(StrEnum):
    RECEIVED = "received"
    MANAGER = "manager"
    WORKER = "worker"


@dataclass(frozen=True, slots=True)
class TaskFeedback:
    text: str
    status: FeedbackStatus = FeedbackStatus.RECEIVED
    id: str = field(default_factory=lambda: uuid4().hex[:8])
    created_at: str = field(default_factory=now_iso)


VALID_TRANSITIONS = {
    TaskState.QUEUED: {TaskState.STARTED, TaskState.CANCELLED},
    TaskState.STARTED: {TaskState.DONE, TaskState.FAILED, TaskState.QUEUED},
    TaskState.FAILED: {TaskState.QUEUED},
    TaskState.DONE: set(),
    TaskState.CANCELLED: set(),
}


def make_task_id(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:32] or "task"
    return f"{slug}-{uuid4().hex[:6]}"


@dataclass(frozen=True, slots=True)
class Task:
    title: str
    description: str = ""
    kind: TaskKind = TaskKind.FEATURE
    state: TaskState = TaskState.QUEUED
    source: TaskSource = TaskSource.USER
    priority: int = 100
    blockers: tuple[str, ...] = ()
    holds: tuple[str, ...] = ()
    id: str = field(default_factory=lambda: make_task_id("task"))
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    feedback: tuple[TaskFeedback, ...] = ()

    @classmethod
    def create(
        cls,
        title: str,
        description: str = "",
        kind: TaskKind = TaskKind.FEATURE,
        source: TaskSource = TaskSource.USER,
        priority: int | None = None,
        blockers: tuple[str, ...] = (),
    ) -> Task:
        clean_title = " ".join(title.split())
        if not clean_title:
            raise ValueError("task title cannot be empty")
        return cls(
            id=make_task_id(clean_title),
            title=clean_title,
            description=description.strip(),
            kind=kind,
            source=source,
            priority=priority
            if priority is not None
            else (100 if source is TaskSource.USER else 50),
            blockers=blockers,
        )

    def transition(self, target: TaskState) -> Task:
        if target not in VALID_TRANSITIONS[self.state]:
            raise ValueError(f"invalid task transition: {self.state} -> {target}")
        return replace(self, state=target, updated_at=now_iso())

    def add_feedback(
        self,
        text: str,
        status: FeedbackStatus = FeedbackStatus.RECEIVED,
        feedback_id: str | None = None,
    ) -> Task:
        if feedback_id is not None and any(item.id == feedback_id for item in self.feedback):
            return self
        feedback = TaskFeedback(" ".join(text.split()), status, id=feedback_id or uuid4().hex[:8])
        return replace(self, feedback=(*self.feedback, feedback), updated_at=now_iso())

    def update_feedback(self, feedback_id: str, status: FeedbackStatus) -> Task:
        if not any(item.id == feedback_id for item in self.feedback):
            raise KeyError(feedback_id)
        feedback = tuple(
            replace(item, status=status) if item.id == feedback_id else item
            for item in self.feedback
        )
        if feedback == self.feedback:
            return self
        return replace(self, feedback=feedback, updated_at=now_iso())

    def is_eligible(self, tasks: dict[str, Task]) -> bool:
        if self.state is not TaskState.QUEUED:
            return False
        return all(
            blocker in tasks and tasks[blocker].state is TaskState.DONE for blocker in self.blockers
        )
