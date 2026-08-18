from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import ProjectConfig
from master.core.entities import Answer, Session
from master.core.enums import BrainstormStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.harness.brainstorm import BrainstormPool
from master.inbox.manager import InboxManager
from master.sessions.pool import SessionPool


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.acquire = AsyncMock(return_value=Session(id="s-1", role="researcher"))
    pool.release = AsyncMock()
    return pool


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir(exist_ok=True)
    return ProjectConfig(name="myapp", path=p)


@pytest.mark.timeout(10)
async def test_full_brainstorm_flow(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    """Complete flow: 2 question rounds → spec → done."""
    call_count = 0

    async def mock_send(session_id, prompt, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "The codebase has no caching. The data layer uses direct DB queries.",
                "questions": [
                    {"text": "Cache strategy?", "options": ["LRU", "Write-through"],
                     "descriptions": ["Fast reads", "Consistent"], "recommended": 0},
                    {"text": "Cache location?", "options": ["Service", "Repository"],
                     "descriptions": ["Near business logic", "Transparent"],
                     "recommended": 0},
                ],
                "phase": "questioning",
            })
        elif call_count == 2:
            return json.dumps({
                "context": "Based on LRU + service layer choice, TTL-based invalidation fits best.",
                "questions": [
                    {"text": "TTL duration?", "options": ["5min", "15min", "1hr"],
                     "descriptions": ["Fresh", "Balanced", "Stale risk"],
                     "recommended": 1},
                ],
                "phase": "questioning",
            })
        else:
            return json.dumps({
                "context": "Design complete.",
                "questions": [],
                "phase": "done",
                "spec": "# Caching Design\n\n## Strategy\nLRU with 15min TTL at service layer.\n",
            })

    mock_pool.send = AsyncMock(side_effect=mock_send)

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox,
        session_pool=mock_pool, data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    assert session.status == BrainstormStatus.RESEARCHING

    async def answer_round(expected_q_count: int, selections: list[int]):
        for _ in range(100):
            cards = await inbox.pending()
            if cards:
                break
            await asyncio.sleep(0.05)
        assert cards, "No cards appeared"
        card = cards[-1]
        assert len(card.questions) == expected_q_count
        answers = [Answer(question_index=i, selected_option=s) for i, s in enumerate(selections)]
        await inbox.answer(card.id, answers)

    await answer_round(2, [0, 0])
    await answer_round(1, [1])

    # Wait for completion
    for _ in range(100):
        row = await store.fetch_one(
            "SELECT status FROM brainstorm_sessions WHERE id = ?",
            (session.session_id,),
        )
        if row and row["status"] == BrainstormStatus.DONE.value:
            break
        await asyncio.sleep(0.05)
    assert row["status"] == BrainstormStatus.DONE.value

    # Verify spec was written
    spec_path = tmp_path / "data" / "plans" / "caching.md"
    assert spec_path.exists()
    content = spec_path.read_text()
    assert "LRU" in content
    assert "15min" in content

    # Verify rounds were persisted
    rounds = await store.fetch_all(
        "SELECT * FROM brainstorm_rounds ORDER BY round_number"
    )
    assert len(rounds) >= 2

    # Verify events were emitted
    events = await bus.query(types=[EventType.BRAINSTORM_STARTED])
    assert len(events) >= 1
    completed = await bus.query(types=[EventType.BRAINSTORM_COMPLETED])
    assert len(completed) >= 1


@pytest.mark.timeout(10)
async def test_brainstorm_cancel(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    """Cancelling a brainstorm session stops it."""
    # LLM hangs (never responds) to simulate long research
    mock_pool.send = AsyncMock(side_effect=asyncio.CancelledError)

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox,
        session_pool=mock_pool, data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    await asyncio.sleep(0.1)
    await pool.cancel(session.session_id)

    assert len(pool.active()) == 0
    row = await store.fetch_one(
        "SELECT status FROM brainstorm_sessions WHERE id = ?",
        (session.session_id,),
    )
    assert row["status"] == "cancelled"


@pytest.mark.timeout(10)
async def test_brainstorm_multiple_parallel_sessions(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    """Two brainstorm sessions for different projects can run concurrently."""
    hang = asyncio.Event()

    async def mock_send(session_id, prompt, **kw):
        await hang.wait()
        return json.dumps({"context": "", "questions": [], "phase": "done", "spec": "# Spec"})

    mock_pool.send = AsyncMock(side_effect=mock_send)

    other_project = ProjectConfig(name="other", path=tmp_path / "other")
    (tmp_path / "other").mkdir()

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox,
        session_pool=mock_pool, data_dir=tmp_path / "data",
    )
    session_a = await pool.start(project, "caching")
    session_b = await pool.start(other_project, "logging")

    active = pool.active()
    assert len(active) == 2
    ids = {s.session_id for s in active}
    assert {session_a.session_id, session_b.session_id} == ids

    myapp_active = pool.active(project="myapp")
    assert len(myapp_active) == 1
    assert myapp_active[0].topic == "caching"

    other_active = pool.active(project="other")
    assert len(other_active) == 1
    assert other_active[0].topic == "logging"

    hang.set()
    await pool.cancel(session_a.session_id)
    await pool.cancel(session_b.session_id)
