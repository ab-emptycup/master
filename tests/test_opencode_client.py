"""Tests for OpenCodeClient server lifecycle."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from master.sessions.client import OpenCodeClient


async def test_start_server_assigns_port():
    """start_server should bind a free port and pass it via --port, not parse stdout."""
    client = OpenCodeClient("opencode")
    captured_args = []

    async def fake_exec(*args, **kwargs):
        captured_args.extend(args)
        proc = AsyncMock()
        proc.pid = 99999
        return proc

    async def fake_health(port):
        return True

    client.health = fake_health

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        pid, port = await client.start_server()

    assert "--port" in captured_args, f"expected --port in args: {captured_args}"
    port_idx = captured_args.index("--port")
    port_val = int(captured_args[port_idx + 1])
    assert port_val == port
    assert pid == 99999
    assert 1024 <= port <= 65535


async def test_start_server_uses_hostname_flag():
    """start_server should bind to 127.0.0.1."""
    client = OpenCodeClient("opencode")
    captured_args = []

    async def fake_exec(*args, **kwargs):
        captured_args.extend(args)
        proc = AsyncMock()
        proc.pid = 99999
        return proc

    async def fake_health(port):
        return True

    client.health = fake_health

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        await client.start_server()

    assert "--hostname" in captured_args
    host_idx = captured_args.index("--hostname")
    assert captured_args[host_idx + 1] == "127.0.0.1"


async def test_start_server_waits_for_health():
    """start_server should poll health endpoint before returning."""
    client = OpenCodeClient("opencode")
    health_calls = []

    async def fake_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.pid = 99999
        return proc

    async def fake_health(port):
        health_calls.append(port)
        return len(health_calls) >= 2

    client.health = fake_health

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        pid, port = await client.start_server()

    assert len(health_calls) >= 2, "should have polled health until healthy"


async def test_start_server_timeout_if_never_healthy():
    """start_server should raise TimeoutError if server never becomes healthy."""
    client = OpenCodeClient("opencode")

    async def fake_exec(*args, **kwargs):
        proc = AsyncMock()
        proc.pid = 99999
        return proc

    async def fake_health(port):
        return False

    client.health = fake_health

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        with pytest.raises(TimeoutError):
            # Use a short timeout
            client._wait_healthy = lambda port, timeout=0.5: OpenCodeClient._wait_healthy(client, port, timeout=0.5)
            await client.start_server()
