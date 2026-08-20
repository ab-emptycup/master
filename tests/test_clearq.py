from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.text import Text

from master.app import MasterApp
from master.config import MasterConfig, ModelConfig, ProjectConfig, VoiceConfig


@pytest.mark.asyncio
async def test_queue_rows_are_colored_by_status_without_status_words(tmp_path: Path) -> None:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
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
        await app.start()

        try:
            statuses = {
                "queued": ("dim", "first task"),
                "planning": ("cyan", "second task"),
                "running": ("yellow", "third task"),
                "reviewing": ("orange3", "fourth task"),
                "integrating": ("bold cyan", "fifth task"),
            }
            for status, (_, summary) in statuses.items():
                await app._store.execute(
                    "INSERT INTO tasks (id, project, status, summary) "
                    "VALUES (?, 'myapp', ?, ?)",
                    (f"{status}-task", status, summary),
                )

            await app._refresh_task_queue()

            rendered = tui.update_task_queue.call_args.args[0]
            assert isinstance(rendered, Text)
            for status, (expected_style, summary) in statuses.items():
                assert f"  {status} " not in rendered.plain
                assert f"  ☐ {summary}" in rendered.plain
                summary_offset = rendered.plain.index(summary)
                assert any(
                    span.start <= summary_offset < span.end and span.style == expected_style
                    for span in rendered.spans
                )
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_completed_queue_rows_are_colored_by_status(tmp_path: Path) -> None:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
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
        await app.start()

        try:
            statuses = {
                "done": ("green", "finished task"),
                "failed": ("grey50", "broken task"),
                "cancelled": ("red", "stopped task"),
            }
            for status, (_, summary) in statuses.items():
                await app._store.execute(
                    "INSERT INTO tasks (id, project, status, summary) "
                    "VALUES (?, 'myapp', ?, ?)",
                    (f"{status}-task", status, summary),
                )

            await app._refresh_task_queue()

            rendered = tui.update_task_queue.call_args.args[0]
            assert isinstance(rendered, Text)
            for expected_style, summary in statuses.values():
                summary_offset = rendered.plain.index(summary)
                assert any(
                    span.start <= summary_offset < span.end and span.style == expected_style
                    for span in rendered.spans
                )
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_queue_token_counts_are_dark_grey(tmp_path: Path) -> None:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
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
        await app.start()

        try:
            await app._store.execute(
                "INSERT INTO tasks "
                "(id, project, status, summary, output_tokens) "
                "VALUES ('done-task', 'myapp', 'done', 'finished task', 23300)"
            )

            await app._refresh_task_queue()

            rendered = tui.update_task_queue.call_args.args[0]
            token_offset = rendered.plain.index("[23.3K]")
            assert any(
                span.start <= token_offset < span.end and span.style == "grey50"
                for span in rendered.spans
            )
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_completed_queue_rows_are_grouped_by_project(tmp_path: Path) -> None:
    alpha_path = tmp_path / "alpha"
    beta_path = tmp_path / "beta"
    alpha_path.mkdir()
    beta_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="alpha", path=alpha_path),
            ProjectConfig(name="beta", path=beta_path),
        ),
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
        await app.start()

        try:
            for task_id, project, summary, updated_at in (
                ("alpha-new", "alpha", "new alpha task", "2026-01-03 00:00:00"),
                ("beta-task", "beta", "beta task", "2026-01-02 00:00:00"),
                ("alpha-old", "alpha", "old alpha task", "2026-01-01 00:00:00"),
            ):
                await app._store.execute(
                    "INSERT INTO tasks "
                    "(id, project, status, summary, updated_at) "
                    "VALUES (?, ?, 'done', ?, ?)",
                    (task_id, project, summary, updated_at),
                )

            await app._refresh_task_queue()

            rendered = tui.update_task_queue.call_args.args[0]
            assert isinstance(rendered, Text)
            assert rendered.plain.count("▸ alpha") == 1
            assert rendered.plain.count("▸ beta") == 1
            assert rendered.plain.index("▸ alpha") < rendered.plain.index("new alpha task")
            assert rendered.plain.index("old alpha task") < rendered.plain.index("▸ beta")
            assert rendered.plain.index("▸ beta") < rendered.plain.index("beta task")
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_queue_shows_active_and_terminal_tasks_in_project_order(tmp_path: Path) -> None:
    alpha_path = tmp_path / "alpha"
    beta_path = tmp_path / "beta"
    alpha_path.mkdir()
    beta_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="alpha", path=alpha_path),
            ProjectConfig(name="beta", path=beta_path),
        ),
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
        await app.start()

        try:
            for row in (
                (
                    "alpha-new-active", "alpha", "running", "alpha new active",
                    "2026-01-02", "2026-01-02",
                ),
                ("alpha-terminal", "alpha", "done", "alpha terminal", "2026-01-03", "2026-01-04"),
                ("beta-terminal", "beta", "failed", "beta terminal", "2026-01-04", "2026-01-05"),
                (
                    "alpha-old-active", "alpha", "queued", "alpha old active",
                    "2026-01-01", "2026-01-01",
                ),
            ):
                await app._store.execute(
                    "INSERT INTO tasks "
                    "(id, project, status, summary, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    row,
                )

            await app._refresh_task_queue()

            rendered = tui.update_task_queue.call_args.args[0]
            assert isinstance(rendered, Text)
            plain = rendered.plain
            assert plain.index("▸ alpha") < plain.index("▸ beta")
            assert plain.index("alpha old active") < plain.index("alpha new active")
            assert plain.index("alpha new active") < plain.index("alpha terminal")
            assert "  ✓ alpha terminal" in plain
            assert "  ✗ beta terminal" in plain
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_queue_global_limit_prioritizes_active_tasks_across_projects(
    tmp_path: Path,
) -> None:
    alpha_path = tmp_path / "alpha"
    beta_path = tmp_path / "beta"
    alpha_path.mkdir()
    beta_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="alpha", path=alpha_path),
            ProjectConfig(name="beta", path=beta_path),
        ),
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
        await app.start()

        try:
            for project in ("alpha", "beta"):
                await app._store.execute(
                    "INSERT INTO tasks (id, project, status, summary) "
                    "VALUES (?, ?, 'running', ?)",
                    (f"{project}-active", project, f"{project} active"),
                )
            for index in range(32):
                project = "alpha" if index % 2 == 0 else "beta"
                await app._store.execute(
                    "INSERT INTO tasks "
                    "(id, project, status, summary, updated_at) "
                    "VALUES (?, ?, 'done', ?, ?)",
                    (
                        f"terminal-{index:02d}",
                        project,
                        f"terminal {index:02d}",
                        f"2026-01-01T00:{index:02d}:00",
                    ),
                )

            await app._refresh_task_queue()

            rendered = tui.update_task_queue.call_args.args[0]
            assert isinstance(rendered, Text)
            plain = rendered.plain
            assert "alpha active" in plain
            assert "beta active" in plain
            assert "terminal 04" in plain
            assert "terminal 03" not in plain
            assert plain.count("▸ alpha") == 1
            assert plain.count("▸ beta") == 1
            visible_tasks = sum(
                summary in plain
                for summary in (
                    "alpha active",
                    "beta active",
                    *(f"terminal {index:02d}" for index in range(32)),
                )
            )
            assert visible_tasks == 30
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_queue_project_filter_survives_refresh_and_can_return_to_all(
    tmp_path: Path,
) -> None:
    alpha_path = tmp_path / "alpha"
    beta_path = tmp_path / "beta"
    alpha_path.mkdir()
    beta_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="alpha", path=alpha_path),
            ProjectConfig(name="beta", path=beta_path),
        ),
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
        await app.start()

        try:
            for project in ("alpha", "beta"):
                await app._store.execute(
                    "INSERT INTO tasks (id, project, status, summary) "
                    "VALUES (?, ?, 'queued', ?)",
                    (f"{project}-task", project, f"{project} task"),
                )

            await app._set_queue_project("alpha")
            filtered = tui.update_task_queue.call_args.args[0].plain
            assert "alpha task" in filtered
            assert "beta task" not in filtered

            await app._refresh_task_queue()
            refreshed = tui.update_task_queue.call_args.args[0].plain
            assert "alpha task" in refreshed
            assert "beta task" not in refreshed

            await app._set_queue_project(None)
            unfiltered = tui.update_task_queue.call_args.args[0].plain
            assert "alpha task" in unfiltered
            assert "beta task" in unfiltered
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_queue_project_filter_shows_empty_state(tmp_path: Path) -> None:
    alpha_path = tmp_path / "alpha"
    beta_path = tmp_path / "beta"
    alpha_path.mkdir()
    beta_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="alpha", path=alpha_path),
            ProjectConfig(name="beta", path=beta_path),
        ),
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
        await app.start()

        try:
            await app._store.execute(
                "INSERT INTO tasks (id, project, status, summary) "
                "VALUES ('alpha-task', 'alpha', 'queued', 'alpha task')",
            )

            await app._set_queue_project("beta")

            assert tui.update_task_queue.call_args.args[0] == "  (no tasks for beta)"
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_queue_project_filter_is_applied_before_row_limit(tmp_path: Path) -> None:
    alpha_path = tmp_path / "alpha"
    beta_path = tmp_path / "beta"
    alpha_path.mkdir()
    beta_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="alpha", path=alpha_path),
            ProjectConfig(name="beta", path=beta_path),
        ),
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
        await app.start()

        try:
            for index in range(30):
                await app._store.execute(
                    "INSERT INTO tasks (id, project, status, summary, created_at) "
                    "VALUES (?, 'alpha', 'queued', ?, ?)",
                    (f"alpha-{index:02d}", f"alpha {index:02d}", f"2026-01-01T00:{index:02d}:00"),
                )
            await app._store.execute(
                "INSERT INTO tasks (id, project, status, summary, created_at) "
                "VALUES ('beta-task', 'beta', 'queued', 'beta visible', "
                "'2026-01-02T00:00:00')",
            )

            await app._set_queue_project("beta")

            rendered = tui.update_task_queue.call_args.args[0]
            assert isinstance(rendered, Text)
            assert "beta visible" in rendered.plain
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_queue_selection_does_not_delete_tasks_and_survives_restart(
    tmp_path: Path,
) -> None:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    config = MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
        voice=VoiceConfig(enabled=False),
        models=ModelConfig(),
    )
    first_tui = MagicMock()
    first_tui.is_running = True
    second_tui = MagicMock()
    second_tui.is_running = True

    with patch("master.app.MasterTUI", side_effect=(first_tui, second_tui)), \
         patch("master.app.SessionPool", side_effect=(AsyncMock(), AsyncMock())), \
         patch("master.app.create_routing_backend", side_effect=(MagicMock(), MagicMock())), \
         patch("master.app.LiveServer", side_effect=(AsyncMock(), AsyncMock())):
        first_app = MasterApp(config)
        await first_app.start()
        try:
            for index in range(35):
                await first_app._store.execute(
                    "INSERT INTO tasks "
                    "(id, project, status, summary, updated_at) "
                    "VALUES (?, 'myapp', 'done', ?, ?)",
                    (
                        f"task-{index:02d}",
                        f"persisted {index:02d}",
                        f"2026-01-01T00:{index:02d}:00",
                    ),
                )
            await first_app._refresh_task_queue()
            assert await first_app._store.fetch_val("SELECT COUNT(*) FROM tasks") == 35
        finally:
            await first_app.stop()

        second_app = MasterApp(config)
        await second_app.start()
        try:
            await second_app._refresh_task_queue()
            rendered = second_tui.update_task_queue.call_args.args[0]
            assert await second_app._store.fetch_val("SELECT COUNT(*) FROM tasks") == 35
            assert "persisted 34" in rendered.plain
            assert "persisted 05" in rendered.plain
            assert "persisted 04" not in rendered.plain
        finally:
            await second_app.stop()


