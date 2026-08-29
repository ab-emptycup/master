from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from master.protocol import decode_message, encode_message


@pytest.fixture
def socket_path():
    # AF_UNIX sun_path is capped at ~104 bytes on macOS; pytest's tmp_path
    # nests too deep for that, so use a short /tmp dir instead.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        yield Path(d) / "test.sock"


@pytest.mark.asyncio
async def test_tui_client_connects_and_receives_hello(socket_path: Path):
    """TUIClient connects to a socket server and gets a hello."""
    from master.ui.client import TUIClient

    hello_sent = asyncio.Event()

    async def handle(reader, writer):
        writer.write(encode_message({"type": "hello", "client_id": "test-123"}))
        await writer.drain()
        hello_sent.set()
        # Keep connection alive briefly
        await asyncio.sleep(1)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(socket_path))

    try:
        client = TUIClient(socket_path)
        await client.connect()
        assert client.client_id == "test-123"
        await client.disconnect()
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_tui_client_sends_input(socket_path: Path):
    """TUIClient sends input messages to the server."""
    from master.ui.client import TUIClient

    received: list[dict] = []

    async def handle(reader, writer):
        writer.write(encode_message({"type": "hello", "client_id": "c1"}))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        msg = decode_message(line)
        received.append(msg)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(socket_path))
    try:
        client = TUIClient(socket_path)
        await client.connect()
        await client.send_input("fix the bug")
        await asyncio.sleep(0.1)
        assert len(received) == 1
        assert received[0]["type"] == "input"
        assert received[0]["text"] == "fix the bug"
        await client.disconnect()
    finally:
        server.close()
        await server.wait_closed()
