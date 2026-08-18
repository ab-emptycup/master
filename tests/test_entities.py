from __future__ import annotations

import pytest

from master.core.enums import (
    Role, TaskStatus, WorkerStatus, SessionStatus, InboxStatus,
    TaskKind, EscalationType, VALID_TASK_TRANSITIONS,
)
from master.core.entities import (
    Task, Worker, Session, Question, Answer, CompoundCard,
    Experience, Learning, WorkerBrief, RouteResult,
    make_task_id, make_worker_id,
)


def test_role_enum_has_three_values() -> None:
    assert set(Role) == {Role.MASTER, Role.PLANNER, Role.WORKER}


def test_task_status_values() -> None:
    expected = {"queued", "planning", "running", "reviewing", "integrating",
                "done", "failed", "cancelled"}
    assert {s.value for s in TaskStatus} == expected


def test_valid_task_transitions_cover_all_statuses() -> None:
    assert set(VALID_TASK_TRANSITIONS.keys()) == set(TaskStatus)


def test_terminal_statuses_have_no_transitions() -> None:
    assert VALID_TASK_TRANSITIONS[TaskStatus.DONE] == set()
    assert VALID_TASK_TRANSITIONS[TaskStatus.CANCELLED] == set()


def test_queued_can_transition_to_planning() -> None:
    assert TaskStatus.PLANNING in VALID_TASK_TRANSITIONS[TaskStatus.QUEUED]


def test_make_task_id_generates_slug_with_suffix() -> None:
    tid = make_task_id("Add user login")
    assert tid.startswith("add-user-login-")
    assert len(tid) > len("add-user-login-")


def test_make_worker_id_includes_task_and_index() -> None:
    wid = make_worker_id("abc123", 2)
    assert "abc123" in wid
    assert "2" in wid


def test_task_is_frozen() -> None:
    task = Task(id="t1", project="myapp", status=TaskStatus.QUEUED,
                kind=TaskKind.FEATURE, summary="add login")
    with pytest.raises(AttributeError):
        task.status = TaskStatus.RUNNING  # type: ignore[misc]


def test_task_title_is_limited_to_40_characters() -> None:
    task = Task(id="t1", project="myapp", status=TaskStatus.QUEUED,
                kind=TaskKind.FEATURE, summary="a" * 41)

    assert task.summary == "a" * 40


def test_question_with_options_and_recommended() -> None:
    q = Question(
        text="Session storage?",
        options=("JWT", "opaque", "other"),
        recommended=0,
        followups={0: ("What expiry?",)},
    )
    assert q.options[q.recommended] == "JWT"
    assert q.followups[0] == ("What expiry?",)


def test_compound_card_defaults_to_pending() -> None:
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("a", "b"), recommended=0, followups={}),),
    )
    assert card.status == InboxStatus.PENDING


def test_escalation_type_values() -> None:
    expected = {"need_clarification", "scope_larger", "dependency_blocked", "tests_failing"}
    assert {e.value for e in EscalationType} == expected


def test_worker_brief_has_required_fields() -> None:
    brief = WorkerBrief(
        worker_id="w1", task_id="t1", summary="implement auth",
        files=("auth.py",), depends_on=(),
    )
    assert brief.summary == "implement auth"
