from __future__ import annotations

from enum import StrEnum
from uuid import uuid4

from master.core.entities import Experience
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType


class ExperienceCategory(StrEnum):
    CORRECTION = "correction"
    BACK_AND_FORTH = "back_and_forth"
    USER_INPUT = "user_input"
    REVIEW_FINDING = "review_finding"
    WORKER_OUTCOME = "worker_outcome"
    BRAINSTORM_CHOICE = "brainstorm_choice"


class ExperienceRecorder:
    def __init__(self, store: Store, bus: EventBus) -> None:
        self._store = store
        self._bus = bus

    async def record(
        self,
        project: str,
        role: str,
        category: ExperienceCategory,
        content: str,
        source_task_id: str | None = None,
    ) -> Experience:
        exp_id = uuid4().hex[:12]
        await self._store.execute(
            "INSERT INTO experiences (id, project, role, category, content, source_task_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (exp_id, project, role, category.value, content, source_task_id),
        )
        await self._bus.emit(
            EventType.EXPERIENCE_RECORDED, project=project,
            data={"id": exp_id, "role": role, "category": category.value},
        )
        row = await self._store.fetch_one("SELECT * FROM experiences WHERE id = ?", (exp_id,))
        return Experience(
            id=row["id"], project=row["project"], role=row["role"],
            category=row["category"], content=row["content"],
            source_task_id=row["source_task_id"], created_at=row["created_at"],
        )

    async def query(
        self,
        *,
        project: str | None = None,
        role: str | None = None,
        category: ExperienceCategory | None = None,
        limit: int = 50,
    ) -> list[Experience]:
        clauses: list[str] = []
        params: list[str] = []
        if project:
            clauses.append("project = ?")
            params.append(project)
        if role:
            clauses.append("role = ?")
            params.append(role)
        if category:
            clauses.append("category = ?")
            params.append(category.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._store.fetch_all(
            f"SELECT * FROM experiences {where} ORDER BY created_at DESC LIMIT {limit}",
            tuple(params),
        )
        return [
            Experience(
                id=r["id"], project=r["project"], role=r["role"],
                category=r["category"], content=r["content"],
                source_task_id=r["source_task_id"], created_at=r["created_at"],
            )
            for r in rows
        ]

    async def similar(self, content: str, limit: int = 5) -> list[Experience]:
        words = content.lower().split()
        if not words:
            return []
        clauses = [f"LOWER(content) LIKE '%' || ? || '%'" for _ in words]
        where = " OR ".join(clauses)
        rows = await self._store.fetch_all(
            f"SELECT * FROM experiences WHERE {where} ORDER BY created_at DESC LIMIT {limit}",
            tuple(words),
        )
        return [
            Experience(
                id=r["id"], project=r["project"], role=r["role"],
                category=r["category"], content=r["content"],
                source_task_id=r["source_task_id"], created_at=r["created_at"],
            )
            for r in rows
        ]
