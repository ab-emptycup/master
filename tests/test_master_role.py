from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import ProjectConfig
from master.core.entities import Session
from master.core.enums import Role, RouteAction
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.master import MasterRouter
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager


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
    return MasterRouter(store, bus, pool=mock_pool, projects=projects, batch_window=0.01)


# --- Rule matching (returns single-item list) ---

@pytest.mark.asyncio
async def test_route_by_project_name(router: MasterRouter) -> None:
    items = await router.route("myapp: add login page")
    assert len(items) == 1
    assert items[0].project == "myapp"
    assert items[0].summary == "add login page"


@pytest.mark.asyncio
async def test_route_by_alias(router: MasterRouter) -> None:
    items = await router.route("be: fix api response")
    assert len(items) == 1
    assert items[0].project == "backend"
    assert items[0].summary == "fix api response"


@pytest.mark.asyncio
async def test_route_by_alias_prefix(router: MasterRouter) -> None:
    items = await router.route("ma add tests")
    assert len(items) == 1
    assert items[0].project == "myapp"
    assert items[0].summary == "add tests"


@pytest.mark.asyncio
async def test_colon_matching_case_insensitive(router: MasterRouter) -> None:
    items = await router.route("MyApp: test case insensitivity")
    assert items[0].project == "myapp"


# --- LLM classification (single task, legacy format compat) ---

@pytest.mark.asyncio
async def test_route_single_project_uses_llm(
    store: Store, bus: EventBus, mock_pool: SessionPool, tmp_path: Path,
) -> None:
    """Single project still routes through LLM for intent classification."""
    resp = '{"action": "task", "project": "only", "kind": "feature", "summary": "add login"}'
    mock_pool.send = AsyncMock(return_value=resp)
    p = tmp_path / "only"
    p.mkdir(exist_ok=True)
    projects = (ProjectConfig(name="only", path=p),)
    router = MasterRouter(store, bus, pool=mock_pool, projects=projects)
    items = await router.route("add login")
    assert len(items) == 1
    assert items[0].project == "only"
    assert items[0].action == RouteAction.TASK
    mock_pool.send.assert_called_once()


@pytest.mark.asyncio
async def test_route_ambiguous_falls_back_to_llm(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    items = await router.route("do something vague")
    mock_pool.acquire.assert_called_once()
    mock_pool.send.assert_called_once()
    mock_pool.release.assert_called_once()
    assert items[0].project == "myapp"


@pytest.mark.asyncio
async def test_route_defaults_to_task_when_action_missing(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """Backwards compat: missing action field defaults to task."""
    mock_pool.send = AsyncMock(
        return_value='{"project": "myapp", "kind": "feature", "summary": "add login"}'
    )
    items = await router.route("do something")
    assert items[0].action == RouteAction.TASK
    assert items[0].project == "myapp"


@pytest.mark.asyncio
async def test_llm_routing_uses_pool_when_available(
    router: MasterRouter, mock_pool,
) -> None:
    await router.route("do something vague", task_id="task-123")
    mock_pool.acquire.assert_awaited_once()


# --- Events ---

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


# --- Error handling ---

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
    items = await router.route("vague thing")
    assert items[0].project == "myapp"
    assert items[0].summary == "vague thing"
    events = await bus.query(types=[EventType.ROUTE_FAILED])
    assert len(events) == 1
    assert events[0].data["reason"] == "llm_returned_invalid_json"


# --- Direct answer & clarify ---

@pytest.mark.asyncio
async def test_route_direct_answer(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus,
) -> None:
    """LLM can answer directly without creating a task."""
    mock_pool.send = AsyncMock(
        return_value='{"action": "answer", "answer": "There are 3 active tasks."}'
    )
    items = await router.route("how many tasks are running?")
    assert len(items) == 1
    assert items[0].action == RouteAction.ANSWER
    assert items[0].answer == "There are 3 active tasks."
    assert items[0].project == ""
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
    items = await router.route("fix the bug")
    assert len(items) == 1
    assert items[0].action == RouteAction.CLARIFY
    assert items[0].question == "Which project — myapp or backend?"
    assert items[0].project == ""
    events = await bus.query(types=[EventType.MASTER_CLARIFY])
    assert len(events) == 1


@pytest.mark.asyncio
async def test_route_task_with_action_field(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """LLM returning action=task works like the old behavior."""
    resp = '{"action": "task", "project": "backend", "kind": "bug", "summary": "fix crash"}'
    mock_pool.send = AsyncMock(return_value=resp)
    items = await router.route("some vague input")
    assert len(items) == 1
    assert items[0].action == RouteAction.TASK
    assert items[0].project == "backend"
    assert items[0].summary == "fix crash"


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
    router = MasterRouter(store, bus, pool=mock_pool, projects=projects)
    items = await router.route("tell me a joke")
    assert items[0].action == RouteAction.ANSWER
    assert items[0].project == ""


# --- Multi-task routing ---

@pytest.mark.asyncio
async def test_route_multi_task_single_project(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """Multiple tasks in one input, same project."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "myapp", "kind": "feature", "summary": "add login page"},
        {"action": "task", "project": "myapp", "kind": "chore", "summary": "update dependencies"},
    ]}))
    items = await router.route("add login page and update deps")
    assert len(items) == 2
    assert items[0].action == RouteAction.TASK
    assert items[0].project == "myapp"
    assert items[0].summary == "add login page"
    assert items[1].action == RouteAction.TASK
    assert items[1].project == "myapp"
    assert items[1].summary == "update dependencies"


@pytest.mark.asyncio
async def test_route_multi_task_cross_project(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """Multiple tasks split across different projects."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "myapp", "kind": "feature", "summary": "add login"},
        {"action": "task", "project": "backend", "kind": "bug", "summary": "fix api crash"},
    ]}))
    items = await router.route("add login to myapp and fix the api crash in backend")
    assert len(items) == 2
    assert items[0].project == "myapp"
    assert items[1].project == "backend"


