from __future__ import annotations

import asyncio
import logging

from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.hygiene.policy import HygieneConfig
from master.inbox.manager import InboxManager
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager

logger = logging.getLogger(__name__)


class HygieneService:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        worktrees: WorktreeManager,
        inbox: InboxManager,
        config: HygieneConfig,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._worktrees = worktrees
        self._inbox = inbox
        self._config = config
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._config.enabled:
            self._task = asyncio.create_task(self._loop(), name="hygiene-loop")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._config.interval)
                await self.run_scan()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("hygiene scan failed")

    async def run_scan(self) -> dict:
        results: dict[str, int] = {}

        reaped = await self._reap_sessions()
        results["sessions_reaped"] = reaped

        expired = await self._expire_inbox()
        results["inbox_expired"] = expired

        pruned = await self._prune_events()
        results["events_pruned"] = pruned

        archived = await self._prune_completed()
        results["completed_pruned"] = archived

        return results

    async def _reap_sessions(self) -> int:
        import os
        rows = await self._store.fetch_all(
            "SELECT * FROM sessions WHERE status = 'idle' "
            "AND julianday('now') - julianday(updated_at) > ?",
            (self._config.session_idle_timeout / 86400,),
        )
        reaped = 0
        for row in rows:
            pid = row.get("pid")
            if pid:
                try:
                    os.kill(pid, 0)
                except (OSError, ProcessLookupError):
                    pass
            await self._store.execute(
                "DELETE FROM sessions WHERE id = ?", (row["id"],),
            )
            await self._bus.emit(
                EventType.HYGIENE_SESSION_REAPED,
                data={"session_id": row["id"]},
            )
            reaped += 1
        return reaped

    async def _expire_inbox(self) -> int:
        rows = await self._store.fetch_all(
            "SELECT id FROM inbox WHERE status = 'pending' "
            "AND julianday('now') - julianday(created_at) > ?",
            (self._config.inbox_expiry / 86400,),
        )
        for row in rows:
            await self._store.execute(
                "UPDATE inbox SET status = 'expired' WHERE id = ?",
                (row["id"],),
            )
            await self._bus.emit(
                EventType.HYGIENE_INBOX_EXPIRED,
                data={"card_id": row["id"]},
            )
        return len(rows)

    async def _prune_events(self) -> int:
        result = await self._store.fetch_val(
            "SELECT COUNT(*) FROM events "
            "WHERE julianday('now') - julianday(timestamp) > ?",
            (self._config.event_retention / 86400,),
        )
        if result and result > 0:
            await self._store.execute(
                "DELETE FROM events "
                "WHERE julianday('now') - julianday(timestamp) > ?",
                (self._config.event_retention / 86400,),
            )
            await self._bus.emit(
                EventType.HYGIENE_EVENTS_PRUNED,
                data={"count": result},
            )
        return result or 0

    async def _prune_completed(self) -> int:
        rows = await self._store.fetch_all(
            "SELECT id FROM tasks WHERE status IN ('done', 'failed', 'cancelled') "
            "AND julianday('now') - julianday(updated_at) > ?",
            (self._config.completed_retention / 86400,),
        )
        count = len(rows)
        if count > 0:
            for row in rows:
                await self._store.execute(
                    "DELETE FROM workers WHERE task_id = ?", (row["id"],),
                )
                await self._store.execute(
                    "DELETE FROM tasks WHERE id = ?", (row["id"],),
                )
            await self._bus.emit(
                EventType.HYGIENE_COMPLETED_PRUNED,
                data={"count": count},
            )
        return count
