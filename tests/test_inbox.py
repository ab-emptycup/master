from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from master.core.entities import Answer, Question
from master.core.enums import InboxStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    # Insert a dummy task so foreign key on inbox works
    await s.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("task-1", "myapp", "planning", "feature", "test task"),
    )
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


def _make_questions() -> list[Question]:
    return [
        Question(
            text="Session storage?",
            options=("JWT", "opaque", "other"),
            recommended=0,
            followups={0: ("Token expiry?",)},
        ),
        Question(
            text="Database?",
            options=("Postgres", "SQLite"),
            recommended=1,
            followups={},
        ),
    ]


async def test_create_card_returns_id(inbox: InboxManager) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    assert isinstance(card_id, str)
    assert len(card_id) > 0


async def test_create_card_persists_to_db(inbox: InboxManager, store: Store) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    row = await store.fetch_one("SELECT * FROM inbox WHERE id = ?", (card_id,))
    assert row is not None
    assert row["task_id"] == "task-1"
    assert row["status"] == "pending"


async def test_pending_returns_cards(inbox: InboxManager) -> None:
    await inbox.create_card("task-1", _make_questions())
    cards = await inbox.pending()
    assert len(cards) == 1
    assert cards[0].task_id == "task-1"
    assert len(cards[0].questions) == 2


async def test_pending_filters_by_task(inbox: InboxManager, store: Store) -> None:
    # Add another task
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("task-2", "myapp", "planning", "feature", "other task"),
    )
    await inbox.create_card("task-1", _make_questions())
    await inbox.create_card("task-2", [_make_questions()[0]])

    cards_1 = await inbox.pending(task_id="task-1")
    assert len(cards_1) == 1
    cards_2 = await inbox.pending(task_id="task-2")
    assert len(cards_2) == 1
    all_cards = await inbox.pending()
    assert len(all_cards) == 2


async def test_answer_updates_card(inbox: InboxManager) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    answers = [
        Answer(question_index=0, selected_option=0),
        Answer(question_index=1, selected_option=1, clarification="prefer embedded"),
    ]
    await inbox.answer(card_id, answers)

    cards = await inbox.pending()
    assert len(cards) == 0  # no longer pending


async def test_answer_stores_answers(inbox: InboxManager, store: Store) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    answers = [
        Answer(question_index=0, selected_option=0),
    ]
    await inbox.answer(card_id, answers)

    row = await store.fetch_one("SELECT * FROM inbox WHERE id = ?", (card_id,))
    assert row["status"] == "answered"
    assert row["answers"] is not None


async def test_create_card_emits_event(inbox: InboxManager, bus: EventBus) -> None:
    events = []

    async def capture(ev):
        events.append(ev)

    bus.subscribe(capture)
    await inbox.create_card("task-1", _make_questions())
    assert any(e.type == EventType.QUESTIONS_QUEUED for e in events)


async def test_answer_emits_event(inbox: InboxManager, bus: EventBus) -> None:
    events = []

    async def capture(ev):
        events.append(ev)

    bus.subscribe(capture)
    card_id = await inbox.create_card("task-1", _make_questions())
    await inbox.answer(card_id, [Answer(question_index=0, selected_option=0)])
    assert any(e.type == EventType.QUESTIONS_ANSWERED for e in events)


async def test_wait_for_answer_resolves(inbox: InboxManager) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    answers = [Answer(question_index=0, selected_option=1)]

    async def answer_later():
        await asyncio.sleep(0.05)
        await inbox.answer(card_id, answers)

    asyncio.create_task(answer_later())
    result = await inbox.wait_for_answer(card_id, timeout=2.0)
    assert len(result) == 1
    assert result[0].selected_option == 1


async def test_wait_for_answer_timeout(inbox: InboxManager) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    with pytest.raises(asyncio.TimeoutError):
        await inbox.wait_for_answer(card_id, timeout=0.05)


async def test_get_card_returns_full_card(inbox: InboxManager) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    card = await inbox.get_card(card_id)
    assert card is not None
    assert card.id == card_id
    assert card.status == InboxStatus.PENDING
    assert len(card.questions) == 2
    assert card.questions[0].text == "Session storage?"
    assert card.questions[0].options == ("JWT", "opaque", "other")
    assert card.questions[0].recommended == 0


async def test_answer_cleans_waiter(inbox: InboxManager) -> None:
    """Answering a card removes its waiter entry."""
    card_id = await inbox.create_card("task-1", _make_questions())
    assert card_id in inbox._waiters
    await inbox.answer(card_id, [Answer(question_index=0, selected_option=0)])
    assert card_id not in inbox._waiters


async def test_wait_for_answer_timeout_cleans_waiter(inbox: InboxManager) -> None:
    """Timing out on wait_for_answer removes the waiter entry."""
    card_id = await inbox.create_card("task-1", _make_questions())
    assert card_id in inbox._waiters
    with pytest.raises(asyncio.TimeoutError):
        await inbox.wait_for_answer(card_id, timeout=0.05)
    assert card_id not in inbox._waiters


async def test_answer_serialization_preserves_selected_options(
    inbox: InboxManager, store: Store
) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    answers = [
        Answer(question_index=0, selected_options=(0, 2), clarification="both"),
    ]
    await inbox.answer(card_id, answers)
    card = await inbox.get_card(card_id)
    assert card.answers[0].selected_options == (0, 2)
    assert card.answers[0].clarification == "both"


async def test_question_descriptions_round_trip(inbox: InboxManager) -> None:
    questions = [
        Question(
            text="Cache strategy?",
            options=("LRU", "Write-through"),
            descriptions=("Fast reads, stale risk", "Consistent, slower writes"),
            recommended=0,
        ),
    ]
    card_id = await inbox.create_card("task-1", questions)
    card = await inbox.get_card(card_id)
    assert card.questions[0].descriptions == ("Fast reads, stale risk", "Consistent, slower writes")


async def test_question_descriptions_default_round_trip(inbox: InboxManager) -> None:
    questions = [Question(text="Q?", options=("a", "b"), recommended=0)]
    card_id = await inbox.create_card("task-1", questions)
    card = await inbox.get_card(card_id)
    assert card.questions[0].descriptions == ()


async def test_create_card_with_context(inbox: InboxManager) -> None:
    card_id = await inbox.create_card(
        "task-1", _make_questions(),
        context="Research found 3 patterns",
        source_type="brainstorm",
        session_id="bs-1",
    )
    card = await inbox.get_card(card_id)
    assert card.context == "Research found 3 patterns"
    assert card.source_type == "brainstorm"
    assert card.session_id == "bs-1"
