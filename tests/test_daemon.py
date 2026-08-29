from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import MasterConfig, ModelConfig, ProjectConfig, VoiceConfig


@pytest.fixture
def config(tmp_path: Path) -> MasterConfig:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    # AF_UNIX sun_path is capped at ~104 bytes on macOS; pytest's tmp_path
    # nests too deep for that, so data_dir (holds master.sock) uses /tmp.
    with tempfile.TemporaryDirectory(dir="/tmp") as data_dir:
        yield MasterConfig(
            root=tmp_path,
            data_dir=Path(data_dir),
            projects=(ProjectConfig(name="myapp", path=project_path),),
            voice=VoiceConfig(enabled=False),
            models=ModelConfig(),
            batch_window=0.01,
            max_total_workers=4,
        )


@pytest.mark.asyncio
async def test_daemon_starts_and_stops(config: MasterConfig):
    from master.daemon import MasterDaemon

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        socket_path = config.data_dir / "master.sock"
        assert socket_path.exists()

        await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_accepts_tui_client(config: MasterConfig):
    from master.daemon import MasterDaemon
    from master.protocol import decode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))

            # Should receive hello with client_id
            hello_line = await asyncio.wait_for(reader.readline(), timeout=2)
            hello = decode_message(hello_line)
            assert hello["type"] == "hello"
            assert "client_id" in hello

            writer.close()
            await writer.wait_closed()
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_routes_input_from_client(config: MasterConfig):
    from master.daemon import MasterDaemon
    from master.protocol import encode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls, \
         patch("master.daemon.MasterRouter") as mock_router_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()
        mock_orch_cls.return_value.submit_task = AsyncMock()
        mock_router_cls.return_value.route = AsyncMock(return_value=[])
        mock_router_cls.return_value.start_batching = AsyncMock()
        mock_router_cls.return_value.stop_batching = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()
        await daemon._start_background()

        try:
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            await reader.readline()  # hello

            writer.write(encode_message({"type": "input", "text": "fix the bug"}))
            await writer.drain()
            await asyncio.sleep(0.2)

            mock_router_cls.return_value.route.assert_called_once_with("fix the bug")

            writer.close()
            await writer.wait_closed()
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_stop_command_triggers_shutdown(config: MasterConfig):
    from master.daemon import MasterDaemon
    from master.protocol import encode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            await reader.readline()  # hello

            writer.write(encode_message({"type": "stop"}))
            await writer.drain()
            await asyncio.sleep(0.2)

            assert daemon._shutdown_event.is_set()

            writer.close()
            await writer.wait_closed()
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_disconnect_orphans_tasks(config: MasterConfig):
    from master.core.entities import RouteResult
    from master.daemon import MasterDaemon
    from master.protocol import decode_message, encode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls, \
         patch("master.daemon.MasterRouter") as mock_router_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()
        mock_orch_cls.return_value.submit_task = AsyncMock()
        mock_router_cls.return_value.route = AsyncMock(
            return_value=[RouteResult(project="myapp", summary="fix the bug")],
        )
        mock_router_cls.return_value.start_batching = AsyncMock()
        mock_router_cls.return_value.stop_batching = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            hello = decode_message(await reader.readline())
            client_id = hello["client_id"]

            writer.write(encode_message({"type": "input", "text": "fix the bug"}))
            await writer.drain()
            await asyncio.sleep(0.2)

            row = await daemon._store.fetch_one(
                "SELECT id, owner_client_id FROM tasks WHERE summary = ?", ("fix the bug",),
            )
            assert row is not None
            assert row["owner_client_id"] == client_id
            task_id = row["id"]

            writer.close()
            await writer.wait_closed()
            await asyncio.sleep(0.2)

            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE id = ?", (task_id,),
            )
            assert row["owner_client_id"] is None
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_adopt_after_orphan(config: MasterConfig):
    from master.core.entities import RouteResult
    from master.daemon import MasterDaemon
    from master.protocol import decode_message, encode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls, \
         patch("master.daemon.MasterRouter") as mock_router_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()
        mock_orch_cls.return_value.submit_task = AsyncMock()
        mock_router_cls.return_value.route = AsyncMock(
            return_value=[RouteResult(project="myapp", summary="fix the bug")],
        )
        mock_router_cls.return_value.start_batching = AsyncMock()
        mock_router_cls.return_value.stop_batching = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            socket_path = config.data_dir / "master.sock"
            reader1, writer1 = await asyncio.open_unix_connection(str(socket_path))
            await reader1.readline()  # hello

            writer1.write(encode_message({"type": "input", "text": "fix the bug"}))
            await writer1.drain()
            await asyncio.sleep(0.2)

            row = await daemon._store.fetch_one(
                "SELECT id FROM tasks WHERE summary = ?", ("fix the bug",),
            )
            task_id = row["id"]

            # Disconnecting client 1 orphans the task
            writer1.close()
            await writer1.wait_closed()
            await asyncio.sleep(0.2)

            reader2, writer2 = await asyncio.open_unix_connection(str(socket_path))
            hello2 = decode_message(await reader2.readline())
            client_id2 = hello2["client_id"]

            await daemon._handle_adopt(client_id2, "all")

            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE id = ?", (task_id,),
            )
            assert row["owner_client_id"] == client_id2

            writer2.close()
            await writer2.wait_closed()
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_headless_input_has_null_owner(config: MasterConfig):
    from master.core.entities import RouteResult
    from master.daemon import MasterDaemon

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls, \
         patch("master.daemon.MasterRouter") as mock_router_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()
        mock_orch_cls.return_value.submit_task = AsyncMock()
        mock_router_cls.return_value.route = AsyncMock(
            return_value=[RouteResult(project="myapp", summary="headless task")],
        )
        mock_router_cls.return_value.start_batching = AsyncMock()
        mock_router_cls.return_value.stop_batching = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            await daemon._handle_input(None, "headless task")

            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE summary = ?", ("headless task",),
            )
            assert row is not None
            assert row["owner_client_id"] is None
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_headless_command_no_crash(config: MasterConfig):
    from master.daemon import MasterDaemon

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            await daemon._handle_command(None, "/status")
        finally:
            await daemon.stop()
