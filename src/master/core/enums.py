from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    MASTER = "master"
    PLANNER = "planner"
    WORKER = "worker"
    RESEARCHER = "researcher"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    RUNNING = "running"
    REVIEWING = "reviewing"
    INTEGRATING = "integrating"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkerStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"


class SessionStatus(StrEnum):
    WARMING = "warming"
    IDLE = "idle"
    ACTIVE = "active"
    FAILED = "failed"


class InboxStatus(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"
    EXPIRED = "expired"


class RouteAction(StrEnum):
    TASK = "task"
    ANSWER = "answer"
    CLARIFY = "clarify"
    FEEDBACK = "feedback"
    BRAINSTORM = "brainstorm"


class TaskKind(StrEnum):
    FEATURE = "feature"
    BUG = "bug"
    INVESTIGATION = "investigation"
    CHORE = "chore"


class EscalationType(StrEnum):
    NEED_CLARIFICATION = "need_clarification"
    SCOPE_LARGER = "scope_larger"
    DEPENDENCY_BLOCKED = "dependency_blocked"
    TESTS_FAILING = "tests_failing"


VALID_TASK_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.QUEUED: {TaskStatus.PLANNING, TaskStatus.CANCELLED},
    TaskStatus.PLANNING: {TaskStatus.RUNNING, TaskStatus.REVIEWING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.RUNNING: {TaskStatus.REVIEWING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.REVIEWING: {TaskStatus.RUNNING, TaskStatus.INTEGRATING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.INTEGRATING: {TaskStatus.DONE, TaskStatus.FAILED},
    TaskStatus.DONE: set(),
    TaskStatus.FAILED: {TaskStatus.QUEUED},
    TaskStatus.CANCELLED: set(),
}


class BrainstormStatus(StrEnum):
    RESEARCHING = "researching"
    WAITING = "waiting"
    DRAFTING = "drafting"
    REVIEW = "review"
    DONE = "done"
    CANCELLED = "cancelled"


VALID_BRAINSTORM_TRANSITIONS: dict[BrainstormStatus, set[BrainstormStatus]] = {
    BrainstormStatus.RESEARCHING: {BrainstormStatus.WAITING, BrainstormStatus.CANCELLED},
    BrainstormStatus.WAITING: {BrainstormStatus.RESEARCHING, BrainstormStatus.DRAFTING, BrainstormStatus.CANCELLED},
    BrainstormStatus.DRAFTING: {BrainstormStatus.REVIEW, BrainstormStatus.CANCELLED},
    BrainstormStatus.REVIEW: {BrainstormStatus.DRAFTING, BrainstormStatus.DONE, BrainstormStatus.CANCELLED},
    BrainstormStatus.DONE: set(),
    BrainstormStatus.CANCELLED: set(),
}
