from __future__ import annotations

from typing import Any


class SessionPool:
    """Session pool interface — full implementation in arch task 4."""

    async def acquire(self, role: Any, task_id: str | None = None) -> Any:
        raise NotImplementedError

    async def release(self, session_id: str) -> None:
        raise NotImplementedError

    async def send(self, session_id: str, prompt: str) -> str:
        raise NotImplementedError

    async def warmup(self, count: int = 2) -> None:
        raise NotImplementedError

    async def shutdown(self) -> None:
        raise NotImplementedError
