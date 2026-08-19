from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from master.core.enums import Role, SessionStatus
from master.core.entities import Session
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.client import OpenCodeClient

logger = logging.getLogger(__name__)

DEFAULT_IDLE_TIMEOUT = 900.0
DEFAULT_LLM_TIMEOUT = 120.0

ROLE_PERMISSIONS: dict[Role, str] = {
    Role.WORKER: "allow",
    Role.PLANNER: "allow",
    Role.MASTER: "deny",
}


class SessionPool:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        client: OpenCodeClient,
        warmup_count: int = 2,
    ) -> None:
        self._store = store
        self._bus = bus
        self._client = client
        self._warmup_count = warmup_count

    async def __aenter__(self) -> SessionPool:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.shutdown()

    async def warmup(self) -> None:
        for _ in range(self._warmup_count):
            try:
                await self._create_session()
            except Exception:
                logger.debug("warmup: opencode not available, sessions will be created on demand")
                break

    async def acquire(
        self,
        role: Role,
        task_id: str | None = None,
        *,
        cwd: Path | None = None,
        model: str | None = None,
    ) -> Session:
        permission = ROLE_PERMISSIONS.get(role, "deny")
        row = await self._store.fetch_one(
            "SELECT * FROM sessions WHERE status = ? AND role = ? "
            "ORDER BY created_at ASC LIMIT 1",
            (SessionStatus.IDLE.value, role.value),
        )
        if row:
            session_id = row["id"]
        else:
            session_id = await self._create_session(
                cwd=cwd, permission=permission, role=role, model=model,
            )

        await self._store.execute(
            "UPDATE sessions SET role = ?, task_id = ?, status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (role.value, task_id, SessionStatus.ACTIVE.value, session_id),
        )

        await self._bus.emit(
            EventType.SESSION_CREATED, data={"role": role.value, "session_id": session_id},
        )

        row = await self._store.fetch_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return Session(
            id=row["id"],
            role=Role(row["role"]),
            pid=row["pid"],
            port=row["port"],
            status=SessionStatus(row["status"]),
            task_id=row["task_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def release(self, session_id: str) -> None:
        await self._store.execute(
            "UPDATE sessions SET status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (SessionStatus.IDLE.value, session_id),
        )
        await self._bus.emit(
            EventType.SESSION_RELEASED, data={"session_id": session_id},
        )

    async def send(
        self,
        session_id: str,
        prompt: str,
        *,
        system: str | None = None,
        timeout: float = DEFAULT_LLM_TIMEOUT,
        max_retries: int = 5,
    ) -> str:
        row = await self._store.fetch_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        if not row:
            raise ValueError(f"session {session_id} not found")
        port = row["port"]
        task_id = row.get("task_id")
        tokens_before = await self._client.get_output_tokens(port, session_id)
        for attempt in range(max_retries + 1):
            try:
                result = await asyncio.wait_for(
                    self._client.send(port, session_id, prompt, system=system),
                    timeout=timeout,
                )
                if task_id:
                    tokens_after = await self._client.get_output_tokens(port, session_id)
                    delta = max(0, tokens_after - tokens_before)
                    if delta > 0:
                        await self._store.execute(
                            "UPDATE tasks SET output_tokens = output_tokens + ? "
                            "WHERE id = ?", (delta, task_id),
                        )
                return result
            except (TimeoutError, asyncio.TimeoutError):
                if attempt >= max_retries:
                    raise
                logger.warning("LLM timeout on session %s (attempt %d/%d)", session_id, attempt + 1, max_retries)
                await self._bus.emit(
                    EventType.SESSION_TIMEOUT,
                    task_id=task_id,
                    data={"session_id": session_id, "attempt": attempt + 1, "max_retries": max_retries},
                )
                try:
                    await self._client.abort(port, session_id)
                except Exception:
                    pass

    async def reap_idle(self, timeout: float = DEFAULT_IDLE_TIMEOUT) -> int:
        rows = await self._store.fetch_all(
            "SELECT * FROM sessions WHERE status = ? "
            "AND julianday('now') - julianday(updated_at) > ?",
            (SessionStatus.IDLE.value, timeout / 86400),
        )
        for row in rows:
            await self._client.stop_server(row["pid"])
            await self._store.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
            await self._bus.emit(EventType.SESSION_REAPED, data={"session_id": row["id"]})
        return len(rows)

    async def shutdown(self) -> None:
        rows = await self._store.fetch_all("SELECT * FROM sessions")
        for row in rows:
            if row["pid"]:
                await self._client.stop_server(row["pid"])
        await self._store.execute("DELETE FROM sessions")

    async def _create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        role: Role = Role.WORKER,
        model: str | None = None,
    ) -> str:
        pid, port = await self._client.start_server(cwd=cwd, permission=permission)
        try:
            session_id = await self._client.create_session(port, "master", model=model)
        except BaseException:
            await self._client.stop_server(pid)
            raise
        await self._store.execute(
            "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
            (session_id, role.value, pid, port, SessionStatus.IDLE.value),
        )
        return session_id
