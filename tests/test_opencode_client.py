"""Tests for OpenCodeClient server lifecycle."""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.sessions.client import LLM_TIMEOUT, OpenCodeClient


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
        proc = MagicMock()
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


@pytest.fixture
def black_hole_port():
    """A listener that accepts connections and never sends a byte back."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    port = listener.getsockname()[1]
    accepted: list[socket.socket] = []

    def _accept_forever() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            accepted.append(conn)

    threading.Thread(target=_accept_forever, daemon=True).start()
    try:
        yield port
    finally:
        listener.close()
        for conn in accepted:
            conn.close()


async def test_wait_healthy_gives_up_when_server_never_replies(black_hole_port: int) -> None:
    """An OpenCode server that accepts but never answers must not block startup forever."""
    client = OpenCodeClient("opencode")
    started = time.monotonic()

    with pytest.raises(TimeoutError):
        await client._wait_healthy(black_hole_port, timeout=1.0)

    assert time.monotonic() - started < 5.0, "_wait_healthy ignored its own deadline"


async def test_health_check_does_not_use_llm_timeout() -> None:
    """Control-plane calls must use a short socket timeout, not the 15-minute LLM one."""
    client = OpenCodeClient("opencode")
    seen: list[float] = []

    def fake_urlopen(req, timeout):
        seen.append(timeout)
        return {"healthy": True, "id": "ses_test"}

    with patch.object(OpenCodeClient, "_urlopen_json", staticmethod(fake_urlopen)):
        await client.health(1234)
        await client.create_session(1234, "master")

    assert seen, "expected _urlopen_json to receive an explicit timeout"
    assert all(t < LLM_TIMEOUT for t in seen), f"control calls used LLM timeout: {seen}"


async def test_start_server_kills_process_when_health_never_succeeds() -> None:
    """A server that never becomes healthy must be terminated, not leaked."""
    client = OpenCodeClient("opencode")
    proc = MagicMock()
    proc.pid = 99999

    async def fake_exec(*args, **kwargs):
        return proc

    async def fake_health(port):
        return False

    client.health = fake_health

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        with pytest.raises(TimeoutError):
            await client.start_server(health_timeout=0.3)

    assert proc.kill.called or proc.terminate.called, "unhealthy server process was leaked"
    assert 99999 not in client._pids
