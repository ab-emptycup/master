from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import urllib.request
from pathlib import Path

LLM_TIMEOUT = 900
CONTROL_TIMEOUT = 10.0
HEALTH_TIMEOUT = 2.0


class OpenCodeClient:
    """Manages OpenCode server processes and ACP communication."""

    def __init__(self, command: str = "opencode") -> None:
        self._command = command
        self._pids: set[int] = set()
        import atexit
        atexit.register(self._cleanup_all)

    async def start_server(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        health_timeout: float = CONTROL_TIMEOUT,
    ) -> tuple[int, int]:
        port = self._find_free_port()
        env = os.environ.copy()
        if permission:
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps({"permission": permission})
        env.pop("OPENCODE_SERVER_PASSWORD", None)
        env.pop("OPENCODE_SERVER_USERNAME", None)

        kwargs: dict = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "stdin": asyncio.subprocess.DEVNULL,
            "env": env,
        }
        if cwd is not None:
            kwargs["cwd"] = cwd

        proc = await asyncio.create_subprocess_exec(
            self._command, "serve",
            "--hostname", "127.0.0.1",
            "--port", str(port),
            **kwargs,
        )
        self._pids.add(proc.pid)
        try:
            await self._wait_healthy(port, timeout=health_timeout)
        except BaseException:
            self._kill(proc)
            raise
        return (proc.pid, port)

    def _kill(self, proc) -> None:
        self._pids.discard(proc.pid)
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass

    async def stop_server(self, pid: int) -> None:
        self._pids.discard(pid)
        try:
            os.kill(pid, signal.SIGTERM)
            await asyncio.sleep(0.5)
        except ProcessLookupError:
            pass

    def _cleanup_all(self) -> None:
        for pid in list(self._pids):
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
        self._pids.clear()

    async def create_session(
        self, port: int, title: str, *, model: str | None = None,
    ) -> str:
        body: dict = {"title": title}
        if model:
            parts = model.split("/", 1)
            if len(parts) == 2:
                body["model"] = {"providerID": parts[0], "id": parts[1]}
            else:
                body["model"] = {"id": model}
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/session",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        result = await asyncio.to_thread(self._urlopen_json, req, CONTROL_TIMEOUT)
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
        result = await asyncio.to_thread(self._urlopen_json, req, LLM_TIMEOUT)
        parts = result.get("parts", [])
        return "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")

    async def get_output_tokens(self, port: int, session_id: str) -> int:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/session/{session_id}",
            )
            result = await asyncio.to_thread(self._urlopen_json, req, HEALTH_TIMEOUT)
            return result.get("tokens", {}).get("output", 0)
        except Exception:
            return 0

    async def abort(self, port: int, session_id: str) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/session/{session_id}/abort",
            method="POST",
        )
        await asyncio.to_thread(self._urlopen_raw, req, CONTROL_TIMEOUT)

    async def health(self, port: int) -> bool:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/global/health")
            result = await asyncio.to_thread(self._urlopen_json, req, HEALTH_TIMEOUT)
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
    def _urlopen_json(req: urllib.request.Request, timeout: float) -> dict:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())

    @staticmethod
    def _urlopen_raw(req: urllib.request.Request, timeout: float) -> bytes:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
