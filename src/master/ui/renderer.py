from __future__ import annotations

from master.events.types import EventType, EventRecord

# ANSI color codes
_RESET = "\033[0m"
_DIM = "\033[2m"
_GREEN = "\033[32m"
_RED = "\033[31m"
_CYAN = "\033[36m"
_YELLOW = "\033[33m"
_WHITE = "\033[37m"

# Fixed column width for task identifier alignment
_TASK_COL = 14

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
})


class StreamRenderer:
    def render(self, event: EventRecord) -> str | None:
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
        task_label = (event.task_id or "system").ljust(_TASK_COL)
        return f"{color}{icon} {task_label}: {message}{_RESET}"

    def color_for(self, event: EventRecord) -> str:
        return _COLOR_MAP.get(event.type, _WHITE)


def _task_completed(e: EventRecord) -> tuple[str, str, str]:
    return "✓", e.task_id or "", "done"


def _task_failed(e: EventRecord) -> tuple[str, str, str]:
    reason = e.data.get("reason", "unknown error")
    return "✗", e.task_id or "", f"failed — {reason}"


def _task_cancelled(e: EventRecord) -> tuple[str, str, str]:
    return "✗", e.task_id or "", "cancelled"


def _task_started(e: EventRecord) -> tuple[str, str, str]:
    return "▸", e.task_id or "", "started"


def _merge_complete(e: EventRecord) -> tuple[str, str, str]:
    files = e.data.get("files", [])
    if len(files) <= 4:
        file_list = ", ".join(files)
        return "✓", e.task_id or "", f"merged — {file_list}"
    return "✓", e.task_id or "", f"merged — {len(files)} files"


def _plan_created(e: EventRecord) -> tuple[str, str, str]:
    choices = e.data.get("choices", "plan ready")
    return "▸", e.task_id or "", choices


def _worker_started(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 1)
    return "▸", e.task_id or "", f"{count} workers planned"


def _worker_escalation(e: EventRecord) -> tuple[str, str, str]:
    worker = e.worker_id or ""
    msg = e.data.get("message", "escalation")
    task = e.task_id or ""
    label = f"{task}[{worker}]" if worker else task
    return "▸", label, msg


def _worker_complete(e: EventRecord) -> tuple[str, str, str]:
    worker = e.worker_id or ""
    task = e.task_id or ""
    label = f"{task}[{worker}]" if worker else task
    return "▸", label, "done"


def _worker_failed(e: EventRecord) -> tuple[str, str, str]:
    worker = e.worker_id or ""
    task = e.task_id or ""
    label = f"{task}[{worker}]" if worker else task
    reason = e.data.get("reason", "failed")
    return "▸", label, reason


def _rebase_conflict(e: EventRecord) -> tuple[str, str, str]:
    ours = e.data.get("ours", "?")
    theirs = e.data.get("theirs", "?")
    return "▸", e.task_id or "", f'rebase conflict — "{ours}" vs "{theirs}"'


def _questions_queued(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 1)
    word = "question" if count == 1 else "questions"
    return "?", e.task_id or "", f"{count} {word} waiting"


def _input_routed(e: EventRecord) -> tuple[str, str, str]:
    project = e.data.get("project", "?")
    return "▸", project, "input routed"


def _route_failed(e: EventRecord) -> tuple[str, str, str]:
    reason = e.data.get("reason", "routing failed")
    return "✗", "system", reason


def _review_failed(e: EventRecord) -> tuple[str, str, str]:
    reason = e.data.get("reason", "review rejected")
    return "▸", e.task_id or "", f"review failed — {reason}"


def _rework_requested(e: EventRecord) -> tuple[str, str, str]:
    return "▸", e.task_id or "", "rework requested"


def _learning_confirmed(e: EventRecord) -> tuple[str, str, str]:
    content = e.data.get("content", "learning confirmed")
    return "▸", e.task_id or "system", content


def _learning_rejected(e: EventRecord) -> tuple[str, str, str]:
    return "▸", e.task_id or "system", "learning rejected"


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
    EventType.ROUTE_FAILED: _route_failed,
    EventType.REVIEW_FAILED: _review_failed,
    EventType.REWORK_REQUESTED: _rework_requested,
    EventType.LEARNING_CONFIRMED: _learning_confirmed,
    EventType.LEARNING_REJECTED: _learning_rejected,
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
    # Cyan — planner choices
    EventType.PLAN_CREATED: _CYAN,
    EventType.REWORK_REQUESTED: _CYAN,
    # Yellow — attention
    EventType.WORKER_ESCALATION: _YELLOW,
    EventType.QUESTIONS_QUEUED: _YELLOW,
    # White — progress
    EventType.TASK_STARTED: _WHITE,
    EventType.WORKER_STARTED: _WHITE,
    EventType.INPUT_ROUTED: _DIM,
    EventType.LEARNING_CONFIRMED: _DIM,
    EventType.LEARNING_REJECTED: _DIM,
}
