from __future__ import annotations

from pathlib import Path

import pytest

from master.core.entities import Experience
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder, ExperienceCategory
from master.intelligence.learnings import LearningExtractor


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        await s.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "done", "feature", "test"),
        )
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def recorder(store: Store, bus: EventBus) -> ExperienceRecorder:
    return ExperienceRecorder(store, bus)


@pytest.fixture
def extractor(store, bus, inbox, recorder) -> LearningExtractor:
    return LearningExtractor(store, bus, inbox, recorder)


@pytest.mark.asyncio
async def test_no_learning_from_single_experience(
    extractor: LearningExtractor, recorder: ExperienceRecorder,
) -> None:
    exp = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition")
    result = await extractor.check_for_learning(exp)
    assert result is None


@pytest.mark.asyncio
async def test_learning_candidate_from_matching_experiences(
    extractor: LearningExtractor, recorder: ExperienceRecorder,
) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    exp2 = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    result = await extractor.check_for_learning(exp2)
    assert result is not None
    assert not result.confirmed


@pytest.mark.asyncio
async def test_confirm_activates_learning(
    extractor: LearningExtractor, recorder: ExperienceRecorder, store: Store,
) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    exp2 = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    learning = await extractor.check_for_learning(exp2)
    assert learning is not None
    await extractor.confirm(learning.id)
    row = await store.fetch_one("SELECT confirmed FROM learnings WHERE id = ?", (learning.id,))
    assert row["confirmed"] == 1


@pytest.mark.asyncio
async def test_reject_removes_learning(
    extractor: LearningExtractor, recorder: ExperienceRecorder, store: Store, bus: EventBus,
) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    exp2 = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    learning = await extractor.check_for_learning(exp2)
    assert learning is not None
    await extractor.reject(learning.id)
    events = await bus.query(types=[EventType.LEARNING_REJECTED])
    assert len(events) >= 1
    row = await store.fetch_one("SELECT * FROM learnings WHERE id = ?", (learning.id,))
    assert row is None


@pytest.mark.asyncio
async def test_active_for_prompt_returns_confirmed_only(
    extractor: LearningExtractor, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed) VALUES (?, ?, ?, ?, ?)",
        ("l1", "myapp", "worker", "always use composition", 1),
    )
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed) VALUES (?, ?, ?, ?, ?)",
        ("l2", "myapp", "worker", "unconfirmed guideline", 0),
    )
    prompt = await extractor.active_for_prompt("myapp", "worker")
    assert "composition" in prompt
    assert "unconfirmed" not in prompt


@pytest.mark.asyncio
async def test_active_for_prompt_includes_global_learnings(
    extractor: LearningExtractor, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed) VALUES (?, ?, ?, ?, ?)",
        ("l1", None, None, "batch all questions", 1),
    )
    prompt = await extractor.active_for_prompt("myapp", "worker")
    assert "batch" in prompt
