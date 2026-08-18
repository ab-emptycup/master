from __future__ import annotations

from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.intelligence.experiences import ExperienceRecorder, ExperienceCategory


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def recorder(store: Store, bus: EventBus) -> ExperienceRecorder:
    return ExperienceRecorder(store, bus)


@pytest.mark.asyncio
async def test_record_persists(recorder: ExperienceRecorder, store: Store) -> None:
    exp = await recorder.record(
        "myapp", "worker", ExperienceCategory.CORRECTION,
        "use composition not inheritance", source_task_id="t1",
    )
    assert exp.id
    row = await store.fetch_one("SELECT * FROM experiences WHERE id = ?", (exp.id,))
    assert row is not None
    assert row["content"] == "use composition not inheritance"


@pytest.mark.asyncio
async def test_record_emits_event(recorder: ExperienceRecorder, bus: EventBus) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "test")
    events = await bus.query(types=[EventType.EXPERIENCE_RECORDED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_query_by_project(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "a")
    await recorder.record("other", "worker", ExperienceCategory.CORRECTION, "b")
    results = await recorder.query(project="myapp")
    assert len(results) == 1
    assert results[0].project == "myapp"


@pytest.mark.asyncio
async def test_query_by_role(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "a")
    await recorder.record("myapp", "planner", ExperienceCategory.CORRECTION, "b")
    results = await recorder.query(role="worker")
    assert len(results) == 1


@pytest.mark.asyncio
async def test_query_by_category(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "a")
    await recorder.record("myapp", "worker", ExperienceCategory.BACK_AND_FORTH, "b")
    results = await recorder.query(category=ExperienceCategory.CORRECTION)
    assert len(results) == 1


@pytest.mark.asyncio
async def test_similar_finds_matching(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "always run lint")
    results = await recorder.similar("composition inheritance", limit=2)
    assert len(results) == 2


@pytest.mark.asyncio
async def test_experience_category_values() -> None:
    expected = {
        "correction", "back_and_forth", "user_input", "review_finding",
        "worker_outcome", "brainstorm_choice",
    }
    assert {c.value for c in ExperienceCategory} == expected
