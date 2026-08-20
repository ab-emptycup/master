from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from master.app import MasterApp, _format_tokens
from master.config import MasterConfig, ModelConfig, ProjectConfig, VoiceConfig
from master.events.bus import EventBus
from master.worktree.manager import RebaseResult, WorktreeManager


@pytest.fixture
def config(tmp_path: Path) -> MasterConfig:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    return MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
        voice=VoiceConfig(enabled=False),
        models=ModelConfig(),
        batch_window=0.01,
        max_total_workers=4,
    )


@pytest.fixture
def app(config: MasterConfig) -> MasterApp:
    return MasterApp(config)


@pytest.fixture
async def app_fixture(tmp_path: Path):
    """A started MasterApp with a real Store but mocked TUI/pool/client."""
    project_path = tmp_path / "master"
    project_path.mkdir(exist_ok=True)
    master_app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="master", path=project_path),),
        voice=VoiceConfig(enabled=False),
        models=ModelConfig(),
    ))

    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool_cls.return_value = AsyncMock()
        mock_create_backend.return_value = MagicMock()
        tui = MagicMock()
        tui.is_running = True
        mock_tui_cls.return_value = tui
        mock_live_cls.return_value = AsyncMock()
        await master_app.start()
        try:
            yield master_app
        finally:
            await master_app.stop()


def test_app_initializes(app: MasterApp) -> None:
    assert app is not None
    assert app._store is None
    assert app._bus is None


def test_format_tokens_wraps_compact_count_in_brackets() -> None:
    assert _format_tokens(23_300) == " [23.3K]"


@pytest.mark.asyncio
async def test_app_start_creates_db(app: MasterApp, config: MasterConfig) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await app.start()
        db_path = config.data_dir / "master.db"
        assert db_path.exists()
        await app.stop()


