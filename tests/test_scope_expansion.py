"""Tests for agent scope expansion at scope boundary."""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.adapters.base import (
    DesignResult,
    ExploreResult,
    ImplementResult,
    PlanResult,
    ReviewResult,
)
from master.core.enums import TaskStatus
from master.core.entities import Task, Answer, Question
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.inbox.manager import InboxManager
from master.roles.agent import Agent, ProjectConfig, TaskResult
from master.worktree.manager import WorktreeManager

VALID_PHASES = ("explore", "design", "plan", "implement", "review")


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
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def mock_worktrees(tmp_path: Path) -> AsyncMock:
    wt = AsyncMock(spec=WorktreeManager)
    wt_path = tmp_path / "worktree"
    wt_path.mkdir()
    wt.create = AsyncMock(return_value=wt_path)
    wt.rebase = AsyncMock(return_value=MagicMock(success=True, conflicts=[]))
    wt.fast_forward = AsyncMock(return_value=["file.py"])
    wt._detect_parent_branch = AsyncMock(return_value="main")
    wt.cleanup = AsyncMock()
    return wt


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir()
    return ProjectConfig(name="myapp", path=p)


def _make_task(scope=("explore",), summary="investigate auth"):
    return Task(
        id="t1", project="myapp",
        status=TaskStatus.QUEUED,
        summary=summary,
        scope=scope,
    )


async def _insert_task(store, task):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) "
        "VALUES (?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.summary),
    )


def test_next_phases_after_explore():
    """After explore, available next phases are design, plan, implement."""
    from master.roles.agent import _next_phase_options
    options = _next_phase_options("explore")
    assert "Design a solution" in [o[0] for o in options]
    assert "Implement a fix" in [o[0] for o in options]
    assert "Done" in [o[0] for o in options]


def test_next_phases_after_design():
    from master.roles.agent import _next_phase_options
    options = _next_phase_options("design")
    assert "Plan implementation" in [o[0] for o in options]
    assert "Implement a fix" in [o[0] for o in options]


def test_next_phases_after_plan():
    from master.roles.agent import _next_phase_options
    options = _next_phase_options("plan")
    assert "Implement a fix" in [o[0] for o in options]


@pytest.mark.asyncio
async def test_scope_expansion_asked_when_exhausted(
    store, bus, inbox, mock_worktrees, project,
):
    """When scope runs out, agent asks user what's next."""
    from master.adapters.base import ModelAdapter

    adapter = AsyncMock(spec=ModelAdapter)
    # Explore phase returns an ExploreResult (scope exhausted)
    adapter.explore = AsyncMock(return_value=ExploreResult(summary="found the issue"))
    adapter.shutdown = AsyncMock()

    task = _make_task(scope=("explore",))
    await _insert_task(store, task)

    agent = Agent(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )

    # Auto-answer both cards: brief review then "Done"
    async def auto_answer():
        answered = set()
        for _ in range(20):
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
            for card in cards:
                if card.id in answered:
                    continue
                answers = [
                    Answer(question_index=i, selected_option=0)
                    for i in range(len(card.questions))
                ]
                await inbox.answer(card.id, answers)
                answered.add(card.id)

    with patch("master.roles.agent.create_adapter", return_value=adapter):
        asyncio.create_task(auto_answer())
        result = await agent.run(task)

    assert result.success


@pytest.mark.asyncio
async def test_brief_notes_forwarded_as_feedback(
    store, bus, inbox, mock_worktrees, project,
):
    """Notes the user adds on the brief card must reach the adapter as feedback."""
    from master.adapters.base import ModelAdapter

    adapter = AsyncMock(spec=ModelAdapter)
    adapter.explore = AsyncMock(return_value=ExploreResult(summary="## Gaps\nNo cache"))
    adapter.design = AsyncMock(return_value=DesignResult(summary="design done"))
    adapter.shutdown = AsyncMock()
    adapter._pending_feedback = []
    adapter.send_feedback = MagicMock(side_effect=lambda m: adapter._pending_feedback.append(m))

    task = _make_task(scope=("explore",))
    await _insert_task(store, task)

    agent = Agent(
        store, bus, worktrees=mock_worktrees, inbox=inbox, project=project,
        backend="claude", model="claude-sonnet-5",
    )

    async def auto_answer_with_notes():
        answered = set()
        card_count = 0
        for _ in range(40):
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
            for card in cards:
                if card.id in answered:
                    continue
                card_count += 1
                if card_count == 1:
                    # Brief card — add notes
                    answers = [
                        Answer(
                            question_index=i,
                            selected_option=None,
                            clarification="also consider Redis" if i == 0 else "",
                        )
                        for i in range(len(card.questions))
                    ]
                elif card_count == 2:
                    # "What next?" card — select "Design a solution"
                    design_idx = next(
                        (j for j, q in enumerate(card.questions[0].options)
                         if "design" in q.lower()),
                        0,
                    )
                    answers = [Answer(question_index=0, selected_option=design_idx)]
                else:
                    # Any further cards — pick "Done"
                    done_idx = next(
                        (j for j, opt in enumerate(card.questions[0].options)
                         if "done" in opt.lower()),
                        0,
                    )
                    answers = [Answer(question_index=0, selected_option=done_idx)]
                await inbox.answer(card.id, answers)
                answered.add(card.id)

    with patch("master.roles.agent.create_adapter", return_value=adapter):
        asyncio.create_task(auto_answer_with_notes())
        result = await agent.run(task)

    # The brief notes must have been forwarded as feedback
    assert any("also consider Redis" in msg for msg in adapter._pending_feedback), (
        f"brief notes not forwarded as feedback: {adapter._pending_feedback}"
    )
