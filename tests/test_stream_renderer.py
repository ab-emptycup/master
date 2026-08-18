from __future__ import annotations

from master.events.types import EventType, EventRecord
from master.ui.renderer import StreamRenderer


def _event(
    event_type: EventType,
    task_id: str | None = "auth",
    worker_id: str | None = None,
    project: str | None = "myapp",
    data: dict | None = None,
    task_title: str | None = None,
) -> EventRecord:
    d = dict(data) if data else {}
    if task_id and "task_title" not in d:
        d["task_title"] = task_title or task_id
    return EventRecord(
        id=1,
        timestamp="2026-08-16T12:00:00.000",
        type=event_type,
        task_id=task_id,
        worker_id=worker_id,
        project=project,
        data=d,
    )


def test_hidden_events_return_none() -> None:
    r = StreamRenderer()
    hidden = [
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
    ]
    for et in hidden:
        assert r.render(_event(et)) is None, f"{et} should be hidden"


def test_task_completed_green() -> None:
    r = StreamRenderer()
    e = _event(EventType.TASK_COMPLETED, data={"summary": "auth refactor"})
    line = r.render(e)
    assert line is not None
    assert "✓" in line
    assert "auth" in line
    assert "done" in line.lower() or "completed" in line.lower() or "auth" in line


def test_task_failed_red() -> None:
    r = StreamRenderer()
    e = _event(EventType.TASK_FAILED, data={"reason": "review found security issue"})
    line = r.render(e)
    assert line is not None
    assert "✗" in line
    assert "auth" in line
    assert "security" in line.lower()


def test_merge_complete_few_files() -> None:
    r = StreamRenderer()
    e = _event(EventType.MERGE_COMPLETE, data={"files": ["routes.py", "models.py", "config.py"]})
    line = r.render(e)
    assert line is not None
    assert "✓" in line
    assert "routes.py" in line
    assert "models.py" in line


def test_merge_complete_many_files() -> None:
    r = StreamRenderer()
    files = ["a.py", "b.py", "c.py", "d.py", "e.py", "f.py", "g.py"]
    e = _event(EventType.MERGE_COMPLETE, data={"files": files})
    line = r.render(e)
    assert line is not None
    assert "7 files" in line
    assert "a.py" not in line


def test_plan_created_cyan() -> None:
    r = StreamRenderer()
    e = _event(EventType.PLAN_CREATED, data={"choices": "using JWT, session table, 15min expiry"})
    line = r.render(e)
    assert line is not None
    assert "auth" in line
    assert "JWT" in line


def test_master_answer_cyan() -> None:
    r = StreamRenderer()
    e = _event(EventType.MASTER_ANSWER, data={"answer": "The queue is empty."})
    line = r.render(e)
    assert line is not None
    assert line.startswith("\033[36m")


def test_worker_started() -> None:
    """WorkerManager emits one event per worker carrying its brief summary."""
    r = StreamRenderer()
    e = _event(EventType.WORKER_STARTED, worker_id="w3", data={"summary": "wire up login"})
    line = r.render(e)
    assert line is not None
    assert "wire up login" in line


def test_worker_escalation_deviation() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.WORKER_ESCALATION,
        worker_id="w2",
        data={"type": "scope_larger_than_expected", "message": "circular import in models, refactored"},
    )
    line = r.render(e)
    assert line is not None
    assert "circular" in line.lower()


def test_worker_failed_tests() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.WORKER_FAILED,
        worker_id="w3",
        data={"reason": "2 tests failing in test_session.py"},
    )
    line = r.render(e)
    assert line is not None
    assert "test" in line.lower()


def test_rebase_conflict() -> None:
    """WorktreeManager emits the git error, not a ours/theirs pair."""
    r = StreamRenderer()
    e = _event(
        EventType.REBASE_CONFLICT,
        data={"error": "CONFLICT in src/master/app.py"},
    )
    line = r.render(e)
    assert line is not None
    assert "CONFLICT in src/master/app.py" in line
    assert "?" not in line


def test_questions_queued() -> None:
    r = StreamRenderer()
    e = _event(EventType.QUESTIONS_QUEUED, data={"count": 2})
    line = r.render(e)
    assert line is not None
    assert "?" in line
    assert "2" in line


