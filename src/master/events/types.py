from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class EventType(StrEnum):
    # Routing
    INPUT_RECEIVED = "input_received"
    INPUT_BATCHED = "input_batched"
    INPUT_ROUTED = "input_routed"
    MASTER_ANSWER = "master_answer"
    MASTER_CLARIFY = "master_clarify"
    ROUTE_FAILED = "route_failed"
    # Task
    TASK_CREATED = "task_created"
    TASK_QUEUED = "task_queued"
    TASK_STARTED = "task_started"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_CANCELLED = "task_cancelled"
    TASK_FEEDBACK = "task_feedback"
    # Planning
    RESEARCH_STARTED = "research_started"
    RESEARCH_COMPLETE = "research_complete"
    QUESTIONS_QUEUED = "questions_queued"
    QUESTIONS_ANSWERED = "questions_answered"
    PLAN_CREATED = "plan_created"
    PLAN_REVISED = "plan_revised"
    # Execution
    WORKER_STARTED = "worker_started"
    WORKER_PROGRESS = "worker_progress"
    WORKER_ESCALATION = "worker_escalation"
    WORKER_COMPLETE = "worker_complete"
    WORKER_FAILED = "worker_failed"
    PLANNER_SELF_EXECUTED = "planner_self_executed"
    # Review
    REVIEW_STARTED = "review_started"
    REVIEW_PASSED = "review_passed"
    REVIEW_FAILED = "review_failed"
    REWORK_REQUESTED = "rework_requested"
    # Integration
    REBASE_STARTED = "rebase_started"
    REBASE_CONFLICT = "rebase_conflict"
    REBASE_RESOLVED = "rebase_resolved"
    MERGE_COMPLETE = "merge_complete"
    CLEANUP_COMPLETE = "cleanup_complete"
    # Session
    SESSION_CREATED = "session_created"
    SESSION_RELEASED = "session_released"
    SESSION_FAILED = "session_failed"
    SESSION_TIMEOUT = "session_timeout"
    SESSION_REAPED = "session_reaped"
    # Learning
    EXPERIENCE_RECORDED = "experience_recorded"
    LEARNING_EXTRACTED = "learning_extracted"
    LEARNING_CONFIRMED = "learning_confirmed"
    LEARNING_REJECTED = "learning_rejected"
    # Hygiene
    HYGIENE_SESSION_REAPED = "hygiene_session_reaped"
    HYGIENE_TASK_DIAGNOSED = "hygiene_task_diagnosed"
    HYGIENE_WORKER_DIAGNOSED = "hygiene_worker_diagnosed"
    HYGIENE_INBOX_EXPIRED = "hygiene_inbox_expired"
    HYGIENE_BRANCH_CLEANED = "hygiene_branch_cleaned"
    HYGIENE_WORKTREE_CLEANED = "hygiene_worktree_cleaned"
    HYGIENE_EVENTS_PRUNED = "hygiene_events_pruned"
    HYGIENE_COMPLETED_PRUNED = "hygiene_completed_pruned"
    HYGIENE_UNCOMMITTED_RESCUED = "hygiene_uncommitted_rescued"
    HYGIENE_AUTO_ACTION = "hygiene_auto_action"
    # Brainstorm
    BRAINSTORM_STARTED = "brainstorm_started"
    BRAINSTORM_RESEARCH_STARTED = "brainstorm_research_started"
    BRAINSTORM_RESEARCH_COMPLETE = "brainstorm_research_complete"
    BRAINSTORM_ROUND_PRESENTED = "brainstorm_round_presented"
    BRAINSTORM_ROUND_ANSWERED = "brainstorm_round_answered"
    BRAINSTORM_DESIGN_PRESENTED = "brainstorm_design_presented"
    BRAINSTORM_DESIGN_APPROVED = "brainstorm_design_approved"
    BRAINSTORM_DESIGN_REVISED = "brainstorm_design_revised"
    BRAINSTORM_SPEC_WRITTEN = "brainstorm_spec_written"
    BRAINSTORM_SPEC_APPROVED = "brainstorm_spec_approved"
    BRAINSTORM_COMPLETED = "brainstorm_completed"
    BRAINSTORM_CANCELLED = "brainstorm_cancelled"


@dataclass(frozen=True, slots=True)
class EventRecord:
    id: int
    timestamp: str
    type: EventType
    task_id: str | None
    worker_id: str | None
    project: str | None
    data: dict[str, Any]
