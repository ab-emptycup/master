from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.app import MasterApp
from master.config import MasterConfig, ProjectConfig, VoiceConfig, ModelConfig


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


def test_app_initializes(app: MasterApp) -> None:
    assert app is not None
    assert app._store is None
    assert app._bus is None


@pytest.mark.asyncio
async def test_app_start_creates_db(app: MasterApp, config: MasterConfig) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.OpenCodeClient") as mock_client_cls, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_client_cls.return_value = MagicMock()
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
         patch("master.app.OpenCodeClient") as mock_client_cls, \
         patch("master.app.StartupRecovery") as mock_recovery_cls, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_client_cls.return_value = MagicMock()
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
         patch("master.app.OpenCodeClient") as mock_client_cls, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_client_cls.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await app.start()
        assert app._store is not None
        await app.stop()
        # Store should be closed
        assert app._store._db is None


@pytest.mark.asyncio
async def test_app_handle_input_routes(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.OpenCodeClient") as mock_client_cls, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_client_cls.return_value = MagicMock()
        mock_tui_cls.return_value = MagicMock()
        mock_live = AsyncMock()
        mock_live_cls.return_value = mock_live

        await app.start()
        # Mock the router
        app._router.route = AsyncMock(return_value=MagicMock(
            project="myapp", kind="feature", summary="add login"
        ))

        await app._handle_input("add login to myapp")
        app._router.route.assert_called_once_with("add login to myapp")
        await app.stop()


@pytest.mark.asyncio
async def test_app_subsystems_wired(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui_cls, \
         patch("master.app.SessionPool") as mock_pool_cls, \
         patch("master.app.OpenCodeClient") as mock_client_cls, \
         patch("master.app.LiveServer") as mock_live_cls:
        mock_pool = AsyncMock()
        mock_pool_cls.return_value = mock_pool
        mock_client_cls.return_value = MagicMock()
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
