from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import ProjectConfig
from master.core.enums import Role, RouteAction, TaskKind
from master.core.entities import RouteResult, Session
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.master import MasterRouter
from master.sessions.pool import SessionPool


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
def projects(tmp_path: Path) -> tuple[ProjectConfig, ...]:
    p = tmp_path / "myapp"
    p.mkdir(exist_ok=True)
    return (
        ProjectConfig(name="myapp", path=p, aliases=("app", "ma")),
        ProjectConfig(name="backend", path=p, aliases=("be", "api")),
    )


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    fake_session = Session(id="s-1", role="master")
    pool.acquire = AsyncMock(return_value=fake_session)
    pool.release = AsyncMock()
    pool.send = AsyncMock(return_value='{"project": "myapp", "kind": "feature", "summary": "test"}')
    return pool


@pytest.fixture
def router(store: Store, bus: EventBus, mock_pool: SessionPool,
           projects: tuple[ProjectConfig, ...]) -> MasterRouter:
    return MasterRouter(store, bus, mock_pool, projects, batch_window=0.01)


@pytest.mark.asyncio
async def test_route_by_project_name(router: MasterRouter) -> None:
    result = await router.route("myapp: add login page")
    assert result.project == "myapp"
    assert result.summary == "add login page"


@pytest.mark.asyncio
async def test_route_by_alias(router: MasterRouter) -> None:
    result = await router.route("be: fix api response")
    assert result.project == "backend"
    assert result.summary == "fix api response"


@pytest.mark.asyncio
async def test_route_by_alias_prefix(router: MasterRouter) -> None:
    result = await router.route("ma add tests")
    assert result.project == "myapp"
    assert result.summary == "add tests"


@pytest.mark.asyncio
async def test_route_single_project_uses_llm(
    store: Store, bus: EventBus, mock_pool: SessionPool, tmp_path: Path,
) -> None:
    """Single project still routes through LLM for intent classification."""
    mock_pool.send = AsyncMock(
        return_value='{"action": "task", "project": "only", "kind": "feature", "summary": "add login"}'
    )
    p = tmp_path / "only"
    p.mkdir(exist_ok=True)
    projects = (ProjectConfig(name="only", path=p),)
    router = MasterRouter(store, bus, mock_pool, projects)
    result = await router.route("add login")
    assert result.project == "only"
    assert result.action == RouteAction.TASK
    mock_pool.send.assert_called_once()


@pytest.mark.asyncio
async def test_route_ambiguous_falls_back_to_llm(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    result = await router.route("do something vague")
    mock_pool.acquire.assert_called_once()
    mock_pool.send.assert_called_once()
    mock_pool.release.assert_called_once()
    assert result.project == "myapp"


@pytest.mark.asyncio
async def test_llm_routing_session_is_attributed_to_task(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    await router.route("do something vague", task_id="task-123")

    mock_pool.acquire.assert_awaited_once_with(Role.MASTER, task_id="task-123")


@pytest.mark.asyncio
async def test_route_emits_events(router: MasterRouter, bus: EventBus) -> None:
    await router.route("myapp: add login")
    events = await bus.query(types=[EventType.INPUT_RECEIVED])
    assert len(events) >= 1
    routed = await bus.query(types=[EventType.INPUT_ROUTED])
    assert len(routed) >= 1


@pytest.mark.asyncio
async def test_route_emits_routed_with_method(router: MasterRouter, bus: EventBus) -> None:
    await router.route("myapp: add login")
    routed = await bus.query(types=[EventType.INPUT_ROUTED])
    assert routed[0].data["method"] == "rule"


@pytest.mark.asyncio
async def test_llm_fallback_emits_method(router: MasterRouter, bus: EventBus) -> None:
    await router.route("do something vague")
    routed = await bus.query(types=[EventType.INPUT_ROUTED])
    assert routed[0].data["method"] == "llm"


@pytest.mark.asyncio
async def test_colon_matching_case_insensitive(router: MasterRouter) -> None:
    result = await router.route("MyApp: test case insensitivity")
    assert result.project == "myapp"


@pytest.mark.asyncio
async def test_llm_fallback_releases_on_error(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    mock_pool.send = AsyncMock(side_effect=RuntimeError("connection failed"))
    with pytest.raises(RuntimeError):
        await router.route("vague thing")
    mock_pool.release.assert_called_once()


@pytest.mark.asyncio
async def test_llm_fallback_json_error_returns_first_project(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus,
) -> None:
    """When LLM returns non-JSON, router falls back to first project."""
    mock_pool.send = AsyncMock(return_value="not valid json at all")
    result = await router.route("vague thing")
    assert result.project == "myapp"
    assert result.summary == "vague thing"
    events = await bus.query(types=[EventType.ROUTE_FAILED])
    assert len(events) == 1
    assert events[0].data["reason"] == "llm_returned_invalid_json"


@pytest.mark.asyncio
async def test_route_direct_answer(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus,
) -> None:
    """LLM can answer directly without creating a task."""
    mock_pool.send = AsyncMock(
        return_value='{"action": "answer", "answer": "There are 3 active tasks."}'
    )
    result = await router.route("how many tasks are running?")
    assert result.action == RouteAction.ANSWER
    assert result.answer == "There are 3 active tasks."
    assert result.project == ""
    events = await bus.query(types=[EventType.MASTER_ANSWER])
    assert len(events) == 1
    assert events[0].data["answer"] == "There are 3 active tasks."


@pytest.mark.asyncio
async def test_route_clarify(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus,
) -> None:
    """LLM can ask for clarification on ambiguous input."""
    mock_pool.send = AsyncMock(
        return_value='{"action": "clarify", "question": "Which project — myapp or backend?"}'
    )
    result = await router.route("fix the bug")
    assert result.action == RouteAction.CLARIFY
    assert result.question == "Which project — myapp or backend?"
    assert result.project == ""
    events = await bus.query(types=[EventType.MASTER_CLARIFY])
    assert len(events) == 1


@pytest.mark.asyncio
async def test_route_task_with_action_field(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """LLM returning action=task works like the old behavior."""
    mock_pool.send = AsyncMock(
        return_value='{"action": "task", "project": "backend", "kind": "bug", "summary": "fix crash"}'
    )
    result = await router.route("some vague input")
    assert result.action == RouteAction.TASK
    assert result.project == "backend"
    assert result.kind == TaskKind.BUG
    assert result.summary == "fix crash"


@pytest.mark.asyncio
async def test_route_defaults_to_task_when_action_missing(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """Backwards compat: missing action field defaults to task."""
    mock_pool.send = AsyncMock(
        return_value='{"project": "myapp", "kind": "feature", "summary": "add login"}'
    )
    result = await router.route("do something")
    assert result.action == RouteAction.TASK
    assert result.project == "myapp"


@pytest.mark.asyncio
async def test_single_project_direct_answer(
    store: Store, bus: EventBus, mock_pool: SessionPool, tmp_path: Path,
) -> None:
    """Even with one project, 'tell me a joke' gets answered directly."""
    mock_pool.send = AsyncMock(
        return_value='{"action": "answer", "answer": "Why do programmers prefer dark mode?"}'
    )
    p = tmp_path / "only"
    p.mkdir(exist_ok=True)
    projects = (ProjectConfig(name="only", path=p),)
    router = MasterRouter(store, bus, mock_pool, projects)
    result = await router.route("tell me a joke")
    assert result.action == RouteAction.ANSWER
    assert result.project == ""
