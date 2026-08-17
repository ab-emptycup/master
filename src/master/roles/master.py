from __future__ import annotations

import asyncio
import json
import re

from master.config import ProjectConfig
from master.core.entities import RouteResult
from master.core.enums import Role, RouteAction, TaskKind
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.pool import SessionPool


class MasterRouter:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        projects: tuple[ProjectConfig, ...],
        batch_window: float = 1.0,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._projects = projects
        self._batch_window = batch_window
        self._batch_queue: asyncio.Queue[str] = asyncio.Queue()
        self._batching = False
        self._batch_task: asyncio.Task | None = None

    async def route(self, text: str, *, task_id: str | None = None) -> RouteResult:
        await self._bus.emit(EventType.INPUT_RECEIVED, data={"text": text})

        match = self._rule_match(text)
        if match:
            await self._bus.emit(
                EventType.INPUT_ROUTED, project=match.project,
                data={"summary": match.summary, "method": "rule"},
            )
            return match

        result = await self._llm_classify(text, task_id=task_id)
        method = "llm"
        if result.action == RouteAction.ANSWER:
            await self._bus.emit(
                EventType.MASTER_ANSWER,
                data={"text": text, "answer": result.answer, "method": method},
            )
        elif result.action == RouteAction.CLARIFY:
            await self._bus.emit(
                EventType.MASTER_CLARIFY,
                data={"text": text, "question": result.question, "method": method},
            )
        else:
            await self._bus.emit(
                EventType.INPUT_ROUTED, project=result.project,
                data={"summary": result.summary, "method": method},
            )
        return result

    def _rule_match(self, text: str) -> RouteResult | None:
        colon_match = re.match(r"^(\w+)\s*:\s*(.+)$", text, re.DOTALL)
        if colon_match:
            prefix = colon_match.group(1).casefold()
            rest = colon_match.group(2).strip()
            for project in self._projects:
                names = (project.name,) + project.aliases
                if prefix in (n.casefold() for n in names):
                    return RouteResult(project=project.name, summary=rest)

        words = text.strip().split(None, 1)
        if len(words) >= 1:
            first = words[0].casefold()
            for project in self._projects:
                names = (project.name,) + project.aliases
                if first in (n.casefold() for n in names):
                    rest = words[1] if len(words) > 1 else text
                    return RouteResult(project=project.name, summary=rest)

        return None

    async def _llm_classify(self, text: str, *, task_id: str | None = None) -> RouteResult:
        session = await self._pool.acquire(Role.MASTER, task_id=task_id)
        try:
            project_names = [p.name for p in self._projects]

            tasks = await self._store.fetch_all(
                "SELECT id, project, status, summary FROM tasks ORDER BY created_at DESC LIMIT 20"
            )
            events = await self._store.fetch_all(
                "SELECT type, project, data FROM events ORDER BY id DESC LIMIT 50"
            )

            context = (
                f"Projects: {project_names}\n"
                f"Active tasks: {json.dumps([dict(t) for t in tasks])}\n"
                f"Recent events: {json.dumps([dict(e) for e in events])}\n"
                f"Input: {text}\n\n"
                "Classify this input. Return JSON with one of these actions:\n"
                "- Task: {\"action\": \"task\", \"project\": \"<name>\","
                " \"kind\": \"<feature|bug|investigation|chore>\","
                " \"summary\": \"<text>\"}\n"
                "- Direct answer: {\"action\": \"answer\","
                " \"answer\": \"<your response>\"}\n"
                "  Use for status/general questions, conversation,"
                " or anything answerable from the snapshot.\n"
                "- Clarify: {\"action\": \"clarify\","
                " \"question\": \"<what you need to know>\"}\n"
                "  Use when the input is ambiguous.\n"
            )
            response = await self._pool.send(session.id, context)
            try:
                data = json.loads(response)
            except json.JSONDecodeError:
                await self._bus.emit(
                    EventType.ROUTE_FAILED,
                    data={"text": text, "reason": "llm_returned_invalid_json"},
                )
                return RouteResult(
                    project=self._projects[0].name,
                    summary=text,
                )
            action = RouteAction(data.get("action", "task"))
            if action == RouteAction.ANSWER:
                return RouteResult(
                    project="",
                    action=RouteAction.ANSWER,
                    answer=data.get("answer", ""),
                    summary=text,
                )
            if action == RouteAction.CLARIFY:
                return RouteResult(
                    project="",
                    action=RouteAction.CLARIFY,
                    question=data.get("question", ""),
                    summary=text,
                )
            return RouteResult(
                project=data.get("project", self._projects[0].name),
                action=RouteAction.TASK,
                kind=TaskKind(data.get("kind", "feature")),
                summary=data.get("summary", text),
            )
        finally:
            await self._pool.release(session.id)

    async def submit(self, text: str) -> None:
        await self._batch_queue.put(text)

    async def start_batching(self) -> None:
        self._batching = True
        self._batch_task = asyncio.create_task(self._batch_loop())

    async def stop_batching(self) -> None:
        self._batching = False
        if self._batch_task:
            self._batch_task.cancel()
            try:
                await self._batch_task
            except asyncio.CancelledError:
                pass
            self._batch_task = None

    async def _batch_loop(self) -> None:
        while self._batching:
            batch: list[str] = []
            try:
                first = await asyncio.wait_for(self._batch_queue.get(), timeout=1.0)
                batch.append(first)
            except asyncio.TimeoutError:
                continue

            await asyncio.sleep(self._batch_window)
            while not self._batch_queue.empty():
                batch.append(self._batch_queue.get_nowait())

            if batch:
                await self._bus.emit(
                    EventType.INPUT_BATCHED,
                    data={"count": len(batch), "texts": batch},
                )
                combined = "\n".join(batch)
                await self.route(combined)
