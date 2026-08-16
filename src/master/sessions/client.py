from __future__ import annotations


class OpenCodeClient:
    """Stub client for OpenCode ACP HTTP API."""

    def __init__(self, command: str = "opencode") -> None:
        self._command = command

    async def start_server(self) -> tuple[int, int]:
        raise NotImplementedError("requires real OpenCode")

    async def stop_server(self, pid: int) -> None:
        raise NotImplementedError("requires real OpenCode")

    async def send(self, port: int, session_id: str, prompt: str, *, system: str | None = None) -> str:
        raise NotImplementedError("requires real OpenCode")
