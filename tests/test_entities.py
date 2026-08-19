from __future__ import annotations

import pytest

from master.core.enums import (
    Role, TaskStatus, WorkerStatus, SessionStatus, InboxStatus,
    TaskKind, EscalationType, VALID_TASK_TRANSITIONS, RouteAction,
)
from master.core.entities import (
    Task, Worker, Session, Question, Answer, CompoundCard,
    Experience, Learning, WorkerBrief, RouteResult,
    make_task_id, make_worker_id,
)


def test_role_enum_has_four_values() -> None:
    assert set(Role) == {Role.MASTER, Role.PLANNER, Role.WORKER, Role.RESEARCHER}


def test_task_status_values() -> None:
    expected = {"queued", "planning", "running", "reviewing", "waiting", "integrating",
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


def test_task_summary_is_stripped() -> None:
    task = Task(id="t1", project="myapp", status=TaskStatus.QUEUED,
                kind=TaskKind.FEATURE, summary="  hello  ")
    assert task.summary == "hello"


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


def test_brainstorm_status_values() -> None:
    from master.core.enums import BrainstormStatus
    expected = {"researching", "waiting", "drafting", "review", "done", "cancelled"}
    assert {s.value for s in BrainstormStatus} == expected


def test_brainstorm_transitions_cover_all_statuses() -> None:
    from master.core.enums import BrainstormStatus, VALID_BRAINSTORM_TRANSITIONS
    assert set(VALID_BRAINSTORM_TRANSITIONS.keys()) == set(BrainstormStatus)


def test_brainstorm_terminal_statuses() -> None:
    from master.core.enums import BrainstormStatus, VALID_BRAINSTORM_TRANSITIONS
    assert VALID_BRAINSTORM_TRANSITIONS[BrainstormStatus.DONE] == set()
    assert VALID_BRAINSTORM_TRANSITIONS[BrainstormStatus.CANCELLED] == set()


def test_brainstorm_researching_can_go_to_waiting() -> None:
    from master.core.enums import BrainstormStatus, VALID_BRAINSTORM_TRANSITIONS
    assert BrainstormStatus.WAITING in VALID_BRAINSTORM_TRANSITIONS[BrainstormStatus.RESEARCHING]


def test_route_action_has_brainstorm() -> None:
    assert RouteAction.BRAINSTORM == "brainstorm"


def test_role_has_researcher() -> None:
    assert Role.RESEARCHER == "researcher"


def test_brainstorm_session_is_frozen() -> None:
    from master.core.entities import BrainstormSession
    from master.core.enums import BrainstormStatus
    s = BrainstormSession(
        session_id="bs-1", project="myapp", topic="caching",
        status=BrainstormStatus.RESEARCHING,
    )
    with pytest.raises(AttributeError):
        s.status = BrainstormStatus.WAITING


def test_brainstorm_round_defaults() -> None:
    from master.core.entities import BrainstormRound
    r = BrainstormRound(
        round_id="r-1", session_id="bs-1", round_number=1,
        context="found 3 patterns", questions=(),
    )
    assert r.answers == ()
    assert r.answered_at is None


def test_question_descriptions_default_empty() -> None:
    q = Question(text="Q?", options=("a", "b"), recommended=0)
    assert q.descriptions == ()


def test_question_descriptions_set() -> None:
    q = Question(
        text="Q?", options=("a", "b"),
        descriptions=("desc a", "desc b"), recommended=0,
    )
    assert q.descriptions == ("desc a", "desc b")


def test_compound_card_context_default_empty() -> None:
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("a",), recommended=0),),
    )
    assert card.context == ""
    assert card.source_type == "task"
    assert card.session_id is None


def test_review_card_is_frozen() -> None:
    from master.core.entities import ReviewCard
    from master.core.enums import InboxStatus
    card = ReviewCard(
        id="rc-1", session_id="bs-1",
        section_title="Data Flow", content="Cache entries are...",
    )
    assert card.status == InboxStatus.PENDING
    assert card.feedback == ""
    with pytest.raises(AttributeError):
        card.content = "changed"


def test_task_kind_research():
    assert TaskKind.RESEARCH == "research"
    assert TaskKind.RESEARCH.value == "research"


def test_task_kind_no_investigation():
    assert not hasattr(TaskKind, "INVESTIGATION")
    with pytest.raises(ValueError):
        TaskKind("investigation")


def test_task_status_waiting():
    assert TaskStatus.WAITING == "waiting"


def test_waiting_transitions_from():
    assert TaskStatus.WAITING in VALID_TASK_TRANSITIONS[TaskStatus.PLANNING]
    assert TaskStatus.WAITING in VALID_TASK_TRANSITIONS[TaskStatus.RUNNING]
    assert TaskStatus.WAITING in VALID_TASK_TRANSITIONS[TaskStatus.REVIEWING]


def test_waiting_transitions_to():
    allowed = VALID_TASK_TRANSITIONS[TaskStatus.WAITING]
    assert TaskStatus.PLANNING in allowed
    assert TaskStatus.RUNNING in allowed
    assert TaskStatus.REVIEWING in allowed


def test_task_target_ref():
    task = Task(
        id="t1", project="p", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test", target_ref="v3",
    )
    assert task.target_ref == "v3"


def test_task_target_ref_default_none():
    task = Task(
        id="t1", project="p", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
    )
    assert task.target_ref is None


def test_route_result_target_ref():
    result = RouteResult(project="master", target_ref="v3")
    assert result.target_ref == "v3"


def test_route_result_target_ref_default_none():
    result = RouteResult(project="master")
    assert result.target_ref is None
