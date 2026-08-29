"""TaskSupervisor — centralizes planner claiming and lifecycle."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import uuid4

from master.core.entities import Task
from master.core.enums import TaskStatus
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventRecord, EventType

logger = logging.getLogger(__name__)


class AgentLike(Protocol):
    async def run(self, task: Task) -> Any: ...


AgentFactory = Callable[[str], AgentLike]


class Orchestrator:
    """Claim queued tasks and run their planners.

    Replaces the inline planner spawning that was spread across
    MasterApp._handle_input and MasterApp._resume_recovered_tasks.
    """

    def __init__(
        self,
        store: Store,
        bus: EventBus,
        agent_factory: AgentFactory,
    ) -> None:
        self._store = store
        self._bus = bus
        self._agent_factory = agent_factory
        self._active: dict[str, asyncio.Task[Any]] = {}
        self._unsub: Callable[[], None] | None = None
        self._accepting = False

    @property
    def active_count(self) -> int:
        return len(self._active)

    @property
    def active_task_ids(self) -> frozenset[str]:
        return frozenset(self._active)

    async def start(self) -> None:
        self._accepting = True
        self._unsub = self._bus.subscribe(self._on_event)
        rows = await self._store.fetch_all(
            "SELECT id FROM tasks WHERE status = 'queued'"
        )
        for row in rows:
            await self.submit_task(row["id"])

    async def stop(self) -> None:
        self._accepting = False
        if self._unsub:
            self._unsub()
            self._unsub = None
        for t in self._active.values():
            t.cancel()
        for t in list(self._active.values()):
            with suppress(asyncio.CancelledError):
                await t
        self._active.clear()

    async def cancel_all(self) -> None:
        """Cancel all active planners without stopping the supervisor."""
        for t in list(self._active.values()):
            t.cancel()
        for t in list(self._active.values()):
            with suppress(asyncio.CancelledError):
                await t
        self._active.clear()

    async def cancel_task(self, task_id: str) -> None:
        """Cancel a single active planner by task ID."""
        t = self._active.pop(task_id, None)
        if t:
            t.cancel()
            with suppress(asyncio.CancelledError):
                await t

    async def submit_task(self, task_id: str) -> None:
        if not self._accepting:
            return
        if task_id in self._active:
            return

        claim_id = uuid4().hex
        now = datetime.now(UTC).isoformat()

        await self._store.execute(
            "UPDATE tasks SET status = 'planning', "
            "planner_claim_id = ?, planner_claimed_at = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
            "WHERE id = ? AND status = 'queued'",
            (claim_id, now, task_id),
        )

        row = await self._store.fetch_one(
            "SELECT id, project, status, summary, target_ref, scope, "
            "planner_claim_id FROM tasks "
            "WHERE id = ? AND planner_claim_id = ?",
            (task_id, claim_id),
        )
        if row is None:
            return

        raw_scope = row.get("scope") or ""
        scope = tuple(raw_scope.split(",")) if raw_scope else ("plan", "implement", "review")
        task = Task(
            id=row["id"],
            project=row["project"],
            status=TaskStatus(row["status"]),
            summary=row["summary"],
            target_ref=row.get("target_ref"),
            scope=scope,
        )

        agent = self._agent_factory(task.project)
        t = asyncio.create_task(agent.run(task), name=f"agent:{task.id}")
        t._agent = agent
        self._active[task_id] = t
        t.add_done_callback(lambda fut: self._on_agent_done(task_id, fut))

    async def send_feedback(self, task_id: str, message: str) -> None:
        """Deliver user feedback to a running agent."""
        agent_task = self._active.get(task_id)
        if not agent_task:
            return
        agent = getattr(agent_task, '_agent', None)
        if agent:
            await agent.send_feedback(message)

    def _on_agent_done(self, task_id: str, fut: asyncio.Task[Any]) -> None:
        self._active.pop(task_id, None)
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc:
            logger.error(
                "planner %s crashed: %s", task_id, exc, exc_info=exc,
            )
            asyncio.create_task(self._mark_failed(task_id, str(exc)))

    async def _mark_failed(self, task_id: str, reason: str) -> None:
        await self._bus.emit(
            EventType.TASK_FAILED,
            task_id=task_id,
            data={"reason": reason},
        )
        await self._store.execute(
            "UPDATE tasks SET status = 'failed', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
            "WHERE id = ?",
            (task_id,),
        )

    async def _on_event(self, record: EventRecord) -> None:
        if record.type == EventType.TASK_QUEUED:
            task_id = record.task_id
            if task_id:
                await self.submit_task(task_id)
