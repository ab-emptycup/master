"""Persistent Unix-socket server for TUI clients, plus legacy request/response."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from master.protocol import decode_message, encode_message

logger = logging.getLogger(__name__)


@dataclass
class ClientConnection:
    client_id: str
    writer: asyncio.StreamWriter
    projects: set[str] | None = None  # None = all projects
    owned_task_ids: set[str] = field(default_factory=set)


class ClientServer:
    def __init__(
        self,
        on_message: Callable[[str, dict], Awaitable[None]],
        on_connect: Callable[[str], Awaitable[None]] | None = None,
        on_disconnect: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._on_message = on_message
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._clients: dict[str, ClientConnection] = {}
        self._server: asyncio.Server | None = None
        self._socket_path: Path | None = None
        self._client_tasks: dict[str, asyncio.Task] = {}

    @property
    def clients(self) -> dict[str, ClientConnection]:
        return dict(self._clients)

    async def start(self, socket_path: Path) -> None:
        self._socket_path = socket_path
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        if socket_path.exists():
            socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_connection, path=str(socket_path),
        )

    async def stop(self) -> None:
        for _cid, task in list(self._client_tasks.items()):
            task.cancel()
        for conn in list(self._clients.values()):
            try:
                conn.writer.close()
                await conn.writer.wait_closed()
            except Exception:
                pass
        self._clients.clear()
        self._client_tasks.clear()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._socket_path and self._socket_path.exists():
            self._socket_path.unlink()

    async def send_to(self, client_id: str, msg: dict) -> None:
        conn = self._clients.get(client_id)
        if not conn:
            return
        try:
            conn.writer.write(encode_message(msg))
            await conn.writer.drain()
        except (ConnectionError, OSError):
            await self._remove_client(client_id)

    async def broadcast(
        self,
        msg: dict,
        *,
        filter_fn: Callable[[ClientConnection], bool] | None = None,
    ) -> None:
        data = encode_message(msg)
        for conn in list(self._clients.values()):
            if filter_fn and not filter_fn(conn):
                continue
            try:
                conn.writer.write(data)
                await conn.writer.drain()
            except (ConnectionError, OSError):
                await self._remove_client(conn.client_id)

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        # Persistent TUI clients send nothing and wait for hello; legacy
        # clients write {"command": ...} immediately. A short peek tells
        # them apart without holding a persistent client waiting.
        first_msg: dict | None = None
        try:
            first_line = await asyncio.wait_for(reader.readline(), timeout=0.1)
            if not first_line:
                writer.close()
                return
            first_msg = decode_message(first_line)
        except TimeoutError:
            first_msg = None

        if first_msg and "command" in first_msg:
            resp = await self.handle_legacy(first_msg.get("command", ""), first_msg)
            writer.write(encode_message(resp))
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            return

        client_id = uuid4().hex[:12]
        conn = ClientConnection(client_id=client_id, writer=writer)
        self._clients[client_id] = conn

        writer.write(encode_message({"type": "hello", "client_id": client_id}))
        await writer.drain()

        if self._on_connect:
            await self._on_connect(client_id)

        if first_msg and "type" in first_msg:
            await self._on_message(client_id, first_msg)

        task = asyncio.current_task()
        if task:
            self._client_tasks[client_id] = task
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                msg = decode_message(line)
                if msg:
                    await self._on_message(client_id, msg)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            await self._remove_client(client_id)

    async def _remove_client(self, client_id: str) -> None:
        conn = self._clients.pop(client_id, None)
        self._client_tasks.pop(client_id, None)
        if conn:
            try:
                conn.writer.close()
                await conn.writer.wait_closed()
            except Exception:
                pass
            if self._on_disconnect:
                await self._on_disconnect(client_id)

    async def handle_legacy(self, command: str, request: dict) -> dict:
        if command == "status":
            return {"status": "ok", "clients": len(self._clients)}
        if command == "send":
            return {"status": "queued", "text": request.get("text", "")}
        if command == "stop":
            await self._on_message("", {"type": "stop"})
            return {"status": "stopping"}
        return {"error": f"unknown command: {command}"}
