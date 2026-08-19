from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from uuid import uuid4

from master.config import ProjectConfig
from master.core.entities import Answer, BrainstormRound, BrainstormSession, Question
from master.core.enums import VALID_BRAINSTORM_TRANSITIONS, BrainstormStatus, Role
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager, _questions_to_json
from master.intelligence.experiences import ExperienceCategory, ExperienceRecorder
from master.sessions.pool import SessionPool

logger = logging.getLogger(__name__)


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")
    return slug or "topic"


class BrainstormRunner:
    """Drives one brainstorm session through research/question/answer rounds."""

    def __init__(
        self,
        session: BrainstormSession,
        project: ProjectConfig,
        inbox: InboxManager,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        data_dir: Path,
        model: str | None = None,
        experiences: ExperienceRecorder | None = None,
    ) -> None:
        self._session = session
        self._project = project
        self._inbox = inbox
        self._store = store
        self._bus = bus
        self._pool = pool
        self._data_dir = data_dir
        self._model = model
        self._experiences = experiences
        self._opencode_session_id: str | None = None
        self._round_number = 0

    async def run(self) -> Path:
        await self._persist_session()
        await self._bus.emit(
            EventType.BRAINSTORM_STARTED,
            project=self._session.project,
            data={"topic": self._session.topic, "session_id": self._session.session_id},
        )

        oc_session = await self._pool.acquire(Role.RESEARCHER, model=self._model)
        self._opencode_session_id = oc_session.id

        try:
            spec_content = await self._round_loop()
            spec_path = await self._write_spec(spec_content)
            await self._set_status(BrainstormStatus.DONE)
            await self._bus.emit(
                EventType.BRAINSTORM_COMPLETED,
                project=self._session.project,
                data={
                    "topic": self._session.topic,
                    "spec_path": str(spec_path),
                    "session_id": self._session.session_id,
                },
            )
            return spec_path
        finally:
            if self._opencode_session_id:
                try:
                    await self._pool.release(self._opencode_session_id)
                except (RuntimeError, Exception):
                    pass

    async def _round_loop(self) -> str:
        accumulated_answers: list[str] = []

        while True:
            self._round_number += 1
            await self._set_status(BrainstormStatus.RESEARCHING)
            await self._bus.emit(
                EventType.BRAINSTORM_RESEARCH_STARTED,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            prompt = self._build_prompt(accumulated_answers)
            response = await self._pool.send(self._opencode_session_id, prompt)

            await self._bus.emit(
                EventType.BRAINSTORM_RESEARCH_COMPLETE,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            try:
                data = json.loads(response)
            except (json.JSONDecodeError, TypeError):
                data = {"context": response, "questions": [], "phase": "done", "spec": response}

            phase = data.get("phase", "done")

            questions_data = data.get("questions", [])

            if phase == "done" or not questions_data:
                # No questions and not done would otherwise deadlock on
                # wait_for_answer with a zero-question card — treat as done.
                # Fast-forward through the design states — nothing left to gather.
                await self._set_status(BrainstormStatus.WAITING)
                await self._set_status(BrainstormStatus.DRAFTING)
                await self._set_status(BrainstormStatus.REVIEW)
                return data.get("spec", data.get("context", ""))

            questions = [
                Question(
                    text=q["text"],
                    options=tuple(q.get("options", ())),
                    descriptions=tuple(q.get("descriptions", ())),
                    recommended=q.get("recommended", -1),
                    multi_select=q.get("multi_select", False),
                )
                for q in questions_data
            ]

            round_entity = BrainstormRound(
                round_id=uuid4().hex[:12],
                session_id=self._session.session_id,
                round_number=self._round_number,
                context=data.get("context", ""),
                questions=tuple(questions),
            )
            await self._persist_round(round_entity)

            await self._set_status(BrainstormStatus.WAITING)

            await self._store.execute(
                "INSERT OR IGNORE INTO tasks (id, project, status, kind, summary) "
                "VALUES (?, ?, 'planning', 'investigation', ?)",
                (
                    self._session.session_id, self._session.project,
                    f"brainstorm: {self._session.topic}",
                ),
            )
            card_id = await self._inbox.create_card(
                task_id=self._session.session_id,
                questions=questions,
                context=data.get("context", ""),
                source_type="brainstorm",
                session_id=self._session.session_id,
            )

            await self._bus.emit(
                EventType.BRAINSTORM_ROUND_PRESENTED,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            answers: list[Answer] = await self._inbox.wait_for_answer(card_id)

            await self._bus.emit(
                EventType.BRAINSTORM_ROUND_ANSWERED,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            await self._record_choices(questions, answers)

            accumulated_answers.append(self._format_answers(questions, answers))

    async def _record_choices(self, questions: list[Question], answers: list[Answer]) -> None:
        if not self._experiences:
            return
        for a in answers:
            q = questions[a.question_index] if a.question_index < len(questions) else None
            if not q or a.selected_option is None or a.selected_option >= len(q.options):
                continue
            other = [opt for i, opt in enumerate(q.options) if i != a.selected_option]
            content = (
                f"Q: {q.text}\n"
                f"Chose: {q.options[a.selected_option]}\n"
                f"Over: {', '.join(other)}"
            )
            if a.clarification:
                content += f"\nNote: {a.clarification}"
            await self._experiences.record(
                project=self._session.project,
                role=Role.RESEARCHER.value,
                category=ExperienceCategory.BRAINSTORM_CHOICE,
                content=content,
                source_task_id=self._session.session_id,
            )

    def _format_answers(self, questions: list[Question], answers: list[Answer]) -> str:
        parts = []
        for a in answers:
            q = questions[a.question_index] if a.question_index < len(questions) else None
            if q and a.selected_option is not None and a.selected_option < len(q.options):
                part = f"Q: {q.text} → {q.options[a.selected_option]}"
            elif q and a.clarification:
                part = f"Q: {q.text} → SKIPPED (note: {a.clarification})"
            elif q:
                part = f"Q: {q.text} → SKIPPED"
            else:
                part = f"Q{a.question_index}: SKIPPED"
            if a.clarification and "note:" not in part:
                part += f" (note: {a.clarification})"
            parts.append(part)
        return "\n".join(parts)

    def _build_prompt(self, previous_answers: list[str]) -> str:
        from master.roles.researcher import build_researcher_prompt
        formatted_previous = None
        if previous_answers:
            formatted_previous = [
                f"Round {i}: {ans}"
                for i, ans in enumerate(previous_answers, 1)
            ]
        return build_researcher_prompt(
            project=self._project.name,
            project_path=self._project.path,
            topic=self._session.topic,
            round_number=self._round_number,
            previous_answers=formatted_previous,
        )

    async def _write_spec(self, content: str) -> Path:
        plans_dir = self._data_dir / "plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        spec_path = plans_dir / f"{_slug(self._session.topic)}.md"
        spec_path.write_text(content, encoding="utf-8")
        return spec_path

    async def _persist_session(self) -> None:
        await self._store.execute(
            "INSERT OR REPLACE INTO brainstorm_sessions (id, project, topic, status) "
            "VALUES (?, ?, ?, ?)",
            (
                self._session.session_id, self._session.project,
                self._session.topic, self._session.status.value,
            ),
        )

    async def _persist_round(self, round: BrainstormRound) -> None:
        await self._store.execute(
            "INSERT INTO brainstorm_rounds (id, session_id, round_number, context, questions) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                round.round_id, round.session_id, round.round_number,
                round.context, _questions_to_json(list(round.questions)),
            ),
        )

    async def _set_status(self, status: BrainstormStatus) -> None:
        current = self._session.status
        if status != current and status not in VALID_BRAINSTORM_TRANSITIONS.get(current, set()):
            logger.warning("invalid brainstorm transition: %s -> %s", current, status)
            return
        object.__setattr__(self._session, "status", status)
        await self._store.execute(
            "UPDATE brainstorm_sessions SET status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, self._session.session_id),
        )


class ResearcherPool:
    """Tracks and supervises concurrently running brainstorm sessions."""

    def __init__(
        self,
        store: Store,
        bus: EventBus,
        inbox: InboxManager,
        session_pool: SessionPool,
        data_dir: Path,
        experiences: ExperienceRecorder | None = None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._inbox = inbox
        self._session_pool = session_pool
        self._data_dir = data_dir
        self._experiences = experiences
        self._sessions: dict[str, BrainstormSession] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    async def start(
        self, project: ProjectConfig, topic: str, model: str | None = None,
    ) -> BrainstormSession:
        session = BrainstormSession(
            session_id=uuid4().hex[:12],
            project=project.name,
            topic=topic,
            status=BrainstormStatus.RESEARCHING,
        )
        self._sessions[session.session_id] = session

        runner = BrainstormRunner(
            session=session, project=project, inbox=self._inbox,
            store=self._store, bus=self._bus, pool=self._session_pool,
            data_dir=self._data_dir, model=model, experiences=self._experiences,
        )
        task = asyncio.create_task(
            runner.run(), name=f"brainstorm:{session.session_id}",
        )
        self._tasks[session.session_id] = task
        task.add_done_callback(lambda t: self._on_done(session.session_id, t))
        return session

    async def cancel(self, session_id: str) -> None:
        task = self._tasks.pop(session_id, None)
        if task and not task.done():
            task.cancel()
        session = self._sessions.get(session_id)
        if session:
            object.__setattr__(session, "status", BrainstormStatus.CANCELLED)
        await self._store.execute(
            "UPDATE brainstorm_sessions SET status = ? WHERE id = ?",
            (BrainstormStatus.CANCELLED.value, session_id),
        )
        await self._bus.emit(
            EventType.BRAINSTORM_CANCELLED,
            data={"session_id": session_id},
        )

    def active(self, project: str | None = None) -> list[BrainstormSession]:
        terminal = {BrainstormStatus.DONE, BrainstormStatus.CANCELLED}
        sessions = [s for s in self._sessions.values() if s.status not in terminal]
        if project:
            sessions = [s for s in sessions if s.project == project]
        return sessions

    def all_sessions(self, project: str | None = None) -> list[BrainstormSession]:
        sessions = list(self._sessions.values())
        if project:
            sessions = [s for s in sessions if s.project == project]
        return sessions

    def get(self, session_id: str) -> BrainstormSession | None:
        return self._sessions.get(session_id)

    def _on_done(self, session_id: str, task: asyncio.Task) -> None:
        self._tasks.pop(session_id, None)
        if not task.cancelled() and task.exception():
            logger.warning(
                "brainstorm session %s failed: %s", session_id, task.exception(),
            )
