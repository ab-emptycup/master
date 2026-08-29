from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import MasterConfig, ModelConfig, ProjectConfig, VoiceConfig
from master.protocol import decode_message, encode_message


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
async def test_two_clients_independent_tasks(config: MasterConfig):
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
        mock_router_cls.return_value.start_batching = AsyncMock()
        mock_router_cls.return_value.stop_batching = AsyncMock()

        # Router returns a task route
        from master.core.entities import RouteResult
        from master.core.enums import RouteAction
        mock_router_cls.return_value.route = AsyncMock(
            return_value=[
                RouteResult(project="myapp", action=RouteAction.TASK, summary="test task"),
            ]
        )

        daemon = MasterDaemon(config)
        await daemon.start()
        await daemon._start_background()

        try:
            socket_path = config.data_dir / "master.sock"

            # Connect client A
            r_a, w_a = await asyncio.open_unix_connection(str(socket_path))
            hello_a = decode_message(await r_a.readline())
            client_a_id = hello_a["client_id"]
            # Read ready message
            ready_a = decode_message(await r_a.readline())
            assert ready_a["type"] == "ready"

            # Connect client B
            r_b, w_b = await asyncio.open_unix_connection(str(socket_path))
            hello_b = decode_message(await r_b.readline())
            client_b_id = hello_b["client_id"]
            ready_b = decode_message(await r_b.readline())
            assert ready_b["type"] == "ready"

            # Client A sends a task
            w_a.write(encode_message({"type": "input", "text": "fix the router"}))
            await w_a.drain()
            await asyncio.sleep(0.3)

            # Verify task is owned by client A in DB
            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE summary LIKE '%test task%'"
            )
            assert row is not None
            assert row["owner_client_id"] == client_a_id

            # Disconnect client A
            w_a.close()
            await w_a.wait_closed()
            await asyncio.sleep(0.2)

            # Task should now be orphaned
            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE summary LIKE '%test task%'"
            )
            assert row["owner_client_id"] is None

            # Client B adopts
            w_b.write(encode_message({"type": "adopt", "task_id": "all"}))
            await w_b.drain()
            await asyncio.sleep(0.2)

            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE summary LIKE '%test task%'"
            )
            assert row["owner_client_id"] == client_b_id

            w_b.close()
            await w_b.wait_closed()
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_legacy_stop_command_shuts_down_daemon(config: MasterConfig):
    """`master stop` uses the short-lived legacy {"command": "stop"} protocol."""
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
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            writer.write(encode_message({"command": "stop"}))
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=2)
            resp = decode_message(line)
            assert resp["status"] == "stopping"
            writer.close()
            await writer.wait_closed()

            await asyncio.sleep(0.1)
            assert daemon._shutdown_event.is_set()
        finally:
            await daemon.stop()
