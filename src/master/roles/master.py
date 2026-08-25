from __future__ import annotations

import asyncio
import json
import logging
import re

logger = logging.getLogger(__name__)

from master.config import ProjectConfig
from master.core.entities import RouteResult
from master.core.enums import Role, RouteAction
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.worktree.manager import WorktreeManager


class MasterRouter:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool=None,
        projects: tuple[ProjectConfig, ...] = (),
        batch_window: float = 1.0,
        model: str | None = None,
        worktrees: WorktreeManager | None = None,
        backend: str | None = None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._backend = backend or "anthropic-api"
        self._projects = projects
        self._batch_window = batch_window
        self._model = model
        self._worktrees = worktrees
        self._batch_queue: asyncio.Queue[str] = asyncio.Queue()
        self._batching = False
        self._batch_task: asyncio.Task | None = None

    async def route(
        self, text: str, *, task_id: str | None = None,
    ) -> list[RouteResult]:
        await self._bus.emit(EventType.INPUT_RECEIVED, data={"text": text})

        match = self._rule_match(text)
        if match:
            await self._bus.emit(
                EventType.INPUT_ROUTED, project=match.project,
                data={"summary": match.summary, "method": "rule"},
            )
            return [match]

        items = await self._llm_classify(text, task_id=task_id)
        for item in items:
            if item.action == RouteAction.ANSWER:
                await self._bus.emit(
                    EventType.MASTER_ANSWER,
                    data={"text": text, "answer": item.answer, "method": "llm"},
                )
            elif item.action == RouteAction.CLARIFY:
                await self._bus.emit(
                    EventType.MASTER_CLARIFY,
                    data={"text": text, "question": item.question, "method": "llm"},
                )
            elif item.action == RouteAction.FEEDBACK:
                await self._bus.emit(
                    EventType.TASK_FEEDBACK,
                    task_id=item.task_id,
                    data={"message": item.feedback_message, "method": "llm"},
                )
            else:
                await self._bus.emit(
                    EventType.INPUT_ROUTED, project=item.project,
                    data={"summary": item.summary, "method": "llm"},
                )
        return items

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

    def _parse_item(self, data: dict, original_text: str) -> RouteResult:
        raw_action = data.get("action", "task")
        # LLM may still return "brainstorm" — treat as task with explore scope
        if raw_action == "brainstorm":
            raw_action = "task"
            data.setdefault("scope", ["explore", "design"])
        try:
            action = RouteAction(raw_action)
        except ValueError:
            action = RouteAction.TASK
        if action == RouteAction.ANSWER:
            return RouteResult(
                project="",
                action=RouteAction.ANSWER,
                answer=data.get("answer", ""),
                summary=original_text,
            )
        if action == RouteAction.CLARIFY:
            return RouteResult(
                project="",
                action=RouteAction.CLARIFY,
                question=data.get("question", ""),
                summary=original_text,
            )
        if action == RouteAction.FEEDBACK:
            return RouteResult(
                project="",
                action=RouteAction.FEEDBACK,
                task_id=data.get("task_id"),
                feedback_message=data.get("message", ""),
                summary=original_text,
            )
        raw_project = data.get("project", "")
        canonical = self._resolve_project(raw_project)
        if not canonical:
            return RouteResult(
                project="",
                action=RouteAction.CLARIFY,
                question=f"Which project does this belong to: {data.get('summary', original_text)}",
                summary=original_text,
            )
        # Map scope from the response
        kind = data.get("kind", "feature")
        scope = data.get("scope")
        if isinstance(scope, list):
            scope = tuple(scope)
        elif not scope:
            if kind == "research":
                scope = ("explore",)
            else:
                scope = ("plan", "implement", "review")
        return RouteResult(
            project=canonical,
            action=RouteAction.TASK,
            scope=scope,
            target_ref=data.get("target_ref"),
            summary=data.get("summary", original_text),
        )

    def _resolve_project(self, name: str) -> str | None:
        """Resolve a project name or alias to its canonical name."""
        folded = name.casefold()
        for project in self._projects:
            all_names = (project.name,) + project.aliases
            if folded in (n.casefold() for n in all_names):
                return project.name
        return None

    async def _llm_classify(
        self, text: str, *, task_id: str | None = None,
    ) -> list[RouteResult]:
        project_names = [p.name for p in self._projects]
        try:

            tasks = await self._store.fetch_all(
                "SELECT id, project, status, summary FROM tasks ORDER BY created_at DESC LIMIT 20"
            )
            events = await self._store.fetch_all(
                "SELECT type, project, data FROM events "
                "WHERE type NOT IN ('task_completed', 'task_failed', 'task_cancelled', "
                "'research_complete', 'research_brief') "
                "ORDER BY id DESC LIMIT 50"
            )

            # Discover branches per project
            branch_info = ""
            if self._worktrees:
                for p in self._projects:
                    try:
                        branches = await self._worktrees.discover_branches(p.path)
                        if branches:
                            branch_info += f"  {p.name} branches: {branches}\n"
                    except Exception:
                        pass

            # Only show active tasks — closed tasks are invisible to the router
            active_tasks = [
                dict(t) for t in tasks
                if t["status"] not in ("failed", "cancelled", "done")
            ]

            context = (
                f"Projects: {project_names}\n"
                f"{branch_info}"
                f"Active tasks: {json.dumps(active_tasks)}\n"
                f"Recent events: {json.dumps([dict(e) for e in events])}\n"
                f"Input: {text}\n\n"
                "Classify this input. Return JSON:\n"
                '{"items": [<item>, ...]}\n\n'
                "Each item is one of:\n"
                '- Task: {"action": "task", "project": "<name>",'
                ' "kind": "<feature|bug|research|chore>",'
                ' "target_ref": "<branch or null>",'
                ' "summary": "<short title, max 40 chars>"}\n'
                '- Feedback: {"action": "feedback",'
                ' "task_id": "<id of ACTIVE task>",'
                ' "message": "<correction or additional context>"}\n'
                '- Direct answer: {"action": "answer",'
                ' "answer": "<your response>"}\n'
                '- Clarify: {"action": "clarify",'
                ' "question": "<what you need to know>"}\n'
                '- Brainstorm: {"action": "brainstorm", "project": "<name>",'
                ' "topic": "<short topic slug>",'
                ' "summary": "<short title, max 40 chars>"}\n\n'
                "Kind definitions:\n"
                "- feature: build something new\n"
                "- bug: fix broken behavior\n"
                "- research: explore, investigate, brainstorm, analyze — output is findings, not code.\n"
                '  Any input starting with "explore" MUST be kind=research.\n'
                "- chore: maintenance, cleanup, refactoring\n\n"
                "target_ref: set to a branch name when the user wants work done on a"
                " specific branch (e.g. v3, rnd). Null for the default branch.\n\n"
                "TITLE RULES:\n"
                "- Task summaries MUST be <= 40 characters.\n"
                "- Preserve the user's original intent and scope exactly.\n"
                "- Do NOT expand, generalize, or reinterpret what the user asked.\n"
                '- "explore podium branches" stays exploration, not "document its purpose".\n'
                "- Shorten by cutting filler words, not by changing meaning.\n\n"
                "FEEDBACK RULES:\n"
                "- Only classify as feedback when targeting a task listed in Active tasks.\n"
                "- Feedback must directly correct or amend the target task's work.\n"
                "- If the input is about how master itself operates (title format, routing\n"
                "  behavior, system config), it is a task for the master project, not feedback.\n\n"
                "GENERAL RULES:\n"
                "- NEVER refuse or answer with 'already done'. Always create a new task.\n"
                "- If the input contains multiple independent tasks, return one"
                " item per task.\n"
                "- If a task's target project is unclear, return a clarify item.\n"
                "- For status questions or conversation, return a single answer item.\n"
                "- If the input asks to brainstorm, design, or explore how something\n"
                " should work, return a brainstorm item.\n"
            )
            response = await self._llm_call(context)
            logger.info("Router LLM response: %s", response)
            try:
                data = json.loads(response)
            except json.JSONDecodeError:
                await self._bus.emit(
                    EventType.ROUTE_FAILED,
                    data={"text": text, "reason": "llm_returned_invalid_json"},
                )
                return [RouteResult(project=self._projects[0].name, summary=text)]

            # Support both {"items": [...]} and legacy single-object format
            if "items" in data and isinstance(data["items"], list):
                items = [self._parse_item(item, text) for item in data["items"]]
            else:
                items = [self._parse_item(data, text)]

            # Guard: reject feedback targeting closed tasks — treat as new task
            validated = []
            for item in items:
                if item.action == RouteAction.FEEDBACK and item.task_id:
                    row = await self._store.fetch_one(
                        "SELECT status FROM tasks WHERE id = ?", (item.task_id,),
                    )
                    if not row or row["status"] in ("failed", "cancelled", "done"):
                        validated.append(RouteResult(
                            project=self._projects[0].name if len(self._projects) == 1 else "",
                            action=RouteAction.TASK if len(self._projects) == 1 else RouteAction.CLARIFY,
                            summary=text,
                            question=f"Which project does this belong to: {text}" if len(self._projects) > 1 else "",
                        ))
                        continue
                validated.append(item)
            return validated
        except Exception:
            raise

    async def _llm_call(self, prompt: str) -> str:
        """Send a prompt to the LLM. Uses Anthropic API directly,
        falls back to pool if provided (test compatibility)."""
        if self._pool:
            from master.core.enums import Role
            session = await self._pool.acquire(
                Role.MASTER, model=self._model,
            )
            try:
                return await self._pool.send(session.id, prompt)
            finally:
                await self._pool.release(session.id)

        if not hasattr(self, "_api_client"):
            import anthropic
            self._api_client = anthropic.AsyncAnthropic()
        response = await self._api_client.messages.create(
            model=self._model or "claude-sonnet-5",
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
            system="Return only valid JSON. No markdown fences. No other text.",
        )
        text_parts = []
        for block in response.content:
            if getattr(block, "type", None) == "text":
                text_parts.append(block.text)
        result = "\n".join(text_parts)
        stripped = result.strip()
        if stripped.startswith("```"):
            lines = stripped.split("\n")
            lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            result = "\n".join(lines)
        return result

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
