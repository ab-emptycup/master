"""Tests for the ModelAdapter ABC and default ask_user implementation."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest


def test_model_adapter_is_abstract():
    from master.adapters.base import ModelAdapter

    with pytest.raises(TypeError):
        ModelAdapter(inbox=None, task_id="t1")


def test_result_types_are_frozen():
    from master.adapters.base import (
        DesignResult,
        ImplementResult,
        ExploreResult,
        PlanResult,
        ReviewResult,
    )

    e = ExploreResult(summary="found things")
    assert e.summary == "found things"
    with pytest.raises(AttributeError):
        e.summary = "nope"

    d = DesignResult(summary="designed")
    assert d.summary == "designed"

    p = PlanResult(summary="planned")
    assert not p.already_done

    x = ImplementResult(success=True, summary="done", files_changed=["a.py"])
    assert x.files_changed == ["a.py"]

    r = ReviewResult(approved=True)
    assert r.issues == []


# ---- Stub adapter for testing ask_user() ----

def _make_stub():
    from master.adapters.base import (
        DesignResult,
        ImplementResult,
        ExploreResult,
        ModelAdapter,
        PlanResult,
        ReviewResult,
    )

    class StubAdapter(ModelAdapter):
        def __init__(self):
            super().__init__(inbox=None, task_id="t1")
            self.called: list[str] = []

        async def explore(self, summary, *, cwd):
            self.called.append("explore")
            return ExploreResult(summary="explored")

        async def design(self, summary, *, cwd):
            self.called.append("design")
            return DesignResult(summary="designed")

        async def plan(self, summary, *, cwd):
            self.called.append("plan")
            return PlanResult(summary="planned")

        async def implement(self, plan_result, *, cwd):
            self.called.append("implement")
            return ImplementResult(success=True, summary="done", files_changed=["a.py"])

        async def review(self, result, *, cwd):
            self.called.append("review")
            return ReviewResult(approved=True)

        async def rework(self, issues, *, cwd):
            self.called.append("rework")
            return ImplementResult(success=True, summary="reworked", files_changed=["a.py"])

    return StubAdapter()


@pytest.mark.asyncio
async def test_ask_user_bridges_to_inbox(tmp_path: Path):
    from master.adapters.base import (
        DesignResult,
        ImplementResult,
        ExploreResult,
        ModelAdapter,
        PlanResult,
        ReviewResult,
    )
    from master.core.entities import Answer, Question
    from master.db.schema import initialize
    from master.db.store import Store
    from master.events.bus import EventBus
    from master.inbox.manager import InboxManager

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        inbox = InboxManager(store, bus)

        await store.execute(
            "INSERT INTO tasks (id, project, status, summary) "
            "VALUES (?, ?, ?, ?)",
            ("t1", "proj", "queued", "test"),
        )

        class TestAdapter(ModelAdapter):
            async def explore(self, s, *, cwd):
                return ExploreResult(summary="")

            async def design(self, s, *, cwd):
                return DesignResult(summary="")

            async def plan(self, s, *, cwd):
                return PlanResult(summary="")

            async def implement(self, p, *, cwd):
                return ImplementResult(success=True, summary="")

            async def review(self, r, *, cwd):
                return ReviewResult(approved=True)

            async def rework(self, issues, *, cwd):
                return ImplementResult(success=True, summary="")

        adapter = TestAdapter(inbox=inbox, task_id="t1")

        questions = [Question(text="Use JWT?", options=("yes", "no"), recommended=0)]

        async def auto_answer():
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
            if cards:
                await inbox.answer(cards[0].id, [Answer(question_index=0, selected_option=0)])

        asyncio.create_task(auto_answer())
        answers = await adapter.ask_user(questions)
        assert len(answers) == 1
        assert answers[0].selected_option == 0


@pytest.mark.asyncio
async def test_ask_user_returns_empty_without_inbox():
    adapter = _make_stub()
    from master.core.entities import Question
    answers = await adapter.ask_user([Question(text="Q?", options=("a",), recommended=0)])
    assert answers == []
