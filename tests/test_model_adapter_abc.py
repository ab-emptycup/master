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


# ---- Stub adapter for testing run() ----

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

        async def explore(self, summary, kind, *, cwd):
            self.called.append("explore")
            return ExploreResult(summary="explored")

        async def design(self, summary, kind, *, cwd):
            self.called.append("design")
            return DesignResult(summary="designed")

        async def plan(self, summary, kind, *, cwd):
            self.called.append("plan")
            return PlanResult(summary="planned")

        async def implement(self, plan_result, *, cwd):
            self.called.append("implement")
            return ImplementResult(success=True, summary="done", files_changed=["a.py"])

        async def review(self, result, *, cwd):
            self.called.append("review")
            return ReviewResult(approved=True)

    return StubAdapter()


@pytest.mark.asyncio
async def test_run_walks_full_scope():
    adapter = _make_stub()
    await adapter.run(
        "fix bug", "bug",
        scope=("explore", "design", "plan", "implement", "review"),
        cwd=Path("/tmp"),
    )
    assert adapter.called == ["explore", "design", "plan", "implement", "review"]


@pytest.mark.asyncio
async def test_run_brainstorm_scope_stops_at_design():
    from master.adapters.base import DesignResult

    adapter = _make_stub()
    result = await adapter.run(
        "think about auth", "brainstorm",
        scope=("explore", "design"), cwd=Path("/tmp"),
    )
    assert adapter.called == ["explore", "design"]
    assert isinstance(result, DesignResult)


@pytest.mark.asyncio
async def test_run_research_scope_stops_at_explore():
    from master.adapters.base import ExploreResult

    adapter = _make_stub()
    result = await adapter.run(
        "how does X work", "research",
        scope=("explore",), cwd=Path("/tmp"),
    )
    assert adapter.called == ["explore"]
    assert isinstance(result, ExploreResult)


@pytest.mark.asyncio
async def test_run_default_scope():
    adapter = _make_stub()
    await adapter.run(
        "add feature", "feature",
        scope=("plan", "implement", "review"), cwd=Path("/tmp"),
    )
    assert adapter.called == ["plan", "implement", "review"]


@pytest.mark.asyncio
async def test_run_stops_on_already_done():
    from master.adapters.base import (
        DesignResult,
        ImplementResult,
        ExploreResult,
        ModelAdapter,
        PlanResult,
        ReviewResult,
    )

    class AlreadyDoneAdapter(ModelAdapter):
        def __init__(self):
            super().__init__(inbox=None, task_id="t1")
            self.called: list[str] = []

        async def explore(self, s, k, *, cwd):
            self.called.append("explore")
            return ExploreResult(summary="")

        async def design(self, s, k, *, cwd):
            self.called.append("design")
            return DesignResult(summary="")

        async def plan(self, s, k, *, cwd):
            self.called.append("plan")
            return PlanResult(summary="", already_done=True, reason="already there")

        async def implement(self, p, *, cwd):
            self.called.append("implement")
            return ImplementResult(success=True, summary="")

        async def review(self, r, *, cwd):
            self.called.append("review")
            return ReviewResult(approved=True)

    adapter = AlreadyDoneAdapter()
    result = await adapter.run(
        "fix X", "bug", scope=("plan", "implement", "review"), cwd=Path("/tmp"),
    )
    assert adapter.called == ["plan"]
    assert result.already_done


@pytest.mark.asyncio
async def test_run_stops_on_execute_failure():
    from master.adapters.base import (
        DesignResult,
        ImplementResult,
        ExploreResult,
        ModelAdapter,
        PlanResult,
        ReviewResult,
    )

    class FailAdapter(ModelAdapter):
        def __init__(self):
            super().__init__(inbox=None, task_id="t1")
            self.called: list[str] = []

        async def explore(self, s, k, *, cwd):
            self.called.append("explore")
            return ExploreResult(summary="")

        async def design(self, s, k, *, cwd):
            self.called.append("design")
            return DesignResult(summary="")

        async def plan(self, s, k, *, cwd):
            self.called.append("plan")
            return PlanResult(summary="p")

        async def implement(self, p, *, cwd):
            self.called.append("implement")
            return ImplementResult(success=False, summary="", error="tests failed")

        async def review(self, r, *, cwd):
            self.called.append("review")
            return ReviewResult(approved=True)

    adapter = FailAdapter()
    result = await adapter.run(
        "fix X", "bug", scope=("plan", "implement", "review"), cwd=Path("/tmp"),
    )
    assert adapter.called == ["plan", "implement"]
    assert not result.success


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
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            ("t1", "proj", "queued", "feature", "test"),
        )

        class TestAdapter(ModelAdapter):
            async def explore(self, s, k, *, cwd):
                return ExploreResult(summary="")

            async def design(self, s, k, *, cwd):
                return DesignResult(summary="")

            async def plan(self, s, k, *, cwd):
                return PlanResult(summary="")

            async def implement(self, p, *, cwd):
                return ImplementResult(success=True, summary="")

            async def review(self, r, *, cwd):
                return ReviewResult(approved=True)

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
