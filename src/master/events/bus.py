from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from master.db.store import Store
from master.events.types import EventRecord, EventType

logger = logging.getLogger(__name__)

Unsubscribe = Callable[[], None]

_SUBSCRIBER_TIMEOUT = 5.0


class EventBus:
    def __init__(self, store: Store) -> None:
        self._store = store
        self._subscribers: list[Callable[[EventRecord], Awaitable[None]]] = []

    async def record(
        self,
        event_type: EventType,
        *,
        task_id: str | None = None,
        worker_id: str | None = None,
        project: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> EventRecord:
        data = data or {}
        if task_id and "task_title" not in data:
            row = await self._store.fetch_one(
                "SELECT summary FROM tasks WHERE id = ?", (task_id,),
            )
            if row and row["summary"]:
                data["task_title"] = row["summary"]
        data_json = json.dumps(data)
        row_id = await self._store.execute_returning(
            "INSERT INTO events (type, task_id, worker_id, project, data) "
            "VALUES (?, ?, ?, ?, ?)",
            (event_type.value, task_id, worker_id, project, data_json),
        )

        full = await self._store.fetch_one("SELECT * FROM events WHERE id = ?", (row_id,))
        assert full is not None
        return EventRecord(
            id=full["id"],
            timestamp=full["timestamp"],
            type=EventType(full["type"]),
            task_id=full["task_id"],
            worker_id=full["worker_id"],
            project=full["project"],
            data=json.loads(full["data"]) if full["data"] else {},
        )

    async def publish(self, record: EventRecord) -> None:
        for callback in self._subscribers[:]:
            try:
                await asyncio.wait_for(
                    asyncio.ensure_future(callback(record)),
                    timeout=_SUBSCRIBER_TIMEOUT,
                )
            except Exception:
                logger.exception(
                    "event subscriber failed for %s (event id=%s)",
                    record.type, record.id,
                )

    async def emit(
        self,
        event_type: EventType,
        *,
        task_id: str | None = None,
        worker_id: str | None = None,
        project: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> EventRecord:
        record = await self.record(
            event_type,
            task_id=task_id,
            worker_id=worker_id,
            project=project,
            data=data,
        )
        await self.publish(record)
        return record

    async def query(
        self,
        *,
        types: list[EventType] | None = None,
        task_id: str | None = None,
        since: str | None = None,
        limit: int | None = None,
    ) -> list[EventRecord]:
        clauses: list[str] = []
        params: list[Any] = []

        if types:
            placeholders = ",".join("?" for _ in types)
            clauses.append(f"type IN ({placeholders})")
            params.extend(t.value for t in types)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if since:
            clauses.append("timestamp > ?")
            params.append(since)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ORDER BY id DESC"
        limit_clause = f"LIMIT {limit}" if limit else ""

        rows = await self._store.fetch_all(
            f"SELECT * FROM events {where} {order} {limit_clause}",
            tuple(params),
        )
        return [
            EventRecord(
                id=r["id"],
                timestamp=r["timestamp"],
                type=EventType(r["type"]),
                task_id=r["task_id"],
                worker_id=r["worker_id"],
                project=r["project"],
                data=json.loads(r["data"]) if r["data"] else {},
            )
            for r in rows
        ]

    def subscribe(
        self, callback: Callable[[EventRecord], Awaitable[None]]
    ) -> Unsubscribe:
        self._subscribers.append(callback)

        def unsub() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return unsub
