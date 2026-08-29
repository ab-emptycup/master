from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from master.protocol import decode_message, encode_message
from master.server import ClientServer


@pytest.fixture
def socket_path():
    # AF_UNIX sun_path is capped at ~104 bytes on macOS; pytest's tmp_path
    # nests too deep for that, so use a short /tmp dir instead.
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        yield Path(d) / "test.sock"


@pytest.mark.asyncio
async def test_client_connects_and_receives_hello(socket_path: Path):
    messages_received: list[tuple[str, dict]] = []

    async def on_message(client_id: str, msg: dict) -> None:
        messages_received.append((client_id, msg))

    server = ClientServer(on_message=on_message)
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        hello_line = await asyncio.wait_for(reader.readline(), timeout=2)
        hello = decode_message(hello_line)
        assert hello is not None
        assert hello["type"] == "hello"
        assert "client_id" in hello
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_server_receives_client_messages(socket_path: Path):
    messages_received: list[tuple[str, dict]] = []

    async def on_message(client_id: str, msg: dict) -> None:
        messages_received.append((client_id, msg))

    server = ClientServer(on_message=on_message)
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        await reader.readline()  # consume hello
        writer.write(encode_message({"type": "input", "text": "hello"}))
        await writer.drain()
        await asyncio.sleep(0.1)
        assert len(messages_received) == 1
        assert messages_received[0][1]["type"] == "input"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_send_to_client(socket_path: Path):
    server = ClientServer(on_message=AsyncMock())
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        hello_line = await reader.readline()
        hello = decode_message(hello_line)
        client_id = hello["client_id"]

        await server.send_to(client_id, {"type": "event", "text": "hi"})
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        msg = decode_message(line)
        assert msg["type"] == "event"
        assert msg["text"] == "hi"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_broadcast_with_filter(socket_path: Path):
    server = ClientServer(on_message=AsyncMock())
    await server.start(socket_path)
    try:
        # Connect two clients
        r1, w1 = await asyncio.open_unix_connection(str(socket_path))
        h1 = decode_message(await r1.readline())
        r2, w2 = await asyncio.open_unix_connection(str(socket_path))
        await r2.readline()  # consume hello

        # Broadcast only to first client
        await server.broadcast(
            {"type": "event", "text": "filtered"},
            filter_fn=lambda c: c.client_id == h1["client_id"],
        )
        line1 = await asyncio.wait_for(r1.readline(), timeout=2)
        assert decode_message(line1)["text"] == "filtered"

        # Second client should not receive
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(r2.readline(), timeout=0.2)

        w1.close()
        await w1.wait_closed()
        w2.close()
        await w2.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_disconnect_callback(socket_path: Path):
    disconnected: list[str] = []

    async def on_disconnect(client_id: str) -> None:
        disconnected.append(client_id)

    server = ClientServer(on_message=AsyncMock(), on_disconnect=on_disconnect)
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        hello = decode_message(await reader.readline())
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.2)
        assert hello["client_id"] in disconnected
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_legacy_request_response(socket_path: Path):
    """Short-lived connections (master send) get request/response, not persistent."""
    server = ClientServer(on_message=AsyncMock())
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        # Legacy protocol: send {"command": ...} (has "command" key, not "type")
        writer.write(encode_message({"command": "status"}))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        resp = decode_message(line)
        assert resp["status"] == "ok"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()