@pytest.mark.asyncio
async def test_app_start_runs_recovery(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.StartupRecovery") as mock_recovery_cls, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live
        mock_recovery = MagicMock()
        mock_recovery.scan = AsyncMock(return_value=[])
        mock_recovery.apply = AsyncMock()
        mock_recovery_cls.return_value = mock_recovery

        await app.start()
        mock_recovery.scan.assert_called_once()
        await app.stop()


@pytest.mark.asyncio
async def test_app_stop_closes_store(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await app.start()
        assert app._store is not None
        await app.stop()
        # Store should be closed
        assert app._store._db is None


@pytest.mark.asyncio
async def test_app_start_does_not_block_on_warmup(app: MasterApp) -> None:
    """A slow OpenCode warmup must not hold up the TUI — `master run` would look frozen."""
    warmup_entered = asyncio.Event()

    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()

        async def slow_warmup() -> None:
            warmup_entered.set()
            await asyncio.sleep(30)

        mock_pool.warmup = slow_warmup
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await asyncio.wait_for(app.start(), timeout=2.0)
        await app.stop()


@pytest.mark.asyncio
async def test_app_handle_input_routes(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await app.start()
        from master.core.entities import RouteResult
        app._router.route = AsyncMock(return_value=[RouteResult(
            project="myapp", summary="add login"
        )])

        await app._handle_input("add login to myapp")
        app._router.route.assert_called_once()
        assert app._router.route.await_args.args == ("add login to myapp",)
        await app.stop()


@pytest.mark.asyncio
async def test_app_renders_router_answer_once(app_fixture: MasterApp) -> None:
    from master.core.entities import RouteResult
    from master.core.enums import RouteAction
    from master.events.types import EventType

    async def route(text: str) -> list[RouteResult]:
        await app_fixture._bus.emit(
            EventType.MASTER_ANSWER,
            data={"text": text, "answer": "The queue is empty.", "method": "llm"},
        )
        return [RouteResult(
            project="",
            action=RouteAction.ANSWER,
            answer="The queue is empty.",
            summary=text,
        )]

    app_fixture._router.route = route

    await app_fixture._handle_input("What is in the queue?")

    assert app_fixture._tui.add_event.call_count == 1
    assert "The queue is empty." in app_fixture._tui.add_event.call_args.args[1]


@pytest.mark.asyncio
async def test_app_creates_task_per_route_item(
    app: MasterApp,
) -> None:
    """Each task item from multi-task routing creates a separate task."""
    from master.core.entities import RouteResult

    app._store = AsyncMock()
    app._router = MagicMock()
    app._supervisor = AsyncMock()

    async def route(text: str) -> list[RouteResult]:
        return [
            RouteResult(project="myapp", summary="add login"),
            RouteResult(project="myapp", summary="fix tests"),
        ]

    app._router.route = route

    await app._handle_input("add login and fix tests")
    await asyncio.sleep(0)

    assert app._store.execute.await_count == 2
    assert app._supervisor.submit_task.await_count == 2


@pytest.mark.asyncio
async def test_app_subsystems_wired(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await app.start()
        assert app._store is not None
        assert app._bus is not None
        assert app._pool is not None
        assert app._router is not None
        assert app._worktrees is not None
        assert app._workers is not None
        assert app._inbox is not None
        assert app._experiences is not None
        assert app._learnings is not None
        await app.stop()


@pytest.mark.asyncio
async def test_supervisor_tracks_planner_tasks(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls, \
         patch("master.app.Planner") as mock_planner_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        planner_done = asyncio.Event()

        async def fake_run(task):
            planner_done.set()
            return MagicMock(success=True)

        mock_planner_cls.return_value.run = fake_run

        await app.start()
        from master.core.entities import RouteResult
        app._router.route = AsyncMock(return_value=[RouteResult(
            project="myapp", summary="test task"
        )])

        await app._handle_input("test task")
        assert app._supervisor.active_count == 1

        await asyncio.wait_for(planner_done.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        assert app._supervisor.active_count == 0

        await app.stop()


@pytest.mark.asyncio
async def test_handle_input_error_emits_route_failed(app: MasterApp) -> None:
    """When routing or task creation fails, a ROUTE_FAILED event should be emitted."""
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await app.start()
        app._router.route = AsyncMock(side_effect=RuntimeError("no sessions"))

        await app._handle_input("tell me a joke")

        from master.events.types import EventType
        rows = await app._store.fetch_all(
            "SELECT * FROM events WHERE type = ?", (EventType.ROUTE_FAILED.value,),
        )
        assert len(rows) > 0, "routing error should emit ROUTE_FAILED event"
        await app.stop()


@pytest.mark.asyncio
async def test_planner_crash_emits_task_failed(config: MasterConfig) -> None:
    """When a planner crashes, a TASK_FAILED event should be emitted so the user sees it."""
    from master.db.schema import initialize
    from master.db.store import Store
    from master.events.bus import EventBus
    from master.events.types import EventType
    from master.roles.master import MasterRouter
    from master.tasks.supervisor import TaskSupervisor

    app = MasterApp(config)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    app._store = Store(config.data_dir / "master.db")
    await app._store.open()
    await initialize(app._store)
    app._bus = EventBus(app._store)
    app._router = MasterRouter(app._store, app._bus, None, config.projects)
    from master.core.entities import RouteResult
    app._router.route = AsyncMock(return_value=[RouteResult(
        project="myapp", summary="tell me a joke",
    )])

    with patch("master.app.Planner") as mock_planner_cls:
        async def crashing_run(task):
            raise RuntimeError("session unavailable")

        mock_planner_cls.return_value.run = crashing_run

        app._supervisor = TaskSupervisor(
            app._store, app._bus, lambda name: mock_planner_cls(),
        )
        app._supervisor._accepting = True

        await app._handle_input("tell me a joke")
        await asyncio.sleep(0.3)

    rows = await app._store.fetch_all(
        "SELECT * FROM events WHERE type = ?", (EventType.TASK_FAILED.value,),
    )
    assert len(rows) > 0, "planner crash should emit TASK_FAILED event"
    await app._store.close()


@pytest.mark.asyncio
async def test_handle_feedback_sends_to_planner_session(app: MasterApp) -> None:
    """Feedback routed to an existing task sends a message to its planner session."""
    from master.core.entities import RouteResult
    from master.core.enums import RouteAction

    app._store = AsyncMock()
    app._bus = AsyncMock()
    app._pool = AsyncMock()
    app._router = MagicMock()
    app._tui = MagicMock()

    async def route(text: str) -> list[RouteResult]:
        return [RouteResult(
            project="",
            action=RouteAction.FEEDBACK,
            task_id="task-abc",
            feedback_message="just rerender the queue",
        )]

    app._router.route = route

    # Task has a planner session
    app._store.fetch_one = AsyncMock(return_value={
        "id": "task-abc", "planner_session": "ses-42", "status": "planning",
    })
    app._pool.send = AsyncMock(return_value="ok")

    await app._handle_input("wait, just rerender")

    app._pool.send.assert_awaited_once()
    call_args = app._pool.send.call_args
    assert call_args.args[0] == "ses-42"
    assert "just rerender the queue" in call_args.args[1]


@pytest.mark.asyncio
async def test_handle_feedback_no_planner_session_logs_warning(app: MasterApp) -> None:
    """Feedback for a task with no planner session doesn't crash."""
    from master.core.entities import RouteResult
    from master.core.enums import RouteAction

    app._store = AsyncMock()
    app._bus = AsyncMock()
    app._pool = AsyncMock()
    app._router = MagicMock()
    app._tui = MagicMock()

    async def route(text: str) -> list[RouteResult]:
        return [RouteResult(
            project="",
            action=RouteAction.FEEDBACK,
            task_id="task-abc",
            feedback_message="correction",
        )]

    app._router.route = route
    app._store.fetch_one = AsyncMock(return_value=None)

    # Should not raise
    await app._handle_input("actually do it differently")
    app._pool.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_app_planner_crash_logged(app: MasterApp, caplog) -> None:
    import logging
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls, \
         patch("master.app.Planner") as mock_planner_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        async def crashing_run(task):
            raise RuntimeError("planner exploded")

        mock_planner_cls.return_value.run = crashing_run

        await app.start()
        from master.core.entities import RouteResult
        app._router.route = AsyncMock(return_value=[RouteResult(
            project="myapp", summary="crash task"
        )])

        with caplog.at_level(logging.ERROR, logger="master.tasks.supervisor"):
            await app._handle_input("crash task")
            await asyncio.sleep(0.1)

        assert app._supervisor.active_count == 0
        assert any("planner exploded" in r.message for r in caplog.records)

        await app.stop()


@pytest.mark.asyncio
async def test_eagle_adapter_starts_when_enabled(tmp_path: Path) -> None:
    """Eagle adapter starts when config.eagle.enabled is True."""
    from master.eagle.config import EagleConfig

    project_path = tmp_path / "myapp"
    project_path.mkdir()
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
        eagle=EagleConfig(enabled=True, port=0),
    )
    app = MasterApp(config)

    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls, \
         patch("master.eagle.http.EagleHTTPAdapter") as mock_adapter_cls:
        mock_pool_cls.return_value = AsyncMock()
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live_cls.return_value = AsyncMock()
        mock_adapter = AsyncMock()
        mock_adapter_cls.return_value = mock_adapter

        await app.start()
        mock_adapter.start.assert_awaited_once()
        assert app._eagle_adapter is mock_adapter
        await app.stop()


@pytest.mark.asyncio
async def test_eagle_adapter_not_started_when_disabled(app: MasterApp) -> None:
    """Eagle adapter is not created when disabled (default)."""
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool_cls.return_value = AsyncMock()
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live_cls.return_value = AsyncMock()

        await app.start()
        assert app._eagle_adapter is None
        await app.stop()


@pytest.mark.asyncio
async def test_eagle_adapter_bind_failure_continues(tmp_path: Path) -> None:
    """OSError during Eagle bind doesn't crash the app."""
    from master.eagle.config import EagleConfig

    project_path = tmp_path / "myapp"
    project_path.mkdir()
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
        eagle=EagleConfig(enabled=True, port=0),
    )
    app = MasterApp(config)

    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls, \
         patch("master.eagle.http.EagleHTTPAdapter") as mock_adapter_cls:
        mock_pool_cls.return_value = AsyncMock()
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live_cls.return_value = AsyncMock()
        mock_adapter = AsyncMock()
        mock_adapter.start = AsyncMock(side_effect=OSError("port in use"))
        mock_adapter_cls.return_value = mock_adapter

        await app.start()
        assert app._eagle_adapter is None
        await app.stop()


@pytest.mark.asyncio
async def test_supervisor_created_during_start(app: MasterApp) -> None:
    """Supervisor is wired up during app.start()."""
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool_cls.return_value = AsyncMock()
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live_cls.return_value = AsyncMock()

        await app.start()
        assert app._supervisor is not None
        assert app._supervisor._accepting is True
        await app.stop()
