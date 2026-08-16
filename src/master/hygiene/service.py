from __future__ import annotations

import asyncio
import os
from typing import Any

from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.hygiene.diagnosis import Diagnosis, diagnose_task, diagnose_worker
from master.hygiene.policy import HygieneConfig, resolve_action


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


_TERMINAL = {"done", "failed", "cancelled"}


class HygieneService:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: Any,
        worktrees: Any,
        inbox: Any,
        config: HygieneConfig,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._worktrees = worktrees
        self._inbox = inbox
        self._config = config
        self._task: asyncio.Task | None = None
        self._running = False

    async def run_scan(self) -> dict[str, Any]:
        reaped = await self.reap_sessions()
        diagnosed = await self.diagnose_tasks()
        workers = await self.diagnose_workers()
        expired = await self.expire_inbox()
        pruned_events = await self.prune_events()
        pruned_completed = await self.prune_completed()
        return {
            "sessions_reaped": reaped,
            "tasks_diagnosed": len(diagnosed),
            "workers_diagnosed": len(workers),
            "inbox_expired": expired,
            "events_pruned": pruned_events,
            "completed_pruned": pruned_completed,
        }

    async def reap_sessions(self) -> int:
        rows = await self._store.fetch_all("SELECT * FROM sessions")
        reaped = 0
        for row in rows:
            pid = row.get("pid")
            if not pid:
                continue
            if not _pid_alive(pid):
                await self._store.execute(
                    "DELETE FROM sessions WHERE id = ?", (row["id"],),
                )
                await self._bus.emit(
                    EventType.HYGIENE_SESSION_REAPED,
                    data={"session_id": row["id"], "pid": pid, "reason": "dead_pid"},
                )
                reaped += 1
            elif row["status"] == "idle":
                age_row = await self._store.fetch_val(
                    "SELECT (julianday('now') - julianday(updated_at)) * 86400 "
                    "FROM sessions WHERE id = ?",
                    (row["id"],),
                )
                if age_row and float(age_row) > self._config.session_idle_timeout:
                    try:
                        os.kill(pid, 15)
                    except OSError:
                        pass
                    await self._store.execute(
                        "DELETE FROM sessions WHERE id = ?", (row["id"],),
                    )
                    await self._bus.emit(
                        EventType.HYGIENE_SESSION_REAPED,
                        data={"session_id": row["id"], "reason": "idle_timeout"},
                    )
                    reaped += 1
        return reaped

    async def diagnose_tasks(self) -> list[Diagnosis]:
        rows = await self._store.fetch_all(
            "SELECT * FROM tasks WHERE status NOT IN ('done', 'failed', 'cancelled') "
            "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
            (self._config.task_stuck_timeout,),
        )
        results: list[Diagnosis] = []
        for row in rows:
            d = await diagnose_task(
                self._store, self._bus, self._pool, dict(row), self._config,
            )
            if d.root_cause == "still_working":
                continue
            action = resolve_action(self._config.policy, d.root_cause)
            await self._bus.emit(
                EventType.HYGIENE_TASK_DIAGNOSED,
                task_id=d.task_id,
                data={"root_cause": d.root_cause, "action": action, "detail": d.detail},
            )
            results.append(d)
        return results

    async def diagnose_workers(self) -> list[Diagnosis]:
        rows = await self._store.fetch_all(
            "SELECT * FROM workers WHERE status IN ('starting', 'running') "
            "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
            (self._config.worker_stuck_timeout,),
        )
        results: list[Diagnosis] = []
        for row in rows:
            d = await diagnose_worker(
                self._store, self._bus, self._pool, dict(row), self._config,
            )
            if d.root_cause == "still_working":
                continue
            await self._bus.emit(
                EventType.HYGIENE_WORKER_DIAGNOSED,
                task_id=d.task_id,
                data={"root_cause": d.root_cause, "worker_id": row["id"]},
            )
            results.append(d)
        return results

    async def expire_inbox(self) -> int:
        result = await self._store.fetch_val(
            "SELECT COUNT(*) FROM inbox WHERE status = 'pending' "
            "AND (julianday('now') - julianday(created_at)) * 86400 > ?",
            (self._config.inbox_expiry,),
        )
        count = int(result) if result else 0
        if count:
            await self._store.execute(
                "UPDATE inbox SET status = 'expired' "
                "WHERE status = 'pending' "
                "AND (julianday('now') - julianday(created_at)) * 86400 > ?",
                (self._config.inbox_expiry,),
            )
            await self._bus.emit(
                EventType.HYGIENE_INBOX_EXPIRED,
                data={"count": count},
            )
        return count

    async def prune_events(self) -> int:
        result = await self._store.fetch_val(
            "SELECT COUNT(*) FROM events "
            "WHERE (julianday('now') - julianday(timestamp)) * 86400 > ?",
            (self._config.event_retention,),
        )
        count = int(result) if result else 0
        if count:
            await self._store.execute(
                "DELETE FROM events "
                "WHERE (julianday('now') - julianday(timestamp)) * 86400 > ?",
                (self._config.event_retention,),
            )
            await self._bus.emit(
                EventType.HYGIENE_EVENTS_PRUNED,
                data={"count": count},
            )
        return count

    async def prune_completed(self) -> int:
        result = await self._store.fetch_val(
            "SELECT COUNT(*) FROM tasks "
            "WHERE status IN ('done', 'failed', 'cancelled') "
            "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
            (self._config.completed_retention,),
        )
        count = int(result) if result else 0
        if count:
            await self._store.execute(
                "DELETE FROM workers WHERE task_id IN ("
                "  SELECT id FROM tasks "
                "  WHERE status IN ('done', 'failed', 'cancelled') "
                "  AND (julianday('now') - julianday(updated_at)) * 86400 > ?)",
                (self._config.completed_retention,),
            )
            await self._store.execute(
                "DELETE FROM tasks "
                "WHERE status IN ('done', 'failed', 'cancelled') "
                "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
                (self._config.completed_retention,),
            )
            await self._bus.emit(
                EventType.HYGIENE_COMPLETED_PRUNED,
                data={"count": count},
            )
        return count

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.run_scan()
            except Exception:
                pass
            await asyncio.sleep(self._config.interval)
