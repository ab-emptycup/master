from __future__ import annotations

import asyncio
import json
import re
import signal
import urllib.request


class OpenCodeClient:
    """Manages OpenCode server processes and ACP communication."""

    def __init__(self, command: str = "opencode") -> None:
        self._command = command

    async def start_server(self) -> tuple[int, int]:
        proc = await asyncio.create_subprocess_exec(
            self._command, "serve",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        port = await self._read_port(proc)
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
            f"http://localhost:{port}/session",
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
            f"http://localhost:{port}/session/{session_id}/message",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        result = await asyncio.to_thread(self._urlopen_json, req)
        parts = result.get("parts", [])
        return "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")

    async def abort(self, port: int, session_id: str) -> None:
        req = urllib.request.Request(
            f"http://localhost:{port}/session/{session_id}/abort",
            method="POST",
        )
        await asyncio.to_thread(self._urlopen_raw, req)

    async def health(self, port: int) -> bool:
        try:
            req = urllib.request.Request(f"http://localhost:{port}/global/health")
            result = await asyncio.to_thread(self._urlopen_json, req)
            return result.get("healthy", False)
        except Exception:
            return False

    async def _read_port(self, proc: asyncio.subprocess.Process) -> int:
        assert proc.stdout is not None
        while True:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
            text = line.decode().strip()
            # Match "listening on http://host:PORT" or "port PORT"
            url_match = re.search(r"https?://[^:]+:(\d{2,5})\b", text)
            if url_match:
                return int(url_match.group(1))
            if "port" in text.lower():
                match = re.search(r"(\d{2,5})\b", text)
                if match:
                    return int(match.group(1))
        raise RuntimeError("could not detect OpenCode server port")

    @staticmethod
    def _urlopen_json(req: urllib.request.Request) -> dict:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())

    @staticmethod
    def _urlopen_raw(req: urllib.request.Request) -> bytes:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()
