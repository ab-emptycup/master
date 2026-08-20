from __future__ import annotations

from rich.text import Text

from master.events.types import EventType, EventRecord

# ANSI color codes
_RESET = "\033[0m"
_DIM = "\033[2m"
_GREEN = "\033[32m"
_RED = "\033[31m"
_CYAN = "\033[36m"
_YELLOW = "\033[33m"
_WHITE = "\033[37m"


_HIDDEN = frozenset({
    EventType.SESSION_CREATED,
    EventType.SESSION_RELEASED,
    EventType.SESSION_FAILED,
    EventType.SESSION_REAPED,
    EventType.CLEANUP_COMPLETE,
    EventType.REBASE_STARTED,
    EventType.REBASE_RESOLVED,
    EventType.RESEARCH_STARTED,
    EventType.RESEARCH_COMPLETE,
    EventType.REVIEW_STARTED,
    EventType.INPUT_RECEIVED,
    EventType.INPUT_BATCHED,
    EventType.TASK_CREATED,
    EventType.TASK_QUEUED,
    EventType.QUESTIONS_ANSWERED,
    EventType.PLAN_REVISED,
    EventType.WORKER_PROGRESS,
    EventType.REVIEW_PASSED,
    EventType.PLANNER_SELF_EXECUTED,
    EventType.LEARNING_EXTRACTED,
    EventType.EXPERIENCE_RECORDED,
    EventType.INPUT_ROUTED,
    EventType.BRAINSTORM_RESEARCH_COMPLETE,
    EventType.BRAINSTORM_ROUND_PRESENTED,
    EventType.BRAINSTORM_ROUND_ANSWERED,
    EventType.BRAINSTORM_DESIGN_REVISED,
    EventType.BRAINSTORM_SPEC_WRITTEN,
    EventType.QUESTIONS_QUEUED,
    EventType.HYGIENE_SESSION_REAPED,
    EventType.HYGIENE_TASK_DIAGNOSED,
    EventType.HYGIENE_WORKER_DIAGNOSED,
    EventType.HYGIENE_INBOX_EXPIRED,
    EventType.HYGIENE_BRANCH_CLEANED,
    EventType.HYGIENE_WORKTREE_CLEANED,
    EventType.HYGIENE_EVENTS_PRUNED,
    EventType.HYGIENE_COMPLETED_PRUNED,
    EventType.HYGIENE_UNCOMMITTED_RESCUED,
    EventType.HYGIENE_AUTO_ACTION,
    EventType.TASK_STARTED,
    EventType.PLAN_CREATED,
    EventType.WORKER_STARTED,
    EventType.WORKER_COMPLETE,
    EventType.WORKER_FAILED,
    EventType.WORKER_ESCALATION,
    EventType.MERGE_COMPLETE,
    EventType.REBASE_CONFLICT,
    EventType.LEARNING_CONFIRMED,
    EventType.LEARNING_REJECTED,
    EventType.BRAINSTORM_STARTED,
    EventType.BRAINSTORM_RESEARCH_STARTED,
    EventType.BRAINSTORM_DESIGN_PRESENTED,
    EventType.BRAINSTORM_DESIGN_APPROVED,
    EventType.BRAINSTORM_SPEC_APPROVED,
    EventType.BRAINSTORM_CANCELLED,
    EventType.REVIEW_FAILED,
    EventType.REWORK_REQUESTED,
})


_ANSI_TO_RICH: dict[str, str] = {
    _GREEN: "green",
    _RED: "red",
    _CYAN: "cyan",
    _YELLOW: "yellow",
    _WHITE: "white",
    _DIM: "dim",
}


class StreamRenderer:
    def render(self, event: EventRecord) -> Text | None:
        if event.type in _HIDDEN:
            return None

        handler = _HANDLERS.get(event.type)
        if handler is None:
            return None

        result = handler(event)
        if result is None:
            return None

        icon, label, message = result
        color = self.color_for(event)
        title = event.data.get("task_title") or label or event.project or "system"
        line = f"{icon} {title}: {message}"
        rich_style = _ANSI_TO_RICH.get(color, "")
        return Text(line, style=rich_style)

    def color_for(self, event: EventRecord) -> str:
        if event.type == EventType.TASK_COMPLETED and event.data.get("already_done"):
            return _YELLOW
        return _COLOR_MAP.get(event.type, _WHITE)


def _failure_reason(e: EventRecord, default: str) -> str:
    """Emitters disagree: planner/worker send `error`, app.py sends `reason`."""
    return e.data.get("reason") or e.data.get("error") or default