@pytest.mark.asyncio
async def test_route_multi_task_mixed_with_clarify(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """Some tasks clear, one needs clarification."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "myapp", "kind": "feature", "summary": "add login"},
        {"action": "clarify", "question": "Which project for the docs update?"},
    ]}))
    items = await router.route("add login to myapp and update the docs")
    assert len(items) == 2
    assert items[0].action == RouteAction.TASK
    assert items[0].project == "myapp"
    assert items[1].action == RouteAction.CLARIFY
    assert "docs" in items[1].question


@pytest.mark.asyncio
async def test_route_multi_task_emits_events_per_item(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus,
) -> None:
    """Each item in a multi-task response emits its own event."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "myapp", "kind": "feature", "summary": "add login"},
        {"action": "task", "project": "backend", "kind": "bug", "summary": "fix crash"},
        {"action": "clarify", "question": "Which project for docs?"},
    ]}))
    await router.route("do three things")
    routed = await bus.query(types=[EventType.INPUT_ROUTED])
    assert len(routed) == 2
    clarify = await bus.query(types=[EventType.MASTER_CLARIFY])
    assert len(clarify) == 1


@pytest.mark.asyncio
async def test_route_unknown_project_becomes_clarify(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """Task referencing unknown project is converted to a clarify item."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "myapp", "kind": "feature", "summary": "add login"},
        {"action": "task", "project": "nonexistent", "kind": "chore", "summary": "update docs"},
    ]}))
    items = await router.route("add login and update docs in nonexistent")
    assert len(items) == 2
    assert items[0].action == RouteAction.TASK
    assert items[0].project == "myapp"
    assert items[1].action == RouteAction.CLARIFY
    assert "update docs" in items[1].question


@pytest.mark.asyncio
async def test_route_items_format_with_single_task(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """items format with a single task still works."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "backend", "kind": "bug", "summary": "fix crash"},
    ]}))
    items = await router.route("fix the crash")
    assert len(items) == 1
    assert items[0].project == "backend"


@pytest.mark.asyncio
async def test_route_resolves_project_case_mismatch(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """LLM returning wrong-cased project name gets resolved to canonical."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "MyApp", "kind": "feature", "summary": "add login"},
    ]}))
    items = await router.route("add login")
    assert items[0].project == "myapp"


@pytest.mark.asyncio
async def test_route_resolves_project_alias(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """LLM returning an alias gets resolved to canonical project name."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "task", "project": "api", "kind": "bug", "summary": "fix crash"},
    ]}))
    items = await router.route("fix api crash")
    assert items[0].project == "backend"


