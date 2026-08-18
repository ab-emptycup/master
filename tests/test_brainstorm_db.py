from __future__ import annotations

from pathlib import Path

import pytest

from master.db.schema import initialize
from master.db.store import Store


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


async def test_brainstorm_sessions_table_exists(store: Store) -> None:
    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "researching"),
    )
    row = await store.fetch_one(
        "SELECT * FROM brainstorm_sessions WHERE id = ?", ("bs-1",)
    )
    assert row is not None
    assert row["project"] == "myapp"
    assert row["topic"] == "caching"


async def test_brainstorm_rounds_table_exists(store: Store) -> None:
    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "researching"),
    )
    await store.execute(
        "INSERT INTO brainstorm_rounds (id, session_id, round_number, context, questions) "
        "VALUES (?, ?, ?, ?, ?)",
        ("r-1", "bs-1", 1, "found patterns", "[]"),
    )
    row = await store.fetch_one(
        "SELECT * FROM brainstorm_rounds WHERE id = ?", ("r-1",)
    )
    assert row is not None
    assert row["session_id"] == "bs-1"
    assert row["round_number"] == 1


async def test_brainstorm_rounds_fk_enforced(store: Store) -> None:
    with pytest.raises(Exception):
        await store.execute(
            "INSERT INTO brainstorm_rounds (id, session_id, round_number, context, questions) "
            "VALUES (?, ?, ?, ?, ?)",
            ("r-1", "nonexistent", 1, "context", "[]"),
        )


async def test_create_review_card(store: Store) -> None:
    from master.events.bus import EventBus
    from master.inbox.manager import InboxManager

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "Cache entries are...")
    assert isinstance(card_id, str)

    row = await store.fetch_one("SELECT * FROM review_cards WHERE id = ?", (card_id,))
    assert row is not None
    assert row["session_id"] == "bs-1"
    assert row["section_title"] == "Data Flow"
    assert row["content"] == "Cache entries are..."
    assert row["status"] == "pending"


async def test_submit_review_approve(store: Store) -> None:
    from master.events.bus import EventBus
    from master.inbox.manager import InboxManager

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "content")
    await inbox.submit_review(card_id, "")

    row = await store.fetch_one("SELECT * FROM review_cards WHERE id = ?", (card_id,))
    assert row["status"] == "answered"
    assert row["feedback"] == ""


async def test_submit_review_with_feedback(store: Store) -> None:
    from master.events.bus import EventBus
    from master.inbox.manager import InboxManager

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "content")
    await inbox.submit_review(card_id, "add error handling section")

    row = await store.fetch_one("SELECT * FROM review_cards WHERE id = ?", (card_id,))
    assert row["status"] == "answered"
    assert row["feedback"] == "add error handling section"


async def test_wait_for_review_resolves(store: Store) -> None:
    import asyncio

    from master.events.bus import EventBus
    from master.inbox.manager import InboxManager

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "content")

    async def review_later():
        await asyncio.sleep(0.05)
        await inbox.submit_review(card_id, "looks good")

    asyncio.create_task(review_later())
    feedback = await inbox.wait_for_review(card_id, timeout=2.0)
    assert feedback == "looks good"