def _task_completed(e: EventRecord) -> tuple[str, str, str]:
    if e.data.get("already_done"):
        reason = e.data.get("reason", "already implemented")
        return "⚠", "", f"already done — {reason}"
    return "✓", "", "done"


def _task_failed(e: EventRecord) -> tuple[str, str, str]:
    reason = _failure_reason(e, "unknown error")
    return "✗", "", f"failed — {reason}"


def _task_cancelled(e: EventRecord) -> tuple[str, str, str]:
    return "✗", "", "cancelled"


def _task_started(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", "started"


def _merge_complete(e: EventRecord) -> tuple[str, str, str]:
    files = e.data.get("files", [])
    if len(files) <= 4:
        file_list = ", ".join(files)
        return "✓", "", f"merged — {file_list}"
    return "✓", "", f"merged — {len(files)} files"


def _plan_created(e: EventRecord) -> tuple[str, str, str]:
    choices = e.data.get("choices", "plan ready")
    return "▸", "", choices


def _worker_started(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", e.data.get("summary") or "started"


def _worker_escalation(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", e.data.get("message", "escalation")


def _worker_complete(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", "done"


def _worker_failed(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", _failure_reason(e, "failed")


def _rebase_conflict(e: EventRecord) -> tuple[str, str, str]:
    return "▸", e.task_id or "", f"rebase conflict — {_failure_reason(e, 'see worktree')}"


def _questions_queued(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 1)
    word = "question" if count == 1 else "questions"
    return "?", "", f"{count} {word} waiting"


def _input_routed(e: EventRecord) -> tuple[str, str, str]:
    return "▸", e.project or "system", "input routed"


def _master_answer(e: EventRecord) -> tuple[str, str, str]:
    answer = e.data.get("answer", "")
    return "▸", "master", answer


def _master_clarify(e: EventRecord) -> tuple[str, str, str]:
    question = e.data.get("question", "")
    return "?", "master", question


def _route_failed(e: EventRecord) -> tuple[str, str, str]:
    reason = e.data.get("reason") or "routing failed"
    return "✗", "system", reason


def _review_failed(e: EventRecord) -> tuple[str, str, str]:
    findings = e.data.get("findings")
    if isinstance(findings, list) and findings:
        word = "issue" if len(findings) == 1 else "issues"
        detail = f"{len(findings)} {word} — {findings[0]}"
    else:
        detail = _failure_reason(e, "review rejected")
    return "▸", "", f"review failed — {detail}"


def _task_feedback(e: EventRecord) -> tuple[str, str, str]:
    msg = e.data.get("message", "feedback received")
    return "▸", "", f"feedback — {msg}"


def _session_timeout(e: EventRecord) -> tuple[str, str, str]:
    attempt = e.data.get("attempt", "?")
    max_retries = e.data.get("max_retries", "?")
    return "⚠", "", f"LLM timeout (attempt {attempt}/{max_retries}, retrying)"


def _rework_requested(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", "rework requested"


def _learning_confirmed(e: EventRecord) -> tuple[str, str, str]:
    content = e.data.get("content", "learning confirmed")
    return "▸", "", content


def _learning_rejected(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", "learning rejected"


def _hygiene_session_reaped(e: EventRecord) -> tuple[str, str, str]:
    reason = e.data.get("reason", "idle")
    return "▸", "hygiene", f"reaped session — {reason}"


def _hygiene_task_diagnosed(e: EventRecord) -> tuple[str, str, str]:
    task = e.data.get("task_summary", e.task_id or "?")
    cause = e.data.get("root_cause", "unknown")
    return "?", "hygiene", f'task "{task}" stuck — {cause}'


def _hygiene_worker_diagnosed(e: EventRecord) -> tuple[str, str, str]:
    worker = e.worker_id or "?"
    cause = e.data.get("root_cause", "unknown")
    return "?", "hygiene", f"worker {worker} stuck — {cause}"


def _hygiene_inbox_expired(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 1)
    return "▸", "hygiene", f"expired {count} unanswered inbox cards"


def _hygiene_branch_cleaned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 1)
    return "▸", "hygiene", f"deleted {count} orphaned branches"


def _hygiene_worktree_cleaned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 1)
    return "▸", "hygiene", f"removed {count} orphaned worktrees"


def _hygiene_events_pruned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"pruned {count:,} old events"


def _hygiene_completed_pruned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"archived {count} completed tasks"


def _hygiene_uncommitted_rescued(e: EventRecord) -> tuple[str, str, str]:
    branch = e.data.get("rescue_branch", "?")
    return "▸", "hygiene", f"rescued uncommitted work → branch {branch}"


def _hygiene_auto_action(e: EventRecord) -> tuple[str, str, str]:
    action = e.data.get("action", "?")
    cause = e.data.get("root_cause", "?")
    task = e.data.get("task_summary", e.task_id or "?")
    return "▸", "hygiene", f"auto-{action} {task} ({cause}, policy)"


def _brainstorm_started(e: EventRecord) -> tuple[str, str, str]:
    topic = e.data.get("topic", "?")
    return "●", "", f"brainstorming: {topic}"


def _brainstorm_research_started(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", "researching..."


def _brainstorm_research_complete(e: EventRecord) -> tuple[str, str, str]:
    round_num = e.data.get("round", "?")
    return "▸", "", f"research complete (round {round_num})"


def _brainstorm_round_presented(e: EventRecord) -> tuple[str, str, str]:
    round_num = e.data.get("round", "?")
    return "▸", "", f"questions ready (round {round_num})"


def _brainstorm_round_answered(e: EventRecord) -> tuple[str, str, str]:
    round_num = e.data.get("round", "?")
    return "▸", "", f"answers received (round {round_num})"


def _brainstorm_design_presented(e: EventRecord) -> tuple[str, str, str]:
    section = e.data.get("section", "?")
    return "▸", "", f"design section: {section}"


def _brainstorm_design_approved(e: EventRecord) -> tuple[str, str, str]:
    section = e.data.get("section", "?")
    return "✓", "", f"section approved: {section}"


def _brainstorm_design_revised(e: EventRecord) -> tuple[str, str, str]:
    section = e.data.get("section", "?")
    return "↻", "", f"section revised: {section}"


def _brainstorm_spec_written(e: EventRecord) -> tuple[str, str, str]:
    return "▸", "", "spec drafted"


def _brainstorm_spec_approved(e: EventRecord) -> tuple[str, str, str]:
    spec_path = e.data.get("spec_path", "?")
    return "✓", "", f"spec approved: {spec_path}"


def _brainstorm_completed(e: EventRecord) -> tuple[str, str, str]:
    topic = e.data.get("topic", "?")
    return "●", "", f"brainstorm complete: {topic}"


def _brainstorm_cancelled(e: EventRecord) -> tuple[str, str, str]:
    topic = e.data.get("topic", "?")
    return "●", "", f"brainstorm cancelled: {topic}"


_HANDLERS: dict[EventType, callable] = {
    EventType.TASK_COMPLETED: _task_completed,
    EventType.TASK_FAILED: _task_failed,
    EventType.TASK_CANCELLED: _task_cancelled,
    EventType.TASK_STARTED: _task_started,
    EventType.MERGE_COMPLETE: _merge_complete,
    EventType.PLAN_CREATED: _plan_created,
    EventType.WORKER_STARTED: _worker_started,
    EventType.WORKER_ESCALATION: _worker_escalation,
    EventType.WORKER_COMPLETE: _worker_complete,
    EventType.WORKER_FAILED: _worker_failed,
    EventType.REBASE_CONFLICT: _rebase_conflict,
    EventType.QUESTIONS_QUEUED: _questions_queued,
    EventType.INPUT_ROUTED: _input_routed,
    EventType.MASTER_ANSWER: _master_answer,
    EventType.MASTER_CLARIFY: _master_clarify,
    EventType.ROUTE_FAILED: _route_failed,
    EventType.REVIEW_FAILED: _review_failed,
    EventType.TASK_FEEDBACK: _task_feedback,
    EventType.SESSION_TIMEOUT: _session_timeout,
    EventType.REWORK_REQUESTED: _rework_requested,
    EventType.LEARNING_CONFIRMED: _learning_confirmed,
    EventType.LEARNING_REJECTED: _learning_rejected,
    # Hygiene
    EventType.HYGIENE_SESSION_REAPED: _hygiene_session_reaped,
    EventType.HYGIENE_TASK_DIAGNOSED: _hygiene_task_diagnosed,
    EventType.HYGIENE_WORKER_DIAGNOSED: _hygiene_worker_diagnosed,
    EventType.HYGIENE_INBOX_EXPIRED: _hygiene_inbox_expired,
    EventType.HYGIENE_BRANCH_CLEANED: _hygiene_branch_cleaned,
    EventType.HYGIENE_WORKTREE_CLEANED: _hygiene_worktree_cleaned,
    EventType.HYGIENE_EVENTS_PRUNED: _hygiene_events_pruned,
    EventType.HYGIENE_COMPLETED_PRUNED: _hygiene_completed_pruned,
    EventType.HYGIENE_UNCOMMITTED_RESCUED: _hygiene_uncommitted_rescued,
    EventType.HYGIENE_AUTO_ACTION: _hygiene_auto_action,
    # Brainstorm
    EventType.BRAINSTORM_STARTED: _brainstorm_started,
    EventType.BRAINSTORM_RESEARCH_STARTED: _brainstorm_research_started,
    EventType.BRAINSTORM_RESEARCH_COMPLETE: _brainstorm_research_complete,
    EventType.BRAINSTORM_ROUND_PRESENTED: _brainstorm_round_presented,
    EventType.BRAINSTORM_ROUND_ANSWERED: _brainstorm_round_answered,
    EventType.BRAINSTORM_DESIGN_PRESENTED: _brainstorm_design_presented,
    EventType.BRAINSTORM_DESIGN_APPROVED: _brainstorm_design_approved,
    EventType.BRAINSTORM_DESIGN_REVISED: _brainstorm_design_revised,
    EventType.BRAINSTORM_SPEC_WRITTEN: _brainstorm_spec_written,
    EventType.BRAINSTORM_SPEC_APPROVED: _brainstorm_spec_approved,
    EventType.BRAINSTORM_COMPLETED: _brainstorm_completed,
    EventType.BRAINSTORM_CANCELLED: _brainstorm_cancelled,
}

_COLOR_MAP: dict[EventType, str] = {
    # Green — completions
    EventType.TASK_COMPLETED: _GREEN,
    EventType.MERGE_COMPLETE: _GREEN,
    EventType.WORKER_COMPLETE: _GREEN,
    # Red — failures
    EventType.TASK_FAILED: _RED,
    EventType.TASK_CANCELLED: _RED,
    EventType.WORKER_FAILED: _RED,
    EventType.REBASE_CONFLICT: _RED,
    EventType.ROUTE_FAILED: _RED,
    EventType.REVIEW_FAILED: _RED,
    # Cyan — planner choices and router answers
    EventType.PLAN_CREATED: _CYAN,
    EventType.MASTER_ANSWER: _CYAN,
    EventType.TASK_FEEDBACK: _CYAN,
    EventType.REWORK_REQUESTED: _CYAN,
    # Yellow — attention
    EventType.WORKER_ESCALATION: _YELLOW,
    EventType.QUESTIONS_QUEUED: _YELLOW,
    EventType.SESSION_TIMEOUT: _YELLOW,
    # White — progress
    EventType.TASK_STARTED: _WHITE,
    EventType.WORKER_STARTED: _WHITE,
    EventType.INPUT_ROUTED: _DIM,
    EventType.MASTER_CLARIFY: _YELLOW,
    EventType.LEARNING_CONFIRMED: _DIM,
    EventType.LEARNING_REJECTED: _DIM,
    # Hygiene — dim for routine, yellow for attention, cyan for auto-actions
    EventType.HYGIENE_SESSION_REAPED: _DIM,
    EventType.HYGIENE_BRANCH_CLEANED: _DIM,
    EventType.HYGIENE_WORKTREE_CLEANED: _DIM,
    EventType.HYGIENE_EVENTS_PRUNED: _DIM,
    EventType.HYGIENE_COMPLETED_PRUNED: _DIM,
    EventType.HYGIENE_INBOX_EXPIRED: _DIM,
    EventType.HYGIENE_UNCOMMITTED_RESCUED: _YELLOW,
    EventType.HYGIENE_TASK_DIAGNOSED: _YELLOW,
    EventType.HYGIENE_WORKER_DIAGNOSED: _YELLOW,
    EventType.HYGIENE_AUTO_ACTION: _CYAN,
    # Brainstorm — cyan for major milestones
    EventType.BRAINSTORM_STARTED: _CYAN,
    EventType.BRAINSTORM_RESEARCH_STARTED: _WHITE,
    EventType.BRAINSTORM_RESEARCH_COMPLETE: _WHITE,
    EventType.BRAINSTORM_ROUND_PRESENTED: _WHITE,
    EventType.BRAINSTORM_ROUND_ANSWERED: _WHITE,
    EventType.BRAINSTORM_DESIGN_PRESENTED: _WHITE,
    EventType.BRAINSTORM_DESIGN_APPROVED: _GREEN,
    EventType.BRAINSTORM_DESIGN_REVISED: _YELLOW,
    EventType.BRAINSTORM_SPEC_WRITTEN: _WHITE,
    EventType.BRAINSTORM_SPEC_APPROVED: _GREEN,
    EventType.BRAINSTORM_COMPLETED: _CYAN,
    EventType.BRAINSTORM_CANCELLED: _RED,
}