@pytest.mark.asyncio
async def test_route_empty_items_returns_empty(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """LLM returning empty items list produces no tasks."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": []}))
    items = await router.route("nothing here")
    assert items == []


# --- Feedback routing ---


@pytest.mark.asyncio
async def test_route_feedback_action(
    router: MasterRouter, mock_pool: SessionPool, store: Store,
) -> None:
    """LLM can route input as feedback to an existing active task."""
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("task-abc", "myapp", "planning", "add login page"),
    )
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "feedback", "task_id": "task-abc", "message": "actually just rerender"},
    ]}))
    items = await router.route("wait, it's already implemented")
    assert len(items) == 1
    assert items[0].action == RouteAction.FEEDBACK
    assert items[0].task_id == "task-abc"
    assert items[0].feedback_message == "actually just rerender"


@pytest.mark.asyncio
async def test_route_feedback_emits_event(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus, store: Store,
) -> None:
    """Feedback routing emits a TASK_FEEDBACK event."""
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("task-abc", "myapp", "running", "add login page"),
    )
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "feedback", "task_id": "task-abc", "message": "correction"},
    ]}))
    await router.route("actually do it differently")
    events = await bus.query(types=[EventType.TASK_FEEDBACK])
    assert len(events) == 1
    assert events[0].task_id == "task-abc"
    assert events[0].data["message"] == "correction"


@pytest.mark.asyncio
async def test_route_feedback_mixed_with_task(
    router: MasterRouter, mock_pool: SessionPool, store: Store,
) -> None:
    """Feedback and new task in the same input."""
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("task-abc", "myapp", "running", "fix the rendering bug"),
    )
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "feedback", "task_id": "task-abc", "message": "just rerender"},
        {"action": "task", "project": "myapp", "kind": "feature", "summary": "add tests"},
    ]}))
    items = await router.route("fix that and also add tests")
    assert len(items) == 2
    assert items[0].action == RouteAction.FEEDBACK
    assert items[1].action == RouteAction.TASK


@pytest.mark.asyncio
async def test_route_feedback_prompt_includes_feedback_option(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """The LLM prompt must describe the feedback action."""
    await router.route("do something vague")
    prompt = mock_pool.send.call_args.args[1]
    assert "feedback" in prompt.lower()


# --- Brainstorm routing ---

@pytest.mark.asyncio
async def test_route_brainstorm_action(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """LLM can classify input as brainstorming."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "brainstorm", "project": "myapp", "topic": "caching strategy",
         "summary": "brainstorm caching strategy"},
    ]}))
    items = await router.route("let's think about how caching should work")
    assert len(items) == 1
    assert items[0].action == RouteAction.TASK
    assert items[0].project == "myapp"


@pytest.mark.asyncio
async def test_route_brainstorm_emits_event(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus,
) -> None:
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "brainstorm", "project": "myapp", "topic": "auth redesign",
         "summary": "brainstorm auth redesign"},
    ]}))
    await router.route("brainstorm the auth redesign")
    routed = await bus.query(types=[EventType.INPUT_ROUTED])
    assert len(routed) >= 1


@pytest.mark.asyncio
async def test_route_brainstorm_prompt_includes_brainstorm_option(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """The LLM prompt must describe the brainstorm action."""
    await router.route("do something vague")
    prompt = mock_pool.send.call_args.args[1]
    assert "brainstorm" in prompt.lower()


@pytest.mark.asyncio
async def test_route_brainstorm_mixed_with_task(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "brainstorm", "project": "myapp", "topic": "caching",
         "summary": "brainstorm caching"},
        {"action": "task", "project": "backend", "kind": "bug",
         "summary": "fix crash"},
    ]}))
    items = await router.route("think about caching and fix the crash")
    assert len(items) == 2
    assert items[0].action == RouteAction.TASK
    assert items[1].action == RouteAction.TASK


# --- target_ref, kind definitions, branch context ---


@pytest.mark.asyncio
async def test_parse_item_extracts_target_ref(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool=pool, projects=projects)

        data = {
            "action": "task",
            "project": "master",
            "kind": "feature",
            "summary": "add login",
            "target_ref": "v3",
        }
        result = router._parse_item(data, "add login to v3")
        assert result.target_ref == "v3"
        assert result.project == "master"


@pytest.mark.asyncio
async def test_parse_item_target_ref_defaults_none(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool=pool, projects=projects)

        data = {
            "action": "task",
            "project": "master",
            "kind": "feature",
            "summary": "add login",
        }
        result = router._parse_item(data, "add login")
        assert result.target_ref is None


@pytest.mark.asyncio
async def test_llm_prompt_includes_kind_definitions(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"items": [{"action": "answer", "answer": "hi"}]}')
        pool.release = AsyncMock()
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool=pool, projects=projects)

        await router._llm_classify("do something")
        prompt = pool.send.call_args.args[1]
        assert "research" in prompt
        assert "feature" in prompt
        assert "bug" in prompt
        assert "chore" in prompt


@pytest.mark.asyncio
async def test_llm_prompt_includes_target_ref_field(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"items": [{"action": "answer", "answer": "hi"}]}')
        pool.release = AsyncMock()
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool=pool, projects=projects)

        await router._llm_classify("do something")
        prompt = pool.send.call_args.args[1]
        assert "target_ref" in prompt


@pytest.mark.asyncio
async def test_llm_prompt_includes_branch_context(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"items": [{"action": "answer", "answer": "hi"}]}')
        pool.release = AsyncMock()
        projects = (ProjectConfig(name="master", path=tmp_path),)
        worktrees = AsyncMock(spec=WorktreeManager)
        worktrees.discover_branches = AsyncMock(return_value=["main", "v3", "rnd"])
        router = MasterRouter(store, bus, pool=pool, projects=projects, worktrees=worktrees)

        await router._llm_classify("do something")
        prompt = pool.send.call_args.args[1]
        assert "v3" in prompt
        assert "rnd" in prompt
