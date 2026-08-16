from __future__ import annotations

from master.core.entities import Session
from master.core.enums import Role


class SessionPool:
    """Stub — full implementation in arch task 4."""

    async def acquire(self, role: Role, task_id: str | None = None) -> Session:
        raise NotImplementedError

    async def release(self, session_id: str) -> None:
        raise NotImplementedError

    async def send(self, session_id: str, prompt: str) -> str:
        raise NotImplementedError

    async def warmup(self, count: int = 2) -> None:
        raise NotImplementedError

    async def shutdown(self) -> None:
        raise NotImplementedError