def test_task_failed_uses_error_key() -> None:
    """Planner emits `error`; app.py emits `reason`. Both must render."""
    r = StreamRenderer()
    e = _event(EventType.TASK_FAILED, data={"error": "planner returned invalid JSON"})
    line = r.render(e)
    assert line is not None
    assert "planner returned invalid JSON" in line
    assert "unknown error" not in line


def test_worker_failed_uses_error_key() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.WORKER_FAILED,
        worker_id="w3",
        data={"error": "ImportError: no module named foo"},
    )
    line = r.render(e)
    assert line is not None
    assert "ImportError: no module named foo" in line


def test_review_failed_reports_findings() -> None:
    """Planner emits `findings` as a list of issue strings."""
    r = StreamRenderer()
    e = _event(
        EventType.REVIEW_FAILED,
        data={"findings": ["missing tests", "unhandled None", "leaks a file handle"]},
    )
    line = r.render(e)
    assert line is not None
    assert "3" in line
    assert "review rejected" not in line


def test_input_routed_labels_the_project() -> None:
    """The router puts the project on the record, not in data — the label must follow it."""
    r = StreamRenderer()
    e = _event(EventType.INPUT_ROUTED, task_id=None, data={"summary": "add login", "method": "llm"})
    line = r.render(e)
    assert line is not None
    assert "myapp" in line, f"expected project name in label, got: {line!r}"
    assert "?" not in line


def test_input_routed_without_project_falls_back() -> None:
    r = StreamRenderer()
    e = _event(EventType.INPUT_ROUTED, project=None, data={"summary": "hi"})
    line = r.render(e)
    assert line is not None
    assert "?" not in line



def test_color_codes_present() -> None:
    r = StreamRenderer()
    # Green for completion
    e = _event(EventType.TASK_COMPLETED)
    line = r.render(e)
    assert line is not None
    assert "\033[" in line  # ANSI escape present

    # Red for failure
    e = _event(EventType.TASK_FAILED, data={"reason": "boom"})
    line = r.render(e)
    assert line is not None
    assert "\033[" in line


def test_no_line_wrapping() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.PLAN_CREATED,
        data={"choices": "a" * 200},
    )
    line = r.render(e)
    assert line is not None
    assert "\n" not in line


def test_worker_progress_hidden_file_paths() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.WORKER_PROGRESS,
        worker_id="w1",
        data={"message": "editing file", "file": "/some/path/to/file.py"},
    )
    result = r.render(e)
    # Worker progress is hidden (internal detail)
    assert result is None


def _strip_ansi(s: str) -> str:
    import re
    return re.sub(r"\033\[[0-9;]*m", "", s)


# --- Hygiene event tests ---


def test_hygiene_session_reaped_dim() -> None:
    """HygieneService emits one event per reaped session, with the reason."""
    r = StreamRenderer()
    e = _event(
        EventType.HYGIENE_SESSION_REAPED,
        task_id=None,
        data={"session_id": "ses_abc", "pid": 4242, "reason": "dead_pid"},
    )
    result = r.render(e)
    assert result is not None
    assert "dead_pid" in _strip_ansi(result)
    assert result.startswith("\033[2m")  # dim


def test_hygiene_task_diagnosed_yellow() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.HYGIENE_TASK_DIAGNOSED,
        data={"task_summary": "auth-refactor", "root_cause": "planner_crashed"},
    )
    result = r.render(e)
    assert result is not None
    plain = _strip_ansi(result)
    assert 'task "auth-refactor" stuck' in plain
    assert "planner_crashed" in plain
    assert result.startswith("\033[33m")  # yellow


def test_hygiene_worker_diagnosed_yellow() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.HYGIENE_WORKER_DIAGNOSED,
        worker_id="w2",
        data={"root_cause": "process_hung"},
    )
    result = r.render(e)
    assert result is not None
    plain = _strip_ansi(result)
    assert "worker w2 stuck" in plain
    assert result.startswith("\033[33m")  # yellow


def test_hygiene_branch_cleaned_dim() -> None:
    r = StreamRenderer()
    e = _event(EventType.HYGIENE_BRANCH_CLEANED, task_id=None, data={"count": 5})
    result = r.render(e)
    assert result is not None
    assert "deleted 5 orphaned branches" in _strip_ansi(result)
    assert result.startswith("\033[2m")  # dim


