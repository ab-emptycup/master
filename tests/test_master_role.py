from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import ProjectConfig
from master.core.enums import TaskKind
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
async def test_route_single_project_skips_matching(
    store: Store, bus: EventBus, mock_pool: SessionPool, tmp_path: Path,
) -> None:
    p = tmp_path / "only"
    p.mkdir(exist_ok=True)
    projects = (ProjectConfig(name="only", path=p),)
    router = MasterRouter(store, bus, mock_pool, projects)
    result = await router.route("add login")
    assert result.project == "only"
    mock_pool.send.assert_not_called()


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
