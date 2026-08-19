from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from master.sessions.backend import AgentBackend
from master.sessions.client import OpenCodeClient


@dataclass(slots=True)
class _ACPSession:
    pid: int
    port: int


class ACPBackend(AgentBackend):
    """AgentBackend backed by OpenCode's ACP HTTP protocol."""

    def __init__(self, client: OpenCodeClient) -> None:
        self._client = client
        self._sessions: dict[str, _ACPSession] = {}

    async def create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        model: str | None = None,
        role: str | None = None,
    ) -> str:
        pid, port = await self._client.start_server(cwd=cwd, permission=permission)
        try:
            session_id = await self._client.create_session(port, "master", model=model)
        except BaseException:
            await self._client.stop_server(pid)
            raise
        self._sessions[session_id] = _ACPSession(pid=pid, port=port)
        return session_id

    async def send(
        self,
        session_id: str,
        prompt: str,
        *,
        system: str | None = None,
    ) -> str:
        info = self._sessions[session_id]
        return await self._client.send(info.port, session_id, prompt, system=system)

    async def abort(self, session_id: str) -> None:
        info = self._sessions[session_id]
        await self._client.abort(info.port, session_id)

    async def close_session(self, session_id: str) -> None:
        info = self._sessions.pop(session_id, None)
        if info is not None:
            await self._client.stop_server(info.pid)

    async def get_output_tokens(self, session_id: str) -> int:
        info = self._sessions.get(session_id)
        if info is None:
            return 0
        return await self._client.get_output_tokens(info.port, session_id)

    async def shutdown(self) -> None:
        for info in self._sessions.values():
            await self._client.stop_server(info.pid)
        self._sessions.clear()
