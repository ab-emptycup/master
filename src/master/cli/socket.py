from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any


class LiveServer:
    def __init__(self, socket_path: Path, app: Any) -> None:
        self._socket_path = socket_path
        self._app = app
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self._socket_path.exists():
            self._socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(self._socket_path)
        )

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._socket_path.exists():
            self._socket_path.unlink()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            data = await reader.read(65536)
            if not data:
                return
            request = json.loads(data.decode())
            command = request.get("command", "")
            response = await self._dispatch(command, request)
            writer.write(json.dumps(response).encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def _dispatch(self, command: str, request: dict) -> dict[str, Any]:
        if command == "status":
            return {"status": "ok", "tasks": [], "workers": [], "sessions": []}
        elif command == "send":
            text = request.get("text", "")
            return {"status": "queued", "text": text}
        elif command == "cancel":
            task_id = request.get("task_id", "")
            return {"status": "cancelled", "task_id": task_id}
        elif command == "inbox":
            return {"status": "ok", "items": []}
        else:
            return {"error": f"unknown command: {command}"}
