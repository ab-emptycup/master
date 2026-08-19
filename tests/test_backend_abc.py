from __future__ import annotations

from pathlib import Path

import pytest

from master.sessions.backend import AgentBackend


class StubBackend(AgentBackend):
    """Minimal implementation to verify the ABC contract."""

    def __init__(self) -> None:
        self._sessions: dict[str, str] = {}

    async def create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        model: str | None = None,
    ) -> str:
        sid = f"stub-{len(self._sessions)}"
        self._sessions[sid] = "idle"
        return sid

    async def send(
        self,
        session_id: str,
        prompt: str,
        *,
        system: str | None = None,
    ) -> str:
        return f"echo: {prompt}"

    async def abort(self, session_id: str) -> None:
        pass

    async def close_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    async def get_output_tokens(self, session_id: str) -> int:
        return 0

    async def shutdown(self) -> None:
        self._sessions.clear()


def test_abstract_methods_must_be_implemented() -> None:
    with pytest.raises(TypeError):
        AgentBackend()  # type: ignore[abstract]


@pytest.mark.asyncio
async def test_concrete_backend_can_be_instantiated() -> None:
    backend = StubBackend()
    assert isinstance(backend, AgentBackend)


@pytest.mark.asyncio
async def test_create_session_returns_id() -> None:
    backend = StubBackend()
    sid = await backend.create_session()
    assert isinstance(sid, str)
    assert len(sid) > 0


@pytest.mark.asyncio
async def test_send_returns_text() -> None:
    backend = StubBackend()
    sid = await backend.create_session()
    result = await backend.send(sid, "hello")
    assert result == "echo: hello"


@pytest.mark.asyncio
async def test_full_lifecycle() -> None:
    backend = StubBackend()
    sid = await backend.create_session(cwd=Path("/tmp"), permission="allow", model="gpt-4")
    result = await backend.send(sid, "work", system="be helpful")
    await backend.abort(sid)
    tokens = await backend.get_output_tokens(sid)
    await backend.close_session(sid)
    await backend.shutdown()
    assert isinstance(result, str)
    assert isinstance(tokens, int)