def test_hygiene_worktree_cleaned_dim() -> None:
    r = StreamRenderer()
    e = _event(EventType.HYGIENE_WORKTREE_CLEANED, task_id=None, data={"count": 2})
    result = r.render(e)
    assert result is not None
    assert "removed 2 orphaned worktrees" in _strip_ansi(result)


def test_hygiene_uncommitted_rescued_yellow() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.HYGIENE_UNCOMMITTED_RESCUED,
        task_id=None,
        data={"rescue_branch": "hygiene/rescued/a3f2"},
    )
    result = r.render(e)
    assert result is not None
    plain = _strip_ansi(result)
    assert "rescued uncommitted work" in plain
    assert "hygiene/rescued/a3f2" in plain
    assert result.startswith("\033[33m")  # yellow


def test_hygiene_auto_action_cyan() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.HYGIENE_AUTO_ACTION,
        data={"action": "retried", "root_cause": "planner crash", "task_summary": "auth"},
    )
    result = r.render(e)
    assert result is not None
    plain = _strip_ansi(result)
    assert "auto-retried auth" in plain
    assert "policy" in plain
    assert result.startswith("\033[36m")  # cyan


def test_hygiene_events_pruned_dim() -> None:
    r = StreamRenderer()
    e = _event(EventType.HYGIENE_EVENTS_PRUNED, task_id=None, data={"count": 1204})
    result = r.render(e)
    assert result is not None
    assert "1,204" in _strip_ansi(result)


def test_hygiene_completed_pruned_dim() -> None:
    r = StreamRenderer()
    e = _event(EventType.HYGIENE_COMPLETED_PRUNED, task_id=None, data={"count": 8})
    result = r.render(e)
    assert result is not None
    assert "archived 8 completed tasks" in _strip_ansi(result)


def test_hygiene_inbox_expired_dim() -> None:
    r = StreamRenderer()
    e = _event(EventType.HYGIENE_INBOX_EXPIRED, task_id=None, data={"count": 2})
    result = r.render(e)
    assert result is not None
    assert "expired 2 unanswered inbox cards" in _strip_ansi(result)


def test_task_feedback_rendered() -> None:
    """TASK_FEEDBACK events are rendered with the feedback message."""
    r = StreamRenderer()
    e = _event(
        EventType.TASK_FEEDBACK,
        task_id="task-abc",
        data={"message": "actually just rerender the queue"},
    )
    line = r.render(e)
    assert line is not None
    plain = _strip_ansi(line)
    assert "task-abc" in plain
    assert "rerender" in plain


def test_task_feedback_color() -> None:
    """TASK_FEEDBACK uses cyan (same as plan adjustments)."""
    r = StreamRenderer()
    e = _event(
        EventType.TASK_FEEDBACK,
        task_id="task-abc",
        data={"message": "correction"},
    )
    line = r.render(e)
    assert line is not None
    assert "\033[36m" in line  # cyan


def test_hygiene_uses_hygiene_label() -> None:
    """All hygiene events use 'hygiene' as the task label, colon-aligned."""
    r = StreamRenderer()
    e = _event(EventType.HYGIENE_BRANCH_CLEANED, task_id=None, data={"count": 1})
    result = r.render(e)
    plain = _strip_ansi(result)
    assert "hygiene" in plain
    assert ": " in plain


def test_brainstorm_started_renders() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.BRAINSTORM_STARTED,
        task_id=None,
        data={"topic": "caching", "session_id": "bs-1"},
    )
    result = r.render(e)
    assert result is not None
    assert "caching" in result


def test_brainstorm_research_complete_renders() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.BRAINSTORM_RESEARCH_COMPLETE,
        task_id=None,
        data={"session_id": "bs-1", "round": 1},
    )
    result = r.render(e)
    assert result is not None


def test_brainstorm_completed_renders() -> None:
    r = StreamRenderer()
    e = _event(
        EventType.BRAINSTORM_COMPLETED,
        task_id=None,
        data={"topic": "caching", "spec_path": "data/plans/caching.md"},
    )
    result = r.render(e)
    assert result is not None
    assert "caching" in result
