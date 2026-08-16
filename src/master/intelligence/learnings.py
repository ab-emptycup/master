from __future__ import annotations

import json
from uuid import uuid4

from master.core.entities import Experience, Learning
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder


class LearningExtractor:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        inbox: InboxManager,
        recorder: ExperienceRecorder,
    ) -> None:
        self._store = store
        self._bus = bus
        self._inbox = inbox
        self._recorder = recorder

    async def check_for_learning(self, experience: Experience) -> Learning | None:
        similar = await self._recorder.similar(experience.content, limit=5)
        matching = [
            e for e in similar
            if e.id != experience.id and e.role == experience.role
        ]
        if len(matching) < 1:
            return None

        learning_id = uuid4().hex[:12]
        content = f"Pattern from {len(matching) + 1} experiences: {experience.content}"
        source_ids = json.dumps([experience.id] + [m.id for m in matching])

        await self._store.execute(
            "INSERT INTO learnings (id, project, role, content, confirmed, source_experience_ids) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (learning_id, experience.project, experience.role, content, 0, source_ids),
        )

        await self._bus.emit(
            EventType.LEARNING_EXTRACTED,
            project=experience.project,
            data={"learning_id": learning_id, "experience_count": len(matching) + 1},
        )

        row = await self._store.fetch_one("SELECT * FROM learnings WHERE id = ?", (learning_id,))
        return Learning(
            id=row["id"], project=row["project"], role=row["role"],
            content=row["content"], confirmed=bool(row["confirmed"]),
            source_experience_ids=tuple(json.loads(row["source_experience_ids"])),
            created_at=row["created_at"],
        )

    async def periodic_sweep(self) -> list[Learning]:
        experiences = await self._recorder.query(limit=100)
        results: list[Learning] = []
        seen: set[str] = set()
        for exp in experiences:
            if exp.id in seen:
                continue
            seen.add(exp.id)
            learning = await self.check_for_learning(exp)
            if learning:
                results.append(learning)
        return results

    async def confirm(self, learning_id: str) -> None:
        await self._store.execute(
            "UPDATE learnings SET confirmed = 1 WHERE id = ?", (learning_id,),
        )
        await self._bus.emit(
            EventType.LEARNING_CONFIRMED, data={"learning_id": learning_id},
        )

    async def reject(self, learning_id: str) -> None:
        await self._store.execute(
            "DELETE FROM learnings WHERE id = ?", (learning_id,),
        )
        await self._bus.emit(
            EventType.LEARNING_REJECTED, data={"learning_id": learning_id},
        )

    async def active_for_prompt(self, project: str, role: str) -> str:
        rows = await self._store.fetch_all(
            "SELECT content FROM learnings WHERE confirmed = 1 "
            "AND (project IS NULL OR project = ?) "
            "AND (role IS NULL OR role = ?) "
            "ORDER BY created_at",
            (project, role),
        )
        if not rows:
            return ""
        lines = [f"- {r['content']}" for r in rows]
        return "## Learned Guidelines\n" + "\n".join(lines) + "\n"
