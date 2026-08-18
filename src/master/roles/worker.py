from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from master.core.enums import EscalationType, Role, WorkerStatus
from master.core.entities import Worker, WorkerBrief
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.pool import SessionPool


@dataclass(frozen=True, slots=True)
class WorkerResult:
    worker_id: str
    success: bool
    summary: str
    session_id: str | None = None
    files_changed: list[str] = field(default_factory=list)
    deviations: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True, slots=True)
class EscalationEvent:
    worker_id: str
    type: EscalationType
    message: str
    data: dict[str, Any] = field(default_factory=dict)


class WorkerManager:
    def __init__(self, store: Store, bus: EventBus, pool: SessionPool, *, model: str | None = None) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._model = model

    async def spawn(self, brief: WorkerBrief, worktree_path: Path) -> Worker:
        worker = Worker(
            id=brief.worker_id,
            task_id=brief.task_id,
            status=WorkerStatus.STARTING,
            brief_summary=brief.summary,
        )
        await self._store.execute(
            "INSERT INTO workers (id, task_id, status, brief_summary) VALUES (?, ?, ?, ?)",
            (worker.id, worker.task_id, worker.status.value, worker.brief_summary),
        )
        return worker

    async def run(self, worker: Worker, worktree_path: Path | None = None) -> WorkerResult:
        await self._update_status(worker.id, WorkerStatus.RUNNING)
        await self._bus.emit(
            EventType.WORKER_STARTED, task_id=worker.task_id, worker_id=worker.id,
            data={"summary": worker.brief_summary},
        )

        session_id: str | None = None
        try:
            session = await self._pool.acquire(
                Role.WORKER, task_id=worker.task_id, cwd=worktree_path, model=self._model,
            )
            session_id = session.id
            await self._store.execute(
                "UPDATE workers SET session_id = ? WHERE id = ?",
                (session_id, worker.id),
            )
            prompt = (
                f"Task: {worker.brief_summary}\n"
                f"Execute this task. Run tests and lint when done.\n"
                f"Commit all changes with a clear commit message before returning.\n"
                f"Return JSON: {{\"status\": \"done\"|\"escalation\", "
                f"\"summary\": \"<what you did>\", \"files\": [\"<changed files>\"], "
                f"\"deviations\": [\"<unexpected changes>\"], "
                f"\"escalation_type\": \"<if escalation>\", \"message\": \"<if escalation>\"}}"
            )
            response = await self._pool.send(session.id, prompt)

            try:
                data = json.loads(response)
            except json.JSONDecodeError:
                data = {"status": "done", "summary": response, "files": []}

            if data.get("status") == "escalation":
                await self._bus.emit(
                    EventType.WORKER_ESCALATION,
                    task_id=worker.task_id, worker_id=worker.id,
                    data=data,
                )
                await self._update_status(worker.id, WorkerStatus.BLOCKED)
                return WorkerResult(
                    worker_id=worker.id, success=False,
                    session_id=session.id,
                    summary=data.get("message", "escalation"),
                )

            await self._update_status(worker.id, WorkerStatus.DONE)
            await self._bus.emit(
                EventType.WORKER_COMPLETE,
                task_id=worker.task_id, worker_id=worker.id,
                data={"summary": data.get("summary", ""), "files": data.get("files", [])},
            )
            return WorkerResult(
                worker_id=worker.id, success=True,
                session_id=session.id,
                summary=data.get("summary", ""),
                files_changed=data.get("files", []),
                deviations=data.get("deviations", []),
            )

        except Exception as exc:
            await self._update_status(worker.id, WorkerStatus.FAILED)
            await self._bus.emit(
                EventType.WORKER_FAILED,
                task_id=worker.task_id, worker_id=worker.id,
                data={"error": str(exc)},
            )
            return WorkerResult(
                worker_id=worker.id, success=False,
                session_id=session_id,
                summary="", error=str(exc),
            )

    async def send_message(self, worker_id: str, message: str) -> str:
        row = await self._store.fetch_one(
            "SELECT session_id FROM workers WHERE id = ?", (worker_id,),
        )
        if not row or not row["session_id"]:
            raise ValueError(f"worker {worker_id} has no active session")
        return await self._pool.send(row["session_id"], message)

    async def get_status(self, worker_id: str) -> WorkerStatus:
        row = await self._store.fetch_one(
            "SELECT status FROM workers WHERE id = ?", (worker_id,),
        )
        if not row:
            raise ValueError(f"worker {worker_id} not found")
        return WorkerStatus(row["status"])

    async def _update_status(self, worker_id: str, status: WorkerStatus) -> None:
        await self._store.execute(
            "UPDATE workers SET status = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, worker_id),
        )