@pytest.mark.asyncio
async def test_clearq_is_global_while_queue_is_project_filtered(tmp_path: Path) -> None:
    alpha_path = tmp_path / "alpha"
    beta_path = tmp_path / "beta"
    alpha_path.mkdir()
    beta_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="alpha", path=alpha_path),
            ProjectConfig(name="beta", path=beta_path),
        ),
        voice=VoiceConfig(enabled=False),
        models=ModelConfig(),
    ))

    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.create_routing_backend") as mock_create_backend, \
         patch("master.app.LiveServer") as mock_live_cls, \
         patch("master.app.Planner") as mock_planner_cls:
        mock_pool_cls.return_value = AsyncMock()
        mock_create_backend.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live_cls.return_value = AsyncMock()

        planner_started = asyncio.Event()

        async def hanging_run(task):
            planner_started.set()
            await asyncio.sleep(9999)

        mock_planner_cls.return_value.run = hanging_run

        await app.start()

        try:
            for task_id, project, status in (
                ("queued-task", "alpha", "queued"),
                ("running-task", "beta", "running"),
                ("done-task", "beta", "done"),
            ):
                await app._store.execute(
                    "INSERT INTO tasks (id, project, status, summary) "
                    "VALUES (?, ?, ?, ?)",
                    (task_id, project, status, task_id),
                )

            # Submit the queued task through the supervisor
            await app._supervisor.submit_task("queued-task")
            await asyncio.wait_for(planner_started.wait(), timeout=2.0)
            assert app._supervisor.active_count == 1

            await app._set_queue_project("alpha")
            await app._handle_input("/clearq")

            rows = await app._store.fetch_all(
                "SELECT id, status FROM tasks ORDER BY id",
            )
            assert {row["id"]: row["status"] for row in rows} == {
                "done-task": "done",
                "queued-task": "cancelled",
                "running-task": "cancelled",
            }
            assert app._supervisor.active_count == 0
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_clearq_clears_queue_panel(tmp_path: Path) -> None:
    """TUI task queue panel shows '(no tasks)' after /clearq, not old history."""
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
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
        await app.start()

        try:
            await app._store.execute(
                "INSERT INTO tasks (id, project, status, summary) "
                "VALUES ('old-task', 'myapp', 'done', 'old task')",
            )

            await app._handle_input("/clearq")

            # Panel cleared immediately
            tui.update_task_queue.assert_called_with("  (no tasks)")

            # Refresh loop also stays cleared (doesn't show history)
            tui.update_task_queue.reset_mock()
            await app._refresh_task_queue()
            tui.update_task_queue.assert_called_with("  (no tasks)")
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_clearq_suppression_resets_on_new_task(tmp_path: Path) -> None:
    """After /clearq, history reappears once a new task completes."""
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    app = MasterApp(MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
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
        await app.start()

        try:
            await app._handle_input("/clearq")
            assert app._queue_cleared

            # Simulate new task creation via _handle_input's task path
            await app._store.execute(
                "INSERT INTO tasks (id, project, status, summary) "
                "VALUES ('new-task', 'myapp', 'done', 'new task')",
            )
            app._queue_cleared = False

            tui.update_task_queue.reset_mock()
            await app._refresh_task_queue()
            call_text = tui.update_task_queue.call_args.args[0]
            assert "new task" in call_text
        finally:
            await app.stop()
