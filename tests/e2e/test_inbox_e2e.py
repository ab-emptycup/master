"""E2E scenarios 18-19: Inbox compound card interactions."""
from __future__ import annotations

import pytest

from master.core.enums import InboxStatus
from master.core.entities import Answer, Question
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager


@pytest.fixture
async def wired(tmp_path):
    store = Store(tmp_path / "test.db")
    await store.open()
    await initialize(store)
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    # Create task rows that inbox FK references
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("task-auth", "myapp", "queued", "feature", "add auth"),
    )
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("task-1", "myapp", "queued", "feature", "test task"),
    )
    yield store, bus, inbox
    await store.close()


@pytest.mark.asyncio
async def test_compound_card_answered(wired):
    """Scenario 18: multiple questions, user answers all, planner can proceed."""
    store, bus, inbox = wired

    questions = [
        Question(text="Session storage?", options=("JWT", "opaque", "other"), recommended=0, followups={}),
        Question(text="Token expiry?", options=("1h", "24h", "custom"), recommended=0, followups={}),
    ]
    card_id = await inbox.create_card("task-auth", questions)

    pending = await inbox.pending(task_id="task-auth")
    assert len(pending) == 1
    assert len(pending[0].questions) == 2
    assert pending[0].status == InboxStatus.PENDING

    answers = [
        Answer(question_index=0, selected_option=0),
        Answer(question_index=1, selected_option=1),
    ]
    await inbox.answer(card_id, answers)

    card = await inbox.get_card(card_id)
    assert card is not None
    assert card.status == InboxStatus.ANSWERED
    assert len(card.answers) == 2
    assert card.answers[0].selected_option == 0
    assert card.answers[1].selected_option == 1

    pending_after = await inbox.pending(task_id="task-auth")
    assert len(pending_after) == 0

    events = await bus.query(types=[EventType.QUESTIONS_QUEUED, EventType.QUESTIONS_ANSWERED])
    assert len(events) == 2
    types = {e.type for e in events}
    assert EventType.QUESTIONS_QUEUED in types
    assert EventType.QUESTIONS_ANSWERED in types


@pytest.mark.asyncio
async def test_non_recommended_choice(wired):
    """Scenario 19: user picks non-default option, card still records it correctly."""
    store, bus, inbox = wired

    questions = [
        Question(
            text="Auth method?",
            options=("JWT", "opaque", "custom"),
            recommended=0,
            followups={0: ("Use RS256 or HS256?",)},
        ),
    ]
    card_id = await inbox.create_card("task-auth", questions)

    answers = [Answer(question_index=0, selected_option=1, clarification="opaque for internal services")]
    await inbox.answer(card_id, answers)

    card = await inbox.get_card(card_id)
    assert card is not None
    assert card.status == InboxStatus.ANSWERED
    assert card.answers[0].selected_option == 1
    assert card.answers[0].clarification == "opaque for internal services"
    assert card.answers[0].selected_option != card.questions[0].recommended


@pytest.mark.asyncio
async def test_wait_for_answer(wired):
    """Verify async wait_for_answer resolves when card is answered."""
    import asyncio

    store, bus, inbox = wired

    questions = [Question(text="Pick one?", options=("A", "B"), recommended=0, followups={})]
    card_id = await inbox.create_card("task-1", questions)

    async def answer_later():
        await asyncio.sleep(0.05)
        await inbox.answer(card_id, [Answer(question_index=0, selected_option=0)])

    task = asyncio.create_task(answer_later())
    result = await inbox.wait_for_answer(card_id, timeout=2.0)
    await task

    assert len(result) == 1
    assert result[0].selected_option == 0
