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
from master.harness.brainstorm import BrainstormPool, BrainstormRunner
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder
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
def experiences(store: Store, bus: EventBus) -> ExperienceRecorder:
    return ExperienceRecorder(store, bus)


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


async def _answer_when_ready(
    inbox: InboxManager, answers: list[Answer], *, clarification: str = "",
) -> None:
    cards = await inbox.pending()
    while not cards:
        await asyncio.sleep(0.02)
        cards = await inbox.pending()
    await inbox.answer(cards[-1].id, answers)


async def test_brainstorm_records_experience_on_answer(
    store, bus, inbox, experiences, mock_pool, project, tmp_path,
) -> None:
    call_count = 0

    async def mock_send(session_id, prompt, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found patterns.",
                "questions": [{"text": "Strategy?", "options": ["LRU", "LFU"],
                              "descriptions": ["fast", "accurate"], "recommended": 0}],
                "phase": "questioning",
            })
        return json.dumps({"context": "", "questions": [], "phase": "done", "spec": "# Spec"})

    mock_pool.send = AsyncMock(side_effect=mock_send)

    session = BrainstormSession(
        session_id="bs-pref", project="myapp", topic="caching",
        status=BrainstormStatus.RESEARCHING,
    )

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data", experiences=experiences,
    )

    asyncio.create_task(
        _answer_when_ready(inbox, [Answer(question_index=0, selected_option=0)])
    )
    await runner.run()

    rows = await store.fetch_all(
        "SELECT * FROM experiences WHERE category = ?", ("brainstorm_choice",)
    )
    assert len(rows) == 1
    row = rows[0]
    assert "Strategy?" in row["content"]
    assert "LRU" in row["content"]
    assert "LFU" in row["content"]
    assert row["project"] == "myapp"
    assert row["role"] == "researcher"


async def test_brainstorm_experience_content_includes_clarification(
    store, bus, inbox, experiences, mock_pool, project, tmp_path,
) -> None:
    call_count = 0

    async def mock_send(session_id, prompt, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found patterns.",
                "questions": [{"text": "Storage?", "options": ["Redis", "Memory"],
                              "descriptions": ["shared", "local"], "recommended": 0}],
                "phase": "questioning",
            })
        return json.dumps({"context": "", "questions": [], "phase": "done", "spec": "# Spec"})

    mock_pool.send = AsyncMock(side_effect=mock_send)

    session = BrainstormSession(
        session_id="bs-pref-2", project="myapp", topic="caching",
        status=BrainstormStatus.RESEARCHING,
    )

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data", experiences=experiences,
    )

    answer = Answer(question_index=0, selected_option=1, clarification="need offline support")
    asyncio.create_task(_answer_when_ready(inbox, [answer]))
    await runner.run()

    rows = await store.fetch_all(
        "SELECT * FROM experiences WHERE category = ?", ("brainstorm_choice",)
    )
    assert len(rows) == 1
    assert "need offline support" in rows[0]["content"]


async def test_brainstorm_without_experiences_recorder_does_not_error(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    call_count = 0

    async def mock_send(session_id, prompt, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found patterns.",
                "questions": [{"text": "Strategy?", "options": ["LRU", "LFU"],
                              "descriptions": ["fast", "accurate"], "recommended": 0}],
                "phase": "questioning",
            })
        return json.dumps({"context": "", "questions": [], "phase": "done", "spec": "# Spec"})

    mock_pool.send = AsyncMock(side_effect=mock_send)

    session = BrainstormSession(
        session_id="bs-no-exp", project="myapp", topic="caching",
        status=BrainstormStatus.RESEARCHING,
    )

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )

    asyncio.create_task(
        _answer_when_ready(inbox, [Answer(question_index=0, selected_option=0)])
    )
    await runner.run()

    rows = await store.fetch_all("SELECT * FROM experiences")
    assert len(rows) == 0


async def test_brainstorm_pool_passes_experiences_through(
    store, bus, inbox, experiences, mock_pool, project, tmp_path,
) -> None:
    call_count = 0

    async def mock_send(session_id, prompt, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found patterns.",
                "questions": [{"text": "Strategy?", "options": ["LRU", "LFU"],
                              "descriptions": ["fast", "accurate"], "recommended": 0}],
                "phase": "questioning",
            })
        return json.dumps({"context": "", "questions": [], "phase": "done", "spec": "# Spec"})

    mock_pool.send = AsyncMock(side_effect=mock_send)

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox,
        session_pool=mock_pool, data_dir=tmp_path / "data",
        experiences=experiences,
    )
    await pool.start(project, "caching")

    asyncio.create_task(
        _answer_when_ready(inbox, [Answer(question_index=0, selected_option=0)])
    )

    for _ in range(100):
        rows = await store.fetch_all(
            "SELECT * FROM experiences WHERE category = ?", ("brainstorm_choice",)
        )
        if rows:
            break
        await asyncio.sleep(0.05)

    assert len(rows) >= 1
