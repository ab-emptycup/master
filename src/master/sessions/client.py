from __future__ import annotations

import asyncio
import json
import signal
import socket
import urllib.request


class OpenCodeClient:
    """Manages OpenCode server processes and ACP communication."""

    def __init__(self, command: str = "opencode") -> None:
        self._command = command

    async def start_server(self) -> tuple[int, int]:
        port = self._find_free_port()
        proc = await asyncio.create_subprocess_exec(
            self._command, "serve",
            "--hostname", "127.0.0.1",
            "--port", str(port),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await self._wait_healthy(port)
        return (proc.pid, port)

    async def stop_server(self, pid: int) -> None:
        try:
            import os
            os.kill(pid, signal.SIGTERM)
            await asyncio.sleep(0.5)
        except ProcessLookupError:
            pass

    async def create_session(self, port: int, title: str) -> str:
        data = json.dumps({"title": title}).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/session",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        result = await asyncio.to_thread(self._urlopen_json, req)
        return result["id"]

    async def send(
        self, port: int, session_id: str, prompt: str, *, system: str | None = None,
    ) -> str:
        body: dict = {"parts": [{"type": "text", "text": prompt}]}
        if system:
            body["system"] = system
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/session/{session_id}/message",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        result = await asyncio.to_thread(self._urlopen_json, req)
        parts = result.get("parts", [])
        return "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")

    async def abort(self, port: int, session_id: str) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/session/{session_id}/abort",
            method="POST",
        )
        await asyncio.to_thread(self._urlopen_raw, req)

    async def health(self, port: int) -> bool:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/global/health")
            result = await asyncio.to_thread(self._urlopen_json, req)
            return result.get("healthy", False)
        except Exception:
            return False

    async def _wait_healthy(self, port: int, timeout: float = 10.0) -> None:
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            if await self.health(port):
                return
            await asyncio.sleep(0.2)
        raise TimeoutError(f"opencode server on port {port} did not become healthy")

    @staticmethod
    def _find_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    @staticmethod
    def _urlopen_json(req: urllib.request.Request) -> dict:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())

    @staticmethod
    def _urlopen_raw(req: urllib.request.Request) -> bytes:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()
