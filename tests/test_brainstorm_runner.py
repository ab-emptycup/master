from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import ProjectConfig
from master.core.entities import Answer, BrainstormSession, Session
from master.core.enums import BrainstormStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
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
    fake_session = Session(id="s-r1", role="researcher")
    pool.acquire = AsyncMock(return_value=fake_session)
    pool.release = AsyncMock()
    pool.send = AsyncMock()
    return pool


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir(exist_ok=True)
    return ProjectConfig(name="myapp", path=p)


@pytest.fixture
def session() -> BrainstormSession:
    return BrainstormSession(
        session_id="bs-1", project="myapp",
        topic="caching", status=BrainstormStatus.RESEARCHING,
    )


async def test_runner_creates_session_in_db(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "Already designed",
        "questions": [],
        "phase": "done",
        "spec": "# Caching\nUse LRU.",
    }))

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    spec_path = await runner.run()
    assert spec_path.exists()
    assert "Caching" in spec_path.read_text()

    row = await store.fetch_one(
        "SELECT * FROM brainstorm_sessions WHERE id = ?", ("bs-1",)
    )
    assert row is not None
    assert row["project"] == "myapp"
    assert row["topic"] == "caching"


async def test_runner_questioning_round(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    call_count = 0

    async def mock_send(session_id, prompt, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found 3 cache patterns in the codebase.",
                "questions": [{
                    "text": "Which pattern?",
                    "options": ["LRU", "Write-through"],
                    "descriptions": ["Fast reads", "Consistent writes"],
                    "recommended": 0,
                }],
                "phase": "questioning",
            })
        else:
            return json.dumps({
                "context": "Design complete.",
                "questions": [],
                "phase": "done",
                "spec": "# Caching\nUse LRU per user choice.",
            })

    mock_pool.send = AsyncMock(side_effect=mock_send)

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )

    async def answer_question():
        await asyncio.sleep(0.1)
        cards = await inbox.pending()
        while not cards:
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
        card = cards[0]
        await inbox.answer(card.id, [Answer(question_index=0, selected_option=0)])

    asyncio.create_task(answer_question())
    spec_path = await runner.run()
    assert spec_path.exists()
    assert call_count == 2


async def test_runner_emits_brainstorm_events(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "", "questions": [], "phase": "done",
        "spec": "# Spec",
    }))

    events = []

    async def capture(ev):
        events.append(ev)
    bus.subscribe(capture)

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    await runner.run()

    event_types = {e.type for e in events}
    assert EventType.BRAINSTORM_STARTED in event_types
    assert EventType.BRAINSTORM_COMPLETED in event_types


async def test_runner_stores_rounds_in_db(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    call_count = 0

    async def mock_send(session_id, prompt, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found patterns.",
                "questions": [{"text": "Q?", "options": ["A", "B"],
                              "descriptions": [], "recommended": 0}],
                "phase": "questioning",
            })
        return json.dumps({
            "context": "", "questions": [], "phase": "done",
            "spec": "# Spec",
        })

    mock_pool.send = AsyncMock(side_effect=mock_send)

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )

    async def answer():
        await asyncio.sleep(0.1)
        cards = await inbox.pending()
        while not cards:
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
        await inbox.answer(cards[0].id, [Answer(question_index=0, selected_option=0)])

    asyncio.create_task(answer())
    await runner.run()

    rounds = await store.fetch_all(
        "SELECT * FROM brainstorm_rounds WHERE session_id = ?", ("bs-1",)
    )
    assert len(rounds) >= 1


async def test_runner_designing_no_questions_treated_as_done(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    """If LLM returns designing phase with no questions, treat as done."""
    from master.harness.brainstorm import BrainstormRunner

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "Design complete.",
        "questions": [],
        "phase": "designing",
        "spec": "# Spec\nDesigned.",
    }))
    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    spec_path = await runner.run()
    assert spec_path.exists()
    assert "Designed" in spec_path.read_text()


async def test_pool_start_creates_session(store, bus, inbox, mock_pool, project, tmp_path) -> None:
    from master.harness.brainstorm import BrainstormPool

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "", "questions": [], "phase": "done", "spec": "# Spec",
    }))

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    assert session.project == "myapp"
    assert session.topic == "caching"
    assert session.status == BrainstormStatus.RESEARCHING


async def test_pool_active_returns_sessions(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormPool

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "", "questions": [], "phase": "done", "spec": "# Spec",
    }))

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    await pool.start(project, "caching")
    await pool.start(project, "auth")
    active = pool.active()
    assert len(active) == 2


async def test_pool_active_filters_by_project(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormPool

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "", "questions": [], "phase": "done", "spec": "# Spec",
    }))

    other_project = ProjectConfig(name="other", path=tmp_path / "other")
    (tmp_path / "other").mkdir()

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    await pool.start(project, "caching")
    await pool.start(other_project, "logging")

    myapp_sessions = pool.active(project="myapp")
    assert len(myapp_sessions) == 1
    assert myapp_sessions[0].topic == "caching"


async def test_pool_cancel(store, bus, inbox, mock_pool, project, tmp_path) -> None:
    from master.harness.brainstorm import BrainstormPool

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "", "questions": [], "phase": "done", "spec": "# Spec",
    }))

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    await pool.cancel(session.session_id)
    assert len(pool.active()) == 0


async def test_pool_get_returns_session(store, bus, inbox, mock_pool, project, tmp_path) -> None:
    from master.harness.brainstorm import BrainstormPool

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "", "questions": [], "phase": "done", "spec": "# Spec",
    }))

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    assert pool.get(session.session_id) is session
    assert pool.get("nonexistent") is None
