"""Tests for Eagle HTTP adapter lifecycle (start/stop, port conflicts)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession

from master.eagle.config import EagleConfig
from master.eagle.http import EagleHTTPAdapter, ensure_credentials


def _mock_service() -> MagicMock:
    svc = MagicMock()
    svc.resolve_page = AsyncMock(return_value=None)
    svc.list_mappings = AsyncMock(return_value=[])
    svc.create_mapping = AsyncMock()
    svc.update_mapping = AsyncMock()
    svc.delete_mapping = AsyncMock()
    svc.list_eligible_tasks = AsyncMock(return_value=[])
    svc.submit_capture = AsyncMock()
    svc.get_submission_status = AsyncMock(return_value=None)
    return svc


_TOKEN = "b" * 64
_INSTANCE_ID = "lifecycle-test-instance"


def _adapter(port: int = 0, service=None) -> EagleHTTPAdapter:
    return EagleHTTPAdapter(
        service=service or _mock_service(),
        config=EagleConfig(enabled=True, port=port),
        token=_TOKEN,
        instance_id=_INSTANCE_ID,
        master_version="0.1.0-test",
    )


def _get_bound_port(adapter: EagleHTTPAdapter) -> int:
    return adapter._site._server.sockets[0].getsockname()[1]


# -- Start/stop --

async def test_start_and_stop():
    adapter = _adapter(port=0)
    await adapter.start()
    assert adapter.running is True
    await adapter.stop()
    assert adapter.running is False


async def test_double_start_is_idempotent():
    adapter = _adapter(port=0)
    await adapter.start()
    await adapter.start()
    assert adapter.running is True
    await adapter.stop()


async def test_double_stop_is_safe():
    adapter = _adapter(port=0)
    await adapter.start()
    await adapter.stop()
    await adapter.stop()
    assert adapter.running is False


# -- Port occupied --

async def test_port_occupied_raises_os_error():
    first = _adapter(port=0)
    await first.start()
    port = _get_bound_port(first)
    try:
        second = _adapter(port=port)
        with pytest.raises(OSError):
            await second.start()
        assert second.running is False
    finally:
        await first.stop()


# -- Stop during request --

async def test_stop_during_request_completes_or_503():
    """Active request either completes or gets 503 when adapter stops."""
    gate = asyncio.Event()
    svc = _mock_service()

    async def slow_resolve(url):
        await gate.wait()
        return None

    svc.resolve_page = AsyncMock(side_effect=slow_resolve)
    adapter = _adapter(port=0, service=svc)
    await adapter.start()
    port = _get_bound_port(adapter)

    async with ClientSession() as session:
        url = f"http://127.0.0.1:{port}/eagle/v1/handshake?url=https://x.com"
        headers = {
            "Authorization": f"Bearer {_TOKEN}",
            "Host": f"127.0.0.1:{port}",
        }

        req_task = asyncio.create_task(session.get(url, headers=headers))
        await asyncio.sleep(0.05)

        stop_task = asyncio.create_task(adapter.stop())
        gate.set()

        resp = await req_task
        assert resp.status in (200, 503)
        resp.close()

        await stop_task

    assert adapter.running is False


# -- ensure_credentials --

async def test_ensure_credentials_creates_files(tmp_path: Path):
    token, instance_id = await ensure_credentials(tmp_path)
    assert len(token) == 64  # 32 bytes hex
    assert "-" in instance_id  # UUID4 format

    eagle_dir = tmp_path / "eagle"
    assert (eagle_dir / "adapter-token").exists()
    assert (eagle_dir / "instance-id").exists()

    token_stat = (eagle_dir / "adapter-token").stat()
    assert oct(token_stat.st_mode & 0o777) == "0o600"


async def test_ensure_credentials_reads_existing(tmp_path: Path):
    eagle_dir = tmp_path / "eagle"
    eagle_dir.mkdir()
    (eagle_dir / "adapter-token").write_text("existing-token")
    (eagle_dir / "instance-id").write_text("existing-instance")

    token, instance_id = await ensure_credentials(tmp_path)
    assert token == "existing-token"
    assert instance_id == "existing-instance"


async def test_ensure_credentials_stable_across_calls(tmp_path: Path):
    t1, i1 = await ensure_credentials(tmp_path)
    t2, i2 = await ensure_credentials(tmp_path)
    assert t1 == t2
    assert i1 == i2
