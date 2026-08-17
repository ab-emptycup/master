from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.app import MasterApp
from master.config import MasterConfig, ModelConfig, ProjectConfig, VoiceConfig


@pytest.mark.asyncio
async def test_clearq_cancels_active_tasks_and_preserves_history(tmp_path: Path) -> None:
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
         patch("master.app.OpenCodeClient") as mock_client_cls, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool_cls.return_value = AsyncMock()
        mock_client_cls.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live_cls.return_value = AsyncMock()
        await app.start()

        try:
            for task_id, status in (
                ("queued-task", "queued"),
                ("running-task", "running"),
                ("done-task", "done"),
            ):
                await app._store.execute(
                    "INSERT INTO tasks (id, project, status, kind, summary) "
                    "VALUES (?, 'myapp', ?, 'feature', ?)",
                    (task_id, status, task_id),
                )

            planner = asyncio.create_task(
                asyncio.sleep(30), name="planner:running-task",
            )
            app._planner_tasks.add(planner)
            planner.add_done_callback(app._on_planner_done)

            await app._handle_input("/clearq")

            rows = await app._store.fetch_all(
                "SELECT id, status FROM tasks ORDER BY id",
            )
            assert {row["id"]: row["status"] for row in rows} == {
                "done-task": "done",
                "queued-task": "cancelled",
                "running-task": "cancelled",
            }
            assert planner.cancelled()
            assert not app._planner_tasks
        finally:
            await app.stop()
