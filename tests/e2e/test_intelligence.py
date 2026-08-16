"""E2E scenarios 23-25: Experience recording & learning extraction."""
from __future__ import annotations

import pytest

from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceCategory, ExperienceRecorder
from master.intelligence.learnings import LearningExtractor


@pytest.fixture
async def wired(tmp_path):
    store = Store(tmp_path / "test.db")
    await store.open()
    await initialize(store)
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    recorder = ExperienceRecorder(store, bus)
    extractor = LearningExtractor(store, bus, inbox, recorder)
    yield store, bus, recorder, extractor
    await store.close()


@pytest.mark.asyncio
async def test_experience_recorded(wired):
    """Scenario 23: user correction captured in experiences table with correct role/project."""
    store, bus, recorder, extractor = wired

    exp = await recorder.record(
        project="myapp",
        role="worker",
        category=ExperienceCategory.CORRECTION,
        content="use composition over inheritance in myapp models",
        source_task_id="t1",
    )

    assert exp.id is not None
    assert exp.project == "myapp"
    assert exp.role == "worker"
    assert exp.category == ExperienceCategory.CORRECTION.value
    assert "composition" in exp.content
    assert exp.source_task_id == "t1"

    row = await store.fetch_one("SELECT * FROM experiences WHERE id = ?", (exp.id,))
    assert row is not None
    assert row["project"] == "myapp"
    assert row["role"] == "worker"

    events = await bus.query(types=[EventType.EXPERIENCE_RECORDED])
    assert len(events) == 1
    assert events[0].data["role"] == "worker"


@pytest.mark.asyncio
async def test_learning_extracted(wired):
    """Scenario 24: 2+ similar experiences → candidate learning → confirm → active."""
    store, bus, recorder, extractor = wired

    exp1 = await recorder.record(
        project="myapp", role="worker",
        category=ExperienceCategory.CORRECTION,
        content="always use composition pattern in myapp",
    )
    exp2 = await recorder.record(
        project="myapp", role="worker",
        category=ExperienceCategory.CORRECTION,
        content="prefer composition pattern over inheritance",
    )

    learning = await extractor.check_for_learning(exp2)
    assert learning is not None
    assert not learning.confirmed
    assert "composition" in learning.content.lower() or "pattern" in learning.content.lower()

    await extractor.confirm(learning.id)

    row = await store.fetch_one("SELECT * FROM learnings WHERE id = ?", (learning.id,))
    assert row is not None
    assert row["confirmed"] == 1

    events = await bus.query(types=[EventType.LEARNING_EXTRACTED, EventType.LEARNING_CONFIRMED])
    types = {e.type for e in events}
    assert EventType.LEARNING_EXTRACTED in types
    assert EventType.LEARNING_CONFIRMED in types


@pytest.mark.asyncio
async def test_learning_applied(wired):
    """Scenario 25: active learning appears in prompt text for matching project/role."""
    store, bus, recorder, extractor = wired

    exp1 = await recorder.record(
        project="myapp", role="planner",
        category=ExperienceCategory.CORRECTION,
        content="batch all clarifying questions together",
    )
    exp2 = await recorder.record(
        project="myapp", role="planner",
        category=ExperienceCategory.CORRECTION,
        content="batch clarifying questions, do not ask one at a time",
    )

    learning = await extractor.check_for_learning(exp2)
    assert learning is not None
    await extractor.confirm(learning.id)

    prompt_text = await extractor.active_for_prompt("myapp", "planner")
    assert "## Learned Guidelines" in prompt_text
    assert "batch" in prompt_text.lower() or "clarifying" in prompt_text.lower()

    other_prompt = await extractor.active_for_prompt("other-project", "worker")
    assert "batch" not in other_prompt.lower()


@pytest.mark.asyncio
async def test_learning_rejected(wired):
    """Rejected learnings are removed and don't appear in prompts."""
    store, bus, recorder, extractor = wired

    exp1 = await recorder.record(
        project="myapp", role="worker",
        category=ExperienceCategory.CORRECTION,
        content="always add verbose logging",
    )
    exp2 = await recorder.record(
        project="myapp", role="worker",
        category=ExperienceCategory.CORRECTION,
        content="add verbose logging to all handlers",
    )

    learning = await extractor.check_for_learning(exp2)
    assert learning is not None
    await extractor.reject(learning.id)

    row = await store.fetch_one("SELECT * FROM learnings WHERE id = ?", (learning.id,))
    assert row is None

    prompt = await extractor.active_for_prompt("myapp", "worker")
    assert "verbose" not in prompt.lower()


@pytest.mark.asyncio
async def test_single_experience_no_learning(wired):
    """One experience alone does not produce a learning."""
    store, bus, recorder, extractor = wired

    exp = await recorder.record(
        project="myapp", role="worker",
        category=ExperienceCategory.USER_INPUT,
        content="unique observation about xyz",
    )

    learning = await extractor.check_for_learning(exp)
    assert learning is None
