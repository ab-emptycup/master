from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from uuid import uuid4

from master.core.enums import InboxStatus
from master.core.entities import Answer, CompoundCard, Question
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType


def _questions_to_json(questions: list[Question]) -> str:
    return json.dumps([
        {
            "text": q.text,
            "options": list(q.options),
            "descriptions": list(q.descriptions),
            "recommended": q.recommended,
            "multi_select": q.multi_select,
            "followups": {str(k): list(v) for k, v in q.followups.items()},
            "label": q.label,
        }
        for q in questions
    ])


def _questions_from_json(raw: str) -> tuple[Question, ...]:
    data = json.loads(raw)
    return tuple(
        Question(
            text=q["text"],
            options=tuple(q["options"]),
            descriptions=tuple(q.get("descriptions", ())),
            recommended=q.get("recommended", -1),
            multi_select=q.get("multi_select", False),
            followups={int(k): tuple(v) for k, v in q.get("followups", {}).items()},
            label=q.get("label", ""),
        )
        for q in data
    )


def _answers_to_json(answers: list[Answer]) -> str:
    return json.dumps([
        {
            "question_index": a.question_index,
            "selected_option": a.selected_option,
            "selected_options": list(a.selected_options),
            "clarification": a.clarification,
        }
        for a in answers
    ])


def _answers_from_json(raw: str) -> tuple[Answer, ...]:
    data = json.loads(raw)
    return tuple(
        Answer(
            question_index=a["question_index"],
            selected_option=a.get("selected_option"),
            selected_options=tuple(a.get("selected_options", ())),
            clarification=a.get("clarification", ""),
        )
        for a in data
    )


class InboxManager:
    def __init__(self, store: Store, bus: EventBus) -> None:
        self._store = store
        self._bus = bus
        self._waiters: dict[str, asyncio.Event] = {}
        self._review_waiters: dict[str, asyncio.Event] = {}

    async def create_card(
        self,
        task_id: str,
        questions: list[Question],
        context: str = "",
        source_type: str = "task",
        session_id: str | None = None,
    ) -> str:
        card_id = uuid4().hex[:12]
        questions_json = _questions_to_json(questions)
        await self._store.execute(
            "INSERT INTO inbox (id, task_id, questions, status, context, source_type, session_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (card_id, task_id, questions_json, InboxStatus.PENDING.value,
             context, source_type, session_id),
        )
        self._waiters[card_id] = asyncio.Event()
        await self._bus.emit(
            EventType.QUESTIONS_QUEUED,
            task_id=task_id,
            data={"card_id": card_id, "count": len(questions)},
        )
        return card_id

    async def answer(self, card_id: str, answers: list[Answer]) -> None:
        answers_json = _answers_to_json(answers)
        await self._store.execute(
            "UPDATE inbox SET answers = ?, status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
            "WHERE id = ?",
            (answers_json, InboxStatus.ANSWERED.value, card_id),
        )
        row = await self._store.fetch_one(
            "SELECT task_id FROM inbox WHERE id = ?", (card_id,)
        )
        task_id = row["task_id"] if row else None
        await self._bus.emit(
            EventType.QUESTIONS_ANSWERED,
            task_id=task_id,
            data={"card_id": card_id},
        )
        if card_id in self._waiters:
            self._waiters[card_id].set()
            self._waiters.pop(card_id, None)

    async def pending(self, task_id: str | None = None) -> list[CompoundCard]:
        if task_id:
            rows = await self._store.fetch_all(
                "SELECT * FROM inbox WHERE status = ? AND task_id = ? ORDER BY created_at",
                (InboxStatus.PENDING.value, task_id),
            )
        else:
            # Only show cards for active tasks
            rows = await self._store.fetch_all(
                "SELECT i.* FROM inbox i "
                "JOIN tasks t ON i.task_id = t.id "
                "WHERE i.status = ? "
                "AND t.status NOT IN ('done', 'failed', 'cancelled') "
                "ORDER BY i.created_at",
                (InboxStatus.PENDING.value,),
            )
        return [self._row_to_card(r) for r in rows]

    async def get_card(self, card_id: str) -> CompoundCard | None:
        row = await self._store.fetch_one(
            "SELECT * FROM inbox WHERE id = ?", (card_id,)
        )
        if row is None:
            return None
        return self._row_to_card(row)

    async def wait_for_answer(
        self, card_id: str, timeout: float | None = None
    ) -> list[Answer]:
        if card_id not in self._waiters:
            self._waiters[card_id] = asyncio.Event()
        event = self._waiters[card_id]
        # Check if already answered
        row = await self._store.fetch_one(
            "SELECT status, answers FROM inbox WHERE id = ?", (card_id,)
        )
        if row and row["status"] == InboxStatus.ANSWERED.value and row["answers"]:
            self._waiters.pop(card_id, None)
            return list(_answers_from_json(row["answers"]))
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self._waiters.pop(card_id, None)
            raise
        self._waiters.pop(card_id, None)
        row = await self._store.fetch_one(
            "SELECT answers FROM inbox WHERE id = ?", (card_id,)
        )
        if row and row["answers"]:
            return list(_answers_from_json(row["answers"]))
        return []

    async def create_review_card(self, session_id: str, section_title: str, content: str) -> str:
        card_id = uuid4().hex[:12]
        await self._store.execute(
            "INSERT INTO review_cards (id, session_id, section_title, content, status) "
            "VALUES (?, ?, ?, ?, ?)",
            (card_id, session_id, section_title, content, InboxStatus.PENDING.value),
        )
        self._review_waiters[card_id] = asyncio.Event()
        return card_id

    async def submit_review(self, card_id: str, feedback: str) -> None:
        await self._store.execute(
            "UPDATE review_cards SET feedback = ?, status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (feedback, InboxStatus.ANSWERED.value, card_id),
        )
        if card_id in self._review_waiters:
            self._review_waiters[card_id].set()
            self._review_waiters.pop(card_id, None)

    async def wait_for_review(self, card_id: str, timeout: float | None = None) -> str:
        if card_id not in self._review_waiters:
            self._review_waiters[card_id] = asyncio.Event()
        event = self._review_waiters[card_id]
        row = await self._store.fetch_one(
            "SELECT status, feedback FROM review_cards WHERE id = ?", (card_id,)
        )
        if row and row["status"] == InboxStatus.ANSWERED.value:
            self._review_waiters.pop(card_id, None)
            return row["feedback"] or ""
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self._review_waiters.pop(card_id, None)
            raise
        self._review_waiters.pop(card_id, None)
        row = await self._store.fetch_one(
            "SELECT feedback FROM review_cards WHERE id = ?", (card_id,)
        )
        return row["feedback"] or "" if row else ""

    def _row_to_card(self, row: dict) -> CompoundCard:
        questions = _questions_from_json(row["questions"])
        answers = ()
        if row["answers"]:
            answers = _answers_from_json(row["answers"])
        return CompoundCard(
            id=row["id"],
            task_id=row["task_id"],
            questions=questions,
            answers=answers,
            status=InboxStatus(row["status"]),
            context=row["context"] or "",
            source_type=row["source_type"] or "task",
            session_id=row["session_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
