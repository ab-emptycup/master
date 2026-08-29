"""Tokens reported by a ModelAdapter must land on the task row."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from master.adapters.base import DesignResult, ExploreResult
from master.core.entities import Task
from master.core.enums import TaskStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.roles.agent import Agent, ProjectConfig


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        await s.execute(
            "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
            ("t1", "proj", "planning", "test task"),
        )
        yield s


@pytest.fixture
def agent(store: Store) -> Agent:
    return Agent(
        store,
        EventBus(store),
        MagicMock(),
        MagicMock(),
        ProjectConfig(name="proj", path=Path("/tmp")),
        backend="claude",
    )


@pytest.fixture
def task() -> Task:
    return Task(
        id="t1", project="proj", status=TaskStatus.PLANNING, summary="test task",
    )


class _StubAdapter:
    """Reports a scripted cumulative token total after each phase."""

    def __init__(self, totals: list[tuple[int, int]], fail_on: str = "") -> None:
        self._totals = list(totals)
        self._current = (0, 0)
        self._fail_on = fail_on

    def _advance(self, phase: str):
        if self._totals:
            self._current = self._totals.pop(0)
        if phase == self._fail_on:
            raise RuntimeError("phase blew up")

    def tokens(self) -> tuple[int, int]:
        return self._current

    async def explore(self, summary, *, cwd):
        self._advance("explore")
        return ExploreResult(summary="explored")

    async def design(self, summary, *, cwd):
        self._advance("design")
        return DesignResult(summary="designed")


async def _tokens_on_task(store: Store) -> tuple[int, int]:
    row = await store.fetch_one(
        "SELECT input_tokens, output_tokens FROM tasks WHERE id = 't1'",
    )
    return (row["input_tokens"], row["output_tokens"])


async def test_phase_flush_writes_tokens(
    store: Store, agent: Agent, task: Task,
) -> None:
    adapter = _StubAdapter([(1_000, 200)])

    await agent._run_phases(adapter, ("explore",), task, Path("/tmp"))

    assert await _tokens_on_task(store) == (1_000, 200)


async def test_second_phase_adds_delta_not_absolute(
    store: Store, agent: Agent, task: Task,
) -> None:
    """Adapter totals are cumulative — the row must not double-count phase one."""
    adapter = _StubAdapter([(1_000, 200), (1_500, 350)])

    await agent._run_phases(adapter, ("explore", "design"), task, Path("/tmp"))

    assert await _tokens_on_task(store) == (1_500, 350)


async def test_zero_report_does_not_clobber_pool_writes(
    store: Store, agent: Agent, task: Task,
) -> None:
    """SessionAdapter reports (0, 0) because SessionPool already wrote the row."""
    await store.execute(
        "UPDATE tasks SET input_tokens = 900, output_tokens = 80 WHERE id = 't1'",
    )
    adapter = _StubAdapter([(0, 0)])

    await agent._run_phases(adapter, ("explore",), task, Path("/tmp"))

    assert await _tokens_on_task(store) == (900, 80)


async def test_failed_phase_still_records_tokens(
    store: Store, agent: Agent, task: Task,
) -> None:
    adapter = _StubAdapter([(1_000, 200), (1_500, 350)], fail_on="design")

    with pytest.raises(RuntimeError):
        await agent._run_phases(adapter, ("explore", "design"), task, Path("/tmp"))

    assert await _tokens_on_task(store) == (1_500, 350)


async def test_agent_adapter_tokens_reach_the_task_row(
    store: Store, agent: Agent, task: Task,
) -> None:
    """End-to-end: SDK usage → adapter counters → tasks row. This chain was broken."""
    from unittest.mock import AsyncMock, patch

    from master.adapters.agent import AgentAdapter
    from tests.test_agent_adapter import ResultMessage, _FakeClient

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    adapter._client = _FakeClient([
        [ResultMessage({"input_tokens": 4_000, "output_tokens": 900})],
        [ResultMessage({"input_tokens": 500, "output_tokens": 100})],
    ])

    with patch.object(adapter, "_ensure_client", new_callable=AsyncMock):
        await agent._run_phases(adapter, ("explore", "design"), task, Path("/tmp"))

    assert await _tokens_on_task(store) == (4_500, 1_000)


async def test_failed_write_is_retried_on_next_flush(
    store: Store, agent: Agent, task: Task,
) -> None:
    """A transient store error must not permanently drop that phase's tokens."""
    adapter = _StubAdapter([(1_000, 200), (1_000, 200)])
    real_execute = store.execute
    calls = {"n": 0}

    async def flaky(sql, params=()):
        if "input_tokens = input_tokens" in sql:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("db locked")
        return await real_execute(sql, params)

    store.execute = flaky
    try:
        await agent._run_phases(adapter, ("explore", "design"), task, Path("/tmp"))
    finally:
        store.execute = real_execute

    assert await _tokens_on_task(store) == (1_000, 200)
